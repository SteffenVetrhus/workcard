"""Decomposition and calibration: break any task, of any size, into a tree whose leaves are S/M
cards with acceptance checks and measured budgets.

Three ways in, one validation path:
  - `work plan` asks a headless agent (read-only, few turns) for a breakdown
  - the MCP tool `foreman_submit_plan`: the agent you are chatting with (Claude or Codex app) submits it
  - `work plan --from-file` with a hand-written JSON breakdown

A breakdown may be nested: any L/epic child can carry its own `children`. Parents become
`fm:planned` and roll up to `fm:done` when all their children finish. Leaves are filed as
`fm:proposed`; nothing runs until a human `work approve`s the tree.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass, field

from .taskspec import (DEFAULT_BUDGETS, CardError, TaskCard, body_notes, extract_yaml, filing_errors, filing_warnings, lint,
                       overlap_warnings, parse_card, render_body, split_joined)
from .util import run

MIN_SAMPLES = 5
_PARENT_LINE = re.compile(r"^parent:\s*#?(\d+)\s*$", re.M)
MAX_DEPTH = 4
SIZE_RANK = {"S": 0, "M": 1, "L": 2, "epic": 3}

RULES = """\
- Leaves are size S or M and each has at least one runnable acceptance command (a test, a lint,
  a validator script) that proves it is done. Prefer making "add the check" part of the leaf.
- A child of an L or epic must be strictly smaller than its parent; S/M tasks split into S/M.
  L/epic children may carry their own nested `children`, or be left to plan later.
- Give each child the narrowest `scope.paths` it needs. Disjoint scopes run in parallel. Use
  `depends_on_local` (0-based indices of earlier siblings) only when order really matters.
- Put validators and test harnesses first: later tasks use them as acceptance checks.
- Work that needs a person (art, level layout, design sign-off) gets `requires.agent: human`.
- Leave `requires.agent` as `any` unless the work needs one vendor's tools: a named agent keeps other
  vendors' spare quota idle.
- Heavy deterministic work (renders, bakes, playtests) is `type: job` with a runner
  (shell | blender | unity) and `requires.caps`. A job runs one exact command: shell takes `args.cmd`;
  blender takes `args.file`; unity takes `args.mode`/`method`. Anything that needs judgment, several
  steps or reading output is `type: agent`, not a job.
- Every acceptance check is an exact command a machine can run as written: no placeholders such as
  `<sha>`, no prose. On Windows wrap PowerShell as `powershell.exe -NoProfile -Command "..."`; prefer
  the repository's own targets (e.g. `build.ps1 <target>` / `make <target>`, or `target: <name>`).
- Include only work the parent goal requires. Record nice-to-haves in the parent's notes instead.
"""

CHILD_SCHEMA = """\
[{"title": str, "goal": str, "size": "S"|"M"|"L"|"epic", "type": "agent"|"job",
  "acceptance": [str], "scope": {"paths": [str], "forbid": [str]},
  "budget": {"minutes": n, "tool_calls": n, "tokens": n, "files": n},
  "requires": {"agent": "any"|"claude"|"codex"|"human", "caps": [str]},
  "job": {"runner": str, "args": {}}, "depends_on_local": [int], "parallel_safe": bool,
  "notes": str, "children": [ ...same shape, optional, only for L/epic... ]}]"""

PLAN_PROMPT = """\
You are decomposing a task into small, independently verifiable tasks for coding agents and
job runners. Read the repository only as much as needed. Do not modify any files: this pass only
plans; the work itself is done later, by the cards you write.

Rules:
{rules}
Calibrated budgets per size (use unless you have a reason not to): {budgets}
Machine capabilities available (`requires.caps` may only use these; leave it empty when any machine can do
the task): {caps}

Output only a JSON array, no prose (Workcard parses your reply as JSON), in this shape:
{schema}

Task {key} (size {size}): {title}
{card}
{notes}
"""


def _setup(r: dict) -> tuple:
    """What a run's usage depends on besides its card: (vendor, model, effort). A run recorded before results carried
    model and effort has None there, so it stops counting once its vendor records them."""
    return (r.get("vendor"), r.get("model"), r.get("effort"))


def current_setups(results: list[dict]) -> set[tuple]:
    """Each vendor's latest setup: the one its most recent agent run used."""
    latest: dict = {}
    for r in results:
        if r.get("type") != "agent":
            continue
        at = str(r.get("finished_at") or "")
        if r.get("vendor") not in latest or at >= latest[r.get("vendor")][0]:
            latest[r.get("vendor")] = (at, _setup(r))
    return {s for _, s in latest.values()}


def calibrate(results: list[dict]) -> dict:
    """Per size, p75 of actual usage (plus 20%) for passing agent runs, using only runs on each vendor's latest setup:
    a new model or effort level spends differently (2026-12-11: thinking became always-on, so tokens counted on older
    models would set budgets too small, and a budget that is too small costs more than one that is too large). When
    several vendors have enough samples a card gets the largest, since any of them may run it. A metric keeps its
    default until some setup has MIN_SAMPLES known values for it."""
    current = current_setups(results)
    out = {}
    for size, default in DEFAULT_BUDGETS.items():
        groups: dict = {}
        for r in results:
            if r.get("size") == size and r.get("ok") and r.get("type") == "agent" and _setup(r) in current:
                groups.setdefault(_setup(r), []).append(r["usage"])
        seen = sum(len(runs) for runs in groups.values())
        groups = {s: runs for s, runs in groups.items() if len(runs) >= MIN_SAMPLES}
        if not groups:
            out[size] = {**default, "samples": seen, "source": "default", "setups": []}
            continue
        b = {}
        for m in ("minutes", "tool_calls", "tokens", "files"):
            p75s = []
            for runs in groups.values():
                vals = sorted(r[m] for r in runs if r.get(m) is not None)     # unknown usage is excluded
                if len(vals) >= MIN_SAMPLES:
                    p75s.append(statistics.quantiles(vals, n=4)[2] if len(vals) > 1 else vals[0])
            b[m] = max(1, math.ceil(max(p75s) * 1.2)) if p75s else default[m]   # 20% headroom over p75
        out[size] = {**b, "samples": sum(len(runs) for runs in groups.values()), "source": "calibrated",
                     "setups": sorted(" ".join(str(x) for x in s if x) or "unrecorded" for s in groups)}
    return out


def budgets_for_prompt(control) -> dict:
    try:
        control.refresh()
        results = control.results()
    except Exception:
        results = []
    return {k: {m: v[m] for m in ("minutes", "tool_calls", "tokens", "files")}
            for k, v in calibrate(results).items()}


# -- validation -------------------------------------------------------------------------------
@dataclass
class Node:
    title: str
    card: TaskCard
    local: list[int]
    notes: str = ""
    children: list["Node"] = field(default_factory=list)
    number: int | None = None
    warnings: list[str] = field(default_factory=list)      # taskspec.lint: traps that validate but waste a run

    @property
    def needs_plan(self) -> bool:
        return not self.card.claimable and not self.children


RULES_FILE_MAX_CHARS = 12_000


def extra_rules(cfg, cwd=None) -> str:
    """Repo-specific card rules: `[planner] rules_file = ".workcard/planner-rules.md"` in team.toml names a file in
    the code repo (read from `cwd`, the checkout the planner runs in). They are appended to the built-in rules in
    every planning prompt and in `foreman_plan_context`, so the traps a studio keeps hitting are in front of
    whoever writes the next card."""
    name = ((getattr(cfg, "planner", None) or {}).get("rules_file") or "") if cfg is not None else ""
    if not name:
        return ""
    from pathlib import Path
    p = Path(cwd or ".") / name
    try:
        text = p.read_text(encoding="utf-8").strip()
    except OSError:
        return f"- (the team's rules file {name} was not found in {p.parent.resolve()})"
    if len(text) > RULES_FILE_MAX_CHARS:
        text = text[:RULES_FILE_MAX_CHARS] + "\n[workcard] rules file truncated"
    return text


def rules_with(cfg, cwd=None) -> str:
    extra = extra_rules(cfg, cwd)
    return RULES + (f"\nRepository rules (from the team's rules file):\n{extra}\n" if extra else "")


def _child_size_ok(parent: str, child: str) -> bool:
    p, c = SIZE_RANK[parent], SIZE_RANK[child]
    return c < p if p >= SIZE_RANK["L"] else c <= p


def validate_tree(children: list[dict], parent_card: TaskCard, path: str = "", depth: int = 0, cfg=None,
                  repo: str | None = None, forbid: bool = True) -> list[Node]:
    """Validate a (possibly nested) breakdown completely before anything is filed. With `cfg`, team.toml `[cards]`
    rules apply (`forbid` False: not forbid_acceptance, for a schedule); with `repo` too, scope paths are checked
    against this machine's clone of it (taskspec.filing_errors). Comma-joined values are split first."""
    if not isinstance(children, list) or not children:
        raise CardError(f"{path or 'plan'}: breakdown must be a non-empty list")
    if depth >= MAX_DEPTH:
        raise CardError(f"{path}: nested deeper than {MAX_DEPTH} levels")
    nodes, errors = [], []
    for i, c in enumerate(children):
        where = f"{path}{i}" + (f" ({c.get('title')})" if isinstance(c, dict) and c.get("title") else "")
        if not isinstance(c, dict):
            errors.append(f"{where}: must be an object")
            continue
        local = [int(x) for x in c.get("depends_on_local", [])]
        if any(x >= i or x < 0 for x in local):
            errors.append(f"{where}: depends_on_local must reference earlier siblings")
        fields = split_joined({k: v for k, v in c.items() if k not in ("title", "depends_on_local", "children", "notes")})
        try:
            card = TaskCard.model_validate(fields)
        except Exception as e:
            errors.append(f"{where}: {e}")
            continue
        errors += [f"{where}: {e}" for e in filing_errors(card, cfg, repo, forbid=forbid)]
        if not _child_size_ok(parent_card.size, card.size):
            errors.append(f"{where}: size {card.size} is not smaller than its parent ({parent_card.size})")
        sub = []
        if c.get("children"):
            if card.claimable:
                errors.append(f"{where}: only L/epic children may have nested children")
            else:
                try:
                    sub = validate_tree(c["children"], card, f"{path}{i}.", depth + 1, cfg, repo, forbid)
                except CardError as e:
                    errors.append(str(e))
        nodes.append(Node(c.get("title") or card.goal[:60], card, local, c.get("notes", ""), sub,
                          warnings=lint(card) + filing_warnings(card, cfg, repo)))
    if errors:
        raise CardError("; ".join(errors))
    return nodes


# -- filing -----------------------------------------------------------------------------------
def _file_nodes(queue, repo: str, parent_number: int, parent_card: TaskCard, nodes: list[Node]) -> None:
    for node in nodes:
        card = node.card
        card.parent = parent_number
        card.milestone = card.milestone or parent_card.milestone      # children inherit production fields
        card.priority = card.priority or parent_card.priority
        card.team = card.team or parent_card.team                     # a studio team's plan stays its team's
        card.repo = card.repo or parent_card.repo                     # cards in a repo of their own: the code repo too
        card.skills = card.skills or list(parent_card.skills)
        card.depends_on = sorted(set(card.depends_on) | set(parent_card.depends_on)
                                 | {nodes[i].number for i in node.local})
        state = "planned" if node.children else "proposed"
        node.number = queue.create(repo, node.title, render_body(card, f"Part of #{parent_number}.\n\n{node.notes}"),
                                   [f"fm:{state}"])
        if node.children:
            _file_nodes(queue, repo, node.number, card, node.children)


def render_nodes(nodes: list[Node], indent: int = 0) -> list[str]:
    lines = []
    for n in nodes:
        after = f" (after {', '.join('#' + str(d) for d in n.card.depends_on)})" if n.card.depends_on else ""
        flag = " — needs planning" if n.needs_plan else ""
        who = "" if n.card.requires.agent == "any" else f" [{n.card.requires.agent}]"
        lines.append(f"{'  ' * indent}- #{n.number} [{n.card.size}]{who} {n.title}{after}{flag}")
        lines += [f"{'  ' * indent}    ⚠ {w}" for w in n.warnings]
        lines += render_nodes(n.children, indent + 1)
    return lines


def file_plan(queue, repo: str, number: int, children: list[dict], cfg=None, forbid: bool = True,
              control=None) -> list[Node]:
    parent = queue.get(repo, number)
    if parent.state == "planned" and any(_parent_of(i) == number for i in queue.list(repo)):
        raise CardError(f"{parent.key} is already planned; edit or close its children instead")
    if parent.state in ("claimed", "verified", "accepted", "merged", "review", "done"):
        raise CardError(f"{parent.key} is {parent.state}; it cannot be split now")
    parent_card = parse_card(parent.body)
    # scope paths are checked against the code repo, which is the parent's when its cards live in another repo
    nodes = validate_tree(children, parent_card, cfg=cfg, repo=(parent_card.repo or repo) if cfg is not None else None,
                          forbid=forbid)
    try:
        board = queue.list(repo)
    except Exception:
        board = []
    for node in _walk(nodes):                          # wide scopes (2026-11-10b): warn, the filer decides
        if node.card.claimable:
            node.warnings += overlap_warnings(node.card, board, cfg)
    _file_nodes(queue, repo, number, parent_card, nodes)
    queue.set_state(repo, number, "planned")
    queue.comment(repo, number, "Workcard plan (proposed; nothing runs until `work approve "
                  f"{repo}#{number}`):\n\n" + "\n".join(render_nodes(nodes)))
    if parent_card.source and cfg is not None and control is not None:
        from . import sources                          # the author of the plain issue it was planned from hears once
        sources.tell(cfg, queue, control, parent_card, f"{repo}#{number}", "planned", "\n".join(render_nodes(nodes)))
    return nodes


def plan_context(queue, control, repo: str, number: int, cfg=None, cwd=None) -> dict:
    """Everything an in-app agent needs to write a breakdown for one issue."""
    issue = queue.get(repo, number)
    try:
        card = parse_card(issue.body)
    except CardError as e:
        raise CardError(f"{issue.key} is a plain issue, not a card ({e}). Plan from it and keep it as it is: "
                        f"work plan --from {issue.key} (MCP: foreman_plan_context with source)") from None
    return {"key": issue.key, "title": issue.title, "state": issue.state, "card": card.model_dump(exclude_none=True),
            "notes": body_notes(issue.body), "rules": rules_with(cfg, cwd), "schema": CHILD_SCHEMA,
            "budgets": budgets_for_prompt(control), "machine_caps": known_caps(control),
            "allowed_child_sizes": [s for s in SIZE_RANK if _child_size_ok(card.size, s)]}


def _ask_agent(vendor: str, settings: dict, prompt: str, cwd, all_adapters: dict | None = None,
               repo: str | None = None, home=None) -> str:
    from .adapters import get_adapter
    adapter = get_adapter(vendor, settings)
    if getattr(adapter, "ask", None) and adapter.kind == "managed":       # a cloud session reads the repo itself
        if not repo:
            raise CardError(f"vendor {vendor!r} runs in the cloud and needs the repository to plan in")
        text, _ = adapter.ask(prompt, repo, settings.get("base") or "main", home)
        return text
    from .adapters.base import source_names
    adapter.strip_names = source_names(all_adapters) - set(adapter.env_from.values())
    if adapter.missing_env():
        raise CardError(f"vendor {vendor!r} needs env var(s) {', '.join(adapter.missing_env())}")
    env = adapter.child_env()       # same billing rules as worker runs (API key only where configured)
    command, kind = adapter.command, adapter.kind
    if kind == "claude":
        p = run([command, "-p", "--output-format", "json", "--permission-mode", "plan", "--max-turns", "20"],
                cwd=cwd, input=prompt, timeout=1800, env=env)
        return json.loads(p.stdout).get("result", "")
    if kind == "codex":
        p = run([command, "exec", "--json", "--sandbox", "read-only", "-"], cwd=cwd, input=prompt, timeout=1800, env=env)
        texts = []
        for line in p.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            item = ev.get("item") or {}
            if ev.get("type") == "item.completed" and item.get("type") == "agent_message":
                texts.append(item.get("text", ""))
        return texts[-1] if texts else ""
    return run([command, *settings.get("args", [])], cwd=cwd, input=prompt, timeout=1800, env=env).stdout


def known_caps(control) -> list[str]:
    """Capabilities the studio's machines report in their heartbeats (what `requires.caps` can ask for)."""
    try:
        return sorted({c for w in control.workers() if w for c in w.get("caps", [])})
    except Exception:
        return []


def extract_children(text: str) -> list[dict]:
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise CardError("planner returned no JSON array")
    return json.loads(m.group(0))


def plan(cfg, queue, control, repo: str, number: int, vendor: str | None = None,
         from_file: str | None = None, cwd=None, recursive: bool = False, _depth: int = 0,
         ask=None) -> list[Node]:
    """Split one issue. With recursive=True, keep asking until every leaf is S or M."""
    if from_file:
        text = open(from_file, encoding="utf-8").read()
    else:
        ctx = plan_context(queue, control, repo, number, cfg, cwd)
        vendor = vendor or (cfg.prefer or cfg.vendors)[0]
        prompt = PLAN_PROMPT.format(rules=ctx["rules"], budgets=json.dumps(ctx["budgets"]), schema=CHILD_SCHEMA,
                                    caps=", ".join(known_caps(control)) or "(no worker has reported yet)",
                                    key=ctx["key"], size=ctx["card"]["size"], title=ctx["title"],
                                    card=parse_card(queue.get(repo, number).body).to_yaml(), notes=ctx["notes"])
        text = ask(prompt) if ask else _ask_agent(vendor, {"base": cfg.repo(repo).base, **cfg.adapters.get(vendor, {})},
                                                  prompt, cwd, cfg.adapters, repo, cfg.home)
    nodes = file_plan(queue, repo, number, extract_children(text), cfg, control=control)
    if recursive and _depth < MAX_DEPTH:
        for node in _walk(nodes):
            if node.needs_plan:
                node.children = plan(cfg, queue, control, repo, node.number, vendor, None, cwd, True, _depth + 1, ask)
    return nodes


def _walk(nodes: list[Node]):
    for n in nodes:
        yield n
        yield from _walk(n.children)


# -- tree operations --------------------------------------------------------------------------
def _parent_of(issue) -> int | None:
    try:
        return parse_card(issue.body).parent
    except CardError:
        # Issue 111: a card whose YAML does not parse had no parent, so `work approve <epic>` never saw it: fifteen such
        # children were neither released nor named. Its `parent:` line is still readable.
        m = _PARENT_LINE.search(extract_yaml(getattr(issue, "body", "") or "") or "")
        return int(m.group(1)) if m else None


def _index(issues):
    by_num = {i.number: i for i in issues}
    kids: dict[int, list] = {}
    for i in issues:
        p = _parent_of(i)
        if p is not None and p != i.number:          # a card that names itself as its parent has none
            kids.setdefault(p, []).append(i)
    return by_num, kids


def descendants(issues, number: int) -> list:
    _, kids = _index(issues)
    out, stack, seen = [], list(kids.get(number, [])), {number}
    while stack:
        i = stack.pop(0)
        if i.number in seen:                         # two cards that name each other as parent: each once
            continue                                 # (2026-12-13: this loop never ended, and `work approve` with it)
        seen.add(i.number)
        out.append(i)
        stack.extend(kids.get(i.number, []))
    return out


def listing_with(queue, repo: str, number: int) -> list:
    """The repo's listing, with issue `number` read directly when the listing lacks it. A listing lags (the GitHub
    queue caches it: GitHubQueue.list), so an issue filed seconds ago is not in it yet, while `get` reads it at once.
    2026-11-28: `work approve` straight after filing a card ended in a KeyError; a second call 10-40 s later worked.
    CardError (one line naming the card) when the issue cannot be read either."""
    issues = queue.list(repo)
    if any(i.number == number for i in issues):
        return issues
    try:
        return [*issues, queue.get(repo, number)]
    except Exception as e:
        from .queue import QueueError
        why = f": reading it failed ({' '.join(str(e).split())[:300]})" if isinstance(e, QueueError) else ""
        raise CardError(f"no issue {repo}#{number}{why}") from None


def tree_lines(queue, repo: str, number: int) -> list[str]:
    issues = listing_with(queue, repo, number)
    by_num, kids = _index(issues)

    seen: set[int] = set()

    def walk(n: int, depth: int) -> list[str]:
        i = by_num[n]
        seen.add(n)
        try:
            size = parse_card(i.body).size
        except CardError:
            size = "?"
        lines = [f"{'  ' * depth}#{i.number} [{size}] fm:{i.state} {i.title}"]
        for k in sorted(kids.get(n, []), key=lambda x: x.number):
            if k.number not in seen:                 # a cycle of parents is shown once, not followed for ever
                lines += walk(k.number, depth + 1)
        return lines
    return walk(number, 0)


FOLLOWUPS_BY_NUMBER = ("a Follow-ups card is released only by a person approving the card itself "
                       "(work approve {key}), never with its parent or by Workcard")


def approve(queue, repo: str, number: int, control=None, by: str = "", skipped: list | None = None,
            person: bool = False, cfg=None, pinned: list | None = None, dry_run: bool = False) -> tuple[list[int], list[int]]:
    """Release every proposed S/M task under `number` (or `number` itself) and pin the approved
    text in the control repo (workers refuse anything not pinned). Returns
    (released, still_needing_a_plan). `skipped` collects (number, why) for every open card left alone, so the
    caller can say why nothing was released. `pinned` collects (issue, card) of each released card, so the caller
    can show what it approved (what_runs). `dry_run`: nothing is pinned or released; the answer says what would be.

    A Follow-ups card (followups.MARK) is never released by a tree-wide or automatic approval. `person` True (fm
    approve, the MCP tool) with `number` the card itself releases it once a person has set its scope and checks
    (followups.release_problem; with `cfg`, also `[cards] forbid_acceptance`). 2026-11-27: the card said "approve it like
    any other", but every approval skipped it, so a person's `work approve` released nothing and five cards stuck."""
    from . import approval, followups
    from .mandate import DEPTH_MARK
    issues = listing_with(queue, repo, number)        # the card itself, even when it was filed seconds ago
    by_num, _ = _index(issues)
    targets = descendants(issues, number) or [by_num[number]]
    released, unplanned, ready = [], [], []

    def skip(i, why: str) -> None:
        if skipped is not None:
            skipped.append((i.number, why))
    if targets == [by_num[number]]:
        try:                  # a size L or epic card is a parent: with no child in the listing it may be a listing that lags
            big = SIZE_RANK.get(parse_card(by_num[number].body).size, 0) >= SIZE_RANK["L"]
        except CardError:
            big = False
        if big and not by_num[number].closed:
            skip(by_num[number], f"no children listed yet for #{number}; if you filed them a moment ago, run this again "
                                 "(GitHub's issue listing can lag a few seconds behind new issues)")
    for i in targets:
        if i.closed:
            continue
        if i.state != "proposed":
            skip(i, f"already fm:{i.state}: only a proposed card is released")
            continue
        try:
            card = parse_card(i.body)
        except CardError as e:
            skip(i, f"{INVALID}: {' '.join(str(e).split())[:400]}")
            continue
        if DEPTH_MARK in (i.body or "") and i.number != number:
            skip(i, f"a correction past [cards] max_correction_depth is released only by approving it itself "
                    f"(work approve {i.key}): its body lists the chain")
            continue
        if followups.is_collecting(i):
            if not (person and i.number == number):
                skip(i, FOLLOWUPS_BY_NUMBER.format(key=i.key))
                continue
            why = followups.release_problem(card) or "; ".join(
                filing_errors(card, cfg) if cfg is not None else [])
            if why:
                skip(i, f"not released: {why}")
                continue
        if card.claimable:
            ready.append(i)
            if pinned is not None:
                pinned.append((i, card))
        else:
            unplanned.append(i.number)
    if dry_run:
        return [i.number for i in ready], unplanned
    if control is not None:
        approval.record(control, ready, by)       # pin first: a ready label alone never runs anything
    for i in ready:
        queue.set_state(repo, i.number, "ready")
        released.append(i.number)
    return released, unplanned


def _command(step) -> str:
    """One check or generate step as a person reads it: its command, its named target, or its command per OS."""
    if step.cmd:
        return step.cmd
    if step.os:
        return "; ".join(f"{name}: {cmd}" for name, cmd in step.os.items())
    return f"target {step.target} (the team's command for it, [defaults] targets)"


def what_runs(card, cfg=None) -> list[str]:
    """What approving this card lets a worker execute, one line each: its job, its generate steps and its checks, and
    the paths an agent may change. These are the parsed card, so they are what runs, whatever the issue looks like on
    GitHub (2026-12-13: nothing showed a person what they approved; `work approve` printed issue numbers). With `cfg`,
    the team's checks that match the card's scope are listed after its own (teamchecks.py)."""
    out = []
    if card.job is not None:
        args = " ".join(f"{k}={v}" for k, v in card.job.args.items())
        out.append(f"job ({card.job.runner}): {args}" if args else f"job ({card.job.runner})")
    out += [f"generate: {_command(g)}" for g in card.generate]
    out += [f"check: {_command(a)}" for a in card.acceptance]
    if cfg is not None:
        from . import teamchecks
        out += teamchecks.lines(cfg, card)
    out.append(f"may change: {', '.join(card.scope.paths) or 'nothing'}")
    return out


def text_change(before: str | None, after: str, limit: int = 60) -> list[str]:
    """What changed between the approved text of a card and the text it has now, as a unified diff without its file
    header, at most `limit` lines. `before` None: the approved text is not on record (an approval from before
    2026-12-13 kept its digest only), and one line says so."""
    import difflib
    if before is None:
        return ["(the text approved before is not on record, so the change cannot be shown: read all of it)"]
    rows = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=1))[2:]
    if len(rows) > limit:
        rows = rows[:limit] + [f"... {len(rows) - limit} more changed lines"]
    return rows or ["(only blank space changed)"]


INVALID = "NOT RELEASED, the card does not parse"      # work approve ends with an error when any card is skipped for this

REPIN_STATES = ("ready", "blocked", "claimed", "verified")


def repin_edited(queue, repo: str, number: int, control, by: str = "", skipped: list | None = None,
                 stale_listing: list | None = None, confirm=None) -> list[int]:
    """`work approve` on cards that are already released and whose text no longer matches their approval: pin the
    current text again, so a person's approval of an edited card takes effect. State stays as it is (a verified or
    running card needs `work retry` to build the new text). The target itself counts too, not only its sub-issues, and
    each card is read fresh, not from the listing cache. `skipped` collects (number, why) for edited cards left alone.
    `stale_listing` collects the numbers whose listed text was older than the live one (the GitHub queue's read
    refreshes the cached row). Returns the issue numbers pinned.
    `confirm(edited)` is given every edited card that could be approved again, as (issue, card, approved (title,
    body) or None) with the text from the approval on record, and returns the issues to approve; without it all are.
    2026-12-13: `work approve <parent>` approved every edited card under the parent again without showing one of
    them, so whoever may edit issues got their text approved by waiting for the next approval of anything above it.
    2026-12-02 (issue 123): a card approved on its live text while the listing kept the old body printed "nothing".
    2026-11-08: after an edit, work approve said "released nothing": a verified card, a parent with sub-issues, or a
    cached body were all skipped silently."""
    from . import approval
    issues = listing_with(queue, repo, number)
    by_num, _ = _index(issues)
    targets = list({i.number: i for i in [*([by_num[number]] if number in by_num else []),
                                          *descendants(issues, number)]}.values())
    control.refresh()
    stale = []
    for listed in targets:
        try:
            i = queue.get(repo, listed.number)            # the listing can lag an edit by minutes
        except Exception:
            i = listed
        if stale_listing is not None and (i.title, i.body) != (listed.title, listed.body):
            stale_listing.append(i.number)
        if i.closed or i.state == "proposed":
            continue
        if approval.is_approved(control, i):
            continue
        if i.state not in REPIN_STATES:
            if skipped is not None:
                why = ("a planned parent runs nothing itself (work plan)" if i.state == "planned" else
                       "an accepted or finished card is changed by a correction (work correct), not a new approval")
                skipped.append((i.number, f"edited, but fm:{i.state}: {why}"))
            continue
        try:
            card = parse_card(i.body)
        except CardError as e:
            if skipped is not None:
                skipped.append((i.number, f"edited, but the card does not parse: {str(e)[:120]}"))
            continue
        if not card.claimable:
            if skipped is not None:
                skipped.append((i.number, "edited, but it is not claimable (it needs a plan: work plan)"))
            continue
        stale.append((i, card))
    chosen = [i for i, _ in stale]
    if confirm is not None and stale:
        before = {i.number: approval.approved_text(control, i.key) for i, _ in stale}
        chosen = list(confirm([(i, card, before[i.number]) for i, card in stale]) or [])
    approval.record(control, chosen, by)
    return [i.number for i in chosen]


def rollup(queue, repo: str, issues=None) -> list[int]:
    """Mark planned parents done once all their children are finished (bottom-up)."""
    issues = issues if issues is not None else queue.list(repo)
    by_num, kids = _index(issues)
    finished = {i.number for i in issues if i.finished}
    done = []
    changed = True
    while changed:
        changed = False
        for i in issues:
            if i.state == "planned" and i.number not in finished and kids.get(i.number) \
                    and all(k.number in finished for k in kids[i.number]):
                queue.set_state(repo, i.number, "done")
                queue.comment(repo, i.number, "Workcard: all child tasks finished; marking this done.")
                finished.add(i.number)
                done.append(i.number)
                changed = True
    return done

"""`work do "fix the flaky login test"`: one sentence in, one card out.

The vendor that plans (read-only, like `work plan`) reads the repository and writes the card: the goal, the checks that
prove it, the files it may change, its size and budget. The card is validated as any other is, and a draft that does not
pass goes back to the agent once with the reason. A person then sees exactly what it would run and answers `y`, `n`, or
says what to change. Nothing is filed before that: the check commands come from an agent that read the repository, and
they will run on the team's machines.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .planner import CHILD_SCHEMA, _ask_agent, budgets_for_prompt, extract_children, known_caps, rules_with, what_runs
from .taskspec import CardError, TaskCard, filing_errors, filing_warnings, lint, split_joined

# What the agent may set. Anything else a card can hold (team, publish, base, allow_binary, ...) is not in what the
# person is shown, so a draft that sets it does not get it.
FIELDS = ("goal", "size", "type", "acceptance", "scope", "budget", "requires", "job", "parallel_safe")
TRIES = 2
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

PROMPT = """\
Turn one request into one task card for a coding agent. Read the repository as much as you need to name the right files
and a check that really runs here. Do not modify any files: this pass only writes the card; another agent does the work.

Rules:
{rules}
For this card:
- Write exactly one card. If the work is too big for size M, say so with size "L": a person then has it split.
- `goal` is one sentence a reviewer can verify. Keep to what was asked.
- Every check must fail today and pass when the work is done, or guard what must not break. Use the commands this
  repository already uses. When the work needs a new test, name its file in the check and in `scope.paths`.
- `notes` tells the building agent what you found: the cause if you saw it, the files that matter, what to leave alone.
  If the request can be read in two ways, say which one you took.
Calibrated budgets per size (use unless you have a reason not to): {budgets}
Machine capabilities available (`requires.caps` may only use these; leave it empty when any machine can do the task): {caps}

Output only a JSON array with one object, no prose, in this shape (leave out `depends_on_local` and `children`):
{schema}

The repository: {repo}
The request: {text}
"""


@dataclass
class Draft:
    title: str
    card: TaskCard
    notes: str
    warnings: list[str] = field(default_factory=list)


def visible(text: str) -> str:
    """Text an agent wrote, as a terminal may print it: an escape or direction character could hide what a check runs."""
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", str(text))


def parse(answer: str, cfg, repo: str, budgets: dict, request: str) -> Draft:
    """The agent's answer as a valid card, or CardError with the reason."""
    try:
        items = extract_children(answer)
    except ValueError as e:                               # CardError, or JSON that does not parse
        raise CardError(f"the answer is no JSON array with a card ({e})") from None
    if len(items) != 1 or not isinstance(items[0], dict):
        raise CardError(f"the answer must hold exactly one card, not {len(items)}")
    raw = items[0]
    data = {k: v for k, v in raw.items() if k in FIELDS and v is not None}
    data.setdefault("budget", budgets.get(str(data.get("size") or "S")) or {})
    if data.get("type") != "job":
        data.pop("job", None)
    try:
        card = TaskCard.model_validate(split_joined(data))
    except ValueError as e:
        raise CardError(f"invalid card: {e}") from None
    refused = filing_errors(card, cfg, repo)
    if refused:
        raise CardError("; ".join(refused))
    title = " ".join(str(raw.get("title") or card.goal).split())[:100]
    notes = f"Asked for: {request}" + (f"\n\n{str(raw['notes']).strip()}" if raw.get("notes") else "")
    return Draft(title, card, notes, lint(card) + filing_warnings(card, cfg, repo))


def draft(cfg, control, repo: str, text: str, vendor: str | None = None, cwd: Path | None = None, before: Draft | None = None,
          change: str = "", ask=None) -> Draft:
    """Ask for a card. `before` and `change`: a draft the person read, and what they want different. CardError when two
    answers in a row are no valid card."""
    vendor = vendor or (cfg.prefer or cfg.vendors)[0]
    budgets = budgets_for_prompt(control)
    prompt = PROMPT.format(rules=rules_with(cfg, cwd), budgets=json.dumps(budgets), schema=CHILD_SCHEMA,
                           caps=", ".join(known_caps(control)) or "(no worker has reported yet)", repo=repo, text=text)
    if before is not None:
        prompt += (f"\nYou wrote this card before:\ntitle: {before.title}\n{before.card.to_yaml()}\n{before.notes}\n\n"
                   f"The person read it and wants this changed: {change}\n")
        text = f"{text}\nThen changed: {change}"
    settings = {"base": cfg.repo(repo).base, **cfg.adapters.get(vendor, {})}
    said = ""
    for _ in range(TRIES):
        answer = ask(prompt + said) if ask else _ask_agent(vendor, settings, prompt + said, cwd, cfg.adapters, repo, cfg.home)
        try:
            return parse(answer or "", cfg, repo, budgets, text)
        except CardError as e:
            why = e
            said = f"\nYour last answer was refused: {e}\nAnswer again with a card that fixes this.\n"
    raise CardError(f"{vendor} wrote no valid card in {TRIES} tries: {why}")


def show(d: Draft, cfg=None) -> list[str]:
    """The draft as a person reads it before it is filed: everything the card holds, nothing summarised."""
    b, req = d.card.budget, d.card.requires
    who = [x for x in (f"agent {req.agent}" if req.agent != "any" else "", f"caps {', '.join(req.caps)}" if req.caps else "") if x]
    lines = [f"{d.title}  [{d.card.size}]", f"  goal: {d.card.goal}", *(f"  {line}" for line in what_runs(d.card, cfg))]
    if d.card.scope.forbid:
        lines.append(f"  may not change: {', '.join(d.card.scope.forbid)}")
    if who:
        lines.append(f"  needs: {'; '.join(who)}")
    lines.append(f"  budget: {b.minutes:g} minutes, {b.tool_calls} tool calls, {b.tokens:,} tokens, {b.files} files")
    lines += ["  notes:", *(f"    {line}" for line in d.notes.splitlines())]
    lines += [f"  warning: {w}" for w in d.warnings]
    return [visible(line) for line in lines]

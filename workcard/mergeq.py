"""Merge queue: accepted work lands on the base branch one task at a time, re-checked on the merged result.

    [merge]
    queue = true                      # off unless set
    push = "auto"                     # direct | pr | auto (direct, then the PR when the branch is protected)
    accepted_by = ["lead", "director"]   # whose acceptances it merges
    fix_tasks = true                  # a conflict or a failing merged check files a fix task
    heavy_checks = "candidate"        # candidate | always: re-run Unity-heavy checks on the merged result?
    max_rebases = 3                   # a merge fix that still does not merge after this many reruns waits for a person
    start_on_accepted = true          # a depends_on card starts on its dependency's accepted commit (false: waits for the merge)
    full_check = "dotnet test server" # main-red detection: the whole suite (a command, a target name, or a list)
    full_check_every = 5              # ... run on the merged base after every 5 merges
    full_check_at = "02:00"           # ... and/or once a night (this machine's local time)
    path_checks = [{ paths = ["server/content/**"], cmd = "build.ps1 content-check" }]   # see below
    on_red = "fix_card"               # a red full check: "propose" (default), "fix_card" or "fix_first" (below)
    full_check_hosts = ["WIN"]        # only these machines run the full check (default: any)
    hosts = ["WIN"]                   # only these machines take the merge queue at all (default: any)

For each accepted, unmerged task (highest priority first, then oldest acceptance), one worker at a time per
repo (a lease in the control repo):

1. Fetch the base branch. If the accepted commit is already in it, the task is merged.
2. Merge the accepted commit into the base head in a dedicated clone (`--no-ff`, so the accepted commit stays
   in the base branch's ancestry). A conflict stops here.
3. Run the task's `generate` steps (amending the merge commit if they change files), then its checks, on the
   merged tree. The evidence rule is the same as for a run: the worktree must be unchanged afterwards.
4. Push the merge commit to the base branch (never forced: if the base moved, start over), or, when direct
   pushes are refused, merge the task's PR with `gh pr merge --match-head-commit <accepted sha>`.

A conflict or a failing merged check is recorded on the task (shown on the director's desk) and, with
`fix_tasks`, files a pre-approved fix task that integrates the accepted commit onto the current base and must
pass the same checks. The queue retries a failed task only once the base branch has moved.

Unity-heavy checks (a Player build, an editor test run: see resources.unity_heavy) take a machine for most of an
hour. With `heavy_checks = "candidate"` (the default) such a check is not run again on the merged result when it
already passed on the exact accepted commit, or on an earlier merge attempt of that commit; it is recorded as
`skipped (passed on candidate <sha>)`, never as passed. Every other check runs on every merge. `"always"`
re-runs them all (any other value counts as "always").

Main-red detection. Each merge reruns only that card's own checks, so a change that breaks a test elsewhere goes
unnoticed (main went red three times in one morning). With `full_check`, the queue runs the whole suite on the merged
base after every `full_check_every` merges and/or once a night at `full_check_at`. On failure it files one proposed
P0 card "Main red: <check>" listing the failing tests by class and naming the merges since the last green run (an open
one is commented on instead of filing another); when the check passes again the card is told so. As filed that way
the card is never released by the queue: its check is the whole suite and its scope every merged card's, so the director splits it
into cards scoped to the failing tests (2026-11-24: released as filed, one reserved most of a repository and ran for
hours, and nothing recorded which tests had failed). The state lives in the control repo under `main/`; `last_run`
there keeps the failing tests' names.

Fix first (2026-11-26, `on_red = "fix_first"`). For a team that runs with nobody at the desk, a red main must not wait
for a person to split the card. The queue then files the Main red card *scoped* and releases it itself: its checks are
one filtered command per failing test class (never the whole suite: that was the 2026-11-24 runaway), built from the
failing check's own command (`dotnet test ... --filter "FullyQualifiedName~<class>"`, `pytest <file or class>`) or
from `fix_first_filter` (a command with `{class}` in it). While that card is open, workers claim nothing else in the
repo and the queue merges nothing else, except the card itself, its corrections and merge fixes, and `hotfix: true`
cards (`red_hold`, `serves_hold`). The hold lifts when the card lands or the full check passes again. A failure that
cannot be scoped (no failing test named, more than FIX_FIRST_MAX_CLASSES classes, a message about Docker, a port or a
missing path, or a command no filter can be built for) is proposed exactly as without the setting and holds nothing;
with `[notify] stalled_after_minutes` the person is told why.

Fix card (2026-11-26, `on_red = "fix_card"`; owner ruling by button: "a red main files a fix card and the board keeps
building"). `fix_first` froze the whole repository behind one card, and when that card could not finish (its failing
tests lay outside its scope, or the red was the machine's) nothing moved until a person came; `propose` holds nothing
but leaves the card for a person to approve and split. `fix_card` files the same scoped card as `fix_first` (filtered
checks only, approved by the queue, ready at once) and holds nothing: every other card is claimed and merged as on a
green main. Its scope is narrow on purpose, because a card's scope keeps overlapping cards from starting: the files of
the failing tests, read from the check's output and looked up in the merge clone, plus the scopes of the cards merged
since the last green run when those are few (FIX_CARD_SUSPECT_MERGES); only when no failing test can be placed does it
fall back to every merged card's scope. A failure that cannot be scoped (see above: Docker, a port, a missing path,
no test named, too many classes) is a proposal as before, never released.

`full_check_hosts` names the machines that run the full check (a machine whose environment fails the suite for its
own reasons would report main red every night). The others never start it and keep merging. `hosts` (2026-11-27, #67)
goes further: only the named machines take the merge queue (merges and the full check); the others never take the
merge lease. Both are re-read on every tick, like every `[merge]` setting: no restart.

Path-triggered checks (2026-11-10b). A card's own checks can pass while the merged result is broken: a design change
(a geometry.json the content tests compare against) merged ahead of the code that matched it, and main was red for
hours. Each `path_checks` entry names globs and a check (`cmd`, `target` or `os`, optional `timeout_s`); when the
accepted commit changes a file matching one of the globs, the check runs on the merged result after the card's own
checks, and a failure refuses the merge like any failing merged check (recorded, a fix task with `fix_tasks`).

`affected_tests` (2026-12-03) runs one command on every card's merged result after all of those: the tests the change
reaches. Only a test that does not already fail on the base refuses the merge (mergegate.py). `test_scope` names
tests any card may update besides its scope (testscope.py).
"""
from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import affected, approval, mergegate, reposetup, state, testscope, verify
from .names import card_env
from .util import ProcessScope, iso, match_any, read_json, run, tail, write_json

LEASE_S = 1800
LEASE_RENEW_S = LEASE_S / 4        # how often the lease is renewed while a merge or a full check runs
FIX_MARK = "Merge-queue fix for"   # in the notes of every fix task the queue files
DEFAULTS = {"queue": False, "push": "auto", "accepted_by": ["lead", "director"], "fix_tasks": True,
            "max_per_pass": 5, "heavy_checks": "candidate", "max_rebases": 3, "full_check": None, "full_check_every": 0,
            "full_check_at": None, "resolve_derived": True, "path_checks": [], "on_red": None, "full_check_hosts": None,
            "fix_first_filter": None, "start_on_accepted": True, "hosts": None,
            "affected_tests": None, "affected_tests_timeout_s": 3600, "affected_tests_complete": None, "test_scope": None}
ON_RED = ("propose", "fix_first", "fix_card")   # anything else behaves as "propose" (merge_problems names a misspelling)
FIX_CARD_SUSPECT_MERGES = 5        # up to this many merges since the last green run: their scopes join a fix card's scope
FIX_FIRST_MAX_CLASSES = 8          # more failing classes than this is not one card's work: it stays a proposal
HOLD_TEXT = "Holding: main is red"
OK = (*verify.GOOD, "skipped")     # a stage that does not stop the merge (skipped: see _check)
PROTECTED = ("protected branch", "gh006", "required status", "pull request", "not allowed to push",
             "push declined", "permission to", "denied")


def settings(cfg) -> dict:
    return {**DEFAULTS, **(getattr(cfg, "merge", None) or {})}


def enabled(cfg) -> bool:
    return bool(settings(cfg)["queue"])


def full_checks(cfg) -> list:
    """The `full_check` setting as checks: a command, a target name (`[defaults] targets`), a {cmd|target|os} table,
    or a list of those."""
    from .taskspec import Acceptance
    raw = settings(cfg)["full_check"]
    if not raw:
        return []
    out = []
    for item in raw if isinstance(raw, list) else [raw]:
        if isinstance(item, dict):
            out.append(Acceptance.model_validate(item))
        elif isinstance(item, str) and item.strip():
            plain = item.strip()
            # one word with `[defaults] targets` set is a target name ("verify"); anything else is a command
            is_target = " " not in plain and bool((getattr(cfg, "defaults", None) or {}).get("targets"))
            out.append(Acceptance(target=plain, timeout_s=7200) if is_target else Acceptance(cmd=plain, timeout_s=7200))
    return out


def path_checks(cfg) -> list[tuple[list[str], object]]:
    """`[merge] path_checks` as [(globs, Acceptance)]. Entries path_check_problems refuses are left out here (work doctor
    and work team edit name them)."""
    from .taskspec import Acceptance
    out = []
    for item in settings(cfg).get("path_checks") or []:
        if path_check_problems([item]):
            continue
        paths = item["paths"] if isinstance(item["paths"], list) else [item["paths"]]
        spec = {k: v for k, v in item.items() if k in ("cmd", "target", "os", "timeout_s", "unity")}
        spec.setdefault("timeout_s", 3600)
        out.append(([str(p).replace("\\", "/") for p in paths], Acceptance.model_validate(spec)))
    return out


def path_check_problems(raw) -> list[str]:
    """What is wrong with a `[merge] path_checks` list ([] when fine): each entry a table with `paths` (globs) and
    one of `cmd`, `target` or `os`. A misspelt entry would silently check nothing."""
    from .taskspec import Acceptance
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        return ["[merge] path_checks must be a list of { paths = [...], cmd = \"...\" } tables"]
    out = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            out.append(f"[merge] path_checks #{i} must be a table {{ paths = [...], cmd = \"...\" }}")
            continue
        unknown = sorted(set(item) - {"paths", "cmd", "target", "os", "timeout_s", "unity"})
        if unknown:
            out.append(f"[merge] path_checks #{i} has unknown key(s) {', '.join(unknown)}")
        paths = item.get("paths")
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
            out.append(f"[merge] path_checks #{i} needs `paths`: a list of globs")
        try:
            Acceptance.model_validate({k: v for k, v in item.items() if k in ("cmd", "target", "os", "timeout_s", "unity")})
        except Exception as e:
            out.append(f"[merge] path_checks #{i}: {str(e).splitlines()[-1] if str(e) else e}")
    return out


def main_path(repo: str) -> str:
    return f"main/{repo.replace('/', '__')}.json"


def merge_problems(raw) -> list[str]:
    """What is wrong with `[merge] on_red`, `full_check_hosts` and `fix_first_filter` ([] when fine). A misspelt
    `on_red` would silently leave a red main waiting for a person all weekend."""
    if not isinstance(raw, dict):
        return []
    out = []
    on_red = raw.get("on_red")
    if on_red is not None and on_red not in ON_RED:
        out.append(f"[merge] on_red = {on_red!r} is not a setting (use {' or '.join(repr(v) for v in ON_RED)})")
    hosts = raw.get("full_check_hosts")
    if hosts is not None and not (isinstance(hosts, list) and hosts and all(isinstance(h, str) and h.strip() for h in hosts)):
        out.append("[merge] full_check_hosts must be a list of host names, e.g. full_check_hosts = [\"WIN\"] "
                   "(leave it out to let any machine run the full check)")
    hosts = raw.get("hosts")
    if hosts is not None and not (isinstance(hosts, list) and hosts and all(isinstance(h, str) and h.strip() for h in hosts)):
        out.append("[merge] hosts must be a list of host names, e.g. hosts = [\"WIN\"] "
                   "(leave it out to let any machine take the merge queue)")
    if raw.get("start_on_accepted") is not None and not isinstance(raw.get("start_on_accepted"), bool):
        out.append("[merge] start_on_accepted must be true or false")
    tpl = raw.get("fix_first_filter")
    if tpl is not None and not (isinstance(tpl, str) and "{class}" in tpl):
        out.append("[merge] fix_first_filter must be a command with {class} in it, e.g. "
                   "\"dotnet test server --filter FullyQualifiedName~{class}\"")
    return out + mergegate.problems(raw) + testscope.problems(raw)


def start_on_accepted(cfg) -> bool:
    """`[merge] start_on_accepted` (default true): a `depends_on` card may start on the base branch plus the accepted
    commit of a dependency the queue has not merged yet (state.accepted_pin). false: it waits for the merge."""
    return enabled(cfg) and settings(cfg).get("start_on_accepted") is not False


def fix_first(cfg) -> bool:
    return settings(cfg).get("on_red") == "fix_first"


def fix_card(cfg) -> bool:
    """`on_red = "fix_card"`: a red main files its fix card approved and ready, and holds nothing (the module docstring)."""
    return settings(cfg).get("on_red") == "fix_card"


def failing_test_files(clone: Path | None, classes: list[str], git=None) -> list[str]:
    """The files that hold the failing test classes, as paths in the repository ([] when none can be placed, or there is
    no checkout to look in). A pytest id names its file; a .NET class (`Ns.Tests.AuraTests`, `Outer+Nested`) is looked up
    by its declaration among the tracked `.cs` files. Only files that exist are returned: a scope must name real paths."""
    if clone is None or not Path(clone).is_dir():
        return []
    out: dict[str, None] = {}
    for c in classes:
        if _PYTEST_CLASS.match(c):
            path = c.split("::", 1)[0].replace("\\", "/")
            while path.startswith("./"):
                path = path[2:]
            if (Path(clone) / path).is_file():
                out.setdefault(path, None)
            continue
        name = c.rpartition(".")[2].split("+", 1)[0]
        if not re.fullmatch(r"[A-Za-z_]\w*", name):
            continue
        try:
            pattern = f"(class|record|struct)[[:space:]]+{name}([^A-Za-z0-9_]|$)"      # plain POSIX: any git has it
            found = [f.strip() for f in (git or run)(["git", "grep", "-l", "-E", pattern, "--", "*.cs"], cwd=clone,
                                                     check=False, timeout=120).stdout.split("\n") if f.strip()]
        except Exception:
            found = []
        for f in found if len(found) <= 5 else []:       # a name declared in more files than that places nothing
            out.setdefault(f.replace("\\", "/"), None)
    return list(out)


def queue_here(cfg) -> bool:
    """Whether this machine takes the merge queue at all: any machine, unless `[merge] hosts` names some (2026-11-27,
    #67). `full_check_hosts` only says who runs the full check; `hosts` says who merges. A host left out still
    builds, verifies and reviews; it never takes the merge lease."""
    hosts = settings(cfg).get("hosts")
    if not isinstance(hosts, list) or not hosts:
        return True
    return str(cfg.host).strip().lower() in {str(h).strip().lower() for h in hosts}


def full_check_here(cfg) -> bool:
    """Whether this machine runs the full check: any machine, unless `[merge] full_check_hosts` names some. A machine
    `[merge] hosts` leaves out takes no part in the merge queue, so it runs no full check either."""
    if not queue_here(cfg):
        return False
    hosts = settings(cfg).get("full_check_hosts")
    if not isinstance(hosts, list) or not hosts:
        return True
    return str(cfg.host).strip().lower() in {str(h).strip().lower() for h in hosts}


# A red full check that is the machine's fault, not the code's: no agent can fix these from a card.
_ENV_SIGNS = (
    (re.compile(r"docker", re.I), "the output names Docker"),
    (re.compile(r"address already in use|EADDRINUSE|only one usage of each socket address|port \d+ is (?:already )?"
                r"(?:in use|allocated|taken)|failed to bind to address|connection refused", re.I), "the output names a port"),
    (re.compile(r"no such file or directory|could not find a part of the path|cannot find the (?:path|file)|"
                r"DirectoryNotFoundException|(?:path|file|directory)\b.{0,80}\bdoes not exist|"
                r"is not recognized as an internal or external command|command not found", re.I),
     "the output names a missing path"),
)
_SHELL = re.compile(r"&&|\|\||[;|<>`]")
_DOTNET_CLASS = re.compile(r"^[A-Za-z_][\w.+]*$")
_PYTEST_CLASS = re.compile(r"^[\w./\\-]+\.py(?:::[A-Za-z_]\w*)*$")


def environment_reason(text: str) -> str:
    """Why a failing check's output reads as an environment fault ("" when it does not)."""
    for pattern, why in _ENV_SIGNS:
        if pattern.search(text or ""):
            return why
    return ""


def filtered_checks(cmd: str, classes: list[str], template: str | None = None) -> list[str]:
    """One filtered command per failing class, or [] when none can be built: the whole suite is never a card's check.
    `template` (`[merge] fix_first_filter`) is a command with {class}; without it the failing command itself is
    narrowed, which works for a plain `dotnet test ...` and a plain pytest run."""
    cmd = (cmd or "").strip()
    if template:
        ok = "{class}" in template and all(_DOTNET_CLASS.match(c) or _PYTEST_CLASS.match(c) for c in classes)
        return [template.replace("{class}", c) for c in classes] if ok else []
    if not cmd or _SHELL.search(cmd):
        return []
    words = cmd.split()
    if [w.lower() for w in words[:2]] == ["dotnet", "test"] and "--filter" not in words:
        if all(_DOTNET_CLASS.match(c) for c in classes):
            return [f'{cmd} --filter "FullyQualifiedName~{c}"' for c in classes]
        return []
    at = next((i for i, w in enumerate(words)
               if w.lower() in ("pytest", "py.test") or w.lower().endswith(("/pytest", "pytest.exe"))), None)
    if at is not None and all(_PYTEST_CLASS.match(c) for c in classes):
        return [" ".join([*words[:at + 1], c]) for c in classes]
    return []


def scoped_fix(cfg, bad: dict, failed, failed_count) -> tuple[list[str], str]:
    """(filtered commands, "") when a red full check can be handed to an agent as one scoped card, else ([], why not).
    Scoped means: every failing test was named, they sit in at most FIX_FIRST_MAX_CLASSES classes, nothing in the
    output points at the machine (Docker, a port, a missing path), and a filtered command exists for each class."""
    failed = list(failed or [])
    env = environment_reason(str(bad.get("tail") or ""))
    if env:
        return [], f"it looks like this machine's environment, not the code ({env})"
    if not failed:
        return [], "no failing test could be read from the output (a build error, a crash or a timeout)"
    if (failed_count or 0) > len(failed) or len(failed) >= verify.MAX_FAILED_TESTS:
        return [], f"too many tests fail to list them all ({failed_count or len(failed)})"
    classes = list(dict.fromkeys(class_of(n) for n in failed))
    if "" in classes:
        return [], "a failing test has no class or file to filter by"
    if len(classes) > FIX_FIRST_MAX_CLASSES:
        return [], f"{len(classes)} test classes fail (more than {FIX_FIRST_MAX_CLASSES}): not one card's work"
    cmds = filtered_checks(bad.get("cmd") or "", classes, settings(cfg).get("fix_first_filter"))
    if not cmds:
        return [], f"no filtered command can be built from `{str(bad.get('cmd'))[:80]}` (set `[merge] fix_first_filter`)"
    return cmds, ""


def red_hold(cfg, control, repo: str) -> str | None:
    """The Main red card that holds `repo` under `on_red = "fix_first"`: filed scoped and released by the queue, and
    not landed, cancelled or replaced yet. None otherwise (the setting is off, main is green, or the card was only
    proposed). Read from this clone alone."""
    if not fix_first(cfg):
        return None
    red = (read_json(control.root / main_path(repo)) or {}).get("red") or {}
    card = red.get("card")
    if not card or not red.get("hold"):
        return None
    seen = set()
    while card not in seen:
        seen.add(card)
        rec = control.task(card)
        if rec.get("state") == "superseded" and rec.get("superseded_by"):
            card = rec["superseded_by"]              # its correction was accepted: that one holds until it lands
            continue
        return None if rec.get("state") in state.RELEASES_HOLDS else card
    return None


def serves_hold(held: str, key: str, parents, hotfix: bool = False) -> bool:
    """Whether card `key` may run or merge while `held` (a Main red card) holds its repo: the card itself, a card
    whose `fixes` / `corrects` / `integrates` chain leads to it, or a hotfix. `parents(key)` returns the keys a card
    names that way."""
    if hotfix or key == held:
        return True
    seen, todo = set(), [key]
    while todo:
        k = todo.pop()
        if k in seen:
            continue
        seen.add(k)
        for p in parents(k) or []:
            if p == held:
                return True
            todo.append(p)
    return False


def card_parents(card, repo: str) -> list[str]:
    """The keys a card names with `fixes`, `corrects` and `integrates` (the chain serves_hold follows)."""
    if card is None:
        return []
    nums = [card.fixes, card.corrects, *(card.integrates or [])]
    return [f"{repo}#{n}" for n in nums if n is not None]


class MergeQueue:
    def __init__(self, worker):
        self.w = worker
        self.cfg = worker.cfg
        self.control = worker.control
        self.queue = worker.queue
        self.log = worker.log
        if not hasattr(worker, "_setup_held"):
            worker._setup_held = {}                    # {repo: monotonic time}: a queue object lives for one pass only
        self.held_setup: dict[str, float] = worker._setup_held

    def _setup_holds(self, repo: str) -> bool:
        return time.monotonic() < self.held_setup.get(repo, 0)

    # -- selection ---------------------------------------------------------------------------------------
    def open_corrections(self, repo: str) -> dict[str, list[str]]:
        """{original key: [open correction keys]}: cards with `fixes:` or `corrects:` that are not finished yet."""
        from .taskspec import CardError, parse_card
        out: dict[str, list[str]] = {}
        try:
            issues = self.queue.list(repo)
        except Exception:
            return out
        for i in issues:
            # Only a card on the board counts: one with an `fm:` label. 2026-12-13: any open issue whose text parsed
            # with `fixes: N` held card N's merge for good, and anyone who may open an issue can write that text.
            if i.closed or i.state is None:
                continue
            try:
                card = parse_card(i.body)
            except CardError:
                continue
            target = card.fixes if card.fixes is not None else card.corrects
            if target is None or self.control.task(i.key).get("state") in ("merged", "cancelled", "superseded", "done"):
                continue
            out.setdefault(f"{i.repo}#{target}", []).append(i.key)
        return out

    def candidates(self, repo: str, base_head: str | None) -> list[dict]:
        allowed = settings(self.cfg)["accepted_by"]
        out = []
        held = self.open_corrections(repo)
        red = red_hold(self.cfg, self.control, repo)
        for rec in self.control.tasks():
            if rec.get("state") != "accepted" or state.code_repo(rec) != repo:
                continue
            if red and not self._serves(red, rec["key"]):
                self.w._skip_once(rec["key"], "red-hold:" + red, f"merge held: main is red ({red}); fix first (`[merge] on_red`)")
                continue
            wait, moved = self._early_wait(rec)
            if moved:                          # what it was built on is no longer what will land: build it again
                self.log(self._rebuild_accepted(rec, moved))
                continue
            if wait:
                self.w._skip_once(rec["key"], "early:" + wait,
                                  f"merge held: it is built on {wait}, which has not landed yet")
                continue                       # never ahead of the work it contains: that work's own merge checks come first
            if held.get(rec["key"]):
                self.w._skip_once(rec["key"], "held:" + ",".join(held[rec["key"]]),
                                  f"merge held: its correction {', '.join(held[rec['key']])} is still open")
                continue                       # the unfixed original must not land first; the correction brings it in
            by = (rec.get("accepted") or {}).get("by", "")
            who = "lead" if by.startswith("lead:") else "director"
            if who not in allowed:
                continue
            fail = rec.get("merge_failure") or {}
            if fail and fail.get("base") == base_head:
                continue                       # nothing changed since it last failed: wait for the base to move
            fix = fail.get("fix")
            if fix and self._live(fix):
                continue                       # its fix task brings it in; retrying would only repeat the conflict
            out.append(rec)
        prio = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

        def order(rec):
            card = self._card(rec)
            return (prio.get(getattr(card, "effective_priority", "P2"), 2), (rec.get("accepted") or {}).get("at", ""))
        return sorted(out, key=order)

    def _card(self, rec: dict):
        """The card as it was approved, or None (`_card_why` then says why). 2026-12-13: it was parsed from the issue
        as it read on GitHub at that moment, with no look at its approval, so the generate steps and checks of an
        accepted card could be edited by anyone who may edit issues, and ran here on the merged tree."""
        self._card_why = ""
        try:
            return approval.approved_card(self.control, self.queue, rec["key"])[0]
        except Exception as e:
            self._card_why = str(e) or type(e).__name__
            return None

    def pending(self, repo: str) -> list[dict]:
        """Accepted tasks in `repo` the queue may still have to merge, from this clone alone (the tick refreshed it):
        no lease, no fetch and no GitHub call decide whether a pass has anything to do. A task whose recorded merge
        failure has a live fix task (or waits for a sibling's) is left out, as `candidates` would. What is left may
        still turn out to be nothing (a failure whose base has not moved), and then the lease is taken and dropped
        as before.
        2026-11-09: every pass took and dropped the merge lease, two commits per worker per pass; with an empty
        queue that was 14,700 of the control repo's 26,800 commits in five days."""
        allowed = settings(self.cfg)["accepted_by"]
        out = []
        red = red_hold(self.cfg, self.control, repo)
        for rec in self.control.tasks():
            if rec.get("state") != "accepted" or state.code_repo(rec) != repo:
                continue
            if red and not self._serves(red, rec["key"]):
                continue                       # fix first: only the Main red card and what fixes it land meanwhile
            by = (rec.get("accepted") or {}).get("by", "")
            if ("lead" if by.startswith("lead:") else "director") not in allowed:
                continue
            fix = (rec.get("merge_failure") or {}).get("fix")
            if fix and self._live(fix):
                continue
            if self._early_wait(rec)[0]:
                continue                       # built on accepted work that has not landed: nothing to do for it yet
            out.append(rec)
        return out

    def _early_wait(self, rec: dict) -> tuple[str, list[dict]]:
        """(the accepted dependencies this task was built on that have not landed, the ones that moved) for an
        accepted task (state.early_inputs; ("", []) for every other task). The queue merges it only once all have
        landed: its commit contains theirs, so merging it first would bring them in without their own checks on the
        merged result. One that moved (a correction took its place, or it was cancelled) can never land as built."""
        if not state.early_inputs(rec):
            return "", []
        lookup = self.control.task
        moved = state.moved_early_inputs(rec, lookup)
        if moved:
            return "", moved
        return ", ".join(k for k in state.early_inputs(rec) if not state.landed(lookup(k), lookup)), []

    def _rebuild_accepted(self, rec: dict, moved: list[dict]) -> str:
        """An accepted task built on a dependency's accepted commit that is no longer the one that will land: it goes
        back to ready for a new generation on what stands now (as a merge fix is rebased, `_rebase_fix`), with its
        acceptance dropped, at most `max_rebases` times; after that its merge failure says a person is needed."""
        key = rec["key"]
        what = ", ".join(f"{m['key']} (was {str(m.get('built_on'))[:12]}, now "
                         f"{str(m['now'])[:12] if m.get('now') else 'gone'})" for m in moved)
        n, limit = int(rec.get("auto_rebuilds") or 0), int(settings(self.cfg)["max_rebases"])
        repo, _, num = key.rpartition("#")
        if n >= limit:
            if not (rec.get("merge_failure") or {}).get("needs_person"):
                fail = {"kind": "upstream", "detail": f"built on {what}", "at": iso(), "sha": rec["accepted"]["sha"],
                        "needs_person": f"rebuilt {n} times and its dependency moved again (max_rebases {limit})"}
                self.control.set_task_state(key, "accepted", expect=("accepted",), merge_failure=fail)
                self.w._comment(repo, int(num), f"Workcard merge queue: not merged: it was built on {what}, and it was "
                                                f"already rebuilt {n} times. It waits for a person.")
            return f"{key}: built on {what}; rebuilt {n} times already, it waits for a person"
        if not self.control.set_task_state(key, "ready", expect=("accepted",), accepted=None, merge_failure=None,
                                           auto_rebuilds=n + 1, rebuilt_for=moved, rebuilt_by="merge-queue"):
            return f"{key}: no longer accepted; not rebuilt"
        try:
            self.queue.set_state(repo, int(num), "ready")
            self.w._comment(repo, int(num), f"Workcard merge queue: this card was built on {what}. What it was built on "
                                            "will not land as it was, so it runs again on what stands now; its result "
                                            "is reviewed and accepted as before.")
        except Exception as e:
            self.log(f"{key}: rebuilt, but the label/comment waits for the reconciler: {e}")
        return f"{key}: its dependency moved ({what}); back to ready for a new generation"

    def _serves(self, red: str, key: str) -> bool:
        """An accepted task that may land while `red` holds its repo: that card, or one whose `fixes` / `corrects` /
        `integrates` chain (as recorded at claim time: no GitHub call) leads to it."""
        def parents(k):
            r = self.control.task(k)
            return [p for p in [r.get("corrects"), r.get("fixes"), *(r.get("integrates") or [])] if p]
        return serves_hold(red, key, parents)

    # -- one pass ----------------------------------------------------------------------------------------
    def run(self, repo: str) -> list[str]:
        """Merge what can be merged in `repo`. Returns log lines. Holds the repo's merge lease meanwhile, and only
        takes it when something is waiting to be merged (see `pending`)."""
        if self._setup_holds(repo) or not self.pending(repo):
            return []
        lease = f"merge/{repo.replace('/', '__')}"
        if not self.control.take_lease(lease, LEASE_S):
            return []
        done = []
        try:
            with self.holding(lease) as lost:
                clone = self._clone(repo)
                base = self.cfg.repo(repo).base
                for _ in range(settings(self.cfg)["max_per_pass"]):
                    head = self._fetch(clone, base)
                    todo = self.candidates(repo, head)
                    if not todo:
                        break
                    rec = todo[0]
                    msg = self._merge_one(clone, repo, base, rec)
                    done.append(msg)
                    self.log(msg)
                    if lost.is_set() or self._setup_holds(repo) or not self.control.renew_lease(lease, LEASE_S):
                        break
        finally:
            self.control.drop_lease(lease)
        return done

    @contextmanager
    def holding(self, lease: str, every: float | None = None):
        """Keep a lease this machine took alive on a thread of its own for as long as the block runs, as a run's claim
        is. Yields an event that is set when a renewal says the lease is no longer ours; the merge then pushes nothing.
        2026-12-13: the lease lasts 30 minutes and was renewed only between merges, while one card's checks may run for
        two hours. A second machine took it mid-merge, and both filed fix cards for the same failure."""
        lost, stop = threading.Event(), threading.Event()
        self._lease_lost = lost

        def keep():
            while not stop.wait(LEASE_RENEW_S if every is None else every):
                try:
                    if not self.control.renew_lease(lease, LEASE_S):
                        lost.set()
                        return
                except Exception as e:                     # the control repo is away for a moment: the next round tries again
                    self.log(f"could not renew the merge lease {lease}: {type(e).__name__}: {e}")
        t = threading.Thread(target=keep, daemon=True, name=f"lease {lease}")
        t.start()
        try:
            yield lost
        finally:
            stop.set()
            t.join(timeout=30)

    def _git(self, cwd, *args, check=True, timeout=900):
        return run(["git", *args], cwd=cwd, check=check, timeout=timeout)

    def _clone(self, repo: str) -> Path:
        d = self.cfg.home / "merge" / repo.replace("/", "__")
        if not (d / ".git").exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            run(["git", "clone", "-q", self.cfg.repo(repo).clone_url, str(d)], timeout=3600)
            self._git(d, "config", "user.name", f"foreman@{self.cfg.host}")
            self._git(d, "config", "user.email", f"foreman@{self.cfg.host}.local")
        return d

    def _fetch(self, clone: Path, base: str) -> str:
        # --force: a tag that moved on the remote (an acceptance tag of a rebased card) must not fail the whole fetch
        self._git(clone, "fetch", "-q", "--tags", "--force", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        return self._git(clone, "rev-parse", f"origin/{base}").stdout.strip()

    def _ancestor(self, clone, a: str, b: str) -> bool:
        return self._git(clone, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    def _merge_one(self, clone: Path, repo: str, base: str, rec: dict, attempts: int = 3) -> str:
        key, sha = rec["key"], rec["accepted"]["sha"]
        card = self._card(rec)
        trusted = self._trusted_heavy(rec)             # {heavy check: why it need not run on the merged result}
        for _attempt in range(attempts):
            head = self._fetch(clone, base)
            if self._git(clone, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
                self._git(clone, "fetch", "-q", "origin", sha, check=False)           # not on a fetched ref yet
            if self._ancestor(clone, sha, head):
                self._merged(rec, base, head, tested=False)
                return f"{key}: already in {base}; marked merged"
            self._git(clone, "checkout", "-q", "-f", "-B", "fm-merge", f"origin/{base}")
            self._git(clone, "clean", "-qfdx", "-e", ".foreman")
            title = rec.get("title") or key
            by = rec["accepted"].get("by", "")
            m = self._git(clone, "merge", "--no-ff", "-q", "-m",
                          f"Merge {key}: {title}\n\nAccepted {sha} by {by}.\nForeman-Merge: {key}", sha, check=False)
            resolved = []
            if m.returncode != 0:
                files = self._conflicts(clone)
                resolved = self._resolve_derived(clone, card, files)
                if not resolved:
                    self._git(clone, "merge", "--abort", check=False)
                    return self._failed(rec, head, "conflict",
                                        f"conflicts with {base} in: {', '.join(files[:8]) or '(see git)'}", card, files=files)
                self.log(f"{key}: conflict only in generated files ({', '.join(resolved[:4])}); regenerating them")
            waits = self._setup(clone, repo, base)
            if isinstance(waits, str):
                return f"{key}: not merged yet: {waits}"
            stages = [waits] if waits else self._check(clone, card, repo, trusted, key=key)
            note = getattr(self.w, "_note_checks", None)     # a second opinion on this host (suspect.py, #68)
            if note:
                note(clone, "HEAD", key, stages, "merge")
            if self._skip_heavy():                     # passed here: a retry of this commit need not run it again
                for st in stages:
                    if st.get("heavy") and st["status"] in verify.GOOD and st["status"] != "flaky":
                        trusted.setdefault(st["cmd"], f"skipped (passed on an earlier merge attempt onto {head[:12]})")
            heavy_passed = [c for c, why in trusted.items() if "merge attempt" in why]
            bad = [st for st in stages if st["status"] not in OK]
            if bad:
                first = bad[0]
                where = f" ({first['note']})" if first.get("path_check") or first.get("affected_tests") else ""
                tests = mergegate.failing_files(self.cfg, clone, first) if first.get("affected_tests") else []
                return self._failed(rec, head, "checks", f"`{first['cmd']}` {first['status']} on the merged result{where}",
                                    card, files=tests, output=tail(first.get("tail") or "", 20), stages=stages,
                                    heavy_passed=heavy_passed)
            dirty = self._git(clone, "status", "--porcelain", check=False).stdout.strip()
            if dirty:
                return self._failed(rec, head, "checks", "the checks changed files on the merged result (add a generate step)",
                                    card, output=dirty[:800], stages=stages, heavy_passed=heavy_passed)
            merge_sha = self._git(clone, "rev-parse", "HEAD").stdout.strip()
            if getattr(self, "_lease_lost", None) is not None and self._lease_lost.is_set():
                return f"{key}: not merged: this machine no longer holds the merge lease of {repo}; the holder merges it"
            pushed, why = self._push(clone, repo, base, rec, merge_sha, head)
            if pushed:
                self._merged(rec, base, head, tested=True, merge_sha=merge_sha if pushed == "direct" else None, via=pushed,
                             stages=stages)
                return f"{key}: merged into {base} ({pushed}) after its checks passed on the merged result"
            if why == "moved":
                continue                                   # someone pushed meanwhile: merge onto the new head
            return self._failed(rec, head, "push", why, card, stages=stages, heavy_passed=heavy_passed)
        return f"{key}: {base} kept moving; will try again next pass"

    def _setup(self, clone: Path, repo: str, base: str, merged: bool = True) -> dict | str | None:
        """The repo's setup (reposetup.py) in the clone, which was just cleaned. None when it passed. A failure is
        tried once more, then on the base branch alone: when that fails too, the machine or the registry is at fault,
        no card is, and the answer is a text saying so (the repo is left alone for HOLD_S). When only the merged
        result fails (a lock file the merge broke), the answer is the failed stage, treated like a failed check."""
        scope = self.w._merge_scope = ProcessScope()
        bad = self.w.setup_checkout(repo, clone, scope)
        if bad and not scope.stopped:
            bad = self.w.setup_checkout(repo, clone, scope)
        if not bad:
            return None
        if merged and not scope.stopped:
            tested = self._git(clone, "rev-parse", "HEAD").stdout.strip()
            try:
                self._git(clone, "checkout", "-q", "-f", "--detach", f"origin/{base}")
                self._git(clone, "clean", "-qfdx", "-e", ".foreman")
                on_base = self.w.setup_checkout(repo, clone, scope)
            finally:
                self._git(clone, "checkout", "-q", "-f", "-B", "fm-merge", tested)
            if not on_base and not scope.stopped:
                return bad
        self.held_setup[repo] = time.monotonic() + reposetup.HOLD_S
        return (f"the setup of {repo} (`{bad['cmd']}`) fails on {base} as well, so this machine or the registry is at fault; "
                f"trying again in {reposetup.HOLD_S // 60} minutes")

    def _live(self, key: str) -> bool:
        """A task that can still deliver: not merged, done, cancelled or superseded."""
        return self.control.task(key).get("state") not in state.RELEASES_HOLDS

    def _resolve_derived(self, clone: Path, card, files: list[str]) -> list[str]:
        """A conflict only in generated outputs (team `[defaults] derived`, e.g. a manifest.json that every content
        card regenerates) is not a person's problem: take the incoming side, let the generate steps (which _check runs
        next) rebuild the file from the merged sources, and commit the merge. Returns the files resolved, or [] when
        any conflict is real, no generate step would rebuild them, or git refuses (then the caller aborts).
        2026-11-08: one manifest conflict became four merge-fix cards, each stale as soon as a sibling landed."""
        derived = list((self.cfg.defaults or {}).get("derived") or [])
        if not (settings(self.cfg)["resolve_derived"] and derived and files and card is not None):
            return []
        if not all(match_any(f, derived) for f in files):
            return []
        changed = affected.changed_paths(self._git, clone, "HEAD", "MERGE_HEAD") or []
        if not self.w.generate_steps(card, [*card.scope.paths, *changed]):
            return []                                      # nothing would rebuild them: a person must resolve it
        for f in files:
            if self._git(clone, "checkout", "--theirs", "--", f, check=False).returncode != 0:
                self._git(clone, "rm", "-q", "--", f, check=False)        # deleted on the incoming side
            else:
                self._git(clone, "add", "--", f, check=False)
        if self._git(clone, "diff", "--name-only", "--diff-filter=U", check=False).stdout.strip():
            return []
        c = self._git(clone, "-c", "commit.gpgsign=false", "commit", "-q", "--no-edit", "--no-verify", check=False)
        return files if c.returncode == 0 else []

    def _conflicts(self, clone: Path) -> list[str]:
        """The files a merge left in conflict: what a merge fix gets as its scope. By NUL: a name with a space is one file
        (`Assets/My Scene.unity` became two wrong scope entries), and git quotes `blå.md` otherwise."""
        out = self._git(clone, "diff", "--name-only", "-z", "--diff-filter=U", check=False).stdout
        return [f for f in out.split("\0") if f]

    def _sibling_fix(self, rec: dict, files: list[str]) -> str | None:
        """A live merge fix already filed for another accepted task whose conflict touches the same files. A second
        fix for the same files would be resolved against a base the first one is about to change, so this task waits:
        once that fix lands the base moves, and this one is retried against the resolved files."""
        mine = set(files)
        if not mine:
            return None
        for other in self.control.tasks():
            if other["key"] == rec["key"] or other.get("state") != "accepted":
                continue
            of = other.get("merge_failure") or {}
            if of.get("kind") == "conflict" and of.get("fix") and mine & set(of.get("files") or []) \
                    and self._live(of["fix"]):
                return of["fix"]
        return None

    def dry_run(self, repo: str, sha: str, card=None) -> dict:
        """What the merge queue would meet if it merged `sha` now, without merging, checking or pushing anything:
        {status: "already" | "clean" | "derived" | "conflict", files, base}. Run in its own clone, so it never
        disturbs a merge in progress on this machine."""
        base = self.cfg.repo(repo).base
        d = self.cfg.home / "merge-dry" / repo.replace("/", "__")
        if not (d / ".git").exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            run(["git", "clone", "-q", self.cfg.repo(repo).clone_url, str(d)], timeout=3600)
            self._git(d, "config", "user.name", f"foreman@{self.cfg.host}")
            self._git(d, "config", "user.email", f"foreman@{self.cfg.host}.local")
        head = self._fetch(d, base)
        if self._git(d, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            self._git(d, "fetch", "-q", "origin", sha, check=False)
        if self._ancestor(d, sha, head):
            return {"status": "already", "files": [], "base": head}
        self._git(d, "checkout", "-q", "-f", "-B", "fm-dry", f"origin/{base}")
        try:
            m = self._git(d, "merge", "--no-commit", "--no-ff", "-q", sha, check=False)
            if m.returncode == 0:
                return {"status": "clean", "files": [], "base": head}
            files = self._conflicts(d)
            derived = list((self.cfg.defaults or {}).get("derived") or [])
            if files and derived and all(match_any(f, derived) for f in files) and card is not None \
                    and self.w.generate_steps(card, list(card.scope.paths) + files):
                return {"status": "derived", "files": files, "base": head}
            return {"status": "conflict", "files": files, "base": head}
        finally:
            self._git(d, "merge", "--abort", check=False)
            self._git(d, "checkout", "-q", "-f", f"origin/{base}", check=False)

    def _skip_heavy(self) -> bool:
        return str(settings(self.cfg)["heavy_checks"]).strip().lower() == "candidate"

    def _trusted_heavy(self, rec: dict) -> dict[str, str]:
        """{check command: why it need not run again} for checks that already passed on the exact accepted commit:
        in its verification run (the evidence the worker submitted to the control repo), or on an earlier merge
        attempt of that commit. Only Unity-heavy checks are ever skipped (see _check); empty under "always"."""
        if not self._skip_heavy():
            return {}
        sha, out = rec["accepted"]["sha"], {}
        v = rec.get("verified") or {}
        if v.get("sha") == sha and v.get("run_id"):
            res = read_json(self.control.root / "runs" / state.key_path(rec["key"]) / str(v["run_id"]) / "result.json") or {}
            if res.get("tested_sha") == sha and res.get("evidence_valid"):
                for st in res.get("stages") or []:
                    if (st.get("phase") != "generate" and st.get("status") in verify.GOOD and st.get("status") != "flaky"
                            and not st.get("narrowed")):
                        out[st["cmd"]] = f"skipped (passed on candidate {sha[:12]})"
        fail = rec.get("merge_failure") or {}
        if fail.get("sha") == sha:
            for cmd in fail.get("heavy_passed") or []:
                out.setdefault(cmd, f"skipped (passed on an earlier merge attempt onto {str(fail.get('base'))[:12]})")
        return out

    def _check(self, clone: Path, card, repo: str, trusted: dict | None = None, key: str | None = None) -> list[dict]:
        """Run the card's generate steps and checks on the merged tree. A Unity-heavy check named in `trusted` is
        not run: its stage says `skipped` and why. Each check's stage says whether it is heavy. The checks are told
        which card they run for (`key`) and the commit they run on; there is no run here, so no branch, run id or run
        folder (names.CARD_ENV)."""
        if card is None:
            return [{"cmd": "(card unreadable)", "status": "failed",
                     "tail": getattr(self, "_card_why", "") or "the task's card could not be parsed"}]
        changed = affected.changed_paths(self._git, clone, "HEAD^1", "HEAD")      # None: the card's scope decides
        gen_steps, _ = self.w._resolve(self.w.generate_steps(card, [*card.scope.paths, *(changed or [])]))
        checks, missing = self.w.resolve_checks(card, changed=changed)     # the team's checks for these files too
        if missing:
            return [{"cmd": ", ".join(missing), "status": "failed", "tail": f"no command for {self.w.platform}"}]
        about = {"CARD": key, "NUMBER": key.rpartition("#")[2], "REPO": repo} if key else {}
        env = card_env(self.w.scrubbed_env(), about)
        scope = self.w._merge_scope = ProcessScope()     # the worker stops it when it abandons its work
        gate = self.w._check_gate(scope)
        generated = verify.run_stages(gen_steps, clone, env, {}, self.w.redact, scope=scope, gate=gate)
        for st in generated:
            st["phase"] = "generate"
        if any(st["status"] not in verify.GOOD for st in generated):
            return generated
        if self._git(clone, "status", "--porcelain", check=False).stdout.strip():
            self._git(clone, "add", "-A")
            self._git(clone, "-c", "commit.gpgsign=false", "commit", "-q", "--amend", "--no-edit", "--no-verify")
        tested = self._git(clone, "rev-parse", "HEAD", check=False).stdout.strip()     # the commit the checks run on
        env = card_env(env, {**about, "TESTED_SHA": tested})
        trusted = trusted or {}
        skip = {i for i, a in enumerate(checks) if a.unity and a.cmd in trusted}
        to_run = [a for i, a in enumerate(checks) if i not in skip]
        baselines = {a.cmd: verify.read_baseline(self.control.root, repo, a.cmd) for a in to_run}
        ran = iter(verify.run_stages(to_run, clone, env, {k: v for k, v in baselines.items() if v}, self.w.redact,
                                     scope=scope, gate=gate, rerun_failed=self.w.rerun_failed))
        stages = []
        for i, a in enumerate(checks):
            st = {"cmd": a.cmd, "status": "skipped", "note": trusted[a.cmd], "exit_code": None, "duration_s": None,
                  "tail": ""} if i in skip else next(ran)
            st["heavy"] = bool(a.unity)
            stages.append(st)
        now_at = self._git(clone, "rev-parse", "HEAD", check=False).stdout.strip()
        if tested and now_at != tested:                # a check committed or moved HEAD: that commit was never checked
            stages.append({"cmd": "(the commit the checks ran on)", "status": "failed", "exit_code": None, "duration_s": None,
                           "tail": f"a check moved HEAD from {tested[:12]} to {now_at[:12]}: what would be pushed is not "
                                   "what was checked. A check must not commit."})
            self._git(clone, "reset", "-q", "--hard", tested, check=False)
        if all(st["status"] in OK for st in stages):
            # only checks that really ran on the merged result: one skipped as "passed on candidate" did not
            ran_here = {a.cmd for a in to_run}
            stages += self._path_checks(clone, card, changed, ran_here, env, scope, gate)
            if all(st["status"] in OK for st in stages):
                ran_here |= {st["cmd"] for st in stages if st.get("path_check")}
                stages += mergegate.Gate(self, clone, repo, gen_steps, env, scope, gate).run(ran_here)
        return generated + stages

    def _path_checks(self, clone: Path, card, changed: list[str], ran: set, env, scope, gate) -> list[dict]:
        """`[merge] path_checks` whose globs match a file the accepted commit changes, run on the merged result (always:
        never skipped as trusted). A check the card already ran is not run twice. Each stage names its globs."""
        due, why = [], {}
        for globs, a in path_checks(self.cfg):
            hit = next((f for f in changed if match_any(f, globs)), None)
            if hit is None:
                continue
            resolved, missing = self.w._resolve([a])
            if missing:
                return [{"cmd": a.label, "status": "failed", "path_check": globs, "exit_code": None, "duration_s": None,
                         "tail": f"[merge] path_checks: no command for {self.w.platform} (the card changes {hit})"}]
            for r in resolved:
                if r.cmd not in ran and r.cmd not in why:
                    due.append(r)
                    why[r.cmd] = (globs, hit)
        if not due:
            return []
        self.log(f"{getattr(card, 'goal', '')[:40]}: path checks on the merged result: {', '.join(a.cmd for a in due)}")
        out = verify.run_stages(due, clone, env, {}, self.w.redact, scope=scope, gate=gate, rerun_failed=self.w.rerun_failed)
        for st in out:
            globs, hit = why.get(st["cmd"], ([], ""))
            st["path_check"] = globs
            st["note"] = f"[merge] path_checks: the card changes {hit}"
            st["heavy"] = False
        return out

    def _push(self, clone, repo, base, rec, merge_sha, head) -> tuple[str | None, str]:
        mode = settings(self.cfg)["push"]
        if mode in ("direct", "auto"):
            p = self._git(clone, "push", "-q", "origin", f"{merge_sha}:refs/heads/{base}", check=False)
            if p.returncode == 0:
                return "direct", ""
            err = (p.stderr or p.stdout).lower()
            if "non-fast-forward" in err or "fetch first" in err or "rejected" in err and not any(x in err for x in PROTECTED):
                return None, "moved"
            if mode == "direct" or not any(x in err for x in PROTECTED):
                return None, f"push to {base} refused: {tail(p.stderr or p.stdout, 3)}"
        branch = (rec.get("verified") or {}).get("branch")
        if not branch:
            return None, "no branch to open a PR from"
        try:
            if not rec.get("pr"):
                self.queue.open_pr(repo, branch, base, f"#{rec['key'].rpartition('#')[2]} {rec.get('title', '')}",
                                   "Merged by the Workcard merge queue after its checks passed on the merged result.", draft=False)
            if rec.get("pr_superseded"):             # closed under [flow] one_pr_per_job: GitHub merges only an open PR
                self.queue.reopen_pr(repo, rec["pr"], "Workcard: reopened to merge it.")
                self.control.mark_pr_superseded(rec["key"], rec["pr"], None)
            # GitHub merges the pull request onto the base as it is now. The checks ran on a merge onto `head`: when
            # the base has moved since, that is not what was tested, so merge again onto the new head first (the
            # direct push notices this by itself; this path did not, 2026-12-13).
            if self._fetch(clone, base) != head:
                return None, "moved"
            self.queue.merge_pr(repo, branch, rec["accepted"]["sha"])
            return "pr", ""
        except Exception as e:
            return None, f"PR merge refused: {str(e)[-300:]}"

    # -- outcomes ----------------------------------------------------------------------------------------
    def _merged(self, rec, base, head, tested: bool, merge_sha: str | None = None, via: str = "",
                stages: list[dict] | None = None) -> None:
        key = rec["key"]
        checks = _summary(stages)
        if full_checks(self.cfg):
            self._note_merge(state.code_repo(rec), rec, merge_sha)
        from .worker import flaky_checks
        flaky = flaky_checks(stages)
        self.control.set_task_state(key, "merged", expect=("accepted",),
                                    merged={"into": base, "at": iso(), "base": head, "sha": merge_sha,
                                            "tested": tested, "via": via or "ancestry", "checks": checks,
                                            **({"flaky": flaky} if flaky else {})},
                                    merge_failure=None)
        repo, _, n = key.rpartition("#")
        if flaky:
            try:
                self.control.add_flakes(state.code_repo(rec), flaky, key, via="merge")
            except Exception as e:
                self.log(f"{key}: merged, but its flaky tests were not counted: {e}")
        try:
            self.w.resolve_corrected(rec, self._card(rec))
        except Exception as e:
            self.log(f"{key}: merged, but the task it corrects is not resolved yet: {e}")
        try:
            self.queue.set_state(repo, int(n), "merged")
            if tested:
                self.w._comment(repo, int(n), f"Workcard merge queue: merged into `{base}`"
                                              + (f" as `{merge_sha[:12]}`" if merge_sha else " through its PR")
                                              + f", after its checks passed on the merged result (base `{head[:12]}`)."
                                              + _skipped_lines(checks))
        except Exception as e:
            self.log(f"{key}: merged, but the label/comment waits for the reconciler: {e}")

    def _note_merge(self, repo: str, rec: dict, merge_sha: str | None) -> None:
        """Count a merge toward the next full check (main-red detection)."""
        entry = {"key": rec["key"], "title": rec.get("title") or "", "sha": merge_sha or rec["accepted"]["sha"], "at": iso()}

        def mutate(root):
            path = root / main_path(repo)
            cur = read_json(path) or {}
            cur["merges_since"] = [m for m in cur.get("merges_since") or [] if m.get("key") != rec["key"]] + [entry]
            cur["pending"] = int(cur.get("pending") or 0) + 1
            write_json(path, cur)
        try:
            self.control.transact(mutate, f"merge noted {rec['key']}")
        except Exception as e:
            self.log(f"{rec['key']}: merged, but not counted toward the full check: {e}")

    def _failed(self, rec, head, kind, detail, card, files=None, output="", stages=None, heavy_passed=None) -> str:
        key = rec["key"]
        checks = _summary(stages)
        fail = {"kind": kind, "detail": detail, "base": head, "at": iso(), "files": files or [], "output": output[:2000],
                "sha": rec["accepted"]["sha"], "checks": checks, "heavy_passed": heavy_passed or []}
        fix = None
        if kind in ("conflict", "checks") and card is not None and self._is_merge_fix(rec):
            if int(rec.get("rebases") or 0) < int(settings(self.cfg)["max_rebases"]):
                return self._rebase_fix(rec, head, kind, detail)
            fail["needs_person"] = (f"rebased {rec.get('rebases')} times and still does not merge "
                                    f"(max_rebases {settings(self.cfg)['max_rebases']})")
            card = None                                    # no fix of the fix either: it waits on the desk
        prev = (rec.get("merge_failure") or {}).get("fix")
        if prev and not self._live(prev):
            prev = None                                    # its fix was cancelled or superseded: file a fresh one
        sibling = self._sibling_fix(rec, files or []) if kind == "conflict" and not prev else None
        if sibling:
            fail["waits_for"] = sibling
            fail["fix"] = sibling
            detail += f"; {sibling} is already resolving these files, so this waits for it to land"
        elif settings(self.cfg)["fix_tasks"] and kind in ("conflict", "checks") and card is not None and not prev:
            if self.control.task(key).get("state") != "accepted":
                return f"{key}: no longer accepted; no fix task filed"
            fix = self._file_fix(rec, card, detail, files or [], output)
            fail["fix"] = fix
        elif prev:
            fail["fix"] = prev

        def mutate(root):
            r = state.read(root, key)
            if r["state"] != "accepted":
                return False
            r["merge_failure"] = fail
            state.write(root, r, f"merge queue: {kind}")
        self.control.transact(mutate, f"merge failure {key}")
        repo, _, n = key.rpartition("#")
        self.w._comment(repo, int(n), f"Workcard merge queue: not merged: {detail}."
                                      + (f"\n```\n{output}\n```" if output else "")
                                      + _skipped_lines(checks)
                                      + (f"\n\nFix task: {fail['fix']}" if fail.get("fix") else "")
                                      + "\n\nIt is retried when the base branch moves.")
        return f"{key}: not merged ({kind}): {detail}" + (f"; fix task {fail['fix']}" if fail.get("fix") else "")

    def _is_merge_fix(self, rec: dict) -> bool:
        """A task the queue filed to bring another one onto the base (`Merge fix: ...`)."""
        repo, _, n = rec["key"].rpartition("#")
        text = approval.approved_text(self.control, rec["key"])      # the queue's own mark, in the text it approved
        try:
            body = text[1] if text else self.queue.get(repo, int(n)).body or ""
        except Exception:
            return False
        return FIX_MARK in body

    def _rebase_fix(self, rec: dict, head: str, kind: str, detail: str) -> str:
        """A merge fix whose own merge fails gets a new generation on the current base (it integrates the original's
        accepted commit again, now onto this head) instead of a "Merge fix: Merge fix: ..." of its own. The original
        keeps waiting for it."""
        key = rec["key"]
        ok = self.control.set_task_state(key, "ready", expect=("accepted",), accepted=None, merge_failure=None,
                                         rebases=int(rec.get("rebases") or 0) + 1,
                                         rebased={"at": iso(), "onto": head, "kind": kind, "detail": detail[:400],
                                                  "was": rec["accepted"]["sha"]})
        repo, _, n = key.rpartition("#")
        if ok:
            self.queue.set_state(repo, int(n), "ready")
            self.w._comment(repo, int(n), f"Workcard merge queue: this merge fix no longer merges ({detail}). Instead of "
                                          f"filing a fix of the fix, it runs again on the current base `{head[:12]}`; "
                                          "accept the new result as before.")
        return f"{key}: merge fix rebased onto {head[:12]} ({kind}: {detail})"

    def _file_fix(self, rec, card, detail: str, files: list[str], output: str) -> str | None:
        """A pre-approved task that integrates the accepted commit onto the current base and fixes it there."""
        from .taskspec import render_body
        repo, _, n = rec["key"].rpartition("#")
        scope = list(dict.fromkeys(list(card.scope.paths) + files))
        fix = card.model_copy(update={
            "goal": f"Bring #{n} onto the current base branch: {detail}"[:300], "integrates": [int(n)], "fixes": None,
            "after": [], "build_on": None, "depends_on": [], "base": None, "base_from": None, "corrects": None,
            "size": "S", "priority": "P1", "baseline": False, "scope": card.scope.model_copy(update={"paths": scope})})
        notes = (f"{FIX_MARK} {rec['key']} (accepted `{rec['accepted']['sha']}`).\n\n{detail}"
                 + (f"\n\n```\n{output}\n```" if output else "")
                 + "\n\nResolve it on top of the current base branch; the merge queue merges this task, which brings "
                   f"#{n} in with it.")
        title, body = f"Merge fix: {rec.get('title') or rec['key']}"[:80], render_body(fix, notes)
        number = self.queue.create(repo, title, body, ["fm:proposed"])
        try:
            approval.record_written(self.control, self.queue, repo, number, f"merge-queue:{rec['key']}", body, title)
            self.queue.set_state(repo, number, "ready")
        except approval.TextChanged as e:              # edited as it was filed: it stays proposed, a person approves it
            self.log(f"{repo}: the merge fix for {rec['key']} was filed as {repo}#{number} but not released: {e}")
        return f"{repo}#{number}"


class MainCheck:
    """Main-red detection (see the module docstring): the full check on the merged base, every N merges or nightly."""

    def __init__(self, mq: "MergeQueue"):
        self.mq, self.w, self.cfg, self.control, self.queue, self.log = mq, mq.w, mq.cfg, mq.control, mq.queue, mq.log

    def due(self, repo: str, at=None) -> str:
        """Why the full check should run now ("" if not)."""
        from datetime import datetime
        from .worker import schedule_due
        st = settings(self.cfg)
        rec = read_json(self.control.root / main_path(repo)) or {}
        every = int(st.get("full_check_every") or 0)
        pending = int(rec.get("pending") or 0)              # merges since the last run (green or red)
        if every and pending >= every:
            return f"{pending} merge(s) since the last full check"
        nightly = st.get("full_check_at")
        local = at or datetime.now()
        if nightly and schedule_due({"at": str(nightly)}, local) and rec.get("nightly") != local.strftime("%Y-%m-%d"):
            return f"nightly ({nightly})"
        return ""

    def run(self, repo: str, at=None) -> str | None:
        """Run the full check if it is due. Returns a log line, or None when nothing ran."""
        from datetime import datetime
        checks = full_checks(self.cfg) if full_check_here(self.cfg) else []   # `full_check_hosts`: not this machine's job
        why = self.due(repo, at) if checks else ""
        if not why or self.mq._setup_holds(repo):
            return None
        resolved, missing = self.w._resolve(checks)
        if missing:                                     # before touching the clone, and said once
            self.w._skip_once("*", f"full-check:{repo}", f"full check on {repo} skipped: no command for "
                              f"{self.w.platform} in {', '.join(missing)}")
            return None
        lease = f"merge/{repo.replace('/', '__')}"
        if not self.control.take_lease(lease, LEASE_S):
            return None
        try:
            with self.mq.holding(lease):                   # the full check may run for hours: the lease is kept meanwhile
                clone = self.mq._clone(repo)
                base = self.cfg.repo(repo).base
                head = self.mq._fetch(clone, base)
                self.mq._git(clone, "checkout", "-q", "-f", "-B", "fm-main-check", f"origin/{base}")
                self.mq._git(clone, "clean", "-qfdx", "-e", ".foreman")
                waits = self.mq._setup(clone, repo, base, merged=False)
                if waits:                                  # nothing was checked, so nothing is recorded: main is not red
                    return f"full check on {repo} not run: {waits}"
                scope = self.w._merge_scope = ProcessScope()
                stages = verify.run_stages(resolved, clone, self.w.scrubbed_env(), {}, self.w.redact, scope=scope,
                                           gate=self.w._check_gate(scope))
                self.mq._git(clone, "checkout", "-q", "-f", f"origin/{base}", check=False)
            bad = next((st for st in stages if st["status"] not in verify.GOOD), None)
            local = at or datetime.now()
            return self._record(repo, base, head, stages, bad, why, local.strftime("%Y-%m-%d") if why.startswith("nightly") else None)
        finally:
            self.control.drop_lease(lease)

    def _record(self, repo, base, head, stages, bad, why, nightly_day) -> str:
        path = main_path(repo)
        snapshot = read_json(self.control.root / path) or {}
        since = list(snapshot.get("merges_since") or [])
        pending_now = int(snapshot.get("pending") or 0)
        red = snapshot.get("red") or {}
        card = red.get("card") or snapshot.get("open_card")
        if card and self.control.task(card).get("state") in state.RELEASES_HOLDS:
            card = None                                      # that one is finished: a new failure needs a new card
        hold = bool(card and red.get("hold") and red.get("card") == card)   # fix first: it keeps holding while red
        failed, failed_count = failed_tests(stages)
        try:
            if bad:
                detail = f"`{bad['cmd']}` {bad['status']} on {base} at {head[:12]}"
                if card:
                    r, _, n = card.rpartition("#")
                    self.w._comment(r, int(n), f"Workcard: {base} is still red: {detail} ({why}).\n\n"
                                               + _failing_lines(failed, failed_count) + "\n\n"
                                               + _merge_lines(since) + f"\n```\n{tail(bad.get('tail') or '', 20)}\n```")
                else:
                    card, hold = self._file_red(repo, base, head, bad, since, failed, failed_count)
            elif card:
                card = self._resolve_green(card, base, head)
        except Exception as e:                               # the run is recorded regardless: no rerun every pass
            self.log(f"full check on {repo}: could not update the Main red card: {type(e).__name__}: {e}")

        def mutate(root):
            cur = read_json(root / path) or {}
            done = {m.get("key") for m in since}
            cur["merges_since"] = [m for m in cur.get("merges_since") or [] if bad or m.get("key") not in done]
            cur["pending"] = max(0, int(cur.get("pending") or 0) - pending_now)   # merges during the run still count
            cur["last_run"] = {"sha": head, "at": iso(), "why": why, "ok": not bad, "host": self.cfg.host,   # 2026-11-25f: the dashboard says where it ran
                               "checks": [{"cmd": st["cmd"], "status": st["status"]} for st in stages]}
            if bad:                                          # which tests: what a fix card is scoped from
                cur["last_run"].update(failed_tests=failed, failed_count=failed_count)
            if nightly_day:
                cur["nightly"] = nightly_day
            if bad:
                cur["red"] = {"since": (cur.get("red") or {}).get("since") or iso(), "sha": head, "check": bad["cmd"],
                              "card": card, **({"hold": True} if hold and card else {})}
            else:
                cur["last_green"] = {"sha": head, "at": iso()}
                cur["red"] = None
            cur["open_card"] = card                          # a red card still being worked on is reused, never doubled
            write_json(root / path, cur)
        self.control.transact(mutate, f"full check {repo}: {'red' if bad else 'green'}")
        return (f"full check on {repo} ({why}): RED, {bad['cmd']} {bad['status']}" + (f"; card {card}" if card else "")
                if bad else f"full check on {repo} ({why}): green at {head[:12]}")

    def _resolve_green(self, card: str, base: str, head: str) -> str | None:
        """The check passes again: a Main red card nobody is working on is cancelled (resolved); one in progress or
        delivered is told and kept, so a later failure goes to it instead of a second card. Returns the card still
        open, or None."""
        r, _, n = card.rpartition("#")
        st = self.control.task(card).get("state")
        if st in (None, "ready", "blocked"):
            ok, _ = self.control.cancel(card, f"{base} is green again at {head[:12]}")
            if ok:
                self.queue.set_state(r, int(n), "cancelled")
                self.w._comment(r, int(n), f"Workcard: the full check passed on {base} at {head[:12]}; {base} is green "
                                           "again, so this card is resolved (cancelled).")
                return None
        self.w._comment(r, int(n), f"Workcard: the full check passed on {base} at {head[:12]}; {base} is green again.")
        return card

    def _file(self, repo, base, head, bad, since, failed=(), failed_count=None) -> str:
        return self._file_red(repo, base, head, bad, since, failed, failed_count)[0]

    def _file_red(self, repo, base, head, bad, since, failed=(), failed_count=None) -> tuple[str, bool]:
        """One P0 card for the failing check on the base branch. Returns (its key, whether it holds the repo).

        As a proposal (the default): it lists the failing tests and is left for the director to split, never released
        here, because as filed its check is the whole suite and its scope every merged card's.
        With `on_red = "fix_card"` and a failure that can be scoped: the same filtered card, approved and ready, scoped
        to the failing tests' files (`_fix_card_scope`), and nothing is held for it.
        With `on_red = "fix_first"` and a failure that can be scoped (scoped_fix): its checks are one filtered command
        per failing class, the queue approves it as MERGE_QUEUE_APPROVER and it goes to ready; the repo is held for it
        (red_hold). A failure that cannot be scoped is the proposal above, and the person is told (notify.stalled)."""
        from .taskspec import TaskCard, render_body
        paths = []
        for m in since:
            c = self.mq._card({"key": m["key"]})
            paths += list(c.scope.paths) if c else []
        paths = list(dict.fromkeys(paths)) or ["**"]
        first = fix_first(self.cfg)
        mode = "fix_first" if first else "fix_card" if fix_card(self.cfg) else ""
        cmds, why_not = scoped_fix(self.cfg, bad, failed, failed_count) if mode else ([], "")
        if cmds and first:
            return self._file_scoped(repo, base, head, bad, since, failed, failed_count, paths, cmds)
        if cmds:
            return self._file_scoped(repo, base, head, bad, since, failed, failed_count,
                                     self._fix_card_scope(repo, failed, since, paths), cmds, hold=False)
        card = TaskCard(goal=f"Make `{bad['cmd']}` pass on {base} again: it fails on {base} at {head[:12]}"[:300],
                        acceptance=[{"cmd": bad["cmd"], "timeout_s": 7200}], scope={"paths": paths}, priority="P0",
                        size="M", preflight=False, publish=(self.cfg.defaults or {}).get("publish"))
        notes = (f"Filed by the merge queue's full check: `{bad['cmd']}` {bad['status']} on `{base}` at `{head}`. "
                 f"Fix the cause on {base}; do not skip, weaken or delete the check.\n\n"
                 "This card is a proposal and is not approved: as filed, its check is the whole suite and its scope is "
                 "every card merged since the last green run. Director: do not approve it as it is. Split it into "
                 "cards scoped to the failing tests below (one per class or cause, each with a filtered check), then "
                 "cancel this one; it is also cancelled when the full check passes again.\n\n"
                 + (f"`[merge] on_red = \"{mode}\"` did not release it: {why_not}.\n\n" if mode else "")
                 + _failing_lines(failed, failed_count) + "\n\n" + _merge_lines(since)
                 + f"\n\n```\n{tail(bad.get('tail') or '', 30)}\n```")
        number = self.queue.create(repo, f"Main red: {bad['cmd']}"[:80], render_body(card, notes), ["fm:proposed"])
        key = f"{repo}#{number}"
        self.log(f"{repo}: {base} is red ({bad['cmd']}); proposed {key} for the director to split (not approved)"
                 + (f"; not fixed first: {why_not}" if first else f"; no fix card released: {why_not}" if mode else ""))
        if mode:
            self.w.notify_main_red(repo, key, base, why_not)
        return key, False

    def _fix_card_scope(self, repo: str, failed, since: list[dict], merged_paths: list[str]) -> list[str]:
        """The scope of a `fix_card` Main red card: the files of the failing tests, plus the scopes of the cards merged
        since the last green run when there are at most FIX_CARD_SUSPECT_MERGES of them (the likely cause). When no
        failing test can be placed in the merge clone, `merged_paths` as before (every merged card's scope, or `**`).
        2026-11-26: main had been red since 10 Nov, so "every card merged since the last green run" was most of the
        repository; a card with that scope keeps every overlapping card from being claimed, which is a hold by
        another name, and its agent has no idea where to look."""
        clone = self.cfg.home / "merge" / repo.replace("/", "__")
        tests = failing_test_files(clone, list(dict.fromkeys(class_of(n) for n in failed)), git=run)
        if not tests:
            return merged_paths
        suspects = merged_paths if 0 < len(since) <= FIX_CARD_SUSPECT_MERGES and merged_paths != ["**"] else []
        return list(dict.fromkeys([*tests, *suspects]))

    def _file_scoped(self, repo, base, head, bad, since, failed, failed_count, paths, cmds,
                     hold: bool = True) -> tuple[str, bool]:
        """The Main red card with filtered checks only, approved by the queue and released. `hold` (fix first): the
        repo waits for it; without it (fix card) nothing does. Should the release fail, the card stays a proposal and
        holds nothing."""
        from .taskspec import TaskCard, render_body
        classes = list(dict.fromkeys(class_of(n) for n in failed))
        card = TaskCard(goal=(f"Make the tests failing on {base} pass again: `{bad['cmd']}` fails at {head[:12]} in "
                              f"{', '.join(classes)}")[:300],
                        acceptance=[{"cmd": c, "timeout_s": 1800} for c in cmds], scope={"paths": paths}, priority="P0",
                        size="M", preflight=False, publish=(self.cfg.defaults or {}).get("publish"))
        waits = ("Until this card lands or the full check passes again, workers start nothing else in this repository "
                 "and the queue merges nothing else, except corrections of this card and `hotfix: true` cards."
                 if hold else
                 "Nothing waits for this card: the rest of the board is built and merged meanwhile. Its scope is "
                 "narrow on purpose (the failing tests' own files"
                 + (", and what the cards merged since the last green run touched" if len(paths) > len(
                     [p for p in paths if "*" not in p]) else "")
                 + "). If the cause lies in a file outside the scope, do not work around it in the tests: name the "
                   "file in your notes and stop, and the team lead adds it to the scope.")
        notes = (f"Filed and released by the merge queue's full check (`[merge] on_red = "
                 f"\"{'fix_first' if hold else 'fix_card'}\"`): `{bad['cmd']}` "
                 f"{bad['status']} on `{base}` at `{head}`. Fix the cause on {base}; do not skip, weaken or delete a "
                 "test.\n\n"
                 "Its checks are the failing test classes only, each filtered; never run the whole suite here (the merge "
                 f"queue's full check does that afterwards). {waits}\n\n"
                 + _failing_lines(failed, failed_count) + "\n\n" + _merge_lines(since)
                 + f"\n\n```\n{tail(bad.get('tail') or '', 30)}\n```")
        title, body = f"Main red: {bad['cmd']}"[:80], render_body(card, notes)
        number = self.queue.create(repo, title, body, ["fm:proposed"])
        key = f"{repo}#{number}"
        try:
            approval.record_written(self.control, self.queue, repo, number, approval.MERGE_QUEUE_APPROVER + repo, body, title)
            self.queue.set_state(repo, number, "ready")
        except Exception as e:
            self.log(f"{repo}: {base} is red ({bad['cmd']}); {key} was filed but could not be released "
                     f"({type(e).__name__}: {e}); it stays a proposal")
            return key, False
        self.log(f"{repo}: {base} is red ({bad['cmd']}); {key} is released with {len(cmds)} filtered check(s) and "
                 + ("everything else in the repo waits for it (`[merge] on_red = \"fix_first\"`)" if hold else
                    f"nothing waits for it (`[merge] on_red = \"fix_card\"`; scope: {', '.join(paths[:6])})"))
        return key, hold


def failed_tests(stages: list[dict] | None) -> tuple[list[str], int | None]:
    """The failing tests the full check named (from a test report or the runner's own lines: verify.failing_tests),
    at most verify.MAX_FAILED_TESTS of them, and how many failed (None when nothing says). Never raises: a stage
    that names none, or carries something unexpected, adds nothing."""
    names: dict[str, None] = {}
    count, counted = 0, False
    for st in stages or []:
        if not isinstance(st, dict) or st.get("status") in verify.GOOD:
            continue
        found = st.get("failures")
        found = [str(n).strip() for n in found if n and str(n).strip()] if isinstance(found, (list, tuple)) else []
        if not found and isinstance(st.get("tail"), str):
            found = verify.failing_tests(st["tail"])
        for n in found:
            names.setdefault(n[:300], None)
        reported = st.get("failed_count")
        if isinstance(reported, int) and not isinstance(reported, bool) and reported >= len(found):
            count, counted = count + reported, True
        elif found:
            count, counted = count + len(found), True
    kept = list(names)[:verify.MAX_FAILED_TESTS]
    return kept, (max(count, len(kept)) if counted else None)


def class_of(name: str) -> str:
    """What a failing test is grouped under: `Ns.Class` of `Ns.Class.Method(x: 1)`, `tests/x.py` or
    `tests/x.py::TestY` of a pytest id, "" when the name has neither form."""
    if "::" in name:
        return name.split("[", 1)[0].rpartition("::")[0]
    return name.split("(", 1)[0].rpartition(".")[0]


def _failing_lines(failed, failed_count=None) -> str:
    """The failing tests grouped by class, for the Main red card and its comments."""
    failed = list(failed or [])
    if not failed:
        return ("Failing tests: none could be read from the check's output (a build error, a crash or a timeout, or "
                "a runner Workcard does not know); the output is below.")
    groups: dict[str, list[str]] = {}
    for name in failed:
        groups.setdefault(class_of(name), []).append(name)
    total = failed_count if failed_count and failed_count > len(failed) else len(failed)
    more = f" (the first {len(failed)} are listed)" if total > len(failed) or len(failed) >= verify.MAX_FAILED_TESTS else ""
    out = [f"Failing tests: {total} in {len(groups)} class(es){more}:"]
    for cls, names in groups.items():
        out.append(f"- `{cls or '(no class)'}` ({len(names)})")
        out += [f"  - `{n}`" for n in names]
    return "\n".join(out)


def _merge_lines(since: list[dict]) -> str:
    if not since:
        return "No merges by the queue since the last green run (the cause may be a direct push)."
    return "Merges since the last green run:\n" + "\n".join(
        f"- {m['key']} {m.get('title') or ''}".rstrip() + (f" (`{str(m.get('sha'))[:12]}`)" if m.get("sha") else "")
        for m in since)


def _summary(stages: list[dict] | None) -> list[dict]:
    """What the merge record keeps of each check: its command and status, and for a skip, why."""
    return [{"cmd": st["cmd"], "status": st["note"] if st["status"] == "skipped" else st["status"]}
            for st in stages or [] if st.get("phase") != "generate"]


def _skipped_lines(checks: list[dict]) -> str:
    lines = [f"- `{c['cmd']}`: {c['status']}" for c in checks if c["status"].startswith("skipped")]
    return ("\n\nNot run again on the merged result:\n" + "\n".join(lines)) if lines else ""

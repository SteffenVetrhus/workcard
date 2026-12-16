"""A team lead's amendment of a blocked card (the triage action `amend`, 2026-11-26).

Five of seven escalations in one day were blocks where the lead had already named the exact fix to the CARD, not to
the code: a check the worker's machine cannot run (`grep ...` on Windows, `python -m pytest` with no pytest) or a
file the fix needs that `scope.paths` does not hold. A lead may now fix exactly that, once per card
(`[studio] lead_amends`, default 1), inside its own team's `paths`:

    work triage amend --note "<why>" --replace-check "<exact old cmd>" "<new cmd>" --add-scope <path>

Everything here is pure: `plan` validates one amendment against the card, the team and the studio and returns the
amended card, or the reason it is refused. The worker (`_lead_triage`) applies it and turns a refusal into
`escalate`. What a lead can never do with it: add or remove a check, replace a check with one that cannot fail or
proves nothing, run an unfiltered suite `[cards] forbid_acceptance` refuses, add a glob, a path outside its team's
area, a path on a `high_risk` list (the studio's person-only list) or a path the card forbids.
"""
from __future__ import annotations

import re
import shlex

from . import taskspec
from .util import match_any

MAX_SCOPE_ADD = 8
DEFAULT_AMENDS = 1
NEVER_FAILS = re.compile(r";\s*exit\s+0\b|\|\|\s*(true|exit\s+0)\b")      # the same rule as taskspec.lint
NOOP_WORDS = ("true", ":", "echo", "rem", "write-host", "write-output", "cd", "pwd", "ls", "dir")
ONLY_ASKS = ("--version", "-version", "-v", "--help", "-h", "/?")       # a program asked only who it is
GLOB_CHARS = "*?["
# What brings in something from outside the repository, or hides what runs. A replacement check runs with the worker's
# account, and the session that writes it read the builder's output first; none of these is how a check is repaired.
FETCHES = re.compile(r"(?i)\b(curl|wget|invoke-webrequest|iwr|invoke-restmethod|irm|invoke-expression|iex|"
                     r"start-bitstransfer|downloadstring|downloadfile|certutil|bitsadmin|ncat|nc|netcat|ssh|scp|sftp|"
                     r"ftp|telnet|base64)\b|\b[a-z][a-z0-9+.-]*://|net\.webclient|-enc(odedcommand)?\b")
_HARMLESS_REDIRECT = re.compile(r"\b[12]>&[12]\b|\b2>\s*(/dev/null|nul)\b|>\s*(/dev/null|nul)\b", re.I)


_IN_FOLDER = re.compile(r"^cd\s+(?![/\\~]|[A-Za-z]:)(?!\S*\.\.)[\w./\\-]+\s*&&\s*")     # `cd server && ...`, inside the repo


def one_command(cmd: str) -> bool:
    """Whether `cmd` is one command: nothing chained (`;`, `&&`, `||`), piped, substituted (`` ` ``, `$(`), or
    redirected to or from a file. Quoted text is not looked at, so `dotnet test --filter "A|B"` is one command;
    `2>&1`, a redirect to the null device and a leading `cd <folder in the repository> &&` are let through."""
    rest = _HARMLESS_REDIRECT.sub(" ", _IN_FOLDER.sub("", cmd.strip()))
    if "`" in rest or "$(" in rest or "\n" in rest or "\r" in rest:
        return False
    try:
        lex = shlex.shlex(rest, posix=True, punctuation_chars=";&|<>()")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return False
    return not any(t and set(t) <= set(";&|<>()") for t in tokens)


def clean(raw) -> dict | None:
    """The amendment of a triage file as {"checks": [{"replace", "with"}], "scope_add": [paths]}, or None when it is
    not one (the file may be written by an agent whose sandbox cannot run `work`)."""
    if not isinstance(raw, dict):
        return None
    checks, paths = raw.get("checks") or [], raw.get("scope_add") or []
    if not isinstance(checks, list) or not isinstance(paths, list):
        return None
    out = {"checks": [], "scope_add": []}
    for c in checks:
        if not isinstance(c, dict) or not isinstance(c.get("replace"), str) or not isinstance(c.get("with"), str):
            return None
        out["checks"].append({"replace": c["replace"], "with": c["with"]})
    for p in paths:
        if not isinstance(p, str):
            return None
        out["scope_add"].append(p)
    return out


def is_noop(cmd: str) -> bool:
    """True when a command checks nothing: every part of it is `true`, `echo ...`, `exit 0`, `git status` or
    `git diff --check`."""
    segments = [s for s in taskspec._SEGMENT.split(cmd.strip()) if s.strip()]
    if not segments:
        return True
    for seg in segments:
        toks = [t.lower() for t in taskspec._tokens(seg)]
        if not toks:
            continue
        if toks[0] in NOOP_WORDS or toks[:2] == ["exit", "0"] or toks == ["exit"]:
            continue
        if toks[0] == "git" and (toks[1:2] in (["status"], ["restore"]) or toks[1:] == ["diff", "--check"]):
            continue
        if len(toks) > 1 and all(t in ONLY_ASKS for t in toks[1:]):      # `git --version`, `dotnet --help`
            continue
        if toks[0] in ("test", "[") and len([t for t in toks[1:] if t != "]"]) == 3 and toks[1] == toks[3] \
                and toks[2] in ("=", "==", "-eq"):                         # `test 1 = 1`
            continue
        if len(toks) == 3 and toks[1] == "-c" and toks[2].strip(" ;") in ("pass", "", "0", "none", "true"):
            continue                                                       # `python -c pass`
        return False
    return True


def _norm(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def scope_problem(path: str, card, team, high_risk: list[str], paths: list[str] | None = None, where: str = "") -> str:
    """Why this path may not be added to the card's scope by the team's lead, or "". `paths` (named `where`) widens
    the area a path may lie in beyond the team's own: the automatic director's reach is every team's paths
    (director.py); the other rules are the same for both."""
    area = list(getattr(team, "paths", None) or []) if paths is None else list(paths)
    raw = path.strip()
    p = _norm(raw)
    if not p:
        return "an empty scope path"
    shown = f"`{p[:120]}`"
    if any(ch in p for ch in GLOB_CHARS):
        return f"{shown} is a glob: only literal file paths may be added"
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or raw.startswith("\\"):
        return f"{shown} is an absolute path: give a repository-relative file path"
    if ".." in p.split("/"):
        return f"{shown} contains `..`"
    if p.endswith("/") or "," in p:
        return f"{shown} is not one literal file path"
    if not area or not match_any(p, area):
        return f"{shown} is outside {where or ('the ' + team.name + ' team' + chr(39) + 's paths')}"
    risky = list(high_risk or []) + list(getattr(team, "high_risk", []) or [])
    if risky and match_any(p, risky):
        return f"{shown} is on the high_risk list: only a person may put it in a card's scope"
    if card.scope.forbid and match_any(p, card.scope.forbid):
        return f"{shown} is forbidden by the card's scope.forbid"
    return ""


def check_problem(cmd: str, cfg) -> str:
    """Why this command may not replace a check, or "". The rules a card's check meets when the card is filed
    (`[cards] forbid_acceptance`), the lint rule for a check that can never fail, and no command that checks nothing."""
    shown = f"`{cmd.strip()[:80]}`"
    if not cmd.strip():
        return "the new check is empty"
    if NEVER_FAILS.search(cmd):
        return f"the new check {shown} ends in `exit 0` or `|| true`: it can never fail"
    if is_noop(cmd):
        return f"the new check {shown} checks nothing"
    table = getattr(cfg, "cards", None)
    if taskspec.cards_problems(table):
        return "team.toml [cards] is not valid, so the new check cannot be validated"
    try:
        probe = taskspec.TaskCard.model_construct(acceptance=[taskspec.Acceptance(cmd=cmd)])
    except Exception as e:
        return f"the new check {shown} is not a valid check ({_first(e)})"
    refused = taskspec.forbidden_acceptance(probe, cfg)
    if refused:
        return refused[0]
    # 2026-12-13: any command was taken (`curl ... | sh && pytest ...` passed), and it was then approved as
    # `lead:<team>` and run by a worker. A replacement repairs one check: it is one command, and it brings in nothing.
    if not one_command(cmd):
        return (f"the new check {shown} is more than one command (chained, piped, substituted or redirected): a "
                "replacement is a single command; escalate if the card needs more")
    if FETCHES.search(cmd):
        return (f"the new check {shown} fetches from outside the repository or hides what it runs "
                f"(`{FETCHES.search(cmd).group(0)}`): a person writes such a check; escalate")
    return ""


def _first(e: Exception) -> str:
    errors = getattr(e, "errors", None)
    if callable(errors):
        try:
            return "; ".join(str(x.get("msg")) for x in errors())[:300]
        except Exception:
            pass
    return (str(e).splitlines() or [type(e).__name__])[0][:300]


def plan(cfg, team, card, amendment, high_risk: list[str] | None = None, area: list[str] | None = None,
         where: str = "", allow_empty: bool = False):
    """(amended card, [what changed, one line each], "") or (None, [], why it is refused).

    Checks are replaced in place (same position, same `timeout_s` and other fields), so their number never changes.
    Scope paths the card already covers are left out without a word. `area`/`where` are scope_problem's wider
    area; `allow_empty` lets an amendment with no check and no new path through unchanged (the automatic director's
    amendment may only move the team or the host: director.plan refuses one that changes nothing at all)."""
    am = clean(amendment)
    if am is None:
        return None, [], "the amendment is not readable (checks: [{replace, with}], scope_add: [paths])"
    if not am["checks"] and not am["scope_add"] and not allow_empty:
        return None, [], "the amendment names no check to replace and no path to add"
    acceptance = [a.model_copy(deep=True) for a in card.acceptance]
    changes, replaced = [], set()
    for c in am["checks"]:
        old, new = c["replace"], c["with"].strip()
        at = next((i for i, a in enumerate(acceptance) if i not in replaced and a.cmd is not None and a.cmd == old), None)
        if at is None:
            return None, [], (f"`{old.strip()[:80]}` is not a check command on the card (a check is replaced by its "
                              "exact `cmd`; a `target` check cannot be replaced)")
        why = check_problem(new, cfg)
        if why:
            return None, [], why
        if new == old.strip():
            return None, [], f"the new check `{new[:80]}` is the check it replaces"
        acceptance[at] = acceptance[at].model_copy(update={"cmd": new})
        replaced.add(at)
        changes.append(f"check `{old}` → `{new}`")
    given = list(dict.fromkeys(_norm(p) for p in am["scope_add"]))
    if len(given) > MAX_SCOPE_ADD:
        return None, [], f"{len(given)} scope paths given: at most {MAX_SCOPE_ADD} may be added"
    paths, seen = list(card.scope.paths), set()
    for raw in am["scope_add"]:
        p = _norm(raw)
        if p in seen:
            continue
        seen.add(p)
        why = scope_problem(raw, card, team, list(high_risk or []), area, where)
        if why:
            return None, [], why
        if match_any(p, paths):
            continue                                   # already in scope
        paths.append(p)
        changes.append(f"scope + `{p}`")
    if not changes and not allow_empty:
        return None, [], "the amendment changes nothing (every path is already in the card's scope)"
    if len(acceptance) != len(card.acceptance):
        return None, [], "the number of checks changed"
    try:
        data = card.model_dump()
        data["acceptance"] = [a.model_dump() for a in acceptance]
        data["scope"] = {**data["scope"], "paths": paths}
        new_card = taskspec.TaskCard.model_validate(data)
        new_card = taskspec.parse_card(taskspec.render_body(new_card))     # as the worker will read it back
    except Exception as e:
        return None, [], f"the amended card is not a valid card ({_first(e)})"
    if len(new_card.acceptance) != len(card.acceptance):
        return None, [], "the number of checks changed"
    return new_card, changes, ""


def notes_line(team, day: str, changes: list[str]) -> str:
    """The one line an amendment appends to the card's notes."""
    return f"Amended by the {team.name} lead on {day}: {'; '.join(changes)}"


def from_args(replace_check, add_scope) -> dict:
    """The `amend` entry of triage.json from the CLI's `--replace-check OLD NEW` and `--add-scope PATH` options."""
    return {"checks": [{"replace": old, "with": new} for old, new in (replace_check or [])],
            "scope_add": [p for p in (add_scope or [])]}


_AMEND_LINE = re.compile(r"(?:work|workcard|fm)\s+triage\s+amend\s+(--[^\n]*)$", re.M)


def parse_command(text: str):
    """(note, amendment, position) of the last `work triage amend --note "..." [--replace-check "old" "new"]...
    [--add-scope path]...` line in a lead's output (a cloud lead, or one whose sandbox cannot run `work`), or None."""
    found = list(_AMEND_LINE.finditer(text or ""))
    for m in reversed(found):
        line = re.sub(r"""(?:(?<=["'])\.|[`*_]+\.?)?[\s`*_]*$""", "", m.group(1))
        try:
            toks = shlex.split(line, posix=True)
        except ValueError:
            continue
        note, checks, paths, i, ok = None, [], [], 0, True
        while i < len(toks) and ok:
            t = toks[i]
            if t == "--note" and i + 1 < len(toks):
                note, i = toks[i + 1], i + 2
            elif t == "--replace-check" and i + 2 < len(toks):
                checks.append((toks[i + 1], toks[i + 2]))
                i += 3
            elif t == "--add-scope" and i + 1 < len(toks):
                paths.append(toks[i + 1])
                i += 2
            else:
                ok = False
        if not ok or note is None or not (checks or paths):
            continue
        if re.fullmatch(r"\s*<[^>]*>\s*", note):       # the brief's own `--note "<...>"` example
            continue
        return note.strip(), from_args(checks, paths), m.start()
    return None

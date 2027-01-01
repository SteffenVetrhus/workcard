"""Affected-test selection: run only the tests a card's change can reach, on cards that opt in.

    [tests]
    narrow = false                       # team default; a card sets `narrow_checks: true|false` to override
    full_on = ["server/src/Northwind.Contracts/**", "**/*.csproj", "Directory.Build.props"]   # any of these -> full
    ignore = ["docs/**", "**/*.md"]      # changes that reach no test (they need no selection)

    [[tests.select]]
    paths = ["server/src/Northwind.Sim/**", "server/tests/Northwind.Sim.Tests/**"]
    dotnet_filter = "FullyQualifiedName~Northwind.Sim"

    [[tests.select]]
    paths = ["tools/**"]
    pytest = ["tools/tests"]

At verify time, for an opted-in card, the worker lists the card's own changes (`git diff --no-renames base..tested`).
A check is narrowed only when all of these hold, else it runs exactly as the card wrote it:

  - the merge queue is on (it reruns every card's checks as written on the merged result, so the full suite still
    runs before anything lands; `full_check` and `full_check_at` stay full too);
  - the card is not a baseline or integration run, and `[tests]` has no errors (`work doctor` names them);
  - no changed path matches `full_on`;
  - every changed path that is not in `ignore` matches a `[[tests.select]]` entry that has a selection for this
    runner (a `.cs` change matched only by a `pytest` entry leaves `dotnet test` full);
  - the command is one plain `dotnet test ...` (no `--filter` or `--` of its own) or `pytest ...` /
    `python -m pytest ...` / `uv run pytest ...` whose arguments Workcard can read, with no shell operators.

`dotnet test <args>` gets ` --filter "<f1>"` (several filters: `(f1)|(f2)`); pytest's path arguments are replaced by
the selected paths that lie inside them. Filters and paths come only from team.toml, never from test output, and are
checked against a strict character set (no spaces, quotes, `%`, `$`, `^`, backticks or `;`), so the command reads the
same in cmd.exe, PowerShell and sh.
"""
from __future__ import annotations

import re
from pathlib import Path

from .util import match_any

FILTER_OK = re.compile(r"[A-Za-z0-9_.~=!&|()]+")
PYTEST_PATH_OK = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:-]*")
SHELL_OPS = re.compile(r"[&|;<>^%$`\"'()\n\r]")
KEYS = {"narrow", "full_on", "ignore", "select"}
SELECT_KEYS = {"name", "paths", "dotnet_filter", "pytest"}
KINDS = ("dotnet", "pytest")
# pytest options whose value is the next argument (a value that looks like a path must not be taken for a test path)
PYTEST_VALUE_OPTS = {"-n", "-k", "-m", "-p", "-c", "-o", "-W", "--rootdir", "--confcutdir", "--basetemp", "--junitxml",
                     "--junit-xml", "--cov", "--cov-report", "--cov-config", "--deselect", "--ignore", "--ignore-glob",
                     "--maxfail", "--durations", "--tb", "--log-level", "--timeout", "--dist", "--import-mode",
                     "--override-ini", "--capture", "--reruns", "--color", "--html", "-r"}


def settings(cfg) -> dict:
    raw = getattr(cfg, "tests", None) or {}
    return raw if isinstance(raw, dict) else {}


def _globs(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v)


def problems(raw) -> list[str]:
    """What is wrong with a `[tests]` table, one sentence each ([] when it is fine). Any problem turns narrowing
    off for every card: a half-read `full_on` must never let a shared change run a narrow selection."""
    if raw is None or raw == {}:
        return []
    if not isinstance(raw, dict):
        return ["[tests] must be a table"]
    out = [f"[tests] has an unknown key `{k}` (known: {', '.join(sorted(KEYS))})" for k in sorted(set(raw) - KEYS)]
    if "narrow" in raw and not isinstance(raw["narrow"], bool):
        out.append("[tests] narrow must be true or false")
    for key in ("full_on", "ignore"):
        if key in raw and not _globs(raw[key]):
            out.append(f"[tests] {key} must be a list of path globs")
    sel = raw.get("select", [])
    if not isinstance(sel, list):
        return out + ["[tests] select must be a list of [[tests.select]] tables"]
    for i, e in enumerate(sel, 1):
        where = f"[[tests.select]] #{i}" + (f" ({e.get('name')})" if isinstance(e, dict) and e.get("name") else "")
        if not isinstance(e, dict):
            out.append(f"{where} must be a table")
            continue
        out += [f"{where} has an unknown key `{k}` (known: {', '.join(sorted(SELECT_KEYS))})"
                for k in sorted(set(e) - SELECT_KEYS)]
        if not _globs(e.get("paths")) or not e.get("paths"):
            out.append(f"{where} needs paths = [\"glob\", ...]")
        if "dotnet_filter" not in e and "pytest" not in e:
            out.append(f"{where} selects nothing: give dotnet_filter and/or pytest")
        f = e.get("dotnet_filter")
        if f is not None and not (isinstance(f, str) and FILTER_OK.fullmatch(f) and len(f) <= 400 and _balanced(f)):
            out.append(f"{where} dotnet_filter {f!r} is not a plain filter: letters, digits and _ . ~ = ! & | ( ) only, "
                       "no spaces or quotes, balanced parentheses")
        p = e.get("pytest")
        if p is not None and not (isinstance(p, list) and p and all(_pytest_path_ok(x) for x in p)):
            out.append(f"{where} pytest must be a list of relative test paths (letters, digits and _ . / : -; "
                       "no `..`, no leading `-` or `/`)")
    return out


def _balanced(s: str) -> bool:
    depth = 0
    for c in s:
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth < 0:
            return False
    return depth == 0


def _pytest_path_ok(x) -> bool:
    return (isinstance(x, str) and bool(PYTEST_PATH_OK.fullmatch(x))
            and ".." not in x.replace("\\", "/").split("/") and len(x) <= 300)


def matches(path: str, globs: list[str]) -> bool:
    """match_any, plus `**/x` also matching `x` at the repository root (`**/*.csproj` covers `Server.csproj`)."""
    return match_any(path, globs) or match_any(path, [g[3:] for g in globs if g.startswith("**/")])


def wanted(cfg, card) -> bool:
    own = getattr(card, "narrow_checks", None)
    return bool(settings(cfg).get("narrow", False)) if own is None else bool(own)


def changed_paths(git, wt: Path, base: str, head: str) -> list[str] | None:
    """The card's own changes (both sides of a rename), or None when git cannot tell. `-z`: without it git quotes a name
    such as blå.ts, which then matches no glob."""
    p = git(wt, "diff", "--name-only", "--no-renames", "-z", base, head, check=False)
    if p.returncode != 0:
        return None
    return sorted({name.replace("\\", "/") for name in p.stdout.split("\0") if name})


# -- commands -----------------------------------------------------------------------------------------------------
def kind(cmd: str) -> str | None:
    """dotnet | pytest for a command Workcard knows how to narrow, else None."""
    t = (cmd or "").split()
    if len(t) >= 2 and _base(t[0]) == "dotnet" and t[1] == "test":
        return "dotnet"
    return "pytest" if _pytest_start(t) is not None else None


def _base(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _pytest_start(t: list[str]) -> int | None:
    i = 2 if len(t) >= 2 and _base(t[0]) == "uv" and t[1] == "run" else 0
    if i < len(t) and _base(t[i]) in ("pytest", "py.test"):
        return i + 1
    if i < len(t) and re.fullmatch(r"python[0-9.]*|py", _base(t[i])) \
            and t[i + 1:i + 3] == ["-m", "pytest"]:
        return i + 3
    return None


def _under(path: str, roots: list[str]) -> bool:
    p = path.split("::", 1)[0].strip("/")
    return any(p == r or p.startswith(r + "/") for r in (x.split("::", 1)[0].rstrip("/").lstrip("./") for x in roots))


def narrow_dotnet(cmd: str, filters: list[str]) -> tuple[str | None, str]:
    t = cmd.split()
    if any(x == "--" or x.startswith("--filter") for x in t):
        return None, "the command has its own --filter or runner arguments"
    fs = list(dict.fromkeys(filters))
    expr = fs[0] if len(fs) == 1 else "|".join(f"({f})" for f in fs)
    return f'{cmd.rstrip()} --filter "{expr}"', ""


def narrow_pytest(cmd: str, paths: list[str], worktree: Path) -> tuple[str | None, str]:
    t = cmd.split()
    start = _pytest_start(t)
    head, rest, kept, given, i = t[:start], t[start:], [], [], 0
    while i < len(rest):
        a = rest[i]
        if a.startswith("-"):
            kept.append(a)
            if a in PYTEST_VALUE_OPTS:
                if i + 1 >= len(rest):
                    return None, f"`{a}` has no value"
                kept.append(rest[i + 1])
                i += 1
        elif (Path(worktree) / a.split("::", 1)[0]).exists():
            given.append(a.replace("\\", "/"))
        else:
            return None, f"cannot tell what `{a}` is"
        i += 1
    chosen = [p for p in dict.fromkeys(paths) if not given or _under(p, given)]
    if not chosen:
        return None, "no selected path lies inside the command's own test paths"
    missing = [p for p in chosen if not (Path(worktree) / p.split("::", 1)[0]).exists()]
    if missing:
        return None, f"selected path {missing[0]} does not exist"
    if sorted(chosen) == sorted(given):
        return None, "it already runs only the selection"
    return " ".join([*head, *kept, *chosen]), ""


# -- the decision -------------------------------------------------------------------------------------------------
def plan(cfg, card, checks, changed: list[str] | None, worktree: Path, integrating: bool = False) -> list[dict]:
    """One entry per check the narrowing considered: {cmd, ran, narrowed, selected, changed, reason}. `ran` is the
    command to run (the card's own when not narrowed). Empty when the card did not opt in."""
    from . import mergeq
    if not wanted(cfg, card):
        return []
    raw = settings(cfg)
    bad = problems(raw)
    known = [a for a in checks if kind(a.cmd or "")]
    if not known:
        return []

    def full(why: str, chg=()) -> list[dict]:
        return [{"cmd": a.cmd, "ran": a.cmd, "narrowed": False, "selected": [], "changed": list(chg)[:20],
                 "reason": why} for a in known]

    if bad:
        return full(f"[tests] in team.toml has errors ({bad[0]}; work doctor lists them)")
    if not mergeq.enabled(cfg):
        return full("the merge queue is off, so nothing would run the full suite before merge")
    if getattr(card, "baseline", False) or integrating:
        return full("baseline and integration runs always run the full checks")
    if changed is None:
        return full("could not list the card's changed files")
    hit = [p for p in changed if matches(p, raw.get("full_on") or [])]
    if hit:
        return full(f"{hit[0]} is a full_on path", changed)
    relevant = [p for p in changed if not matches(p, raw.get("ignore") or [])]
    if not relevant:
        return full("no changed path selects tests", changed)
    entries = [e for e in raw.get("select") or []]
    by_path = {p: [e for e in entries if matches(p, e["paths"])] for p in relevant}
    loose = [p for p, es in by_path.items() if not es]
    if loose:
        return full(f"{loose[0]} matches no [[tests.select]] entry", changed)
    out = []
    for a in known:
        k = kind(a.cmd)
        field_ = "dotnet_filter" if k == "dotnet" else "pytest"
        uncovered = [p for p, es in by_path.items() if not any(e.get(field_) for e in es)]
        base = {"cmd": a.cmd, "ran": a.cmd, "narrowed": False, "selected": [], "changed": relevant[:20]}
        if uncovered:
            out.append({**base, "reason": f"{uncovered[0]} has no {'dotnet_filter' if k == 'dotnet' else 'pytest'} selection"})
            continue
        picked: list[str] = []
        for p in relevant:
            for e in by_path[p]:
                v = e[field_]
                picked += [v] if isinstance(v, str) else list(v)
        picked = list(dict.fromkeys(picked))
        if SHELL_OPS.search(a.cmd):
            out.append({**base, "reason": "the command uses shell operators or quotes"})
            continue
        ran, why = narrow_dotnet(a.cmd, picked) if k == "dotnet" else narrow_pytest(a.cmd, picked, worktree)
        if ran is None:
            out.append({**base, "reason": why})
        else:
            out.append({**base, "ran": ran, "narrowed": True, "selected": picked,
                        "reason": "every changed path matched a [[tests.select]] entry"})
    return out


def apply(checks, decisions: list[dict]):
    """The checks to run: narrowed copies where `decisions` narrowed them (same order)."""
    by_cmd = {d["cmd"]: d for d in decisions if d["narrowed"]}
    return [a.model_copy(update={"cmd": by_cmd[a.cmd]["ran"]}) if a.cmd in by_cmd else a for a in checks]


def describe(d: dict) -> str:
    """One line for the run comment, the PR body and `work why`."""
    changed = ", ".join(d.get("changed") or []) or "nothing"
    if d.get("narrowed"):
        sel = " | ".join(d.get("selected") or [])
        return (f"narrowed `{d['cmd']}` to {sel} (changed: {changed}); the full suite runs in the merge queue")
    return f"ran `{d['cmd']}` in full: {d.get('reason')}"

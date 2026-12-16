"""Tests any card may update besides its own scope.

    [merge]
    test_scope = ["server/tests/**", "tools/unity-logic-tests/**", "server/content/*.test.mjs"]   # off unless set

2026-12-03: a card's change made a test outside its scope stale. It could not update the test, so main went red and a
second card had to. With `test_scope`, an agent may update a test there that its own change makes stale.

What it does not change:
  - the card's `scope.forbid`, the team's `[defaults] forbid` list (binaries), every `high_risk` path (studio and
    teams) and build or agent files (NOT_TESTS) win over it, and risk is judged as before;
  - scheduling: these paths are not part of `scope.paths`, so two cards never wait for each other because of them;
  - reviewing: the reviewers are told which files these are and to fail the card when a check was weakened."""
from __future__ import annotations

from .util import match_any

# Build and agent files inside a test folder: never a test, whatever the globs say.
NOT_TESTS = ["*.csproj", "*.props", "*.targets", "*.sln", "*.slnx", "*.asmdef", "*.ps1", "*Makefile", "*Dockerfile*",
             "*package.json", "*package-lock.json", "*pyproject.toml", "*requirements*.txt", "*CLAUDE.md", "*AGENTS.md",
             "*.claude/*", "*.github/*"]


def globs(cfg) -> list[str]:
    raw = (getattr(cfg, "merge", None) or {}).get("test_scope")
    return [] if problems({"test_scope": raw}) else [p.replace("\\", "/") for p in raw or []]


def problems(merge) -> list[str]:
    """What is wrong with `[merge] test_scope` ([] when fine). A glob over the whole repository would switch scope off."""
    raw = merge.get("test_scope") if isinstance(merge, dict) else None
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        return ["[merge] test_scope must be a list of globs, e.g. test_scope = [\"tests/**\"]"]
    wide = [p for p in raw if not p.replace("\\", "/").strip("/").replace("*", "").strip("/.")]
    return [f"[merge] test_scope {p!r} is the whole repository: name the test folders" for p in wide]


def never(cfg) -> list[str]:
    """Paths the allowance never covers: build and agent files, the team's forbid list, every person-only
    (`high_risk`) path."""
    from . import studio
    out = NOT_TESTS + list((getattr(cfg, "defaults", None) or {}).get("forbid") or [])
    out += list(studio.studio(cfg).get("high_risk") or [])
    for t in studio.teams(cfg).values():
        out += list(t.high_risk)
    return list(dict.fromkeys(out))


def covers(cfg, path: str, forbid: list[str] = ()) -> bool:
    """Whether any card that does not forbid it may edit this path under `test_scope`."""
    allowed = globs(cfg)
    return bool(allowed) and match_any(path, allowed) and not match_any(path, [*never(cfg), *forbid])


def scope_fields(cfg, card) -> dict:
    """What the card's scope says to its agent and its ledger: {} when the allowance does not apply (jobs)."""
    if not globs(cfg) or card.type != "agent":
        return {}
    return {"tests": globs(cfg), "tests_never": never(cfg)}


def extra_files(cfg, card, changes: list[dict], derived: list[str] = ()) -> list[dict]:
    """[{path, status}] of the changed files (risk.changes) that only the allowance covers."""
    if not scope_fields(cfg, card):
        return []
    return [{"path": c["path"], "status": c["status"]} for c in changes
            if not match_any(c["path"], card.scope.paths) and not match_any(c["path"], list(derived))
            and covers(cfg, c["path"], card.scope.forbid)]


BUILDER = """## Tests you may update outside `scope.paths`
Besides `scope.paths` you may edit a test under `scope.tests`, for one reason only: your own change made that test
stale (it pins a value, a count or a rule that the goal changes). Update it to check the new behaviour just as
strictly, and say which test and why in your `work done` summary. Nothing else there is yours: do not weaken, skip or
delete a check, do not fix a test that failed before your change, and do not add or tidy tests for other work.
`scope.forbid` and `scope.tests_never` still win. If a test fails because your change is wrong, fix your change."""


def builder_text(card: dict) -> str:
    """The rule for the builder's brief, from the effective card ("" when the allowance is off)."""
    return BUILDER if (card.get("scope") or {}).get("tests") else ""


WORDS = {"A": "added", "D": "DELETED", "M": "changed"}


def reviewer_text(result: dict) -> str:
    """The section of a review brief that names the test files changed under the allowance ("" when there are none)."""
    files = result.get("extra_tests") or []
    if not files:
        return ""
    listed = "\n".join(f"- `{f['path']}` ({WORDS.get(f.get('status'), 'changed')})" for f in files)
    return f"""## Test files changed outside the card's scope
The team lets a card update a test that its own change makes stale. This card changed these:
{listed}

Compare each one before and after the change. Give `defect` if a check in them was weakened, skipped or deleted
(a looser assertion, a wider tolerance, a removed case, a skip or ignore mark, a deleted file), or if the edit is not
needed by this card's own change. This holds whatever the rest of this brief limits a defect to.

"""

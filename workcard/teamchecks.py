"""Team checks: checks the team requires of every card that touches matching paths (issue 4).

A team could refuse a check (`[cards] forbid_acceptance`) and regenerate files for every card (`[defaults] generate`),
but could not say "a card that changes these paths must pass this check". The person approving each card had to
remember it, or the failure showed up in the merge queue, after the review.

    [defaults]
    checks = [
      { cmd = "pnpm check" },
      { cmd = "pnpm drives", timeout_s = 3600, when = ["apps/**", "packages/**"] },
    ]

- An entry has the fields of a check (`cmd`, `target`, `os`, `timeout_s`, `report`, `unity`) plus `when`: globs. No
  `when`: every card.
- **Matched on what the card changed.** When a run's commit is verified, and when the merge queue checks the merged
  result, a team check runs if one changed file matches `when`. A card scoped to `**` that changed only docs skips the
  browser suite. Before there is a commit (which machine can run the card, the pre-flight, what the agent is told to
  run itself) the card's `scope.paths` stand in for the changes.
- **They add, never replace.** They run after the card's own checks, a card cannot switch one off, and a team check
  whose command is one of the card's own runs once.
- They are the worker's to add at run time, like `generate` steps, so there is one place that applies them and it
  always uses the current list. A card's text then does not list every check that runs: `work task lint`, `work
  approve` and the card as the agent sees it name the team checks that match its scope.
- Agent cards only. A job produces files and changes nothing a check could judge, and a baseline run records the
  known failures of its own checks.
"""
from __future__ import annotations

from .taskspec import Acceptance
from .util import match_any, scopes_overlap

KEY = "checks"
FIELDS = {"cmd", "target", "os", "timeout_s", "report", "unity", "when"}


def _raw(cfg) -> list:
    raw = (getattr(cfg, "defaults", None) or {}).get(KEY) or []
    return raw if isinstance(raw, list) else []


def problems(raw) -> list[str]:
    """What is wrong with a `[defaults] checks` list ([] when fine). A malformed entry is refused, not skipped: a check
    the team believes is required must not silently fail to run."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return ["[defaults] checks must be a list of commands or { cmd = \"...\", when = [...] } tables"]
    out = []
    for i, item in enumerate(raw, 1):
        if isinstance(item, str):
            item = {"cmd": item}
        if not isinstance(item, dict):
            out.append(f"[defaults] checks #{i} must be a command or a table {{ cmd = \"...\", when = [...] }}")
            continue
        unknown = sorted(set(item) - FIELDS)
        if unknown:
            out.append(f"[defaults] checks #{i} has unknown key(s) {', '.join(unknown)}")
            continue
        when = item.get("when")
        if when is not None and not (isinstance(when, list) and when and all(isinstance(g, str) and g.strip() for g in when)):
            out.append(f"[defaults] checks #{i}: `when` must be a list of globs (leave it out to run on every card)")
            continue
        try:
            Acceptance.model_validate(item)
        except Exception as e:
            out.append(f"[defaults] checks #{i}: {_said(e)}")
    return out


def _said(error: Exception) -> str:
    """The sentence in a validation error: pydantic wraps it in a count, the field's name and a link."""
    for line in str(error).splitlines():
        if "error, " in line:
            return line.split("error, ", 1)[1].split(" [type=", 1)[0].strip()
    return (str(error).splitlines() or [str(error)])[0].strip()


def entries(cfg) -> list[Acceptance]:
    """`[defaults] checks` as checks, each with its `when`. An entry `problems` refuses is left out here: `work team
    edit` never saves one, and `work doctor` fails on a file that has one."""
    out = []
    for item in _raw(cfg):
        if problems([item]):
            continue
        out.append(Acceptance.model_validate({"cmd": item} if isinstance(item, str) else item))
    return out


def applies(card) -> bool:
    return getattr(card, "type", None) == "agent" and not getattr(card, "baseline", False)


def for_scope(cfg, card) -> list[Acceptance]:
    """The team checks a card may have to pass, judged by its scope: every one whose `when` its `scope.paths` overlap."""
    if not applies(card):
        return []
    scope = [p.replace("\\", "/") for p in card.scope.paths]
    return [a for a in entries(cfg) if not a.when or scopes_overlap(list(a.when), scope)]


def for_changes(cfg, card, changed: list[str]) -> list[Acceptance]:
    """The team checks a commit must pass: every one whose `when` matches a file the commit changed."""
    if not applies(card):
        return []
    files = [p.replace("\\", "/") for p in changed]
    return [a for a in entries(cfg) if not a.when or any(match_any(p, list(a.when)) for p in files)]


def lines(cfg, card) -> list[str]:
    """One line per team check that matches the card's scope, for `work task lint` and `work approve`."""
    out = []
    for a in for_scope(cfg, card) if cfg is not None else []:
        out.append(f"team check: {a.label}" + (f" (when it changes {', '.join(a.when)})" if a.when else " (every card)"))
    return out

"""Risk of a verified change: low, medium or high, with the reasons, from facts the worker measured.

It decides what a team lead may accept on its own (studio.py). The rules are deliberately plain so the
reasons read as a checklist on the dashboard:

high (the director's call, unless the team has `accept = "high"` and requires at least one other review)
  - touches a high-risk path (studio-wide or the team's), e.g. network contracts, persistence, auth  [always a person]
  - changes binary files (scenes, prefabs, art), unless the card allows them and the team requires an independent review  [always a person]
  - its checks prove nothing (none, or only checks such as `git diff --check`)  [always a person]
  - touches files outside the team's paths (cross-team work)
  - more than 800 changed lines, or more than 5 deleted files
  The three marked "always a person" make the result `director_only` (2026-11-25: the high_risk list is the "always a
  person" list; size and placement are a lead's call on an `accept = "high"` team).
medium
  - more than 200 changed lines or more than 10 files
  - some checks prove nothing, or a check passed only against known failures (baseline)
  - a check passed only after a rerun (flaky tests, named)
  - its new or changed tests pass without the change, where the team has that looked at (testproof.py)
  - integration work (integrates / fixes / corrects another task)
  - binary files the card allows, on a team that requires an independent review
low
  - everything else

The numbers and the tier of cross-team work can be set per team (or studio-wide) in team.toml, since art cards
(generated Python, evidence images) and cross-folder fixes routinely passed 800 lines and landed on the director:

    [studio.risk]                 # every team
    high_lines = 800
    [teams.art.risk]              # this team; wins over [studio.risk]
    high_lines = 3000
    medium_lines = 600
    medium_files = 40
    max_deletes = 5
    outside_paths = "medium"      # "high" (default) | "medium" | "low"
"""
from __future__ import annotations

import re

from .util import match_any

WEAK_CHECK = re.compile(r"^\s*(git\s+diff\s+--check\b.*|true|:|exit\s+0|echo\b.*|git\s+status\b.*|"
                        r"git\s+restore\b.*|ls\b.*)\s*$", re.I)
HIGH_LINES, MEDIUM_LINES, MEDIUM_FILES, MAX_DELETES = 800, 200, 10, 5
DEFAULT_LIMITS = {"high_lines": HIGH_LINES, "medium_lines": MEDIUM_LINES, "medium_files": MEDIUM_FILES,
                  "max_deletes": MAX_DELETES, "outside_paths": "high"}
TIERS = ("low", "medium", "high")


def limit_problems(where: str, limits) -> list[str]:
    """What is wrong with a [*.risk] table, in words (empty when it is fine)."""
    if limits is None:
        return []
    if not isinstance(limits, dict):
        return [f"{where} must be a table, not {limits!r}"]
    out = []
    for k, v in limits.items():
        if k not in DEFAULT_LIMITS:
            out.append(f"{where}.{k} is not a setting (use {', '.join(DEFAULT_LIMITS)})")
        elif k == "outside_paths":
            if str(v).lower() not in TIERS:
                out.append(f"{where}.outside_paths must be low, medium or high, not {v!r}")
        elif isinstance(v, bool) or not isinstance(v, int) or v < 0:
            out.append(f"{where}.{k} must be a whole number, not {v!r}")
    return out


def merged_limits(*tables) -> dict:
    """The defaults overridden by each valid table in turn (a bad value keeps the default; `work doctor` names it)."""
    out = dict(DEFAULT_LIMITS)
    for t in tables:
        if isinstance(t, dict):
            for k, v in t.items():
                if k in DEFAULT_LIMITS and not limit_problems("x", {k: v}):
                    out[k] = str(v).lower() if k == "outside_paths" else v
    return out


def weak(cmd: str) -> bool:
    """A check that cannot fail on a wrong change: the pattern above, or what an amendment refuses as checking
    nothing (amend.is_noop), so a lead cannot replace a check with one this would then count as real."""
    from .amend import is_noop
    return bool(WEAK_CHECK.match(cmd or "")) or is_noop(cmd or "")


def changes(git, wt, base: str, sha: str) -> list[dict]:
    """[{path, status, added, deleted, binary}] between base and sha."""
    num = git(wt, "diff", "--numstat", "-z", "--no-renames", f"{base}..{sha}", check=False).stdout
    # -z here too: git quotes a name such as blå.cs without it, and its deletion was then counted as an edit
    status = git(wt, "diff", "--name-status", "-z", "--no-renames", f"{base}..{sha}", check=False).stdout.split("\0")
    kinds = {p: k[:1] for k, p in zip(status[::2], status[1::2])}
    out = []
    for rec in [r for r in num.split("\0") if r]:
        parts = rec.split("\t", 2)
        if len(parts) < 3:
            continue
        a, d, path = parts
        binary = a == "-" or d == "-"
        out.append({"path": path, "status": kinds.get(path, "M"), "added": 0 if binary else int(a),
                    "deleted": 0 if binary else int(d), "binary": binary})
    return out


def assess(changed: list[dict], checks: list[str], stages: list[dict], card=None, team=None,
           high_risk: list[str] | None = None, derived: list[str] | None = None, limits: dict | None = None,
           proof: dict | None = None) -> dict:
    """{"tier", "reasons": [...], "files", "lines", "director": [...], "director_only": bool}. `director` holds the
    reasons no lead may accept, whatever its team's `accept` level (high-risk paths, surprise binaries, checks that
    prove nothing); `director_only` is true when it is not empty. Size, deletes and placement are not in it."""
    derived = derived or []
    lim = merged_limits(limits)
    high_lines, medium_lines, medium_files, max_deletes = (lim["high_lines"], lim["medium_lines"], lim["medium_files"],
                                                           lim["max_deletes"])
    director = []
    own = [c for c in changed if not match_any(c["path"], derived)]     # generated outputs follow their sources
    lines = sum(c["added"] + c["deleted"] for c in own)
    high, medium = [], []
    risky = list(high_risk or []) + list(getattr(team, "high_risk", []) or [])
    hits = sorted({c["path"] for c in changed if risky and match_any(c["path"], risky)})
    if hits:
        high.append(f"touches high-risk paths: {', '.join(hits[:4])}" + (" ..." if len(hits) > 4 else ""))
        director.append(high[-1])
    paths = list(getattr(team, "paths", []) or [])
    outside = sorted({c["path"] for c in own if paths and not match_any(c["path"], paths)})
    if outside:
        why = f"changes files outside the team's area: {', '.join(outside[:4])}" + (" ..." if len(outside) > 4 else "")
        {"high": high, "medium": medium}.get(lim["outside_paths"], []).append(why)
    binary = [c["path"] for c in own if c["binary"]]
    # 2026-11-08: art cards exist to make models, textures and captures. Binaries the card names in `allow_binary`, on a
    # team whose work always gets an independent review first, are the expected output, not a surprise: medium.
    allowed = list(getattr(card, "allow_binary", []) or []) if card is not None else []
    # 2026-12-11: only a role that still reviews medium-risk work counts (`[reviews.<role>] min_tier = "high"` does not:
    # calling these medium would skip the very review that made them expected).
    reviewed = bool(team.reviews_for("medium") if hasattr(team, "reviews_for") else getattr(team, "require_reviews", None)) \
        if team is not None else False
    expected = [b for b in binary if allowed and reviewed and match_any(b, allowed)]
    surprise = [b for b in binary if b not in expected]
    if surprise:
        high.append(f"changes binary files: {', '.join(surprise[:4])}")
        director.append(high[-1])
    if expected:
        medium.append(f"changes binary files the card allows (independently reviewed): {', '.join(expected[:4])}")
    real = [c for c in checks if not weak(c)]
    if not real:
        high.append("its checks cannot fail on a wrong change" if checks else "it has no checks")
        director.append(high[-1])
    elif len(real) < len(checks):
        medium.append("some checks cannot fail on a wrong change: " + ", ".join(f"`{c}`" for c in checks if weak(c)))
    if lines > high_lines:
        high.append(f"{lines} changed lines (over {high_lines})")
    elif lines > medium_lines:
        medium.append(f"{lines} changed lines (over {medium_lines})")
    deletes = [c["path"] for c in own if c["status"] == "D"]
    if len(deletes) > max_deletes:
        high.append(f"deletes {len(deletes)} files")
    if len(own) > medium_files:
        medium.append(f"{len(own)} files changed (over {medium_files})")
    if any(st.get("status") == "no_new_failures" for st in stages):
        medium.append("a check passed only against known failures (baseline)")
    flaky = [t for st in stages if st.get("status") == "flaky" for t in (st.get("flaky") or [])]
    if flaky:
        medium.append("passed after a rerun: flaky " + ", ".join(dict.fromkeys(flaky[:4]))
                      + (f" (+{len(set(flaky)) - 4} more)" if len(set(flaky)) > 4 else ""))
    from .testproof import risk_reason
    if risk_reason(proof):
        medium.append(risk_reason(proof))
    if card is not None and (getattr(card, "integrates", None) or getattr(card, "fixes", None) or getattr(card, "corrects", None)):
        medium.append("integration or correction work")
    tier = "high" if high else "medium" if medium else "low"
    return {"tier": tier, "reasons": high + medium or ["small change inside the team's area, with real checks"],
            "files": len(own), "lines": lines, "director": director, "director_only": bool(director)}

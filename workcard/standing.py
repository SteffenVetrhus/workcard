"""Standing rules: decisions the owner made once ("no foot stripe", "tiling joints must not show") that every
unfinished card is held to, without editing each card.

Two sources, merged:
- `[[standing]]` tables in team.toml (text, optional paths and teams), for rules kept with the team settings;
- `standing.json` in the control repo, written by `work rule add` and `work rule remove`, so a rule takes effect on
  every machine at the next run without anyone editing TOML.

A rule reaches a card when it names no paths or one of its paths overlaps the card's scope, and it names no teams
or the card's team. It is inlined into every run's brief and every review's brief, so a card verified before the rule
existed is reviewed against it too (and a defect then becomes a correction as usual).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .util import iso, read_json, scopes_overlap, write_json

FILE = "standing.json"


def _id(text: str) -> str:
    return hashlib.sha1(text.strip().encode()).hexdigest()[:8]


def rules(cfg, control_root: Path | None = None) -> list[dict]:
    """Every standing rule: [{id, text, paths, teams, by, at, source}]."""
    out = []
    for r in getattr(cfg, "standing", None) or []:
        if isinstance(r, str):
            r = {"text": r}
        if (r or {}).get("text"):
            out.append({"id": _id(r["text"]), "text": r["text"].strip(), "paths": list(r.get("paths") or []),
                        "teams": list(r.get("teams") or []), "by": r.get("by", "team.toml"), "at": r.get("at", ""),
                        "source": "team.toml"})
    root = control_root if control_root is not None else getattr(cfg, "control_dir", None)
    if root is not None:
        for r in (read_json(Path(root) / FILE) or {}).get("rules") or []:
            if r.get("text") and r.get("id") not in {x["id"] for x in out}:
                out.append({**r, "source": FILE})
    return out


def applicable(all_rules: list[dict], scope: list[str], team: str | None) -> list[dict]:
    return [r for r in all_rules
            if (not r.get("paths") or not scope or scopes_overlap(list(r["paths"]), list(scope)))
            and (not r.get("teams") or (team and team in r["teams"]))]


def text(cfg, card, team: str | None = None, control_root: Path | None = None, heading: str = "") -> str:
    """The brief section for one card, or "" when no standing rule reaches it."""
    found = applicable(rules(cfg, control_root), list(card.scope.paths), team or getattr(card, "team", None))
    if not found:
        return ""
    head = heading or ("## Standing rules\n\nThe owner's standing decisions. They bind this card even where its goal "
                       "does not mention them; a change that breaks one is a defect.")
    return head + "\n\n" + "\n".join(f"- {r['text']}" + (f" (applies to {', '.join(r['paths'])})" if r.get("paths") else "")
                                     for r in found)


def add(control, text_: str, by: str, paths: list[str] | None = None, teams: list[str] | None = None) -> dict:
    rule = {"id": _id(text_), "text": text_.strip(), "paths": list(paths or []), "teams": list(teams or []),
            "by": by, "at": iso()}

    def mutate(root):
        p = Path(root) / FILE
        cur = read_json(p) or {"rules": []}
        cur["rules"] = [r for r in cur["rules"] if r.get("id") != rule["id"]] + [rule]
        write_json(p, cur)
    control.transact(mutate, f"standing rule {rule['id']}")
    return rule


def remove(control, rule_id: str) -> bool:
    out = {"hit": False}

    def mutate(root):
        p = Path(root) / FILE
        cur = read_json(p) or {"rules": []}
        keep = [r for r in cur["rules"] if r.get("id") != rule_id]
        out["hit"] = len(keep) != len(cur["rules"])
        if not out["hit"]:
            return False
        cur["rules"] = keep
        write_json(p, cur)
    control.transact(mutate, f"remove standing rule {rule_id}")
    return out["hit"]

"""Pause one machine from another (`work pause --host NAME`, `work resume --host NAME`; 2026-11-27, Workcard #67).

`work worker pause` writes a file in the Workcard home of the machine you sit at; `work pause --all` pauses every worker. A
person away from a machine that misbehaves (a check that fails only there, a laptop needed for play) had no way to
stop it claiming. The pause is a file in the control repo, `paused-hosts/<host>.json` = {host, by, at, reason}; the
named worker reads it after each refresh, claims nothing new on its next tick (cards, reviews, the merge queue) and
finishes what it runs. Its heartbeat says `paused` with `host_paused` = the record, so `work status`, `work why` and the
dashboard show who paused it and why.

With people configured (people.py) a remote pause or resume follows the RELEASE rule with no team: the director or a
coordinator. With none configured it is open to anyone, as `work pause --all` is. A worker that has not been updated
ignores the folder (it keeps claiming); `work pause --host` says so when the host's heartbeat has no `host_paused` field.
"""
from __future__ import annotations

import re

from .util import iso, read_json, write_json

DIR = "paused-hosts"


def _name(host: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", str(host).strip().lower()).strip("-") or "host"


def path(root, host: str):
    return root / DIR / f"{_name(host)}.json"


def get(root, host: str) -> dict | None:
    """The pause record for `host` (names compare without case), or None."""
    rec = read_json(path(root, host))
    return rec if isinstance(rec, dict) and rec else None


def all_paused(root) -> list[dict]:
    folder = root / DIR
    out = []
    for f in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        rec = read_json(f)
        if isinstance(rec, dict) and rec:
            out.append(rec)
    return out


def pause(control, host: str, by: str, reason: str = "") -> dict:
    rec = {"host": host, "by": by, "at": iso(), "reason": reason}
    control.transact(lambda root: write_json(path(root, host), rec), f"pause {host} by {by}")
    return rec


def resume(control, host: str, by: str) -> bool:
    def mutate(root):
        p = path(root, host)
        if not p.exists():
            return False
        p.unlink()
        return True
    return bool(control.transact(mutate, f"resume {host} by {by}"))


def describe(rec: dict) -> str:
    """'paused by alice since 2026-11-27T10:00:00Z: dotnet fails here' for the heartbeat and work status."""
    return (f"paused by {rec.get('by') or 'someone'} since {rec.get('at', '?')}"
            + (f": {rec['reason']}" if rec.get("reason") else ""))


def refusal(cfg, login: str | None, host: str) -> str | None:
    """None when `login` may pause or resume another machine (always None with no people configured)."""
    from . import people
    if not people.configured(cfg):
        return None
    if not login:
        return (f"refused: Workcard cannot tell who you are, and people are configured in team.toml, so it must know "
                f"before you pause or resume the worker on {host}. Set {people.ENV} to your GitHub login, or run "
                f"gh auth login.")
    if login.lower() in {x.lower() for x in people.allowed(cfg, people.RELEASE)}:
        return None
    who = [f"the director ({', '.join(people.directors(cfg))})"] if people.directors(cfg) else []
    who += [f"a coordinator ({', '.join(people.coordinators(cfg))})"] if people.coordinators(cfg) else []
    return (f"refused: only {' or '.join(who) or 'nobody named'} may pause or resume the worker on {host}; you are "
            f"{login}. Ask one of them, or see `work whoami`.")

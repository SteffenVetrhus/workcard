"""Agents that cannot work on this machine: held here, so the next attempt goes to another agent or machine.

2026-11-29: on one machine Claude was not logged in ("Not logged in · Please run /login", exit 1 after 150 ms) and,
for one night, Codex started and stopped without a word. Every card that machine claimed ended blocked a minute
later with no tool call and no token; the retry landed on the same broken setup, five times for one card, and the
lead and the automatic director amended cards that were never wrong. Over two weeks: 164 such attempts and 58 hours
of wall-clock before the next real attempt.

A local agent run that did nothing (no change, and the vendor reports tool calls and tokens but the run recorded
none, or it exited with an error and changed nothing) puts a hold on that vendor on this machine. While the hold
lasts the worker does not offer the vendor any card; other vendors here and other machines carry on. The hold lasts
HOLD_S, doubled for each hold in a row up to MAX_HOLD_S, so a fixed setup is tried again soon and a broken one costs
one attempt per hold. A run of that vendor here that did work ends the streak. Remote vendors (cloud sessions) and
vendors that report no usage are never judged this way: they record no tool calls on this machine by design.

The holds live in <home>/vendor-holds.json, one machine's own file: deleting it lifts every hold at once.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from .util import read_json, write_json

FILE = "vendor-holds.json"
HOLD_S = 30 * 60
MAX_HOLD_S = 4 * 3600
# what an agent's own output says when it cannot work at all here, whatever its exit code
SIGNS = ("Not logged in", "Please run /login", "not logged in", "Please log in", "please log in",
         "authentication required", "Invalid API key", "invalid api key")


def _now(at: datetime | None) -> datetime:
    return at or datetime.now(timezone.utc)


def parse_iso(s) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def did_no_work(used: dict, measures, remote: bool = False) -> bool:
    """The run recorded no tool call and no token although its vendor reports both. `used` is the run's usage
    (the ledger summary's `used`): a missing or zero count is none."""
    if remote or not {"tool_calls", "tokens"} <= set(measures or ()):
        return False
    return not (used or {}).get("tool_calls") and not (used or {}).get("tokens")


def sign(text: str) -> str:
    """The line of an agent's output that says it cannot work here (not logged in, no valid key), or ""."""
    for line in reversed((text or "").splitlines()):
        if any(s in line for s in SIGNS):
            for s in SIGNS:                      # the readable part of a JSON line (Claude's result event)
                if s in line:
                    i = line.find(s)
                    return line[i:i + 160].split('"')[0].strip()
    return ""


def load(home: Path) -> dict:
    data = read_json(Path(home) / FILE)
    return data if isinstance(data, dict) else {}


def active(home: Path, at: datetime | None = None) -> dict:
    """{vendor: hold} for the holds that have not run out."""
    now = _now(at)
    out = {}
    for v, h in load(home).items():
        until = parse_iso(h.get("until")) if isinstance(h, dict) else None
        if until and until > now:
            out[v] = h
    return out


def place(home: Path, vendor: str, reason: str, run_id: str, at: datetime | None = None) -> dict:
    """Hold `vendor` here; returns the hold. Each hold in a row doubles the time, up to MAX_HOLD_S."""
    now = _now(at)
    holds = load(home)
    streak = int((holds.get(vendor) or {}).get("streak") or 0) + 1
    seconds = min(HOLD_S * 2 ** (streak - 1), MAX_HOLD_S)
    hold = {"since": now.isoformat(timespec="seconds"), "until": (now + timedelta(seconds=seconds)).isoformat(timespec="seconds"),
            "reason": reason, "run": run_id, "streak": streak}
    holds[vendor] = hold
    write_json(Path(home) / FILE, holds)
    return hold


def clear(home: Path, vendor: str) -> bool:
    """A run of `vendor` did work here: the streak ends. True when there was a hold to remove."""
    holds = load(home)
    if vendor not in holds:
        return False
    holds.pop(vendor)
    write_json(Path(home) / FILE, holds)
    return True


def describe(vendor: str, hold: dict) -> str:
    until = parse_iso(hold.get("until"))
    when = until.astimezone().strftime("%H:%M") if until else "?"
    return (f"{vendor} did no work on this machine ({hold.get('reason') or 'no tool call, no token'}); "
            f"held here until {when}, try {hold.get('streak', 1)}. Fix it here, then delete {FILE} in the home to try "
            "again at once")

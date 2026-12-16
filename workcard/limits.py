"""A vendor that ran out: its account's usage limit, seen once and honoured by every machine until it lifts.

2026-11-26: codex hit its account limit. Every session then ended in a second with an `error` / `turn.failed` event
("You've hit your usage limit ... try again at Nov 29th, 2026 5:30 PM"), and Workcard read each one as a failure of the
card: builds were blocked for "no changes", five lead reviews burned their three attempts in ten minutes, and the board
stood still until a person looked. A limit is the vendor's state, not the card's:

- `detect` reads a finished session's output and says whether the vendor refused it for a usage limit, and until when;
- the worker records it in the control repo as `limits/<vendor>.json` (control.record_limit), which every machine reads:
  a vendor is one account, whichever machine runs it;
- while the record is live the vendor is not chosen for builds, reviews, lead work or the automatic director, and the
  run that found it is given back uncounted (worker.py);
- a record whose `until` has passed is ignored; `work limits clear <vendor>` removes one early.

team.toml:
    [limits]
    default_wait_minutes = 60      # how long a vendor is left alone when its message names no time (default 60)
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .names import NOTE_PREFIXES
from .util import iso, now, parse_iso, read_json

DEFAULT_WAIT_MINUTES = 60
MAX_WAIT_DAYS = 31                 # a parsed time further away than this is a misread: the default wait applies
TAIL_CHARS = 256_000               # how much of a session's log is read (the refusal is at its end)

# What a vendor says when the account is out. Only ever matched inside the vendor's own error (see detect), never in prose.
LIMIT_WORDS = re.compile(
    r"usage limit|limit reached|hit your limit|reached your limit|limit will reset|quota|rate[_ ]limit|"
    r"out of (?:extra )?usage|credit balance is too low|too many requests", re.I)
# A whole last line of plain output that is such a refusal (a CLI that printed no JSON envelope and exited non-zero).
LAST_LINE = re.compile(
    r"usage limit reached|you[’'`]?ve (?:hit|reached) your (?:usage )?limit|your (?:usage )?limit will reset|"
    r"hit your usage limit|rate_limit_error|insufficient_quota|quota (?:exceeded|exhausted)|exceeded your (?:current )?quota|"
    r"\b429\b.*(?:rate limit|too many requests)|credit balance is too low", re.I)
TOOL_ITEMS = ("command_execution", "file_change", "mcp_tool_call", "web_search", "tool_use", "tool_call")
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?|(\d{1,2}):(\d{2})"
DATED = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?(?:\s+(\d{{4}}))?,?\s*(?:at\s+)?(?:{_CLOCK})?", re.I)
RELATIVE = re.compile(r"(?:try again|resets?|retry|available(?: again)?)\s+in\s+((?:\d+\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b[\s,and]*)+)", re.I)
REL_PART = re.compile(r"(\d+)\s*(d|h|m|s)", re.I)
TIMED = re.compile(rf"(?:try again|resets?|reset)\s*(?:at|on)?\s*(?:{_CLOCK})(?:\s*\(([A-Za-z_]+/[A-Za-z_/+-]+|UTC)\))?", re.I)
EPOCH = re.compile(r"\|\s*(\d{10}|\d{13})\b")
RETRY_AFTER = re.compile(r"retry[-_ ]after(?:[-_ ]seconds)?[\"']?\s*[:=]?\s*[\"']?(\d+(?:\.\d+)?)", re.I)


def default_wait(cfg) -> float:
    """`[limits] default_wait_minutes` (60): how long a vendor is left alone when its refusal names no time."""
    raw = (getattr(cfg, "limits", None) or {}).get("default_wait_minutes")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return float(DEFAULT_WAIT_MINUTES)
    return float(raw)


def problems(data: dict) -> list[str]:
    """What is wrong with `[limits]`, `[studio] lead_fallback` and `[studio] director_fallback` ([] when fine)."""
    out = []
    lim = data.get("limits")
    if lim is not None and not isinstance(lim, dict):
        out.append("[limits] must be a table, e.g. [limits] default_wait_minutes = 60")
    elif lim and lim.get("default_wait_minutes") is not None:
        v = lim["default_wait_minutes"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            out.append(f"[limits] default_wait_minutes = {v!r} must be a number of minutes above 0 (leave it out for 60)")
    st = data.get("studio")
    for key in ("lead_fallback", "director_fallback"):
        v = st.get(key) if isinstance(st, dict) else None
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v)):
            out.append(f"[studio] {key} = {v!r} must be a list of vendor names, e.g. {key} = [\"claude\"]")
    return out


def fallbacks(cfg, key: str) -> list[str]:
    """`[studio] lead_fallback` / `director_fallback` as a clean list (anything else: none)."""
    v = (getattr(cfg, "studio", None) or {}).get(key)
    return [x.strip() for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []


# -- reading a session's output ---------------------------------------------------------------------------------------
def _clock(h, mi, ap, h24, mi24) -> tuple[int, int] | None:
    if h24 is not None:
        hour, minute = int(h24), int(mi24)
    elif h is not None:
        hour, minute = int(h) % 12 + (12 if ap.lower() == "p" else 0), int(mi or 0)
    else:
        return None
    return (hour, minute) if hour < 24 and minute < 60 else None


def _local(naive: datetime) -> datetime:
    """A wall-clock time on this machine as an aware datetime in the machine's local zone."""
    return naive.astimezone()


def parse_until(message: str, at: datetime | None = None) -> datetime | None:
    """When the vendor says it may be used again, as an aware datetime, or None when the text names no time (or one
    that is already past or absurdly far off). Read: `|<epoch>` (Claude Code), `retry-after: <seconds>`, a dated
    time ("try again at Nov 29th, 2026 5:30 PM"), a span ("try again in 3 days 4 hours"), and a time of day
    ("limit will reset at 5pm (Europe/Oslo)": today, or tomorrow when that hour has passed)."""
    at = at or now()
    text = str(message or "")
    found = None
    m = EPOCH.search(text)
    if m:
        n = int(m.group(1))
        try:
            found = datetime.fromtimestamp(n / 1000 if n > 10**11 else n, timezone.utc)
        except (OverflowError, OSError, ValueError):
            found = None
    if found is None and (m := RETRY_AFTER.search(text)):
        found = at + timedelta(seconds=float(m.group(1)))
    if found is None and (m := DATED.search(text)):
        month, day, year = MONTHS[m.group(1).lower()], int(m.group(2)), m.group(3)
        clock = _clock(*m.groups()[3:8]) or (0, 0)
        local_now = at.astimezone()
        try:
            found = _local(datetime(int(year) if year else local_now.year, month, day, *clock))
            if not year and found < at - timedelta(days=1):
                found = _local(datetime(local_now.year + 1, month, day, *clock))
        except ValueError:
            found = None
    if found is None and (m := RELATIVE.search(text)):
        secs = sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u.lower()] for n, u in REL_PART.findall(m.group(1)))
        found = at + timedelta(seconds=secs) if secs else None
    if found is None and (m := TIMED.search(text)):
        clock = _clock(*m.groups()[0:5])
        if clock:
            zone = None
            if m.group(6):
                try:
                    from zoneinfo import ZoneInfo
                    zone = ZoneInfo(m.group(6))
                except Exception:
                    zone = None
            here = at.astimezone(zone) if zone else at.astimezone()
            wall = here.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
            if zone is None:
                wall = _local(wall.replace(tzinfo=None))
            found = wall if wall > at else wall + timedelta(days=1)
    if found is None or found <= at or found > at + timedelta(days=MAX_WAIT_DAYS):
        return None
    return found


def _text_of(x) -> str:
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        return " ".join(str(x[k]) for k in ("type", "code", "message") if isinstance(x.get(k), (str, int)))
    return ""


def _retry_after(*dicts) -> str:
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for k in ("retry_after", "retry-after", "retry_after_seconds", "retryAfter"):
            v = d.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return f" retry-after: {v}"
            if isinstance(v, str) and v.strip().replace(".", "", 1).isdigit():
                return f" retry-after: {v.strip()}"
        hit = _retry_after(d.get("headers"))
        if hit:
            return hit
    return ""


def _envelope(ev: dict) -> str | None:
    """The message of a vendor's own error event, or None when `ev` is not one: `{"type": "error", "message"}` and
    `{"type": "turn.failed", "error": {"message"}}` (Codex), `{"type": "error", "error": {"type": "rate_limit_error",
    "message"}}` (an HTTP 429 from the API), and a final `{"type": "result", "is_error": true, "result"}` (Claude Code)."""
    t = ev.get("type")
    err = ev.get("error")
    if t in ("error", "turn.failed", "response.failed", "stream_error"):
        return (" ".join(x for x in (_text_of(ev.get("message")), _text_of(err)) if x) + _retry_after(ev, err)).strip()
    if t == "result" and (ev.get("is_error") is True or str(ev.get("subtype") or "").startswith("error")
                          or str(ev.get("status") or "").lower() in ("error", "failed")):
        said = " ".join(_text_of(ev.get(k)) for k in ("result", "response", "text", "message", "error") if ev.get(k))
        return (said + _retry_after(ev, err)).strip()
    return None


def _is_tool(ev: dict) -> bool:
    t = ev.get("type")
    if t in ("tool_use", "tool_call", "tool_result"):
        return True
    item = ev.get("item")
    if isinstance(item, dict) and (item.get("type") or item.get("item_type")) in TOOL_ITEMS:
        return True
    msg = ev.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result") for b in content)


def _succeeded(ev: dict) -> bool:
    t = ev.get("type")
    return t == "turn.completed" or (t == "result" and _envelope(ev) is None)


def detect(output: str, exit_code: int | None = None, vendor: str | None = None, at: datetime | None = None,
           default_minutes: float = DEFAULT_WAIT_MINUTES) -> dict | None:
    """{"vendor", "message", "until"} when this finished session was refused for a usage limit, else None. `until` is an
    aware datetime in the machine's local zone: the time the vendor named, or `at` + `default_minutes` when it named none.

    Strict on purpose, because a false hit takes a vendor away from every machine:
    - the words must be in the vendor's own error envelope (see `_envelope`), and nothing may have followed it: no tool
      activity and no completed turn or successful result (a CLI that retried and went on was not stopped by it);
    - or, for a CLI that prints no events, the process exited non-zero, its last line of output is the refusal, and the
      output shows no tool activity.
    An agent that writes "usage limit" in its answer, in a file or in a command's output never triggers it: that text
    is inside a message or tool event, or the run ended normally."""
    from .adapters.streamjson import normalize
    at = at or now()
    text = str(output or "")[-TAIL_CHARS:]
    hit = guess = None
    tools = False
    last = ""
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(NOTE_PREFIXES):
            continue
        last = s
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except (ValueError, RecursionError):
            continue
        if not isinstance(ev, dict):
            continue
        ev = normalize(ev)
        if _is_tool(ev):
            tools, hit = True, None                    # it went on working after any earlier error
            continue
        if _succeeded(ev):
            hit = None
            continue
        said = _envelope(ev)
        if said and LIMIT_WORDS.search(said):
            hit = said
            guess = "codex" if ev.get("type") == "turn.failed" or "chatgpt.com" in said else \
                "claude" if "claude" in said.lower() or "anthropic" in said.lower() else guess
    if hit is None and exit_code not in (0, None) and not tools and LAST_LINE.search(last) and not last.startswith("{"):
        hit = last
        guess = "claude" if "claude" in last.lower() else "codex" if "chatgpt.com" in last else None
    if hit is None:
        return None
    until = parse_until(hit, at) or at + timedelta(minutes=default_minutes)
    return {"vendor": vendor or guess or "unknown", "message": " ".join(hit.split())[:400], "until": until.astimezone()}


# -- the shared record: limits/<vendor>.json in the control repo -------------------------------------------------------
DIR = "limits"


def path(root: Path, vendor: str) -> Path:
    return Path(root) / DIR / (re.sub(r"[^A-Za-z0-9._-]+", "_", str(vendor)) + ".json")


def until_of(rec: dict | None) -> datetime | None:
    try:
        return parse_iso((rec or {}).get("until"))
    except (TypeError, ValueError):
        return None


def live(rec: dict | None, at: datetime | None = None) -> bool:
    """Whether a record still holds: it names a vendor and its `until` is in the future."""
    u = until_of(rec)
    return bool(rec and rec.get("vendor") and u is not None and u.tzinfo is not None and u > (at or now()))


def read_all(root: Path) -> list[dict]:
    """Every record in this clone, live or not."""
    return [r for p in sorted((Path(root) / DIR).glob("*.json")) if isinstance(r := read_json(p), dict) and r.get("vendor")]


def active(root: Path, at: datetime | None = None) -> dict[str, dict]:
    """{vendor: record} for the limits that hold right now, from this clone (the worker refreshes it every pass)."""
    return {r["vendor"]: r for r in read_all(root) if live(r, at)}


def record(vendor: str, until: datetime, message: str, host: str, at: datetime | None = None) -> dict:
    return {"vendor": vendor, "until": iso(until.astimezone(timezone.utc)), "message": str(message or "")[:400],
            "seen_at": iso(at), "by_host": host}


def when(rec: dict) -> str:
    """`Sun 29 Nov 17:30`: the record's `until` in this machine's local time."""
    u = until_of(rec)
    if u is None:
        return "an unknown time"
    u = u.astimezone()
    return f"{u:%a} {u.day} {u:%b %H:%M}"


def describe(rec: dict) -> str:
    """What the heartbeat's `unavailable` map says for a limited vendor."""
    return f"over its usage limit until {when(rec)}"


def line(rec: dict) -> str:
    """`codex is over its usage limit until Sun 29 Nov 17:30`."""
    return f"{rec.get('vendor')} is {describe(rec)}"

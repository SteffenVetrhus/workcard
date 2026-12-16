"""Updates without a person: the rules by which a worker decides to run `work update` on itself, one machine at a time.

2026-11-24: both laptops needed `work update` typed by hand three times in one day, and one of them ran on stale
settings for an evening because nobody did. 2026-11-26: "idle" alone was never switched on, because a busy board is
never idle and an open app held it for good; the owner wants never to run `work update` again.

  [update]
  source = "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"
  auto = "drain"                   # "off" (default) | "idle" (only with nothing to do) | "drain" (stop starting work,
                                   #   let running work finish, then install)
  stop_apps = true                 # default false: wait for the apps' `work mcp` servers instead of stopping them
  drain_minutes = 90               # how long a drain waits for running work before it gives up for now
  quiet_hours = ["01:30-03:30"]    # local-time windows in which no automatic update starts (the nightly full check)
  settle_minutes = 20              # how long the first updated machine must run healthy before the next one follows

Everything here is a pure function over facts the worker gathers (worker.Worker._auto_update): what the settings say
(`settings`, `problems`), whether now is a quiet hour (`in_quiet_hours`), whether this worker may go (`decide`),
whether it is this machine's turn (`stagger`, from the worker records every machine publishes in the control repo),
what this machine already tried (`tried`, `failures`) and what a person must hear (`down_events`, `held_event`).
The install itself is the one `work update` uses (update.start_unattended): there is no second installer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from .util import parse_iso

MODES = ("off", "idle", "drain")
AUTO = ("idle", "drain")         # the modes in which a worker updates itself
DEFAULT_SETTLE_MINUTES = 20
DEFAULT_DRAIN_MINUTES = 90
DRAIN_RETRY_S = 30 * 60          # after a drain that gave up, the worker claims for this long before it drains again
MAX_FAILURES = 3                 # failed automatic updates in FAILURE_WINDOW_S after which no more are tried
FAILURE_WINDOW_S = 24 * 3600
ATTEMPTS_KEPT = 30
RESOLVE_EVERY_S = 30 * 60        # the target commit is looked up (git ls-remote) at most this often
UPDATING_STALE_S = 30 * 60       # an "updating" record older than this is no longer "under way" (see did_not_come_back)
KEYS = ("source", "auto", "quiet_hours", "settle_minutes", "drain_minutes", "stop_apps")
_WINDOW = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
# why a worker that is behind does not go, when the reason does not pass by itself: published in its record
# (`update_hold`) so the other machines do not wait for it to go first
HOLDS = ("apps", "no-commit", "no-target", "packaged", "tried", "failed-often")


# -- settings ----------------------------------------------------------------------------------------------------------
def parse_window(text) -> tuple[int, int] | None:
    """"01:30-03:30" as (start, end) in minutes after local midnight; None when it is not such a window. A window
    whose end is not after its start crosses midnight ("23:00-02:00")."""
    m = _WINDOW.match(text) if isinstance(text, str) else None
    if not m:
        return None
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return None
    return h1 * 60 + m1, h2 * 60 + m2


def problems(update) -> list[str]:
    """What is wrong with the `[update]` table of a team.toml, in words (`work team edit` refuses such a file, `work doctor`
    names it, and a running worker keeps the settings it already has)."""
    if update is None:
        return []
    if not isinstance(update, dict):
        return ["[update] must be a table"]
    out = []
    auto = update.get("auto", "off")
    if not isinstance(auto, str) or auto.lower() not in MODES:
        out.append(f'[update] auto must be "off", "idle" or "drain", not {auto!r}')
    quiet = update.get("quiet_hours", [])
    if not isinstance(quiet, list):
        out.append(f'[update] quiet_hours must be a list of "HH:MM-HH:MM" windows, not {quiet!r}')
    else:
        for w in quiet:
            if parse_window(w) is None:
                out.append(f'[update] quiet_hours: {w!r} is not a "HH:MM-HH:MM" window (24-hour local time)')
    settle = update.get("settle_minutes", DEFAULT_SETTLE_MINUTES)
    if isinstance(settle, bool) or not isinstance(settle, (int, float)) or settle < 0:
        out.append(f"[update] settle_minutes must be a number of minutes, 0 or more, not {settle!r}")
    drain = update.get("drain_minutes", DEFAULT_DRAIN_MINUTES)
    if isinstance(drain, bool) or not isinstance(drain, (int, float)) or drain <= 0:
        out.append(f"[update] drain_minutes must be a number of minutes above 0, not {drain!r}")
    if not isinstance(update.get("stop_apps", False), bool):
        out.append(f"[update] stop_apps must be true or false, not {update['stop_apps']!r}")
    return out


def settings(update) -> tuple[dict, list[str]]:
    """({auto, quiet_hours: [(start, end)], settle_minutes, drain_minutes, stop_apps}, problems). With any problem
    `auto` is "off": a worker never updates itself on settings nobody can have meant."""
    bad = problems(update)
    if bad or not update:
        return {"auto": "off", "quiet_hours": [], "settle_minutes": DEFAULT_SETTLE_MINUTES,
                "drain_minutes": DEFAULT_DRAIN_MINUTES, "stop_apps": False}, bad
    return {"auto": str(update.get("auto", "off")).lower(),
            "quiet_hours": [parse_window(w) for w in update.get("quiet_hours", [])],
            "settle_minutes": float(update.get("settle_minutes", DEFAULT_SETTLE_MINUTES)),
            "drain_minutes": float(update.get("drain_minutes", DEFAULT_DRAIN_MINUTES)),
            "stop_apps": bool(update.get("stop_apps", False))}, []


def in_quiet_hours(windows, local: datetime) -> bool:
    """Is this local time inside one of the windows? The start is in, the end is out; "23:00-02:00" covers 23:00 to
    midnight and midnight to 02:00; a window with equal ends is the whole day."""
    minute = local.hour * 60 + local.minute
    for start, end in windows or []:
        if start < end and start <= minute < end:
            return True
        if start >= end and (minute >= start or minute < end):
            return True
    return False


# -- the target commit -------------------------------------------------------------------------------------------------
def same_commit(a: str | None, b: str | None) -> bool:
    """Two commit ids name the same commit (one may be abbreviated)."""
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


class TargetCache:
    """The commit `[update] source` points at, looked up at most once per RESOLVE_EVERY_S (a failed lookup counts: a
    source that cannot be resolved is not asked again on every tick)."""

    def __init__(self, every_s: float = RESOLVE_EVERY_S):
        self.every_s = every_s
        self._spec = None
        self._at = None
        self._value: tuple[str | None, str] = (None, "")

    def get(self, spec: str, lookup, source_ref, monotonic: float) -> tuple[str | None, str]:
        """(commit, "") or (None, why). `lookup(spec)` is update.expected_commit, `source_ref` update.source_ref."""
        if self._at is not None and spec == self._spec and monotonic - self._at < self.every_s:
            return self._value
        self._spec, self._at = spec, monotonic
        if not spec:
            self._value = (None, "[update] source is not set")
        elif not source_ref(spec):
            self._value = (None, f"[update] source {spec!r} is not a git URL, so there is no commit to compare with")
        else:
            try:
                commit = lookup(spec)
            except Exception:
                commit = None
            self._value = (commit, "") if commit else (None, f"git ls-remote could not resolve {spec!r}")
        return self._value

    def peek(self) -> str | None:
        """The commit last resolved (None before the first lookup or after a failed one). Never asks."""
        return self._value[0]

    def expire(self) -> None:
        """Ask again on the next get(): another worker runs a commit this one has not heard of."""
        self._at = None


def peer_news(workers: list[dict], host: str, installed: str | None, target: str | None, seen: set) -> bool:
    """Does another worker's record name a commit (the one it runs, or the target it resolved) that is neither what
    this worker runs nor the target it knows? Then the source moved and the target is looked up now, not at the next
    half hour. `seen` remembers the commits that already caused a lookup, so each does so once."""
    news = False
    for w in workers:
        if not w or w.get("host") == host:
            continue
        for c in (w.get("commit"), w.get("update_target")):
            if c and isinstance(c, str) and c not in seen and not same_commit(c, installed) and not same_commit(c, target):
                seen.add(c)
                news = True
    return news


# -- the attempts this machine made (<FOREMAN_HOME>/update-attempts.json, see update.py) --------------------------------
def tried(attempts: list[dict], target: str | None) -> str | None:
    """When this machine already started an automatic update to `target` (the time), or None. One try per commit."""
    for a in attempts or []:
        if same_commit(str(a.get("to") or ""), target):
            return str(a.get("at") or "earlier")
    return None


def failures(attempts: list[dict], at: datetime, window_s: float = FAILURE_WINDOW_S) -> list[dict]:
    """The automatic updates that failed here within the window, oldest first."""
    out = []
    for a in attempts or []:
        age = _age_s(a.get("at"), at)
        if a.get("result") == "failed" and age is not None and 0 <= age < window_s:
            out.append(a)
    return sorted(out, key=lambda a: str(a.get("at")))


# -- may this worker update now? ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Facts:
    auto: str = "off"
    running: int = 0                 # runs and reviews in progress on this worker
    claims: int = 0                  # live claims this machine holds in the control repo
    merging: bool = False            # a merge pass or a full check is in progress here
    paused: bool = False             # <FOREMAN_HOME>/PAUSED
    team_paused: bool = False        # `work pause --all`
    quiet: bool = False              # inside [update] quiet_hours
    failed: str | None = None        # the first line of UPDATE-FAILED
    installed: str | None = None     # the commit this install was made from
    target: str | None = None        # the commit the source points at
    packaged: bool = False           # the worker runs inside an MSIX app: an install from here lands in private storage
    turn: tuple = (True, "")         # the stagger rule's answer
    apps: tuple = ()                 # `work mcp` servers of open apps, which an update would stop
    stop_apps: bool = False          # [update] stop_apps: stop them, as `work update` does
    failed_target: str | None = None  # the commit the failed update was heading for (the marker's `target:` line)
    tried: str | None = None         # when this machine already tried the target (one automatic try per commit)
    failures: int = 0                # automatic updates that failed here in the last 24 hours


def decide(f: Facts) -> tuple[bool, str, str]:
    """(update now?, code, why not in words). Every condition must hold; the first that does not is the answer.

    `auto = "idle"` waits for the worker to have nothing to do. `auto = "drain"` does not: when everything else holds
    and work is still running, the answer is (False, "drain", ...): the worker stops starting new work and asks again
    when the running work has finished.

    A failed update (UPDATE-FAILED) holds for the commit it was heading for, and for any commit when the marker
    names none; a newer target is a new attempt. Each commit is tried once per machine, and after MAX_FAILURES
    failed tries in 24 hours no more are made until a person looks."""
    if f.auto not in AUTO:
        return False, "off", '[update] auto is not "idle" or "drain"'
    if f.team_paused:
        return False, "team-paused", "the team is paused"
    if f.paused:
        return False, "paused", "this worker is paused"
    if f.failed and (not f.failed_target or not f.target or same_commit(f.failed_target, f.target)):
        return False, "failed", f"an earlier update failed and is not retried automatically ({f.failed})"
    busy = []
    if f.running:
        busy.append(("running", f"{f.running} run(s) in progress"))
    if f.claims:
        busy.append(("claims", f"{f.claims} claim(s) held by this machine"))
    if f.merging:
        busy.append(("merging", "a merge pass or full check is in progress"))
    if busy and f.auto == "idle":
        return (False, *busy[0])
    if f.quiet:
        return False, "quiet-hours", "inside [update] quiet_hours"
    if not f.target:
        return False, "no-target", "the target commit is unknown"
    if not f.installed:
        return False, "no-commit", "this install records no commit (not installed from git), so it cannot be compared"
    if same_commit(f.installed, f.target):
        return False, "current", "already on the target commit"
    if f.packaged:
        return False, "packaged", "the worker runs inside an MSIX app; an install from here would land in its private storage"
    if f.tried:
        return False, "tried", (f"the automatic update to {f.target[:7]} was already tried on this machine ({f.tried}) "
                                "and is not tried twice; a newer commit is a new attempt, or run work update")
    if f.failures >= MAX_FAILURES:
        return False, "failed-often", (f"failed {f.failures} times in 24 hours: no more automatic updates on this "
                                       "machine until a person has looked (update.log, then work update)")
    if not f.turn[0]:
        return False, "stagger", f.turn[1]
    if f.apps and not f.stop_apps:
        return False, "apps", (f"{len(f.apps)} `work mcp` server(s) of open apps would be stopped and [update] stop_apps "
                               "is off")
    if busy:
        return False, "drain", "draining: " + ", ".join(text for _, text in busy)
    return True, "go", ""


# -- one machine first -------------------------------------------------------------------------------------------------
def _age_s(stamp, at: datetime) -> float | None:
    try:
        return (at - parse_iso(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None


def is_updating(w: dict, at: datetime, stale_s: float = UPDATING_STALE_S) -> bool:
    """The record says an update is under way and it is not older than the stale timeout. A worker that is draining
    for its update (`phase: draining`, which may take longer than the timeout) is under way for as long as it
    heartbeats."""
    u = w.get("updating")
    if not isinstance(u, dict):
        return False
    if u.get("phase") == "draining":
        heard = _age_s(w.get("heartbeat"), at)
        return heard is not None and heard < stale_s
    age = _age_s(u.get("since"), at)
    return age is not None and age < stale_s


def did_not_come_back(w: dict, at: datetime, stale_s: float = UPDATING_STALE_S) -> bool:
    """The worker recorded "updating to <commit>", the record is older than the stale timeout, and the worker has not
    been heard from since: its last heartbeat is from before the record went stale (the heartbeats of the minute or
    two in which the script was still stopping it do not count as coming back). The update took the machine down.

    A worker that heartbeats again clears "updating" (a new process), or, if its update never started and it kept
    running, keeps heartbeating past the timeout: neither is this case."""
    u = w.get("updating")
    if not isinstance(u, dict) or not u.get("to") or u.get("phase") == "draining":
        return False                                 # a draining worker that goes silent is a machine that is off
    age = _age_s(u.get("since"), at)
    if age is None or age < stale_s:
        return False
    heard = _age_s(w.get("heartbeat"), at)
    return heard is None or heard > age - stale_s


def stuck(workers: list[dict], at: datetime, stale_s: float = UPDATING_STALE_S) -> list[tuple[str, str, str]]:
    """[(host, commit, since)] for the workers that did not come back from an update (`work doctor`)."""
    return [(str(w.get("host")), str(w["updating"]["to"]), str(w["updating"].get("since")))
            for w in workers if w and did_not_come_back(w, at, stale_s)]


def stagger(host: str, target: str, workers: list[dict], at: datetime, settle_s: float, silent_s: float,
            stale_s: float = UPDATING_STALE_S, grace_s: float = 120.0) -> tuple[bool, str]:
    """May `host` start its update to `target` now, going by the other workers' records?

    No while another worker is updating (a record older than `stale_s` no longer counts as under way), no while a
    worker did not come back from an update to this commit (did_not_come_back: that is a failed update to it, until
    the worker heartbeats again or the target moves on to a newer commit, which is a new attempt), and no
    while any worker reports a failed update to this commit (or, for a live worker, to an unknown one): a person looks
    first. Otherwise yes when (b) another live worker has run on the target, without a failed update, for `settle_s`
    since it started; or (a) no other live worker is on the target yet and this host sorts first among the live workers
    that are behind and would update themselves (auto = idle or drain, not paused, no failed update, nothing holding them)."""
    others = [w for w in workers if w and w.get("host") and w.get("host") != host]

    def live(w):
        age = _age_s(w.get("heartbeat"), at)
        from .config import silent_after_for   # an idle worker that beats hourly is live inside its announced interval
        return age is not None and age < silent_after_for(w, silent_s, grace_s)

    for w in others:
        if is_updating(w, at, stale_s):
            what = "draining for its update" if w["updating"].get("phase") == "draining" else "updating"
            return False, f"{w['host']} is {what} (since {w['updating'].get('since')})"
    for w in others:
        if did_not_come_back(w, at, stale_s) and same_commit(str(w["updating"]["to"]), target):
            return False, f"{w['host']} did not come back from an update to {target[:7]}; a person looks first"
    for w in others:
        if w.get("update_failed"):
            failed_to = w.get("update_failed_target")
            if same_commit(failed_to, target) or (not failed_to and live(w)):
                return False, (f"{w['host']} reports a failed update"
                               + (f" to {target[:7]}" if failed_to else "") + "; a person looks first")
    on_target = [w for w in others if live(w) and same_commit(w.get("commit"), target) and not w.get("update_failed")]
    waits = []
    for w in on_target:
        age = _age_s(w.get("started"), at)
        if age is not None and age >= settle_s:
            return True, f"{w['host']} has run on {target[:7]} for {int(age // 60)} min"
        waits.append(f"{w['host']} ({'no start time' if age is None else f'{int(age // 60)} of {settle_s / 60:g} min'})")
    if waits:
        return False, f"waiting for the first updated machine to settle: {', '.join(waits)}"
    ahead = sorted(w["host"] for w in others
                   if live(w) and not same_commit(w.get("commit"), target) and w.get("update_auto") in AUTO
                   and not w.get("paused") and not w.get("team_paused") and not w.get("update_failed")
                   and not w.get("update_hold") and str(w["host"]) < str(host))
    if ahead:
        return False, f"{ahead[0]} goes first"
    return True, "first among the workers that are behind"


# -- what `work status` says ---------------------------------------------------------------------------------------------
def team_target(workers: list[dict]) -> str | None:
    """The target commit the workers resolved (the most recently heard one that names it)."""
    named = [w for w in workers if w and w.get("update_target")]
    named.sort(key=lambda w: str(w.get("heartbeat") or ""))
    return named[-1]["update_target"] if named else None


def status_flags(w: dict, target: str | None = None, at: datetime | None = None) -> list[str]:
    """What one worker record says about its update, for `work status`: `DRAINING for the update to abc1234 since ...
    (2 running)`, `UPDATING to abc1234 since ...`, `did not come back from an update to ...`, then `on target abc1234`
    or `behind abc1234 (auto-update waits: <why it has not updated yet>)`. A failed update has its own flag."""
    out = []
    u = w.get("updating")
    if isinstance(u, dict) and u.get("to") and u.get("phase") == "draining":
        out.append(f"DRAINING for the update to {str(u['to'])[:7]} since {u.get('since', '?')} "
                   f"({len(w.get('running') or [])} running; nothing new starts there)")
    elif isinstance(u, dict) and u.get("to") and at is not None and did_not_come_back(w, at):
        out.append(f"did not come back from an update to {str(u['to'])[:7]} (started {u.get('since', '?')})")
    elif isinstance(u, dict) and u.get("to"):
        stale = at is not None and not is_updating(w, at)
        out.append(f"UPDATING to {str(u['to'])[:7]} since {u.get('since', '?')}" + (" (stale: it did not finish)" if stale else ""))
    target = w.get("update_target") or target
    if target and w.get("commit"):
        if same_commit(w["commit"], target):
            out.append(f"on target {str(target)[:7]}")
        else:
            why = w.get("update_hold") or w.get("update_wait")
            out.append(f"behind {str(target)[:7]}" + (f" (auto-update waits: {why})" if why else ""))
    return out


def machine_line(w: dict, target: str | None = None, at: datetime | None = None) -> str:
    """One machine in one line, for `work doctor`: on target / behind and why it has not updated yet / updating since."""
    flags = status_flags(w, target, at)
    if flags and flags[-1].startswith("behind") and "(" not in flags[-1] and w.get("update_auto") not in AUTO:
        flags[-1] += " (automatic updates are off there)"
    if w.get("update_failed"):
        flags.append(f"UPDATE FAILED: {w['update_failed']}")
    if not flags:
        flags = ["no target commit known" if w.get("commit") else "its record names no commit"]
    return f"{w.get('host')}: " + "; ".join(flags)


# -- what the person hears (the `owner` notice, notify.py) ---------------------------------------------------------------
def down_events(workers: list[dict], at: datetime, host: str | None = None) -> list[tuple]:
    """[("owner", id, text)] for every other worker that did not come back from its update: it recorded "updating",
    more than 30 minutes passed and it has not heartbeated since. The machine may have no working Workcard, and it
    cannot say so itself. One id per host and update, so the workers that see it post it once between them."""
    out = []
    for name, commit, since in stuck([w for w in workers if w and w.get("host") != host], at):
        out.append(("owner", f"update-down:{name}:{commit}:{since}",
                    f"\U0001f534 **{name} did not come back from a Workcard update** to {commit[:7]} (started {since}). "
                    f"It may have no working Workcard: someone has to look at {name}. Read update.log in its Workcard "
                    f"home, then run `work update` there, or install Workcard again if `work` does not start. No other "
                    f"machine updates itself to {commit[:7]} meanwhile."))
    return out


def held_event(host: str, attempts: list[dict], at: datetime) -> tuple | None:
    """The `owner` notice when this machine stopped updating itself after MAX_FAILURES failed tries in 24 hours."""
    bad = failures(attempts, at)
    if len(bad) < MAX_FAILURES:
        return None
    last = bad[-1]
    return ("owner", f"update-held:{host}:{last.get('at')}",
            f"\U0001f6e0 **{host} stopped updating itself**: {len(bad)} automatic Workcard updates failed there in 24 "
            f"hours (the last one to {str(last.get('to'))[:7]}). It keeps working on the version it has. Read "
            f"update.log on {host}, then run `work update` there.")

"""The Worker class: the daemon's lifecycle (serve, tick, heartbeat, drain, pause, settings), composed of the mixins of the other modules.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import threading
import time
import uuid

from .. import config, flow, forecast, limits
from .. import hostpause, suspect
from ..control import ControlRepo
from ..queue import make_queue
from ..resources import detect_caps, has_headroom, load
from ..util import (InstanceLock, iso, kill_marked, kill_tree, run_mark)
from .common import CAPS_EVERY_S, HEARTBEAT_RETRY_S, HEARTBEAT_TOLERANCE_S, Running, _heartbeat_state, _urgent_state
from .vendors import VendorsMixin
from .selfupdate import SelfUpdateMixin
from .reconcile import ReconcileMixin
from .scheduling import SchedulingMixin
from .workspace import WorkspaceMixin
from .runs import RunsMixin
from .reviews import ReviewsMixin
from .leads import LeadsMixin
from .directing import DirectingMixin
from .acceptance import AcceptanceMixin
from .notices import NoticesMixin


class Worker(VendorsMixin, SelfUpdateMixin, ReconcileMixin, SchedulingMixin, WorkspaceMixin, RunsMixin, ReviewsMixin, LeadsMixin, DirectingMixin, AcceptanceMixin, NoticesMixin):
    """The worker daemon: one per machine."""

    def __init__(self, cfg, queue=None, control=None, log=print):
        self.cfg = cfg
        self.queue = queue or make_queue(cfg)
        if getattr(self.queue, "notice", False) is None:
            self.queue.notice = self.log            # a GitHub rate-limit wait or low budget is said in worker.log
        self.control = control or ControlRepo(cfg)
        self.caps = detect_caps(cfg)
        self._last_caps = time.monotonic()
        self.adapters = {}
        self.unavailable: dict[str, str] = {}       # vendor -> why this machine cannot use it
        self._log = log
        self._build_adapters()
        self.running: dict[str, Running] = {}
        self.mu = threading.Lock()                  # scheduling state only; never held across I/O
        self._repo_locks: dict[str, threading.Lock] = {}
        self.stop = threading.Event()
        self.boot = uuid.uuid4().hex[:10]           # this worker start: a review it dispatched is not its own after a restart
        self._hb_stop = threading.Event()
        self._hb_wake = threading.Event()           # set when something changed that the other machines read: beat now
        self._idle_gap = float(cfg.heartbeat_seconds)   # the gap the last heartbeat announced (doubles while idle)
        self._hb_failing = False
        self._skipped: set[tuple] = set()
        self._why: dict[str, str] = {}              # ready card -> why it has not started (last pass)
        self._why_at = ""                           # when that pass ran (the heartbeat publishes it: the age shows)
        self._side: dict[str, dict] = {}            # reviews the reconciler runs outside a build: key -> slot user
        self._side_threads: dict[str, threading.Thread] = {}   # ... and the thread each runs on (see _side_start)
        self._background_reviews = False            # serve() turns it on: backfilled reviews run off the tick thread
        self._idle = ""                             # why this worker is idle, for the dashboard
        self._match_reason = ""
        self._usd_seen: dict[str, tuple] = {}       # vendor -> (when the spend records were last read, dollars found)
        self._warm_taken: set[tuple] = set()
        self._fired: set[tuple] = set()
        self._last_merge_check: dict[str, float] = {}
        self._warm_quarantine: set[tuple] = set()
        self._last_hb_ok = time.monotonic()
        self._last_hb_write = 0.0                   # when the worker record was last pushed
        self._last_hb_state = None                  # what it said then (without the load numbers)
        self._last_hb_urgent = None                 # the fields other machines act on, as last pushed (URGENT_FIELDS)
        self._hb_pending = False                    # a changed record is waiting out `heartbeat_change_seconds` (the trailing push)
        self._last_gc = 0.0
        self._last_reconcile = 0.0
        self._started = iso()                       # in the worker record: how long this install has been running
        self._updating = None                       # {"since", "to", "from"} once this worker started its own update
        self._update_state = {"auto": "off", "target": None, "hold": None}   # update when idle, as last decided
        self._update_targets = None                 # autoupdate.TargetCache: the source's commit, looked up rarely
        self._update_gave_up = None                 # the target whose install could not be started from here
        self._drain = None                          # {"to", "since", "mono"} while this worker drains for its update
        self._drain_retry_at = 0.0                  # after a drain that gave up: no new drain before this (monotonic)
        self._peer_commits = set()                  # commits seen in other workers' records that caused a target lookup
        self._update_notices = set()                # ids of the update notices this worker already offered

    def log(self, msg: str) -> None:
        self._log(f"{iso()} [{self.cfg.host}] {msg}")

    def _leftovers(self, r: "Running | None" = None, why: str = "") -> list[str]:
        """Kill what a crashed or stopped run left running (by the run mark every process it started inherits). With no
        run: everything any earlier worker of this home left, which is only safe while nothing runs here (start-up)."""
        home = str(self.cfg.home.resolve()) + "|"
        if r is not None:
            mark = run_mark(self.cfg.home, r.run_id)
            killed = kill_marked(lambda m: m == mark)
        else:
            with self.mu:
                live = {run_mark(self.cfg.home, x.run_id) for x in self.running.values()}
            killed = kill_marked(lambda m: m.startswith(home), skip=lambda m: m in live)
        if killed:
            self.log(f"killed what {'run ' + r.run_id if r else 'earlier runs'} left running{(' (' + why + ')') if why else ''}: "
                     + ", ".join(killed[:10]))
        return killed

    # -- main loop ----------------------------------------------------------------------------
    def serve(self, once: bool = False) -> None:
        lock = InstanceLock(self.cfg.home / "worker.pid")
        lock.acquire()                               # one worker per FOREMAN_HOME
        self.stop.clear()
        self._hb_stop.clear()
        hb = threading.Thread(target=self._heartbeat_loop, daemon=True)
        try:
            self.control.ensure()
            self.log(f"worker up: caps={self.caps} vendors={list(self.adapters)} slots={self.cfg.slots}")
            try:
                self._leftovers(why="left by a worker that stopped or crashed")   # nothing of ours runs yet
            except Exception as e:
                self.log(f"could not look for leftover processes: {e}")
            try:
                self.requeue_orphans()                 # under the worker lock, before anything of ours claims
            except Exception as e:
                self.log(f"could not requeue the runs an earlier worker left: {e}")
            for r in self.cfg.repos:
                try:
                    self.queue.ensure_labels(r.name)
                except Exception as e:
                    self.log(f"cannot ensure labels on {r.name}: {e}")
            self.heartbeat()
            hb.start()
            self._background_reviews = not once      # a single pass (`--once`, the tests) finishes its reviews itself
            last_poll = 0.0
            try:
                while not self.stop.is_set():
                    if once or time.monotonic() - last_poll >= self.cfg.poll_seconds:
                        last_poll = time.monotonic()
                        try:
                            self.tick(once=once)
                        except Exception as e:
                            self.log(f"tick failed: {e}")
                        self._kick_heartbeat()       # a pause, a new reason, an update state: published now, not in an hour
                    if once:
                        break
                    self.stop.wait(1)
            except KeyboardInterrupt:
                self.log("stopping: waiting for running tasks (Ctrl+C again to abandon them)")
            self.stop.set()
            try:
                self.drain()                         # heartbeats keep running while we wait
            except KeyboardInterrupt:
                self.log("abandoning running tasks; their leases will expire and be requeued")
                for r in list(self.running.values()):
                    self._stop_run(r)
                if getattr(self, "_merge_scope", None):
                    self._merge_scope.stop()
        finally:
            self._hb_stop.set()
            self._hb_wake.set()
            if hb.is_alive():
                hb.join(timeout=60)
            self.heartbeat()
            lock.release()

    def drain(self) -> None:
        for r in list(self.running.values()):
            if r.thread:
                r.thread.join()
        for t in self._side_alive().values():        # a review on its own thread ends like one inside the tick did
            t.join()

    def _heartbeat_loop(self) -> None:
        # a failed renewal is retried soon, not a whole interval later: the lease is what keeps a build alive.
        # Waking every `heartbeat_seconds` costs no commit: heartbeat() pushes only when work is held, the record changed
        # or the idle gap has passed. A kick (_kick_heartbeat) wakes it early.
        while True:
            self._hb_wake.wait(self._heartbeat_wait_s())
            if self._hb_stop.is_set():
                return
            self._hb_wake.clear()                    # before the look: a change after it sets the event again
            self.heartbeat()

    def _heartbeat_wait_s(self) -> float:
        """How long the loop sleeps (a kick ends it early). A failed push: 15 s. Busy: what is left of `heartbeat_seconds`
        since the last write, so a kick that woke the loop and pushed nothing does not push the next beat out by the time
        it slept (the lease is 600 s; two stretched beats would lose it). Idle: `heartbeat_seconds`, only a look."""
        hb = float(self.cfg.heartbeat_seconds)
        if self._hb_failing:
            return min(hb, HEARTBEAT_RETRY_S)
        wait = hb
        if self._hb_busy(self.running):
            wait = min(hb, max(1.0, hb - (time.monotonic() - self._last_hb_write)))
        if self._hb_pending:                         # the trailing push of a burst: when the change window ends, not later
            wait = min(wait, max(1.0, config.heartbeat_change_gap(self.cfg) - (time.monotonic() - self._last_hb_write)))
        return wait

    def _kick_heartbeat(self) -> None:
        """Something other machines or the dashboard read has (or may have) changed: look now. heartbeat() still pushes
        only when the record differs, so a kick that changed nothing costs no commit."""
        self._hb_wake.set()

    def _hb_busy(self, runs: dict) -> bool:
        """Holding work: a run (its lease needs renewing), a review or triage in a slot, or the merge queue pass."""
        with self.mu:
            side = bool(self._side)
        merging = getattr(self, "_merge_thread", None) is not None and self._merge_thread.is_alive()
        return bool(runs) or side or merging or bool(self._side_alive())

    def _hb_gap(self, runs: dict, info: dict) -> float:
        """The gap this heartbeat announces: how long until the next one if nothing changes. `heartbeat_seconds` while
        there is work, a failed push to retry or a changed record (and at the first one); idle with an unchanged record
        it doubles from the last gap up to `idle_heartbeat_max_seconds`. Never above `heartbeat_seconds` with a lease held:
        the lease lasts `lease_ttl_seconds` and this is what renews it. A stopping worker announces the short gap so a
        worker that is gone is not shown as up for an hour."""
        hb = float(self.cfg.heartbeat_seconds)
        if (self._hb_busy(runs) or self._hb_failing or self._last_hb_state is None or self._hb_stop.is_set()
                or _heartbeat_state(info) != self._last_hb_state):
            return hb
        return min(max(self._idle_gap, hb) * 2, config.idle_heartbeat_cap(self.cfg))

    def heartbeat(self) -> None:
        held = self._limits()                        # read before the lock: it is never held across I/O
        unavailable = self._unavailable_now()
        host_pause = self.host_pause                 # `work pause --host` (hostpause.py): {by, at, reason} or None
        with self.mu:
            runs = {k: (r.run_id, r.run_dir) for k, r in self.running.items()}
            info = {"host": self.cfg.host, "caps": self.caps, "slots": self.cfg.slots,
                    "vendors": [v for v in self.adapters if v not in held], "running": list(self.running),
                    "paused": self.paused_here or host_pause is not None,
                    "host_paused": host_pause,
                    "team_paused": self.team_pause is not None,
                    "unavailable": unavailable, "idle": self._idle, "why": dict(self._why),
                    "why_at": self._why_at, "slot_users": self._slot_users_locked()}
        info["pools"] = self._pools()                # {pool: [vendors]}: a vendor's own pool (#102) is shown and counted
        try:                                         # {cap: why} while this machine is marked suspect (suspect.py, #68)
            info["suspect"] = {c: suspect.describe(m) for c, m in suspect.marked(self.control.root, self.cfg.host).items()}
        except Exception:
            info["suspect"] = {}
        info["load"] = load(self.cfg)
        # 2026-11-09: one laptop sat paused on an old version after a failed work update and the other saw only "PAUSED";
        # the heartbeat now carries the version, the install commit, why it is paused and a failed update's reason
        from ..update import failed_target, install_info, pause_reason, update_failed
        info.update(install_info())
        info["paused_reason"] = (pause_reason(self.cfg.home) if self.paused_here
                                 else hostpause.describe(host_pause) if host_pause else None)
        info["update_failed"] = update_failed(self.cfg.home)
        # update when idle (autoupdate.py): the other machines read these to decide whose turn it is
        info["update_failed_target"] = failed_target(self.cfg.home) if info["update_failed"] else None
        info["started"] = getattr(self, "_started", None)
        info["updating"] = getattr(self, "_updating", None)
        ust = getattr(self, "_update_state", None) or {}
        info["update_auto"], info["update_target"], info["update_hold"] = ust.get("auto"), ust.get("target"), ust.get("hold")
        info["update_wait"] = ust.get("wait")        # why it is behind and has not updated yet, in words (work status)
        info["notify_problem"] = getattr(self, "_notify_problem", None)   # why this machine cannot send a notice (2026-11-26)
        with self.mu:
            idle_here = not self.running
        merging = getattr(self, "_merge_thread", None) is not None and self._merge_thread.is_alive()
        info["busy_no_claim"] = bool(idle_here and not merging and info["load"]["cpu_percent"] > self.cfg.max_cpu_percent)
        if self._heartbeat_can_wait(runs, info):
            self._last_hb_ok = time.monotonic()     # nothing to push is not a failed push
            return
        gap = self._hb_gap(runs, info)
        info["heartbeat_interval_s"] = gap          # readers judge SILENT from this, not from 3 x heartbeat_seconds
        try:
            lost = self.control.heartbeat(runs, info)
            self._last_hb_ok = self._last_hb_write = time.monotonic()
            self._idle_gap = gap
            self._last_hb_state = _heartbeat_state(info)
            self._last_hb_urgent = _urgent_state(info)
            self._hb_pending = False
            self._hb_failing = False
        except Exception as e:
            self._hb_failing = True
            self.log(f"heartbeat failed: {e}")
            if time.monotonic() - self._last_hb_ok > self.cfg.lease_ttl_seconds:
                # Our leases have expired by now and another machine may own the tasks: stop.
                with self.mu:
                    runs_now = list(self.running.values())
                for r in runs_now:
                    if not r.lost and r.final_state is None:
                        r.lost = True
                        self.log(f"no heartbeat for a whole lease; assuming {r.key} is lost and stopping it")
                        self._stop_run(r)
            return
        for key in lost:
            with self.mu:
                r = self.running.get(key)
            if r and not r.lost and r.final_state is None:
                r.lost = True
                if key in (getattr(self.control, "cancelled_runs", None) or ()):
                    self.log(f"{key} was cancelled; stopping run {r.run_id}")
                else:
                    self.log(f"lease for {key} was taken over; stopping run {r.run_id}")
                self._stop_run(r)

    def _heartbeat_can_wait(self, runs: dict, info: dict) -> bool:
        """An idle worker whose record says what it said last time stays quiet for the gap its last heartbeat announced:
        `heartbeat_seconds` first, then doubling up to `idle_heartbeat_max_seconds` (an hour). With work held, a changed
        record or a failed push to retry, the heartbeat always goes out: it renews the leases and snapshots the runs'
        ledgers. 2026-11-09: idle heartbeats were 4,100 of the control repo's 26,800 commits in five days; 2026-11-25:
        63% of 51,877 in 22 days, because `why_at` made every record differ and a fixed idle interval was rarely reached."""
        if self._hb_failing or self._last_hb_state is None or self._hb_stop.is_set():
            return False      # (stopping: the last record must not promise a beat in an hour)
        self._hb_pending = False
        if _heartbeat_state(info) != self._last_hb_state:
            # A changed record. Pause, update state and version go out at once (URGENT_FIELDS). Anything else (a claim, a run's
            # end, a reason: each already wrote its own commit to the control repo) waits until `heartbeat_change_seconds`
            # have passed since the last push and then goes out once, with the latest state: the loop wakes at the end of the
            # window (_heartbeat_wait_s), so the last state of a burst is never dropped. The window is never longer than
            # `heartbeat_seconds`, so a lease is renewed no later than before. 2026-11-25: 21 pushes in 13 minutes from one machine.
            if _urgent_state(info) != self._last_hb_urgent:
                return False
            if time.monotonic() - self._last_hb_write < config.heartbeat_change_gap(self.cfg) - HEARTBEAT_TOLERANCE_S:
                self._hb_pending = True
                return True
            return False
        # Unchanged: wait out the gap. Busy, that is `heartbeat_seconds` (a kick every poll must not push every poll);
        # idle, the doubled gap. A second of tolerance: a wake a hair early must not slide into the next interval.
        need = float(self.cfg.heartbeat_seconds) if self._hb_busy(runs) else self._idle_gap
        return time.monotonic() - self._last_hb_write < need - HEARTBEAT_TOLERANCE_S

    def _stop_run(self, r: Running) -> None:
        """Stop a run in whatever stage it is: the agent, a job, a generate step or an acceptance check, with
        every process it started. Nothing further starts for it."""
        try:
            if r.run_dir and r.run_dir.exists():
                (r.run_dir / "STOP").write_text(iso(), encoding="utf-8")
        except OSError as e:
            self.log(f"could not write the STOP file of {r.key}: {e}")
        r.procs.stop()
        if r.proc and r.proc.poll() is None:     # a cloud session's local launcher is not in the scope
            kill_tree(r.proc)

    # -- scheduling ---------------------------------------------------------------------------
    @property
    def paused_here(self) -> bool:
        return (self.cfg.home / "PAUSED").exists()

    @property
    def team_pause(self) -> dict | None:
        try:
            return self.control.team_paused()
        except Exception:
            return None

    @property
    def host_pause(self) -> dict | None:
        """{host, by, at, reason} while this machine is paused from elsewhere (`work pause --host`, hostpause.py)."""
        try:
            return hostpause.get(self.control.root, self.cfg.host)
        except Exception:
            return None

    @property
    def paused(self) -> bool:
        """This machine (`work worker pause`, or `work pause --host` from any machine) or the whole team (`work pause --all`,
        a file in the control repo)."""
        return self.paused_here or self.team_pause is not None or self.host_pause is not None

    # settings whose change the tick logs once (adapters and vendors have their own line, _sync_adapters)
    WATCHED_SETTINGS = tuple(k for k in config.RELOADABLE if k not in ("adapters", "vendors"))

    def _settings_digest(self) -> dict:
        return {k: repr(getattr(self.cfg, k, None)) for k in self.WATCHED_SETTINGS}

    def _reload_settings(self) -> list[str]:
        """team.toml and worker.toml changes apply without a restart (config.reload_shared): [merge], [slots], [notify],
        [studio], [teams] and the rest of config.RELOADABLE. One log line names what changed. 2026-11-27 (#67): a host
        kept running the nightly full check after `full_check_every = 0` and nothing said whether it had the change."""
        before = self._settings_digest()
        config.reload_shared(self.cfg)
        for w in self.cfg.warnings:                  # about team.toml (it does not parse: the settings in use stay), each said once
            if w.startswith(str(self.cfg.team_path)) and ("*", f"team-settings:{w}") not in self._skipped:
                self._skip_once("*", f"team-settings:{w}", w)
                self._notify_team_file()
        after = self._settings_digest()
        changed = [k for k in self.WATCHED_SETTINGS if before[k] != after[k]]
        if changed:
            self.log(f"settings changed: {', '.join(changed)}; new work uses them (what is already running finishes "
                     f"on the settings it started with)")
        return changed

    def tick(self, once: bool = False) -> int:
        self.control.refresh()
        self._reload_settings()                      # team.toml and worker.toml changes apply without a restart
        self.requeue_expired()
        self.reconcile_claimed(force=once)
        team = self.team_pause
        if team is not None:
            who = f"{team.get('by') or 'someone'} since {team.get('at', '?')}" + (f": {team['reason']}" if team.get("reason") else "")
            self._idle = f"Team paused by {who} (`work resume --all`); finishing running tasks only."
            self._skip_once("*", "team-paused", f"team paused by {who} (`work resume --all`); finishing running tasks only")
            self._end_drain()                        # a pause is not a drain: the other machines need not wait for it
            return 0
        self._skipped.discard(("*", "team-paused"))
        try:
            self._update_housekeeping()              # before the pause check: it lifts the pause an update left behind
        except Exception as e:
            self.log(f"update housekeeping failed: {type(e).__name__}: {e}")
        if self.paused_here:
            self._idle = "Paused (`work worker resume`); finishing running tasks only."
            self._skip_once("*", "paused", "worker paused (`work worker resume` to continue); finishing running tasks only")
            self._end_drain()
            return 0
        self._skipped.discard(("*", "paused"))
        remote = self.host_pause
        if remote is not None:                       # `work pause --host <this machine>` from anywhere (hostpause.py)
            said = hostpause.describe(remote)
            self._idle = f"Paused from the control repo, {said} (`work resume --host {self.cfg.host}`); finishing running tasks only."
            self._skip_once("*", "host-paused:" + str(remote.get("at")),
                            f"this machine is {said} (`work resume --host {self.cfg.host}`); finishing running tasks only")
            self._end_drain()
            return 0
        try:
            if self._auto_update():                  # the install script takes it from here, or this worker is
                return 0                             # draining for it: nothing new starts (claims, reviews, leads)
        except Exception as e:                       # the update is a convenience; the worker's work is not
            self._end_drain()
            self.log(f"idle update check failed: {type(e).__name__}: {e}")
        self._sync_adapters()
        self._refresh_caps()
        try:
            if any(not limits.live(r) for r in limits.read_all(self.control.root)):
                for v in self.control.drop_passed_limits():
                    self.log(f"the usage limit of {v} has passed; it is used again")
                    self._kick_heartbeat()
        except Exception as e:                       # housekeeping only: a passed record is ignored either way
            self.log(f"could not drop passed usage limits: {e}")
        # Headroom decides what may start, not whether the worker keeps its books: reconciling, publishing and
        # cloud claims go on under load. See resources.has_headroom for the rule.
        snapshot = load(self.cfg)
        local_ok, local_why = has_headroom(self.cfg, snapshot)
        cloud_ok, cloud_why = has_headroom(self.cfg, snapshot, remote=True)
        self._no_room = {"local": "" if local_ok else local_why, "cloud": "" if cloud_ok else cloud_why}
        if not local_ok and "free disk" in local_why and self._collect_worktrees(force=True):
            snapshot = load(self.cfg)
            local_ok, local_why = has_headroom(self.cfg, snapshot)
            cloud_ok, cloud_why = has_headroom(self.cfg, snapshot, remote=True)
            self._no_room = {"local": "" if local_ok else local_why, "cloud": "" if cloud_ok else cloud_why}
        if not local_ok:
            self.log(f"no headroom ({local_why}); not claiming local work"
                     + ("" if not cloud_ok or not self._has_cloud() else ", cloud sessions may still start"))
        self._run_schedules()
        spend = (self.control.spend(), self.control.spend_usd_month())
        started = 0
        everything, waiting, indexes = [], [], {}
        self._flow = None
        why: dict[str, str] = {}
        self._why_now = why
        listed = self._load_mandates()
        for repo in self.cfg.repos:
            try:
                issues = listed[repo.name] if repo.name in listed else self.queue.list(repo.name)   # one list per repo per pass
            except Exception as e:
                self.log(f"cannot list {repo.name}: {e}")
                continue
            try:
                issues = issues + self._unlisted_approved(repo.name, issues)
            except Exception as e:
                self.log(f"cannot read the approved cards missing from the {repo.name} listing: {e}")
            try:
                self.reconcile_states(repo.name, issues)
            except Exception as e:
                self.log(f"reconcile {repo.name} failed: {e}")
            try:
                self._retry_base_red(repo.name, issues)
            except Exception as e:
                self.log(f"base-red retry {repo.name} failed: {e}")
            try:
                self._retry_tooling(repo.name, issues)
            except Exception as e:
                self.log(f"tooling retry {repo.name} failed: {e}")
            everything += issues
            index = {i.number: i for i in issues}
            ready = forecast.order([i for i in issues if i.state == "ready" and not i.closed], issues)
            if flow.limit(self.cfg):
                waiting += ready                     # one order across all repos, once each is listed (below)
                indexes[repo.name] = index
            else:
                started += self._start_ready(ready, spend, {repo.name: index})
        if flow.limit(self.cfg):                     # `[flow] max_open_jobs`: finish before starting
            self._flow_begin(everything)
            started += self._start_ready(self._flow.order(waiting), spend, indexes)
        self._why = why
        self._why_at = iso()
        self._idle = self._idle_reason(started, why)
        if not local_ok:
            self._idle = f"Machine too busy to start local work: {local_why}. " + self._idle
        else:
            self._run_merge_queue(once)          # it runs checks here: only with room for them
            try:
                self._idle_alarm(everything, started, once)
            except Exception as e:
                self.log(self.redact(f"idle alarm failed: {type(e).__name__}: {e}"))
        self._auto_rebuild(everything)
        try:
            self._rebuild_moved(everything)
        except Exception as e:
            self.log(f"rebuild after a moved dependency failed: {type(e).__name__}: {e}")
        self._announce_mandate_limits(everything)
        self._publish_handoffs(everything)
        self._daily_history(everything)
        self._notify(everything, spend)
        self._collect_worktrees()
        return started

    def _refresh_caps(self, force: bool = False) -> None:
        """Capabilities that come and go (the Docker daemon) are probed again every few minutes: a cap is dropped while
        its tool is down, so this machine stops claiming cards it would only fail."""
        if not force and time.monotonic() - getattr(self, "_last_caps", time.monotonic()) < CAPS_EVERY_S:
            return
        self._last_caps = time.monotonic()
        try:
            fresh = detect_caps(self.cfg)
        except Exception as e:
            self.log(f"could not re-detect capabilities: {e}")
            return
        gone, new = sorted(set(self.caps) - set(fresh)), sorted(set(fresh) - set(self.caps))
        if gone or new:
            self.log("capabilities changed: " + ", ".join([f"-{c}" for c in gone] + [f"+{c}" for c in new]))
        self.caps = fresh

"""Less churn in the control repo (2026-11-09): the owner's control repo had 26,800 commits in five days, 85% of them
heartbeats and merge-lease take/drop pairs made with nothing to do. The merge queue now takes its lease only when an
accepted task is waiting, and an idle worker whose record did not change rewrites it on a doubling gap (2026-11-25:
`heartbeat_seconds` up to `idle_heartbeat_max_seconds`) instead of every heartbeat. Leases held by a running task are
still renewed every heartbeat."""
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from workcard import config, mergeq, state
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.worker import Worker
from tests.conftest import git
from tests.test_studio_assets import LocalControl

K = "acme/app#1"


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 max_cpu_percent=101, min_free_ram_gb=0, merge={"queue": True})
    for d in ("claims", "locks", "tasks", "approved", "leases", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def accepted(ctl, key=K, by="me", **fields):
    rec = state.read(ctl.root, key)
    rec.update(state="accepted", code_repo="acme/app", accepted={"sha": "a" * 40, "by": by, "at": "t"}, **fields)
    state.write(ctl.root, rec)


def leases_taken(monkeypatch, ctl) -> list:
    taken = []

    def take(name, ttl):
        taken.append(name)
        return False                       # someone else holds it: the pass ends without a merge
    monkeypatch.setattr(ctl, "take_lease", take)
    return taken


# -- merge queue: no lease without work -------------------------------------------------------------------------
def test_an_empty_merge_queue_takes_no_lease(world, monkeypatch):
    _, _, ctl, w = world
    taken = leases_taken(monkeypatch, ctl)
    assert mergeq.MergeQueue(w).run("acme/app") == []
    assert taken == []


def test_an_accepted_task_makes_the_queue_take_its_lease(world, monkeypatch):
    _, _, ctl, w = world
    accepted(ctl)
    taken = leases_taken(monkeypatch, ctl)
    mergeq.MergeQueue(w).run("acme/app")
    assert taken == ["merge/acme__app"]


def test_tasks_that_cannot_merge_yet_take_no_lease(world, monkeypatch):
    """A merge failure with a live fix task waits for that fix; a task accepted by someone the queue does not merge for
    is not its business; a task in another repo is not this repo's work."""
    cfg, _, ctl, w = world
    accepted(ctl, merge_failure={"kind": "conflict", "fix": "acme/app#2"})
    state.write(ctl.root, {**state.read(ctl.root, "acme/app#2"), "state": "ready"})
    accepted(ctl, key="acme/other#3", by="lead:quests")
    state.write(ctl.root, {**state.read(ctl.root, "acme/other#3"), "code_repo": "acme/other"})
    cfg.merge = {"queue": True, "accepted_by": ["director"]}
    accepted(ctl, key="acme/app#4", by="lead:quests")
    taken = leases_taken(monkeypatch, ctl)
    assert mergeq.MergeQueue(w).run("acme/app") == []
    assert taken == []
    state.write(ctl.root, {**state.read(ctl.root, "acme/app#2"), "state": "cancelled"})   # the fix is gone: retry
    mergeq.MergeQueue(w).run("acme/app")
    assert taken == ["merge/acme__app"]


# -- heartbeats: idle and unchanged -> no commit ------------------------------------------------------------------
def heartbeats(monkeypatch, ctl) -> list:
    calls = []

    def hb(runs, info):
        calls.append((dict(runs), info))
        return set()
    monkeypatch.setattr(ctl, "heartbeat", hb)
    return calls


def age_last_write(w, seconds):
    """Pretend the last push was `seconds` ago (no real sleeps)."""
    w._last_hb_write = time.monotonic() - seconds


def gaps(calls) -> list:
    return [c[1]["heartbeat_interval_s"] for c in calls]


def run_here(w):
    from workcard.worker import Running
    w.running[K] = Running(key=K, run_id="r1", vendor="fake", slot="agent", repo="acme/app", scope=[], parallel_safe=True)


def test_an_idle_worker_doubles_its_gap_and_stops_at_the_cap(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.idle_heartbeat_max_seconds = 500
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    w.heartbeat()
    w.heartbeat()
    assert len(calls) == 1 and gaps(calls) == [60]           # the first goes out; the rest said the same, inside the gap
    for _ in range(6):
        age_last_write(w, w._idle_gap + 1)
        w.heartbeat()
    assert gaps(calls) == [60, 120, 240, 480, 500, 500, 500]  # doubled each time, then held at the cap
    age_last_write(w, 498)
    w.heartbeat()
    assert len(calls) == 7                                   # still inside the capped gap: nothing written
    assert time.monotonic() - w._last_hb_ok < 5              # a skipped write never looks like a failed one


def test_the_default_cap_is_an_hour_and_never_below_the_active_rhythm(world):
    cfg, _, _, _ = world
    assert config.idle_heartbeat_cap(cfg) == 3600
    cfg.idle_heartbeat_max_seconds, cfg.heartbeat_seconds = 30, 240
    assert config.idle_heartbeat_cap(cfg) == 240             # a cap under heartbeat_seconds would beat idle faster than busy


def test_work_resets_an_idle_worker_to_the_normal_rhythm_at_once(world, monkeypatch):
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    for _ in range(3):
        age_last_write(w, w._idle_gap + 1)
        w.heartbeat()
    assert gaps(calls) == [60, 120, 240, 480] and w._idle_gap == 480
    age_last_write(w, 61)                                    # (a change is pushed once the change window has passed)
    run_here(w)
    w.heartbeat()                                            # a claim arrived: no waiting out the 480 s
    assert len(calls) == 5 and gaps(calls)[-1] == 60 and w._idle_gap == 60
    del w.running[K]
    age_last_write(w, 61)
    w.heartbeat()                                            # it ended: a change, published at once, at the normal gap
    assert len(calls) == 6 and gaps(calls)[-1] == 60
    age_last_write(w, 61)
    w.heartbeat()
    assert gaps(calls)[-1] == 120                            # idle again: backs off again from the start


def test_a_review_counts_as_work(world, monkeypatch):
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    age_last_write(w, 61)
    w._side[K] = {"key": K, "kind": "lead review", "vendor": "fake", "slot": "agent"}
    w.heartbeat()                                            # the review started: a changed record
    age_last_write(w, 61)
    w.heartbeat()
    assert len(calls) == 3 and gaps(calls)[1:] == [60, 60]   # a beat every heartbeat_seconds while it reviews
    w._side.clear()
    age_last_write(w, 61)
    w.heartbeat()
    age_last_write(w, 61)
    w.heartbeat()
    assert gaps(calls)[-1] == 120


def test_a_held_lease_never_waits_longer_than_heartbeat_seconds(world, monkeypatch):
    """The lease lasts lease_ttl_seconds; the heartbeat renews it. Even after an hour idle the claim's first beat is at 60 s."""
    cfg, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    w._idle_gap = config.idle_heartbeat_cap(cfg)             # as if backed off to the cap
    age_last_write(w, 3600)
    run_here(w)
    w.heartbeat()                                            # the claim: a changed record, pushed at once
    assert len(calls) == 2 and gaps(calls)[-1] == cfg.heartbeat_seconds
    for _ in range(2):
        age_last_write(w, cfg.heartbeat_seconds)             # a heartbeat_seconds later: always a push, never skipped
        w.heartbeat()
    assert len(calls) == 4 and set(gaps(calls)[1:]) == {cfg.heartbeat_seconds} and w._idle_gap == cfg.heartbeat_seconds


def test_the_loop_wakes_every_heartbeat_seconds_and_a_kick_wakes_it_early(world):
    cfg, _, _, w = world
    waits = []

    def wait(t=None):
        waits.append(t)
        w._hb_stop.set()                                     # one turn of the loop, then stop
        return True
    w._hb_wake.wait = wait
    w._heartbeat_loop()
    assert waits == [cfg.heartbeat_seconds]                  # never an hour: heartbeat() keeps the gap, the lease needs this
    w._hb_stop.clear()
    w._hb_failing = True
    w._heartbeat_loop()
    assert waits[-1] == 15                                   # a failed push is retried soon
    w._hb_wake.clear()
    w._kick_heartbeat()
    assert w._hb_wake.is_set()


def test_a_busy_worker_kicked_every_poll_pushes_once_per_heartbeat_seconds(world, monkeypatch):
    """A kick follows every tick (poll_seconds = 30): with a run held and an unchanged record that must not be a commit each."""
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    calls = heartbeats(monkeypatch, ctl)
    run_here(w)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    w._last_hb_write = w._last_hb_ok = clock[0]
    w._last_hb_state = None
    w.heartbeat()                                            # first: the record is new
    assert len(calls) == 1
    for _ in range(8 * 8):                                   # eight heartbeat intervals of 30 s kicks
        clock[0] += 30
        w._kick_heartbeat()
        w.heartbeat()
    assert len(calls) == 1 + 8 and gaps(calls)[1:] == [240] * 8


def test_a_wake_a_hair_early_is_not_skipped_into_the_next_interval(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    calls = heartbeats(monkeypatch, ctl)
    run_here(w)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    w.heartbeat()                                            # the claim: pushed
    clock[0] += 239.5                                        # the loop woke half a second before the interval
    w.heartbeat()
    assert len(calls) == 2                                   # within the tolerance: pushed, not slid to the next wake
    clock[0] += 100                                          # a kick woke it 100 s into the interval and pushed nothing
    assert w._heartbeat_wait_s() == 140                      # the next wake is scheduled from the last write, not 240 s on


def test_a_stopping_worker_announces_the_short_gap(world, monkeypatch):
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    age_last_write(w, 61)
    w.heartbeat()
    w._hb_stop.set()
    w.heartbeat()
    assert gaps(calls) == [60, 120, 60]


def test_moving_figures_in_the_reasons_are_not_a_change_but_a_new_reason_is(world, monkeypatch):
    """An idle worker under load says `cpu 91.5% > 90%`, then 93.1%: the same reason, so the backoff must hold."""
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w._idle = "Machine too busy to start local work: cpu 91.5% > 90%. 1 ready task(s) not started. First: waiting 3 min"
    w._why = {K: "free ram 1.2GB < 2GB"}
    w.heartbeat()
    w._idle = "Machine too busy to start local work: cpu 93.1% > 90%. 1 ready task(s) not started. First: waiting 4 min"
    w._why = {K: "free ram 1.1GB < 2GB"}
    w.heartbeat()
    assert len(calls) == 1
    age_last_write(w, 61)
    w._why = {K: "scope overlaps acme/app#2 running on lap2"}      # a real change of reason
    w.heartbeat()
    age_last_write(w, 61)
    w._why = {K: "scope overlaps acme/app#3 running on lap2"}      # a different card number is a real change too
    w.heartbeat()
    assert len(calls) == 3


def test_why_at_alone_is_not_a_change(world, monkeypatch):
    """Before 2026-11-25 `why_at` moved every poll, so no idle record ever compared equal and every heartbeat was a commit."""
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    w._why_at = "2026-11-25T10:00:00+00:00"
    w.heartbeat()
    assert len(calls) == 1


def test_a_changed_record_goes_out_at_once(world, monkeypatch):
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    age_last_write(w, 61)                                    # a display change goes out once the change window has passed
    w._idle = "Nothing is ready to start."
    w.heartbeat()
    age_last_write(w, 61)
    w._why = {K: "scope overlaps acme/app#2 running on lap2"}
    w.heartbeat()
    w.heartbeat()
    assert len(calls) == 3 and calls[-1][1]["why"] == {K: "scope overlaps acme/app#2 running on lap2"}


def test_a_pause_or_a_failed_update_is_a_change(world, monkeypatch):
    """#48 put the version, the pause reason and a failed update's reason in the record: the other laptop reads them."""
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    monkeypatch.setattr("workcard.update.update_failed", lambda home: None)
    w.heartbeat()
    w.heartbeat()
    assert len(calls) == 1
    monkeypatch.setattr("workcard.update.update_failed", lambda home: "uv tool install failed: exit 1")
    w.heartbeat()
    assert len(calls) == 2 and calls[-1][1]["update_failed"] == "uv tool install failed: exit 1"
    (w.cfg.home / "PAUSED").parent.mkdir(parents=True, exist_ok=True)
    (w.cfg.home / "PAUSED").write_text("work update", encoding="utf-8")
    w.heartbeat()
    assert len(calls) == 3 and calls[-1][1]["paused"] is True


def test_load_numbers_alone_are_not_a_change(world, monkeypatch):
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    loads = iter([{"cpu_percent": 10.0, "free_ram_gb": 8.0}, {"cpu_percent": 55.0, "free_ram_gb": 7.5}])
    monkeypatch.setattr("workcard.worker.daemon.load", lambda cfg: next(loads))
    w.heartbeat()
    w.heartbeat()
    assert len(calls) == 1


def test_a_held_lease_is_renewed_every_heartbeat(world, monkeypatch):
    """Lease liveness is what other machines requeue on: with a claim held, nothing is ever skipped."""
    from workcard.worker import Running
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.running[K] = Running(key=K, run_id="r1", vendor="fake", slot="agent", repo="acme/app", scope=[], parallel_safe=True)
    for _ in range(3):
        age_last_write(w, w.cfg.heartbeat_seconds)           # one push per heartbeat_seconds while the claim is held
        w.heartbeat()
    assert len(calls) == 3 and all(c[0] == {K: ("r1", None)} for c in calls)
    del w.running[K]
    age_last_write(w, 61)
    w.heartbeat()                                            # the run ended: that is a change, and it goes out
    assert len(calls) == 4 and calls[-1][1]["running"] == []


def test_a_failed_heartbeat_is_never_skipped(world, monkeypatch):
    _, _, ctl, w = world
    calls = heartbeats(monkeypatch, ctl)
    w.heartbeat()
    w._hb_failing = True                                     # the last push failed: retry even if nothing changed
    w.heartbeat()
    assert len(calls) == 2 and not w._hb_failing


# -- the silence threshold every reader uses ------------------------------------------------------------------
NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)


def rec(age_s, **fields):
    return {"host": "lap1", "heartbeat": (NOW - timedelta(seconds=age_s)).isoformat(timespec="seconds"), **fields}


def test_an_idle_worker_inside_its_announced_interval_is_up_and_well_past_it_is_silent():
    cfg = Config(home=None, heartbeat_seconds=60)
    hourly = {"heartbeat_interval_s": 3600}
    assert not config.worker_silent(cfg, rec(3500, **hourly), NOW)         # beats hourly: 58 min since the last is normal
    assert not config.worker_silent(cfg, rec(3600 + 100, **hourly), NOW)   # a little late: inside the grace
    assert config.worker_silent(cfg, rec(3600 + 130, **hourly), NOW)       # well past it
    assert config.worker_silent(cfg, rec(200, heartbeat_interval_s=60), NOW)   # an active worker is silent after 3 beats
    assert not config.worker_silent(cfg, rec(170, heartbeat_interval_s=60), NOW)


def test_a_record_without_the_field_uses_the_old_rule():
    cfg = Config(home=None, heartbeat_seconds=60)
    assert not config.worker_silent(cfg, rec(170), NOW) and config.worker_silent(cfg, rec(190), NOW)   # 3 x heartbeat_seconds
    cfg.heartbeat_idle_seconds = 300                         # an older worker's own setting still widens the fallback
    assert not config.worker_silent(cfg, rec(350), NOW) and config.worker_silent(cfg, rec(370), NOW)
    assert config.worker_silent(cfg, {"host": "x"}, NOW)     # no timestamp at all


def test_the_readers_share_the_judgment(world):
    """why and update turns read the one helper: an hourly idle worker is up in both, the same age from an older Workcard is not."""
    from workcard import autoupdate, why
    cfg, _, _, _ = world
    t0 = datetime.now(timezone.utc)
    iso_ago = lambda s: (t0 - timedelta(seconds=s)).isoformat(timespec="seconds")
    w = {"host": "lap2", "heartbeat": iso_ago(1800), "heartbeat_interval_s": 3600, "commit": "n" * 40, "started": iso_ago(7200)}
    assert why._alive(cfg, w)
    assert not why._alive(cfg, {k: v for k, v in w.items() if k != "heartbeat_interval_s"})
    assert "lap2 has run on" in autoupdate.stagger("lap1", "n" * 40, [w], t0, 1200, 180)[1]   # lap2 is live and settled
    old = {k: v for k, v in w.items() if k != "heartbeat_interval_s"}
    assert "lap2 has run on" not in autoupdate.stagger("lap1", "n" * 40, [old], t0, 1200, 180)[1]   # silent by the old rule


# -- with real git: an idle pass costs no commit ---------------------------------------------------------------
@pytest.mark.slow
def test_idle_passes_add_no_commits_to_the_control_repo(env):
    c = env["make_cfg"]("lap1")
    c.merge = {"queue": True}
    w = Worker(c, queue=FileQueue(env["qdir"]), log=lambda m: None)
    w.control.ensure()
    w.heartbeat()                                            # first record: one commit
    mergeq.MergeQueue(w).run("acme/app")
    before = git("rev-list", "--count", "origin/main", cwd=w.control.root).stdout.strip()
    for _ in range(3):
        w.heartbeat()
        mergeq.MergeQueue(w).run("acme/app")
    w.control.refresh()
    assert git("rev-list", "--count", "origin/main", cwd=w.control.root).stdout.strip() == before
    assert not list((w.control.root / "leases").glob("*.json"))      # no merge lease was taken for an empty queue
    # ... and a claim keeps its lease renewed on every heartbeat, as before
    assert w.control.claim(K, "r1", "fake") == 1
    from workcard.worker import Running
    w.running[K] = Running(key=K, run_id="r1", vendor="fake", slot="agent", repo="acme/app", scope=[], parallel_safe=True)
    first = w.control.lease(K)["expires_at"]
    time.sleep(1.1)
    age_last_write(w, w.cfg.heartbeat_seconds)               # a held lease is renewed once heartbeat_seconds have passed since the last push
    w.heartbeat()
    w.control.refresh()
    assert w.control.lease(K)["expires_at"] > first


# -- heartbeats: a changed record is coalesced (2026-11-25) -------------------------------------------------------
# Measured the day #78 merged, heartbeat_seconds = 240, three busy machines: 21 heartbeat commits in 13 minutes from one of
# them, in bursts a few seconds apart (a claim, a review starting, a run ending: each already wrote its own commit), 48 of the
# last 100 control-repo commits. A changed record now waits out `heartbeat_change_seconds` (60) and is pushed once, latest state.
class Clock:
    """A driven clock plus the loop's own timing: `step(dt, change)` lets the loop wake when it asked to between events,
    then applies the change, kicks and beats, as the worker's tick does. Pushes are recorded in `.pushes` / `.infos`."""

    def __init__(self, w, monkeypatch, ctl):
        self.w, self.now, self.pushes, self.infos = w, 1000.0, [], []
        monkeypatch.setattr(time, "monotonic", lambda: self.now)

        def hb(runs, info):
            self.pushes.append(self.now)
            self.infos.append(info)
            return set()
        monkeypatch.setattr(ctl, "heartbeat", hb)
        w._last_hb_write = w._last_hb_ok = self.now
        w._last_hb_state = None
        w.heartbeat()                                        # the first heartbeat after start

    def run_until(self, t):
        while True:
            wait = self.w._heartbeat_wait_s()
            if self.now + wait > t:
                break
            self.now += wait                                 # the loop woke on its own, nobody kicked it
            self.w.heartbeat()
        self.now = t

    def step(self, dt, change=None):
        self.run_until(self.now + dt)
        if change:
            change(self.w)
        self.w._kick_heartbeat()
        self.w.heartbeat()


def burst(n):
    """The record changes every 5-20 s for n events, as on a busy machine."""
    import random
    rng = random.Random(7)
    return [(rng.uniform(5, 20), lambda w, i=i: setattr(w, "_idle", "reason " + "".join(chr(97 + (i * 7 + j) % 26) for j in range(5))))
            for i in range(n)]


def test_a_burst_of_changes_is_pushed_once_per_change_window_and_the_last_state_gets_out(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    run_here(w)
    c = Clock(w, monkeypatch, ctl)
    for dt, change in burst(48):
        c.step(dt, change)
    span = c.now - 1000.0
    assert span > 480                                        # eight minutes and more of changes, 48 of them
    assert 5 <= len(c.pushes) <= span / 60 + 2               # one per change window (renewals fall inside it), not one per change
    c.step(75)                                               # the burst is over: the trailing push publishes the final state
    assert c.infos[-1]["idle"] == w._idle
    n = len(c.pushes)
    c.step(230)
    assert len(c.pushes) == n + 1                            # then only the renewal, once per heartbeat_seconds


def test_the_trailing_push_comes_when_the_window_ends_not_when_the_next_change_does(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    run_here(w)
    c = Clock(w, monkeypatch, ctl)
    t0 = c.now
    c.step(10, lambda w: setattr(w, "_idle", "first change"))     # 10 s after the push: held back
    assert c.pushes == [t0]
    assert w._heartbeat_wait_s() == 50                       # the loop wakes at the end of the window, not 240 s on
    c.run_until(t0 + 61)
    assert c.pushes == [t0, t0 + 60] and c.infos[-1]["idle"] == "first change"


def test_pause_update_state_and_version_are_pushed_at_once_inside_the_window(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    run_here(w)
    monkeypatch.setattr("workcard.update.update_failed", lambda home: None)
    c = Clock(w, monkeypatch, ctl)
    n = len(c.pushes)
    c.step(3, lambda w: setattr(w, "_idle", "a display change"))
    assert len(c.pushes) == n                                # display state waits
    cfg.home.mkdir(parents=True, exist_ok=True)
    c.step(3, lambda w: (cfg.home / "PAUSED").write_text("work update", encoding="utf-8"))
    assert len(c.pushes) == n + 1 and c.infos[-1]["paused"] is True       # a pause goes out now (and takes the display change along)
    c.step(3, lambda w: monkeypatch.setattr(ctl, "team_paused", lambda: {"by": "me"}))
    assert len(c.pushes) == n + 2 and c.infos[-1]["team_paused"] is True
    c.step(3, lambda w: setattr(w, "_updating", {"since": "t", "to": "abc1234", "from": "def5678"}))
    assert len(c.pushes) == n + 3 and c.infos[-1]["updating"]["to"] == "abc1234"
    c.step(3, lambda w: setattr(w, "_update_state", {"auto": "idle", "target": "abc1234", "hold": "a run is in progress"}))
    assert len(c.pushes) == n + 4 and c.infos[-1]["update_hold"] == "a run is in progress"
    monkeypatch.setattr("workcard.update.update_failed", lambda home: "uv tool install failed")
    c.step(3)
    assert len(c.pushes) == n + 5 and c.infos[-1]["update_failed"] == "uv tool install failed"
    monkeypatch.setattr("workcard.update.install_info", lambda: {"version": "9.9.9", "commit": "f" * 40})
    c.step(3)
    assert len(c.pushes) == n + 6 and c.infos[-1]["version"] == "9.9.9" and c.infos[-1]["commit"] == "f" * 40


def test_with_a_lease_held_the_gap_between_pushes_never_exceeds_heartbeat_seconds(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    run_here(w)
    c = Clock(w, monkeypatch, ctl)
    for dt, change in burst(30):
        c.step(dt, change)
    for _ in range(40):                                      # then quiet kicks every poll
        c.step(30)
    gaps_ = [b - a for a, b in zip(c.pushes, c.pushes[1:])]
    assert len(gaps_) > 6 and max(gaps_) <= 240 + 1          # heartbeat_seconds plus the tolerance, never more
    # a window longer than the renewal gap is clamped to it, so coalescing can never stretch a renewal
    cfg.heartbeat_change_seconds = 900
    assert config.heartbeat_change_gap(cfg) == 240


def test_a_failed_push_is_retried_after_15_seconds_whatever_the_window(world, monkeypatch):
    cfg, _, ctl, w = world
    cfg.heartbeat_seconds = 240
    run_here(w)
    c = Clock(w, monkeypatch, ctl)
    attempts = []

    def failing(runs, info):
        attempts.append(c.now)
        raise OSError("push rejected")
    monkeypatch.setattr(ctl, "heartbeat", failing)
    c.step(70, lambda w: setattr(w, "_idle", "changed after the window"))
    assert attempts == [c.now] and w._hb_failing and w._heartbeat_wait_s() == 15
    c.run_until(c.now + 15)                                  # the loop wakes by itself after 15 s
    assert len(attempts) == 2 and attempts[1] - attempts[0] == 15      # retried then, not held for another change window
    c.step(1, lambda w: setattr(w, "_idle", "changed again"))
    assert len(attempts) == 3                                # a failing worker pushes every attempt: no window applies


def test_an_idle_worker_keeps_its_backoff_with_kicks_every_poll(world, monkeypatch):
    cfg, _, ctl, w = world
    c = Clock(w, monkeypatch, ctl)
    for _ in range(60):                                      # half an hour of 30 s kicks, nothing changes
        c.step(30)
    assert [round(b - a) for a, b in zip(c.pushes, c.pushes[1:])] == [60, 120, 240, 480, 960][:len(c.pushes) - 1]
    assert [i["heartbeat_interval_s"] for i in c.infos] == [60, 120, 240, 480, 960, 1920][:len(c.pushes)]

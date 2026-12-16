"""2026-11-09: workers killed for an update left their leases live for ten minutes, and the scopes blocked
overlapping cards on both laptops. A worker that starts requeues the runs an earlier process of itself left."""
import pytest

from workcard.control import ControlRepo, home_id
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.test_worker import add_task, run_workers

KEY = "acme/app#{}"


def _orphan(env, q, host="lap1", **cfg):
    """A card some worker process claimed and is holding live (its lease has not expired)."""
    n = add_task(q, "orphan", goal="write o.txt", scope={"paths": ["o.txt"]})
    q.set_state("acme/app", n, "claimed")
    assert ControlRepo(env["make_cfg"](host, **cfg)).claim(KEY.format(n), "r-old", "fake", scope=["o.txt"])
    return n


def _start(env, q, host="lap1"):
    """A worker that starts and ticks once, with no vendor, so it requeues but never runs the card itself."""
    w = Worker(env["make_cfg"](host, vendors=[]), queue=q, log=lambda m: None)
    w.serve(once=True)
    w.control.refresh()
    return w


def test_home_id_is_stable_and_tells_homes_apart(tmp_path):
    assert home_id(tmp_path / "a") == home_id(tmp_path / "a")
    assert home_id(tmp_path / "a") != home_id(tmp_path / "b")
    assert str(tmp_path) not in home_id(tmp_path / "a")          # no paths in the shared control repo


def test_orphaned_here_only_for_this_host_and_home(env):
    ctl = ControlRepo(env["make_cfg"]("lap1"))
    mine = home_id(ctl.cfg.home)
    assert ctl.orphaned_here({"worker": "lap1", "vendor": "fake", "home": mine})
    assert ctl.orphaned_here({"worker": "lap1", "vendor": "fake"})                  # a claim from before homes
    assert not ctl.orphaned_here({"worker": "lap2", "vendor": "fake", "home": mine})
    assert not ctl.orphaned_here({"worker": "lap1", "vendor": "fake", "home": "0" * 12})
    assert not ctl.orphaned_here({"worker": "lap1", "vendor": "requeue", "home": mine})


@pytest.mark.slow
def test_restarted_worker_requeues_its_own_live_lease_at_once(env):
    q = FileQueue(env["qdir"])
    n = _orphan(env, q)
    w = _start(env, q)
    assert w.control.lease(KEY.format(n)) is None                     # the scope is free right away
    assert w.control.task(KEY.format(n))["state"] == "ready"
    assert q.get("acme/app", n).state == "ready"
    assert any("worker on lap1 restarted" in c and "last checkpoint" in c for c in q.comments("acme/app", n))

    run_workers(Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None))
    assert q.get("acme/app", n).state == "verified"                    # and the next run finishes it


@pytest.mark.slow
def test_restart_leaves_other_hosts_and_other_homes_alone(env):
    q = FileQueue(env["qdir"])
    other_host = _orphan(env, q, host="lap2")
    q2 = q.create("acme/app", "same host, other home", render_body(TaskCard(
        goal="write p.txt", acceptance=["true"], scope={"paths": ["p.txt"]})), ["fm:claimed"])
    assert ControlRepo(env["make_cfg"]("lap1", home=env["tmp"] / "lap1-second")).claim(
        KEY.format(q2), "r-twin", "fake", scope=["p.txt"])
    w = _start(env, q)
    assert w.control.lease(KEY.format(other_host))["run_id"] == "r-old"
    assert w.control.lease(KEY.format(q2))["run_id"] == "r-twin"
    assert q.get("acme/app", other_host).state == "claimed"
    assert q.get("acme/app", q2).state == "claimed"
    assert not any("restarted" in c for i in (other_host, q2) for c in q.comments("acme/app", i))


@pytest.mark.slow
def test_restart_never_reopens_a_run_that_submitted(env):
    q = FileQueue(env["qdir"])
    n = _orphan(env, q)
    old = ControlRepo(env["make_cfg"]("lap1"))
    assert old.submit(KEY.format(n), "r-old", 1, None, "verified")      # submitted, then the process was killed
    q.set_state("acme/app", n, "verified")
    stray = add_task(q, "stray lease", goal="write s.txt", scope={"paths": ["s.txt"]})
    assert old.claim(KEY.format(stray), "r-stray", "fake", scope=["s.txt"])
    old.set_task_state(KEY.format(stray), "verified")                 # finished, but a lease was left behind
    q.set_state("acme/app", stray, "verified")
    w = _start(env, q)
    for i in (n, stray):
        assert w.control.task(KEY.format(i))["state"] == "verified"
        assert q.get("acme/app", i).state == "verified"
    assert w.control.lease(KEY.format(stray)) is None

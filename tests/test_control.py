import threading

import pytest

from workcard.control import ControlRepo

pytestmark = pytest.mark.slow


def test_claim_race_exactly_one_winner(env):
    controls = [ControlRepo(env["make_cfg"](f"lap{i}")) for i in range(4)]
    for c in controls:
        c.ensure()
    results = {}

    def go(c):
        results[c.cfg.host] = c.claim("acme/app#1", f"run-{c.cfg.host}", "fake")

    threads = [threading.Thread(target=go, args=(c,)) for c in controls]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results.values()) == [False, False, False, True]
    controls[0].refresh()
    winner = [h for h, ok in results.items() if ok][0]
    assert controls[0].active_claim("acme/app#1")["worker"] == winner


def test_expired_lease_can_be_reclaimed(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    assert a.claim("acme/app#7", "r1", "fake")
    assert not b.claim("acme/app#7", "r2", "fake")
    a.cfg.lease_ttl_seconds = -600        # lapA goes silent: its next heartbeat leaves an expired lease
    assert a.heartbeat({"acme/app#7": ("r1", None)}, {"host": "lapA"}) == set()
    assert b.claim("acme/app#7", "r2", "fake")


def test_release_records_spend(env, tmp_path):
    a = ControlRepo(env["make_cfg"]("lapA"))
    assert a.claim("acme/app#3", "r1", "claude")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "result.json").write_text('{"ok": true}')
    a.release("acme/app#3", "r1", run_dir, ("claude", 1234))
    a.refresh()
    assert a.active_claim("acme/app#3") is None
    assert a.spend() == {"claude": 1234}
    assert a.results() == [{"ok": True}]

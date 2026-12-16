"""2026-11-27, issue #71: read-only commands contended with the worker for the control clone.

`work status` and `work why` refreshed (fetch, then a hard reset under the clone's lock) the same control clone the worker
uses. A session polling `work status` every 30 s on a host short of memory added to a `git reset` that ran past 120 s,
left `.git/index.lock` behind, failed heartbeats for eight minutes and cost a card its lease. The worker's removal of a
stale index.lock (STALE_INDEX_LOCK_MIN) was built on 26 Nov. What this file pins: a read-only command never waits for
the clone's lock and never runs git while anything else holds it; it reads the clone as it is when it was refreshed
recently, refreshes only under a lock it gets at once, and says how old the data is otherwise; and a git of its own that
is killed for its timeout leaves no index.lock."""
import os
import re
import subprocess
import sys
import threading
import time

import pytest

from workcard import board, cli
from workcard import control as control_mod
from workcard.control import READ_FRESH_S, ControlRepo, mark_read_only_process, read_only_command
from workcard.queue import FileQueue


@pytest.fixture(autouse=True)
def _process_mode():
    yield
    mark_read_only_process(False)


@pytest.fixture
def clone(env):
    """The worker's clone on this machine (lap1) and another machine (lap2) that moves origin on."""
    cfg = env["make_cfg"]("lap1")
    worker = ControlRepo(cfg)
    worker.transact(lambda root: (root / "notes").mkdir(exist_ok=True) or
                    (root / "notes" / "lap1.txt").write_text("lap1", encoding="utf-8"), "hello")
    other = ControlRepo(env["make_cfg"]("lap2"))
    return cfg, worker, other


def age_stamp(ctl, seconds):
    t = time.time() - seconds
    os.utime(ctl.root / ".git" / "fm-refreshed", (t, t))


def git_calls(monkeypatch):
    calls = []
    real = control_mod.run

    def spy(cmd, *a, **kw):
        calls.append(list(cmd[1:3]))
        return real(cmd, *a, **kw)
    monkeypatch.setattr(control_mod, "run", spy)
    return calls


def test_the_read_only_commands_are_listed_in_code():
    p = cli.build_parser()
    ro = {argv: read_only_command(p.parse_args(argv.split())) for argv in (
        "status", "why acme/app#1", "tree acme/app#1", "locks", "limits", "limits list", "events", "stats", "doctor",
        "studio", "studio show", "studio preset list", "limits clear codex", "studio apply x.toml", "studio plan M1",
        "accept acme/app#1 --sha abc", "lock src/x.cs", "release acme/app#1")}
    assert [k for k, v in ro.items() if v] == ["status", "why acme/app#1", "tree acme/app#1", "locks", "limits",
                                                "limits list", "events", "stats", "doctor", "studio", "studio show",
                                                "studio preset list"]


def test_fm_status_marks_its_process_read_only_and_fm_accept_does_not(monkeypatch, clone):
    cfg = clone[0]
    monkeypatch.setenv("FOREMAN_HOME", str(cfg.home))        # never this machine's real Workcard home
    seen = {}
    monkeypatch.setattr(cli, "cmd_status", lambda a: seen.setdefault("status", ControlRepo(cfg).reads_only))
    monkeypatch.setattr(cli, "cmd_accept", lambda a: seen.setdefault("accept", ControlRepo(cfg).reads_only))
    cli.main(["status"])
    monkeypatch.setattr(cli, "_normalize_keys", lambda a: None)
    cli.main(["accept", "acme/app#1", "--sha", "abc"])
    assert seen == {"status": True, "accept": False}


def test_a_held_worker_lock_does_not_make_fm_status_wait_or_write(monkeypatch, clone, tmp_path):
    cfg, worker, other = clone
    other.transact(lambda root: (root / "notes" / "lap2.txt").write_text("lap2", encoding="utf-8"),
                   "lap2 moved origin on")
    age_stamp(worker, READ_FRESH_S + 600)                     # the worker has not refreshed for a while ...
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (cfg.home / "control.lock").write_text(f"{holder.pid}:held-by-the-worker", encoding="utf-8")   # ... and holds it
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worker.root, capture_output=True, text=True).stdout
        calls = git_calls(monkeypatch)
        mark_read_only_process(True)                          # what cli.main does for `work status`
        ctl = ControlRepo(cfg)
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("lines", board.status_lines(cfg, FileQueue(tmp_path / "q"),
                                                                                         ctl)))
        started = time.monotonic()
        t.start()
        t.join(10)
        took = time.monotonic() - started
        assert not t.is_alive() and took < 5, f"work status waited {took:.0f} s for the worker's lock"
        assert calls == []                                    # no fetch, no reset, not even a rev-parse
        assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=worker.root, capture_output=True,
                              text=True).stdout == head
        assert not (worker.root / "notes" / "lap2.txt").exists()          # the clone was read as it was
        assert any(re.search(r"control data from 1[12] min ago \(the clone is in use by", l)
                   for l in out["lines"]), out["lines"]
        assert (cfg.home / "control.lock").read_text(encoding="utf-8").startswith(f"{holder.pid}:")
    finally:
        holder.kill()


def test_a_recent_refresh_is_read_without_any_git(monkeypatch, clone):
    cfg, worker, _ = clone
    calls = git_calls(monkeypatch)
    ctl = ControlRepo(cfg)
    ctl.reads_only = True
    ctl.refresh()                                             # the worker's tick refreshed it seconds ago
    assert calls == [] and ctl.read_note is None


def test_a_stale_clone_with_a_free_lock_is_refreshed(clone):
    cfg, worker, other = clone
    other.transact(lambda root: (root / "notes" / "lap2.txt").write_text("lap2", encoding="utf-8"),
                   "lap2 moved origin on")
    age_stamp(worker, READ_FRESH_S + 1)
    ctl = ControlRepo(cfg)
    ctl.reads_only = True
    ctl.refresh()
    assert (worker.root / "notes" / "lap2.txt").exists() and ctl.read_note is None
    assert ctl.refreshed_age() < 5 and not (cfg.home / "control.lock").exists()


def test_a_read_only_command_never_leaves_index_lock(monkeypatch, clone):
    cfg, worker, other = clone
    other.transact(lambda root: (root / "notes" / "lap2.txt").write_text("lap2", encoding="utf-8"),
                   "lap2 moved origin on")
    age_stamp(worker, READ_FRESH_S + 1)
    real = control_mod.run
    index_lock = worker.root / ".git" / "index.lock"

    def slow_reset(cmd, *a, **kw):                            # a reset on a starved host: killed at its timeout,
        if cmd[1:2] in (["reset"], ["checkout"]):             # its index.lock left behind
            index_lock.write_text("", encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 120)
        return real(cmd, *a, **kw)
    monkeypatch.setattr(control_mod, "run", slow_reset)
    monkeypatch.setattr(control_mod, "git_running_in", lambda folder, index_only=False: False)
    ctl = ControlRepo(cfg)
    ctl.reads_only = True
    ctl.refresh()                                             # no traceback for a read
    assert not index_lock.exists()
    assert ctl.read_note and "refreshing it failed: TimeoutExpired" in ctl.read_note
    assert not (cfg.home / "control.lock").exists()           # and the clone's lock is free again

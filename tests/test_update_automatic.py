"""2026-11-26: "What I really wanted was for me never having to run work update again." Updates without a person.

`[update] auto = "idle"` (2026-11-24) was never switched on: a busy board is never idle, an open app held it for good, a
failed update stuck for good, and nothing had run the install script from inside the worker's own task. The same day
(#93) an `work update` left a machine with no `foreman` module at all. This file covers what closes those gaps:

A. `auto = "drain"`: behind and its turn, a worker stops starting work, lets running work finish, installs.
B. `stop_apps`: the automatic update stops the apps' `work mcp` servers, as `work update` does.
C. the update lock, the installer's retries and a rollback that really restores (the install script runs here for
   real, against tests/fake_update_tools.py: PowerShell on Windows, bash elsewhere and under Git Bash).
D. a failure does not stick: the marker clears on the target commit, a newer commit is one new try, three failures hold.
E. after the update the worker claims again by itself.
F. `work status` and `work doctor` say per machine where it stands.

Nothing here touches the real install: every script is generated with a fake `work`, a fake installer, fake service
commands, a tool folder under tmp_path, and no command-line pattern that could match a real worker.
"""
import dataclasses
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from workcard import autoupdate, board, cli, detect, doctor, notify, state, studio, update, updatelock
from workcard.autoupdate import Facts, decide, stagger
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, now, read_json, write_json
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

OLD, NEW, NEWER = "0" * 40, "a" * 40, "c" * 40
SPEC = "foreman[managed] @ git+https://github.com/o/r"
REPO = "acme/app"
FAKE = Path(__file__).with_name("fake_update_tools.py")
ROOT = Path(__file__).resolve().parent.parent
WINDOWS = platform.system() == "Windows"
AT = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


# -- a worker, a control repo and an update that is never really installed -------------------------------------------------
@pytest.fixture
def world(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg(REPO)],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0,
                 update={"source": SPEC, "auto": "drain"})
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q, logs = LocalControl(cfg), FileQueue(cfg.queue_path), []
    box = {"installed": OLD, "target": NEW, "lookups": 0, "apps": []}

    def lookup(spec):
        box["lookups"] += 1
        return box["target"]
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": box["installed"]})
    monkeypatch.setattr(update, "expected_commit", lookup)
    monkeypatch.setattr(update, "app_servers", lambda tool=None: list(box["apps"]))
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    started = []

    def start(cfg_, spec, expect, say=print):                 # what update.start_unattended leaves behind, minus the script
        started.append(expect)
        (cfg_.home / "PAUSED").write_text(f"{update.AUTO_PAUSE} to {expect[:7]} since {iso()}\n", encoding="utf-8")
        update.record_attempt(cfg_.home, expect, box["installed"])
        return True
    monkeypatch.setattr(update, "start_unattended", start)
    return cfg, ctl, q, logs, started, box


def worker(world, host=None):
    """A worker process (a new one is what a restart is). What it would start is recorded, not run."""
    cfg, ctl, q, logs, started, box = world
    if host:
        cfg = dataclasses.replace(cfg, host=host)
    w = Worker(cfg, queue=q, control=LocalControl(cfg) if host else ctl, log=logs.append)
    w.did = []
    w._try_start = lambda issue, spend, index: w.did.append(f"claim {issue.key}") and False
    w.reconcile_states = lambda repo, issues: w.did.append("reviews and leads")
    w._run_merge_queue = lambda once=False: w.did.append("merge queue")
    return w


def card(q, title, state_="ready"):
    n = q.create(REPO, title, render_body(TaskCard(goal=f"write the {title} for the quest log", acceptance=["true"])),
                 [f"fm:{state_}"])
    return q.get(REPO, n)


def record(ctl, host="lap1"):
    return json.loads((ctl.root / "workers" / f"{host}.json").read_text())


def busy(w, key=f"{REPO}#7"):
    w._side[key] = {"key": key, "kind": "lead review", "vendor": "fake", "slot": "agent"}


# == A. drain ==============================================================================================================
def test_drain_starts_nothing_new_while_work_runs_installs_when_it_ends_and_claims_again_by_itself(world):
    cfg, ctl, q, logs, started, box = world
    card(q, "aura tests")
    w = worker(world)
    busy(w)                                                    # a review is running on this machine
    assert w.tick() == 0
    assert w.did == [] and started == []                       # no claim, no review, no lead session, no merge pass, no install
    assert not (cfg.home / "PAUSED").exists()                  # a drain is not a person's pause
    up = record(ctl)["updating"]
    assert up["phase"] == "draining" and up["to"] == NEW and up["from"] == OLD
    w.heartbeat()
    hb = record(ctl)
    assert hb["updating"] == up and hb["update_auto"] == "drain" and "draining: 1 run(s) in progress" in hb["update_wait"]
    assert "Draining for the update to aaaaaaa" in hb["idle"] and hb["paused"] is False
    assert w.tick() == 0 and w.did == [] and started == []     # still running: still draining, said once
    assert sum("drain: behind aaaaaaa" in l for l in logs) == 1
    w._side.clear()                                            # the review ends
    assert w.tick() == 0
    assert started == [NEW] and w.did == []
    assert "phase" not in record(ctl)["updating"] and record(ctl)["updating"]["to"] == NEW
    assert sum("drain: updating 0000000 -> aaaaaaa" in l for l in logs) == 1
    # the script installs NEW and starts the worker again; say it even left the automatic PAUSED behind
    box["installed"] = NEW
    again = worker(world)
    assert again.tick() == 0
    assert not (cfg.home / "PAUSED").exists()                  # nobody ran `work worker resume`
    assert f"claim {REPO}#1" in again.did and "reviews and leads" in again.did and "merge queue" in again.did
    again.heartbeat()
    hb = record(ctl)
    assert hb["commit"] == NEW and hb["updating"] is None and hb["paused"] is False and hb["update_wait"] is None
    assert update.attempts(cfg.home)[0]["result"] == "ok"


def test_without_drain_the_same_busy_worker_goes_on_claiming_and_never_updates(world):
    cfg, ctl, q, logs, started, box = world
    cfg.update = {"source": SPEC, "auto": "idle"}              # 2026-11-24's mode: only with nothing to do
    card(q, "aura tests")
    w = worker(world)
    busy(w)
    for _ in range(3):
        w.tick()
    assert started == [] and w.did.count(f"claim {REPO}#1") == 3 and w._updating is None


def test_a_persons_pause_is_left_alone_and_the_automatic_one_only_while_no_install_runs(world):
    cfg, ctl, q, logs, started, box = world
    w = worker(world)
    (cfg.home / "PAUSED").write_text("paused by me: play-testing\n", encoding="utf-8")
    w.tick()
    assert (cfg.home / "PAUSED").exists() and w.did == [] and started == []
    (cfg.home / "PAUSED").write_text(f"{update.AUTO_PAUSE} to aaaaaaa since {iso()}\n", encoding="utf-8")
    (cfg.home / updatelock.NAME).write_text(f"pid=1\nsince={int(time.time())}\n", encoding="ascii")
    w.tick()
    assert (cfg.home / "PAUSED").exists()                      # the install script is at work: its pause stands
    (cfg.home / updatelock.NAME).unlink()
    box["installed"] = NEW
    w.tick()
    assert not (cfg.home / "PAUSED").exists() and any("lifted the pause the automatic update left behind" in l for l in logs)


def test_a_person_pausing_a_draining_machine_ends_the_drain_so_the_others_need_not_wait(world):
    cfg, ctl, q, logs, started, box = world
    w = worker(world)
    busy(w)
    assert w.tick() == 0 and w._drain and record(ctl)["updating"]["phase"] == "draining"
    (cfg.home / "PAUSED").write_text("paused by me\n", encoding="utf-8")
    w.tick()
    w.heartbeat()
    assert w._drain is None and record(ctl)["updating"] is None and record(ctl)["paused"] is True
    assert (cfg.home / "PAUSED").exists() and started == []


def test_a_drain_gives_up_after_drain_minutes_claims_again_and_tries_later(world):
    cfg, ctl, q, logs, started, box = world
    cfg.update = {"source": SPEC, "auto": "drain", "drain_minutes": 1}
    card(q, "aura tests")
    w = worker(world)
    busy(w)
    assert w.tick() == 0 and w.did == [] and w._drain
    w._drain["mono"] -= 61                                     # a minute later the review still runs
    w.tick()
    assert f"claim {REPO}#1" in w.did and started == [] and w._drain is None and w._updating is None
    w.heartbeat()
    assert record(ctl)["updating"] is None and "gave up after 1 min" in record(ctl)["update_wait"]
    w.did.clear()
    w.tick()                                                   # not straight back into a drain
    assert f"claim {REPO}#1" in w.did and w._drain is None
    assert sum("work is still running after 1 min" in l for l in logs) == 1
    w._drain_retry_at = time.monotonic() - 1                   # half an hour on
    w.did.clear()
    assert w.tick() == 0 and w.did == [] and w._drain
    assert sum("drain: behind aaaaaaa" in l for l in logs) == 2


def test_only_one_machine_drains_at_a_time_and_the_second_waits_for_the_first_to_settle(world):
    cfg, ctl, q, logs, started, box = world
    card(q, "aura tests")
    one, two = worker(world), worker(world, "lap2")
    busy(one), busy(two, f"{REPO}#8")
    assert one.tick() == 0 and one._drain
    one.heartbeat()
    two.tick()
    assert two._drain is None and f"claim {REPO}#1" in two.did             # lap2 goes on working
    assert "lap1 is draining for its update" in two._update_state["wait"]
    assert "updating" not in (read_json(ctl.root / "workers" / "lap2.json") or {})
    # lap1 installs and comes back on NEW; lap2 waits out settle_minutes from lap1's start, then drains itself
    fresh = {**record(ctl), "updating": None, "commit": NEW, "running": [], "heartbeat": iso(),
             "started": iso(now() - timedelta(minutes=5))}
    write_json(ctl.root / "workers" / "lap1.json", fresh)
    two.did.clear()
    two.tick()
    assert two._drain is None and two.did and "settle" in two._update_state["wait"] and "lap1 (5 of 20 min)" in two._update_state["wait"]
    write_json(ctl.root / "workers" / "lap1.json", {**fresh, "started": iso(now() - timedelta(minutes=21))})
    two.did.clear()
    assert two.tick() == 0 and two.did == [] and two._drain
    assert record(ctl, "lap2")["updating"]["phase"] == "draining"


def test_two_workers_that_both_want_to_drain_cannot_both_write_the_record(world):
    cfg, ctl, q, logs, started, box = world
    going = {"host": "lap0", "heartbeat": iso(), "commit": OLD, "update_auto": "drain",
             "updating": {"since": iso(), "to": NEW, "phase": "draining"}}
    w = worker(world)
    busy(w)
    seen = iter([[]])                                          # what this worker saw: nobody; then lap0 got there first
    w.control.workers = lambda: next(seen)
    write_json(ctl.root / "workers" / "lap0.json", going)
    assert w._auto_update() is False and w._drain is None and w._updating is None


def test_a_draining_record_counts_as_under_way_while_the_worker_heartbeats_and_never_as_a_failed_update():
    rec = lambda age_s, minutes: {"host": "lap1", "commit": OLD, "update_auto": "drain", "running": ["a/b#1"],
                                  "heartbeat": iso(AT - timedelta(seconds=age_s)),
                                  "updating": {"since": iso(AT - timedelta(minutes=minutes)), "to": NEW, "phase": "draining"}}
    me = {"host": "lap2", "commit": OLD, "update_auto": "drain", "heartbeat": iso(AT)}
    turn = lambda r: stagger("lap2", NEW, [r, me], AT, 1200, 180)
    assert turn(rec(30, 5))[0] is False
    ok, why = turn(rec(30, 80))                                # 80 minutes into a 90-minute drain: still its turn
    assert ok is False and why.startswith("lap1 is draining for its update")
    assert autoupdate.is_updating(rec(30, 80), AT) and not autoupdate.did_not_come_back(rec(30, 80), AT)
    off = rec(3 * 3600, 200)                                   # the machine was switched off while draining
    assert not autoupdate.is_updating(off, AT) and not autoupdate.did_not_come_back(off, AT)
    assert turn(off) == (True, "first among the workers that are behind")
    assert autoupdate.stuck([off], AT) == []


def test_the_target_is_looked_up_at_once_when_another_worker_runs_a_commit_this_one_has_not_heard_of(world):
    cfg, ctl, q, logs, started, box = world
    box["installed"] = box["target"] = NEW                     # on target: nothing to do
    w = worker(world)
    for _ in range(3):
        assert w._auto_update() is False
    assert box["lookups"] == 1                                 # asked once, then cached for half an hour
    box["target"] = NEWER                                      # a merge; lap2 was updated by hand
    write_json(ctl.root / "workers" / "lap2.json", {"host": "lap2", "heartbeat": iso(), "commit": NEWER,
                                                    "started": iso(now() - timedelta(minutes=30))})
    busy(w)
    assert w._auto_update() is True and box["lookups"] == 2 and w._drain["to"] == NEWER
    for _ in range(3):
        w._auto_update()
    assert box["lookups"] == 2                                 # each commit causes one lookup


def test_a_draining_machine_is_not_a_stall(world, hook):
    cfg, ctl, q, logs, started, box = world
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD", "stalled_after_minutes": 30, "events": ["stalled"]}
    card(q, "mail tests", "blocked")
    card(q, "aura tests")
    rec = {**state.read(ctl.root, f"{REPO}#1"), "state": "blocked", "generation": 1, "blocked_reason": "its checks failed twice",
           "history": [{"at": iso(now() - timedelta(minutes=120)), "event": "set blocked", "state": "blocked"}]}
    write_json(state.path(ctl.root, f"{REPO}#1"), rec)
    w = worker(world)
    w._why = {f"{REPO}#2": "No agent or slot on this machine can take it."}

    def seen_for(minutes):
        w._stall_seen = None
        assert w._stalled_event(q.list(REPO), at=now() - timedelta(minutes=minutes)) is None
        return w._stalled_event(q.list(REPO))
    assert seen_for(90)                                        # the stall itself, for comparison
    # this machine drains: it holds a claim whose run is finishing (nothing in `running` any more)
    write_json(ctl.root / "claims" / "acme__app__9.json", {"key": f"{REPO}#9", "worker": "lap1", "run_id": "r",
                                                          "expires_at": iso(now() + timedelta(hours=1))})
    assert w._auto_update() is True and w._updating["phase"] == "draining"
    assert seen_for(90) is None                                # nothing can move *because* it drains: not a stop
    w._notify(q.list(REPO), ({}, {}))
    assert hook == []
    # and seen from another machine: its record says draining
    w.heartbeat()
    other = worker(world, "lap2")
    other._why = dict(w._why)
    other._stall_seen = None
    assert other._stalled_event(q.list(REPO), at=now() - timedelta(minutes=90)) is None
    assert other._stalled_event(q.list(REPO)) is None
    w._end_drain()
    assert seen_for(90)


# == B. open apps ==========================================================================================================
def test_stop_apps_true_goes_ahead_where_false_holds(world):
    cfg, ctl, q, logs, started, box = world
    box["apps"] = ["4242: fm.exe mcp"]
    w = worker(world)
    assert w._auto_update() is False and w._auto_update() is False and started == []
    assert "stop_apps is off" in w._update_state["hold"] and "work mcp" in w._update_state["hold"]
    assert len([l for l in logs if "waits for the apps" in l]) == 1
    busy(w)
    assert w._auto_update() is False and w._drain is None      # it does not drain for an update that would then wait
    w._side.clear()
    cfg.update = {"source": SPEC, "auto": "drain", "stop_apps": True}
    assert w._auto_update() is True and started == [NEW]
    assert decide(Facts(auto="drain", installed=OLD, target=NEW, apps=("1: work mcp",)))[1] == "apps"
    assert decide(Facts(auto="drain", installed=OLD, target=NEW, apps=("1: work mcp",), stop_apps=True)) == (True, "go", "")
    assert decide(Facts(auto="idle", installed=OLD, target=NEW, apps=("1: work mcp",), stop_apps=True))[0] is True


def test_the_new_settings_are_validated_and_default_to_todays_behaviour():
    st, bad = autoupdate.settings({"source": SPEC, "auto": "drain"})
    assert bad == [] and st["auto"] == "drain" and st["drain_minutes"] == 90 and st["stop_apps"] is False
    assert autoupdate.settings({"auto": "drain", "drain_minutes": 30, "stop_apps": True})[0]["drain_minutes"] == 30
    assert studio.problems({"update": {"source": SPEC, "auto": "drain", "stop_apps": True, "drain_minutes": 45}}) == []
    for bad_value, word in (({"drain_minutes": 0}, "drain_minutes"), ({"drain_minutes": "90"}, "drain_minutes"),
                            ({"drain_minutes": True}, "drain_minutes"), ({"stop_apps": "yes"}, "stop_apps"),
                            ({"stop_apps": 1}, "stop_apps"), ({"auto": "drian"}, '"off", "idle" or "drain"')):
        out = autoupdate.problems({"auto": "drain", **bad_value})
        assert len(out) == 1 and word in out[0], bad_value
        assert autoupdate.settings({"auto": "drain", **bad_value})[0]["auto"] == "off"     # never on settings nobody meant
    # idle keeps its meaning: work in progress is a plain no, never a drain
    assert decide(Facts(auto="idle", installed=OLD, target=NEW, running=1))[1] == "running"
    assert decide(Facts(auto="drain", installed=OLD, target=NEW, running=1, claims=2, merging=True)) == \
        (False, "drain", "draining: 1 run(s) in progress, 2 claim(s) held by this machine, a merge pass or full check is in progress")
    assert decide(Facts(auto="drain", installed=OLD, target=NEW, running=1, quiet=True))[1] == "quiet-hours"
    assert decide(Facts(auto="drain", installed=OLD, target=NEW, running=1, turn=(False, "lap0 goes first")))[1] == "stagger"


# == C1. the update lock ===================================================================================================
def lock(home, age_s=0, pid=4242):
    home.mkdir(parents=True, exist_ok=True)
    (home / updatelock.NAME).write_text(f"pid={pid}\nsince={int(time.time() - age_s)}\n", encoding="ascii")


@pytest.mark.parametrize("argv", [["status"], ["approve", "acme/app#1"], ["no-such-command"], ["--version"], []])
def test_while_the_lock_is_held_every_fm_leaves_at_once_with_one_line_and_exit_75(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(updatelock.ENV, raising=False)
    lock(tmp_path / "home", age_s=65)
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 75
    out = capsys.readouterr()
    assert out.out == "" and len(out.err.strip().splitlines()) == 1
    assert re.fullmatch(r"Workcard is updating on this machine \(since \d\d:\d\d\); try again in a minute\.", out.err.strip())


def test_a_stale_lock_is_ignored_and_the_install_scripts_own_commands_pass(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    monkeypatch.delenv(updatelock.ENV, raising=False)
    lock(home, age_s=updatelock.STALE_S + 60)                  # a script that died twenty minutes ago
    assert updatelock.read(home) is None
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0 and capsys.readouterr().out.startswith("workcard ")
    lock(home)
    assert updatelock.read(home)["pid"] == 4242
    monkeypatch.setenv(updatelock.ENV, "1")                    # set by the script for `workcard update --check`, `work worker install`
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    monkeypatch.delenv(updatelock.ENV)
    (home / updatelock.NAME).unlink()
    with pytest.raises(SystemExit) as e:                       # no lock: nothing in the way
        cli.main(["--version"])
    assert e.value.code == 0


def test_the_lock_is_found_in_the_home_the_command_names_and_as_powershell_writes_it(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "elsewhere"))
    assert updatelock.home_of(["--home", "X", "status"]) == "X" and updatelock.home_of(["--home=Y", "status"]) == "Y"
    assert updatelock.home_of(["status", "--home", "X"]) == str(tmp_path / "elsewhere")       # after the command: not ours
    monkeypatch.delenv("FOREMAN_HOME")
    from workcard import names
    assert updatelock.home_of([]) == names.default_home()        # ~/.workcard, or an existing ~/.foreman
    home = tmp_path / "home"
    home.mkdir()
    (home / updatelock.NAME).write_bytes("\ufeffpid=77\r\nsince=1795700000\r\n".encode("utf-8"))   # a byte order mark, CRLF
    assert updatelock.read(home, at=1795700060.0) == {"pid": 77, "since": 1795700000.0}
    assert updatelock.read(home, at=1795700000.0 + updatelock.STALE_S + 1) is None
    (home / updatelock.NAME).write_text("garbage", encoding="utf-8")                            # unreadable: its file time counts
    assert updatelock.read(home) is not None
    assert updatelock.read(tmp_path / "nowhere") is None


def test_python_m_foreman_checks_the_lock_before_it_imports_the_rest(tmp_path):
    home = tmp_path / "home"
    lock(home)
    env = {k: v for k, v in os.environ.items() if k not in (updatelock.ENV, "FOREMAN_HOME")}
    r = subprocess.run([sys.executable, "-m", "workcard", "--home", str(home), "status"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 75 and r.stderr.strip().startswith("Workcard is updating on this machine (since ")
    assert r.stdout == ""
    # and the check itself loads nothing else of Workcard (the tool folder is being replaced under it)
    r = subprocess.run([sys.executable, "-c", "import sys, workcard.updatelock; "
                        "print(sorted(m for m in sys.modules if m.startswith('workcard.')))"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "['workcard.updatelock']"


# == C2 and C3. the install script, run for real against fakes =============================================================
def git_bash() -> str | None:
    """Git's bash on Windows (never the WSL launcher), plain bash elsewhere."""
    if not WINDOWS:
        return shutil.which("bash")
    git = shutil.which("git")
    for up in (2, 3):
        cand = Path(git).resolve().parents[up - 1] / "usr" / "bin" / "bash.exe" if git else None
        if cand and cand.exists():
            return str(cand)
    return None


SYSTEMS = [pytest.param("Windows", marks=pytest.mark.skipif(not WINDOWS, reason="needs PowerShell")),
           pytest.param("Linux", marks=pytest.mark.skipif(git_bash() is None, reason="needs bash"))]


class Install:
    """One run of the generated install script in a home, a state folder and a tool folder under tmp_path."""

    def __init__(self, tmp_path, system, plan, stop_extra=(), write_only=False):
        self.home, self.state, self.tool = tmp_path / "home", tmp_path / "state", tmp_path / "tool"
        for d in (self.home, self.state, self.tool):
            d.mkdir()
        (self.state / "installed").write_text(OLD, encoding="utf-8")
        (self.state / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        (self.state / "tool.txt").write_text(str(self.tool), encoding="utf-8")
        (self.home / "PAUSED").write_text(f"{update.AUTO_PAUSE} to aaaaaaa since {iso()}\n", encoding="utf-8")
        # under bash on Windows a backslash in an unquoted word is an escape: hand it forward slashes
        text = (lambda p: Path(p).as_posix()) if system != "Windows" and WINDOWS else str
        py, fake, st = text(sys.executable), text(FAKE), text(self.state)
        self.path, script = update.script(
            self.home, None, [py, fake, "install", st, NEW], system, expect=NEW, previous=OLD, tool=str(self.tool),
            stop=[py, fake, "stop", st, *stop_extra], start=[py, fake, "start", st],
            rollback=[py, fake, "install", st, OLD], fm=[py, fake, "workcard", st], holder_patterns=(), retry_wait_s=0)
        # nothing in it may match a real worker or a real `work`: only processes out of the tmp tool folder are stopped
        assert "'*-m foreman*'" not in script and "'*fm.exe*'" not in script and "pgrep -f -- '-m foreman'" not in script
        assert "& fm " not in script and "\nfm " not in script and "schtasks" not in script and "systemctl" not in script
        self.path.write_text(script, encoding="utf-8")
        self.cmd = (["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.path)]
                    if system == "Windows" else [git_bash(), str(self.path)])
        self.env = {k: v for k, v in os.environ.items() if k not in (updatelock.ENV, "FOREMAN_HOME")}
        self.code = None
        if not write_only:
            self.code = subprocess.run(self.cmd, env=self.env, capture_output=True, text=True, timeout=240).returncode

    @property
    def calls(self) -> list[str]:
        f = self.state / "calls.log"
        return f.read_text(encoding="utf-8").splitlines() if f.exists() else []

    @property
    def log(self) -> str:
        f = self.home / "update.log"
        return f.read_text(encoding="utf-8-sig", errors="replace") if f.exists() else ""

    @property
    def installed(self) -> str | None:
        f = self.state / "installed"
        return f.read_text(encoding="utf-8") if f.exists() else None

    def has(self, name: str) -> bool:
        return (self.home / name).exists()

    def kill_holder(self) -> None:
        f = self.state / "holder.pid"
        if f.exists():
            import psutil
            try:
                psutil.Process(int(f.read_text())).kill()
            except (psutil.Error, ValueError):
                pass


@pytest.mark.parametrize("system", SYSTEMS)
def test_a_good_install_holds_the_lock_while_it_works_and_starts_the_worker_after_letting_go(tmp_path, system):
    run = Install(tmp_path, system, {})
    assert run.code == 0 and run.installed == NEW
    assert run.calls[0] == "stop" and run.calls[1] == "install aaaaaaa step=0 lock=yes"       # locked before the folder is touched
    assert any(c.startswith(f"workcard update --check --expect-commit {NEW}") and c.endswith("on=aaaaaaa") for c in run.calls)
    assert "-> 75 (locked)" not in "\n".join(run.calls)                                      # its own work commands pass the lock
    assert "WORKER STARTED on aaaaaaa lock=no" in run.calls                                   # step 7, after the lock is gone
    assert not run.has(updatelock.NAME) and not run.has("PAUSED") and not run.has("UPDATE-FAILED")
    assert "work update finished" in run.log


def test_a_folder_in_use_is_retried_after_stopping_the_holder_again_and_the_second_try_installs(tmp_path):
    """#93: something starts out of the tool folder after the script stopped the holders. PowerShell only: the fake
    holder is found by its command line, which needs pgrep under bash."""
    if not WINDOWS:
        pytest.skip("the holder is a Windows process here; test_the_installer_is_tried_again covers bash")
    run = Install(tmp_path, "Windows", {NEW: ["held", 0]})
    try:
        import psutil
        holder = int((run.state / "holder.pid").read_text())
        assert run.code == 0 and run.installed == NEW
        assert [c for c in run.calls if c.startswith("install")] == ["install aaaaaaa step=held lock=yes",
                                                                     "install aaaaaaa step=0 lock=yes"]
        assert "access denied (os error 5)" in run.log and "the install exited 2 (try 1 of 3)" in run.log
        assert f"stopping {holder}:" in run.log and not psutil.pid_exists(holder)             # stopped again before try 2
        assert "WORKER STARTED on aaaaaaa lock=no" in run.calls and not run.has("UPDATE-FAILED")
    finally:
        run.kill_holder()


@pytest.mark.parametrize("system", SYSTEMS)
def test_the_installer_is_tried_again_and_succeeds_on_the_second_try(tmp_path, system):
    run = Install(tmp_path, system, {NEW: ["wipe", 0]})
    assert run.code == 0 and run.installed == NEW
    assert len([c for c in run.calls if c.startswith("install aaaaaaa")]) == 2
    assert "the install exited 2 (try 1 of 3)" in run.log and "rolling back" not in run.log
    assert "WORKER STARTED on aaaaaaa lock=no" in run.calls and not run.has("UPDATE-FAILED") and not run.has(updatelock.NAME)


@pytest.mark.parametrize("system", SYSTEMS)
@pytest.mark.parametrize("plan, why", [({NEW: ["wipe", "wipe", "wipe"]}, "install exited 2 after 3 tries"),
                                       ({NEW: ["wrong"]}, "the new install did not pass its check")])
def test_a_failed_install_puts_the_old_commit_back_checks_it_and_only_then_starts_the_worker(tmp_path, system, plan, why):
    run = Install(tmp_path, system, plan)
    assert run.code == 1 and run.installed == OLD              # not "no foreman module", not a half-installed NEW
    calls = run.calls
    back = calls.index("install 0000000 step=0 lock=yes")
    check = next(i for i, c in enumerate(calls) if c.startswith(f"workcard update --check --expect-commit {OLD}"))
    start = calls.index("WORKER STARTED on 0000000 lock=no")
    assert back < check < start and calls[check].endswith("on=0000000")
    assert len([c for c in calls if c.startswith("WORKER STARTED")]) == 1                    # once, on the old commit
    marker = (run.home / "UPDATE-FAILED").read_text(encoding="utf-8-sig")
    assert why in marker.splitlines()[0] and f"rolled back from aaaaaaa to {OLD}" in marker.splitlines()[0]
    assert update.failed_target(run.home) == NEW and update.NO_FOREMAN not in marker
    assert not run.has(updatelock.NAME) and not run.has("PAUSED")


@pytest.mark.parametrize("system", SYSTEMS)
def test_when_the_rollback_fails_too_the_marker_says_no_working_foreman_and_no_worker_is_started(tmp_path, system):
    run = Install(tmp_path, system, {NEW: ["wipe", "wipe", "wipe"], OLD: [2, 2, 2]})
    assert run.code == 1 and run.installed is None
    assert len([c for c in run.calls if c.startswith("install 0000000")]) == 3               # the rollback is retried too
    assert not any(c.startswith("WORKER STARTED") for c in run.calls)
    assert run.calls[-1] == "workcard --version on=nothing"          # it asked whether anything still starts
    first = update.update_failed(run.home)
    assert "This machine has NO working Workcard" in first and "A person must" in first and "install it again by hand" in first
    assert f"the rollback from aaaaaaa to {OLD} failed too" in first
    assert update.failed_target(run.home) == NEW
    assert not run.has(updatelock.NAME) and not run.has("PAUSED")       # nothing is left that locks the next attempt out


@pytest.mark.parametrize("system", SYSTEMS)
def test_a_failure_that_left_the_old_copy_whole_starts_the_worker_on_it(tmp_path, system):
    """The installer fails before it touches anything (no network) and so does the rollback: what is installed still
    starts, so the worker runs on it and the marker does not cry wolf."""
    run = Install(tmp_path, system, {NEW: [1, 1, 1], OLD: [1, 1, 1]})
    assert run.code == 1 and run.installed == OLD
    assert "WORKER STARTED on 0000000 (start)" in run.calls
    assert update.NO_FOREMAN not in update.update_failed(run.home) and not run.has(updatelock.NAME)


def test_the_script_that_fm_update_writes_has_the_lock_the_retries_and_the_rollback_on_both_systems():
    for system in ("Windows", "Linux"):
        _, text = update.script(Path("C:/x"), 1, ["uv", "tool", "install", SPEC], system, expect=NEW, previous=OLD,
                                tool="C:/tool", rollback=["uv", "tool", "install", f"{SPEC}@{OLD}"])
        main = text[text.index("== work update started"):]
        made = main.index("$lock" if system == "Windows" else '"$lock"')
        stop = main.index("stopping the background worker")
        install = main.index("== installing")
        unlock = main.index("\nUnlock\n" if system == "Windows" else "\nunlock\n")
        assert made < stop < install < unlock < main.index("workcard worker install")
        assert "FOREMAN_UPDATING" in text and "try $try of 3" in text
        call = "Rollback" if system == "Windows" else "rollback"
        assert f'{call} "install exited $' in main            # a failed installer rolls back, not only a failed check
        assert "'*-m foreman*'" in text or "pgrep -f -- '-m foreman'" in text                 # the real one stops real workers


# == 4. the script outlives the worker that started it =====================================================================
@pytest.mark.skipif(not WINDOWS, reason="Task Scheduler's job object")
@pytest.mark.parametrize("breakaway_ok", [True, False])
def test_the_script_survives_the_end_of_the_job_its_worker_runs_in_and_starts_the_worker_again(tmp_path, breakaway_ok):
    """Task Scheduler runs the worker in a job object and `schtasks /End` ends everything in it. The worker here is a
    process in such a job; it starts the script the way the real worker does (update.launch, from_worker); the
    script's stop command asks this test to end the job. A script inside the job would die there, before the install."""
    from workcard.util import _WindowsJob
    flag = tmp_path / "stop-now"
    run = Install(tmp_path, "Windows", {}, stop_extra=[str(flag)], write_only=True)
    (run.state / "sentinel.txt").write_text(str(tmp_path / "only-on-the-workers-path"), encoding="utf-8")
    env = {**run.env, "PYTHONPATH": str(ROOT), "PATH": run.env["PATH"] + os.pathsep + str(tmp_path / "only-on-the-workers-path")}
    w = subprocess.Popen([sys.executable, str(FAKE), "worker", str(run.state), str(run.path)], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    job = _WindowsJob(w.pid)                                   # kill-on-close, and by default no breakaway
    try:
        if breakaway_ok:
            job._set_flags(job.KILL_ON_JOB_CLOSE | 0x00000800)  # JOB_OBJECT_LIMIT_BREAKAWAY_OK
        (run.state / "go").write_text("go", encoding="utf-8")
        deadline = time.time() + 90
        while not flag.exists() and time.time() < deadline:
            time.sleep(0.2)
        assert flag.exists(), f"the script never ran: {run.calls} {run.log}"
        job.terminate()                                        # schtasks /End: the worker and all that is in its job
        assert w.wait(timeout=30) is not None
        while "work update finished" not in run.log and time.time() < deadline:
            time.sleep(0.5)
        assert "work update finished" in run.log, f"the script died with the worker's job: {run.calls}"
        assert run.installed == NEW and "WORKER STARTED on aaaaaaa lock=no" in run.calls
        assert not run.has(updatelock.NAME) and not run.has("PAUSED")
        assert "install aaaaaaa step=0 lock=yes path=yes" in run.calls        # it finds uv and work where the worker did
        if not breakaway_ok:                                   # the job refused the breakaway: it went through WMI
            # the worker may be ended before WMI reports back, so the attempt is what is checked; the script having
            # outlived the job (above) shows the launch worked
            assert "launching through WMI" in run.calls
    finally:
        job.close()
        if w.poll() is None:
            w.kill()


def test_from_the_worker_the_script_is_started_outside_its_job_and_through_wmi_when_the_job_refuses(tmp_path, monkeypatch):
    BREAKAWAY = 0x01000000
    calls, outside = [], []

    def popen(cmd, creationflags=0, **kw):
        calls.append(bool(creationflags & BREAKAWAY))
        if creationflags & BREAKAWAY:
            raise PermissionError(5, "Access is denied")
    through_wmi = update.launch_outside_job
    monkeypatch.setattr(update.subprocess, "Popen", popen)
    monkeypatch.setattr(update, "launch_outside_job", lambda path: outside.append(path) or True)
    update.launch(tmp_path / "update.ps1", False, system="Windows", from_worker=True)
    assert calls == [True] and outside == [tmp_path / "update.ps1"]            # never the plain start inside the job
    monkeypatch.setattr(update, "launch_outside_job", lambda path: False)       # WMI is not there either: the last resort
    calls.clear()
    update.launch(tmp_path / "update.ps1", False, system="Windows", from_worker=True)
    assert calls == [True, False]
    calls.clear()
    update.launch(tmp_path / "update.ps1", False, system="Windows")             # typed by a person: as before
    assert calls == [False]
    asked = []
    ok = through_wmi(tmp_path / "update.ps1", run_=lambda cmd, **kw: asked.append(cmd) or type("P", (), {"returncode": 0})())
    assert ok and "Win32_Process" in asked[0][-1] and str(tmp_path / "update.ps1") in asked[0][-1]


def test_start_unattended_notes_the_attempt_and_writes_a_pause_that_is_recognisably_its_own(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": SPEC, "auto": "drain"})
    cfg.home.mkdir()
    monkeypatch.setattr(update, "launch", lambda path, follow, system=None, from_worker=False: None)
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/uv" if n == "uv" else None)
    assert update.start_unattended(cfg, SPEC, NEW, say=lambda m: None) is True
    assert update.pause_reason(cfg.home).startswith(update.AUTO_PAUSE)
    (attempt,) = update.attempts(cfg.home)
    assert attempt["to"] == NEW and attempt["from"] == OLD and attempt["result"] is None
    text = next(cfg.home.glob("update.*s*")).read_text(encoding="utf-8")
    # the source still names the package by its first name: the rollback installs it under the new one
    assert "update.lock" in text and f"{SPEC.replace('foreman', 'workcard', 1)}@{OLD}" in text
    # 2026-12-13: what is installed is the commit the worker decided on, never the unpinned source (a branch that
    # moved between the look-up and the install was installed, and only compared with the target afterwards)
    new_spec = SPEC.replace("foreman", "workcard", 1)
    installs = [line for line in text.splitlines() if "uv tool install" in line and new_spec in line]
    assert installs and all(f"{new_spec}@{NEW}" in line or f"{new_spec}@{OLD}" in line for line in installs)


# == D. a failure does not stick ===========================================================================================
def failed_marker(home, target=NEW):
    (home / "UPDATE-FAILED").write_text(f"work update failed 2026-11-26: install exited 2; rolled back from {target[:7]} to "
                                        f"{OLD}\nlog: x\ntarget: {target}\n", encoding="utf-8")


def test_the_failed_marker_clears_when_the_installed_commit_is_the_target_however_it_got_there(world):
    cfg, ctl, q, logs, started, box = world
    failed_marker(cfg.home)
    w = worker(world)
    w.tick()
    w.heartbeat()
    assert (cfg.home / "UPDATE-FAILED").exists() and record(ctl)["update_failed"]       # still behind: it stands
    box["installed"] = NEW                                     # someone repaired the machine by hand
    w.tick()
    assert not (cfg.home / "UPDATE-FAILED").exists()
    assert any("cleared UPDATE-FAILED: this install is at the target commit aaaaaaa" in l for l in logs)
    w.heartbeat()
    assert record(ctl)["update_failed"] is None and record(ctl)["update_failed_target"] is None
    # the marker of a failure on the way to an older commit, or one that names none: the source's commit decides,
    # also with automatic updates off (2026-11-26: the stale marker sat on a machine that had never had them on)
    cfg.update = {"source": SPEC}
    for text in (f"work update failed: check\ntarget: {'b' * 40}\n", "work update failed: install exited 2\n"):
        (cfg.home / "UPDATE-FAILED").write_text(text, encoding="utf-8")
        fresh = worker(world)
        fresh.tick()
        assert not (cfg.home / "UPDATE-FAILED").exists(), text
    box["installed"] = OLD                                     # behind again: a marker is not cleared on a guess
    (cfg.home / "UPDATE-FAILED").write_text("work update failed: install exited 2\n", encoding="utf-8")
    worker(world).tick()
    assert (cfg.home / "UPDATE-FAILED").exists()


def restart_after_failure(world, target):
    """The script rolled back: the marker names the target, the old commit is installed, a new worker starts."""
    cfg = world[0]
    failed_marker(cfg.home, target)
    (cfg.home / "PAUSED").unlink(missing_ok=True)
    w = worker(world)
    w.tick()
    return w


def test_the_same_commit_is_not_tried_twice_a_newer_one_is_tried_once_and_the_fourth_in_a_day_holds(world, hook):
    cfg, ctl, q, logs, started, box = world
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD"}
    w = worker(world)
    assert w._auto_update() is True and started == [NEW]
    w = restart_after_failure(world, NEW)
    assert update.attempts(cfg.home)[-1]["result"] == "failed" and started == [NEW]
    assert decide(w._update_facts(autoupdate.settings(cfg.update)[0], NEW))[1] == "failed"       # the marker holds for NEW
    (cfg.home / "UPDATE-FAILED").unlink()                      # even with the marker deleted by hand: one try per commit
    w = worker(world)
    w.tick(), w.tick()
    assert started == [NEW] and "already tried on this machine" in w._update_state["wait"]
    assert w._update_state["hold"]                             # published: the other machines do not wait for this one
    failed_marker(cfg.home, NEW)
    for n, commit in enumerate(("b" * 40, NEWER), 2):          # two newer commits: each is a new attempt, marker or not
        box["target"] = commit
        w = worker(world)
        w.tick()
        assert started[-1] == commit and len(started) == n
        w = restart_after_failure(world, commit)
        assert len(started) == n                               # ... once
    assert [a["result"] for a in update.attempts(cfg.home)] == ["failed", "failed", "failed"]
    box["target"] = "d" * 40                                   # the fourth in 24 hours
    w = worker(world)
    w.tick(), w.tick()
    assert len(started) == 3
    assert "failed 3 times in 24 hours" in w._update_state["wait"] and w._update_state["hold"]
    assert sum("failed 3 times in 24 hours" in l for l in logs) == 1
    w._notify([], ({}, {}))
    w._notify([], ({}, {}))
    worker(world)._notify([], ({}, {}))
    assert len(hook) == 1 and "lap1 stopped updating itself" in hook[0] and "3 automatic Workcard updates failed" in hook[0]
    # a day later the count is empty again
    old = [{**a, "at": iso(now() - timedelta(hours=25))} for a in update.attempts(cfg.home)]
    write_json(cfg.home / update.ATTEMPTS, old)
    w = worker(world)
    w.tick()
    assert started[-1] == "d" * 40 and len(started) == 4


def test_one_failed_update_does_not_block_a_newer_commit_but_still_blocks_its_own_everywhere():
    held = Facts(auto="drain", installed=OLD, target=NEW, failed="work update failed: check", failed_target=NEW)
    assert decide(held)[1] == "failed"
    assert decide(dataclasses.replace(held, target=NEWER)) == (True, "go", "")
    assert decide(dataclasses.replace(held, failed_target=None, target=NEWER))[1] == "failed"   # names no commit: a person looks
    other = {"host": "lap1", "heartbeat": iso(AT), "commit": OLD, "update_auto": "drain",
             "update_failed": "work update failed", "update_failed_target": NEW}
    me = {"host": "lap2", "heartbeat": iso(AT), "commit": OLD, "update_auto": "drain"}
    assert stagger("lap2", NEW, [other, me], AT, 1200, 180)[0] is False       # nobody follows a commit that failed
    assert stagger("lap2", NEWER, [other, me], AT, 1200, 180)[0] is True


# == C3 / E. a machine that did not come back: one notice, from another machine ============================================
@pytest.fixture
def hook(monkeypatch):
    posts = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["content"])
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("FOREMAN_TEST_DISCORD", f"http://127.0.0.1:{server.server_address[1]}/api/webhooks/1/x")
    yield posts
    server.shutdown()


def test_a_peer_tells_the_owner_once_that_a_machine_did_not_come_back_from_its_update(world, hook):
    cfg, ctl, q, logs, started, box = world
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD", "events": ["owner"]}
    box["installed"] = box["target"] = NEW
    since = now() - timedelta(minutes=29)
    down = {"host": "win", "heartbeat": iso(since + timedelta(seconds=40)), "commit": OLD, "version": "0.1.0",
            "updating": {"since": iso(since), "to": NEW, "from": OLD}}
    write_json(ctl.root / "workers" / "win.json", down)
    w = worker(world)
    w._notify([], ({}, {}))
    assert hook == []                                          # 29 minutes: the install may still be running
    since = now() - timedelta(minutes=31)
    write_json(ctl.root / "workers" / "win.json", {**down, "heartbeat": iso(since + timedelta(seconds=40)),
                                                   "updating": {"since": iso(since), "to": NEW, "from": OLD}})
    w._notify([], ({}, {}))
    w._notify([], ({}, {}))                                    # the same worker again
    worker(world, "lap2")._notify([], ({}, {}))                # and another machine that sees the same record
    assert len(hook) == 1
    assert "win did not come back from a Workcard update" in hook[0] and "aaaaaaa" in hook[0]
    assert "no working Workcard" in hook[0] and "someone has to look at win" in hook[0]
    # a machine that is merely draining, or that came back, is nobody's news
    write_json(ctl.root / "workers" / "mac.json", {**down, "host": "mac", "updating": {"since": iso(since), "to": NEW,
                                                                                       "phase": "draining"}})
    write_json(ctl.root / "workers" / "win.json", {**down, "heartbeat": iso(), "commit": NEW, "updating": None})
    worker(world)._notify([], ({}, {}))
    assert len(hook) == 1
    cfg.notify["events"] = ["blocked"]                         # the `owner` event can be filtered like any other
    assert notify.Notifier(cfg, ctl).deliver(autoupdate.down_events([{**down, "host": "x"}], now() + timedelta(hours=1))) == []


# == F. what work status and work doctor say ===================================================================================
def test_status_says_per_machine_on_target_behind_and_why_draining_or_updating(world):
    cfg, ctl, q, logs, started, box = world
    base = {"vendors": ["claude"], "caps": [], "load": {"cpu_percent": 3}, "version": "0.1.0", "update_target": NEW,
            "heartbeat": iso()}
    rows = {
        "lap1": {"commit": NEW, "update_auto": "drain"},
        "lap2": {"commit": OLD, "update_auto": "drain", "running": ["a/b#1", "a/b#2"],
                 "updating": {"since": iso(), "to": NEW, "phase": "draining"}, "update_wait": "draining: 2 run(s) in progress"},
        "lap3": {"commit": OLD, "update_auto": "drain",
                 "update_wait": "waiting for the first updated machine to settle: lap1 (5 of 20 min)"},
        "lap4": {"commit": OLD, "update_auto": "drain",
                 "update_hold": "1 `work mcp` server(s) of open apps would be stopped and [update] stop_apps is off"},
        "lap5": {"commit": OLD, "update_auto": "drain", "update_wait": "inside [update] quiet_hours"},
        "lap6": {"commit": OLD, "update_auto": "drain", "update_hold": "failed 3 times in 24 hours: no more automatic "
                 "updates on this machine until a person has looked (update.log, then work update)"},
        "lap7": {"commit": OLD, "updating": {"since": iso(), "to": NEW, "from": OLD}},
        "lap8": {"commit": OLD},
    }
    for host, more in rows.items():
        write_json(ctl.root / "workers" / f"{host}.json", {**base, "host": host, "running": [], **more})
    lines = board.status_lines(cfg, FileQueue(cfg.queue_path), ctl)
    row = lambda host: next(l for l in lines if l.strip().startswith(host))
    assert "on target aaaaaaa" in row("lap1") and "behind" not in row("lap1")
    assert "DRAINING for the update to aaaaaaa since 20" in row("lap2") and "(2 running; nothing new starts there)" in row("lap2")
    assert "behind aaaaaaa (auto-update waits: draining: 2 run(s) in progress)" in row("lap2")
    assert "behind aaaaaaa (auto-update waits: waiting for the first updated machine to settle: lap1 (5 of 20 min))" in row("lap3")
    assert "stop_apps is off" in row("lap4") and "inside [update] quiet_hours" in row("lap5")
    assert "failed 3 times in 24 hours" in row("lap6")
    assert "UPDATING to aaaaaaa since 20" in row("lap7") and "DRAINING" not in row("lap7")
    assert row("lap8").rstrip().endswith("behind aaaaaaa")
    line = lambda host: autoupdate.machine_line({**base, "host": host, **rows[host]}, NEW, now())
    assert line("lap1") == "lap1: on target aaaaaaa"
    assert line("lap8") == "lap8: behind aaaaaaa (automatic updates are off there)"
    assert line("lap5") == "lap5: behind aaaaaaa (auto-update waits: inside [update] quiet_hours)"


def test_the_worker_publishes_why_it_is_behind_without_a_heartbeat_per_minute(world):
    from workcard.worker import _heartbeat_state
    cfg, ctl, q, logs, started, box = world
    write_json(ctl.root / "workers" / "lap0.json", {"host": "lap0", "heartbeat": iso(), "commit": NEW, "update_auto": "drain",
                                                    "started": iso(now() - timedelta(minutes=5))})
    w = worker(world)
    w.tick()
    w.heartbeat()
    assert record(ctl)["update_wait"] == "waiting for the first updated machine to settle: lap0 (5 of 20 min)"
    assert record(ctl)["update_hold"] is None                  # it will go: the others may count on it
    a = _heartbeat_state({"update_wait": "settle: lap0 (5 of 20 min)"})
    assert a == _heartbeat_state({"update_wait": "settle: lap0 (6 of 20 min)"})        # the minutes are not news
    assert a != _heartbeat_state({"update_wait": "inside [update] quiet_hours"})


def test_the_doctor_says_per_machine_where_it_stands_and_names_the_lock(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": SPEC, "auto": "drain", "stop_apps": True})
    (cfg.control_dir / "workers").mkdir(parents=True)
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    names = lambda: {c.name: c for c in doctor.checks(cfg, network=False)}
    mode = names()["update when idle"]
    assert mode.status == doctor.OK and "drain" in mode.detail and "at most 90 min" in mode.detail and "stopped for it" in mode.detail
    assert not any(n.startswith("update lap") for n in names()) and "update lock" not in names()
    base = {"version": "0.1.0", "heartbeat": iso(), "update_target": NEW}
    write_json(cfg.control_dir / "workers" / "lap1.json", {**base, "host": "lap1", "commit": OLD, "update_auto": "drain",
                                                            "update_wait": "draining: 2 run(s) in progress"})
    write_json(cfg.control_dir / "workers" / "lap2.json", {**base, "host": "lap2", "commit": NEW, "update_auto": "drain"})
    write_json(cfg.control_dir / "workers" / "lap3.json", {**base, "host": "lap3", "commit": OLD, "update_auto": "drain",
                                                            "update_failed": "work update failed 2026-11-26: check"})
    got = names()
    assert got["update lap1"].detail == "behind aaaaaaa (auto-update waits: draining: 2 run(s) in progress)"
    assert got["update lap1"].status == doctor.OK and got["update lap2"].detail == "on target aaaaaaa"
    assert got["update lap3"].status == doctor.WARN and "UPDATE FAILED: work update failed 2026-11-26" in got["update lap3"].detail
    lock(cfg.home, age_s=120)
    assert got.keys() | {"update lock"} == names().keys() and "leaves at once (exit 75)" in names()["update lock"].detail
    (cfg.home / updatelock.NAME).unlink()
    stamp = lambda h: iso(now() - timedelta(hours=h))
    write_json(cfg.home / update.ATTEMPTS, [{"to": c * 40, "at": stamp(h), "result": "failed"} for c, h in (("1", 3), ("2", 2), ("3", 1))])
    held = names()["update when idle"]
    assert held.status == doctor.WARN and "failed 3 times in 24 hours" in held.detail

"""The gaps found running real builds on two laptops: stopping a run reaches its whole process tree, one Unity at a
time per machine, dependencies that have really landed, approvals that cover what they should, defects nobody can
miss, reloadable adapters, cloud claims under load, lease renewal under load, MSIX installs, battery, team totals."""
import argparse
import json
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from workcard import accept, actions, approval, cli, config, doctor, mandate, planner, resources, service, state, verify
from workcard.adapters import get_adapter
from workcard.adapters.codex import CodexAdapter
from workcard.config import Config, RepoCfg
from workcard.control import ControlRepo
from workcard.dashboard import _desk_row, _next_action, studio_view
from workcard.detect import launcher_target, private_installs
from workcard.queue import FileQueue, Issue
from workcard.runners import JobContext, ShellRunner
from workcard.taskspec import Acceptance, TaskCard, parse_card, render_body
from workcard.util import ProcessScope, RunStopped, run_process
from workcard.worker import LeaseLost, Worker
from tests.test_studio_assets import LocalControl

PY = sys.executable.replace("\\", "/")
K = "acme/app#1"
SHA = "a" * 40


def wait_until(condition, seconds=15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def gone(pid: int) -> bool:
    try:
        return not psutil.Process(pid).is_running() or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def build_like(tmp_path: Path, name: str = "pid") -> tuple[str, Path]:
    """What a real Unity build looks like to a process walk: `top` starts `middle`, `middle` starts the leaf and exits.
    Nothing links top to the leaf any more (a Start-Process, a launcher), and the leaf runs on at full speed."""
    pid_file = tmp_path / f"{name}.txt"
    leaf = tmp_path / f"{name}_leaf.py"
    leaf.write_text(f"import os, time\nopen(r'{pid_file}', 'w').write(str(os.getpid()))\ntime.sleep(120)\n")
    middle = tmp_path / f"{name}_middle.py"
    middle.write_text(f"import subprocess\nsubprocess.Popen([r'{sys.executable}', r'{leaf}'])\n")
    top = tmp_path / f"{name}_top.py"
    top.write_text(f"import subprocess, time\nsubprocess.run([r'{sys.executable}', r'{middle}'])\ntime.sleep(120)\n")
    return f'"{PY}" "{top.as_posix()}"', pid_file


def leaf_pid(pid_file: Path, seconds: float = 30.0) -> int:
    assert wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), seconds), "the build never started"
    return int(pid_file.read_text())


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0)
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def add(q, title="a card", state_="ready", **card):
    card.setdefault("goal", "build the quest log")
    card.setdefault("acceptance", ["true"])
    return q.create("acme/app", title, render_body(TaskCard(**card)), [f"fm:{state_}"])


def set_rec(ctl, key, **fields):
    rec = state.read(ctl.root, key)
    rec.update(**fields)
    state.write(ctl.root, rec)


def approved_as_it_ran(ctl, key=K):
    """The approval a card ran on, for a test that writes by hand a record saying the card ran: no worker starts a
    card without one. Since 2026-12-13 everything that acts on a card after its run (a backfilled review, the lead's
    review, a correction that copies it, the merge queue) reads the approved text (approval.approved_issue), and a
    card with none is left alone. A test of a card nobody approved does not call this."""
    from workcard import approval
    from workcard.queue import split_key
    approval.record(ctl, [FileQueue(ctl.cfg.queue_path).get(*split_key(key))], "test")


def verified_with_review(ctl, verdict="defect", key=K, role="lead", note="the door never opens"):
    set_rec(ctl, key, state="verified", generation=1, verified={"sha": SHA, "branch": "b", "run_id": "r"},
            reviews=[{"role": role, "verdict": verdict, "by": "lead:quests", "sha": SHA, "note": note, "at": "t"}])


# -- 1. stopping a run kills its whole process tree --------------------------------------------------------
def test_stopping_a_scope_kills_a_descendant_whose_parent_already_exited(tmp_path):
    cmd, pid_file = build_like(tmp_path)
    scope = ProcessScope()
    out = {}
    t = threading.Thread(target=lambda: out.update(r=run_process(cmd, scope=scope, timeout=120)))
    t.start()
    pid = leaf_pid(pid_file)
    assert psutil.pid_exists(pid)
    scope.stop()
    t.join(timeout=30)
    assert not t.is_alive() and out["r"][0] is None and "stopped" in out["r"][2]
    assert wait_until(lambda: gone(pid)), "the orphaned build survived the stop"


def test_a_timeout_also_kills_a_descendant_whose_parent_already_exited(tmp_path):
    cmd, pid_file = build_like(tmp_path)
    scope = ProcessScope()
    out = {}
    t = threading.Thread(target=lambda: out.update(r=run_process(cmd, scope=scope, timeout=4)))
    t.start()
    pid = leaf_pid(pid_file)
    t.join(timeout=30)
    assert not t.is_alive() and out["r"][3] is True
    assert wait_until(lambda: gone(pid))


def test_a_command_that_finishes_by_itself_leaves_its_servers_running(tmp_path):
    """Only a stop or timeout kills: a licensing client or build server left behind by a good run stays."""
    pid_file = tmp_path / "server.txt"
    server = tmp_path / "server.py"
    server.write_text(f"import os, time\nopen(r'{pid_file}', 'w').write(str(os.getpid()))\ntime.sleep(30)\n")
    starter = tmp_path / "starter.py"
    starter.write_text(f"import subprocess\nsubprocess.Popen([r'{sys.executable}', r'{server}'])\n")
    rc, _, _, _ = run_process(f'"{PY}" "{starter.as_posix()}"', scope=ProcessScope(), timeout=30)
    assert rc == 0
    pid = leaf_pid(pid_file)
    try:
        time.sleep(0.5)
        assert not gone(pid)
    finally:
        psutil.Process(pid).kill()


def test_stopped_scope_ends_the_check_stage_and_nothing_further_starts(tmp_path):
    cmd, pid_file = build_like(tmp_path)
    marker = tmp_path / "second-check-ran"
    second = f'"{PY}" -c "open(r\'{marker}\', \'w\')"'
    scope = ProcessScope()
    out = {}
    checks = [Acceptance(cmd=cmd), Acceptance(cmd=second)]
    t = threading.Thread(target=lambda: out.update(s=verify.run_stages(checks, tmp_path, None, {}, scope=scope)))
    t.start()
    pid = leaf_pid(pid_file)
    scope.stop()
    t.join(timeout=30)
    assert [s["status"] for s in out["s"]] == ["failed", "unrun"] and out["s"][0]["stopped"]
    assert "stopped" in out["s"][0]["tail"] and not marker.exists()
    assert wait_until(lambda: gone(pid))
    assert verify.baseline_records("a/b", [{**out["s"][0], "failures": []}], "x", {}) == {}   # never a baseline


def test_a_job_is_stopped_with_its_whole_tree(tmp_path):
    cmd, pid_file = build_like(tmp_path)
    scope = ProcessScope()
    ctx = JobContext(tmp_path, tmp_path / "out", {"cmd": cmd}, {}, tmp_path / "job.log", 120, env=None, scope=scope)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=ShellRunner().run(ctx)))
    t.start()
    pid = leaf_pid(pid_file)
    scope.stop()
    t.join(timeout=30)
    assert not t.is_alive() and not out["r"].ok
    assert wait_until(lambda: gone(pid))


def test_worker_stop_run_reaches_the_check_stage_when_no_agent_is_running(world, tmp_path):
    """The reported bug: `r.proc` was only ever the agent, already gone by the time the checks ran."""
    from workcard.worker import Running
    _, _, _, w = world
    cmd, pid_file = build_like(tmp_path)
    r = Running(K, "run", "fake", "agent", "acme/app", ["**"], True)
    assert r.proc is None
    out = {}
    t = threading.Thread(target=lambda: out.update(s=verify.run_stages([Acceptance(cmd=cmd)], tmp_path, None, {}, scope=r.procs)))
    t.start()
    pid = leaf_pid(pid_file)
    w._stop_run(r)
    t.join(timeout=30)
    assert not t.is_alive() and wait_until(lambda: gone(pid))


def test_a_heartbeat_reports_a_force_released_run_as_lost(world):
    """`work release` removes the claim and leaves the run id on the ready record, which the heartbeat read as its own submit."""
    _, _, ctl, _ = world
    assert ctl.claim(K, "r1", "fake") == 1
    assert ctl.heartbeat({K: ("r1", None)}, {"host": "lap1"}) == set()
    ctl.force_release(K)
    assert ctl.task(K)["state"] == "ready"
    assert ctl.heartbeat({K: ("r1", None)}, {"host": "lap1"}) == {K}
    assert ctl.claim(K, "r2", "fake") == 2                          # a later run of the card is not touched by the mark
    assert ctl.heartbeat({K: ("r2", None)}, {"host": "lap1"}) == set()


@pytest.mark.slow
def test_force_release_during_acceptance_kills_the_check_and_stops_the_run(env, tmp_path):
    cmd, pid_file = build_like(tmp_path)
    marker = tmp_path / "second-check-ran"
    q = FileQueue(env["qdir"])
    n = q.create("acme/app", "build", render_body(TaskCard(
        goal="write out.txt", scope={"paths": ["**"]}, acceptance=[cmd, f'"{PY}" -c "open(r\'{marker}\', \'w\')"'])), ["fm:ready"])
    logs: list[str] = []
    w = Worker(env["make_cfg"]("lapA", heartbeat_seconds=1), queue=q, log=logs.append)
    approval.record(w.control, [q.get("acme/app", n)], "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    try:
        pid = leaf_pid(pid_file, 180)                              # the agent and its git work come first
        other = ControlRepo(env["make_cfg"]("lapB"))
        other.force_release(f"acme/app#{n}")                       # work release, from either laptop
        q.set_state("acme/app", n, "ready")
        assert wait_until(lambda: gone(pid), 60), "\n".join(logs)
    finally:
        t.join(timeout=120)
    assert not t.is_alive() and not marker.exists()
    assert any("taken over" in m for m in logs) and any("lost" in m for m in logs)
    assert q.get("acme/app", n).state == "ready"                   # untouched: the run published nothing


# -- 2. one Unity at a time per machine ----------------------------------------------------------------------
BUILD_PS1 = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File build.ps1 "


@pytest.mark.parametrize("cmd,target,declared,heavy,why", [
    ('"C:/Unity/6000/Editor/Unity.exe" -batchmode -quit', None, None, True, "starts the editor"),
    ("work unity test --platform EditMode", None, None, True, "Workcard's own Unity command"),
    (BUILD_PS1 + "unity-check", "unity-check", None, False, "dotnet only, whatever its name says"),
    (BUILD_PS1 + "smoke", "smoke", None, True, "named in heavy_checks"),
    (BUILD_PS1 + "art-import", "art-import", None, True, "matches a glob in heavy_checks"),
    (BUILD_PS1 + "smoke", "smoke", False, False, "the card says it is not"),
    ("python tools/check.py", None, True, True, "the card says it is"),
    ("C:/Editors/6000/Editor/game-editor -runTests", None, None, True, "starts the configured editor"),
])
def test_what_takes_the_unity_slot(cmd, target, declared, heavy, why):
    cfg = Config(home=Path("."), unity={"heavy_checks": ["smoke", "art-*"]}, tools={"unity-6000": "C:/Editors/6000/Editor/game-editor"})
    assert resources.unity_heavy(cfg, cmd, target, declared) is heavy, why


def test_cards_declare_it_on_the_check_and_the_worker_resolves_it(world):
    cfg, _, _, w = world
    cfg.unity = {"heavy_checks": ["smoke"]}
    cfg.defaults = {**cfg.defaults, "targets": {"windows": "build.ps1 {target}", "posix": "make {target}"}}
    card = parse_card(render_body(TaskCard(goal="walk the whole game", acceptance=[
        {"target": "smoke"}, {"target": "unity-check"}, {"cmd": "python x.py", "unity": True}, {"cmd": "work unity test", "unity": False}])))
    assert [a.unity for a in w.resolve_checks(card)[0]] == [True, None, True, None]
    assert card.acceptance[0].unity is None                        # the card text stays as written
    assert "unity" not in render_body(TaskCard(goal="an ordinary check", acceptance=["true"]))    # approved digests hold


def test_slot_limit_serialises_checks_and_reports_the_wait(world, tmp_path):
    _, _, _, w = world
    log = tmp_path / "log.txt"
    script = tmp_path / "check.py"
    script.write_text("import sys, time\n"
                      f"open(r'{log}', 'a').write('start\\n')\ntime.sleep(1.5)\nopen(r'{log}', 'a').write('end\\n')\n")
    check = Acceptance(cmd=f'"{PY}" "{script.as_posix()}"', unity=True)
    results = {}

    def one(name):
        scope = ProcessScope()
        results[name] = verify.run_stages([check], tmp_path, None, {}, scope=scope, gate=w._check_gate(scope))[0]
    ts = [threading.Thread(target=one, args=(n,)) for n in "ab"]
    [t.start() for t in ts]
    [t.join(timeout=60) for t in ts]
    assert log.read_text().split() == ["start", "end", "start", "end"]            # never overlapping
    assert all(r["status"] == "passed" for r in results.values())
    waited = sorted((r["waited_s"] or 0) for r in results.values())
    assert waited[1] >= 1 and "Unity slot" in max(results.values(), key=lambda r: r["waited_s"] or 0)["tail"]
    assert all(r["duration_s"] < waited[1] + 1.4 for r in results.values())       # the wait is not the check's time


def test_slot_limit_of_two_lets_two_run_and_light_checks_never_wait(world, tmp_path):
    cfg, _, _, w = world
    cfg.slots["unity"] = 2
    with resources.host_slot(cfg.home, "unity", 2):
        with resources.host_slot(cfg.home, "unity", 2) as waited:
            assert waited < 1
    cfg.slots["unity"] = 1
    with resources.host_slot(cfg.home, "unity", 1):                               # held: a light check is not affected
        res = verify.run_stages([Acceptance(cmd=f'"{PY}" -c "pass"')], tmp_path, None, {}, gate=w._check_gate(ProcessScope()))
    assert res[0]["status"] == "passed" and res[0]["waited_s"] is None


def test_a_run_stopped_while_waiting_for_the_slot_gives_up(world, tmp_path):
    cfg, _, _, w = world
    scope = ProcessScope()
    marker = tmp_path / "ran"
    checks = [Acceptance(cmd=f'"{PY}" -c "open(r\'{marker}\', \'w\')"', unity=True)]
    out = {}
    with resources.host_slot(cfg.home, "unity", 1):
        t = threading.Thread(target=lambda: out.update(s=verify.run_stages(checks, tmp_path, None, {}, scope=scope, gate=w._check_gate(scope))))
        t.start()
        time.sleep(0.3)
        scope.stop()
        t.join(timeout=30)
    assert out["s"][0]["status"] == "failed" and out["s"][0]["stopped"] and not marker.exists()


def test_a_slot_held_by_a_dead_process_frees_itself(tmp_path):
    lock = tmp_path / "host-slots" / "unity" / "0.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("999999:dead")
    with resources.host_slot(tmp_path, "unity", 1) as waited:
        assert waited < 5


def test_a_check_under_the_slot_tells_fm_unity_test_it_is_held(world, tmp_path):
    _, _, _, w = world
    probe = f'"{PY}" -c "import os; print(os.environ.get(\'{resources.SLOT_HELD_ENV}\'))"'
    scope = ProcessScope()
    res = verify.run_stages([Acceptance(cmd=probe, unity=True), Acceptance(cmd=probe)], tmp_path, {**__import__("os").environ}, {},
                            scope=scope, gate=w._check_gate(scope))
    assert "1" in res[0]["tail"] and "None" in res[1]["tail"]


def test_unity_job_and_heavy_shell_job_wait_for_the_slot(world, tmp_path):
    cfg, _, _, w = world
    from workcard.worker import Running
    r = Running(K, "run", "job:shell", "job", "acme/app", [], True)
    card = TaskCard(type="job", goal="import all the art", size="S", job={"runner": "shell", "args": {"cmd": "x -batchmode"}})
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    out = {}

    def job():
        try:
            w._run_job(card, tmp_path, run_dir, r)
        except LeaseLost:
            out["lost"] = True
    with resources.host_slot(cfg.home, "unity", 1):
        t = threading.Thread(target=job)
        t.start()
        time.sleep(0.3)
        assert t.is_alive() and not (run_dir / "job.log").exists()    # queued behind the check holding the slot
        r.procs.stop()
        t.join(timeout=30)
    assert out["lost"]


def test_host_slot_stop_raises(tmp_path):
    with pytest.raises(RunStopped):
        with resources.host_slot(tmp_path, "unity", 1, stopped=lambda: True):
            pass


# -- 3. with the merge queue on, a dependency counts once it has landed ----------------------------------------
def queue_on(cfg):
    cfg.merge = {"queue": True}


def test_accepted_dependency_waits_for_the_merge_queue(world):
    # 2026-11-26 (audit finding 6): with `[merge] start_on_accepted` (the default) the dependent no longer waits for the
    # merge, it starts on the accepted commit (tests/test_stall_audit.py). The wait this test pinned is what
    # `start_on_accepted = false` keeps, and what a dependency whose own merge failed still gets.
    cfg, q, ctl, w = world
    queue_on(cfg)
    add(q, "dep")
    n = add(q, "dependent", depends_on=[1])
    issue, card = q.get("acme/app", n), parse_card(q.get("acme/app", n).body)
    set_rec(ctl, K, state="accepted", accepted={"sha": SHA})
    assert w._waiting_for(issue, card) == ""
    cfg.merge = {**cfg.merge, "start_on_accepted": False}
    assert "#1 to land on main" in w._waiting_for(issue, card)
    cfg.merge = {**cfg.merge, "start_on_accepted": True}
    set_rec(ctl, K, merge_failure={"detail": "conflicts with main"})
    assert "merge failed: conflicts with main" in w._waiting_for(issue, card)
    set_rec(ctl, K, state="merged")
    assert w._waiting_for(issue, card) == ""


def test_without_the_merge_queue_accepted_is_still_enough(world):
    _, q, ctl, w = world
    add(q, "dep")
    n = add(q, "dependent", depends_on=[1])
    set_rec(ctl, K, state="accepted", accepted={"sha": SHA})
    assert w._waiting_for(q.get("acme/app", n), parse_card(q.get("acme/app", n).body)) == ""


@pytest.mark.parametrize("fields", [{"base_from": 1}, {"corrects": 1}, {"base": "b" * 40}])
def test_a_card_starting_from_an_exact_commit_does_not_wait_for_the_branch(world, fields):
    cfg, q, ctl, w = world
    queue_on(cfg)
    add(q, "dep")
    n = add(q, "dependent", depends_on=[1], **fields)
    set_rec(ctl, K, state="accepted", accepted={"sha": SHA})
    assert w._waiting_for(q.get("acme/app", n), parse_card(q.get("acme/app", n).body)) == ""


def test_jobs_and_superseded_dependencies_count_as_landed(world):
    cfg, q, ctl, w = world
    queue_on(cfg)
    add(q, "job")
    add(q, "correction")
    n = add(q, "dependent", depends_on=[1])
    issue, card = q.get("acme/app", n), parse_card(q.get("acme/app", n).body)
    set_rec(ctl, K, state="done", kind="job")
    assert w._waiting_for(issue, card) == ""
    set_rec(ctl, K, state="superseded", superseded_by="acme/app#2")
    set_rec(ctl, "acme/app#2", state="accepted", accepted={"sha": SHA})
    cfg.merge = {**cfg.merge, "start_on_accepted": False}             # (2026-11-26: by default it starts on that commit)
    assert "to land" in w._waiting_for(issue, card)
    cfg.merge = {**cfg.merge, "start_on_accepted": True}
    assert w._waiting_for(issue, card) == "" and w._early_deps(issue, card)[0][1]["key"] == "acme/app#2"
    set_rec(ctl, "acme/app#2", state="merged")
    assert w._waiting_for(issue, card) == "" and w._early_deps(issue, card) == []


# -- 4. a mandate re-approval covers blocked cards ------------------------------------------------------------
def test_reapproving_a_mandate_pins_edited_blocked_cards(world):
    cfg, q, ctl, _ = world
    n = add(q, "blocked one", state_="blocked", milestone="Select", goal="build the screen")
    add(q, "ready one", milestone="Select")
    i = q.get("acme/app", n)
    i.body = i.body.replace("build the screen", "build the screen better")   # the fix for why it blocked
    q._save(i)
    assert not approval.is_approved(ctl, q.get("acme/app", n))
    out = mandate.approve(q, ctl, cfg, "Select", "owner")
    assert approval.is_approved(ctl, q.get("acme/app", n))
    assert f"acme/app#{n}" in out["mandate"]["cards"] and out["blocked"] == [f"acme/app#{n}"]
    assert q.get("acme/app", n).state == "blocked" and f"acme/app#{n}" not in out["released"]


def test_a_mandate_says_which_cards_it_did_not_pin(world):
    cfg, q, ctl, _ = world
    add(q, "running", state_="claimed", milestone="Select")
    add(q, "done", state_="verified", milestone="Select")
    add(q, "ready", milestone="Select")
    out = mandate.approve(q, ctl, cfg, "Select", "owner")
    assert sorted(out["not_pinned"]) == ["acme/app#1", "acme/app#2"] and list(out["mandate"]["cards"]) == ["acme/app#3"]
    ok, msg = actions.approve_milestone(cfg, q, ctl, "Select")
    assert ok and "acme/app#1" in msg and "running or delivered" in msg


# -- 5. work approve on an edited ready card ----------------------------------------------------------------------
def edit_body(q, n):
    i = q.get("acme/app", n)
    i.body = i.body.replace("build the quest log", "build the quest log, with tabs")
    q._save(i)


def test_fm_approve_repins_an_edited_ready_card(world, monkeypatch, capsys):
    cfg, q, ctl, w = world
    n = add(q)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    edit_body(q, n)
    assert not approval.is_approved(ctl, q.get("acme/app", n))
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=K, yes=True))        # the person read the change and said yes (2026-12-13)
    out = capsys.readouterr().out
    assert "released to fm:ready: nothing" not in out and "re-approved after an edit: #1" in out   # 2026-11-08
    assert approval.is_approved(ctl, q.get("acme/app", n))
    cli.cmd_approve(argparse.Namespace(target=K))
    assert "re-approved" not in capsys.readouterr().out            # already current: nothing to say


def test_fm_approve_covers_blocked_and_verified_children_but_not_finished_ones(world):
    """2026-11-08: an edited verified card was skipped silently, so work approve said "released nothing"."""
    _, q, ctl, _ = world
    parent = add(q, "parent", state_="planned", size="L")
    a = add(q, "blocked", state_="blocked", parent=parent)
    b = add(q, "verified", state_="verified", parent=parent)
    c = add(q, "accepted", state_="accepted", parent=parent)
    skipped = []
    assert planner.repin_edited(q, "acme/app", parent, ctl, "owner", skipped) == [a, b]
    assert approval.is_approved(ctl, q.get("acme/app", b)) and not approval.is_approved(ctl, q.get("acme/app", c))
    assert dict(skipped)[c].startswith("edited, but fm:accepted") and dict(skipped)[parent].endswith("(work plan)")


def test_fm_approve_repins_the_target_itself_when_it_has_children(world):
    _, q, ctl, _ = world
    parent = add(q, "parent card", state_="ready")
    add(q, "child", state_="ready", parent=parent)
    assert parent in planner.repin_edited(q, "acme/app", parent, ctl, "owner")


# -- 6. acceptance respects an open defect ---------------------------------------------------------------------
def test_accept_refuses_an_open_defect_without_the_override(world, monkeypatch):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    ok, msg = accept.accept(cfg, q, ctl, K, SHA, "me")
    assert not ok and "open defect" in msg and "the door never opens" in msg and "--override-defect" in msg
    assert ctl.task(K)["state"] == "verified"
    ok, msg = accept.accept(cfg, q, ctl, K, SHA, "me", override_defect=True)
    rec = ctl.task(K)
    assert ok and "overriding" in msg and rec["state"] == "accepted"
    assert rec["accepted"]["overrode_defects"][0]["note"] == "the door never opens"


def test_a_later_pass_from_the_same_role_clears_the_defect(world, monkeypatch):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    rec = ctl.task(K)
    rec["reviews"].append({"role": "lead", "verdict": "pass", "by": "lead:quests", "sha": SHA, "note": "fixed", "at": "t2"})
    state.write(ctl.root, rec)
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    assert accept.accept(cfg, q, ctl, K, SHA, "me")[0]


def test_a_defect_on_an_older_commit_does_not_count():
    assert state.open_defects({"verified": {"sha": "new"}, "reviews": [{"role": "lead", "verdict": "defect", "sha": "old"}]}) == []


def test_the_dashboard_action_needs_the_override_too(world, monkeypatch):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    assert not actions.accept(cfg, q, ctl, K, SHA)[0]
    assert actions.accept(cfg, q, ctl, K, SHA, override_defect=True)[0]


def test_a_pr_approval_does_not_accept_over_an_open_defect(world, monkeypatch):
    cfg, q, ctl, w = world
    add(q, state_="verified")
    verified_with_review(ctl)
    monkeypatch.setattr(q, "pr_approvals", lambda *a: [{"login": "me", "commit": SHA}], raising=False)
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    w.reconcile_states("acme/app", q.list("acme/app"))
    assert ctl.task(K)["state"] == "verified"


def test_the_desk_and_the_next_step_show_the_defect(world):
    _, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    i, rec = q.get("acme/app", 1), ctl.task(K)
    row = _desk_row(i, rec, {"why": "high risk"}, None)
    assert row["label"] == "Open defect" and row["defects"] and row["reasons"][0].startswith("OPEN DEFECT")
    assert row["accept"].endswith("--override-defect")
    text = _next_action(i, parse_card(i.body), rec, {}, None, [])
    assert "Open defect" in text and "--override-defect" in text


# -- 7. a defect with no correction is said out loud -------------------------------------------------------------
def test_a_defect_outside_a_mandate_is_filed_and_flagged_as_not_approved(world):
    """2026-11-09: a defect outside a mandate used to file nothing; now it files a correction that waits for
    work approve, and says so on the issue and the desk."""
    cfg, q, ctl, w = world
    n = add(q, state_="verified", milestone="Select")
    i = q.get("acme/app", n)
    verified_with_review(ctl)
    team = type("T", (), {"name": "Quests", "id": "quests"})
    w._lead_defect(i, parse_card(i.body), team, "the door never opens", SHA)
    assert any("NOT APPROVED" in c and "no active mandate" in c for c in q.comments("acme/app", n))
    rec = ctl.task(K)
    assert rec["reviews"][-1]["correction"] == "acme/app#2" and "no active mandate" in rec["reviews"][-1]["correction_note"]
    assert "NOT APPROVED" in _desk_row(i, rec, {"why": "x"}, None)["reasons"][0]


def test_a_defect_with_no_milestone_says_so(world):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    new, why = mandate.route_defect(q, ctl, cfg, K, SHA, "lead", "the door", "lead:x")
    assert new and mandate.needs_approval(why) and "no milestone" in why


def test_fm_review_warns_loudly(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    set_rec(ctl, K, state="verified", generation=1, verified={"sha": SHA, "branch": "b"})
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    cli.cmd_review(argparse.Namespace(key=K, sha=SHA, role="director", verdict="defect", note="wrong door"))
    out = capsys.readouterr().out
    assert "WARNING: NOT APPROVED" in out and "work approve acme/app#2" in out
    assert ctl.task(K)["reviews"][-1]["correction_note"]


def test_a_defect_under_a_mandate_records_its_correction(world):
    cfg, q, ctl, w = world
    add(q, "candidate", state_="verified", milestone="Select", integrates=[])
    root = q.get("acme/app", 1)
    root.body = render_body(TaskCard(goal="the candidate build", acceptance=["true"], milestone="Select", integrates=[2]))
    q._save(root)
    add(q, "piece", state_="verified", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner")
    verified_with_review(ctl)
    new, why = mandate.route_defect(q, ctl, cfg, K, SHA, "lead", "the door never opens", "lead:x")
    assert new and why == "" and ctl.task(K)["reviews"][-1]["correction"] == new


# -- 8. team adapter settings reach running workers --------------------------------------------------------------
def test_adapter_args_reload_without_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    home = tmp_path / "home"
    (home / "control").mkdir(parents=True)
    (home / "worker.toml").write_text(f'vendors = ["fake"]\n[queue]\nbackend = "file"\npath = "{(tmp_path / "q").as_posix()}"\n')
    team = home / "control" / "team.toml"
    team.write_text(f'[adapters.fake]\nkind = "generic"\ncommand = "{PY}"\nargs = ["--old"]\n')
    logs = []
    cfg = config.load()
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=logs.append)
    before = w.adapters["fake"]
    assert before.args == ["--old"]
    team.write_text(f'[adapters.fake]\nkind = "generic"\ncommand = "{PY}"\nargs = ["--new"]\n')
    config.reload_shared(cfg)
    w._sync_adapters()
    assert w.adapters["fake"].args == ["--new"] and before.args == ["--old"]        # a running run keeps its own
    assert any("adapter settings changed" in m for m in logs)
    logs.clear()
    w._sync_adapters()
    assert logs == []                                                               # no change, nothing rebuilt


def test_a_bad_adapter_edit_keeps_the_worker_going(world):
    cfg, _, _, w = world
    good = w.adapters["fake"]
    cfg.adapters = {"fake": {"kind": "generic", "command": sys.executable}, "other": {}}
    cfg.vendors = ["no-such-vendor"]
    w._sync_adapters()
    assert w.adapters["fake"] is good


def test_team_edit_names_what_needs_a_restart():
    before = {"adapters": {"a": {}}, "poll_seconds": 30, "repos": []}
    assert config.needs_restart(before, {"adapters": {"a": {"args": ["x"]}}, "poll_seconds": 30, "repos": [{"name": "b"}]}) == []
    # 2026-11-27 (#67): [slots] reloads on the next tick now, so only poll_seconds needs a restart
    assert config.needs_restart(before, {"adapters": {"a": {}}, "poll_seconds": 5, "repos": [], "slots": {"unity": 2}}) == ["poll_seconds"]


def test_codex_default_args_are_ones_current_codex_accepts(tmp_path):
    from workcard.adapters.base import RunContext
    a = CodexAdapter()
    assert a.args == ["--sandbox", "workspace-write"]
    assert a.build_command(RunContext("k", tmp_path, tmp_path, "", None, tmp_path / "l")) == ["codex", "exec", "--json", "--sandbox", "workspace-write", "-"]
    from workcard.setup import TEAM_TEMPLATE
    assert "--full-auto" not in TEAM_TEMPLATE


# -- 9. headroom: local work waits, cloud work does not wait for CPU ------------------------------------------------
BUSY = {"cpu_percent": 100, "free_ram_gb": 32, "gpu_percent": None}
NO_RAM = {"cpu_percent": 10, "free_ram_gb": 0.5, "gpu_percent": None}


def test_the_headroom_rule():
    cfg = Config(home=Path("."), max_cpu_percent=90, min_free_ram_gb=2)
    assert not resources.has_headroom(cfg, BUSY)[0] and resources.has_headroom(cfg, BUSY, remote=True)[0]
    assert not resources.has_headroom(cfg, NO_RAM)[0] and not resources.has_headroom(cfg, NO_RAM, remote=True)[0]


def test_under_load_only_cloud_vendors_are_chosen(world):
    _, _, _, w = world
    w.adapters["cloud"] = get_adapter("cloud", {"kind": "cloud", "command": sys.executable, "family": "claude"})
    w.adapters["fake"].family_ = None
    card = TaskCard(goal="add the quest log view", acceptance=["x"])
    w._no_room = {"local": "cpu 100% > 90%", "cloud": ""}
    assert w.match(card, {}) == ("cloud", "cloud")
    job = TaskCard(type="job", goal="render the frames", job={"runner": "shell", "args": {"cmd": "x"}})
    assert w.match(job, {}) is None and "too busy" in w._match_reason
    w._no_room = {"local": "ram", "cloud": "free ram 0.5GB < 2GB"}
    assert w.match(card, {}) is None and "too busy" in w._match_reason
    del w.adapters["cloud"]
    w._no_room = {"local": "cpu 100% > 90%", "cloud": ""}
    assert w.match(card, {}) is None and "cpu 100%" in w._match_reason


def test_a_busy_machine_keeps_its_books_but_starts_no_merge_checks(world, monkeypatch):
    cfg, q, ctl, w = world
    cfg.max_cpu_percent, cfg.min_free_ram_gb = 90, 0
    n = add(q)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    monkeypatch.setattr("workcard.worker.daemon.load", lambda c: dict(BUSY))
    seen = []
    monkeypatch.setattr(w, "reconcile_states", lambda repo, issues: seen.append(repo))
    monkeypatch.setattr(w, "_run_merge_queue", lambda once=False: seen.append("merge"))
    assert w.tick() == 0
    assert seen == ["acme/app"]                                     # reconciled; no merge pass; nothing claimed
    assert "too busy" in w._idle and "too busy" in w._why[K]


# -- 10. a worker no longer times out against itself ------------------------------------------------------------------
def test_threads_of_one_process_queue_instead_of_timing_out(world, monkeypatch):
    _, _, ctl, _ = world
    monkeypatch.setattr("workcard.control.LOCK_TIMEOUT_S", 0.2)
    release, held = threading.Event(), threading.Event()

    def long_transaction():
        with ctl._locked():
            held.set()
            release.wait(10)
    errors, got = [], []

    def reader():
        try:
            ctl.task(K)
            got.append(True)
        except Exception as e:
            errors.append(e)
    t = threading.Thread(target=long_transaction)
    t.start()
    held.wait(5)
    r = threading.Thread(target=reader)
    r.start()
    time.sleep(1)                                                    # far past the lock timeout
    assert r.is_alive() and not errors
    release.set()
    t.join(10)
    r.join(10)
    assert got and not errors


def test_lease_renewal_goes_ahead_of_everything_waiting(world):
    _, _, ctl, _ = world
    order, release, held = [], threading.Event(), threading.Event()

    def holder():
        with ctl._locked():
            held.set()
            release.wait(10)

    def waiter(name, renewing):
        ctl._local.renewing = renewing
        with ctl._locked():
            order.append(name)
    threads = [threading.Thread(target=holder)]
    threads[0].start()
    held.wait(5)
    for name, renewing in (("tick", False), ("run", False), ("heartbeat", True)):
        t = threading.Thread(target=waiter, args=(name, renewing))
        t.start()
        threads.append(t)
        time.sleep(0.2)
    release.set()
    [t.join(10) for t in threads]
    assert order == ["heartbeat", "tick", "run"]


def test_other_processes_on_the_lock_can_still_time_out_and_renewal_waits_longer(world, monkeypatch):
    _, _, ctl, _ = world
    monkeypatch.setattr("workcard.control.LOCK_TIMEOUT_S", 0.2)
    ctl.lock_file.parent.mkdir(parents=True, exist_ok=True)
    ctl.lock_file.write_text(f"{psutil.Process().ppid()}:someone-else")     # a live process, not this one
    with pytest.raises(TimeoutError):
        ctl.task(K)
    monkeypatch.setattr("workcard.control.RENEWAL_LOCK_TIMEOUT_S", 1.5)
    ctl._local.renewing = True
    threading.Timer(0.5, lambda: ctl.lock_file.unlink()).start()
    with ctl._locked():
        pass
    ctl._local.renewing = False


def test_a_busy_ledger_file_costs_the_snapshot_never_the_lease(world, tmp_path, monkeypatch):
    _, _, ctl, _ = world
    assert ctl.claim(K, "r1", "fake") == 1
    before = ctl.lease(K)["expires_at"]
    time.sleep(1.1)

    def busy(*a):
        raise PermissionError("sharing violation")
    monkeypatch.setattr(ctl, "_copy_run", busy)
    assert ctl.heartbeat({K: ("r1", tmp_path)}, {"host": "lap1"}) == set()
    assert ctl.lease(K)["expires_at"] > before


def test_a_failed_heartbeat_is_retried_soon(world, monkeypatch):
    cfg, _, ctl, w = world

    def fail(*a):
        raise TimeoutError("could not acquire lock")
    monkeypatch.setattr(ctl, "heartbeat", fail)
    w.heartbeat()
    assert w._hb_failing
    monkeypatch.undo()
    w.heartbeat()
    assert not w._hb_failing


def test_a_slow_fetch_does_not_hold_the_clone(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1")
    (cfg.control_dir / ".git").mkdir(parents=True)
    ctl = ControlRepo(cfg)
    during = {}

    def git(*args, **kw):
        if args[0] == "fetch":
            during["locked"] = ctl.lock_file.exists()
        return type("P", (), {"returncode": 1, "stdout": "", "stderr": ""})
    monkeypatch.setattr(ctl, "_git", git)
    ctl.refresh()
    assert during == {"locked": False}


# -- 11. an install made from inside an MSIX app --------------------------------------------------------------------
def launcher(tmp_path: Path, python: str) -> Path:
    """The real shape of a uv/pip launcher: PE, then the target path, then a zip whose script names it again."""
    exe = tmp_path / "fm.exe"
    exe.write_bytes(b"MZ\x00\x00binary\x00\x00" + python.encode() + b"PK\x03\x04__main__.py#!" + python.encode() + b"\nimport sys\n")
    return exe


def test_the_launcher_target_is_read_from_the_exe(tmp_path):
    exe = launcher(tmp_path, r"C:\Users\Sam\AppData\Roaming\uv\tools\foreman\Scripts\python.exe")
    assert launcher_target(exe) == r"C:\Users\Sam\AppData\Roaming\uv\tools\foreman\Scripts\python.exe"
    (tmp_path / "other").write_bytes(b"#!/bin/sh\n")
    assert launcher_target(tmp_path / "other") is None and launcher_target(tmp_path / "missing") is None


def test_doctor_fails_a_launcher_pointing_at_a_missing_python(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "none"))
    monkeypatch.setattr(doctor, "in_packaged_app", lambda: False)
    exe = launcher(tmp_path, r"C:\Users\nobody-here\AppData\Roaming\uv\tools\foreman\Scripts\python.exe")
    (check,) = doctor.install_checks(str(exe))
    assert check.status == doctor.FAIL and "does not exist" in check.detail and "own PowerShell" in check.fix
    good = tmp_path / "python.exe"
    good.write_bytes(b"")
    assert doctor.install_checks(str(launcher(tmp_path, str(good)))) == []
    assert doctor.install_checks(None) == []


def test_doctor_finds_a_private_copy_and_a_packaged_process(tmp_path, monkeypatch):
    private = tmp_path / "Packages" / "Claude_pzs8" / "LocalCache" / "Roaming" / "uv" / "tools" / "foreman"
    private.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert private_installs() == [private]
    monkeypatch.setattr(doctor, "in_packaged_app", lambda: True)
    found = {c.name: c for c in doctor.install_checks(None)}
    assert found["private install"].status == doctor.WARN and str(private) in found["private install"].detail
    assert found["packaged app"].status == doctor.WARN


# -- 12. the worker keeps running when the laptop is unplugged --------------------------------------------------------
@pytest.fixture
def fm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def task_settings(xml: str) -> dict:
    from xml.etree import ElementTree
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    root = ElementTree.fromstring(xml.encode("utf-16"))
    return {e.tag.replace(ns, ""): e.text for e in root.find(f"{ns}Settings")}, root


def test_the_task_definition_ignores_the_battery(fm_home, monkeypatch):
    monkeypatch.setenv("USERNAME", "sam")
    monkeypatch.setenv("USERDOMAIN", "LAPTOP")
    p = service.plan("Windows")
    (path, xml), = p["files"].items()
    settings, root = task_settings(xml)
    assert settings["DisallowStartIfOnBatteries"] == "false" and settings["StopIfGoingOnBatteries"] == "false"
    assert settings["ExecutionTimeLimit"] == "PT0S"                  # the default limit stops a worker after 3 days
    assert p["commands"][0][:2] == ["schtasks", "/Create"] and path in p["commands"][0] and "/XML" in p["commands"][0]
    assert "LAPTOP\\sam" in xml and "--supervise" in xml and not service.stops_on_battery(xml)


def test_paths_with_special_characters_stay_valid_xml(fm_home, monkeypatch):
    xml = service.task_xml(r'C:\A & B\pythonw.exe', '-m foreman --home "C:/x<y"', r"D\u")
    settings, root = task_settings(xml)
    assert settings["StopIfGoingOnBatteries"] == "false"
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    assert root.find(f"{ns}Actions/{ns}Exec/{ns}Command").text == r"C:\A & B\pythonw.exe"


def test_install_writes_utf16_and_falls_back_loudly_if_the_xml_is_refused(fm_home, monkeypatch):
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service, "_python", lambda windowless: r"C:\py\pythonw.exe")
    ran = []

    def fake_run(cmd, **kw):
        ran.append(cmd)
        return type("P", (), {"returncode": 1 if ("/XML" in cmd or "/Query" in cmd) else 0, "stdout": "", "stderr": "bad xml"})   # fresh install: no task yet
    monkeypatch.setattr(service, "run", fake_run)
    fm_home.mkdir(parents=True, exist_ok=True)
    (fm_home / "worker.toml").write_text('host = "lap1"\n')          # install refuses a home with no config
    lines = service.install()
    assert Path(next(iter(service.plan("Windows")["files"]))).read_text(encoding="utf-16").startswith("<?xml")
    assert any("STOPS WHEN THE LAPTOP IS UNPLUGGED" in line for line in lines)
    assert any("/TR" in c for c in ran) and ran[-1][:2] == ["schtasks", "/Run"]


def test_doctor_notices_an_old_task_that_stops_on_battery(fm_home, monkeypatch):
    old = '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Settings><Enabled>true</Enabled></Settings></Task>'
    assert service.stops_on_battery(old)
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")

    def fake_run(cmd, **kw):
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": old if "/XML" in cmd else "Status: Running\n"})
    monkeypatch.setattr(service, "run", fake_run)
    st = service.status()
    assert st["installed"] and st["stops_on_battery"]


# -- 13. the teams table adds up -----------------------------------------------------------------------------------------
def teams_view(tmp_path, reported, capped=0.05):
    from workcard.studio import Team  # noqa: F401
    from workcard.util import iso
    cfg = Config(home=tmp_path, teams={"quests": {"title": "Quests"}, "classes": {"title": "Classes"}})
    issues = [Issue("o/r", n, f"t{n}", "", ["fm:accepted"]) for n in (1, 2)]
    cards = {"o/r#1": TaskCard(goal="a quest stream", acceptance=["x"], team="quests"),
             "o/r#2": TaskCard(goal="a class path", acceptance=["x"], team="classes")}
    recs = {"o/r#1": {"key": "o/r#1", "state": "accepted", "team": "quests", "accepted": {"by": "me", "at": "t"}},
            "o/r#2": {"key": "o/r#2", "state": "accepted", "team": "classes", "accepted": {"by": "me", "at": "t"}}}
    results = [{"key": "o/r#1", "team": "quests", "cost_usd": 5.03, "finished_at": iso()},
               {"key": "o/r#2", "team": "classes", "cost_usd": 1.68, "finished_at": iso()}]
    return studio_view(cfg, issues, cards, recs, results, [], lambda k: recs.get(k, {}), capped, 190, reported_usd=reported)


def test_team_shares_and_total_use_all_reported_cost_not_the_capped_part(tmp_path):
    view = teams_view(tmp_path, reported=6.71)
    teams = {t["id"]: t for t in view["teams"]}
    assert teams["quests"]["share"] == 75 and teams["classes"]["share"] == 25      # was 10060% and 3360%
    assert view["pool"] == {"usd_month": 0.05, "usd_cap": 190, "total_usd": 6.71, "teams_usd": 6.71, "equivalent_usd": 0.0,
                            "billed_total": 6.71, "unattributed_usd": 0.0, "billed_unattributed": 0.0,
                            "equivalent_unattributed": 0.0}


def test_cost_with_no_team_is_shown_as_such(tmp_path):
    view = teams_view(tmp_path, reported=10.0)
    assert view["pool"]["total_usd"] == 10.0 and view["pool"]["unattributed_usd"] == 3.29


def test_the_total_never_falls_below_the_teams(tmp_path):
    view = teams_view(tmp_path, reported=1.0)                       # spend files lag or a run lost its lease
    assert view["pool"]["total_usd"] == 6.71 and view["pool"]["unattributed_usd"] == 0.0


def test_the_page_labels_capped_spend_and_totals_from_all_spend():
    page = (Path(__file__).parent.parent / "workcard" / "templates" / "dashboard.html").read_text(encoding="utf-8")
    assert "twoMoney(pool.billed_total ?? pool.usd_month, pool.equivalent_usd)" in page and "Billed ${money(pool.usd_month)}" in page
    assert "Billed model cost this month" in page and "not billed" in page        # plan usage is never shown as spend
    assert "Shared budget this month" not in page and "Accept despite defect" in page and "override_defect" in page


def test_fm_unity_test_takes_the_slot_unless_the_worker_already_holds_it(tmp_path, monkeypatch):
    from workcard.runners import JobResult, UnityRunner
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "worker.toml").write_text('[tools]\nunity = "unity"\n')
    held = []

    def run(self, ctx):
        held.append((tmp_path / "home" / "host-slots" / "unity" / "0.lock").exists())
        return JobResult(True, "", [], {})
    monkeypatch.setattr(UnityRunner, "run", run)
    args = argparse.Namespace(project=str(tmp_path), out=str(tmp_path / "o"), version=None, platform="EditMode", filter=None,
                              category=None, timeout=60)
    monkeypatch.delenv(resources.SLOT_HELD_ENV, raising=False)
    with pytest.raises(SystemExit):
        cli.cmd_unity_test(args)
    monkeypatch.setenv(resources.SLOT_HELD_ENV, "1")
    with pytest.raises(SystemExit):
        cli.cmd_unity_test(args)
    assert held == [True, False]


# -- 14. the Unity Library is reused across worktrees, opt-in and never half-written ---------------------------------------
from workcard import unitycache  # noqa: E402
from workcard.util import run as _run  # noqa: E402
from tests.conftest import git as _git  # noqa: E402

REL = "unity/Library"


def git_of(cwd, *args, check=True, timeout=120):
    return _run(["git", *args], cwd=cwd, check=check, timeout=timeout)


def make_repo(path: Path, ignore="unity/Library/\n") -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", cwd=path)
    (path / ".gitignore").write_text(ignore)
    return path


def fill(path: Path, text="imported", files=3):
    for i in range(files):
        f = path / "sub" / f"{i}.asset"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


def cache_cfg(tmp_path, **kw):
    return Config(home=tmp_path / "home", unity={"library_cache": REL}, **kw)


def test_seed_misses_then_a_refresh_makes_the_next_run_hit(tmp_path):
    cfg, logs = cache_cfg(tmp_path), []
    first, second = make_repo(tmp_path / "wt1"), make_repo(tmp_path / "wt2")
    assert unitycache.seed(cfg, "a/b", REL, first, git_of, logs.append) == "miss"
    assert "miss" in logs[-1] and not (first / REL).exists()
    fill(first / REL)
    assert unitycache.refresh(cfg, "a/b", REL, first, git_of, logs.append)
    assert unitycache.seed(cfg, "a/b", REL, second, git_of, logs.append) == "hit"
    assert "hit" in logs[-1] and (second / REL / "sub" / "0.asset").read_text() == "imported"
    assert git_of(second, "status", "--porcelain", "--", "unity").stdout == ""     # ignored: the tree stays clean
    assert unitycache.seed(cfg, "a/b", REL, second, git_of, logs.append) == "present"   # never over a live Library


@pytest.mark.parametrize("bad", ["../outside", "/abs/Library", "C:/abs/Library", ".", ".git/Library", ""])
def test_a_path_outside_the_repo_is_refused(tmp_path, bad):
    wt = make_repo(tmp_path / "wt")
    assert unitycache.refusal(git_of, wt, bad)


def test_a_tracked_or_unignored_path_is_refused_both_ways(tmp_path):
    cfg, logs = cache_cfg(tmp_path), []
    unignored = make_repo(tmp_path / "unignored", ignore="")
    assert unitycache.seed(cfg, "a/b", REL, unignored, git_of, logs.append) == "refused" and "not ignored" in logs[-1]
    tracked = make_repo(tmp_path / "tracked", ignore="")
    fill(tracked / REL)
    _git("add", "-A", cwd=tracked)
    (tracked / ".gitignore").write_text("unity/Library/\n")
    assert unitycache.seed(cfg, "a/b", REL, tracked, git_of, logs.append) == "refused" and "tracked" in logs[-1]
    assert not unitycache.refresh(cfg, "a/b", REL, tracked, git_of, logs.append) and "tracked" in logs[-1]
    unitycache.make_cold(git_of, tracked, REL, logs.append)
    assert (tracked / REL / "sub" / "0.asset").exists()                            # never deletes tracked files


def test_a_half_written_snapshot_is_never_used(tmp_path, monkeypatch):
    cfg, logs = cache_cfg(tmp_path), []
    src, dst = make_repo(tmp_path / "src"), make_repo(tmp_path / "dst")
    fill(src / REL, "good")
    assert unitycache.refresh(cfg, "a/b", REL, src, git_of, logs.append)
    fill(src / REL, "half")
    real = unitycache.shutil.copytree

    def dies_midway(from_, to, **kw):
        Path(to).mkdir(parents=True)
        (Path(to) / "partial").write_text("half")
        raise OSError("disk full")
    monkeypatch.setattr(unitycache.shutil, "copytree", dies_midway)
    assert not unitycache.refresh(cfg, "a/b", REL, src, git_of, logs.append)
    assert unitycache.seed(cfg, "a/b", REL, dst, git_of, logs.append) == "failed"     # a failed seed leaves nothing
    assert not (dst / REL).exists()
    monkeypatch.setattr(unitycache.shutil, "copytree", real)
    cache = unitycache.cache_dir(cfg, "a/b", REL)
    assert not [p for p in cache.iterdir() if p.name.startswith(("tmp-", "seed-"))]    # temp folders cleaned
    assert unitycache.seed(cfg, "a/b", REL, dst, git_of, logs.append) == "hit"
    assert (dst / REL / "sub" / "0.asset").read_text() == "good" and not (dst / REL / "partial").exists()


def test_a_temp_folder_or_broken_pointer_counts_as_no_cache(tmp_path):
    cfg, logs = cache_cfg(tmp_path), []
    cache = unitycache.cache_dir(cfg, "a/b", REL)
    (cache / "tmp-dead").mkdir(parents=True)
    (cache / "tmp-dead" / "partial").write_text("half")
    wt = make_repo(tmp_path / "wt")
    assert unitycache.seed(cfg, "a/b", REL, wt, git_of, logs.append) == "miss"         # no pointer
    (cache / unitycache.POINTER).write_text('{"version": "v-gone"}')
    assert unitycache.seed(cfg, "a/b", REL, wt, git_of, logs.append) == "miss" and not (wt / REL).exists()


def test_concurrent_refreshes_and_seeds_only_ever_see_whole_snapshots(tmp_path):
    cfg, logs = cache_cfg(tmp_path), []
    sources = []
    for n in range(3):
        src = make_repo(tmp_path / f"src{n}")
        fill(src / REL, f"version{n}", files=40)
        sources.append(src)
    assert unitycache.refresh(cfg, "a/b", REL, sources[0], git_of, logs.append)
    errors = []

    def refresher(src):
        for _ in range(3):
            if not unitycache.refresh(cfg, "a/b", REL, src, git_of, logs.append):
                errors.append(f"refresh failed: {logs[-1]}")

    def seeder(n):
        for i in range(4):
            wt = make_repo(tmp_path / f"wt{n}-{i}")
            got = unitycache.seed(cfg, "a/b", REL, wt, git_of, logs.append)
            if got != "hit":
                errors.append(f"seed: {got}: {logs[-1]}")
                continue
            found = list((wt / REL / "sub").glob("*.asset"))
            texts = {f.read_text() for f in found}
            if len(found) != 40 or len(texts) != 1:
                errors.append(f"mixed or partial Library: {len(found)} files, {texts}")
    threads = [threading.Thread(target=refresher, args=(s,)) for s in sources] + [threading.Thread(target=seeder, args=(n,)) for n in range(3)]
    [t.start() for t in threads]
    [t.join(timeout=180) for t in threads]
    assert not errors, errors[:3]
    cache = unitycache.cache_dir(cfg, "a/b", REL)
    assert [p.name for p in cache.iterdir() if p.is_dir()] == [json.loads((cache / unitycache.POINTER).read_text())["version"]]


def test_stopping_a_run_aborts_a_seed_and_leaves_no_library(tmp_path):
    cfg, logs = cache_cfg(tmp_path), []
    src, dst = make_repo(tmp_path / "src"), make_repo(tmp_path / "dst")
    fill(src / REL)
    unitycache.refresh(cfg, "a/b", REL, src, git_of, logs.append)
    with pytest.raises(RunStopped):
        unitycache.seed(cfg, "a/b", REL, dst, git_of, logs.append, stopped=lambda: True)
    assert not (dst / REL).exists()
    assert not [p for p in unitycache.cache_dir(cfg, "a/b", REL).iterdir() if p.name.startswith("seed-")]


def test_cards_opt_in_opt_out_or_inherit():
    team, none = Config(home=Path("."), unity={"library_cache": REL}), Config(home=Path("."))
    card = lambda **kw: TaskCard(goal="build the whole game", acceptance=["x"], **kw)
    assert unitycache.configured(none, card()) == (None, False)                         # off unless configured
    assert unitycache.configured(team, card()) == (REL, False)
    assert unitycache.configured(none, card(library_cache="game/Library")) == ("game/Library", False)
    assert unitycache.configured(team, card(library_cache=False)) == (REL, True)
    parsed = parse_card(render_body(card(library_cache=False)))
    assert parsed.library_cache is False
    assert "library_cache" not in render_body(card())                                   # approved digests hold


def cache_world(world, tmp_path, **card_fields):
    from workcard.worker import Running
    cfg, q, ctl, w = world
    cfg.unity = {"library_cache": REL}
    logs = []
    w._log = logs.append
    card = TaskCard(goal="build the whole game", acceptance=["x"], **card_fields)
    wt = make_repo(tmp_path / "run-wt")
    return w, card, Running(K, "run", "fake", "agent", "acme/app", ["**"], True), wt, logs


def publish_cache(world, tmp_path, text="cached"):
    src = make_repo(tmp_path / "published")
    fill(src / REL, text)
    assert unitycache.refresh(world[0], "acme/app", REL, src, git_of, lambda m: None)


def test_the_first_unity_check_seeds_once_and_a_light_check_pays_nothing(world, tmp_path):
    publish_cache(world, tmp_path)
    w, card, r, wt, logs = cache_world(world, tmp_path)
    gate = w._check_gate(r.procs, before_unity=lambda: w._prepare_library(card, r, wt))
    probe = f'"{PY}" -c "import os; print(os.path.exists(\'{REL}/sub/0.asset\'))"'
    light = verify.run_stages([Acceptance(cmd=probe)], wt, None, {}, scope=r.procs, gate=gate)
    assert "False" in light[0]["tail"] and not r.library_prepared and not any("Library" in m for m in logs)
    heavy = verify.run_stages([Acceptance(cmd=probe, unity=True), Acceptance(cmd=probe, unity=True)], wt, None, {}, scope=r.procs, gate=gate)
    assert ["True" in st["tail"] for st in heavy] == [True, True]
    assert sum("cache hit" in m for m in logs) == 1 and not any("already there" in m for m in logs)


def test_a_cold_card_clears_the_path_and_leaves_the_cache_alone(world, tmp_path):
    publish_cache(world, tmp_path)
    w, card, r, wt, logs = cache_world(world, tmp_path, library_cache=False)
    fill(wt / REL, "left by a warm worktree")
    w._prepare_library(card, r, wt)
    assert not (wt / REL).exists() and any("cold build" in m for m in logs)
    fill(wt / REL, "from the cold build")
    w._refresh_library(card, r, wt, [{"cmd": "b", "status": "passed"}], {"b"})
    other = make_repo(tmp_path / "other")
    unitycache.seed(world[0], "acme/app", REL, other, git_of, lambda m: None)
    assert (other / REL / "sub" / "0.asset").read_text() == "cached"                   # not replaced by the cold run


@pytest.mark.parametrize("stages,heavy,job_ok,refreshed", [
    ([{"cmd": "b", "status": "passed"}], {"b"}, False, True),
    ([{"cmd": "b", "status": "no_new_failures"}], {"b"}, False, True),
    ([{"cmd": "b", "status": "failed"}], {"b"}, False, False),
    ([{"cmd": "b", "status": "unrun"}], {"b"}, False, False),
    ([{"cmd": "b", "status": "passed"}, {"cmd": "c", "status": "failed"}], {"b", "c"}, False, False),
    ([{"cmd": "light", "status": "passed"}], set(), False, False),
    ([{"cmd": "light", "status": "failed"}], set(), True, True),
])
def test_only_succeeded_unity_work_refreshes_the_cache(world, tmp_path, stages, heavy, job_ok, refreshed):
    w, card, r, wt, logs = cache_world(world, tmp_path)
    fill(wt / REL)
    r.unity_job_ok = job_ok
    w._refresh_library(card, r, wt, stages, heavy)
    assert (unitycache.cache_dir(world[0], "acme/app", REL) / unitycache.POINTER).exists() is refreshed


def test_a_lost_run_does_not_refresh_the_cache(world, tmp_path):
    w, card, r, wt, logs = cache_world(world, tmp_path)
    fill(wt / REL)
    r.lost = True
    w._refresh_library(card, r, wt, [{"cmd": "b", "status": "passed"}], {"b"})
    assert not (unitycache.cache_dir(world[0], "acme/app", REL) / unitycache.POINTER).exists()


def test_without_configuration_nothing_touches_the_library(world, tmp_path):
    w, card, r, wt, logs = cache_world(world, tmp_path)
    world[0].unity = {}
    fill(wt / REL)
    w._prepare_library(card, r, wt)
    w._refresh_library(card, r, wt, [{"cmd": "b", "status": "passed"}], {"b"})
    assert not any("Library" in m for m in logs) and (wt / REL / "sub" / "0.asset").exists()
    assert not (world[0].home / "unity-library").exists()


@pytest.mark.slow
def test_a_real_run_refreshes_then_the_next_run_starts_from_the_cache(env, tmp_path):
    q = FileQueue(env["qdir"])
    code = tmp_path / "seed-ignore"
    _git("clone", "-q", env["code"], str(code))
    (code / ".gitignore").write_text("unity/Library/\n")
    _git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=code)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "ignore", cwd=code)
    _git("push", "-q", "origin", "HEAD:main", cwd=code)
    build = tmp_path / "build.py"
    seen = tmp_path / "seen.txt"
    build.write_text("import os\n"
                     f"open(r'{seen}', 'a').write(str(os.path.exists('{REL}/imported.txt')) + chr(10))\n"
                     f"os.makedirs('{REL}', exist_ok=True)\nopen('{REL}/imported.txt', 'w').write('done')\n")
    check = {"cmd": f'"{PY}" "{build.as_posix()}"', "unity": True}
    logs: list[str] = []
    cfg = env["make_cfg"]("lapA", unity={"library_cache": REL})
    w = Worker(cfg, queue=q, log=logs.append)
    for name in ("one", "two"):
        n = q.create("acme/app", name, render_body(TaskCard(goal=f"write {name}.txt", scope={"paths": [f"{name}.txt"]}, acceptance=[check])), ["fm:ready"])
        approval.record(w.control, [q.get("acme/app", n)], "test")
        w.serve(once=True)
        assert q.get("acme/app", n).state == "verified", "\n".join(logs)      # the seed never dirties the evidence
    assert seen.read_text().split() == ["False", "True"]
    assert any("cache miss" in m for m in logs) and any("cache hit" in m for m in logs) and any("cache refreshed" in m for m in logs)

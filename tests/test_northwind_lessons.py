"""Lessons from running Workcard on Northwind (2026-11-06/07): `work cancel 571` crashing at the drive root, a main branch
that went red with nobody noticing, disks filled by kept worktrees, mandate caps nobody saw, a team-wide pause,
tooling failures that burned attempts, cloud sessions taking local-only cards, and SHA prefixes."""
import subprocess
import sys
from pathlib import Path

import pytest

from workcard import cli, state
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue, normalize_key
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.conftest import bare_repo
from tests.test_studio_assets import LocalControl

PY = sys.executable.replace("\\", "/")


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


# -- 1. work cancel 571 ----------------------------------------------------------------------------------------------
def test_a_bare_or_hashed_number_means_the_only_repo():
    assert normalize_key("571", ["acme/app"]) == "acme/app#571"
    assert normalize_key("#571", ["acme/app"]) == "acme/app#571"
    assert normalize_key(" acme/app#0571 ", ["acme/app", "acme/tools"]) == "acme/app#571"
    with pytest.raises(ValueError, match="ambiguous"):
        normalize_key("571", ["acme/app", "acme/tools"])
    with pytest.raises(ValueError, match="owner/repo#number"):
        normalize_key("app#5", ["acme/app"])


def test_a_key_without_a_repo_never_becomes_a_path_at_the_drive_root(tmp_path):
    for bad in ("571", "#571", "/571", "acme/app#x"):
        with pytest.raises(ValueError):
            state.path(tmp_path, bad)
    assert state.path(tmp_path, "acme/app#571") == tmp_path / "tasks" / "acme__app" / "571.json"


def test_fm_cancel_with_a_bare_number_cancels_the_task(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    control = bare_repo(tmp_path / "control.git")
    (home / "worker.toml").write_text(
        f'host = "lap1"\n[control]\nurl = "{Path(control).as_posix()}"\n[queue]\nbackend = "file"\n'
        f'path = "{(tmp_path / "q").as_posix()}"\n[[repos]]\nname = "acme/app"\n', encoding="utf-8")
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    q = FileQueue(tmp_path / "q")
    q.create("acme/app", "doomed", render_body(TaskCard(goal="something to cancel", acceptance=["true"])), ["fm:ready"])
    q.create("acme/app", "doomed too", render_body(TaskCard(goal="something to cancel", acceptance=["true"])), ["fm:ready"])
    for given, n in (("1", 1), ("#2", 2)):
        with pytest.raises(SystemExit) as e:
            cli.main(["cancel", given, "--reason", "x"])
        assert e.value.code == 0
        assert q.get("acme/app", n).state == "cancelled"
    assert not list(Path(home.anchor).glob("*.json.tmp"))
    assert (home / "control" / "tasks" / "acme__app" / "1.json").exists()


# -- 8. SHA prefixes for work accept and work review --------------------------------------------------------------------
FULL = "0123456789abcdef0123456789abcdef01234567"


def verified_task(ctl, key="acme/app#1", sha=FULL, **extra):
    rec = state.read(ctl.root, key)
    rec.update(state="verified", generation=1, verified={"sha": sha, "branch": "fm/acme/app/1/g1", "run_id": "r1",
                                                         "generation": 1}, **extra)
    state.write(ctl.root, rec)
    return rec


def test_a_unique_prefix_of_seven_or_more_characters_resolves_to_the_verified_commit():
    assert state.resolve_sha(FULL, FULL[:7]) == FULL
    assert state.resolve_sha(FULL, FULL[:12].upper()) == FULL
    assert state.resolve_sha(FULL, FULL[:6]) == FULL[:6]                 # too short: refused by the caller
    assert state.resolve_sha(FULL, "0123457") == "0123457"               # not a prefix of the verified commit
    assert state.resolve_sha(None, FULL[:7]) == FULL[:7]


def test_accept_and_review_take_the_prefix_shown_in_the_verified_comment(world):
    cfg, q, ctl, w = world
    verified_task(ctl)
    ok, msg = ctl.add_review("acme/app#1", FULL[:12], "me", "independent", "pass")
    assert ok, msg
    assert ctl.task("acme/app#1")["reviews"][-1]["sha"] == FULL           # recorded against the full commit
    ok, msg = ctl.accept("acme/app#1", FULL[:6], "me")
    assert not ok and "7 characters" in msg
    ok, msg = ctl.accept("acme/app#1", FULL[:7], "me")
    assert ok and ctl.task("acme/app#1")["accepted"]["sha"] == FULL, msg


# -- 5. a team-wide pause in the control repo ----------------------------------------------------------------------
def test_a_team_pause_stops_every_worker_and_shows_in_status(world):
    from workcard import approval
    from workcard.board import status_lines
    cfg, q, ctl, w = world
    q.create("acme/app", "work", render_body(TaskCard(goal="write the quest log", acceptance=["true"])), ["fm:ready"])
    approval.record(ctl, q.list("acme/app"), "me")
    ctl.team_pause("me@win", "play-testing on WIN")
    assert w.paused and not w.paused_here
    assert w.tick(once=True) == 0 and "Team paused by me@win" in w._idle and "play-testing" in w._idle
    lines = status_lines(cfg, q, ctl)
    assert any(l.startswith("TEAM PAUSED by me@win") and "play-testing on WIN" in l for l in lines)
    (cfg.home / "PAUSED").write_text("paused\n")                         # the per-machine pause still exists
    assert ctl.team_resume("me@win") and not ctl.team_resume("me@win")
    assert w.paused and w.paused_here and w.team_pause is None
    assert w.tick(once=True) == 0 and w._idle.startswith("Paused (`work worker resume`)")
    (cfg.home / "PAUSED").unlink()
    assert not w.paused


def test_fm_pause_all_is_stored_in_the_control_repo(world, monkeypatch):
    cfg, q, ctl, w = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setenv("FOREMAN_HOME", str(cfg.home))
    cli.main(["pause", "--all", "--reason", "demo day"])
    assert ctl.team_paused()["reason"] == "demo day"
    cli.main(["pause"])
    assert (cfg.home / "PAUSED").exists()
    cli.main(["resume", "--all"])
    assert ctl.team_paused() is None and (cfg.home / "PAUSED").exists()
    cli.main(["resume"])
    assert not (cfg.home / "PAUSED").exists()


# -- 7. the cloud does not take local-only cards; cards can be pinned ---------------------------------------------
def cloud_world(world, caps=None):
    from workcard.adapters.cloud import CloudAdapter
    cfg, q, ctl, w = world
    w.adapters["claude-managed"] = CloudAdapter({"command": sys.executable, **({"caps": caps} if caps else {})})
    w.adapters["claude-managed"].name = "claude-managed"
    w.caps = [*w.caps, "unity-6000.0.23f1"]
    w.cfg.slots["agent"] = 0                                             # local slots full: only the cloud is left
    return w


def test_a_cloud_sandbox_never_claims_dotnet_unity_or_windows_cards(world):
    w = cloud_world(world)
    assert w.match(TaskCard(goal="write the readme", acceptance=["python -m pytest"]), {}) == ("claude-managed", "cloud")
    for card in (TaskCard(goal="engine work here", acceptance=["dotnet test server"]),
                 TaskCard(goal="unity work here", acceptance=["true"], requires={"caps": ["unity-6000"]}),
                 TaskCard(goal="windows only work", acceptance=["powershell -NoProfile -File x.ps1"]),
                 TaskCard(goal="build script work", acceptance=["./build.ps1 verify"]),
                 TaskCard(goal="docker work here", acceptance=['"C:/Program Files/Docker/docker.exe" compose up'])):
        assert w.match(card, {}) is None, card.acceptance
        assert "sandbox lacks" in w._match_reason
    w2 = cloud_world(world, caps=["git", "python", "dotnet"])          # a team that gave its sandbox dotnet
    card = TaskCard(goal="engine work here", acceptance=["dotnet test server"])
    w2.caps = [c for c in w2.caps if c != "dotnet"]                      # the test states its machine, wherever it runs:
    assert w2.match(card, {}) is None                                    # this one verifies the run, so it needs dotnet too
    assert "verified on lap1, which lacks dotnet" in w2._vendor_why["claude-managed"]
    w2.caps = [*w2.caps, "dotnet"]
    assert w2.match(TaskCard(goal="engine work here", acceptance=["dotnet test server"]), {}) == ("claude-managed", "cloud")


def test_requires_host_and_exclude_vendors_pin_a_card(world):
    w = cloud_world(world)
    w.cfg.slots["agent"] = 2
    card = TaskCard(goal="needs this laptop", acceptance=["true"], requires={"host": "LAP*"})
    assert w.match(card, {}) == ("fake", "agent")
    w.cfg.host = "win"
    assert w.match(card, {}) is None and "Pinned to LAP*" in w._match_reason
    w.cfg.host = "lap1"
    w.cfg.slots["agent"] = 0
    assert w.match(card, {}) is None                                     # the cloud does not run on a pinned host
    card = TaskCard(goal="never the cloud", acceptance=["true"], requires={"exclude_vendors": ["cloud"]})
    assert w.match(card, {}) is None
    w.cfg.slots["agent"] = 2
    assert w.match(card, {}) == ("fake", "agent")
    card = TaskCard(goal="not the fake one", acceptance=["true"], requires={"exclude_vendors": "fake"})
    assert w.match(card, {}) == ("claude-managed", "cloud")


# -- 6. tooling failures do not burn attempts -----------------------------------------------------------------------
def test_refused_commands_or_a_failed_agent_make_a_tooling_block(world, tmp_path):
    from workcard import verify
    from workcard.worker import Running
    cfg, q, ctl, w = world
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    card = TaskCard(goal="engine work here", acceptance=["dotnet test"])
    r = Running("acme/app#1", "r1", "claude", "agent", "acme/app", ["**"], True)
    (run_dir / "agent.log").write_text('{"type":"result","permission_denials":[]}\n')
    assert w._tooling_cause(card, r, run_dir, "blocked", True, False) is None       # an empty list is no refusal
    (run_dir / "agent.log").write_text('{"type":"result","permission_denials":[{"tool_name":"Bash"}]}\n')
    t = w._tooling_cause(card, r, run_dir, "blocked", True, False)
    assert t["kind"] == "permission" and t["reason"].startswith("blocked: tooling") and "max_attempts" in t["reason"]
    assert w._tooling_cause(card, r, run_dir, "verified", True, False) is None      # it passed anyway: nothing to say
    (run_dir / "agent.log").write_text("plain output\n")
    r.agent_exit = {"code": 3, "tail": "claude: not logged in"}
    assert w._tooling_cause(card, r, run_dir, "blocked", False, True)["kind"] == "agent-exit"
    assert verify.tooling_signals("Claude requested permissions to use Bash, but you haven't granted it yet.")


def test_a_tooling_block_is_not_counted_against_max_attempts(world):
    from workcard import mandate
    cfg, q, ctl, w = world
    key = "acme/app#1"
    for gen, tooling in ((1, {"kind": "permission"}), (2, None), (3, {"kind": "crash"})):
        rec = state.read(ctl.root, key)
        rec.update(state="claimed", generation=gen, run_id=f"r{gen}")
        state.write(ctl.root, rec)
        (ctl.root / "claims" / "acme__app").mkdir(parents=True, exist_ok=True)
        (ctl.root / "claims" / "acme__app" / "1.json").write_text(
            '{"key": "acme/app#1", "run_id": "r%d", "generation": %d, "worker": "lap1", "expires_at": "2999-01-01T00:00:00+00:00"}'
            % (gen, gen))
        assert ctl.submit(key, f"r{gen}", gen, None, "blocked", {"tooling": tooling, "blocked_reason": "x"})
    rec = ctl.task(key)
    assert rec["tooling_generations"] == [1, 3] and state.attempts(rec) == 1
    m = {"policy": {**mandate.DEFAULT_POLICY, "max_attempts": 2}}
    assert mandate.block_reason(m, {"limits": []}, key, state.attempts(rec)) == ""
    assert "attempts" in mandate.block_reason(m, {"limits": []}, key, rec["generation"])


@pytest.mark.slow
def test_a_run_whose_commands_were_refused_is_blocked_for_tooling_and_keeps_its_work(env):
    from workcard import approval
    from tests.test_merge_queue import check
    w = Worker(env.make_cfg("lap1"), queue=FileQueue(env.qdir), log=lambda m: None)
    card = TaskCard(goal="write quests/a.txt but refused", acceptance=[check("False")], scope={"paths": ["quests/**"]},
                    publish="push")
    w.queue.create("acme/app", "refused", render_body(card), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    w.serve(once=True)
    w.control.refresh()
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and rec["blocked_reason"].startswith("blocked: tooling"), rec
    assert rec["tooling_generations"] == [1] and state.attempts(rec) == 0 and not rec.get("failed_checks")
    heads = subprocess.run(["git", "ls-remote", env.code, "refs/heads/fm/acme/app/1/g1"], capture_output=True, text=True)
    assert heads.stdout.strip(), "the agent's work is kept on its branch"
    assert any("blocked: tooling" in c for c in w.queue.comments("acme/app", 1))


# -- 3. disk: failed worktrees are capped, finished ones go, low disk refuses claims --------------------------------
def make_wt(cfg, n, gen, key=None, age_s=0):
    import json
    import os
    import time
    wt = cfg.home / "worktrees" / "acme__app" / f"{n}-g{gen}"
    (wt / ".foreman").mkdir(parents=True)
    (wt / ".foreman" / "card.json").write_text(json.dumps({"key": key or f"acme/app#{n}", "generation": gen}))
    (wt / "Library").mkdir()
    t = time.time() - age_s
    os.utime(wt, (t, t))
    return wt


def set_task(ctl, n, st, gen, **extra):
    rec = state.read(ctl.root, f"acme/app#{n}")
    rec.update(state=st, generation=gen, **extra)
    state.write(ctl.root, rec)


def test_only_the_latest_failed_generation_is_kept_and_finished_cards_lose_theirs(world):
    cfg, q, ctl, w = world
    blocked = [make_wt(cfg, 1, g) for g in (1, 2, 3)]
    set_task(ctl, 1, "blocked", 3)
    verified = [make_wt(cfg, 2, g) for g in (1, 2)]
    set_task(ctl, 2, "verified", 2, verified={"sha": FULL, "generation": 2})
    merged = make_wt(cfg, 3, 1)
    set_task(ctl, 3, "merged", 1)
    cancelled = make_wt(cfg, 4, 1)
    set_task(ctl, 4, "cancelled", 1)
    removed = set(w._collect_worktrees(force=True))
    assert removed == {blocked[0], blocked[1], verified[0], merged, cancelled}
    assert blocked[2].exists() and verified[1].exists()                 # the latest failure, and the review evidence


def test_kept_failed_worktrees_are_capped_by_count_oldest_first(world):
    cfg, q, ctl, w = world
    w.cfg.max_failed_worktrees = 2
    old, mid, new = make_wt(cfg, 1, 1, age_s=300), make_wt(cfg, 2, 1, age_s=200), make_wt(cfg, 3, 1, age_s=100)
    for n in (1, 2, 3):
        set_task(ctl, n, "blocked", 1)
    assert w._collect_worktrees(force=True) == [old] and mid.exists() and new.exists()
    w.cfg.keep_failed_worktrees = False
    assert set(w._collect_worktrees(force=True)) == {mid, new}
    w.cfg.keep_failed_worktrees, w.cfg.max_failed_worktrees = True, 99
    keep = make_wt(cfg, 5, 1)
    set_task(ctl, 5, "blocked", 2)
    assert w._collect_worktrees(force=True) == [] and keep.exists()     # "all" keeps every failed generation


def test_gc_days_is_a_grace_period_that_low_disk_overrides(world):
    # 2026-11-28 (#115): WIN filled its disk while finished cards' worktrees were still on it.
    cfg, q, ctl, w = world
    w.cfg.defaults = {**(w.cfg.defaults or {}), "gc_days": 3}
    merged = make_wt(cfg, 3, 1)
    set_task(ctl, 3, "merged", 1)
    assert w._collect_worktrees(force=False) == [] and merged.exists()      # inside the grace period
    assert w._collect_worktrees(force=True) == [merged]                     # the disk is below the floor


def test_a_worktree_with_no_card_json_goes_once_it_is_old_and_idle(world):
    import shutil
    cfg, q, ctl, w = world
    import os
    import time
    made = {n: make_wt(cfg, n, 1) for n in (7, 8, 9)}
    dead, young, busy = made[7], made[8], made[9]
    for n, age in ((7, 7200), (8, 60), (9, 7200)):
        shutil.rmtree(made[n] / ".foreman")                 # removing it touches the folder: set the age after
        os.utime(made[n], (time.time() - age,) * 2)
    w.running["acme/app#9"] = type("R", (), {"generation": 1})()
    assert w._collect_worktrees(force=True) == [dead]
    assert young.exists() and busy.exists()                # still being set up, and a run is on it


def test_status_counts_the_space_a_collection_would_free(world):
    from workcard import worktrees
    cfg, q, ctl, w = world
    merged, open_ = make_wt(cfg, 3, 1), make_wt(cfg, 4, 1)
    (merged / "big.bin").write_bytes(b"x" * 5000)
    set_task(ctl, 3, "merged", 1)
    set_task(ctl, 4, "blocked", 1)                       # its latest failure stays: not due
    n, size = worktrees.finished_usage(cfg, ctl, {})
    assert n == 1 and size >= 5000 and open_.exists()


def test_work_gc_previews_then_removes_what_the_worker_would(world, monkeypatch, capsys):
    from workcard import cli
    cfg, q, ctl, w = world
    monkeypatch.setattr(cli, "_ctx", lambda interactive=True: (cfg, q, ctl))
    w.cfg.defaults = {**(w.cfg.defaults or {}), "gc_days": 3}               # a grace period the command does not honour
    merged, blocked = make_wt(cfg, 3, 1), make_wt(cfg, 4, 1)
    (merged / "big.bin").write_bytes(b"x" * 4000)
    set_task(ctl, 3, "merged", 1)
    set_task(ctl, 4, "blocked", 1)
    cli.cmd_gc(type("A", (), {"dry_run": True})())
    out = capsys.readouterr().out
    assert "would remove" in out and "3-g1" in out and "4-g1" not in out and merged.exists()
    cli.cmd_gc(type("A", (), {"dry_run": False})())
    assert "Removed 1 of 1" in capsys.readouterr().out and not merged.exists() and blocked.exists()
    cli.cmd_gc(type("A", (), {"dry_run": False})())
    assert "Nothing to collect" in capsys.readouterr().out


def test_low_disk_refuses_claims_and_the_doctor_says_so(world):
    from workcard import doctor
    from workcard.resources import has_headroom
    cfg, q, ctl, w = world
    cfg.min_free_disk_gb = 20
    snap = {"cpu_percent": 1, "free_ram_gb": 64, "free_disk_gb": 7.5}
    ok, why = has_headroom(cfg, snap)
    assert not ok and "free disk 7.5GB < 20GB" in why
    assert not has_headroom(cfg, snap, remote=True)[0]                  # a cloud run needs a worktree here too
    assert has_headroom(cfg, {**snap, "free_disk_gb": None})[0]         # unknown is not a refusal
    check = doctor.disk_checks(cfg, free_gb=7.5)[0]
    assert check.status == doctor.WARN and "min_free_disk_gb" in check.detail
    assert doctor.disk_checks(cfg, free_gb=100)[0].status == doctor.OK


def test_the_dashboard_shows_low_disk_and_a_team_pause(world):
    from workcard import dashboard
    cfg, q, ctl, w = world
    cfg.min_free_disk_gb = 20
    ctl.team_pause("me@win", "play-testing")
    w.heartbeat()
    import json
    p = ctl.root / "workers" / "lap1.json"
    hb = json.loads(p.read_text())
    hb["load"]["free_disk_gb"] = 3.0
    hb["busy_no_claim"] = True
    p.write_text(json.dumps(hb))
    st = dashboard.build_state(cfg, q, ctl)
    labels = {a["label"]: a for a in st["needs_you"]["alerts"]}
    assert "lap1 has 3.0GB free" in labels["Disk low"]["title"]
    assert labels["Host busy"]["title"] == "lap1 is busy with no claim"
    assert labels["Team paused"]["cmd"] == "work resume --all" and "play-testing" in labels["Team paused"]["why"]
    assert st["workers"][0]["status"] == "paused"


# -- 4. a capped mandate is said out loud ------------------------------------------------------------------------
def test_a_capped_or_nearly_capped_mandate_is_shown_and_commented_once(world):
    from workcard import mandate
    from workcard.board import status_lines
    from workcard.util import write_json
    cfg, q, ctl, w = world
    card = lambda goal, **kw: render_body(TaskCard(goal=goal, acceptance=["true"], milestone="Glass Steps", **kw))
    q.create("acme/app", "Glass Steps", card("the glass steps epic", size="epic"), ["fm:planned"])
    q.create("acme/app", "Stairs", card("build the stairs here", parent=1), ["fm:proposed"])
    mandate.approve(q, ctl, cfg, "Glass Steps", "owner@lap1", max_usd=60)
    write_json(ctl.root / "runs/acme__app/2/r1/result.json", {"key": "acme/app#2", "run_id": "r1", "cost_usd": 50.0})
    w._load_mandates()
    w._announce_mandate_limits(q.list("acme/app"))
    w._announce_mandate_limits(q.list("acme/app"))                    # once only
    said = [c for c in q.comments("acme/app", 1) if "Glass Steps" in c]
    assert len(said) == 1 and "close to its limit" in said[0] and "83%" in said[0]
    assert any("near your limit: work continues" in l for l in status_lines(cfg, q, ctl))
    write_json(ctl.root / "runs/acme__app/2/r2/result.json", {"key": "acme/app#2", "run_id": "r2", "cost_usd": 15.0})
    w._load_mandates()
    w._announce_mandate_limits(q.list("acme/app"))
    w._announce_mandate_limits(q.list("acme/app"))
    said = [c for c in q.comments("acme/app", 1) if "Glass Steps" in c]
    assert len(said) == 2 and "stopped here" in said[1] and "$65.00 reached the $60 limit" in said[1]
    lines = status_lines(cfg, q, ctl)
    assert any("Glass Steps" in l and "paused at your limit" in l for l in lines) and any("LIMIT: spend $65.00" in l for l in lines)


# -- 2. main-red detection: the full check on the merged base ------------------------------------------------------
def test_full_check_settings_and_when_it_is_due(world):
    from datetime import datetime
    from workcard import mergeq
    from workcard.util import write_json
    cfg, q, ctl, w = world
    assert mergeq.full_checks(cfg) == []
    cfg.merge = {"full_check": "dotnet test server", "full_check_every": 3, "full_check_at": "02:00"}
    assert [a.cmd for a in mergeq.full_checks(cfg)] == ["dotnet test server"]
    cfg.defaults = {**cfg.defaults, "targets": {"windows": "./build.ps1 {target}"}}
    cfg.merge["full_check"] = ["verify", {"cmd": "node --test"}]
    assert [(a.target, a.cmd) for a in mergeq.full_checks(cfg)] == [("verify", None), (None, "node --test")]
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    morning, night = datetime(2026, 11, 7, 1, 0), datetime(2026, 11, 7, 2, 30)
    assert mc.due("acme/app", morning) == ""
    assert mc.due("acme/app", night) == "nightly (02:00)"
    write_json(ctl.root / mergeq.main_path("acme/app"), {"pending": 3, "nightly": "2026-11-07"})
    assert mc.due("acme/app", night) == "3 merge(s) since the last full check"
    write_json(ctl.root / mergeq.main_path("acme/app"), {"pending": 1, "nightly": "2026-11-07"})
    assert mc.due("acme/app", night) == ""                              # the night's run is done, too few merges


def bump_pending(w):
    from workcard import mergeq
    from workcard.util import read_json, write_json

    def mutate(root):
        p = root / mergeq.main_path("acme/app")
        write_json(p, {**(read_json(p) or {}), "pending": 1})
    w.control.transact(mutate, "test: one more merge")


@pytest.mark.slow
def test_a_red_main_files_one_p0_card_naming_the_merges_and_says_when_it_is_green(env):
    from workcard import mergeq
    from workcard.taskspec import parse_card
    from tests.test_merge_queue import check, push_to_main, verify_and_accept, worker
    w = worker(env, full_check=check("not os.path.exists('quests/broken.flag')"), full_check_every=1)
    key, sha = verify_and_accept(env, w, path="quests/broken.flag")    # its own check passes; the suite does not
    mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task(key)["state"] == "merged"
    line = mergeq.MainCheck(mergeq.MergeQueue(w)).run("acme/app")
    assert line and "RED" in line, line
    reds = [i for i in w.queue.list("acme/app") if i.title.startswith("Main red:")]
    assert len(reds) == 1 and reds[0].state == "proposed"                # for the director to split: never released
    assert w.control.task(reds[0].key).get("state") in (None, "proposed")
    card = parse_card(reds[0].body)
    assert card.priority == "P0" and card.preflight is False and key in reds[0].body
    assert card.scope.paths == ["quests/**"]
    assert mergeq.MainCheck(mergeq.MergeQueue(w)).run("acme/app") is None   # not due again until the next merge
    bump_pending(w)
    mergeq.MainCheck(mergeq.MergeQueue(w)).run("acme/app")             # still red: a comment, not a second card
    assert len([i for i in w.queue.list("acme/app") if i.title.startswith("Main red:")]) == 1
    assert any("still red" in c for c in w.queue.comments("acme/app", reds[0].number))
    push_to_main(env, {"quests/note.txt": "fixed\n"})
    d = env.tmp / "dev-other"
    subprocess.run(["git", "rm", "-q", "quests/broken.flag"], cwd=d, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fix"], cwd=d, check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=d, check=True)
    bump_pending(w)
    assert "green" in mergeq.MainCheck(mergeq.MergeQueue(w)).run("acme/app")
    assert any("green again" in c for c in w.queue.comments("acme/app", reds[0].number))


# -- 9. a stale control-repo index.lock is removed ------------------------------------------------------------------
def test_an_old_index_lock_without_a_git_process_is_removed(world, monkeypatch):
    import os
    import time
    from workcard import control as control_mod
    cfg, q, ctl, w = world
    lock = ctl.root / ".git" / "index.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    ctl.task("acme/app#1")
    assert lock.exists()                                                # young: a git may be writing it
    old = time.time() - 11 * 60
    os.utime(lock, (old, old))
    monkeypatch.setattr(control_mod, "git_running_in", lambda folder, index_only=False: True)
    ctl.task("acme/app#1")
    assert lock.exists()                                                # a git process could own it
    monkeypatch.setattr(control_mod, "git_running_in", lambda folder, index_only=False: False)
    ctl.task("acme/app#1")
    assert not lock.exists()


# -- 10. docker is a capability only while its daemon answers ----------------------------------------------------
def test_docker_needs_a_daemon_that_answers(world, monkeypatch):
    import types
    from workcard import resources
    cfg, q, ctl, w = world
    monkeypatch.setattr(resources.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "docker" else None)
    up = {"rc": 1}
    monkeypatch.setattr(resources, "run", lambda *a, **k: types.SimpleNamespace(returncode=up["rc"], stdout="", stderr=""))
    assert "docker" not in resources.detect_caps(cfg)
    up["rc"] = 0
    assert "docker" in resources.detect_caps(cfg)
    lines = []
    w._log = lines.append
    w.caps = resources.detect_caps(cfg)
    up["rc"] = 1                                                        # the daemon crashed
    w._refresh_caps(force=True)
    assert "docker" not in w.caps and any("-docker" in l for l in lines)


# -- 11. what a crashed or stopped run left running is killed ------------------------------------------------------
def test_processes_carrying_a_runs_mark_are_killed_and_others_are_not(world):
    import os
    import time
    from workcard.util import RUN_MARK_ENV, run_mark
    from workcard.worker import Running
    cfg, q, ctl, w = world
    cfg.home.mkdir(parents=True, exist_ok=True)
    sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
    start = lambda mark: subprocess.Popen(sleeper, env={**os.environ, RUN_MARK_ENV: mark})
    crashed, live, stranger = (start(run_mark(cfg.home, "r-crashed")), start(run_mark(cfg.home, "r-live")),
                               start(run_mark(Path(cfg.home).parent / "other-home", "r-x")))
    try:
        r = Running("acme/app#1", "r-crashed", "fake", "agent", "acme/app", ["**"], True)
        assert w._leftovers(r) and crashed.wait(timeout=30) is not None
        w.running["acme/app#2"] = Running("acme/app#2", "r-live", "fake", "agent", "acme/app", ["**"], True)
        w._leftovers()                                                  # start-up sweep: only this home, not a live run
        time.sleep(0.5)
        assert live.poll() is None and stranger.poll() is None
        w.running.clear()
        w._leftovers()
        assert live.wait(timeout=30) is not None and stranger.poll() is None
    finally:
        for p in (crashed, live, stranger):
            if p.poll() is None:
                p.kill()


def test_a_run_s_checks_and_agent_carry_its_mark(world):
    from workcard.util import RUN_MARK_ENV
    from workcard.worker import Running
    cfg, q, ctl, w = world
    r = Running("acme/app#1", "r1", "fake", "agent", "acme/app", ["**"], True)
    assert w.scrubbed_env(r)[RUN_MARK_ENV].endswith("|r1") and RUN_MARK_ENV not in w.scrubbed_env()


# -- 12. a correction gets the accepted code of the cards it depends on ---------------------------------------------
@pytest.mark.slow
def test_a_fixes_card_merges_the_accepted_commits_of_its_dependencies(env):
    from workcard import approval
    from tests.test_merge_queue import check, verify_and_accept, worker
    w = worker(env)
    original, _ = verify_and_accept(env, w, path="quests/a.txt")
    wire, wire_sha = verify_and_accept(env, w, path="wire/b.txt")
    both = "os.path.exists('quests/a.txt') and os.path.exists('wire/b.txt') and os.path.exists('quests/c.txt')"
    card = TaskCard(goal="write quests/c.txt", acceptance=[check(both)], scope={"paths": ["quests/**"]},
                    fixes=1, depends_on=[2], publish="push")
    w.queue.create("acme/app", "fix it", render_body(card), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    w.serve(once=True)
    w.control.refresh()
    rec = w.control.task("acme/app#3")
    assert rec["state"] == "verified", rec
    log = subprocess.run(["git", "-C", str(env.tmp / "lap1" / "repos" / "acme__app"), "merge-base", "--is-ancestor",
                          wire_sha, rec["verified"]["sha"]])
    assert log.returncode == 0                                          # #2's accepted commit is in the correction


# -- 13. an original waits for its open correction, and is resolved when the correction merges --------------------
def test_the_original_is_held_while_its_correction_is_open_and_resolved_when_it_merges(world):
    from workcard import mergeq
    cfg, q, ctl, w = world
    q.create("acme/app", "original", render_body(TaskCard(goal="build the journal", acceptance=["true"])), ["fm:accepted"])
    q.create("acme/app", "fix", render_body(TaskCard(goal="fix the journal coin jam", acceptance=["true"], fixes=1)),
             ["fm:ready"])
    set_task(ctl, 1, "accepted", 1, accepted={"sha": FULL, "by": "me"}, verified={"sha": FULL, "generation": 1})
    mq = mergeq.MergeQueue(w)
    assert mq.open_corrections("acme/app") == {"acme/app#1": ["acme/app#2"]}
    assert mq.candidates("acme/app", "head") == []                     # held: the unfixed original must not land first
    set_task(ctl, 2, "merged", 1, accepted={"sha": "f" * 40, "by": "me"})
    assert [r["key"] for r in mq.candidates("acme/app", "head")] == ["acme/app#1"]
    assert w.resolve_corrected(ctl.task("acme/app#2"), TaskCard(goal="fix the journal coin jam", acceptance=["true"],
                                                                fixes=1)) == "superseded"
    rec = ctl.task("acme/app#1")
    assert rec["state"] == "superseded" and rec["superseded_by"] == "acme/app#2"
    assert q.get("acme/app", 1).state == "superseded"
    assert w.resolve_corrected(ctl.task("acme/app#2"), TaskCard(goal="fix the journal coin jam", acceptance=["true"],
                                                                fixes=1)) is None   # nothing left to resolve


# -- 14. a card edited while its run builds is flagged; the result names the version it followed -----------------
def test_a_result_names_the_card_version_it_was_built_against(world):
    from workcard import approval
    from workcard.worker import Running
    cfg, q, ctl, w = world
    q.create("acme/app", "minimap", render_body(TaskCard(goal="build the world map", acceptance=["true"])), ["fm:ready"])
    issue = q.get("acme/app", 1)
    v1 = approval.digest(issue)
    set_task(ctl, 1, "claimed", 1, run_id="r1")
    (ctl.root / "claims" / "acme__app").mkdir(parents=True, exist_ok=True)
    (ctl.root / "claims" / "acme__app" / "1.json").write_text('{"key": "acme/app#1", "run_id": "r1", "generation": 1}')
    assert ctl.record_base("acme/app#1", "r1", 1, FULL, v1)
    r = Running("acme/app#1", "r1", "fake", "agent", "acme/app", ["**"], True)
    r.card_digest = v1
    assert w._card_version(issue, r) == {"version": 1, "changed": False}
    issue.body = issue.body.replace("world map", "world map and the minimap")      # edited mid-run
    q._save(issue)
    assert w._card_version(issue, r) == {"version": 1, "changed": True}
    result = {"run_id": "r1", "generation": 1, "state": "verified", "host": "lap1", "vendor": "fake", "size": "S",
              "tested_sha": FULL, "base_sha": FULL, "agent_summary": "", "stages": [], "evidence_valid": True,
              "usage": {}, "budget": {}, "backstop": False, "artifacts": [], "code_repo": "acme/app",
              "card": {"version": 1, "changed": True}}
    text = w._report(issue, None, result, False)
    assert "edited while this run was building" in text and "v1" in text
    result["card"] = {"version": 2, "changed": False}
    assert "Built against v2 of the card." in w._report(issue, None, result, False)


# -- 15. no "Merge fix: Merge fix: ..."; an unmergeable accepted card can be cancelled ------------------------------
def test_a_merge_fix_that_does_not_merge_is_rebased_not_fixed_again(world):
    from workcard import mergeq
    cfg, q, ctl, w = world
    cfg.merge = {"queue": True}
    q.create("acme/app", "journal", render_body(TaskCard(goal="build the journal", acceptance=["true"])), ["fm:accepted"])
    set_task(ctl, 1, "accepted", 1, accepted={"sha": FULL, "by": "me"})
    mq = mergeq.MergeQueue(w)
    card = TaskCard(goal="build the journal", acceptance=["true"])
    mq._failed(ctl.task("acme/app#1"), "h1", "conflict", "conflicts with main in: a.txt", card, files=["a.txt"])
    fix_key = ctl.task("acme/app#1")["merge_failure"]["fix"]
    assert fix_key == "acme/app#2" and q.get("acme/app", 2).title.startswith("Merge fix: ")
    set_task(ctl, 2, "accepted", 1, accepted={"sha": "e" * 40, "by": "me"})
    out = mq._failed(ctl.task(fix_key), "h2", "conflict", "conflicts with main in: b.txt", card, files=["b.txt"])
    assert "rebased onto h2" in out
    assert not [i for i in q.list("acme/app") if i.title.startswith("Merge fix: Merge fix")]
    rec = ctl.task(fix_key)
    assert rec["state"] == "ready" and rec["rebased"]["was"] == "e" * 40 and not rec.get("accepted")
    assert q.get("acme/app", 2).state == "ready"
    assert mq.candidates("acme/app", "h3") == []                        # the original still waits for its fix


def test_an_accepted_card_that_cannot_merge_can_be_cancelled(world):
    cfg, q, ctl, w = world
    set_task(ctl, 1, "accepted", 1, accepted={"sha": FULL, "by": "me"})
    ok, msg = ctl.cancel("acme/app#1", "superseded on main")
    assert not ok and "only once the merge queue failed" in msg
    set_task(ctl, 1, "accepted", 1, accepted={"sha": FULL, "by": "me"}, merge_failure={"kind": "conflict"})
    ok, msg = ctl.cancel("acme/app#1", "superseded on main")
    assert ok and ctl.task("acme/app#1")["state"] == "cancelled"
    set_task(ctl, 2, "merged", 1)
    assert not ctl.cancel("acme/app#2")[0]


# -- 16. heavy_checks globs match script names; the doctor names a glob that matches nothing ---------------------
def test_heavy_check_patterns_match_the_script_name_or_target(world):
    from workcard.resources import unity_heavy
    cfg, q, ctl, w = world
    cfg.unity = {"heavy_checks": ["cold-launch*", "smoke"]}
    assert unity_heavy(cfg, "powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools/emberfall-packaged/cold-launch.ps1")
    assert unity_heavy(cfg, r'"C:/Program Files/PowerShell/7/pwsh.exe" -File "tools\cold-launch.ps1"')
    assert unity_heavy(cfg, "./build.ps1 smoke") and unity_heavy(cfg, "x", target="smoke")
    assert not unity_heavy(cfg, "dotnet test server --filter Smokey")


def test_the_doctor_warns_about_dead_heavy_globs_and_one_shared_scope(world):
    from workcard import doctor
    cfg, q, ctl, w = world
    cfg.unity = {"heavy_checks": ["*cold-launch*", "art-import"]}
    mk = lambda goal, paths, check="dotnet test server": render_body(
        TaskCard(goal=goal, acceptance=[check], scope={"paths": paths}))
    q.create("acme/app", "a", mk("engine card one", ["server/tests/Northwind.Tests/**", "server/src/Loot/**"],
                                  "powershell -File tools/cold-launch.ps1"), ["fm:ready"])
    q.create("acme/app", "b", mk("engine card two", ["server/tests/Northwind.Tests/**", "server/src/Quest/**"]), ["fm:ready"])
    q.create("acme/app", "c", mk("engine card three", ["server/tests/Northwind.Tests/Wire/**", "server/src/Wire/**"]),
             ["fm:ready"])
    found = {c.name: c for c in doctor.board_checks(cfg, q.list("acme/app"))}
    assert "'art-import'" in found["heavy_checks"].detail and "cold-launch" not in found["heavy_checks"].detail
    assert "server/tests/Northwind.Tests/**" in found["scope overlap"].detail and "all 3" in found["scope overlap"].detail
    q.create("acme/app", "d", mk("client card here", ["unity/Assets/Scripts/UI/**"]), ["fm:ready"])
    assert "scope overlap" not in {c.name for c in doctor.board_checks(cfg, q.list("acme/app"))}


# -- 17. card-writing traps: quotes, colons, #123 -------------------------------------------------------------------
def body_of(yaml_text):
    return "<!-- fm:task -->\n```yaml\n" + yaml_text + "```\n"


def test_yaml_quoting_traps_point_at_the_line_and_the_fix():
    from workcard.taskspec import CardError, parse_card, repair_yaml
    quote = "goal: 'Make the deploy start from a fresh clone of Coolify's app'\nacceptance: [dotnet test]\n"
    with pytest.raises(CardError) as e:
        parse_card(body_of(quote))
    assert "line 1" in str(e.value) and "Coolify''s" in str(e.value)
    colon = "goal: Fix the loot window: show the corpse\nacceptance: [dotnet test]\n"
    with pytest.raises(CardError) as e:
        parse_card(body_of(colon))
    assert "line 1" in str(e.value) and '"Fix the loot window: show the corpse"' in str(e.value)
    for text in (quote, colon):
        fixed, changes = repair_yaml(text)
        assert len(changes) == 1 and parse_card(body_of(fixed)).goal


def test_depends_on_takes_hash_numbers():
    from workcard.taskspec import CardError, parse_card
    card = parse_card(body_of("goal: wire the loot window\nacceptance: [dotnet test]\ndepends_on: ['#475', 12]\n"
                              "fixes: '#386'\n"))
    assert card.depends_on == [475, 12] and card.fixes == 386
    with pytest.raises(CardError, match="depends_on"):
        parse_card(body_of("goal: wire the loot window\nacceptance: [dotnet test]\ndepends_on: [GS12]\n"))


def test_fm_task_lint_fix_rewrites_the_file(tmp_path):
    f = tmp_path / "card.md"
    f.write_text(body_of("goal: 'The player can't open the journal twice'\nacceptance: [dotnet test]\n"), encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cli.main(["task", "lint", "--file", str(f), "--fix"])
    assert "line 1" in str(e.value.code) and "fixed" in str(e.value.code)
    cli.main(["task", "lint", "--file", str(f)])                       # parses now
    assert "can''t" in f.read_text(encoding="utf-8")


# -- 19. the issue list is cached: a conditional REST request, free when nothing changed ----------------------------
def test_the_issue_list_is_cached_and_refreshed_with_etags(tmp_path, monkeypatch):
    import json
    from workcard.queue import GitHubQueue
    calls, world = [], {"etag": 'W/"1"', "rows": [
        {"number": 2, "title": "two", "body": "b2", "labels": [{"name": "fm:ready"}], "state": "open",
         "updated_at": "2026-11-07T10:00:00Z", "milestone": {"title": "Glass Steps"}},
        {"number": 1, "title": "one", "body": "b1", "labels": [], "state": "closed", "updated_at": "2026-11-06T10:00:00Z"},
        {"number": 3, "title": "a PR", "pull_request": {}, "labels": [], "state": "open", "updated_at": "2026-11-07T11:00:00Z"}]}

    def runner(cmd, input=None, check=False, timeout=None):
        if cmd[1:] == ["api", "rate_limit"]:             # 2026-11-27: the budget check, free and every 5 min; not counted
            return subprocess.CompletedProcess(cmd, 1, "", "offline")
        calls.append(cmd[1:])
        if "-i" in cmd:
            if f"If-None-Match: {world['etag']}" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "HTTP/2.0 304 Not Modified\r\n\r\n", "gh: HTTP 304")
            return subprocess.CompletedProcess(cmd, 0, f'HTTP/2.0 200 OK\r\nEtag: {world["etag"]}\r\n\r\n[]', "")
        since = cmd[-1].split("since=")[1] if "since=" in cmd[-1] else ""
        out = "\n".join(json.dumps(r) for r in world["rows"] if r["updated_at"] >= since)
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr("workcard.queue.run", runner)
    q = GitHubQueue(cache_dir=tmp_path)
    first = q.list("o/r")
    assert [(i.number, i.state, i.closed, i.milestone) for i in first] == [(2, "ready", False, "Glass Steps"), (1, None, True, None)]
    n = len(calls)
    assert [i.number for i in q.list("o/r", "ready")] == [2] and len(calls) == n + 1      # one probe, answered 304
    world["etag"] = 'W/"2"'
    world["rows"][1].update(state="open", updated_at="2026-11-07T12:00:00Z", labels=[{"name": "fm:ready"}])
    again = q.list("o/r", "ready")
    assert sorted(i.number for i in again) == [1, 2] and "since=2026-11-07T10:55:00Z" in calls[-1][-1]   # 5 minutes of overlap; a PR counts (#123)
    assert not any("issue" == c[0] for c in calls)                      # no GraphQL listing at all
    n = len(calls)
    assert len(GitHubQueue(cache_dir=tmp_path, fresh_s=60).list("o/r")) == 2 and len(calls) == n   # work status: no call


# -- review of PR #30: nothing may retry forever ---------------------------------------------------------------
def test_a_crash_clears_old_check_failures_so_a_mandate_does_not_retry_it_every_tick(world):
    from workcard import actions, mandate
    from workcard.worker import Running
    cfg, q, ctl, w = world
    q.create("acme/app", "crashy", render_body(TaskCard(goal="build the crashy thing", acceptance=["true"],
                                                        milestone="M")), ["fm:proposed"])
    mandate.approve(q, ctl, cfg, "M", "owner@lap1")
    set_task(ctl, 1, "claimed", 2, run_id="r2", failed_checks=["dotnet test"])      # generation 1 failed its checks
    (ctl.root / "claims" / "acme__app").mkdir(parents=True, exist_ok=True)
    (ctl.root / "claims" / "acme__app" / "1.json").write_text(
        '{"key": "acme/app#1", "run_id": "r2", "generation": 2, "expires_at": "2999-01-01T00:00:00+00:00"}')
    w._worktree = lambda *a: (_ for _ in ()).throw(RuntimeError("disk on fire"))
    r = Running("acme/app#1", "r2", "fake", "agent", "acme/app", ["**"], True)
    r.generation = 2
    w._run_task(q.get("acme/app", 1), TaskCard(goal="build the crashy thing", acceptance=["true"], milestone="M"), r)
    rec = ctl.task("acme/app#1")
    assert rec["state"] == "blocked" and rec["blocked_reason"].startswith("blocked: tooling")
    assert rec["failed_checks"] is None and rec["tooling_streak"] == 1
    w._load_mandates()
    m, st = w._mandates["M"]
    w._retry_failed_checks("M", m, st, q.list("acme/app"))
    assert ctl.task("acme/app#1")["state"] == "blocked"                           # waits for a person
    assert "tooling 3 times in a row" in mandate.block_reason(m, st, "acme/app#1", 0, 3)
    set_task(ctl, 1, "blocked", 2, failed_checks=["dotnet test"], tooling_streak=3)
    assert actions.retry(cfg, q, ctl, "acme/app#1")[0]
    rec = ctl.task("acme/app#1")
    assert rec["state"] == "ready" and rec["failed_checks"] is None and rec["tooling_streak"] == 0


def test_a_merge_fix_is_rebased_at_most_max_rebases_times(world):
    from workcard import mergeq
    cfg, q, ctl, w = world
    cfg.merge = {"queue": True, "max_rebases": 2}
    q.create("acme/app", "journal", render_body(TaskCard(goal="build the journal", acceptance=["true"])), ["fm:accepted"])
    set_task(ctl, 1, "accepted", 1, accepted={"sha": FULL, "by": "me"})
    mq = mergeq.MergeQueue(w)
    card = TaskCard(goal="build the journal", acceptance=["true"])
    mq._failed(ctl.task("acme/app#1"), "h0", "conflict", "conflicts", card, files=["a.txt"])
    outs = []
    for i in range(4):
        rec = ctl.task("acme/app#2")
        rec.update(state="accepted", accepted={"sha": f"{i}" * 40, "by": "me"})
        state.write(ctl.root, rec)
        outs.append(mq._failed(ctl.task("acme/app#2"), f"h{i + 1}", "conflict", "conflicts again", card, files=["b.txt"]))
    assert ["rebased" in o for o in outs] == [True, True, False, False]
    rec = ctl.task("acme/app#2")
    assert rec["state"] == "accepted" and "max_rebases 2" in rec["merge_failure"]["needs_person"]
    assert not rec["merge_failure"].get("fix") and len(q.list("acme/app")) == 2   # no fix of the fix either


def test_main_red_resolves_its_idle_card_when_green_and_survives_a_filing_error(world, monkeypatch):
    from workcard import mergeq
    from workcard.util import read_json
    cfg, q, ctl, w = world
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    bad = {"cmd": "dotnet test server", "status": "failed", "tail": "boom"}
    monkeypatch.setattr(q, "create", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("github down")))
    line = mc._record("acme/app", "main", "9" * 40, [bad], bad, "nightly", None)
    assert "RED" in line and "card" not in line                                   # not filed, and the run is recorded
    assert read_json(ctl.root / mergeq.main_path("acme/app"))["last_run"]["ok"] is False
    monkeypatch.undo()
    line = mc._record("acme/app", "main", "a" * 40, [bad], bad, "nightly", None)
    assert "RED" in line and "acme/app#1" in line                                 # filed now
    assert q.get("acme/app", 1).state == "proposed"
    good = {"cmd": "dotnet test server", "status": "passed"}
    mc._record("acme/app", "main", "b" * 40, [good], None, "nightly", None)
    assert ctl.task("acme/app#1")["state"] == "cancelled" and q.get("acme/app", 1).state == "cancelled"
    mc._record("acme/app", "main", "c" * 40, [bad], bad, "nightly", None)
    assert len([i for i in q.list("acme/app") if i.title.startswith("Main red")]) == 2   # a clean new card


# -- 2026-11-08: a pre-flight block is not an attempt, and the card comes back by itself when the base moves --------
def _claim(ctl, key, gen):
    rec = state.read(ctl.root, key)
    rec.update(state="claimed", generation=gen, run_id=f"r{gen}")
    state.write(ctl.root, rec)
    (ctl.root / "claims" / "acme__app").mkdir(parents=True, exist_ok=True)
    (ctl.root / "claims" / "acme__app" / f"{key.split('#')[1]}.json").write_text(
        '{"key": "%s", "run_id": "r%d", "generation": %d, "worker": "lap1", "expires_at": "2999-01-01T00:00:00+00:00"}'
        % (key, gen, gen))


def _preflight_block(ctl, key, gen, base="a" * 40):
    _claim(ctl, key, gen)
    assert ctl.submit(key, f"r{gen}", gen, None, "blocked",
                      {"tooling": {"kind": "preflight", "reason": "pre-flight", "refusals": []},
                       "failed_checks": ["build.ps1 journey"], "blocked_reason": "pre-flight",
                       "base_red": {"repo": "acme/app", "sha": base, "cmd": "build.ps1 journey"}})


def test_preflight_blocks_never_spend_attempts_or_the_tooling_streak(world):
    from workcard import mandate
    cfg, q, ctl, w = world
    key = "acme/app#7"
    for gen in range(1, 9):                         # the night of 2026-11-07: eight pre-flight blocks in a row
        _preflight_block(ctl, key, gen)
    rec = ctl.task(key)
    assert state.attempts(rec) == 0 and not rec.get("tooling_streak")
    m = {"policy": {**mandate.DEFAULT_POLICY, "max_attempts": 8}}
    assert mandate.block_reason(m, {"limits": []}, key, state.attempts(rec), rec.get("tooling_streak") or 0) == ""
    assert rec["base_red"]["sha"] == "a" * 40


def test_a_preflight_blocked_card_is_ready_again_once_the_base_moves(world, monkeypatch):
    cfg, q, ctl, w = world
    n = q.create("acme/app", "needs a green base", render_body(TaskCard(goal="prove the thing works end to end",
                                                                         acceptance=["true"])), ["fm:blocked"])
    key = f"acme/app#{n}"
    q.set_state("acme/app", n, "blocked")
    _preflight_block(ctl, key, 1, base="a" * 40)
    head = {"sha": "a" * 40}
    monkeypatch.setattr(w, "_base_head", lambda repo: head["sha"])
    w._retry_base_red("acme/app", q.list("acme/app"))
    assert ctl.task(key)["state"] == "blocked"          # the base is still the red commit: no run, no retry
    head["sha"] = "b" * 40                              # a fix merged
    w._retry_base_red("acme/app", q.list("acme/app"))
    rec = ctl.task(key)
    assert rec["state"] == "ready" and rec.get("base_red") is None and rec.get("tooling") is None
    assert [i for i in q.list("acme/app") if i.key == key][0].state == "ready"


def test_a_normal_run_clears_the_red_base_marker(world):
    cfg, q, ctl, w = world
    key = "acme/app#9"
    _preflight_block(ctl, key, 1)
    _claim(ctl, key, 2)
    assert ctl.submit(key, "r2", 2, None, "verified", {"blocked_reason": None})
    assert ctl.task(key).get("base_red") is None


# -- 2026-11-08: a sandboxed reviewer that cannot run `work verdict` still gets its verdict recorded ---------------------
def test_a_verdict_printed_by_a_sandboxed_reviewer_is_recorded_from_its_output(tmp_path):
    from workcard.util import read_json
    from workcard.worker import verdict_from_output
    brief = 'Finish with exactly one command:\n  `work verdict pass --note "<one paragraph: what you verified and how>"`\n' \
            '  `work verdict defect --note "<what is wrong, specific enough to become the correction task\'s goal>"`\n'
    (tmp_path / "agent.log").write_text(brief + "exec work verdict pass --note \"ran the tests, all bite\"\n"
                                        "error: uv trampoline failed to canonicalize script path\n", encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v["verdict"] == "pass" and v["note"] == "ran the tests, all bite" and v["from"] == "output"


def test_the_brief_s_own_examples_are_never_taken_as_a_verdict(tmp_path):
    from workcard.worker import verdict_from_output
    brief = '  `work verdict pass --note "<one paragraph>"`\n  `work verdict defect --note "<what is wrong>"`\nI could not finish.\n'
    (tmp_path / "agent.log").write_text(brief, encoding="utf-8")
    verdict_from_output(tmp_path)
    assert not (tmp_path / "verdict.json").exists()


def test_a_verdict_the_command_wrote_wins_over_the_output(tmp_path):
    from workcard.util import read_json, write_json
    from workcard.worker import verdict_from_output
    write_json(tmp_path / "verdict.json", {"verdict": "defect", "note": "real"})
    (tmp_path / "agent.log").write_text('work verdict pass --note "printed"\n', encoding="utf-8")
    verdict_from_output(tmp_path)
    assert read_json(tmp_path / "verdict.json")["verdict"] == "defect"


# -- 2026-11-08: pre-flight skips a check that names a file the card creates -----------------------------------------------
def test_a_check_naming_a_file_the_card_creates_is_not_a_red_base(tmp_path):
    from workcard.worker import names_missing_path
    (tmp_path / "tools" / "unity-logic-tests").mkdir(parents=True)
    (tmp_path / "tools" / "check-unity-meta.py").write_text("", encoding="utf-8")
    assert names_missing_path("python -I -m unittest discover -s tools/env-kit/tests -v", tmp_path)
    assert names_missing_path('powershell.exe -NoProfile -Command "if (-not (Test-Path docs/art/evidence/water/pool.png)) { exit 1 }"', tmp_path)
    assert not names_missing_path("python -I tools/check-unity-meta.py", tmp_path)
    assert not names_missing_path("dotnet test tools/unity-logic-tests -v q --nologo", tmp_path)
    assert not names_missing_path('"C:/Program Files/Blender Foundation/Blender 5.2/blender.exe" --version', tmp_path)
    assert not names_missing_path("node --test", tmp_path)


# -- 2026-11-08: a run that already submitted is not lost when its claim file is gone ---------------------------------
def test_a_heartbeat_after_our_own_submit_does_not_mark_the_run_lost(world):
    cfg, q, ctl, w = world
    key = "acme/app#11"
    _claim(ctl, key, 1)
    assert ctl.submit(key, "r1", 1, None, "verified", {"blocked_reason": None})
    assert ctl.heartbeat({key: ("r1", None)}, {"host": "lap1"}) == set()          # our submit removed the claim
    assert ctl.heartbeat({key: ("r0", None)}, {"host": "lap1"}) == {key}          # someone else's run: still lost


# -- 2026-11-08: import churn outside the scope is reverted before the commit -------------------------------------------
def test_out_of_scope_files_the_agent_never_edited_are_churn():
    from workcard.worker import churn_paths
    changed = [("M", "unity/Assets/Scripts/World/WaterLook.cs"),                    # in scope
               ("A", "docs/art/evidence/water/pool.png"),                            # in scope
               ("M", "unity/Assets/UniversalRenderPipelineGlobalSettings.asset"),   # Unity re-serialised it
               ("M", "unity/Assets/Resources/GlassSteps/gs_caustic.png.meta"),      # importer churn
               ("M", "unity/Assets/StreamingAssets/Content/rules.json"),            # derived: kept
               ("M", "tools/unity-compile-check/UnityStubs.cs"),                    # out of scope but the agent edited it
               ("M", ".foreman/notes.md")]
    scope = ["unity/Assets/Scripts/World/WaterLook.cs", "docs/art/evidence/water/**"]
    keep = ["unity/Assets/StreamingAssets/Content/**"]
    edited = ["C:/wt/tools/unity-compile-check/UnityStubs.cs", "unity/Assets/Scripts/World/WaterLook.cs"]
    assert churn_paths(changed, scope, keep, edited) == [
        ("M", "unity/Assets/UniversalRenderPipelineGlobalSettings.asset"),
        ("M", "unity/Assets/Resources/GlassSteps/gs_caustic.png.meta")]


def test_churn_is_reverted_in_a_real_worktree(tmp_path):
    import subprocess
    from types import SimpleNamespace as NS
    from workcard.worker import Worker
    def git(*a):
        return subprocess.run(["git", *a], cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip()
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (tmp_path / "src").mkdir(); (tmp_path / "src" / "a.cs").write_text("a\n"); (tmp_path / "settings.asset").write_text("x\n")
    git("add", "-A"); git("commit", "-qm", "base"); base = git("rev-parse", "HEAD")
    (tmp_path / "src" / "a.cs").write_text("a2\n"); (tmp_path / "settings.asset").write_text("churn\n")
    (tmp_path / "new.meta").write_text("m\n"); git("add", "-A")
    w = Worker.__new__(Worker); w.cfg = NS(defaults={})
    w._git = lambda wt, *a, check=True: subprocess.run(["git", *a], cwd=wt, capture_output=True, text=True, check=check)
    led = NS(state=lambda: {"files_measured": True, "files": ["src/a.cs"]})
    dropped = w._drop_churn(tmp_path, base, NS(scope=NS(paths=["src/**"])), led, [])
    assert sorted(dropped) == ["new.meta", "settings.asset"]
    assert (tmp_path / "settings.asset").read_text() == "x\n" and not (tmp_path / "new.meta").exists()
    assert git("diff", "--cached", "--name-only", base) == "src/a.cs"


def test_files_merged_in_from_upstream_cards_are_not_churn():
    """2026-11-08: #706 (integrates #700, which carries #676) had six out-of-scope files reverted as 'churn the agent never
    edited' because the diff is taken against the pre-merge base. An integrating run keeps what the merge brought."""
    from types import SimpleNamespace as NS
    from workcard.worker import integrates_upstream
    assert integrates_upstream(NS(integrates=[700]), NS(integrated=[], unmerged=[]))
    assert integrates_upstream(NS(integrates=[]), NS(integrated=["org/r#675"], unmerged=[]))    # a correction's accepted deps
    assert integrates_upstream(NS(integrates=[]), NS(integrated=[], unmerged=[("org/r#9", "abc")]))
    assert not integrates_upstream(NS(integrates=[]), NS(integrated=[], unmerged=[]))


# -- 2026-11-08: work update never ran its background install ---------------------------------------------------------------
def test_update_script_is_launched_with_a_console_flag_that_runs_it():
    """DETACHED_PROCESS gave powershell.exe no console and the script silently never ran (no update.log, worker left paused)."""
    import subprocess
    from workcard import update
    flags = update.windows_launch_flags()
    assert flags & 0x08000000                                   # CREATE_NO_WINDOW
    assert not flags & getattr(subprocess, "DETACHED_PROCESS", 0x00000008)


def test_update_script_stops_the_fm_launchers_and_has_no_stray_escapes():
    """uv could not replace Scripts/fm.exe while a launcher lived ('Ingen tilgang'); a stray \f in the f-string was a form feed."""
    import pathlib
    from workcard import update
    _, text = update.script(pathlib.Path("C:/x"), 1, ["uv", "tool", "install", "x"], "Windows")
    assert "'*-m foreman*'" in text and "'*fm.exe*'" in text
    assert not any(c in text for c in "\f\v\a\b")


def test_worker_install_keeps_an_existing_task_it_cannot_replace(monkeypatch, tmp_path):
    """schtasks /Create answered access denied for a task another session made, though /Run works; the plain fallback
    would have made a task that stops on battery."""
    from workcard import service
    from types import SimpleNamespace as NS
    calls = []
    def fake_run(cmd, check=False, timeout=60):
        calls.append(cmd)
        if "/Create" in cmd:
            return NS(returncode=1, stdout="", stderr="ERROR: Access is denied.")
        return NS(returncode=0, stdout="", stderr="")          # /Query finds the task, /Run starts it
    monkeypatch.setattr(service, "run", fake_run)
    monkeypatch.setattr(service, "plan", lambda system=None: {
        "files": {},
        "commands": [["schtasks", "/Create", "/TN", "t", "/XML", "x", "/F"], ["schtasks", "/Run", "/TN", "t"]],
        "fallback": ["schtasks", "/Create", "/TN", "t", "/TR", "x", "/SC", "ONLOGON"]})
    monkeypatch.setattr("workcard.config.load", lambda: NS(source="x", home=tmp_path))
    out = service.install()
    assert any("keeping it" in line for line in out)
    assert not any("/SC" in c for c in calls)                  # the battery-stopping fallback never ran
    assert any(c[:2] == ["schtasks", "/Run"] for c in calls)   # and the worker is still started


def test_launch_never_uses_detached_process_on_windows(monkeypatch, tmp_path):
    """The real launch() call: background mode must not use DETACHED_PROCESS (the script never ran); --follow stays attached."""
    import subprocess
    from workcard import update
    seen = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.append(kw["creationflags"]))
    update.launch(tmp_path / "update.ps1", follow=False, system="Windows")
    update.launch(tmp_path / "update.ps1", follow=True, system="Windows")
    background, attached = seen
    assert background & 0x08000000 and not background & 0x00000008        # NO_WINDOW, never DETACHED_PROCESS
    assert not attached & 0x00000008 and not attached & 0x08000000        # follow: the script shares this console


def test_a_verdict_line_survives_markdown_a_final_period_and_escaped_quotes():
    """2026-11-08: Codex reviews of #690 and #711 'gave no verdict': the command was wrapped in backticks or bold, ended with a
    period, or had an escaped quote in its note, and none of those parsed."""
    from workcard.worker import parse_lead_command
    assert parse_lead_command('`work verdict pass --note "ok"`') == ("verdict", "pass", "ok")
    assert parse_lead_command('**work verdict pass --note "ok"**') == ("verdict", "pass", "ok")
    assert parse_lead_command('work verdict pass --note "ok".') == ("verdict", "pass", "ok")
    assert parse_lead_command('work verdict defect --note "the \\"x\\" is wrong"') == ("verdict", "defect", 'the "x" is wrong')
    assert parse_lead_command('work verdict pass|defect --note "<reason>"') is None                  # the brief's own example
    assert parse_lead_command('work verdict pass --note "a\nb"') == ("verdict", "pass", "a\nb")      # still multi-line
    # a later prose line is never swallowed into a note
    assert parse_lead_command('work verdict pass --note "ok"\nand then more text "quoted"')[2] == "ok"


# -- 2026-11-24: the Main red card is a proposal that names the failing tests, never a pre-approved runaway ---------------
XUNIT_OUTPUT = """\
[xUnit.net 00:00:01.00]     Northwind.Sim.Tests.AuraTests.Stacks_Decay [FAIL]
[xUnit.net 00:00:01.20]     Northwind.Sim.Tests.AuraTests.Theory(stacks: 3, name: "a b") [FAIL]
[xUnit.net 00:00:02.00]     Northwind.Realm.Tests.MailTests.Sends [FAIL]
[xUnit.net 00:00:02.10]   Finished:    Northwind.Sim.Tests
"""
VSTEST_OUTPUT = """\
  Passed Northwind.Sim.Tests.AuraTests.Applies [3 ms]
  Failed Northwind.Sim.Tests.AuraTests.Stacks_Decay [1 s]
  Error Message:
   Assert.Equal() Failure
  Failed Northwind.Realm.Tests.MailTests.Sends [< 1 ms]
Failed!  - Failed:     2, Passed:  1, Skipped:     0, Total:  3, Duration: 1 s
"""


def test_failing_tests_are_read_from_xunit_vstest_and_pytest_lines_and_never_from_garbage():
    from workcard import mergeq, verify
    assert verify.failing_tests(XUNIT_OUTPUT) == [
        "Northwind.Sim.Tests.AuraTests.Stacks_Decay", 'Northwind.Sim.Tests.AuraTests.Theory(stacks: 3, name: "a b")',
        "Northwind.Realm.Tests.MailTests.Sends"]
    assert verify.failing_tests(VSTEST_OUTPUT) == ["Northwind.Sim.Tests.AuraTests.Stacks_Decay",
                                                   "Northwind.Realm.Tests.MailTests.Sends"]
    assert verify.failing_tests(XUNIT_OUTPUT + VSTEST_OUTPUT)[:1] == ["Northwind.Sim.Tests.AuraTests.Stacks_Decay"]
    assert len(verify.failing_tests(XUNIT_OUTPUT + VSTEST_OUTPUT)) == 3            # both runners' lines: each test once
    assert verify.failing_tests("FAILED tests/x.py::test_y\nFAILED tests/x.py::TestZ::test_w[1] - assert 0\n") == \
        ["tests/x.py::test_y", "tests/x.py::TestZ::test_w[1]"]
    for garbage in ("", None, "\x00\xff\n[FAIL]\n   [FAIL]\nFAILED\nFailed\n[xUnit.net 00:00:01.00] [FAIL]",
                    "error MSB1009: Project file does not exist.\nBuild FAILED.\n    3 Error(s)",
                    "Cannot connect to the Docker daemon. Is the docker daemon running?"):
        assert verify.failing_tests(garbage) == []
    # the full check's record: names and a count from its stages, whatever shape they have
    assert mergeq.failed_tests(None) == ([], None)
    assert mergeq.failed_tests([{"cmd": "x", "status": "failed"}, "junk", {"status": "failed", "failures": 7,
                                                                            "tail": None}]) == ([], None)
    assert mergeq.failed_tests([{"status": "passed", "failures": ["A.B.c"]}]) == ([], None)   # a green stage names none
    assert mergeq.failed_tests([{"status": "failed", "failures": None, "tail": VSTEST_OUTPUT}]) == (
        ["Northwind.Sim.Tests.AuraTests.Stacks_Decay", "Northwind.Realm.Tests.MailTests.Sends"], 2)
    many = [f"Ns.C{i // 50}.T{i}" for i in range(450)]
    names, count = mergeq.failed_tests([{"status": "failed", "failures": many, "failed_count": 450}])
    assert names == many[:200] and count == 450                                    # the list is capped, the count is not
    assert mergeq.class_of("Ns.Class.Method(x: 1.5)") == "Ns.Class" and mergeq.class_of("plain") == ""
    assert mergeq.class_of("tests/x.py::TestZ::test_w[a::b]") == "tests/x.py::TestZ"
    assert mergeq.class_of("tests/x.py::test_y") == "tests/x.py"


def test_the_main_red_card_is_proposed_not_approved_and_lists_the_failing_tests_by_class(world):
    from workcard import mergeq
    from workcard.util import read_json
    cfg, q, ctl, w = world
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    bad = {"cmd": "dotnet test server", "status": "failed", "failures": None, "tail": VSTEST_OUTPUT}
    line = mc._record("acme/app", "main", "a" * 40, [bad], bad, "nightly", None)
    assert "RED" in line and "acme/app#1" in line
    issue = q.get("acme/app", 1)
    assert issue.title == "Main red: dotnet test server" and issue.labels == ["fm:proposed"] and issue.state == "proposed"
    assert not (ctl.root / "approved" / "acme__app" / "1.json").exists()           # nobody released it: no worker starts it
    assert ctl.task(issue.key).get("state") not in ("ready", "claimed")
    body = issue.body
    assert "Failing tests: 2 in 2 class(es):" in body
    assert "- `Northwind.Sim.Tests.AuraTests` (1)\n  - `Northwind.Sim.Tests.AuraTests.Stacks_Decay`" in body.replace("\r\n", "\n")
    assert "- `Northwind.Realm.Tests.MailTests` (1)" in body
    assert "not approved" in body and "Split it into cards scoped to the failing tests" in body
    run = read_json(ctl.root / mergeq.main_path("acme/app"))["last_run"]
    assert run["ok"] is False and run["failed_count"] == 2
    assert run["failed_tests"] == ["Northwind.Sim.Tests.AuraTests.Stacks_Decay", "Northwind.Realm.Tests.MailTests.Sends"]
    # still red: a comment on the open card, with the tests failing now; never a second card
    worse = {**bad, "tail": VSTEST_OUTPUT + "  Failed Northwind.Sim.Tests.AuraTests.Expires [2 ms]\n"}
    mc._record("acme/app", "main", "b" * 40, [worse], worse, "nightly", None)
    assert len(q.list("acme/app")) == 1 and q.get("acme/app", 1).state == "proposed"
    said = [c for c in q.comments("acme/app", 1) if "still red" in c]
    assert len(said) == 1 and "Failing tests: 3 in 2 class(es):" in said[0] and "AuraTests.Expires" in said[0]
    assert read_json(ctl.root / mergeq.main_path("acme/app"))["last_run"]["failed_count"] == 3
    # green again: the proposal is cancelled and the record names no failing tests
    good = {"cmd": "dotnet test server", "status": "passed"}
    mc._record("acme/app", "main", "c" * 40, [good], None, "nightly", None)
    assert ctl.task(issue.key)["state"] == "cancelled" and q.get("acme/app", 1).state == "cancelled"
    assert "failed_tests" not in read_json(ctl.root / mergeq.main_path("acme/app"))["last_run"]


def test_a_main_red_card_says_so_when_no_failing_test_could_be_read(world):
    from workcard import mergeq
    from workcard.util import read_json
    cfg, q, ctl, w = world
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    bad = {"cmd": "dotnet test server", "status": "failed", "failures": None,
           "tail": "error MSB1009: Project file does not exist.\nBuild FAILED."}
    mc._record("acme/app", "main", "a" * 40, [bad], bad, "nightly", None)
    issue = q.get("acme/app", 1)
    assert issue.state == "proposed" and not (ctl.root / "approved" / "acme__app" / "1.json").exists()
    assert "Failing tests: none could be read" in issue.body and "error MSB1009" in issue.body
    run = read_json(ctl.root / mergeq.main_path("acme/app"))["last_run"]
    assert run["failed_tests"] == [] and run["failed_count"] is None


# -- 2026-11-24: work cancel stops a run already in progress, on any machine ----------------------------------------------
def test_a_cancelled_task_is_lost_to_the_run_working_on_it(world):
    cfg, q, ctl, w = world
    key, other = "acme/app#21", "acme/app#22"
    _claim(ctl, key, 1)
    _claim(ctl, other, 1)
    assert ctl.heartbeat({key: ("r1", None), other: ("r1", None)}, {"host": "lap1"}) == set()
    assert ctl.cancel(key, "not needed")[0]                                        # work cancel, from any machine
    assert ctl.heartbeat({key: ("r1", None), other: ("r1", None)}, {"host": "lap1"}) == {key}
    assert ctl.cancelled_runs == {key}
    assert ctl.active_claim(other)                                                # the other run keeps its lease
    assert not ctl.submit(key, "r1", 1, None, "blocked", {"blocked_reason": "lease lost"})   # kept as stale
    assert state.read(ctl.root, key)["state"] == "cancelled"                      # never reopened, never blocked
    assert ctl.heartbeat({other: ("r1", None)}, {"host": "lap1"}) == set() and ctl.cancelled_runs == set()


def test_the_worker_stops_the_run_of_a_cancelled_task_on_its_next_heartbeat(world, tmp_path):
    from workcard.worker import Running
    cfg, q, ctl, _ = world
    logs: list[str] = []
    w = Worker(cfg, queue=q, control=ctl, log=logs.append)
    key, other = "acme/app#21", "acme/app#22"
    runs = {}
    for k in (key, other):
        _claim(ctl, k, 1)
        d = tmp_path / k.split("#")[1]
        d.mkdir()
        runs[k] = w.running[k] = Running(k, "r1", "fake", "agent", "acme/app", ["**"], True, run_dir=d)
    w.heartbeat()
    assert not runs[key].lost and not (runs[key].run_dir / "STOP").exists()        # not cancelled: untouched
    assert ctl.cancel(key, "not needed")[0]
    w._last_hb_write -= cfg.heartbeat_seconds                  # the next beat is due (a busy worker pushes once per heartbeat_seconds)
    w.heartbeat()
    assert runs[key].lost and (runs[key].run_dir / "STOP").exists()
    assert not runs[other].lost and not (runs[other].run_dir / "STOP").exists()
    said = [m for m in logs if key in m]
    assert len(said) == 1 and said[0].endswith(f"{key} was cancelled; stopping run r1")
    w.heartbeat()
    assert [m for m in logs if key in m] == said                                   # said once

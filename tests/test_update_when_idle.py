"""2026-11-24: both laptops needed `work update` typed by hand three times in one day, and one ran on stale settings for an
evening because nobody did. `[update] auto = "idle"`: a worker with nothing to do installs the commit its source points
at, one machine first, with a rollback when the new install does not pass its check (workcard/autoupdate.py)."""
import dataclasses
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from workcard import autoupdate, board, config, detect, doctor, studio, update
from workcard.autoupdate import Facts, decide, in_quiet_hours, stagger
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.util import iso, write_json
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

OLD, NEW = "0" * 40, "a" * 40
SPEC = "foreman[managed] @ git+https://github.com/o/r"
INSTALL = ["uv", "tool", "install", "--force", "--reinstall", "--refresh", SPEC]
ROLLBACK = ["uv", "tool", "install", "--force", "--reinstall", "--refresh", f"{SPEC}@{OLD}"]
# what the installer runs for SPEC, which names the package by its first name (update.new_name_spec)
NEW_NAME = SPEC.replace("foreman", "workcard", 1)
TOOL = r"C:\Users\x\AppData\Roaming\uv\tools\foreman"
AT = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)


# -- the decision: every condition must hold ------------------------------------------------------------------------------
IDLE = Facts(auto="idle", installed=OLD, target=NEW)


def test_an_idle_worker_that_is_behind_updates():
    assert decide(IDLE) == (True, "go", "")


@pytest.mark.parametrize("change, code", [
    ({"auto": "off"}, "off"),
    ({"running": 1}, "running"),
    ({"claims": 2}, "claims"),
    ({"merging": True}, "merging"),
    ({"paused": True}, "paused"),
    ({"team_paused": True}, "team-paused"),
    ({"quiet": True}, "quiet-hours"),
    ({"failed": "work update failed 2026-11-24: install exited 2"}, "failed"),
    ({"installed": NEW}, "current"),
    ({"installed": NEW[:7]}, "current"),                 # an abbreviated id names the same commit
    ({"target": None}, "no-target"),
    ({"installed": None}, "no-commit"),
    ({"packaged": True}, "packaged"),
    ({"turn": (False, "lap1 goes first")}, "stagger"),
    ({"apps": ("4242: work mcp",)}, "apps"),
])
def test_any_one_reason_not_to_update_is_enough(change, code):
    go, why, text = decide(dataclasses.replace(IDLE, **change))
    assert (go, why) == (False, code) and text


def test_the_stagger_reason_is_passed_on_in_words():
    assert decide(dataclasses.replace(IDLE, turn=(False, "lap1 goes first")))[2] == "lap1 goes first"


# -- one machine first ----------------------------------------------------------------------------------------------------
def rec(host, commit=OLD, age_s=30, started_min=600, **more):
    return {"host": host, "heartbeat": iso(AT - timedelta(seconds=age_s)), "commit": commit, "update_auto": "idle",
            "started": iso(AT - timedelta(minutes=started_min)), "paused": False, "update_failed": None, **more}


def turn(host, workers, settle_min=20):
    return stagger(host, NEW, workers, AT, settle_min * 60, 180)


def test_two_workers_behind_only_the_first_by_name_goes():
    both = [rec("lap1"), rec("lap2")]
    assert turn("lap1", both)[0] is True
    assert turn("lap2", both) == (False, "lap1 goes first")


def test_the_second_follows_only_after_the_first_ran_healthy_on_the_target_for_the_settle_time():
    fresh = [rec("lap1", NEW, started_min=5), rec("lap2")]
    ok, why = turn("lap2", fresh)
    assert ok is False and "settle" in why and "lap1 (5 of 20 min)" in why
    assert turn("lap2", [rec("lap1", NEW, started_min=19), rec("lap2")])[0] is False
    assert turn("lap2", [rec("lap1", NEW, started_min=20), rec("lap2")])[0] is True
    assert turn("lap2", [rec("lap1", NEW, started_min=5), rec("lap2")], settle_min=5)[0] is True
    # on the target but silent (not heartbeating), or with a failed update: not a healthy first machine
    silent = [rec("lap1", NEW, age_s=3600, started_min=60), rec("lap2")]
    assert turn("lap2", silent) == (True, "first among the workers that are behind")
    failed = [rec("lap1", NEW, started_min=60, update_failed="work update failed", update_failed_target="b" * 40), rec("lap2")]
    assert turn("lap2", failed)[1] == "first among the workers that are behind"


def test_nobody_starts_while_another_worker_is_updating_but_a_stale_record_does_not_block():
    going = {"since": iso(AT - timedelta(minutes=5)), "to": NEW}
    ok, why = turn("lap2", [rec("lap1", updating=going), rec("lap2")])
    assert ok is False and why.startswith("lap1 is updating")
    assert turn("lap1", [rec("lap1"), rec("lap2", updating=going)])[0] is False      # even the first by name waits
    stale = {"since": iso(AT - timedelta(minutes=31)), "to": NEW}
    hung = rec("lap1", age_s=30, paused=True, updating=stale)        # its update never started; it still heartbeats
    assert turn("lap2", [hung, rec("lap2")]) == (True, "first among the workers that are behind")
    assert autoupdate.is_updating(rec("lap1", updating=going), AT) and not autoupdate.is_updating(hung, AT)
    assert not autoupdate.did_not_come_back(hung, AT)


# -- a first machine that went down with its update holds the others back (2026-11-24, review of #75) ---------------------
def gone(minutes=31, last_heard_after_s=60, commit=OLD, to=NEW):
    """lap1 recorded "updating" `minutes` ago, heartbeated for a moment while the script stopped it, then nothing."""
    since = AT - timedelta(minutes=minutes)
    return {**rec("lap1", commit), "heartbeat": iso(since + timedelta(seconds=last_heard_after_s)),
            "updating": {"since": iso(since), "to": to}}


def test_a_first_worker_that_never_heartbeats_again_blocks_the_second_past_the_stale_and_settle_times():
    assert turn("lap2", [gone(29), rec("lap2")])[1].startswith("lap1 is updating")              # still under way
    for minutes in (30, 31, 31 + 20, 600):                                   # stale, then past settle_minutes, then hours
        ok, why = turn("lap2", [gone(minutes), rec("lap2")])
        assert (ok, why) == (False, "lap1 did not come back from an update to aaaaaaa; a person looks first"), minutes
    assert turn("lap2", [gone(600, last_heard_after_s=-5), rec("lap2")])[0] is False             # no heartbeat at all since
    assert turn("lap3", [gone(600), rec("lap2"), rec("lap3")])[0] is False                       # everyone, not just the next
    assert autoupdate.stuck([gone(31), rec("lap2"), None], AT) == [("lap1", NEW, gone(31)["updating"]["since"])]
    assert autoupdate.stuck([gone(29), rec("lap1", updating=None)], AT) == []


def test_when_it_heartbeats_again_on_the_target_the_normal_settle_rule_applies():
    back = rec("lap1", NEW, started_min=5, updating=None)                    # a new process: "updating" is gone
    ok, why = turn("lap2", [back, rec("lap2")])
    assert ok is False and "settle" in why and "lap1 (5 of 20 min)" in why
    assert turn("lap2", [rec("lap1", NEW, started_min=20, updating=None), rec("lap2")])[0] is True
    # heard from again is what counts, even if the old "updating" entry were still in the record
    kept = rec("lap1", NEW, started_min=5, updating={"since": iso(AT - timedelta(hours=3)), "to": NEW})
    assert "settle" in turn("lap2", [kept, rec("lap2")])[1]


def test_when_it_heartbeats_again_on_the_old_commit_it_may_retry_and_the_other_waits_its_turn():
    back = rec("lap1", OLD, started_min=5, updating=None)                    # no UPDATE-FAILED: nothing was installed
    assert turn("lap1", [back, rec("lap2")]) == (True, "first among the workers that are behind")
    assert turn("lap2", [back, rec("lap2")]) == (False, "lap1 goes first")
    kept = dict(back, updating={"since": iso(AT - timedelta(hours=3)), "to": NEW})
    assert turn("lap2", [kept, rec("lap2")]) == (False, "lap1 goes first")
    failed = dict(back, update_failed="work update failed: check; rolled back", update_failed_target=NEW)
    assert "lap1 reports a failed update to aaaaaaa" in turn("lap2", [failed, rec("lap2")])[1]


def test_a_newer_target_is_a_new_attempt_and_the_first_live_worker_by_name_goes():
    t2 = "c" * 40
    records = [gone(600), rec("lap2"), rec("lap3")]                          # lap1 still down, its record still says NEW
    go = lambda host: stagger(host, t2, records, AT, 1200, 180)
    assert go("lap2") == (True, "first among the workers that are behind")
    assert go("lap3") == (False, "lap2 goes first")
    assert turn("lap2", records)[0] is False                                 # the old target stays blocked


def test_status_and_doctor_name_the_worker_that_did_not_come_back(tmp_path, monkeypatch):
    since = datetime.now(timezone.utc) - timedelta(hours=2)
    down = {"host": "lap1", "heartbeat": iso(since + timedelta(seconds=40)), "commit": OLD, "version": "0.1.0",
            "updating": {"since": iso(since), "to": NEW}}
    flags = board.worker_flags(down)
    assert f"did not come back from an update to aaaaaaa (started {iso(since)})" in flags and "UPDATING" not in flags
    cfg = Config(home=tmp_path / "home", update={"source": SPEC})
    (cfg.control_dir / "workers").mkdir(parents=True)
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    stuck = lambda: [c for c in doctor.checks(cfg, network=False) if "did not come back" in c.detail]
    assert stuck() == []
    write_json(cfg.control_dir / "workers" / "lap1.json", down)
    write_json(cfg.control_dir / "workers" / "lap2.json", {"host": "lap2", "heartbeat": iso(), "commit": OLD})
    (check,) = stuck()
    assert check.status == doctor.WARN and check.detail.startswith("lap1 did not come back from an update to aaaaaaa")
    assert "lap1" in check.fix and "work update" in check.fix


def test_a_failed_update_to_the_target_anywhere_blocks_everyone():
    failed = rec("lap2", update_failed="work update failed 2026-11-24: check", update_failed_target=NEW)
    ok, why = turn("lap1", [rec("lap1"), failed, rec("lap3")])
    assert ok is False and "lap2 reports a failed update to aaaaaaa" in why
    assert turn("lap3", [rec("lap1"), failed, rec("lap3")])[0] is False
    assert turn("lap1", [rec("lap1"), dict(failed, heartbeat=iso(AT - timedelta(hours=5)))])[0] is False   # silent too
    # a failure on its way to another commit says nothing about this one; one with no commit named blocks while live
    other = rec("lap2", update_failed="work update failed", update_failed_target="b" * 40)
    assert turn("lap1", [rec("lap1"), other])[0] is True
    unknown = rec("lap2", update_failed="work update failed", update_failed_target=None)
    assert turn("lap1", [rec("lap1"), unknown])[0] is False
    assert turn("lap1", [rec("lap1"), dict(unknown, heartbeat=iso(AT - timedelta(hours=5)))])[0] is True


def test_a_worker_that_will_not_go_does_not_hold_the_others_back():
    for stuck in (rec("lap1", update_auto="off"), rec("lap1", update_auto=None), rec("lap1", paused=True),
                  rec("lap1", age_s=3600), rec("lap1", update_hold="2 `work mcp` server(s) of open apps would be stopped"),
                  {"host": "lap1", "heartbeat": iso(AT)}):                           # a version that reports none of this
        assert turn("lap2", [stuck, rec("lap2")])[0] is True, stuck
    assert turn("lap2", [rec("lap1", running=["a/b#1"]), rec("lap2")])[0] is False   # busy passes: it still goes first


# -- settings -------------------------------------------------------------------------------------------------------------
def test_update_settings_are_validated_with_the_other_team_settings():
    assert autoupdate.problems(None) == [] and autoupdate.problems({"source": SPEC}) == []
    assert autoupdate.problems({"auto": "idle", "quiet_hours": ["01:30-03:30", "23:00-02:00"], "settle_minutes": 0}) == []
    assert autoupdate.problems({"auto": "idel"}) == ['[update] auto must be "off", "idle" or "drain", not \'idel\'']
    assert autoupdate.problems({"auto": True})
    for bad in (["1:30"], ["25:00-03:00"], ["01:30-03:60"], ["01:30 to 03:30"], [130], "01:30-03:30"):
        out = autoupdate.problems({"auto": "idle", "quiet_hours": bad})
        assert len(out) == 1 and "quiet_hours" in out[0], bad
    assert "settle_minutes" in autoupdate.problems({"settle_minutes": "20"})[0]
    assert "settle_minutes" in autoupdate.problems({"settle_minutes": -1})[0]
    assert studio.problems({"update": {"auto": "always"}}) == ['[update] auto must be "off", "idle" or "drain", not \'always\'']
    assert studio.problems({"update": {"source": SPEC, "auto": "idle"}}) == []


def test_settings_default_to_off_and_any_problem_means_off():
    assert autoupdate.settings(None) == ({"auto": "off", "quiet_hours": [], "settle_minutes": 20, "drain_minutes": 90,
                                          "stop_apps": False}, [])
    assert autoupdate.settings({"source": SPEC})[0]["auto"] == "off"
    st, bad = autoupdate.settings({"auto": "IDLE", "quiet_hours": ["01:30-03:30"], "settle_minutes": 5})
    assert st == {"auto": "idle", "quiet_hours": [(90, 210)], "settle_minutes": 5.0, "drain_minutes": 90.0,
                  "stop_apps": False} and bad == []
    st, bad = autoupdate.settings({"auto": "idle", "quiet_hours": ["nonsense"]})
    assert st["auto"] == "off" and bad


def test_a_bad_update_edit_keeps_the_settings_a_running_worker_has(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "control").mkdir(parents=True)
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    (home / "worker.toml").write_text('host = "lap1"\n', encoding="utf-8")
    team = home / "control" / "team.toml"
    team.write_text(f'prefer = ["claude"]\n[update]\nsource = "{SPEC}"\nauto = "idle"\nquiet_hours = ["01:30-03:30"]\n',
                    encoding="utf-8")
    cfg = config.load()
    good = dict(cfg.update)
    assert good["auto"] == "idle"
    team.write_text(f'prefer = ["codex"]\n[update]\nsource = "{SPEC}"\nauto = "idel"\nquiet_hours = ["1.30"]\n', encoding="utf-8")
    config.reload_shared(cfg)
    config.reload_shared(cfg)
    assert cfg.update == good and cfg.prefer == ["codex"]                 # the rest of the edit still applies
    mine = [w for w in cfg.warnings if w.startswith("[update]")]
    assert len(mine) == 1 and "'idel'" in mine[0] and "keeping the [update] settings already loaded" in mine[0]
    team.write_text(f'[update]\nsource = "{SPEC}"\nauto = "off"\n', encoding="utf-8")
    assert config.reload_shared(cfg).update == {"source": SPEC, "auto": "off"}


# -- quiet hours ----------------------------------------------------------------------------------------------------------
def test_quiet_hours_windows_including_one_that_crosses_midnight():
    at = lambda h, m: datetime(2026, 11, 24, h, m)
    night = [autoupdate.parse_window("01:30-03:30")]
    assert [in_quiet_hours(night, at(*t)) for t in ((1, 29), (1, 30), (2, 0), (3, 29), (3, 30), (12, 0))] == \
        [False, True, True, True, False, False]
    late = [autoupdate.parse_window("23:00-02:00")]
    assert [in_quiet_hours(late, at(*t)) for t in ((22, 59), (23, 0), (23, 59), (0, 0), (1, 59), (2, 0), (12, 0))] == \
        [False, True, True, True, True, False, False]
    assert in_quiet_hours(night + late, at(0, 30)) and not in_quiet_hours(night + late, at(12, 0))
    assert not in_quiet_hours([], at(2, 0))
    assert autoupdate.parse_window("9:05-17:00") == (545, 1020) and autoupdate.parse_window("24:00-01:00") is None


# -- the target commit: git ls-remote, rarely, never the network in a test ------------------------------------------------
def test_the_target_is_resolved_with_ls_remote_at_most_once_per_interval(monkeypatch):
    ran = []
    monkeypatch.setattr(update, "run", lambda cmd, **kw: ran.append(cmd) or type("P", (), {
        "returncode": 0, "stdout": f"{NEW}\tHEAD\n{'b' * 40}\trefs/heads/next\n", "stderr": ""})())
    cache = autoupdate.TargetCache()
    get = lambda spec, t: cache.get(spec, update.expected_commit, update.source_ref, t)
    assert get(SPEC, 1000.0) == (NEW, "")
    assert ran == [["git", "ls-remote", "https://github.com/o/r", "HEAD"]]
    assert get(SPEC, 1000.0 + autoupdate.RESOLVE_EVERY_S - 1) == (NEW, "") and len(ran) == 1      # cached
    assert get(SPEC, 1000.0 + autoupdate.RESOLVE_EVERY_S) == (NEW, "") and len(ran) == 2          # asked again
    assert get(SPEC + "@next", 1000.0 + autoupdate.RESOLVE_EVERY_S + 1) == ("b" * 40, "")         # a new source: at once
    assert ran[-1] == ["git", "ls-remote", "https://github.com/o/r", "next"]
    assert autoupdate.RESOLVE_EVERY_S >= 600


def test_a_source_that_is_not_git_or_a_failed_lookup_gives_no_target_and_is_not_asked_every_tick(monkeypatch):
    ran = []
    monkeypatch.setattr(update, "run", lambda cmd, **kw: ran.append(cmd) or type("P", (), {
        "returncode": 128, "stdout": "", "stderr": "fatal: unable to access"})())
    cache = autoupdate.TargetCache()
    get = lambda spec, t: cache.get(spec, update.expected_commit, update.source_ref, t)
    target, why = get("foreman", 0.0)
    assert target is None and "not a git URL" in why and ran == []
    assert get("", 1.0) == (None, "[update] source is not set") and ran == []
    target, why = get(SPEC, 2.0)
    assert target is None and "could not resolve" in why and len(ran) == 1
    assert get(SPEC, 60.0)[0] is None and len(ran) == 1                    # the failure is remembered for the interval
    boom = autoupdate.TargetCache()
    assert boom.get(SPEC, lambda s: 1 / 0, update.source_ref, 0.0)[0] is None


# -- rollback: the script puts the previous commit back when the new install does not pass its check ----------------------
def test_the_previous_commit_is_pinned_in_the_same_source():
    assert update.pinned_spec(SPEC, OLD) == f"{SPEC}@{OLD}"
    assert update.pinned_spec(SPEC + "@main", OLD) == f"{SPEC}@{OLD}"
    assert update.pinned_spec("foreman @ git+ssh://git@github.com/o/r.git@v1#egg=foreman", OLD) == \
        f"foreman @ git+ssh://git@github.com/o/r.git@{OLD}#egg=foreman"
    assert update.pinned_spec("foreman", OLD) is None and update.pinned_spec(SPEC, None) is None
    assert update.source_ref(update.pinned_spec(SPEC + "@main", OLD)) == ("https://github.com/o/r", OLD)


def test_rollback_command_is_the_installer_on_the_pinned_source(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/uv" if n == "uv" else None)
    assert update.rollback_command(SPEC + "@main", OLD) == [*ROLLBACK[:-1], f"{NEW_NAME}@{OLD}"]
    assert update.rollback_command(SPEC, None) is None and update.rollback_command("foreman", OLD) is None


@pytest.mark.parametrize("system", ["Windows", "Linux"])
@pytest.mark.parametrize("follow", [False, True])
def test_a_failed_check_reinstalls_the_previous_commit_checks_it_and_restarts_the_worker(system, follow):
    _, text = update.script(Path("C:/x"), 1, INSTALL, system, follow=follow, expect=NEW, previous=OLD, tool=TOOL,
                            rollback=ROLLBACK)
    fn = "function Rollback($why)" if system == "Windows" else "rollback() {"
    call = "Rollback" if system == "Windows" else "rollback"
    body = text[text.index(fn):text.index("== work update started")]
    pinned = f"'{SPEC}@{OLD}'"
    reinstall = body.index(f"uv tool install --force --reinstall --refresh {pinned}")
    recheck = body.index(f"workcard update --check --expect-commit {OLD}")
    marker = body.index(f"rolled back from {NEW[:7]} to {OLD}")
    restart = body.index("workcard worker install")
    assert reinstall < recheck < marker < restart < body.index("exit 1")       # in that order, and it still ends failed
    assert f"target: {NEW}" in body                                             # the other machines learn which commit
    assert f"the rollback from {NEW[:7]} to {OLD} failed too" in body          # then: today's failure path
    main = text[text.index("== checking the install"):]
    assert f'{call} "the new install did not pass its check' in main and f'{call} "work is not on PATH' in main
    assert main.index(f"workcard update --check --expect-commit {NEW}") < main.index(f'{call} "the new install')
    # 2026-11-26 (#93): a failed installer rolls back too; it may have removed the old copy without writing the new one
    assert f'{call} "install exited $' in text
    if system == "Windows":
        assert "$global:LASTEXITCODE = 1" in body and "Remove-Item -Force $paused" in body   # global: a function's own copy would hide the exit code
        assert "Out-File -Encoding utf8 $marker" in body
    else:
        assert 'rm -f "$paused"' in body and '> "$marker"' in body


@pytest.mark.parametrize("system", ["Windows", "Linux"])
def test_without_a_known_previous_commit_the_script_is_todays(system):
    plain = update.script(Path("C:/x"), 1, INSTALL, system, expect=NEW, tool=TOOL)
    assert update.script(Path("C:/x"), 1, INSTALL, system, expect=NEW, previous=None, tool=TOOL, rollback=ROLLBACK) == plain
    assert "ollback" not in plain[1]
    # and with a previous commit but no way to pin it (not a git source): no rollback either
    known = update.script(Path("C:/x"), 1, INSTALL, system, expect=NEW, previous=OLD, tool=TOOL, rollback=None)[1]
    assert "ollback" not in known and f"--previous-commit {OLD}" in known


@pytest.mark.parametrize("system", ["Windows", "Linux"])
def test_every_failure_names_the_target_commit_in_the_marker(system, tmp_path):
    text = update.script(Path("C:/x"), 1, INSTALL, system, expect=NEW, tool=TOOL)[1]
    fail = text[text.index("function Fail" if system == "Windows" else "fail() {"):text.index("== work update started")]
    assert f"target: {NEW}" in fail
    assert "target:" not in update.script(Path("C:/x"), 1, INSTALL, system, tool=TOOL)[1]
    (tmp_path / "UPDATE-FAILED").write_text(f"\ufefffm update failed 2026-11-24: check\nlog: x\ntarget: {NEW}\n", encoding="utf-8")
    assert update.failed_target(tmp_path) == NEW
    update.write_failed(tmp_path, "install exited 2")
    assert update.failed_target(tmp_path) is None and update.failed_target(tmp_path / "nowhere") is None


@pytest.mark.parametrize("system, wait", [("Windows", "Get-Process -Id"), ("Linux", "kill -0")])
def test_started_by_the_worker_the_script_waits_for_no_pid(system, wait):
    assert wait in update.script(Path("C:/x"), 4242, INSTALL, system, tool=TOOL)[1]
    text = update.script(Path("C:/x"), None, INSTALL, system, tool=TOOL)[1]
    assert wait not in text and "stopping the background worker" in text       # the script stops the worker itself


# -- open apps: the automatic path waits for the `work mcp` servers, it does not stop them -----------------------------------
def test_fm_mcp_servers_are_recognised_and_nothing_else_is():
    py = r"C:\Python312\python.exe"
    assert update.is_app_server([TOOL + r"\Scripts\fm.exe", "mcp"])
    assert update.is_app_server(["fm", "--home", "/h", "mcp"])
    assert update.is_app_server([py, "-m", "workcard", "mcp"])
    assert update.is_app_server([py, TOOL + r"\Lib\site-packages\foreman\__main__.py", "mcp"], py, TOOL)
    assert update.is_app_server(["python", "x.py", "mcp"], TOOL + r"\Scripts\python.exe", TOOL)
    assert not update.is_app_server([py, "-m", "workcard", "--home", "h", "worker", "start", "--supervise"], py, TOOL)
    assert not update.is_app_server(["fm", "status"]) and not update.is_app_server([])
    assert not update.is_app_server(["npx", "some-server", "mcp"], r"C:\node\node.exe", TOOL)
    assert not update.is_app_server(["python", "x.py", "mcp"], TOOL + r"-x\Scripts\python.exe", TOOL)   # a sibling folder


# -- the worker: facts in, one update out ----------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0,
                 update={"source": SPEC, "auto": "idle"})
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q, logs = LocalControl(cfg), FileQueue(cfg.queue_path), []
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    monkeypatch.setattr(update, "expected_commit", lambda spec: NEW)
    monkeypatch.setattr(update, "app_servers", lambda tool=None: [])
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    started = []
    monkeypatch.setattr(update, "start_unattended", lambda cfg, spec, expect, say=print: started.append((spec, expect)) or True)
    return cfg, ctl, Worker(cfg, queue=q, control=ctl, log=logs.append), logs, started


def record(ctl, host="lap1"):
    return json.loads((ctl.root / "workers" / f"{host}.json").read_text())


def test_an_idle_worker_records_that_it_updates_and_hands_over_to_the_update_script(world):
    cfg, ctl, w, logs, started = world
    assert w.tick() == 0
    assert started == [(SPEC, NEW)]
    assert sum("idle: updating 0000000 -> aaaaaaa" in l for l in logs) == 1
    up = record(ctl)["updating"]
    assert up["to"] == NEW and up["from"] == OLD and up["since"].startswith("20")
    w.heartbeat()                                                             # the heartbeat keeps saying so
    hb = record(ctl)
    assert hb["updating"] == up and hb["update_auto"] == "idle" and hb["update_target"] == NEW and hb["started"]


def test_off_by_default_and_not_when_current_busy_or_failed(world, monkeypatch):
    cfg, ctl, w, logs, started = world
    cfg.update = {"source": SPEC}
    assert w._auto_update() is False and w._update_state["auto"] == "off"
    cfg.update = {"source": SPEC, "auto": "idle"}
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": NEW})
    assert w._auto_update() is False
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    w._side["acme/app#1"] = {"key": "acme/app#1"}                             # a review in progress is work too
    assert w._auto_update() is False
    w._side.clear()
    write_json(ctl.root / "claims" / "acme__app__1.json", {"key": "acme/app#1", "worker": "lap1", "run_id": "r",
                                                          "expires_at": iso(datetime.now(timezone.utc) + timedelta(hours=1))})
    assert w._auto_update() is False
    (ctl.root / "claims" / "acme__app__1.json").unlink()
    update.write_failed(cfg.home, "the new install did not pass its check")
    assert w._auto_update() is False
    (cfg.home / "UPDATE-FAILED").unlink()
    cfg.update = {"source": SPEC, "auto": "idle", "quiet_hours": ["00:00-00:00"]}      # the whole day
    assert w._auto_update() is False
    assert started == [] and not (ctl.root / "workers" / "lap1.json").exists()
    cfg.update = {"source": SPEC, "auto": "idle"}
    assert w._auto_update() is True and started == [(SPEC, NEW)]


def test_the_second_machine_waits_for_the_first_and_says_nothing_every_tick(world):
    cfg, ctl, w, logs, started = world
    write_json(ctl.root / "workers" / "lap0.json", {"host": "lap0", "heartbeat": iso(), "commit": OLD, "update_auto": "idle"})
    assert w._auto_update() is False and w._auto_update() is False and started == []
    assert w._updating is None and not (ctl.root / "workers" / "lap1.json").exists()
    write_json(ctl.root / "workers" / "lap0.json", {
        "host": "lap0", "heartbeat": iso(), "commit": NEW, "update_auto": "idle",
        "started": iso(datetime.now(timezone.utc) - timedelta(minutes=21))})
    assert w._auto_update() is True and started == [(SPEC, NEW)]


def test_the_record_is_written_only_if_the_rule_still_holds_on_the_latest_state(world):
    cfg, ctl, w, logs, started = world
    going = {"host": "lap0", "heartbeat": iso(), "commit": OLD, "update_auto": "idle",
             "updating": {"since": iso(), "to": NEW}}
    rule = lambda records: stagger("lap1", NEW, records, datetime.now(timezone.utc), 1200, 180)
    assert ctl.start_update({"since": iso(), "to": NEW}, rule) is True
    assert record(ctl)["updating"]["to"] == NEW
    (ctl.root / "workers" / "lap1.json").unlink()
    write_json(ctl.root / "workers" / "lap0.json", going)                     # lap0 got there between our look and our write
    assert ctl.start_update({"since": iso(), "to": NEW}, rule) is False
    assert not (ctl.root / "workers" / "lap1.json").exists()
    # the worker: what it saw said go, the transaction says no
    seen = iter([[], None])
    w.control.workers = lambda: next(seen)
    assert w._auto_update() is False and started == [] and w._updating is None


def test_open_apps_hold_the_automatic_update_and_it_is_logged_once_per_target(world, monkeypatch):
    cfg, ctl, w, logs, started = world
    monkeypatch.setattr(update, "app_servers", lambda tool=None: ["4242: fm.exe mcp"])
    assert w._auto_update() is False and w._auto_update() is False and started == []
    said = [l for l in logs if "waits for the apps" in l]
    assert len(said) == 1 and "aaaaaaa" in said[0] and "4242: fm.exe mcp" in said[0]
    assert "work mcp" in w._update_state["hold"]                               # published: the others do not wait for us
    monkeypatch.setattr(update, "expected_commit", lambda spec: "c" * 40)
    w._update_targets = None                                                  # a new target: said once more
    assert w._auto_update() is False and len([l for l in logs if "waits for the apps" in l]) == 2
    monkeypatch.setattr(update, "app_servers", lambda tool=None: [])
    assert w._auto_update() is True and started == [(SPEC, "c" * 40)]


def test_an_unresolvable_source_does_nothing_and_is_logged_once(world, monkeypatch):
    cfg, ctl, w, logs, started = world
    asked = []
    monkeypatch.setattr(update, "expected_commit", lambda spec: asked.append(spec))
    for _ in range(3):
        assert w._auto_update() is False
    assert len(asked) == 1 and len([l for l in logs if "idle updates do nothing" in l]) == 1 and started == []
    cfg.update = {"source": "foreman", "auto": "idle"}
    w._skipped.clear()
    assert w._auto_update() is False and len(asked) == 1 and "not a git URL" in logs[-1]


def test_bad_settings_never_stop_the_tick_and_are_logged_once(world):
    cfg, ctl, w, logs, started = world
    cfg.update = {"source": SPEC, "auto": "idel"}
    assert w.tick() == 0 and w.tick() == 0 and started == []
    assert len([l for l in logs if "'idel'" in l and "automatic updates stay off" in l]) == 1
    cfg.update = {"source": SPEC, "auto": "idle"}
    cfg.warnings.append("[update] auto must be \"off\" or \"idle\", not 'x'; keeping the [update] settings already loaded")
    w._auto_update()
    w._auto_update()
    assert len([l for l in logs if "keeping the [update] settings already loaded" in l]) == 1


def test_an_install_that_cannot_be_started_clears_the_record_and_is_not_retried_for_that_commit(world, monkeypatch):
    cfg, ctl, w, logs, started = world
    calls = []
    monkeypatch.setattr(update, "start_unattended", lambda cfg, spec, expect, say=print: calls.append(expect) and False)
    assert w._auto_update() is False and w._auto_update() is False
    assert calls == [NEW] and w._updating is None
    w.heartbeat()
    assert record(ctl)["updating"] is None and record(ctl)["update_hold"]


def test_a_failed_update_is_reported_with_its_target_in_the_worker_record(world):
    cfg, ctl, w, logs, started = world
    (cfg.home / "UPDATE-FAILED").write_text(f"work update failed 2026-11-24: check; rolled back from {NEW[:7]} to {OLD}\n"
                                            f"log: x\ntarget: {NEW}\n", encoding="utf-8")
    w.heartbeat()
    hb = record(ctl)
    assert hb["update_failed"].startswith("work update failed") and hb["update_failed_target"] == NEW
    assert stagger("lap2", NEW, [hb, rec("lap2")], datetime.now(timezone.utc), 0, 180)[0] is False


# -- the automatic path reuses the work update script and launcher ------------------------------------------------------------
def test_start_unattended_pauses_writes_the_same_script_with_the_rollback_and_launches_it(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": SPEC, "auto": "idle"})
    cfg.home.mkdir()
    launched = []
    monkeypatch.setattr(update, "launch", lambda path, follow, system=None, from_worker=False:
                        launched.append((path, follow, from_worker)))
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/uv" if n == "uv" else None)
    assert update.start_unattended(cfg, SPEC, NEW, say=lambda m: None) is True
    assert update.pause_reason(cfg.home).startswith("paused for the automatic work update to aaaaaaa since 20")
    (path, follow, from_worker), = launched
    assert follow is False and from_worker is True and path.parent == cfg.home
    text = path.read_text(encoding="utf-8")
    assert f"--expect-commit {NEW} --previous-commit {OLD}" in text and f"{NEW_NAME}@{OLD}" in text and "ollback" in text
    assert "Get-Process -Id" not in text and "kill -0" not in text
    # the install names the commit it decided on (2026-12-13), as the rollback names the one it goes back to
    assert text == update.script(cfg.home, None, [*INSTALL[:-1], f"{NEW_NAME}@{NEW}"], expect=NEW, previous=OLD,
                                 rollback=[*ROLLBACK[:-1], f"{NEW_NAME}@{OLD}"])[1]


def test_start_unattended_changes_nothing_when_it_cannot_install_from_here(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1")
    cfg.home.mkdir()
    said = []
    monkeypatch.setattr(update, "launch", lambda *a, **kw: 1 / 0)
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/uv" if n == "uv" else None)
    monkeypatch.setattr(detect, "in_packaged_app", lambda: True)
    assert update.start_unattended(cfg, SPEC, NEW, say=said.append) is False and "MSIX" in said[-1]
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    assert update.start_unattended(cfg, SPEC, NEW, say=said.append) is False and "could not be started" in said[-1]
    assert not (cfg.home / "PAUSED").exists()                                 # a launch that failed leaves no pause behind
    monkeypatch.setattr("shutil.which", lambda n: None)
    assert update.start_unattended(cfg, SPEC, NEW, say=said.append) is False and "neither uv nor pipx" in said[-1]
    assert not (cfg.home / "PAUSED").exists()


def test_fm_update_typed_by_a_person_still_waits_for_its_own_pid_and_gains_the_rollback(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": SPEC})
    cfg.home.mkdir()

    class Ctl:
        root = tmp_path / "home" / "control"

        def refresh(self):
            pass

        def _active_claims(self, root):
            return []
    monkeypatch.setattr(update, "run", lambda cmd, **kw: type("P", (), {"returncode": 0, "stdout": f"{NEW}\tHEAD\n", "stderr": ""})())
    launched = []
    monkeypatch.setattr(update, "launch", lambda path, follow, system=None, from_worker=False: launched.append(from_worker))
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/uv" if n == "uv" else None)
    assert update.update(cfg, Ctl(), say=lambda m: None, sleep=lambda s: None) == 0
    text = next(cfg.home.glob("update.*")).read_text(encoding="utf-8")
    assert ("Get-Process -Id" in text or "kill -0" in text) and launched == [False]
    assert f"{NEW_NAME}@{OLD}" in text and "ollback" in text


# -- visibility -------------------------------------------------------------------------------------------------------------
def test_status_shows_behind_updating_and_a_failed_update_per_worker(world):
    cfg, ctl, w, logs, started = world
    base = {"vendors": ["claude"], "running": [], "caps": [], "load": {"cpu_percent": 3}, "version": "0.1.0"}
    write_json(ctl.root / "workers" / "lap1.json", {**base, "host": "lap1", "heartbeat": iso(), "commit": NEW,
                                                    "update_auto": "idle", "update_target": NEW})
    write_json(ctl.root / "workers" / "lap2.json", {**base, "host": "lap2", "heartbeat": iso(), "commit": OLD,
                                                    "update_hold": "1 `work mcp` server(s) of open apps would be stopped"})
    write_json(ctl.root / "workers" / "lap3.json", {**base, "host": "lap3", "heartbeat": iso(), "commit": OLD,
                                                    "updating": {"since": iso(), "to": NEW}})
    write_json(ctl.root / "workers" / "lap4.json", {
        **base, "host": "lap4", "heartbeat": iso(), "commit": OLD, "update_target": NEW, "update_failed_target": NEW,
        "update_failed": f"work update failed 2026-11-24: check; rolled back from {NEW[:7]} to {OLD}"})
    lines = board.status_lines(cfg, FileQueue(cfg.queue_path), ctl)
    row = lambda host: next(l for l in lines if l.strip().startswith(host))
    assert "behind" not in row("lap1") and "UPDATING" not in row("lap1")
    assert "behind aaaaaaa (auto-update waits: 1 `work mcp` server(s) of open apps would be stopped)" in row("lap2")
    assert "UPDATING to aaaaaaa since 20" in row("lap3") and "stale" not in row("lap3")
    assert "behind aaaaaaa" in row("lap4") and "UPDATE FAILED: work update failed 2026-11-24" in row("lap4")
    old = {"host": "lap3", "commit": OLD, "heartbeat": iso(), "updating": {"since": "2026-11-01T00:00:00+00:00", "to": NEW}}
    assert "UPDATING to aaaaaaa since 2026-11-01T00:00:00+00:00 (stale: it did not finish)" in board.worker_flags(old)
    assert board.worker_flags({"version": "0.1.0", "commit": OLD}) == "  workcard 0.1.0@0000000"    # no target known: no claim


def test_the_doctor_says_when_idle_updates_are_on_and_when_they_cannot_work(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", update={"source": SPEC})
    cfg.home.mkdir()
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    names = lambda: {c.name: c for c in doctor.checks(cfg, network=False)}
    assert "update when idle" not in names()
    cfg.update = {"source": SPEC, "auto": "idle"}
    assert names()["update when idle"].status == doctor.OK
    cfg.update = {"source": "foreman", "auto": "idle"}
    assert names()["update when idle"].status == doctor.WARN and "not a git URL" in names()["update when idle"].detail
    cfg.update = {"source": SPEC, "auto": "idle"}
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": None})
    assert names()["update when idle"].status == doctor.WARN and "records no commit" in names()["update when idle"].detail

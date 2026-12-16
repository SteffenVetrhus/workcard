"""Game-studio round, part 3: metric gates, Unity result parsing, schedules, warm worktrees."""
import sys
from datetime import datetime

import pytest

from workcard import metrics
from workcard.runners import JobContext, UnityRunner
from workcard.taskspec import TaskCard, parse_card, render_body

PY = sys.executable.replace("\\", "/")

NUNIT = """<?xml version="1.0" encoding="utf-8"?>
<test-run id="2" testcasecount="4" result="Failed" total="4" passed="2" failed="1" inconclusive="0" skipped="1">
  <test-suite type="Assembly" name="Game.Tests">
    <test-case name="Completes" fullname="Quests.DrownedLantern.Completes" result="Passed"/>
    <test-case name="HasReward" fullname="Quests.DrownedLantern.HasReward" result="Passed"/>
    <test-case name="Dialogue" fullname="Dialogue.DrownedLantern.Offers" result="Failed"/>
    <test-case name="Slow" fullname="Zones.AshenMarsh.Slow" result="Skipped"/>
  </test-suite>
</test-run>"""
LOG = """Loading scene
NullReferenceException: Object reference not set to an instance of an object
  at QuestGiver.Start ()
Shader error in 'Marsh/Water': undeclared identifier
Build completed"""


# -- metric gates -----------------------------------------------------------------------------------
def test_thresholds_pass_fail_and_silence_fails():
    rows = metrics.evaluate({"frame_ms_p95": "<= 16.6", "log_errors": "<= 0", "memory_mb_peak": "< 3000"},
                            {"frame_ms_p95": 14.2, "log_errors": 3})
    assert [(r["metric"], r["ok"]) for r in rows] == [("frame_ms_p95", True), ("log_errors", False), ("memory_mb_peak", False)]
    assert rows[2]["value"] is None


def test_card_rejects_malformed_thresholds():
    with pytest.raises(Exception, match="threshold"):
        TaskCard(goal="render the marsh shots", acceptance=["x"], metrics={"fps": "about 60"})
    card = parse_card(render_body(TaskCard(goal="perf gate for the marsh", acceptance=["x"], metrics={"frame_ms_p95": "<=16.6"})))
    assert card.metrics == {"frame_ms_p95": "<=16.6"}


def test_metrics_files_are_merged(tmp_path):
    (tmp_path / "artifacts").mkdir()
    metrics.add(tmp_path, {"tests_failed": 0})
    (tmp_path / "artifacts" / "metrics.perf.json").write_text('{"frame_ms_p95": 15.5, "note": "x", "flag": true}')
    assert metrics.read(tmp_path) == {"tests_failed": 0, "frame_ms_p95": 15.5}


# -- Unity results ---------------------------------------------------------------------------------
def test_nunit_and_log_parsing(tmp_path):
    (tmp_path / "results.xml").write_text(NUNIT)
    r = metrics.parse_nunit(tmp_path / "results.xml")
    assert (r["tests_total"], r["tests_passed"], r["tests_failed"], r["tests_skipped"]) == (4, 2, 1, 1)
    assert r["failing"] == ["Dialogue.DrownedLantern.Offers"]
    (tmp_path / "unity.log").write_text(LOG)
    count, samples, licence = metrics.scan_log(tmp_path / "unity.log")
    assert count == 2 and not licence and "NullReferenceException" in samples[0]
    (tmp_path / "lic.log").write_text("Licensing::Module error: No valid Unity Editor license found")
    assert metrics.scan_log(tmp_path / "lic.log")[2]


def ctx(tmp_path, **args):
    out = tmp_path / "artifacts"
    out.mkdir(exist_ok=True)
    return JobContext(tmp_path, out, {"mode": "tests", "platform": "PlayMode", **args}, {"unity": "C:/U/Unity.exe"},
                      tmp_path / "job.log", settings={"cache_server": "10.0.0.5:10080"})


def test_unity_command_line(tmp_path):
    cmd = UnityRunner().command(ctx(tmp_path, filter="Quests.DrownedLantern", category="Smoke"))
    joined = " ".join(cmd)
    assert cmd[0] == "C:/U/Unity.exe" and "-runTests" in cmd and "-testFilter Quests.DrownedLantern" in joined
    assert "-testCategory Smoke" in joined and "-cacheServerEndpoint 10.0.0.5:10080" in joined
    assert "-foremanOut" in cmd


def test_unity_post_turns_reports_into_metrics(tmp_path):
    c = ctx(tmp_path)
    (c.out_dir / "results.xml").write_text(NUNIT)
    (c.out_dir / "unity.log").write_text(LOG)
    ok, out, values = UnityRunner().post(c, 2, "")
    assert not ok and values["tests_failed"] == 1 and values["log_errors"] == 2
    assert "failed: Dialogue.DrownedLantern.Offers" in out
    (c.out_dir / "results.xml").unlink()
    ok, out, _ = UnityRunner().post(c, 0, "")
    assert not ok and "no test results" in out                    # exit 0 but nothing ran is not a pass


# -- schedules -------------------------------------------------------------------------------------
@pytest.mark.parametrize("days,when,due", [
    ("daily", datetime(2026, 11, 2, 2, 0), True), ("daily", datetime(2026, 11, 2, 1, 59), False),
    ("weekdays", datetime(2026, 11, 7, 3, 0), False), ("weekends", datetime(2026, 11, 7, 3, 0), True),
    ("mon,wed", datetime(2026, 11, 4, 3, 0), True), ("mon,wed", datetime(2026, 11, 5, 3, 0), False)])
def test_schedule_due(days, when, due):
    from workcard.worker import schedule_due
    assert schedule_due({"at": "02:00", "days": days}, when) is due


def test_schedule_fires_once_across_workers(tmp_path):
    from workcard import approval
    from workcard.queue import FileQueue
    from workcard.worker import Worker
    from tests.test_studio_assets import LocalControl
    from workcard.config import Config, RepoCfg
    sched = [{"name": "nightly", "at": "02:00", "repo": "acme/game", "recipe": "nightly-build"},
             {"name": "smoke", "at": "03:00", "repo": "acme/game",
              "card": {"type": "job", "goal": "smoke test the build", "job": {"runner": "shell", "args": {"cmd": "true"}}}}]
    q = FileQueue(tmp_path / "q")
    workers = []
    for host in ("lap1", "lap2"):
        cfg = Config(home=tmp_path / "h", host=host, vendors=[], repos=[RepoCfg("acme/game")], schedules=sched,
                     queue_backend="file", queue_path=str(tmp_path / "q"))
        w = Worker(cfg, queue=q, control=LocalControl(cfg), log=lambda m: None)
        workers.append(w)
    when = datetime(2026, 11, 2, 4, 0)
    assert len(workers[0]._run_schedules(when)) == 2
    assert workers[0]._run_schedules(when) == [] and workers[1]._run_schedules(when) == []
    issues = q.list("acme/game")
    assert sorted(i.title.split(" (")[0].split(" 20")[0] for i in issues) == ["Nightly build", "smoke"]
    assert all(i.state == "ready" and approval.is_approved(workers[0].control, i) for i in issues)
    assert parse_card(issues[0].body).series == "nightly-build-standalonewindows64"


# -- end to end (real git: slow) ------------------------------------------------------------------
@pytest.mark.slow
def test_job_that_misses_its_budget_is_blocked_and_trended(env):
    from workcard.control import ControlRepo
    from workcard.queue import FileQueue
    from workcard.worker import Worker
    from tests.test_worker import run_workers
    q = FileQueue(env["qdir"])
    write = (f'"{PY}" -c "import json,os; os.makedirs(\'.foreman/artifacts\', exist_ok=True); '
             f'json.dump({{\'frame_ms_p95\': 21.5, \'log_errors\': 0}}, open(\'.foreman/artifacts/metrics.perf.json\', \'w\'))"')
    q.create("acme/app", "playtest", render_body(TaskCard(type="job", goal="playtest the marsh route",
             job={"runner": "shell", "args": {"cmd": write}}, metrics={"frame_ms_p95": "<= 16.6", "log_errors": "<= 0"},
             series="playtest-marsh")), ["fm:ready"])
    run_workers(Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None))
    assert q.get("acme/app", 1).state == "blocked"
    assert any("frame_ms_p95 | 21.5 | <= 16.6 | FAIL" in c for c in q.comments("acme/app", 1))
    ctl = ControlRepo(env["make_cfg"]("observer"))
    ctl.refresh()
    (rec,) = ctl.metric_series()["playtest-marsh"]
    assert rec["values"]["frame_ms_p95"] == 21.5 and rec["ok"] is False


@pytest.mark.slow
def test_warm_worktree_keeps_library_between_runs(env):
    from workcard.queue import FileQueue
    from workcard.worker import Worker
    from tests.test_worker import run_workers
    q = FileQueue(env["qdir"])
    script = env["tmp"] / "stamp.py"          # acts like Unity: Library/ is ignored by git, as in real projects
    script.write_text("import os, subprocess\n"
                      "exclude = subprocess.run(['git', 'rev-parse', '--git-path', 'info/exclude'], capture_output=True, text=True).stdout.strip()\n"
                      "open(exclude, 'a').write('\\nLibrary/\\nstray.tmp\\n')\n"
                      "os.makedirs('Library', exist_ok=True)\n"
                      "open('Library/cache.bin', 'a').write('x')\n"
                      "open('stray.tmp', 'w').write('y')\n")
    stamp = f'"{PY}" "{script.as_posix()}"'
    for n in range(2):
        q.create("acme/app", f"job {n}", render_body(TaskCard(type="job", goal=f"import pass number {n}",
                 job={"runner": "shell", "args": {"cmd": stamp}})), ["fm:ready"])
    w = Worker(env["make_cfg"]("lap1", unity={"warm_worktrees": 1}, slots={"agent": 1, "job": 1}), queue=q, log=lambda m: None)
    run_workers(w)
    run_workers(w)
    warm = env["tmp"] / "lap1" / "warm" / "acme__app" / "w0"
    assert (warm / "Library" / "cache.bin").read_text() == "xx"      # survived the second checkout
    assert {q.get("acme/app", n).state for n in (1, 2)} == {"done"}

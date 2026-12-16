"""Workcard #68 (2026-11-27): on one host every filtered `dotnet test` check exited 1 although the same commits passed on
the other host. It failed five cards' builds and pre-flights before anyone noticed, and each failure looked like a card
problem. Each machine's check results are now recorded per tree in the control repo (in the run's own submit, or by the
merge queue when they can matter); a host that fails a check another host passes on the same code gets a strike, and
strikes on two different cards mark it suspect for that capability (one flaky disagreement does not). A marked host is
offered no card that needs the capability, shows it in its heartbeat, `work status` and `work doctor`, and is cleared by its
next matching pass or by `work doctor --clear-suspect`."""
import subprocess
import sys

import pytest

from workcard import cli, doctor, suspect, verify
from workcard.board import worker_flags
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import Acceptance, TaskCard
from workcard.util import write_json
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl



def st(cmd, status):
    return {"cmd": cmd, "status": status}


def record(root, host, key, tree, *stages, run="r1"):
    rel, data = suspect.entry(host, key, f"{run}-{host}", "c0ffee", tree, list(stages), "build")
    write_json(root / rel, data)
    return rel


def test_two_cards_that_fail_here_and_pass_elsewhere_mark_the_host_and_one_does_not(tmp_path):
    root = tmp_path
    cmd5 = "dotnet test server --filter FullyQualifiedName~AuraTests"
    record(root, "LAP", "acme/app#5", "t1", st(cmd5, "passed"))
    rel = record(root, "WIN", "acme/app#5", "t1", st(cmd5, "failed"))
    assert suspect.judge(root, "t1", [rel])
    assert suspect.marked(root, "WIN") == {}                           # one card: a strike only (a flaky test?)
    assert len(suspect.marks(root)["win"]["dotnet"]["strikes"]) == 1
    assert not suspect.judge(root, "t1", [rel])                        # judged again: the same strike, nothing new
    cmd7 = "dotnet test server --filter FullyQualifiedName~BagTests"
    rel = record(root, "WIN", "acme/app#7", "t2", st(cmd7, "failed"))   # this order too: the failure first ...
    assert not suspect.judge(root, "t2", [rel])                        # ... no other host has run it yet
    rel = record(root, "LAP", "acme/app#7", "t2", st(cmd7, "passed"))
    assert suspect.judge(root, "t2", [rel])
    (cap,) = suspect.marked(root, "WIN")
    assert cap == "dotnet" and suspect.marked(root, "LAP") == {}
    assert "#5, #7 where LAP passed the same code" in suspect.describe(suspect.marked(root, "WIN")["dotnet"])


def verified(tmp_path, monkeypatch, cmd, rc, timed_out=False, report=None):
    """The stage the verifier itself records for `cmd` when its process ends with `rc` (None: stopped) and, with
    `report`, writes that test report."""
    def process(*args, **kwargs):
        if report is not None:
            (tmp_path / "report.xml").write_text(report)
        return rc, "", "", timed_out
    monkeypatch.setattr(verify, "run_process", process)
    (stage,) = verify.run_stages([Acceptance(cmd=cmd, report="report.xml" if report else None)], tmp_path, {}, {})
    return stage


def test_a_flaky_pass_a_timeout_a_stop_or_the_same_host_never_count_against_a_machine(tmp_path, monkeypatch):
    root = tmp_path / "control"
    for n, tree in ((1, "a"), (2, "b"), (3, "c")):
        cmd = f"dotnet test server --filter X{n}"
        late = verified(tmp_path, monkeypatch, cmd, rc=137, timed_out=True)
        assert late["status"] == "failed" and late["timed_out"] is True     # the verifier's own shape of a timeout
        assert suspect.entry("WIN", "k", "r", "c0ffee", tree, [late], "build") is None      # says nothing
        stopped = verified(tmp_path, monkeypatch, cmd, rc=None)
        assert stopped["status"] == "failed" and stopped["stopped"] is True
        assert suspect.entry("WIN", "k", "r", "c0ffee", tree, [stopped], "build") is None   # nor does a stopped check
        record(root, "WIN", f"acme/app#{n}", tree, st(cmd, "flaky"))        # passed on a rerun: a pass
        rel = record(root, "WIN", f"acme/app#{n}", tree, st(cmd, "failed"), run="r2")
        suspect.judge(root, tree, [rel])
    assert suspect.marks(root) == {}                                   # WIN against itself is no second opinion


def test_timeouts_on_two_cards_that_pass_elsewhere_do_not_mark_the_host(tmp_path, monkeypatch):
    """2026-11-28 (docs audit B10): a check that timed out has the status `failed`, so two slow checks marked a healthy
    machine suspect."""
    root = tmp_path / "control"
    for n, tree in ((5, "t5"), (7, "t7")):
        cmd = f"blender --background --python tools/export{n}.py"
        record(root, "LAP", f"acme/app#{n}", tree, verified(tmp_path, monkeypatch, cmd, rc=0))
        late = verified(tmp_path, monkeypatch, cmd, rc=137, timed_out=True)
        assert suspect.entry("WIN", f"acme/app#{n}", "r-WIN", "c0ffee", tree, [late], "build") is None
    assert suspect.marks(root) == {} and suspect.marked(root, "WIN") == {}


JUNIT_SKIP = ('<testsuite tests="2" failures="0" skipped="1"><testcase name="ok"/><testcase name="skip"><skipped/>'
              '</testcase></testsuite>')
JUNIT_FAIL = ('<testsuite tests="3" failures="1" errors="0" skipped="1"><testcase name="ok"/><testcase name="bad">'
              '<failure/></testcase><testcase name="skip"><skipped/></testcase></testsuite>')


def test_a_check_whose_report_lists_skipped_tests_is_recorded_and_one_the_merge_queue_skipped_is_not(tmp_path, monkeypatch):
    """2026-11-28 (docs audit B11): a real stage's `skipped` is the report's count of skipped tests, and a truthy count
    used to drop the check from the record, so neither its pass nor its failure was evidence."""
    cmd = "dotnet test server --filter FullyQualifiedName~AuraTests"
    passed = verified(tmp_path, monkeypatch, cmd, rc=0, report=JUNIT_SKIP)
    assert passed["status"] == "passed" and passed["skipped"] == 1
    _, data = suspect.entry("LAP", "acme/app#5", "r1", "c0ffee", "t1", [passed], "build")
    assert data["results"] == [{"cmd": cmd, "ok": True, "cap": "dotnet"}]
    failed = verified(tmp_path, monkeypatch, cmd, rc=1, report=JUNIT_FAIL)
    assert failed["status"] == "failed" and failed["skipped"] == 1 and not failed["timed_out"]
    _, data = suspect.entry("WIN", "acme/app#5", "r2", "c0ffee", "t1", [failed], "build")
    assert data["results"] == [{"cmd": cmd, "ok": False, "cap": "dotnet"}]
    # what the merge queue records for a check it did not run (mergeq._check): no evidence either way
    unrun = {"cmd": cmd, "status": "skipped", "note": "skipped (passed on candidate c0ffee)", "exit_code": None,
             "duration_s": None, "tail": "", "heavy": True}
    assert suspect.entry("WIN", "acme/app#5", "r3", "c0ffee", "t1", [unrun], "merge") is None


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="WIN", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    w = Worker(cfg, queue=q, control=ctl, log=lambda m: None)
    w.caps = [*w.caps, "dotnet", "python"]
    return cfg, q, ctl, w


DOTNET = TaskCard(goal="fix the aura stacking", acceptance=["dotnet test server --filter AuraTests"],
                  scope={"paths": ["server/Aura.cs"]})
PYTHON = TaskCard(goal="fix the planner rule", acceptance=["python -m pytest tests/test_x.py"],
                  scope={"paths": ["tools/x.py"]})


def mark_win(root):
    for n, tree in ((5, "t5"), (7, "t7")):
        cmd = f"dotnet test server --filter T{n}"
        record(root, "LAP", f"acme/app#{n}", tree, st(cmd, "passed"))
        suspect.judge(root, tree, [record(root, "WIN", f"acme/app#{n}", tree, st(cmd, "failed"))])


def heartbeat_info(w):
    seen = {}
    w.control.heartbeat = lambda runs, info: seen.update(info) or set()
    w._last_hb_write -= 61
    w._last_hb_state = None
    w.heartbeat()
    return seen


def test_the_mark_stops_matching_only_cards_that_need_that_capability(world):
    cfg, q, ctl, w = world
    assert w.match(DOTNET, {}, {}) == ("fake", "agent")
    mark_win(ctl.root)
    assert w.match(DOTNET, {}, {}) is None
    assert w._match_reason.startswith("This machine is suspect for dotnet:")
    assert "work doctor --clear-suspect WIN:dotnet" in w._match_reason
    assert w.match(PYTHON, {}, {}) == ("fake", "agent")              # other capabilities run here as before
    by_caps = TaskCard(goal="port the aura tool", acceptance=["true"], requires={"caps": ["dotnet"]})
    assert w.match(by_caps, {}, {}) is None                           # a card that names the capability too
    info = heartbeat_info(w)
    assert list(info["suspect"]) == ["dotnet"]
    assert "SUSPECT for dotnet (work doctor)" in worker_flags(info)
    (c,) = [c for c in doctor.suspect_checks(cfg) if c.name == "suspect WIN"]
    assert c.status == doctor.WARN and "--clear-suspect WIN:dotnet" in c.fix


def test_a_later_pass_on_the_host_clears_the_mark_and_old_failures_stay_forgiven(world):
    cfg, q, ctl, w = world
    mark_win(ctl.root)
    other = record(ctl.root, "WIN", "acme/app#9", "t9", st("python -m pytest", "passed"))
    assert not suspect.judge(ctl.root, "t9", [other])                 # a pass of another capability clears nothing
    assert suspect.marked(ctl.root, "WIN")
    rel = record(ctl.root, "WIN", "acme/app#9", "t9", st("dotnet test server --filter Other", "passed"), run="r3")
    assert suspect.judge(ctl.root, "t9", [rel])
    assert suspect.marked(ctl.root, "WIN") == {}
    assert w.match(DOTNET, {}, {}) == ("fake", "agent")
    rel = record(ctl.root, "LAP", "acme/app#5", "t5", st("dotnet test server --filter T5", "passed"), run="r4")
    assert not suspect.judge(ctl.root, "t5", [rel])                   # the cleared failures are not counted again


def test_the_worker_judges_its_records_after_the_submit_and_a_person_can_clear(world, monkeypatch, capsys):
    cfg, q, ctl, w = world
    lines = []
    w._log = lines.append
    for n in (5, 7):                                                  # LAP passed both; WIN's run submits its failures
        cmd = f"dotnet test server --filter T{n}"
        record(ctl.root, "LAP", f"acme/app#{n}", f"t{n}", st(cmd, "passed"))
        rel, data = suspect.entry("WIN", f"acme/app#{n}", f"run{n}", "c0ffee", f"t{n}", [st(cmd, "failed")], "build")
        write_json(ctl.root / rel, data)                              # what control.submit writes from r.extra
        w._judge_hosts([rel])
    assert suspect.marked(ctl.root, "WIN")
    assert any("host win is now suspect for dotnet" in l for l in lines)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setenv("FOREMAN_USER", "alice")
    cli.main(["doctor", "--clear-suspect", "WIN:dotnet"])
    assert "WIN: cleared dotnet" in capsys.readouterr().out
    assert suspect.marked(ctl.root, "WIN") == {}
    assert "cleared by alice" in suspect.marks(ctl.root)["win"]["dotnet"]["cleared"]


def test_the_merge_queue_records_a_failure_on_the_merged_tree(world, tmp_path):
    cfg, q, ctl, w = world
    repo = tmp_path / "clone"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, capture_output=True, text=True).stdout.strip()
    w._note_checks(repo, "HEAD", "acme/app#5", [st("dotnet test server --filter T5", "passed")], "merge")
    assert not (ctl.root / suspect.DIR / tree).exists()               # a pass nobody disputes costs no commit
    w._note_checks(repo, "HEAD", "acme/app#5", [st("dotnet test server --filter T5", "failed")], "merge")
    (f,) = (ctl.root / suspect.DIR / tree).glob("*.json")
    assert f.name.startswith("win-merge-")
    from workcard.worker import Running
    r = Running("acme/app#6", "run-6", "fake", "agent", "acme/app", [], True)
    w._evidence(r, repo, "HEAD", "acme/app#6", [st("dotnet build server", "passed"), st("x", "unrun")], "build")
    (rel,) = r.extra                                                  # joins the run's own submit: no commit of its own
    assert rel == f"{suspect.DIR}/{tree}/win-run-6.json"
    assert r.extra[rel]["results"] == [{"cmd": "dotnet build server", "ok": True, "cap": "dotnet"}]

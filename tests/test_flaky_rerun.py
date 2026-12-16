"""Card #762 (2026-11-08): `dotnet test server` passed for the agent (1169/1169) and failed for the verifier after
531 s with only warnings in the output; the director's local run passed. One timing-sensitive test had failed once.
The card sat blocked for 30 minutes of retries. Now the verifier names the failing tests, reruns them once, records a
pass after the rerun as `flaky`, and keeps a ledger of flaky tests for the director."""
import sys
from pathlib import Path


from workcard import board, doctor, risk, verify, why
from workcard.config import Config
from workcard.control import ControlRepo, read_flakes, record_flakes, top_flakes
from workcard.taskspec import Acceptance

PY = sys.executable.replace("\\", "/")

DOTNET_OUTPUT = """Determining projects to restore...
warning CS0168: The variable 'e' is declared but never used
  Failed GlassStepsEntryTests.FiveRealClientsEnterOneProductionRun_WithReconnectAndCrashRetry [31 s]
  Error Message:
   Assert.Equal() Failure: expected 5, got 4
  Stack Trace:
     at GlassStepsEntryTests.FiveRealClientsEnterOneProductionRun_WithReconnectAndCrashRetry()
  Passed GlassStepsEntryTests.OneClientEnters [1 s]
warning CS8600: Converting null literal

Failed!  - Failed:     1, Passed:  1168, Skipped:     0, Total:  1169, Duration: 8 m 51 s
"""
PYTEST_OUTPUT = """tests/test_a.py::test_slow FAILED
=========================== short test summary info ===========================
FAILED tests/test_a.py::test_slow - TimeoutError
FAILED tests/test_b.py::test_param[a b] - assert 1 == 2
ERROR tests/test_c.py::test_setup
1 failed, 3 passed in 2.00s
"""
NODE_OUTPUT = """✖ adds two numbers (1.2ms)
✔ subtracts (0.4ms)
not ok 3 - divides by zero
✖ failing tests:
ℹ tests 3
ℹ fail 2
"""


def wt(tmp_path: Path) -> Path:
    """The worktree a check runs in. Scripts and state files live beside it, not in it: anything the first attempt
    leaves in the worktree is a reason not to rerun (re-check of #56)."""
    d = tmp_path / "wt"
    d.mkdir(exist_ok=True)
    return d


def script(tmp_path: Path, name: str, body: str) -> str:
    """A fake check as a script file (cmd.exe cannot pass newlines through `python -c`)."""
    path = tmp_path / f"{name}.py"
    path.write_text(body, encoding="utf-8")
    return f'"{PY}" "{path.as_posix()}"'


def flaky_once(tmp_path: Path, name: str = "Ns.GlassSteps.Entry", marker: str = "ran-once", inside: bool = False) -> str:
    """A check that fails naming `name` the first time it runs and passes from then on (a state file remembers;
    with `inside` the state file is written in the worktree, like a test that writes its own golden file)."""
    state = ((wt(tmp_path) if inside else tmp_path) / marker).as_posix()
    return script(tmp_path, "flaky_once", f"""import os, sys
p = {state!r}
if os.path.exists(p):
    print('Passed!  - Failed: 0, Passed: 1, Total: 1'); sys.exit(0)
open(p, 'w').close()
print('  Failed {name} [12 s]'); print('  Error Message:'); sys.exit(1)
""")


def counting(tmp_path: Path, name: str = "Ns.Always.Fails", marker: str = "count", rc: int = 1, text: str | None = None) -> str:
    """A check that always exits `rc` and counts how often it ran in a state file."""
    state = (tmp_path / marker).as_posix()
    line = text if text is not None else f"  Failed {name} [1 ms]"
    return script(tmp_path, f"counting_{marker}", f"""n = 0
try:
    n = int(open({state!r}).read())
except Exception:
    pass
open({state!r}, 'w').write(str(n + 1))
print({line!r}); raise SystemExit({rc})
""")


def runs(tmp_path: Path, marker: str = "count") -> int:
    return int((tmp_path / marker).read_text() or 0)


# -- 1. the failing test names come out of the runner's output --------------------------------------------------
def test_failing_tests_are_read_from_runner_output():
    assert verify.failing_tests(DOTNET_OUTPUT) == ["GlassStepsEntryTests.FiveRealClientsEnterOneProductionRun_WithReconnectAndCrashRetry"]
    assert verify.failing_tests(PYTEST_OUTPUT) == ["tests/test_a.py::test_slow", "tests/test_b.py::test_param[a b]",
                                                   "tests/test_c.py::test_setup"]          # parametrized ids whole
    assert verify.failing_tests(NODE_OUTPUT) == ["adds two numbers", "divides by zero"]
    assert verify.failing_tests("Build succeeded.\n    0 Error(s)\n") == []
    assert verify.failing_tests("warning CS0168: unused\n  Passed Ns.Ok [1 ms]\nFailed!  - Failed: 1") == []


# -- reviews of #56 (2026-11-09): the rerun is the whole command; every name form ---------------------------------
def test_an_early_stop_reruns_the_whole_command_end_to_end(tmp_path, monkeypatch):
    calls = []

    def process(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            return 1, ("FAILED tests/t.py::test_first - boom\n!!!!!!!!!!!! stopping after 1 failures !!!!!!!!!!!!\n"
                       "1 failed in 1s"), "", False
        return 0, "4 passed in 2s", "", False
    monkeypatch.setattr(verify, "run_process", process)
    (st,) = verify.run_stages([Acceptance(cmd="python -m pytest -q")], tmp_path, {}, {}, rerun_failed=1)
    assert calls == ["python -m pytest -q", "python -m pytest -q"]          # whole command, not the one id
    assert st["status"] == "flaky" and st["flaky"] == ["tests/t.py::test_first"] and "reran the whole command" in st["tail"]
    calls.clear()
    (st,) = verify.run_stages([Acceptance(cmd="python -m pytest -q -x")], tmp_path, {}, {}, rerun_failed=1)
    assert calls == ["python -m pytest -q -x", "python -m pytest -q -x"]


def pytest_cmd() -> str:
    return f'"{PY}" -m pytest -q -p no:cacheprovider'


def pytest_env() -> dict:
    import os
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}


def test_a_failure_that_passes_alone_is_not_flaky_real_pytest(tmp_path):
    """Re-check of #56 (a): test_b fails only after test_a leaked state. A rerun narrowed to test_b passes; the whole
    command fails again, which is the truth."""
    (wt(tmp_path) / "tests").mkdir()
    (wt(tmp_path) / "tests" / "test_order.py").write_text(
        "STATE = {}\n\ndef test_a():\n    STATE['leak'] = True\n\ndef test_b():\n    assert not STATE.get('leak')\n")
    (st,) = verify.run_stages([Acceptance(cmd=pytest_cmd(), timeout_s=120)], wt(tmp_path), pytest_env(), {}, rerun_failed=1)
    assert st["failures"] == ["tests/test_order.py::test_b"] and st["failures_source"] == "output"
    assert st["status"] == "failed" and st["reruns"] == 1 and st["rerun_cmd"] == pytest_cmd()
    assert st["rerun_failures"] == ["tests/test_order.py::test_b"] and "failed too" in st["tail"]


def test_a_module_that_never_collects_is_not_flaky_real_pytest(tmp_path):
    """Re-check of #56 (b): under --continue-on-collection-errors the broken module prints `ERROR tests/test_broken.py`
    (no `::`, so it is never a named test) next to a test that fails once. A rerun of only the named test passes;
    the whole command still cannot collect the module and fails."""
    (wt(tmp_path) / "tests").mkdir()
    (wt(tmp_path) / "tests" / "test_broken.py").write_text("import module_that_does_not_exist_xyz\n")
    marker = (tmp_path / "once").as_posix()
    (wt(tmp_path) / "tests" / "test_once.py").write_text(
        f"import os\n\ndef test_once():\n    p = {marker!r}\n    first = not os.path.exists(p)\n"
        "    open(p, 'w').close()\n    assert not first\n")
    cmd = pytest_cmd() + " --continue-on-collection-errors"
    (st,) = verify.run_stages([Acceptance(cmd=cmd, timeout_s=120)], wt(tmp_path), pytest_env(), {}, rerun_failed=1)
    assert st["failures"] == ["tests/test_once.py::test_once"]
    assert st["status"] == "failed" and st["reruns"] == 1 and st["rerun_cmd"] == cmd
    assert "ERROR tests/test_broken.py" in st["tail"]


def test_a_test_that_writes_its_own_golden_file_is_not_flaky_real_pytest(tmp_path):
    """Re-check of #56 (round 3), the reviewer's probe: a test that writes its expected file when it fails
    (pytest-regressions style) passes on a rerun in the same worktree and fails on every clean checkout. The first
    attempt left `tests/golden.txt` behind, so there is no rerun; the file stays for worktree_state to see."""
    from tests.conftest import git
    d = wt(tmp_path)
    git("init", "-q", str(d))
    (d / "tests").mkdir()
    (d / "tests" / "test_g.py").write_text(
        "from pathlib import Path\n\ndef test_output_matches_golden():\n    g = Path(__file__).parent / 'golden.txt'\n"
        "    out = 'computed'\n    if not g.exists():\n        g.write_text(out)\n"
        "        raise AssertionError('golden file missing; created it, rerun to pass')\n    assert g.read_text() == out\n")
    git("add", "-A", cwd=d)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x", cwd=d)
    (st,) = verify.run_stages([Acceptance(cmd=pytest_cmd(), timeout_s=120)], d, pytest_env(), {}, rerun_failed=1)
    assert st["status"] == "failed" and st["reruns"] == 0 and st["flaky"] is None
    assert st["failures"] == ["tests/test_g.py::test_output_matches_golden"]
    assert st["changed_files"] == ["tests/golden.txt"]
    assert "not rerun: the first attempt changed files: tests/golden.txt" in st["tail"]
    assert "?? tests/golden.txt" in git("status", "--porcelain", cwd=d).stdout
    ok, why = verify.worktree_state(lambda cwd, *a: git(*a, cwd=cwd), d, git("rev-parse", "HEAD", cwd=d).stdout.strip())
    assert not ok and "golden.txt" in why                           # and the evidence would be invalid anyway


def test_a_golden_file_in_an_ignored_folder_is_not_flaky_real_pytest(tmp_path):
    """Final review of #56: the golden file written into a .gitignore'd folder (build/) was invisible to the snapshot,
    so the rerun passed and the merge queue's clean clone passed it the same way. The ignored files the first attempt
    created are removed before the rerun, so the rerun sees what a clean checkout has and fails again."""
    from tests.conftest import git
    d = wt(tmp_path)
    git("init", "-q", str(d))
    (d / "tests").mkdir()
    (d / ".gitignore").write_text("build/\n")
    (d / "tests" / "test_g.py").write_text(
        "from pathlib import Path\n\ndef test_output_matches_golden():\n"
        "    g = Path(__file__).parent.parent / 'build' / 'golden.txt'\n    out = 'computed'\n    if not g.exists():\n"
        "        g.parent.mkdir(exist_ok=True)\n        g.write_text(out)\n"
        "        raise AssertionError('golden file missing; created it')\n    assert g.read_text() == out\n")
    git("add", "-A", cwd=d)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x", cwd=d)
    (st,) = verify.run_stages([Acceptance(cmd=pytest_cmd(), timeout_s=120)], d, pytest_env(), {}, rerun_failed=1)
    assert st["status"] == "failed" and st["flaky"] is None and st["reruns"] == 0
    assert "not rerun: the first attempt created ignored files: build/golden.txt" in st["tail"]
    assert (d / "build" / "golden.txt").exists()                      # nothing is deleted


def test_ignored_files_from_before_the_first_attempt_do_not_count_and_nothing_is_deleted(tmp_path):
    from tests.conftest import git
    d = wt(tmp_path)
    git("init", "-q", str(d))
    (d / ".gitignore").write_text("obj/\n")
    (d / "obj").mkdir()
    (d / "obj" / "old.cache").write_text("from an earlier build")
    before = verify.ignored_files(d)
    (d / "obj" / "old.cache").write_text("rewritten by this attempt")
    assert verify.new_ignored(d, before) == []
    (d / "obj" / "new.cache").write_text("from this attempt")
    assert verify.new_ignored(d, before) == ["obj/new.cache"]
    assert (d / "obj" / "new.cache").exists() and (d / "obj" / "old.cache").exists()


def test_a_state_file_left_in_the_worktree_stops_the_rerun_without_git(tmp_path):
    """The same rule outside a git repository (a filesystem snapshot): the fails-once check that writes its marker
    inside the worktree is not rerun; written beside the worktree, it is flaky as before."""
    (st,) = verify.run_stages([Acceptance(cmd=flaky_once(tmp_path, inside=True))], wt(tmp_path), None, {}, rerun_failed=1)
    assert st["status"] == "failed" and st["reruns"] == 0 and st["changed_files"] == ["ran-once"]
    assert "the first attempt changed files: ran-once" in st["tail"]
    (st, later) = verify.run_stages([Acceptance(cmd=flaky_once(tmp_path, marker="beside")), Acceptance(cmd=f'"{PY}" -c "print(1)"')],
                                    wt(tmp_path), None, {}, rerun_failed=1)
    assert st["status"] == "flaky" and st["reruns"] == 1 and later["status"] == "passed"


def test_a_declared_report_is_not_a_change(tmp_path, monkeypatch):
    calls = []

    def process(cmd, **kw):
        calls.append(cmd)
        (wt(tmp_path) / "r.trx").write_text(TRX_FAIL if len(calls) == 1 else TRX_OK)
        return (1, DOTNET_OUTPUT, "", False) if len(calls) == 1 else (0, "Passed!", "", False)
    monkeypatch.setattr(verify, "run_process", process)
    (st,) = verify.run_stages([Acceptance(cmd="dotnet test server", report="r.trx")], wt(tmp_path), {}, {}, rerun_failed=1)
    assert len(calls) == 2 and st["status"] == "flaky"


def test_cache_narrowing_pytest_flags_are_never_rerun(tmp_path, monkeypatch):
    calls = []

    def process(cmd, **kw):
        calls.append(cmd)
        return (1, "FAILED tests/t.py::test_x - boom", "", False) if len(calls) == 1 else (0, "1 passed", "", False)
    monkeypatch.setattr(verify, "run_process", process)
    for flag in ("--lf", "--ff", "--sw", "--last-failed", "--failed-first", "--stepwise", "--stepwise-skip", "--lfnf=all"):
        calls.clear()
        (st,) = verify.run_stages([Acceptance(cmd=f"python -m pytest -q {flag}")], wt(tmp_path), {}, {}, rerun_failed=1)
        assert calls == [f"python -m pytest -q {flag}"] and st["status"] == "failed" and st["reruns"] == 0, flag
        assert f"not rerun: `{flag}` makes the second run a narrower selection" in st["tail"]
    calls.clear()
    (st,) = verify.run_stages([Acceptance(cmd="python -m pytest -q --lfnf-like-name")], wt(tmp_path), {}, {}, rerun_failed=1)
    assert len(calls) == 2 and st["status"] == "flaky"             # only the exact flags


def test_a_flaky_stage_never_defines_a_baseline():
    stage = {"cmd": "dotnet test server", "status": "flaky", "failures": [], "failures_source": "report",
             "flaky": ["GlassStepsEntryTests.Five"], "report_valid": True, "timed_out": False, "stopped": None}
    assert verify.baseline_records("acme/app", [stage], "sha", {}) == {}
    assert verify.baseline_records("acme/app", [{**stage, "status": "passed", "flaky": None}], "sha", {}) != {}


def test_every_dotnet_duration_form_names_the_test():
    out = ("  Failed A.Long [1 m 23 s]\n  Failed A.Longer [1 h 2 m]\n  Failed A.Quick [< 1 ms]\n"
           "  Failed A.Mid [2 m]\n  Failed A.Ms [12 ms]\n")
    assert verify.failing_tests(out) == ["A.Long", "A.Longer", "A.Quick", "A.Mid", "A.Ms"]
    assert verify.failing_tests("tests/t.py::TestX::test_y[1, 2] FAILED\nFAILED tests/t.py::test_z[a b] - assert x[0] == 1") == \
        ["tests/t.py::TestX::test_y[1, 2]", "tests/t.py::test_z[a b]"]


def test_the_rerun_gets_only_what_is_left_of_the_checks_timeout(tmp_path, monkeypatch):
    import time
    seen = []

    def process(cmd, **kw):
        seen.append(kw.get("timeout"))
        if len(seen) == 1:
            time.sleep(1.1)
            return 1, "  Failed A.B [1 ms]", "", False
        return 0, "Passed!", "", False
    monkeypatch.setattr(verify, "run_process", process)
    (st,) = verify.run_stages([Acceptance(cmd="dotnet test server", timeout_s=20)], tmp_path, {}, {}, rerun_failed=1)
    assert st["status"] == "flaky" and seen[0] == 20 and 5 <= seen[1] <= 19
    seen.clear()
    (st,) = verify.run_stages([Acceptance(cmd="dotnet test server", timeout_s=5)], tmp_path, {}, {}, rerun_failed=1)
    assert seen == [5] and st["status"] == "failed" and st["reruns"] == 0 and "not rerun: 3s of the check's 5s timeout left" in st["tail"]


def test_the_merge_queue_counts_flakes_too(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1")
    (cfg.control_dir / "tasks").mkdir(parents=True)
    ctl = LocalControl(cfg)
    ctl.add_flakes("acme/app", FLAKY, "acme/app#762", via="merge")
    ctl.add_flakes("acme/app", [], "acme/app#763", via="merge")
    t = ctl.flakes("acme/app")["acme/app"]["tests"]["GlassStepsEntryTests.Five"]
    assert t["count"] == 1 and t["cards"] == ["acme/app#762 merge"]


# -- 2. one failure, one rerun, and the check passes as flaky --------------------------------------------------
def test_a_check_that_fails_once_then_passes_is_flaky(tmp_path):
    ok = f'"{PY}" -c "print(1)"'
    cmd = flaky_once(tmp_path)
    (st, later) = verify.run_stages([Acceptance(cmd=cmd), Acceptance(cmd=ok)], wt(tmp_path), None, {}, rerun_failed=1)
    assert st["status"] == "flaky" and st["status"] in verify.GOOD
    assert st["flaky"] == ["Ns.GlassSteps.Entry"] and st["failures"] == []
    assert st["exit_code"] == 0 and st["first_exit_code"] == 1 and st["reruns"] == 1
    assert st["rerun_cmd"] == cmd                                   # python -c: no filter, the whole command again
    assert "passed after a rerun: flaky Ns.GlassSteps.Entry" in st["tail"] and "Failed Ns.GlassSteps.Entry" in st["tail"]
    assert later["status"] == "passed"                              # the stages after it still run
    ev = verify.evidence("c", "b", [st, later], {}, [], True)
    assert ev["stages"][0]["status"] == "flaky" and ev["stages"][0]["flaky"] == ["Ns.GlassSteps.Entry"]
    assert ev["stages"][0]["exit_code"] == 0 and ev["stages"][0]["first_exit_code"] == 1

    (tmp_path / "ran-once").unlink()                               # the same check with reruns disabled
    (st, later) = verify.run_stages([Acceptance(cmd=cmd), Acceptance(cmd=ok)], wt(tmp_path), None, {}, rerun_failed=0)
    assert st["status"] == "failed" and st["reruns"] == 0 and st["exit_code"] == 1
    assert st["failures"] == ["Ns.GlassSteps.Entry"] and st["failures_source"] == "output"
    assert later["status"] == "unrun"


def test_a_check_that_fails_twice_stays_failed_and_says_so(tmp_path):
    cmd = counting(tmp_path)
    (st,) = verify.run_stages([Acceptance(cmd=cmd)], wt(tmp_path), None, {}, rerun_failed=1)
    assert runs(tmp_path) == 2
    assert st["status"] == "failed" and st["reruns"] == 1 and st["flaky"] is None
    assert st["exit_code"] == 1 and st["rerun_exit_code"] == 1
    assert st["failures"] == ["Ns.Always.Fails"] and st["rerun_failures"] == ["Ns.Always.Fails"]
    assert "the rerun of the whole command failed too (exit 1)" in st["tail"]
    assert verify.baseline_records("acme/app", [st], "sha", {}) == {}   # names read from output define no baseline


def test_no_rerun_without_named_tests_a_timeout_or_an_empty_selection(tmp_path):
    (st,) = verify.run_stages([Acceptance(cmd=counting(tmp_path, text="the build broke"))], wt(tmp_path), None, {}, rerun_failed=1)
    assert runs(tmp_path) == 1 and st["status"] == "failed" and st["reruns"] == 0 and st["failures"] is None
    (st,) = verify.run_stages([Acceptance(cmd=counting(tmp_path, "x", "c2", rc=0, text="No test matches the given testcase filter"))],
                              wt(tmp_path), None, {}, rerun_failed=1)
    assert runs(tmp_path, "c2") == 1 and st["status"] == "failed" and st["reruns"] == 0
    slow = f'"{PY}" -c "import time; print(\'  Failed Ns.Slow [1 ms]\'); time.sleep(30)"'
    (st,) = verify.run_stages([Acceptance(cmd=slow, timeout_s=1)], tmp_path, None, {}, rerun_failed=1)
    assert st["status"] == "failed" and st["timed_out"] and st["reruns"] == 0


TRX_FAIL = ('<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>'
            '<UnitTestResult testName="GlassStepsEntryTests.Five" outcome="Failed"/>'
            '<UnitTestResult testName="GlassStepsEntryTests.One" outcome="Passed"/></Results></TestRun>')
TRX_OK = ('<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>'
          '<UnitTestResult testName="GlassStepsEntryTests.Five" outcome="Passed"/></Results></TestRun>')


def test_the_rerun_reads_the_report_again(tmp_path, monkeypatch):
    calls = []
    trx_fail, trx_ok = TRX_FAIL, TRX_OK

    def process(cmd, **kw):
        calls.append(cmd)
        (tmp_path / "r.trx").write_text(trx_fail if len(calls) == 1 else trx_ok)
        return (1, DOTNET_OUTPUT, "", False) if len(calls) == 1 else (0, "Passed!", "", False)
    monkeypatch.setattr(verify, "run_process", process)
    (st,) = verify.run_stages([Acceptance(cmd="dotnet test server", report="r.trx")], tmp_path, {}, {}, rerun_failed=1)
    assert calls == ["dotnet test server", "dotnet test server"]          # the whole command, exactly as written
    assert st["status"] == "flaky" and st["flaky"] == ["GlassStepsEntryTests.Five"] and st["failures_source"] == "report"
    assert st["rerun_cmd"] == "dotnet test server" and "reran the whole command" in st["tail"]

    calls.clear()                                     # a rerun that selects nothing proves nothing: still failed
    def no_match(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            (tmp_path / "r.trx").write_text(trx_fail)
            return 1, DOTNET_OUTPUT, "", False
        return 0, "No test matches the given testcase filter", "", False
    monkeypatch.setattr(verify, "run_process", no_match)
    (st,) = verify.run_stages([Acceptance(cmd="dotnet test server", report="r.trx")], tmp_path, {}, {}, rerun_failed=1)
    assert len(calls) == 2 and st["status"] == "failed" and st["failures"] == ["GlassStepsEntryTests.Five"]


# -- 3. the flake ledger, work status, work doctor, the desk and work why ------------------------------------------------
class LocalControl(ControlRepo):
    def refresh(self):
        pass

    def ensure(self):
        pass

    def transact(self, mutate, message, attempts=1):
        return mutate(self.root)


FLAKY = [{"cmd": "dotnet test server", "tests": ["GlassStepsEntryTests.Five"], "first_exit_code": 1,
          "rerun_cmd": 'dotnet test server --filter "FullyQualifiedName~GlassStepsEntryTests.Five"'}]


def test_a_flaky_pass_is_counted_in_the_control_repo_and_shown_to_the_director(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1")
    for d in ("claims", "locks", "tasks"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl = LocalControl(cfg)
    assert ctl.claim("acme/app#762", "r1", "claude", scope=["server/**"]) == 1
    assert ctl.submit("acme/app#762", "r1", 1, None, "verified", fields={"code_repo": "acme/app", "flaky": FLAKY})
    led = ctl.flakes("acme/app")["acme/app"]
    t = led["tests"]["GlassStepsEntryTests.Five"]
    assert t["count"] == 1 and t["cards"] == ["acme/app#762 g1"] and t["checks"] == ["dotnet test server"]
    assert ctl.task("acme/app#762")["flaky"] == FLAKY                   # work why reads it from the task record
    assert ctl.claim("acme/app#770", "r2", "claude", scope=["client/**"]) == 1
    assert ctl.submit("acme/app#770", "r2", 1, None, "verified", fields={"code_repo": "acme/app", "flaky": FLAKY})
    record_flakes(cfg.control_dir, "acme/app", [{"cmd": "pytest", "tests": ["tests/t.py::test_once"]}], "acme/app#771", 2)
    rows = top_flakes(read_flakes(cfg.control_dir))
    assert [(r["test"], r["count"]) for r in rows] == [("GlassStepsEntryTests.Five", 2), ("tests/t.py::test_once", 1)]
    assert rows[0]["cards"] == ["acme/app#762 g1", "acme/app#770 g1"]

    status = "\n".join(board.flake_lines(ctl))
    assert "FLAKY TESTS" in status and "  2x  GlassStepsEntryTests.Five" in status and "cards #762, #770" in status
    assert board.flake_lines(LocalControl(Config(home=tmp_path / "empty", host="x"))) == []

    (check,) = doctor.flake_checks(cfg)
    assert check.status == doctor.WARN and "GlassStepsEntryTests.Five (2x" in check.detail and "test_once" not in check.detail
    assert "fix card" in check.fix
    assert doctor.flake_checks(cfg, ledgers={}) == []

    rk = risk.assess([{"path": "server/a.cs", "status": "M", "added": 2, "deleted": 1, "binary": False}],
                     ["dotnet test server"], [{"status": "flaky", "flaky": ["GlassStepsEntryTests.Five"]}])
    assert rk["tier"] == "medium" and "passed after a rerun: flaky GlassStepsEntryTests.Five" in rk["reasons"]


def test_fm_why_shows_exit_codes_failing_tests_and_flaky_checks():
    rec = {"failures": [{"generation": 1, "failing": [{"cmd": "dotnet test server", "status": "failed", "exit_code": 1,
                                                        "reruns": 1, "failures": ["GlassStepsEntryTests.Five"]}]}]}
    (line,) = why.failure_lines(rec)
    assert line == "  · `dotnet test server` failed (exit code 1): failing tests GlassStepsEntryTests.Five; failed again on 1 rerun(s)"
    assert why.failure_lines({"failures": [{"failing": [{"cmd": "make", "status": "failed"}]}]}) == ["  · `make` failed"]
    assert why.flaky_lines({"flaky": FLAKY}) == ["  · `dotnet test server` passed after a rerun: flaky GlassStepsEntryTests.Five"]
    assert why.flaky_lines({}) == [] and why.failure_lines({}) == []


def test_the_run_report_names_the_flaky_tests_and_the_exit_code(tmp_path):
    from tests.test_safety import offline_worker
    from workcard.worker import flaky_checks
    w, _ = offline_worker(tmp_path)
    stage = {"cmd": "dotnet test server", "status": "flaky", "exit_code": 0, "first_exit_code": 1, "duration_s": 531.0,
             "flaky": ["GlassStepsEntryTests.Five"], "failures": [], "skipped": None, "tail": "x"}
    assert flaky_checks([stage])[0]["tests"] == ["GlassStepsEntryTests.Five"]
    result = {"run_id": "r1", "generation": 1, "state": "verified", "host": "lap1", "vendor": "claude", "size": "S",
              "tested_sha": "a" * 40, "base_sha": "b" * 40, "agent_summary": "", "stages": [stage], "evidence_valid": True,
              "usage": {"tokens": 1}, "budget": {}, "backstop": False, "artifacts": [], "code_repo": "acme/app"}
    issue = type("I", (), {"key": "acme/app#762", "number": 762, "repo": "acme/app", "title": "t"})()
    text = w._report(issue, None, result, False)
    assert "| `dotnet test server` | passed after a rerun (flaky: `GlassStepsEntryTests.Five`) | 531.0 s |" in text
    assert "passed after a rerun: flaky `GlassStepsEntryTests.Five` (first run exit 1)" in text
    failed = {**stage, "status": "failed", "exit_code": 1, "reruns": 1, "flaky": None, "failures": ["GlassStepsEntryTests.Five"]}
    text = w._report(issue, None, {**result, "state": "blocked", "stages": [failed]}, False)
    assert "Failing tests: `GlassStepsEntryTests.Five` (exit code 1; failed again on the rerun)" in text


def test_the_team_setting_defaults_to_one_rerun_and_zero_disables(tmp_path):
    from tests.test_safety import offline_worker
    w, _ = offline_worker(tmp_path)
    assert w.rerun_failed == 1
    w.cfg.defaults = {**w.cfg.defaults, "rerun_failed": 0}
    assert w.rerun_failed == 0
    w.cfg.defaults["rerun_failed"] = "2"
    assert w.rerun_failed == 2
    w.cfg.defaults["rerun_failed"] = "many"
    assert w.rerun_failed == 1


def test_the_merge_queue_never_skips_a_heavy_check_that_passed_only_as_flaky(tmp_path):
    import json
    from types import SimpleNamespace
    from workcard import mergeq
    import workcard.state as st
    root = tmp_path / "control"
    run = root / "runs" / st.key_path("acme/app#1") / "r1"
    run.mkdir(parents=True)
    (run / "result.json").write_text(json.dumps({"tested_sha": "a" * 40, "evidence_valid": True, "stages": [
        {"cmd": "dotnet test server", "status": "flaky"}, {"cmd": "unity build", "status": "passed"}]}))
    q = mergeq.MergeQueue.__new__(mergeq.MergeQueue)
    q.cfg, q.control = SimpleNamespace(merge={"queue": True}), SimpleNamespace(root=root)
    rec = {"key": "acme/app#1", "accepted": {"sha": "a" * 40}, "verified": {"sha": "a" * 40, "run_id": "r1"}}
    trusted = q._trusted_heavy(rec)
    assert "unity build" in trusted and "dotnet test server" not in trusted

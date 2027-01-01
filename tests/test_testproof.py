"""Do a card's new tests fail without its change? (testproof.py)

The agent that writes the code writes its tests, and a test that passes whatever the code does verifies anything. With
`[defaults] prove_tests` the worker runs a verified commit's tests once more against the code as it was before."""
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from workcard import approval, risk, studio, testproof
from workcard.queue import FileQueue
from workcard.taskspec import Acceptance, TaskCard, render_body
from workcard.util import read_json
from workcard.why import proof_lines
from workcard.worker import Worker
from workcard.worker.common import Running
from tests.conftest import git
from tests.test_safety import offline_worker

PY = sys.executable.replace("\\", "/")


def card(**kw):
    kw.setdefault("acceptance", ["pytest tests"])
    return TaskCard(goal="the cart adds the delivery fee", **kw)


# -- the settings ------------------------------------------------------------------------------------------------------
def test_off_unless_the_team_or_the_card_asks():
    on, off = NS(defaults={"prove_tests": True}), NS(defaults={})
    assert not testproof.enabled(off, card()) and testproof.enabled(on, card())
    assert testproof.enabled(off, card(prove_tests=True)) and not testproof.enabled(on, card(prove_tests=False))
    assert not testproof.enabled(on, card(integrates=[1])) and not testproof.enabled(on, card(baseline=True))
    assert not testproof.enabled(NS(defaults={"prove_tests": "no"}), card())


def test_a_bad_setting_is_refused():
    assert testproof.problems({"prove_tests": True, "test_files": ["qa/**"]}) == [] and testproof.problems(None) == []
    assert "must be true or false" in studio.problems({"defaults": {"prove_tests": "yes"}})[0]
    assert "must be a list of globs" in testproof.problems({"test_files": "tests/**"})[0]
    assert "whole repository" in testproof.problems({"test_files": ["**"]})[0]
    assert testproof.globs(NS(defaults={"test_files": ["**"]})) == testproof.TEST_FILES


@pytest.mark.parametrize("path, is_test", [
    ("tests/test_cart.py", True), ("server/tests/Game.Tests/Golden/a.json", True), ("src/cart.test.ts", True),
    ("web/__tests__/cart.tsx", True), ("pkg/cart_test.go", True), ("src/test/java/CartTest.java", True),
    ("server/Game.Quests.Tests/LanternTests.cs", True), ("Assets/Tests/Editor/HudTests.cs", True), ("spec/cart_spec.rb", True),
    ("src/cart.py", False), ("src/latest/contest.py", False), ("docs/testing.md", False), ("api/spec/openapi.yml", False)])
def test_which_files_are_tests(path, is_test):
    tests, code = testproof.split({path: "M"}, testproof.globs(NS(defaults={})))
    assert (tests, code) == (([path], []) if is_test else ([], [path]))


def test_a_deleted_test_proves_nothing_and_is_not_put_back():
    assert testproof.split({"tests/test_a.py": "D", "src/a.py": "A"}, testproof.TEST_FILES) == ([], ["src/a.py"])


def test_a_conftest_stays_with_the_tests_and_is_not_called_one():
    changed = {"conftest.py": "A", "tests/conftest.py": "M", "tests/test_a.py": "A", "src/a.py": "M"}
    assert testproof.split(changed, testproof.TEST_FILES) == (["tests/test_a.py"], ["src/a.py"])


@pytest.mark.parametrize("cmd, picked", [
    ("python -m pytest tests/quests -q", True), ("dotnet test server --filter Quests", True), ("pnpm --filter @app/web test cart", True),
    ("cd server && go test ./...", True), ("node --test", True), ("make test", True), ("npx vitest run", True),
    ("git ls-files --error-unmatch tests/test_a.py", False), ("test -f tests/test_a.py", False), ("ruff check tests", False),
    ("python -m mypy tests", False), ("git diff --check", False), ("pnpm check", False)])
def test_only_checks_that_run_tests_are_run_again(cmd, picked):
    runs = Acceptance(cmd="pytest known")
    got = testproof.worth_running([Acceptance(cmd=cmd), runs])
    assert [a.cmd for a in got] == ([cmd] if picked else []) + ["pytest known"]


def test_a_projects_own_script_stands_in_when_no_runner_is_recognised_and_unity_never_runs():
    own = [Acceptance(cmd="pnpm check"), Acceptance(cmd="git diff --check"), Acceptance(cmd="ls tests")]
    assert [a.cmd for a in testproof.worth_running(own)] == ["pnpm check"]
    assert testproof.worth_running([Acceptance(cmd="build.ps1 unity-tests", unity=True)]) == []


def test_the_second_run_gets_three_times_what_the_first_took_within_the_checks_own_limit():
    a = Acceptance(cmd="pytest", timeout_s=900)
    assert [testproof.timeout_for(a, s) for s in (None, 5, 100, 800)] == [60, 60, 300, 900]


# -- judging the second run ----------------------------------------------------------------------------------------------
def stage(status="passed", cmd="pytest", **kw):
    return {"cmd": cmd, "status": status, **kw}


def test_judge():
    assert testproof.judge([stage(), stage("no_new_failures")])["status"] == "passes"
    named = testproof.judge([stage(), stage("failed", failures=["t::a"])])
    assert (named["status"], named["tests"], named["reason"]) == ("fails", ["t::a"], "")
    assert "may simply not build" in testproof.judge([stage("failed", failures=None)])["reason"]
    assert testproof.judge([stage("failed", failures=["old", "new"], new_failures=["new"])])["tests"] == ["new"]
    for unclear in (stage("failed", timed_out=True), stage("failed", no_tests=True), stage("failed", stopped=True)):
        assert testproof.judge([stage(), unclear])["status"] == "unclear"
        assert testproof.judge([unclear, stage("failed", failures=["t::a"])])["status"] == "fails"     # a later check proves it


def test_the_new_tests_that_pass_on_the_old_code_are_named_from_the_report(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text('<testsuite tests="6"><testcase classname="t" name="test_old"/><testcase classname="t" name="test_new[1]"/>'
                      '<testcase classname="t" name="test_new[2]"/><testcase classname="t" name="test_proof"><failure/></testcase>'
                      '<testcase name="adds 1.5 kr (rounded)"/><testcase name="test_skip"><skipped/></testcase></testsuite>')
    names = testproof.passed_names(report)
    assert names == ["test_old", "test_new", "adds 1.5 kr (rounded)"]
    assert testproof.newly_written(names, "def test_new(x):\n    test_older = 1\nit('adds 1.5 kr (rounded)', () =>") \
        == ["test_new", "adds 1.5 kr (rounded)"]
    report.write_text('<test-run><test-case name="Adds(1)" fullname="N.C.Adds(1)" result="Passed"/></test-run>')
    assert testproof.passed_names(report) == ["Adds"]
    report.write_text('<TestRun xmlns="http://x"><Results><UnitTestResult testName="N.C.Adds(x: 1.5)" outcome="Passed"/></Results></TestRun>')
    assert testproof.passed_names(report) == ["Adds"]
    assert testproof.passed_names(tmp_path / "missing.xml") == []


# -- who is told ---------------------------------------------------------------------------------------------------------
PASSES = {"status": "passes", "cmd": "", "tests": [], "reason": "", "files": ["tests/test_cart.py"]}
FAILS = {"status": "fails", "cmd": "pytest", "tests": ["t::a"], "reason": "", "files": ["tests/test_cart.py"]}


def assess(proof):
    changed = [{"path": "src/a.py", "status": "M", "added": 3, "deleted": 0, "binary": False}]
    return risk.assess(changed, ["pytest"], [stage()], proof=proof)


def test_only_tests_that_pass_without_the_change_raise_the_risk():
    got = assess(PASSES)
    assert got["tier"] == "medium" and "pass without the change: tests/test_cart.py" in got["reasons"][0] and not got["director_only"]
    assert all(assess(p)["tier"] == "low" for p in (None, FAILS, {**PASSES, "status": "unclear"}, {**PASSES, "status": "skipped"}))


def test_reviewers_and_work_why_read_the_result():
    text = testproof.reviewer_text({"test_proof": PASSES})
    assert "Give `defect`" in text and "`tests/test_cart.py` pass without the change" in text
    assert "some test notices the change" in testproof.reviewer_text({"test_proof": FAILS})
    unnamed = {**FAILS, "tests": [], "reason": "no failing test was named"}
    assert "This proves little" in testproof.reviewer_text({"test_proof": unnamed})
    assert testproof.reviewer_text({}) == "" and testproof.reviewer_text({"test_proof": {**PASSES, "status": "skipped"}}) == ""
    assert "`test_b`" in testproof.line({**FAILS, "already_pass": ["test_b"]})
    assert proof_lines({}) == [] and "without the change `pytest` fails: `t::a`" in proof_lines({"test_proof": FAILS})[0]


# -- the second run (real git, real pytest) --------------------------------------------------------------------------------
OLD, NEW = "def total(a, b):\n    return a - b\n", "def total(a, b):\n    return a + b\n"     # the same size: see touch_changed
GUARDS = "from cart import total\n\ndef test_total():\n    assert total(2, 1) == 3\n"
VACUOUS = "import cart\n\ndef test_total():\n    assert cart is not None\n"


class Change:
    """A repository with an old commit and the verified one on top, and what the worker makes of it."""

    def __init__(self, tmp_path, before: dict, after: dict):
        self.w, _ = offline_worker(tmp_path)
        self.repo = tmp_path / "wt"
        self.repo.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=self.repo)
        self.base, self.tested = self.commit({".gitignore": ".foreman/\n__pycache__/\n.pytest_cache/\nout.xml\n", **before}), None
        self.tested = self.commit(after)
        (self.repo / ".foreman").mkdir()

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink() if text is None else path.write_text(text)
        git("add", "-A", cwd=self.repo)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c", cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def prove(self, *cmds, **kw):
        checks = [c if isinstance(c, Acceptance) else Acceptance(cmd=c) for c in cmds or [PYTEST]]
        r = Running("acme/app#1", "r1", "fake", "agent", "acme/app", ["**"], True, run_dir=self.repo / ".foreman")
        r.start_sha, r.card_env = self.base, {"RUN_DIR": self.repo / ".foreman"}
        for k, v in kw.items():
            setattr(r, k, v)
        self.stages = [stage(cmd=a.cmd, duration_s=1) for a in checks]
        return self.w._prove_tests(NS(key="acme/app#1", repo="acme/app"), card(prove_tests=True), r, self.repo,
                                   self.base, self.tested, checks, self.stages)

    def intact(self):
        return git("status", "--porcelain", cwd=self.repo).stdout == "" \
            and git("rev-parse", "HEAD", cwd=self.repo).stdout.strip() == self.tested


PYTEST = f'"{PY}" -m pytest -q -p no:cacheprovider tests'
CONFTEST = {"conftest.py": ""}                          # puts the repository root on sys.path


def test_a_test_that_guards_the_change_fails_without_it(tmp_path):
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD}, {"cart.py": NEW, "tests/test_cart.py": GUARDS})
    got = ch.prove()
    assert got["status"] == "fails" and got["tests"] == ["tests/test_cart.py::test_total"], got
    assert ch.intact() and (ch.repo / "cart.py").read_text() == NEW


def test_a_test_that_cannot_fail_is_caught(tmp_path):
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD}, {"cart.py": NEW, "tests/test_cart.py": VACUOUS})
    got = ch.prove()
    assert got["status"] == "passes" and got["files"] == ["tests/test_cart.py"] and ch.intact()


def test_a_cached_pyc_never_stands_in_for_the_swapped_file(tmp_path):
    """Same size, same second: Python would run the bytecode of the other version."""
    import subprocess
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD}, {"cart.py": NEW, "tests/test_cart.py": GUARDS})
    def checks_pass():
        return subprocess.run(PYTEST, cwd=ch.repo, shell=True, capture_output=True).returncode == 0
    assert checks_pass()                                                             # caches the new version
    assert ch.prove()["status"] == "fails"                                           # ... and the old one
    assert checks_pass()                                                             # what a reviewer runs afterwards


def test_added_deleted_and_oddly_named_files_come_back(tmp_path):
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD, "gone.py": "x = 1\n", "ny[1].py": "a\n"},
                {"cart.py": NEW, "gone.py": None, "fee.py": "FEE = 1\n", "ny[1].py": "b\n", "øre/kr.py": "K = 1\n",
                 "tests/test_cart.py": "from fee import FEE\n\ndef test_fee():\n    assert FEE\n"})
    look = f'"{PY}" -c "import os, sys; sys.exit(0 if os.path.exists(\'gone.py\') and not os.path.exists(\'fee.py\') ' \
           'and not os.path.exists(\'øre\') and open(\'ny[1].py\').read() == \'a\\n\' else 1)"'
    assert ch.prove(look)["status"] == "passes" and ch.intact()                       # the old tree, exactly
    got = ch.prove()
    assert got["status"] == "fails" and not got["tests"] and "may simply not build" in got["reason"]
    assert ch.intact() and not (ch.repo / "gone.py").exists() and (ch.repo / "fee.py").exists()


def test_new_tests_that_pass_anyway_are_named_beside_the_one_that_fails(tmp_path):
    both = GUARDS + "\ndef test_import():\n    assert total\n"
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD, "tests/test_old.py": "def test_old():\n    pass\n"},
                {"cart.py": NEW, "tests/test_cart.py": both})
    got = ch.prove(Acceptance(cmd=PYTEST + " --junitxml=out.xml", report="out.xml"))
    assert got["status"] == "fails" and got["already_pass"] == ["test_import"]


def test_nothing_to_compare(tmp_path):
    assert Change(tmp_path / "a", {"cart.py": OLD}, {"cart.py": NEW}).prove() is None                     # no test changed
    only = Change(tmp_path / "b", {"cart.py": NEW}, {"tests/test_cart.py": GUARDS}).prove()
    assert only["status"] == "skipped" and "only tests" in only["reason"]
    both = {"cart.py": NEW, "tests/test_cart.py": GUARDS}
    unity = Change(tmp_path / "c", {"cart.py": OLD}, both).prove(Acceptance(cmd="unity-tests", unity=True))
    assert unity["status"] == "skipped" and "Unity" in unity["reason"]
    assert Change(tmp_path / "d", {"cart.py": OLD}, both).prove(unmerged=[("acme/app#2", "a" * 40)]) is None


def test_the_published_files_of_the_verified_commit_are_left_alone(tmp_path):
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD}, {"cart.py": NEW, "tests/test_cart.py": GUARDS})
    shot = ch.repo / ".foreman" / "artifacts" / "shot.png"
    shot.parent.mkdir()
    shot.write_text("new")
    writes = f'"{PY}" -c "import os; open(os.environ[\'WORKCARD_RUN_DIR\'] + \'/artifacts/shot.png\', \'w\').write(\'old\')"'
    assert ch.prove(writes)["status"] == "passes" and shot.read_text() == "new"


def test_a_proof_that_breaks_never_costs_the_result_and_the_commit_is_back(tmp_path, monkeypatch):
    from workcard import verify
    ch = Change(tmp_path, {**CONFTEST, "cart.py": OLD}, {"cart.py": NEW, "tests/test_cart.py": GUARDS})
    def boom(*a, **kw):
        raise OSError("no more processes")
    monkeypatch.setattr(verify, "run_stages", boom)
    got = ch.prove()
    assert got["status"] == "unclear" and "OSError" in got["reason"] and ch.intact()


# -- end to end (real git) -------------------------------------------------------------------------------------------------
@pytest.mark.slow
@pytest.mark.parametrize("on", [True, False])
def test_a_verified_card_carries_the_result(env, tmp_path, on):
    agent = tmp_path / "agent.py"
    agent.write_text("import os, pathlib, subprocess, sys\nsys.stdin.read()\n"
                     f"pathlib.Path('cart.py').write_text({NEW!r})\npathlib.Path('conftest.py').write_text('')\n"
                     "pathlib.Path('.gitignore').write_text('__pycache__/\\n')\n"
                     f"pathlib.Path('tests').mkdir()\npathlib.Path('tests/test_cart.py').write_text({VACUOUS.replace('import cart', 'cart = 1')!r})\n"
                     "subprocess.run([sys.executable, '-m', 'workcard', 'done', '--summary', 'added the fee'], check=True)\n")
    cfg = env["make_cfg"]("lap1")
    cfg.adapters["fake"]["args"] = [str(agent)]
    cfg.defaults = {**cfg.defaults, "prove_tests": on}
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    c = card(scope={"paths": ["**"]}, publish="push", acceptance=[PYTEST])
    n = w.queue.create("acme/app", "fee", render_body(c), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    key = f"acme/app#{n}"
    rec, result = w.control.task(key), w.control.task_run(key)[2]
    assert rec["state"] == "verified", rec                                            # never blocks
    comment = next(c["body"] for c in w.queue.comments_detail("acme/app", n) if "### Workcard run" in c["body"])
    if not on:
        assert not rec["test_proof"] and "test_proof" not in result and "Tests without the change" not in comment
        return
    assert "⚠️ **Tests without the change:** `tests/test_cart.py` pass without the change" in comment
    assert rec["test_proof"]["status"] == result["test_proof"]["status"] == "passes" and rec["risk"]["tier"] == "medium"
    assert read_json(w.control.root / "runs" / f"acme__app/{n}/{rec['run_id']}/evidence.json")["test_proof"]["status"] == "passes"

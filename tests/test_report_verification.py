"""Fail-closed report verification; all process execution is simulated."""
import json

import pytest

from workcard import testreports, verify
from workcard.runners import JobContext, UnityRunner
from workcard.taskspec import Acceptance


REPORTS = {
    "junit": '<testsuite tests="3" failures="1" errors="0" skipped="1"><testcase name="ok"/><testcase name="bad"><failure/></testcase><testcase name="skip"><skipped/></testcase></testsuite>',
    "nunit": '<test-run result="Failed" total="3" passed="1" failed="1" skipped="1"><test-case name="ok" result="Passed"/><test-case name="bad" result="Failed"/><test-case name="skip" result="Skipped"/></test-run>',
    "trx": '<TestRun xmlns="urn:trx"><Results><UnitTestResult testName="ok" outcome="Passed"/><UnitTestResult testName="bad" outcome="Failed"/><UnitTestResult testName="skip" outcome="NotExecuted"/></Results><ResultSummary outcome="Failed"><Counters total="3" executed="2" passed="1" failed="1" notExecuted="1"/></ResultSummary></TestRun>',
}
SUCCESS = {
    "junit": '<testsuite tests="2" failures="0" skipped="1"><testcase name="ok"/><testcase name="skip"><skipped/></testcase></testsuite>',
    "nunit": '<test-run result="Passed" total="2" passed="1" failed="0" skipped="1"><test-case name="ok" result="Passed"/><test-case name="skip" result="Skipped"/></test-run>',
    "trx": '<TestRun><Results><UnitTestResult testName="ok" outcome="Passed"/><UnitTestResult testName="skip" outcome="NotExecuted"/></Results><ResultSummary outcome="Completed"><Counters total="2" executed="1" passed="1" failed="0" notExecuted="1"/></ResultSummary></TestRun>',
}
INVALID = [
    None, '<?xml version="1.0" encoding="unknown-encoding"?><testsuite/>', "<broken", "<not-a-report/>", "<testsuite/>", "<test-run/>", "<TestRun/>",
    '<testsuite tests="2"><testcase name="only-one"/></testsuite>',
    '<testsuite tests="NaN"><testcase/></testsuite>',
    '<testsuite tests="-1"><testcase/></testsuite>',
    '<testsuite tests="1" failures="1"><testcase name="missing-failure"/></testsuite>',
    '<testsuite status="aborted"><testcase name="ok"/></testsuite>',
    '<test-run result="Aborted" total="1"><test-case result="Passed"/></test-run>',
    '<test-run total="2"><test-case result="Passed"/></test-run>',
    '<test-run total="1"><test-case result="Inconclusive"/></test-run>',
    '<test-run total="1" failed="1"><test-case result="Passed"/></test-run>',
    '<TestRun><Results><UnitTestResult outcome="Aborted"/></Results></TestRun>',
    '<TestRun><Results><UnitTestResult outcome="Passed"/></Results><ResultSummary outcome="Aborted"/></TestRun>',
    '<TestRun><Results><UnitTestResult outcome="Passed"/></Results><ResultSummary outcome="Completed"><Counters total="2" passed="1"/></ResultSummary></TestRun>',
    '<TestRun><Results><UnitTestResult outcome="Passed"/></Results><ResultSummary outcome="Completed"><Counters total="1" passed="1" error="1"/></ResultSummary></TestRun>',
]


def stages(tmp_path, monkeypatch, xml, rc=0, timed_out=False, baselines=None):
    calls = []
    def process(*args, **kwargs):
        calls.append(args[0])
        if xml is not None:
            (tmp_path / "report.xml").write_text(xml)
        return rc, "stdout", "stderr", timed_out
    monkeypatch.setattr(verify, "run_process", process)
    result = verify.run_stages(
        [Acceptance(cmd="first", report="report.xml"), Acceptance(cmd="later")],
        tmp_path, {}, baselines or {})
    return result, calls


@pytest.mark.parametrize("fmt", REPORTS)
def test_exit_zero_failures_and_exact_evidence(tmp_path, monkeypatch, fmt):
    result, calls = stages(tmp_path, monkeypatch, REPORTS[fmt])
    first, later = result
    assert first["status"] == "failed"
    assert first["exit_code"] == 0
    assert (first["total"], first["passed"], first["failed_count"], first["skipped"]) == (3, 1, 1, 1)
    assert first["failures"] == ["bad"]
    assert calls == ["first"] and later["status"] == "unrun"
    assert all(later[k] is None for k in ("exit_code", "total", "passed", "failed_count", "skipped"))
    evidence = verify.evidence("candidate", "base", result, {}, [tmp_path / "report.xml"], True)
    assert evidence["stages"][0]["exit_code"] == 0
    assert evidence["stages"][0]["failed_count"] == 1
    assert evidence["artifacts"][0]["sha256"] == verify.sha256(tmp_path / "report.xml")
    (tmp_path / "evidence.json").write_text(json.dumps(evidence))


@pytest.mark.parametrize("fmt", SUCCESS)
def test_success_with_skips(tmp_path, monkeypatch, fmt):
    result, calls = stages(tmp_path, monkeypatch, SUCCESS[fmt])
    assert result[0]["status"] == "passed"
    assert (result[0]["total"], result[0]["passed"], result[0]["failed_count"], result[0]["skipped"]) == (2, 1, 0, 1)
    assert calls == ["first", "later"]


@pytest.mark.parametrize("xml", INVALID)
def test_invalid_report_never_passes_or_uses_baseline(tmp_path, monkeypatch, xml):
    result, calls = stages(tmp_path, monkeypatch, xml, baselines={"first": {"failures": ["bad"]}})
    assert [s["status"] for s in result] == ["failed", "unrun"]
    assert result[0]["report_error"]
    assert calls == ["first"]
    assert verify.baseline_records("repo", result, "candidate", {}) == {}


@pytest.mark.parametrize("fmt", SUCCESS)
def test_timeout_retains_raw_exit_and_stops(tmp_path, monkeypatch, fmt):
    result, calls = stages(tmp_path, monkeypatch, SUCCESS[fmt], rc=137, timed_out=True)
    assert [s["status"] for s in result] == ["failed", "unrun"]
    assert result[0]["exit_code"] == 137 and result[0]["timed_out"] is True
    assert result[0]["total"] == 2 and calls == ["first"]


def test_unknown_counts_and_skip_all(tmp_path, monkeypatch):
    result, _ = stages(tmp_path, monkeypatch, "<broken")
    assert all(result[0][k] is None for k in ("total", "passed", "failed_count", "skipped"))
    result = verify.run_stages([Acceptance(cmd="unused", report="x")], tmp_path, {}, {}, skip_all=True)
    assert result[0]["status"] == "unrun" and result[0]["total"] is None


def test_old_report_is_removed(tmp_path, monkeypatch):
    (tmp_path / "report.xml").write_text(SUCCESS["junit"])
    result, _ = stages(tmp_path, monkeypatch, None)
    assert result[0]["status"] == "failed"


@pytest.mark.parametrize("xml", [REPORTS["nunit"], *INVALID])
def test_unity_rejects_failed_or_invalid_reports(tmp_path, xml):
    ctx = JobContext(tmp_path, tmp_path, {}, {}, tmp_path / "job.log")
    if xml is not None:
        (tmp_path / "results.xml").write_text(xml)
    ok, _, values = UnityRunner().post(ctx, 0, "")
    assert not ok
    assert values["exit_code"] == 0


def test_unity_success_and_timeout_raw_exit(tmp_path, monkeypatch):
    ctx = JobContext(tmp_path, tmp_path, {}, {}, tmp_path / "job.log")
    (tmp_path / "results.xml").write_text(SUCCESS["nunit"])
    assert UnityRunner().post(ctx, 0, "")[0]
    def process(*args, **kwargs):
        (tmp_path / "results.xml").write_text(SUCCESS["nunit"])
        return 143, "", "", True
    monkeypatch.setattr("workcard.runners.run_process", process)
    monkeypatch.setattr(UnityRunner, "command", lambda *args: ["fake-unity"])
    result = UnityRunner().run(ctx)
    assert not result.ok
    assert result.metrics["exit_code"] == 143 and result.metrics["timed_out"] is True


def test_unity_stale_report_cannot_pass(tmp_path, monkeypatch):
    ctx = JobContext(tmp_path, tmp_path, {}, {}, tmp_path / "job.log")
    (tmp_path / "results.xml").write_text(SUCCESS["nunit"])
    monkeypatch.setattr("workcard.runners.run_process", lambda *a, **k: (0, "", "", False))
    monkeypatch.setattr(UnityRunner, "command", lambda *args: ["fake-unity"])
    assert not UnityRunner().run(ctx).ok


def test_nested_namespaced_junit_counts_once(tmp_path):
    xml = '<testsuites xmlns="urn:junit" tests="2"><testsuite tests="2"><testsuite tests="1"><testcase name="ok"/></testsuite><testsuite tests="1" skipped="1"><testcase name="skip"><skipped/></testcase></testsuite></testsuite></testsuites>'
    (tmp_path / "report.xml").write_text(xml)
    report = testreports.parse(tmp_path / "report.xml")
    assert report["valid"] and (report["total"], report["passed"], report["skipped"]) == (2, 1, 1)

@pytest.mark.parametrize("fmt", SUCCESS)
def test_all_skipped_is_valid(tmp_path, monkeypatch, fmt):
    xml = {
        "junit": '<testsuite tests="1" skipped="1"><testcase><skipped/></testcase></testsuite>',
        "nunit": '<test-run result="Skipped" total="1" passed="0" failed="0" skipped="1"><test-case result="Skipped"/></test-run>',
        "trx": '<TestRun><Results><UnitTestResult outcome="NotExecuted"/></Results><ResultSummary outcome="Completed"><Counters total="1" executed="0" passed="0" failed="0" notExecuted="1"/></ResultSummary></TestRun>',
    }[fmt]
    result, _ = stages(tmp_path, monkeypatch, xml)
    assert result[0]["status"] == "passed"
    assert (result[0]["total"], result[0]["passed"], result[0]["failed_count"], result[0]["skipped"]) == (1, 0, 0, 1)


@pytest.mark.parametrize("fmt", SUCCESS)
def test_nonzero_exit_cannot_pass_successful_report(tmp_path, monkeypatch, fmt):
    result, _ = stages(tmp_path, monkeypatch, SUCCESS[fmt], rc=7)
    assert [s["status"] for s in result] == ["failed", "unrun"]
    assert result[0]["exit_code"] == 7


@pytest.mark.parametrize("rc", [0, 1])
def test_incomplete_known_failure_cannot_use_baseline(tmp_path, monkeypatch, rc):
    xml = '<testsuite tests="2" failures="1"><testcase name="bad"><failure/></testcase></testsuite>'
    result, _ = stages(tmp_path, monkeypatch, xml, rc=rc, baselines={"first": {"failures": ["bad"]}})
    assert result[0]["status"] == "failed" and result[0]["new_failures"] is None
    assert result[0]["total"] == 2 and result[0]["passed"] is None
    assert verify.baseline_records("repo", result, "candidate", {}) == {}


def test_junit_errors_count_as_failures(tmp_path, monkeypatch):
    xml = '<testsuite tests="2" failures="0" errors="1"><testcase name="ok"/><testcase name="error"><error/></testcase></testsuite>'
    result, _ = stages(tmp_path, monkeypatch, xml)
    assert result[0]["status"] == "failed"
    assert (result[0]["total"], result[0]["passed"], result[0]["failed_count"]) == (2, 1, 1)
    assert result[0]["failures"] == ["error"]

def test_namespaced_nunit_and_unity_all_skipped(tmp_path):
    xml = '<test-run xmlns="urn:nunit" result="Skipped" total="1" passed="0" failed="0" skipped="1"><test-case result="Skipped"/></test-run>'
    ctx = JobContext(tmp_path, tmp_path, {}, {}, tmp_path / "job.log")
    (tmp_path / "results.xml").write_text(xml)
    ok, _, values = UnityRunner().post(ctx, 0, "")
    assert ok and (values["tests_total"], values["tests_passed"], values["tests_failed"], values["tests_skipped"]) == (1, 0, 0, 1)

@pytest.mark.parametrize("children", ["<failure/><skipped/>", "<failure/><error/>"])
def test_conflicting_junit_outcomes_cannot_use_baseline(tmp_path, monkeypatch, children):
    xml = f'<testsuite><testcase name="bad">{children}</testcase></testsuite>'
    result, _ = stages(tmp_path, monkeypatch, xml, baselines={"first": {"failures": ["bad"]}})
    assert result[0]["status"] == "failed" and result[0]["report_valid"] is False

def test_junit_disabled_counter_is_not_a_skipped_counter(tmp_path, monkeypatch):
    xml = '<testsuite tests="2" failures="0" errors="0" skipped="1" disabled="0"><testcase name="ok"/><testcase name="skip"><skipped/></testcase></testsuite>'
    result, _ = stages(tmp_path, monkeypatch, xml)
    assert result[0]["status"] == "passed" and result[0]["skipped"] == 1


SUMMARY_CONTRADICTIONS = {
    "nunit-passed-run": REPORTS["nunit"].replace('<test-run result="Failed"', '<test-run result="Passed"'),
    "trx-passed-summary": REPORTS["trx"].replace('<ResultSummary outcome="Failed"', '<ResultSummary outcome="Passed"'),
    "nunit-skipped-run": REPORTS["nunit"].replace('<test-run result="Failed"', '<test-run result="Skipped"'),
    "trx-not-executed-summary": REPORTS["trx"].replace(
        '<ResultSummary outcome="Failed"', '<ResultSummary outcome="NotExecuted"'),
    "nunit-failed-sibling": (
        '<test-run result="Failed" total="2" passed="1" failed="1" skipped="0">'
        '<test-suite name="broken-summary" result="Failed"><test-case name="ok" result="Passed"/></test-suite>'
        '<test-suite name="known-failure" result="Failed"><test-case name="bad" result="Failed"/></test-suite>'
        '</test-run>'
    ),
}


@pytest.mark.parametrize("case", SUMMARY_CONTRADICTIONS)
@pytest.mark.parametrize("rc", [0, 1])
def test_summary_outcome_contradiction_cannot_use_baseline(tmp_path, monkeypatch, case, rc):
    result, calls = stages(tmp_path, monkeypatch, SUMMARY_CONTRADICTIONS[case], rc=rc,
                           baselines={"first": {"failures": ["bad"]}})
    report = testreports.parse(tmp_path / "report.xml")
    records = verify.baseline_records("repo", result, "candidate", {})
    (tmp_path / "stage-evidence.json").write_text(json.dumps({"stages": result, "baselines": records}))
    assert report["valid"] is False
    assert result[0]["report_valid"] is False
    assert [s["status"] for s in result] == ["failed", "unrun"]
    assert result[0]["report_error"] and result[0]["new_failures"] is None
    assert calls == ["first"] and result[1]["exit_code"] is None
    assert records == {}


@pytest.mark.parametrize("xml", [
    SUMMARY_CONTRADICTIONS["nunit-failed-sibling"].replace(
        'name="broken-summary" result="Failed"', 'name="valid-success" result="Passed"'),
    REPORTS["trx"],
    REPORTS["trx"].replace('<ResultSummary outcome="Failed"', '<ResultSummary outcome="Completed"'),
])
@pytest.mark.parametrize("rc", [0, 1])
def test_valid_failure_summaries_preserve_baseline_comparison(tmp_path, monkeypatch, xml, rc):
    result, calls = stages(tmp_path, monkeypatch, xml, rc=rc,
                           baselines={"first": {"failures": ["bad"]}})
    assert result[0]["report_valid"] is True
    assert [s["status"] for s in result] == ["no_new_failures", "passed" if rc == 0 else "failed"]
    assert result[0]["new_failures"] == [] and result[0]["failures"] == ["bad"]
    assert calls == ["first", "later"]
    records = verify.baseline_records("repo", result, "candidate", {})
    assert len(records) == 1 and next(iter(records.values()))["failures"] == ["bad"]

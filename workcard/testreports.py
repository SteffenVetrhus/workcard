"""Read complete JUnit, NUnit 3 and TRX reports without treating missing data as zero."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse(path: Path) -> dict | None:
    """Return counts, failure IDs, validity and an error; unreadable XML returns None.

    'failed' remains the list of IDs for baseline compatibility; 'failed_count' is numeric.
    Explicit summary counts survive invalid reports. Derived counts require a complete report.
    """
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError, LookupError, ValueError):
        return None
    # Normalize namespaces once so all formats use the same traversal rules.
    for elem in root.iter():
        elem.tag = _local(elem.tag)
    fmt = {"testsuite": "junit", "testsuites": "junit",
           "test-run": "nunit", "TestRun": "trx"}.get(root.tag)
    report = {"format": fmt, "total": None, "passed": None, "failed_count": None,
              "skipped": None, "failed": [], "valid": False, "error": None}
    errors = []
    if fmt is None:
        return {**report, "error": "unrecognized test report"}
    case_tag = {"junit": "testcase", "nunit": "test-case", "trx": "UnitTestResult"}[fmt]
    cases = list(root.iter(case_tag))

    def outcome(c):
        if fmt == "junit":
            children = {ch.tag for ch in c}
            if len(children & {"failure", "error", "skipped"}) > 1:
                return None
            if children & {"failure", "error"}:
                return "failed_count"
            if "skipped" in children:
                return "skipped"
            if c.get("status", "").lower() not in {"", "run", "passed", "completed"}:
                return None
            return "passed"
        return {"Passed": "passed", "Failed": "failed_count", "Skipped": "skipped",
                "NotExecuted": "skipped"}.get(c.get("result" if fmt == "nunit" else "outcome"))

    def counts(items):
        states = [outcome(c) for c in items]
        return {"total": len(items), **{k: states.count(k) for k in ("passed", "failed_count", "skipped")}}

    observed = counts(cases)
    if any(outcome(c) is None for c in cases):
        errors.append("unfinished or unsupported test outcome")
    for c in cases:
        if outcome(c) == "failed_count":
            ident = (c.get("testName") if fmt == "trx" else
                     c.get("fullname") or c.get("name")) if fmt != "junit" else ".".join(
                         x for x in (c.get("classname"), c.get("name")) if x)
            report["failed"].append(ident or "?")
    report["failed"].sort()

    def number(elem, attr):
        raw = elem.get(attr)
        if raw is None:
            return None
        if not raw.isascii() or not raw.isdecimal():
            errors.append(f"invalid {attr} count")
            return None
        try:
            return int(raw)
        except ValueError:
            errors.append(f"invalid {attr} count")
            return None

    if fmt == "junit":
        attrs = {"tests": "total", "failures": "failures", "errors": "errors",
                 "skipped": "skipped"}
        summaries = list(root.iter("testsuite"))
        if root.tag == "testsuites":
            summaries.insert(0, root)
        top = root
    elif fmt == "nunit":
        attrs = {"total": "total", "passed": "passed", "failed": "failed_count", "skipped": "skipped"}
        summaries = [root, *root.iter("test-suite")]
        top = root
    else:
        attrs = {"total": "total", "passed": "passed", "failed": "failed_count", "notExecuted": "skipped"}
        summaries = list(root.iter("Counters"))
        top = summaries[0] if len(summaries) == 1 else None
        if len(summaries) > 1:
            errors.append("multiple TRX counter summaries")

    for summary in summaries:
        subset = cases if fmt == "trx" else list(summary.iter(case_tag))
        actual = counts(subset)
        for attr, key in attrs.items():
            n = number(summary, attr)
            if n is None:
                continue
            expected = actual.get(key)
            if fmt == "junit" and key in {"failures", "errors"}:
                expected = sum(any(ch.tag == ("failure" if key == "failures" else "error")
                                   for ch in c) for c in subset)
            if n != expected:
                errors.append(f"{attr} count disagrees with test cases")
            if summary is top and key in report:
                report[key] = n
        if fmt == "junit" and summary is top:
            # failures and errors are disjoint test outcomes in well-formed JUnit.
            failed = number(summary, "failures")
            error = number(summary, "errors")
            if failed is not None and error is not None:
                report["failed_count"] = failed + error
        if fmt == "trx":
            executed = number(summary, "executed")
            if executed is not None and executed != actual["total"] - actual["skipped"]:
                errors.append("executed count disagrees with test cases")
        for attr in ("aborted", "inconclusive", "error", "timeout", "notRunnable",
                     "disconnected", "inProgress", "pending"):
            n = number(summary, attr)
            if n:
                errors.append(f"report contains {attr} tests")

    for elem in root.iter():
        if elem.tag == case_tag:
            continue
        for attr in ("result", "outcome", "status"):
            state = elem.get(attr, "").lower()
            if state in {"aborted", "cancelled", "canceled", "incomplete", "inconclusive",
                         "running", "inprogress", "error", "timeout", "notrunnable"}:
                errors.append(f"report is {state}")
            if state in {"passed", "failed", "failure", "skipped", "notexecuted"}:
                # TRX stores result cases beside ResultSummary, rather than inside it.
                subset = cases if fmt == "trx" and elem.tag == "ResultSummary" else elem.iter(case_tag)
                outcomes = {outcome(c) for c in subset}
                has_failures = "failed_count" in outcomes
                if state == "passed" and has_failures:
                    errors.append("passed summary contains failing test cases")
                elif state in {"failed", "failure"} and not has_failures:
                    errors.append("report failure has no failing test cases")
                elif state in {"skipped", "notexecuted"} and outcomes & {"passed", "failed_count"}:
                    errors.append("skipped summary contains executed test cases")
    if not cases and report["total"] != 0:
        errors.append("report has no test cases or explicit zero total")
    if not errors:
        report.update(observed)
        report["valid"] = True
    report["error"] = "; ".join(dict.fromkeys(errors)) or None
    return report

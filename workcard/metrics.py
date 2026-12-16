"""Game-quality gates: numbers a run reports (frame time, memory, build size, failed tests, log
errors) checked against the card's budgets, and kept as trends.

Anything in a run may contribute by writing JSON objects of numbers:
  <worktree>/.foreman/metrics.json            (checks, `work unity test`, scripts)
  <worktree>/.foreman/artifacts/metrics*.json (jobs, the Unity package)
"""
from __future__ import annotations

import json
import operator
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .util import read_json, write_json

OPS = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt, "==": operator.eq}
RULE = re.compile(r"(<=|>=|<|>|==)\s*(-?\d+(?:\.\d+)?)")
# Unity log lines that mean something is broken, whatever the tests say.
LOG_ERRORS = re.compile(r"(NullReferenceException|MissingReferenceException|IndexOutOfRangeException|"
                        r"\w+Exception:|Shader error|error CS\d{4}|Assertion failed|Compilation failed)")
LICENSE = re.compile(r"(No valid Unity Editor license|License is not active|Licensing::|Failed to activate.*licen)", re.I)


def parse_rule(rule: str) -> tuple[str, float]:
    m = RULE.fullmatch(str(rule).strip())
    if not m:
        raise ValueError(f"bad threshold {rule!r}")
    return m.group(1), float(m.group(2))


def evaluate(rules: dict, values: dict) -> list[dict]:
    """One row per rule; a metric the run did not report fails (silence is not a pass)."""
    rows = []
    for name, rule in (rules or {}).items():
        op, limit = parse_rule(rule)
        value = values.get(name)
        ok = isinstance(value, (int, float)) and OPS[op](float(value), limit)
        rows.append({"metric": name, "rule": f"{op} {limit:g}", "value": value, "ok": bool(ok)})
    return rows


def read(run_dir: Path) -> dict:
    values: dict = {}
    files = [Path(run_dir) / "metrics.json", *sorted((Path(run_dir) / "artifacts").glob("metrics*.json"))]
    for f in files:
        data = read_json(f, {})
        if isinstance(data, dict):
            values.update({k: v for k, v in data.items() if isinstance(v, (int, float)) and not isinstance(v, bool)})
    return values


def add(run_dir: Path, values: dict) -> None:
    path = Path(run_dir) / "metrics.json"
    write_json(path, {**(read_json(path, {}) or {}), **values})


def parse_nunit(path: Path) -> dict:
    """Unity Test Framework writes NUnit 3 XML. Returns counts and the failing test names."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, FileNotFoundError, OSError):
        return {}
    found = root.find(".//test-run")                # (Element truthiness is its child count: test with None)
    run = root if root.tag == "test-run" or found is None else found
    num = lambda k: int(run.get(k, 0) or 0)
    failing = [tc.get("fullname") or tc.get("name") for tc in root.iter("test-case") if tc.get("result") == "Failed"]
    return {"tests_total": num("total"), "tests_passed": num("passed"), "tests_failed": num("failed"),
            "tests_skipped": num("skipped"), "failing": failing[:50]}


def scan_log(path: Path) -> tuple[int, list[str], bool]:
    """(error lines, a few samples, licence problem?) from a Unity Editor or Player log."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, OSError):
        return 0, [], False
    hits = [line.strip() for line in text.splitlines() if LOG_ERRORS.search(line)]
    return len(hits), hits[:5], bool(LICENSE.search(text))


def series_record(run_id: str, values: dict, checks: list[dict], ok: bool, at: str) -> dict:
    return {"run_id": run_id, "at": at, "values": values, "checks": checks, "ok": ok}


def safe_series(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "series"


def to_json(values: dict) -> str:
    return json.dumps(values, sort_keys=True)

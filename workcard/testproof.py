"""Do a card's new and changed tests fail without its change?

    [defaults]
    prove_tests = true                   # off unless set; a card's own `prove_tests: true|false` wins
    test_files = ["qa/**", "**/*.feature"]   # which files are tests (replaces the built-in list, TEST_FILES)

The agent that writes the code writes its tests too, and a test that passes whatever the code does verifies anything.
Once a commit is verified, the worker puts every file the card changed that is not a test back to the commit the agent
started from, keeps the new and changed tests, and runs the card's test checks again. One of four outcomes:

    fails      a check failed: the tests notice that the change is missing. `tests` names them when the runner did; with
               no name the code may simply not have built, which proves less, and the reviewers are told so
    passes     every test check still passed: nothing shows that the new tests guard the change
    unclear    a check timed out or ran no tests, or the old code could not be put back
    skipped    there was nothing to compare (only tests changed, no check that could be run again)

It never blocks a card. `passes` is often right (tests added around a refactoring), so it makes the change at least
medium risk and is put to the reviewers, who decide. Checks that take the Unity slot are not run again.
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .util import match_any

KEY, FILES_KEY = "prove_tests", "test_files"
# Folders and names the common runners use. Fixtures and helpers in a test folder stay with the tests.
TEST_FILES = ["**/tests/**", "**/test/**", "**/Tests/**", "**/Test/**", "**/__tests__/**", "**/e2e/**",
              "**/*.Tests/**", "**/*.Test/**", "**/test_*.py", "**/*_test.*", "**/*.test.*", "**/*.spec.*",
              "**/*_spec.rb", "**/*Test.cs", "**/*Tests.cs", "**/*Test.java", "**/*Tests.java", "**/*Test.kt",
              "**/conftest.py"]
# A check that runs tests, by the runner's own name or by a build tool given a `test` target ...
RUNNER = re.compile(r"\b(?:pytest|py\.test|unittest|jest|vitest|mocha|rspec|phpunit|ctest|tox|nox|playwright|cypress)\b"
                    r"|\b(?:dotnet|go|cargo|node|deno|npm|pnpm|yarn|bun|make|gradlew?|mvnw?|swift|mix)\b[^&|;]*\btests?\b", re.I)
# ... and one that only looks at files, whatever its arguments are called (`test -f tests/a.py`, `ruff check tests`).
LOOKS_ONLY = re.compile(r"^\s*(?:test|\[|git|ls|cat|grep|rg|ruff|mypy|pyright|eslint|tsc|prettier|black|flake8)(?:\s|$)"
                        r"|^\s*python[\d.]*\s+-m\s+(?:ruff|mypy|black|flake8)\b", re.I)
MIN_TIMEOUT_S = 60
SHOWN = 20


def problems(defaults) -> list[str]:
    """What is wrong with the two settings in a parsed `[defaults]` ([] when fine)."""
    if not isinstance(defaults, dict):
        return []
    out = []
    on, raw = defaults.get(KEY), defaults.get(FILES_KEY)
    if on is not None and not isinstance(on, bool):
        out.append(f"[defaults] {KEY} = {on!r} must be true or false")
    if raw is not None:
        if not isinstance(raw, list) or not raw or not all(isinstance(p, str) and p.strip() for p in raw):
            out.append(f"[defaults] {FILES_KEY} must be a list of globs, e.g. {FILES_KEY} = [\"tests/**\"]")
        else:
            out += [f"[defaults] {FILES_KEY} {p!r} is the whole repository: name the test files" for p in raw
                    if not p.replace("\\", "/").strip("/").replace("*", "").strip("/.")]
    return out


def globs(cfg) -> list[str]:
    raw = (getattr(cfg, "defaults", None) or {}).get(FILES_KEY)
    return list(raw) if raw and not problems({FILES_KEY: raw}) else list(TEST_FILES)


def enabled(cfg, card) -> bool:
    """The card's own `prove_tests`, else the team's. An integrator's change is the cards it merges, each proved on its
    own, and a baseline run or a job changes nothing a test could guard."""
    if card.type != "agent" or card.baseline or card.integrates:
        return False
    if card.prove_tests is not None:
        return bool(card.prove_tests)
    return (getattr(cfg, "defaults", None) or {}).get(KEY) is True


def split(changed: dict[str, str], tests: list[str]) -> tuple[list[str], list[str]]:
    """(new or changed test files, every other changed file) of {path: status}. In neither, and so left as the card has
    it: a deleted test, which proves nothing, and a `conftest.py`, which the tests need and which holds none."""
    is_test = {p: match_any(p, tests) for p in changed}
    return (sorted(p for p, t in is_test.items() if t and changed[p] != "D" and p.rsplit("/", 1)[-1] != "conftest.py"),
            sorted(p for p, t in is_test.items() if not t))


def worth_running(checks: list) -> list:
    """The checks worth running against the old code: those that run tests. When none is recognised (a project's own
    `build.ps1 server`), every check but the ones that only look at files. Never one that needs the Unity slot."""
    from .risk import weak
    light = [a for a in checks if not a.unity and not LOOKS_ONLY.match(a.cmd or "") and not weak(a.cmd)]
    return [a for a in light if a.report or RUNNER.search(a.cmd or "")] or light


def timeout_for(check, seconds: float | None) -> int:
    """Old code can hang where the new one does not: three times what the check took on the verified commit."""
    return int(min(check.timeout_s, max(MIN_TIMEOUT_S, 3 * (seconds or 0))))


def judge(stages: list[dict]) -> dict:
    """{status, cmd, tests, reason} from the stages of the second run, in order."""
    from .verify import GOOD
    unclear: dict | None = None
    for st in stages:
        if st["status"] in GOOD:
            continue
        if st.get("timed_out") or st.get("stopped") or st.get("no_tests"):
            unclear = unclear or {"status": "unclear", "cmd": st["cmd"], "tests": [], "reason": (
                "it ran no tests" if st.get("no_tests") else "it did not finish")}
            continue
        names = list(st.get("new_failures") or st.get("failures") or [])
        return {"status": "fails", "cmd": st["cmd"], "tests": names[:SHOWN],
                "reason": "" if names else "no failing test was named, so the old code may simply not build with the new tests"}
    return unclear or {"status": "passes", "cmd": "", "tests": [], "reason": ""}


def passed_names(report: Path) -> list[str]:
    """The bare names of the tests a JUnit, NUnit or TRX report lists as passed ([] when it cannot be read)."""
    try:
        root = ET.parse(report).getroot()
    except (ET.ParseError, OSError, LookupError, ValueError):
        return []
    out = []
    for c in root.iter():
        tag = c.tag.rsplit("}", 1)[-1]
        if tag == "testcase":
            ok, name = not {ch.tag.rsplit("}", 1)[-1] for ch in c} & {"failure", "error", "skipped"}, c.get("name")
        elif tag in ("test-case", "UnitTestResult"):
            ok, name = (c.get("result") or c.get("outcome")) == "Passed", c.get("name") or c.get("testName")
        else:
            continue
        if ok and name:
            # `Ns.Class.Adds(x: 1)` and `test_adds[1]` lose what the source does not show; a sentence stays whole
            method = re.fullmatch(r"(?:[\w+`]+\.)*(\w+)(?:[(\[].*)?", name.strip(), re.S)
            out.append(method.group(1) if method else name.strip())
    return list(dict.fromkeys(n for n in out if n))


def newly_written(names: list[str], added: str) -> list[str]:
    """Those of `names` that appear as a whole word in the lines the card added to its test files: a test it wrote. A
    test that was there before is not named in an added line, unless the card renamed it."""
    return [n for n in names if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", added)][:SHOWN]


def old_mtimes(root: Path, paths: list[str]) -> dict[str, int]:
    out = {}
    for p in paths:
        try:
            out[p] = int((Path(root) / p).stat().st_mtime)
        except OSError:
            pass
    return out


def touch_changed(root: Path, before: dict[str, int]) -> None:
    """Give each swapped file another whole-second mtime than it had. Python takes a cached .pyc for current when the
    source has the same size and the same second, so a swap within one second would run the other version's code."""
    for p, was in before.items():
        try:
            path = Path(root) / p
            if int(path.stat().st_mtime) == was:
                os.utime(path, (was + 1, was + 1))
        except OSError:
            pass


# -- what people and reviewers read ------------------------------------------------------------------------------------
def _names(items: list[str], n: int = 6) -> str:
    return ", ".join(f"`{x}`" for x in items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


def line(proof: dict | None) -> str:
    """One line for the run comment and `work why` ("" when the proof did not run)."""
    if not proof:
        return ""
    st, why = proof.get("status"), proof.get("reason") or ""
    if st == "fails":
        text = f"without the change `{proof.get('cmd')}` fails" + (f": {_names(proof['tests'])}" if proof.get("tests") else f" ({why})")
    elif st == "passes":
        text = f"{_names(proof.get('files') or [])} pass without the change, so nothing shows that they guard it"
    elif st == "unclear":
        text = "could not tell whether the tests fail without the change: " + (f"`{proof['cmd']}`: " if proof.get("cmd") else "") + why
    else:
        text = f"not compared with the old code: {why}"
    if st == "fails" and proof.get("already_pass"):
        text += f"; these new tests pass without it too: {_names(proof['already_pass'])}"
    return text


def risk_reason(proof: dict | None) -> str:
    """Why the change is at least medium risk ("" when the proof gives no reason)."""
    if not proof or proof.get("status") != "passes":
        return ""
    files = proof.get("files") or []
    return "its new or changed tests pass without the change: " + ", ".join(files[:4]) + (" ..." if len(files) > 4 else "")


def reviewer_text(result: dict) -> str:
    """The section of a review brief about it ("" when the proof did not run or had nothing to compare)."""
    proof = result.get("test_proof") or {}
    st = proof.get("status")
    if st not in ("fails", "passes", "unclear"):
        return ""
    if st == "passes":
        ask = ("Find out why. That is right for a refactoring, or for tests of behaviour that was there before. Give `defect` "
               "if the goal is new or changed behaviour and no test would fail without it.")
    elif st == "unclear" or not proof.get("tests"):
        ask = "This proves little. Judge yourself whether the tests would fail if the change were wrong."
    else:
        ask = "That shows some test notices the change. It does not show that every new test does."
    return f"""## Do the tests fail without the change?
Workcard ran the test checks again with the new and changed tests kept and every other file as it was before this card.
Result: {line(proof)}.
{ask}

"""

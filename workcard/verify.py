"""Verification with evidence bound to the exact candidate commit.

Checks run in order as stages. Each stage ends as one of:
    passed            exit code 0 and any declared report is complete and has no failures
    no_new_failures   failed, but every failing test is already a known failure on the baseline
    flaky             failed naming its tests, then passed when the whole command ran again
    failed            anything else (including timeouts and failures without a report to compare)
    unrun             an earlier stage failed, so this one never ran (never reported as passed)

Evidence records the tested SHA, per-stage exit code, duration, skips and failing test ids, the
environment (OS and tool versions) and sha256 of every artifact. It is valid only if, after the
checks, the worktree is clean and HEAD is still the tested SHA.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import time
from contextlib import nullcontext
from pathlib import Path

from . import names
from . import resources, testreports
from .util import RunStopped, excerpt, iso, read_json, run, run_process, tail

GOOD = ("passed", "no_new_failures", "flaky")

# A test command that selected no tests exits 0 and proves nothing: a filter with a typo, a test file that was never
# added, a class renamed. These are the runners' own words for it; a declared report with total 0 is caught the same way.
NO_TESTS_PATTERNS = (
    re.compile(r"No test matches the given testcase filter", re.I),           # dotnet test
    re.compile(r"No test is available in", re.I),                             # dotnet test (no tests in assembly)
    re.compile(r"\bTotal(?: tests)?:\s*0\b"),                                 # dotnet test summary
    re.compile(r"^(?:ℹ|#) tests 0\s*$", re.M),                                # node --test
    re.compile(r"\bno tests ran\b", re.I),                                    # pytest
    re.compile(r"\bcollected 0 items\b"),                                     # pytest
    re.compile(r"\bRan 0 tests\b"),                                           # unittest
)


def ran_no_tests(output: str, report: dict | None) -> bool:
    if report is not None and report.get("total") == 0:
        return True
    return any(p.search(output or "") for p in NO_TESTS_PATTERNS)


def cmd_id(cmd: str) -> str:
    return hashlib.sha1(cmd.strip().encode("utf-8")).hexdigest()[:16]


def baseline_path(root: Path, repo: str, cmd: str) -> Path:
    return Path(root) / "baselines" / repo.replace("/", "__") / f"{cmd_id(cmd)}.json"


def read_baseline(root: Path, repo: str, cmd: str) -> dict | None:
    return read_json(baseline_path(root, repo, cmd))


def _version(cmd: list[str]) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        p = run(cmd, check=False, timeout=20)
        return (p.stdout or p.stderr).strip().splitlines()[0][:80] if p.returncode == 0 else None
    except Exception:
        return None


def environment(cfg) -> dict:
    from . import detect
    tools = {name: Path(path).parent.name if "-" not in name else name.split("-", 1)[1]
             for name, path in detect.tools(cfg).items() if path}
    return {"os": platform.platform(), "machine": platform.machine(), "host": cfg.host,
            "python": platform.python_version(), "git": _version(["git", "--version"]),
            "node": _version(["node", "--version"]), "tools": tools}


# What the runners print for each failing test when there is no report to read (dotnet test and the xunit runner,
# pytest's summary and verbose lines, node --test and jest, TAP, go test, cargo test). One id per match.
FAILED_TEST_LINES = (
    re.compile(r"^\s*(?:Failed|X)\s+(\S.*?)\s+\[(?:<\s*)?[\d.,]+\s*(?:ms|s|m|h)(?:\s+[\d.,]+\s*(?:ms|s|m|h))*\]\s*$"),
    #   dotnet test:  Failed Ns.Class.Method [12 s]  /  [1 m 23 s]  /  [1 h 2 m]  /  [< 1 ms]
    re.compile(r"^\s*(?:\[xUnit\.net\s+[\d:.]+\]\s+)?((?!\[)\S.*?)\s+\[FAIL\]\s*$"),
    #   xunit:        Ns.Class.Method [FAIL]  /  [xUnit.net 00:00:01.00]     Ns.Class.Method(x: 1) [FAIL]
    re.compile(r"^\s*(?:FAILED|ERROR)\s+(\S+::[^\s\[]+(?:\[.*\])?)(?=\s+-\s|\s*$)"),    # pytest:       FAILED tests/t.py::test_x[a b] - ...
    re.compile(r"^(\S+::[^\s\[]+(?:\[.*\])?)\s+(?:FAILED|ERROR)\b"),                     # pytest -v:    tests/t.py::test_x[a b] FAILED
    re.compile(r"^\s*not ok \d+ - (.+?)(?:\s+#.*)?$"),                                      # TAP (node --test, tap)
    re.compile(r"^\s*[✖✕]\s+(.+?)(?:\s+\([\d.]+\s*m?s\))?\s*$"),              # node --test / jest:  x name (3ms)
    re.compile(r"^--- FAIL: (\S+)"),                                                      # go test
    re.compile(r"^test (\S+) \.\.\. FAILED\s*$"),                                           # cargo test
)
MAX_FAILED_TESTS = 200


def failing_tests(output: str) -> list[str]:
    """The ids of the tests a runner reported as failed, in order of first appearance ([] when the output names
    none). Read from the runner's own lines, for checks that declare no report file."""
    seen: dict[str, None] = {}
    for line in (output or "").splitlines():
        for pattern in FAILED_TEST_LINES:
            m = pattern.match(line.rstrip())
            if m:
                name = m.group(1).strip()
                if name and not name.endswith(":") and len(seen) < MAX_FAILED_TESTS:
                    seen.setdefault(name, None)
                break
    return list(seen)


MIN_RERUN_SECONDS = 5      # a rerun with less of the check's timeout left than this is not started


def _unrun(cmd: str) -> dict:
    return {"cmd": cmd, "status": "unrun", "exit_code": None, "duration_s": None,
            "total": None, "passed": None, "failed_count": None, "skipped": None,
            "failures": None, "failures_source": None, "new_failures": None, "report_format": None,
            "report_valid": None, "report_error": None, "timed_out": None, "flaky": None, "reruns": 0, "tail": ""}


def _attempt(a, cmd: str, worktree: Path, env: dict, base: dict | None, redact, scope, gate, report_path) -> dict:
    """Run `cmd` once as the check `a` and judge it. The stage carries the recorded keys plus `no_tests` and the
    raw `output` (dropped before the stage is recorded)."""
    if report_path is not None:
        report_path.unlink(missing_ok=True)       # a report left from earlier must never speak for this run
    rc, out, err, timed_out, waited, stage_env, no_tests = None, "", "", False, None, env, False
    started_wall, started = time.time(), time.monotonic()
    try:
        with gate(a) if gate is not None else nullcontext() as waited:
            if waited is not None:
                stage_env = {**(os.environ if env is None else env), **names.both(resources.SLOT_HELD_ENV, "1")}   # `work unity test` in this check must not wait for it
            started_wall, started = time.time(), time.monotonic()
            rc, out, err, timed_out = run_process(cmd, cwd=worktree, env=stage_env, timeout=a.timeout_s,
                                                  **({"scope": scope} if scope is not None else {}))
    except RunStopped:
        err = "[workcard] the run was stopped while this check waited for its turn\n"
    duration = round(time.monotonic() - started, 2)
    stopped = rc is None and not timed_out
    fresh = not stopped and report_path is not None and report_path.exists() and report_path.stat().st_mtime >= started_wall - 2
    report = testreports.parse(report_path) if fresh else None
    failures = report["failed"] if report else None
    source = "report" if report else None
    if failures is None and not stopped and not timed_out:
        named = failing_tests(out + err)
        if named:                                 # no report: the runner's own lines say which tests failed
            failures, source = named, "output"
    report_ok = report is not None and report["valid"]
    report_error = (report["error"] if report else "missing, stale or unreadable test report") if a.report else None
    new = None
    if timed_out or stopped or (a.report and not report_ok):
        status = "failed"
    elif failures and base is not None and source == "report":
        new = sorted(set(failures) - set(base.get("failures", [])))
        status = "no_new_failures" if not new else "failed"
    elif rc == 0 and not failures and ran_no_tests(out + err, report):
        status, no_tests = "failed", True
    elif rc == 0 and not failures:
        status = "passed"
    else:
        status = "failed"
    text = excerpt(out + err, 40) + (f"\n[workcard] timed out after {a.timeout_s}s; process tree killed" if timed_out else "")
    if no_tests:
        text += "\n[workcard] the command ran no tests, so it proves nothing: check the filter or the test file's name"
    if report_error and not stopped:
        text += f"\n[workcard] {report_error}"
    if waited:
        text += f"\n[workcard] waited {round(waited)}s for this machine's Unity slot before starting"
    return {"cmd": a.cmd, "status": status, "exit_code": rc, "duration_s": duration,
            "total": report["total"] if report else None,
            "passed": report["passed"] if report else None,
            "failed_count": report["failed_count"] if report else None,
            "report_valid": report_ok if a.report else None,
            "report_error": report_error, "timed_out": timed_out,
            "skipped": report["skipped"] if report else None, "failures": failures, "failures_source": source,
            "new_failures": new, "report_format": report["format"] if report else None,
            "waited_s": round(waited, 2) if waited else None, "stopped": stopped or None,
            "flaky": None, "reruns": 0, "tail": redact(text), "no_tests": no_tests, "output": out + err}


# pytest flags that make a second run a different, narrower selection (the cache of the first run's failures): a pass
# of that selection says nothing about the whole command.
CACHE_NARROWING = re.compile(r"(?:^|\s)(?:--lf|--ff|--sw|--last-failed|--failed-first|--stepwise(?:-skip)?|--lfnf(?:=\S+)?)(?=\s|$)")


def no_rerun_reason(cmd: str) -> str | None:
    m = CACHE_NARROWING.search(cmd or "")
    return f"`{m.group(0).strip()}` makes the second run a narrower selection" if m else None


def worktree_files(worktree: Path, ignore: list[str] | None = None) -> dict[str, str]:
    """{relative path: fingerprint} of what the check could have left behind: every untracked or changed file as git
    sees it (not ignored ones), each with its size and mtime; when `worktree` is not a git repository, every file
    under it. Declared report files are the one expected output and are left out."""
    skip = {p.replace("\\", "/").lstrip("./") for p in (ignore or []) if p}
    out: dict[str, str] = {}

    def stamp(rel: str) -> str:
        try:
            s = (Path(worktree) / rel).stat()
            return f"{s.st_size}:{s.st_mtime_ns}"
        except OSError:
            return "gone"
    try:
        p = run(["git", "status", "--porcelain", "--untracked-files=all", "--no-renames", "-z"], cwd=worktree, check=False)
        is_repo = p.returncode == 0
    except Exception:
        is_repo = False
    if is_repo:
        for entry in p.stdout.split("\0"):
            if len(entry) > 3:
                rel = entry[3:].replace("\\", "/")
                if rel not in skip:
                    out[rel] = entry[:2] + " " + stamp(rel)
        return out
    base = Path(worktree)
    for path in base.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(base).parts:
            rel = path.relative_to(base).as_posix()
            if rel not in skip:
                out[rel] = stamp(rel)
    return out


def ignored_files(worktree: Path) -> set[str] | None:
    """Files git ignores in the worktree (build output, caches), or None when it is not a git repository."""
    try:
        p = run(["git", "status", "--porcelain", "--ignored=traditional", "--untracked-files=all", "--no-renames", "-z"],
                cwd=worktree, check=False)
    except Exception:
        return None
    if p.returncode != 0:
        return None
    return {e[3:].replace("\\", "/") for e in p.stdout.split("\0") if e.startswith("!! ")}


def new_ignored(worktree: Path, before: set[str] | None) -> list[str]:
    """Ignored files the first attempt created (build output, caches, a golden file in a .gitignore'd folder).

    Any of them means no rerun (final reviews of #56): a test that writes its own expected file into an ignored folder
    passed on a rerun in the same worktree and failed on every clean checkout. Deleting them first is not safe: Git for
    Windows lists files behind a junction inside an ignored folder as worktree files, so a delete could reach outside
    the worktree. Nothing is deleted; without a rerun the check fails as it did before reruns existed. Ignored files
    that were there before the first attempt (an earlier build's bin/obj) may be rewritten by it and do not count."""
    if before is None:
        return []
    return sorted((ignored_files(worktree) or set()) - before)


def worktree_changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Paths that appeared, went or changed between two worktree_files snapshots."""
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


def can_rerun(st: dict) -> bool:
    """A failure worth one more try: named failing tests, not a timeout, a stop, an empty test selection or a report
    that could not be read (those are not flakes, and a rerun would prove nothing)."""
    return (st["status"] == "failed" and bool(st.get("failures")) and not st.get("timed_out") and not st.get("stopped")
            and not st.get("no_tests") and st.get("report_valid") is not False)


def with_rerun(first: dict, again: dict, redact=lambda s: s) -> dict:
    """The stage after a rerun of the whole command. A rerun that passes makes the check `flaky`: it counts as passed
    and names the tests that failed once (2026-11-08: #762 blocked for 30 minutes on one timing-sensitive test that
    passed on the next generation). A rerun that fails leaves the first failure as it was, with the rerun noted.

    The rerun is always the command exactly as written, never narrowed to the failed tests (review of #56): a test
    that fails only after another test leaked state passes alone, and a module that never collects (`ERROR file`
    without `::`) is never named, so a narrowed rerun verified cards that were red."""
    first_tests = list(first.get("failures") or [])
    how = "the whole command"
    out = {**first, "reruns": int(first.get("reruns") or 0) + 1, "rerun_cmd": first["cmd"],
           "duration_s": round((first.get("duration_s") or 0) + (again.get("duration_s") or 0), 2)}
    if again["status"] in GOOD:
        out.update(status="flaky", exit_code=again["exit_code"], first_exit_code=first["exit_code"],
                   flaky=first_tests, failures=[], new_failures=None,
                   tail=redact(f"[workcard] passed after a rerun: flaky {', '.join(first_tests)} "
                               f"(first run exit {first['exit_code']}; reran {how})\n--- first run ---\n"
                               + excerpt(first.get("output") or "", 20)))
    else:
        out.update(rerun_exit_code=again["exit_code"], rerun_failures=again.get("failures"),
                   tail=redact(first["tail"] + f"\n[workcard] the rerun of {how} failed too (exit {again['exit_code']})"
                               + (": " + ", ".join(again["failures"][:10]) if again.get("failures") else "")
                               + "\n--- rerun ---\n" + excerpt(again.get("output") or "", 12)))
    return out


def run_stages(acceptance, worktree: Path, env: dict, baselines: dict, redact=lambda s: s,
               skip_all: bool = False, scope=None, gate=None, rerun_failed: int = 0, keep_output: bool = False) -> list[dict]:
    """Run checks in order; stop at the first failure (the rest are `unrun`). With skip_all (an
    earlier stage such as the job itself failed) nothing runs and every check is `unrun`.

    `scope` (util.ProcessScope) lets the worker stop a check and its whole process tree from outside.
    `gate(check)` returns a context manager held while that check runs: a per-host limit on heavy checks
    (see resources.py). It yields the seconds waited, or None for a check no limit applies to; the time waited
    counts against neither the check's timeout nor its duration.
    `rerun_failed` (team `[defaults] rerun_failed`, 0 disables): a check that fails naming its failing tests runs
    again, whole and exactly as written, up to that many times, each inside what is left of the check's timeout. A
    rerun that passes records the check as `flaky` with the test names; one that fails leaves the failure. No rerun
    when the first attempt left any file behind or changed one (a self-written golden file would make the rerun
    pass and every clean checkout fail), nor for a command whose second run is a narrower selection (pytest
    --lf/--ff/--sw).
    `keep_output`: leave the raw `output` and `no_tests` on each stage for the caller to read and drop (mergegate.py)."""
    stages, failed_before = [], skip_all
    for a in acceptance:
        if failed_before:
            stages.append(_unrun(a.cmd))
            continue
        report_path = worktree / a.report if a.report else None
        base = baselines.get(a.cmd)
        reruns = max(0, int(rerun_failed or 0))
        before = worktree_files(worktree, [a.report] if a.report else []) if reruns else {}
        ignored_before = ignored_files(worktree) if reruns else None
        st = _attempt(a, a.cmd, worktree, env, base, redact, scope, gate, report_path)
        for _ in range(reruns):
            if not can_rerun(st):
                break
            why = no_rerun_reason(a.cmd)
            if why:
                st["tail"] += f"\n[workcard] not rerun: {why}"
                break
            # A test that writes its own expected file when it fails (pytest-regressions style) passes on the rerun and
            # fails on every clean checkout (re-check of #56). Nothing the first attempt left behind may feed the rerun.
            changed = worktree_changed(before, worktree_files(worktree, [a.report] if a.report else []))
            if changed:
                st["tail"] += ("\n[workcard] not rerun: the first attempt changed files: " + ", ".join(changed[:8])
                               + (f" (+{len(changed) - 8} more)" if len(changed) > 8 else "")
                               + "; a pass after that would not hold on a clean checkout")
                st["changed_files"] = changed
                break
            created = new_ignored(worktree, ignored_before)
            if created:
                st["tail"] += ("\n[workcard] not rerun: the first attempt created ignored files: " + ", ".join(created[:8])
                               + (f" (+{len(created) - 8} more)" if len(created) > 8 else "")
                               + "; a pass after that might not hold on a clean checkout")
                st["changed_files"] = created
                break
            remaining = int(a.timeout_s - (st.get("duration_s") or 0))     # the rerun lives inside the check's own budget
            if remaining < MIN_RERUN_SECONDS:
                st["tail"] += f"\n[workcard] not rerun: {remaining}s of the check's {a.timeout_s}s timeout left"
                break
            trial = a.model_copy(update={"timeout_s": remaining}) if hasattr(a, "model_copy") else a
            again = _attempt(trial, a.cmd, worktree, env, base, redact, scope, gate, report_path)
            st = with_rerun(st, again, redact)
        if not keep_output:
            st.pop("output", None)
            st.pop("no_tests", None)
        stages.append(st)
        failed_before = st["status"] not in GOOD
    return stages


def worktree_state(git, worktree: Path, tested_sha: str, ignore: list[str] | None = None) -> tuple[bool, str]:
    """Evidence stays valid only if nothing changed after testing. Declared test-report files are
    the one expected output and are not counted as changes."""
    head = git(worktree, "rev-parse", "HEAD").stdout.strip()
    skip = {p.replace("\\", "/").lstrip("./") for p in (ignore or [])}
    lines = git(worktree, "-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
    dirty = "\n".join(l for l in lines if l[3:].strip().strip('"').replace("\\", "/") not in skip).strip()
    if head != tested_sha:
        return False, f"HEAD moved from {tested_sha[:12]} to {head[:12]} after testing"
    if dirty:
        return False, "worktree changed after testing:\n" + tail(dirty, 10)
    return True, ""


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def evidence(tested_sha: str, base_sha: str, stages: list[dict], env: dict, artifacts: list[Path],
             valid: bool, invalid_reason: str = "", names: list[str] | None = None,
             skipped: list[dict] | None = None) -> dict:
    """The record of what was checked. `names`: the artifacts' names when they are not the files' own (a file a check
    left in a subfolder of the run's artifacts folder). `skipped`: files that were not published, and why."""
    named = zip(artifacts, names if names is not None else [Path(a).name for a in artifacts])
    out = {"tested_sha": tested_sha, "base_sha": base_sha, "at": iso(), "valid": valid,
           "invalid_reason": invalid_reason or None,
           "stages": [{k: v for k, v in s.items() if k != "tail"} for s in stages],
           "environment": env,
           "artifacts": [{"name": n, "sha256": sha256(Path(a))} for a, n in named if Path(a).is_file()]}
    if skipped:
        out["artifacts_skipped"] = list(skipped)
    return out


def baseline_records(repo: str, stages: list[dict], tested_sha: str, env: dict) -> dict:
    """{relative path: record} that make this run's failing tests the known baseline per command."""
    out = {}
    for s in stages:
        if (s["status"] in ("unrun", "flaky") or s["failures"] is None or s.get("failures_source") == "output"
                or s.get("report_valid") is False or s.get("timed_out") or s.get("stopped")):
            continue                          # a flaky stage proves nothing about what is known to fail
        out[f"baselines/{repo.replace('/', '__')}/{cmd_id(s['cmd'])}.json"] = {
            "command": s["cmd"], "commit": tested_sha, "environment": env, "failures": s["failures"], "at": iso()}
    return out


# What an agent transcript says when the agent's tools were refused (Claude Code's stream-json `permission_denials`,
# its refusal texts, Codex's sandbox). A run that ends blocked with these is a tooling failure, not a bad change.
REFUSALS = (r'"permission_denials"\s*:\s*\[\s*\{', r"requested permissions? to use", r"haven't granted it yet",
            r"permission to use \w+ .{0,200}has been denied", r"this command requires approval",
            r"was blocked\. For security", r"sandbox (?:denied|blocked)")


UNNAMED_REFUSAL = "a command needed approval (see agent.log)"


def refused_tools(text: str) -> list[str]:
    """The refused tools of an agent transcript as names a person can act on, deduplicated, in order:
    `Bash(python -I tools/x.py)` for a refused command, `mcp__foreman__foreman_done` for a refused MCP tool, and
    UNNAMED_REFUSAL when only refusals that name nothing were found (a "requires approval" result, a Codex sandbox
    message). 2026-11-08: the blocked reason quoted 80 characters of Claude Code's result JSON ("canonicalModel...")
    instead of what was refused. [] when nothing was."""
    named: list[tuple[str, str]] = []                    # (tool, command or "")
    loose: list[str] = []
    unparsed_denials = False
    for line in (text or "").splitlines():
        if not re.search(REFUSALS[0], line):
            continue
        try:
            ev = json.loads(line.strip())
        except ValueError:
            ev = None
        denials = ev.get("permission_denials") if isinstance(ev, dict) else None
        if not isinstance(denials, list):
            unparsed_denials = True
            continue
        for d in denials:
            if isinstance(d, dict):
                inp = d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}
                named.append((str(d.get("tool_name") or "a tool"), " ".join(str(inp.get("command") or "").split())))
    for pattern in REFUSALS[1:]:
        for m in re.finditer(pattern, text or "", re.I):
            window = (text or "")[max(0, m.start() - 80):m.end() + 120]
            tool = re.search(r"permissions? to use ([\w.:-]+)", window, re.I)
            if tool:
                named.append((tool.group(1).rstrip(",.:"), ""))
            else:
                loose.append(UNNAMED_REFUSAL)          # an excerpt here is raw JSON: say where to look instead
    if unparsed_denials and not named:
        loose.append(UNNAMED_REFUSAL)
    with_command = {t for t, c in named if c}
    out: list[str] = []
    for tool, cmd in named:
        label = f"{tool}({cmd[:160]})" if cmd else tool
        if (cmd or tool not in with_command) and label not in out:   # "Bash" alone adds nothing to "Bash(cmd)"
            out.append(label)
    return out + ([UNNAMED_REFUSAL] if loose and not out else [])


def is_report_tool(label: str) -> bool:
    """A Workcard report tool (foreman_done, _note, _checkpoint, _budget), under its MCP name or its bare name."""
    return label.rsplit("__", 1)[-1] in ("foreman_done", "foreman_note", "foreman_checkpoint", "foreman_budget")


def tooling_signals(text: str, limit: int = 3) -> list[str]:
    """Up to `limit` short excerpts of tool refusals in an agent transcript ([] when there are none)."""
    import re
    out = []
    for pattern in REFUSALS:
        for m in re.finditer(pattern, text or "", re.I):
            start = max(0, m.start() - 80)
            out.append(" ".join((text[start:m.end() + 120]).split())[:240])
            if len(out) >= limit:
                return out
    return out

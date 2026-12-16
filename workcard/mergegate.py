"""The affected-tests gate: every card's merged result runs the tests its change reaches, whatever the card's checks say.

    [merge]
    affected_tests = "pwsh build.ps1 test-changed -Base {base}"   # off unless set
    affected_tests_timeout_s = 5400                               # one run of the command (default 3600)
    affected_tests_complete = "test-changed: FAILED ("            # what the command prints when it ran to its end

2026-12-03: a card added sixteen achievements. Its checks were node-only, the C# test that counts achievements broke,
and both reviews and the merge queue passed. The merge queue reran only the checks written on the card.

The command runs after the card's own checks and the path checks, in the merge clone, with `{base}` replaced by the
commit the card was merged onto, so the diff the command sees is exactly the card's change. It is not run when the
card's own check (or a path check) was the same command without its `{base}` part and already passed there.

A failing test that also fails on the base does not stop the merge; only a newly failing one does. The base is
checked out in the same clone and the command runs there with `{base}` = the merged commit: the same diff read
backwards, so the same tests are selected. A test is excused only when it fails in two base runs out of two: one
that fails on the base some of the time is flaky, not known to fail (issue 125). Tests are compared by the names
verify.failing_tests reads, or the check's report. When the names do not tell the whole story, the failure
stops the merge as it is:

  - no test is named, the run timed out or was stopped, or so many tests failed that the list was cut;
  - the output also holds a failure that has no test name (a compile error, a crash: UNNAMED);
  - `affected_tests_complete` is set and the output does not contain it (the command gave up before its later suites);
  - the runners counted more failures than on the base (two tests with one name).

A newly failing test gets one rerun of the whole command on a clean checkout of the merged result, unless
`[defaults] rerun_failed = 0`: when nothing newly fails there, the stage is `flaky` and names the tests.
This gate excuses nothing the card itself declares: the card's own checks must still pass on the merged result."""
from __future__ import annotations

import re

from . import verify

TIMEOUT_S = 3600
KEYS = ("cmd", "target", "os", "timeout_s", "report", "unity")

# Failures a runner reports without naming a test. Next to named failures that all fail on the base, one of these would
# otherwise be excused with them.
UNNAMED = (
    re.compile(r"\berror (?:CS|MSB|NU|NETSDK|FS|BC)\d+\b"),                         # .NET build
    re.compile(r"\bBuild FAILED\b"),
    re.compile(r"test (?:run was|host process) (?:aborted|crashed)|Test Run Aborted", re.I),
    re.compile(r"^Unhandled exception\b", re.M),
    re.compile(r"^Traceback \(most recent call last\):", re.M),                         # a script, or unittest (unnamed)
    re.compile(r"^INTERNALERROR>|\bInterrupted: \d+ errors? during collection", re.M),  # pytest
    re.compile(r"\[(?:build|setup) failed\]|\berror: could not compile\b"),             # go, cargo
)
COUNTS = (
    re.compile(r"-\s+Failed:\s*(\d+),\s+Passed:"),                       # dotnet test
    re.compile(r"^(?:ℹ|#) fail (\d+)\s*$", re.M),                  # node --test
    re.compile(r"^=+.*?\b(\d+) failed\b.*=+\s*$", re.M),                # pytest
)


def check(cfg):
    """`[merge] affected_tests` as an Acceptance whose command may hold `{base}`, or None when it is off."""
    from .mergeq import settings
    from .taskspec import Acceptance
    st = settings(cfg)
    raw = st.get("affected_tests")
    if not raw or problems(st):
        return None
    spec = {"cmd": raw.strip()} if isinstance(raw, str) else dict(raw)
    spec.setdefault("timeout_s", int(st.get("affected_tests_timeout_s") or TIMEOUT_S))
    return Acceptance.model_validate(spec)


def problems(merge) -> list[str]:
    """What is wrong with the `[merge] affected_tests*` settings ([] when fine). A gate that is misspelt would be off
    without a word."""
    if not isinstance(merge, dict):
        return []
    from .taskspec import Acceptance
    out = []
    raw = merge.get("affected_tests")
    if raw is not None:
        where = "[merge] affected_tests"
        if not isinstance(raw, (str, dict)) or not raw or (isinstance(raw, str) and not raw.strip()):
            out.append(f"{where} must be a command, or a table with cmd, target or os")
        else:
            spec = {"cmd": raw} if isinstance(raw, str) else raw
            unknown = sorted(set(spec) - set(KEYS))
            if unknown:
                out.append(f"{where} has unknown key(s) {', '.join(unknown)}")
            else:
                try:
                    a = Acceptance.model_validate(spec)
                    written = [a.cmd] if a.cmd else list((a.os or {}).values())
                    if any(c and "{base}" not in c for c in written):
                        out.append(f"{where} needs {{base}} where the command takes the commit to compare with, e.g. "
                                   "\"pwsh build.ps1 test-changed -Base {base}\"")
                except Exception as e:
                    out.append(f"{where}: {str(e).splitlines()[-1] if str(e) else e}")
    t = merge.get("affected_tests_timeout_s")
    if t is not None and (isinstance(t, bool) or not isinstance(t, int) or t <= 0):
        out.append("[merge] affected_tests_timeout_s must be a whole number of seconds above 0")
    done = merge.get("affected_tests_complete")
    if done is not None and not (isinstance(done, str) and done.strip()):
        out.append("[merge] affected_tests_complete must be text the command prints when it ran to its end")
    return out


def same_command(template: str, ran: str) -> bool:
    """Whether `ran`, a check that ran on the merged result, is the gate's command: the same words once the part that
    names the base (`-Base {base}`, `--base={base}`) is left out."""
    plain = re.sub(r"\s+(?:--?[\w-]+(?:\s+|[=:]))?[\"']?\{base\}[\"']?", "", template)
    return " ".join(plain.split()) == " ".join((ran or "").split())


def failure_count(output: str) -> int:
    """How many failures the runners' own summary lines add up to (0 when no line says)."""
    return sum(int(m) for p in COUNTS for m in p.findall(output or ""))


def unclear(st: dict, complete: str | None = None) -> str:
    """Why this failed run's test names do not tell the whole story, or ""."""
    out = st.get("output") or ""
    if st.get("timed_out"):
        return "it timed out"
    if st.get("stopped"):
        return "it was stopped"
    if st.get("report_valid") is False:
        return "its report could not be read"
    if not st.get("failures"):
        return "it names no failing test"
    if len(st["failures"]) >= verify.MAX_FAILED_TESTS:
        return f"{verify.MAX_FAILED_TESTS} or more tests failed"
    if complete and complete not in out:
        return f"it ended before printing {complete!r}"
    hit = next((m.group(0).strip() for m in (p.search(out) for p in UNNAMED) if m), None)
    return f"it also failed without naming a test ({hit})" if hit else ""


class Gate:
    """One run of the gate for one merged result. `mq` is the MergeQueue."""

    def __init__(self, mq, clone, repo: str, gen_steps, env, scope, gate):
        self.mq, self.w, self.clone, self.repo = mq, mq.w, clone, repo
        self.gen_steps, self.env, self.scope, self.gate = gen_steps, env, scope, gate

    def git(self, *args, **kw):
        return self.mq._git(self.clone, *args, **kw)

    def run(self, ran: set) -> list[dict]:
        """[] when the gate is off or has nothing to do, else its one stage."""
        from .mergeq import settings
        spec = check(self.mq.cfg)
        if spec is None:
            return []
        resolved, missing = self.w._resolve([spec])
        if missing:
            return [{"cmd": spec.label, "status": "failed", "affected_tests": True, "exit_code": None, "duration_s": None,
                     "tail": f"no command for {self.w.platform}", "heavy": False,
                     "note": f"[merge] affected_tests: no command for {self.w.platform}"}]
        template = resolved[0]
        if "{base}" not in template.cmd:                 # a target's command is only known here
            return [{"cmd": template.cmd, "status": "failed", "affected_tests": True, "exit_code": None, "duration_s": None,
                     "tail": "the command has no {base}", "heavy": False,
                     "note": "[merge] affected_tests: the command has no {base}"}]
        if any(same_command(template.cmd, c) for c in ran):
            return []
        merged = self.git("rev-parse", "HEAD").stdout.strip()
        base = self.git("rev-parse", "HEAD^1").stdout.strip()
        self.mq.log(f"affected tests on the merged result {merged[:12]} (base {base[:12]})")
        st = self._judge(template, merged, base, settings(self.mq.cfg).get("affected_tests_complete"))
        st.pop("output", None)
        st.pop("no_tests", None)
        st.update(affected_tests=True, heavy=False)
        st.setdefault("note", "[merge] affected_tests")
        return [st]

    def _run(self, template, base: str) -> dict:
        a = template.model_copy(update={"cmd": template.cmd.replace("{base}", base)})
        try:                                             # a run may outlast the merge lease it was started under
            self.mq.control.renew_lease(f"merge/{self.repo.replace('/', '__')}", a.timeout_s + 600)
        except Exception as e:
            self.mq.log(f"merge lease not renewed: {type(e).__name__}: {e}")
        return verify.run_stages([a], self.clone, self.env, {}, self.w.redact, scope=self.scope, gate=self.gate,
                                 keep_output=True)[0]

    def _clean_checkout(self, sha: str) -> None:
        self.git("checkout", "-q", "-f", "-B", "fm-merge", sha)
        self.git("clean", "-qfdx", "-e", ".foreman")

    def _generate(self) -> bool:
        """The generate steps on a clean checkout (ignored outputs the tests read). False when one fails."""
        out = verify.run_stages(self.gen_steps, self.clone, self.env, {}, self.w.redact, scope=self.scope, gate=self.gate)
        return all(s["status"] in verify.GOOD for s in out)

    def _judge(self, template, merged: str, base: str, complete: str | None) -> dict:
        st = self._run(template, base)
        if st.get("no_tests"):                           # the change reaches no test: nothing to fail
            st.update(status="passed", note="[merge] affected_tests: the change selects no tests")
        if st["status"] in verify.GOOD:
            return st
        why = unclear(st, complete)
        if not why and self.git("status", "--porcelain", check=False).stdout.strip():
            why = "it changed files on the merged result"
        if why:
            return self._blocked(st, f"not compared with the base: {why}", st.get("failures") or [])
        try:
            return self._compare(st, template, merged, base, complete)
        finally:                                         # what is pushed is the commit that was tested
            self._clean_checkout(merged)

    def _compare(self, st: dict, template, merged: str, base: str, complete: str | None) -> dict:
        names = set(st["failures"])
        self._clean_checkout(base)
        self._generate()
        first = self._run(template, merged)
        known = names & set(first.get("failures") or [])
        count = failure_count(first.get("output"))
        shaky: set = set()
        if known:                                        # issue 125: failing once on the base is flaky, not excused
            again = self._run(template, merged)
            shaky = known - set(again.get("failures") or [])
            known -= shaky
            count = min(count, failure_count(again.get("output")))
        new = sorted(names - known)
        more = not new and failure_count(st["output"]) > count
        if not new and not more:
            return self._excused(st, known)
        if int(self.w.rerun_failed or 0) > 0:
            self._clean_checkout(merged)
            if self._generate():
                again = self._run(template, base)
                st["reruns"], st["duration_s"] = 1, round((st.get("duration_s") or 0) + (again.get("duration_s") or 0), 2)
                clear = again["status"] in verify.GOOD or (
                    not unclear(again, complete) and not set(again["failures"]) - known
                    and failure_count(again["output"]) <= count)
                if clear:
                    st = self._excused(st, known)
                    if new:
                        st.update(status="flaky", flaky=new, first_exit_code=st["exit_code"],
                                  note=f"[merge] affected_tests: passed on a rerun, flaky: {', '.join(new[:8])}")
                    return st
        if more:
            return self._blocked(st, "more failures than on the base, under the same test names", sorted(names))
        return self._blocked(st, "new failing tests: " + ", ".join(new[:10])
                             + (f" (+{len(new) - 10} more)" if len(new) > 10 else "")
                             + (f"; also failing on the base, so not counted: {', '.join(sorted(known)[:5])}" if known else "")
                             + (f"; fails on the base only some of the time: {', '.join(sorted(shaky)[:5])}" if shaky else ""), new)

    def _excused(self, st: dict, known: set) -> dict:
        st.update(status="no_new_failures", new_failures=[], base_failures=sorted(known),
                  note=f"[merge] affected_tests: only tests that also fail on the base: {', '.join(sorted(known)[:8])}")
        st["tail"] += f"\n[workcard] {st['note']}"
        return st

    def _blocked(self, st: dict, why: str, new: list[str]) -> dict:
        st.update(status="failed", new_failures=new, note=f"[merge] affected_tests: {why}")
        st["tail"] += f"\n[workcard] {st['note']}"
        return st


def failing_files(cfg, clone, stage: dict) -> list[str]:
    """The files of the newly failing tests, so a merge fix may edit them: those `[merge] test_scope` already lets every
    card edit are left out, since a path in a card's scope keeps other cards waiting."""
    from . import testscope
    from .mergeq import class_of, failing_test_files
    names = stage.get("new_failures") or []
    files = failing_test_files(clone, list(dict.fromkeys(class_of(n) for n in names)))
    return [f for f in files if not testscope.covers(cfg, f)]

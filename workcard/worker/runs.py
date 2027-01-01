"""One run of a card from start to verdict: preflight, the agent or job itself, the checks re-run on the exact commit, the evidence, and submitting the result.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import threading
import time
import unicodedata
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .. import names
from ..names import NOTE_PREFIXES
from .. import affected, approval, artifacts, config, limits, mandate, metrics, money, questions, risk, standing, state, studio, unitycache, verify
from .. import suspect, teamchecks, vendorhold
from .. import reposetup, testproof, testscope
from ..adapters import RunContext
from ..control import publish_claim
from ..ledger import Ledger, format_summary
from ..protocol import build_prompt
from ..queue import Issue
from ..resources import SLOT_HELD_ENV, has_caps, host_slot, unity_heavy
from ..runners import JobContext, get_runner
from ..taskspec import Acceptance, TaskCard, body_notes, platform_key
from ..util import (RUN_MARK_ENV, ProcessScope, RunStopped, excerpt, iso, kill_tree, match_any, read_json, run_mark, scopes_overlap, tail, write_json)
from .briefs import scoped_rules
from .common import (NOTES_COMMENT_CHARS, LandFirst, LeaseLost, PreflightFailed, Running, SKILL_MAX_CHARS, SetupFailed, SubmitFailed,
                     VendorLimited, _is_link, agent_text, fresh_dir, new_run_id)
from .session_results import names_missing_path


def _block_cause(no_change: bool, failing: list[dict], binary: list, bad_metrics: list[dict], valid: bool,
                 locked: list | tuple = ()) -> str | None:
    """The cause of a blocked agent run, as state.track_repeat compares it: the reason class and what failed. Failing
    check commands are named exactly as the card writes them, so the same check failing again is the same cause."""
    if no_change:
        return state.block_cause("no-changes")
    if failing:
        return state.block_cause("checks", [st["cmd"] for st in failing])
    if locked:
        return state.block_cause("forbidden", locked)
    if binary:
        return state.block_cause("binary", binary)
    if bad_metrics:
        return state.block_cause("metrics", [m["metric"] for m in bad_metrics])
    if not valid:
        return state.block_cause("evidence")
    return None


def locked_path(card, path: str) -> bool:
    """Whether the card's own `scope.forbid` locks this file. `allow_binary` exempts a path, as it does from the team's
    list (and as the ledger's warning to the agent does)."""
    forbid = list(getattr(card.scope, "forbid", None) or [])
    return bool(forbid) and match_any(path, forbid) and not match_any(path, list(getattr(card, "allow_binary", None) or []))


def locked_reason(files: list[str]) -> str:
    """Why a run that changed files its card locks is blocked, as `work why`, the comment and the next attempt read it."""
    if not files:
        return ""
    shown = ", ".join(files[:6]) + (f" and {len(files) - 6} more" if len(files) > 6 else "")
    return (f"the run changed files the card's scope.forbid locks: {shown}. Make the change without touching them; if they "
            "must change, take them out of scope.forbid and approve the edit, then work retry")


def scope_mismatch(card, dropped: list[str]) -> str:
    """The block reason when Workcard reverted every file the agent changed as out of scope and nothing was left, or "".
    2026-11-10b: a card filed with `--paths a,b,c` had one scope entry that matched nothing; the worker reverted all
    the agent's work and said "no changes", which sent people looking at the agent instead of the card."""
    if not dropped:
        return ""
    shown = ", ".join(dropped[:6]) + (f" and {len(dropped) - 6} more" if len(dropped) > 6 else "")
    if all(locked_path(card, p) for p in dropped):
        return (f"the run changed only files the card's scope.forbid locks, and Workcard reverted them: {shown}. Make the "
                "change without them, or take them out of scope.forbid and approve the edit, then work retry")
    scope = ", ".join(f"`{p}`" for p in card.scope.paths) or "(empty)"
    return (f"the card's scope matched none of the {len(dropped)} file(s) the agent changed: {scope} (Workcard reverted "
            f"them as out of scope: {shown}). Fix scope.paths (one entry per path; a comma is not a separator) and "
            "approve the edit, then work retry")


def flaky_checks(stages: list[dict]) -> list[dict]:
    """[{cmd, tests, first_exit_code, rerun_cmd}] for the checks of a run that passed only after a rerun."""
    return [{"cmd": st["cmd"], "tests": list(st.get("flaky") or []), "first_exit_code": st.get("first_exit_code"),
             "rerun_cmd": st.get("rerun_cmd")} for st in stages or [] if st.get("status") == "flaky"]


def integrates_upstream(card, r) -> bool:
    """True when the run merged (or was left to merge) upstream commits: their files are not churn to revert."""
    return bool(getattr(card, "integrates", None) or getattr(r, "integrated", None) or getattr(r, "unmerged", None))


def churn_paths(changed: list[tuple[str, str]], scope: list[str], keep: list[str], edited: list[str],
                locked=lambda path: False) -> list[tuple[str, str]]:
    """(status, path) changes outside `scope` and `keep` that the agent never edited (paths it reported through its hooks).
    A `locked` path (the card's `scope.forbid`) is outside the scope even where `scope` covers it."""
    # A Mac may write å as one character or as a + ring: one file, and the agent's own work must not be reverted over it.
    plain = lambda path: unicodedata.normalize("NFC", path)
    mine = {plain(e.replace("\\", "/").removeprefix("./")) for e in edited}
    out = []
    for status, path in changed:
        p = path.replace("\\", "/")
        # Nothing in the run folder is ever reverted: a revert there could overwrite the run's own records. A file the
        # repository tracks in that folder is still no free pass (issue 6): the agent is warned when it edits one
        # outside its scope (ledger._scope_msgs), and only edits the agent made itself are what this function spares.
        if names.in_run_folder(p) or (scope and match_any(p, scope) and not locked(p)) or match_any(p, keep):
            continue
        q = plain(p)
        if q in mine or any(m.endswith("/" + q) or q.endswith("/" + m) for m in mine):
            continue
        out.append((status, p))
    return out


class RunsMixin:
    """One run of a card from start to verdict: preflight, the agent or job itself, the checks re-run on the exact commit, the evidence, and submitting the result."""

    def _run_task(self, issue: Issue, card: TaskCard, r: Running) -> None:
        wt = led = None
        try:
            wt, branch, base_sha = self._worktree(issue, card, r)
            base_sha = self._build_on_accepted(issue, card, r, wt, base_sha)
            self._integrate(issue, card, r, wt)
            r.start_sha = self._git(wt, "rev-parse", "HEAD").stdout.strip() if r.integrated_shas else base_sha
            run_dir = wt / ".foreman"
            meta = {"key": issue.key, "title": issue.title, "run_id": r.run_id, "vendor": r.vendor,
                    "host": self.cfg.host, "branch": branch, "generation": r.generation, "base_sha": base_sha,
                    "code_repo": card.repo or issue.repo, "started_at": iso(),
                    # what `work ask` goes by (questions.py): how many questions this card has stopped on, of how many
                    "questions_asked": len(self.control.task(issue.key).get("questions") or []),
                    "max_questions": questions.max_questions(self.cfg)}
            led = Ledger.create(run_dir, self.effective_card(card), meta, measures=self._measures(r.vendor, r))
            r.run_dir = run_dir
            r.card_env = {"CARD": issue.key, "NUMBER": issue.number, "REPO": meta["code_repo"], "BRANCH": branch,
                          "GENERATION": r.generation, "RUN_ID": r.run_id, "BASE_SHA": base_sha, "RUN_DIR": run_dir}
            prev = self.control.latest_checkpoint(issue.key)
            r.card_digest = approval.digest(issue)          # the text this run follows (it was approved)
            if r.lost or not self.control.record_base(issue.key, r.run_id, r.generation, base_sha, r.card_digest) \
                    or not self.control.owns(issue.key, r.run_id, r.generation):
                raise LeaseLost()
            # The label and the comment are a projection of the claim, which the control repo already holds: a GitHub
            # error here must not end the run. 2026-11-25: #1553 crashed on `gh issue edit` at this line before its
            # agent had started and sat blocked for an hour. The reconciler projects the label on its next pass.
            try:
                self.queue.set_state(issue.repo, issue.number, "claimed")
                self._comment(issue.repo, issue.number,
                              f"Workcard: claimed by `{self.cfg.host}` using `{r.vendor}` (run `{r.run_id}`, "
                              f"generation {r.generation}, branch `{branch}`, base `{base_sha[:12]}`).")
            except Exception as e:
                self.log(self.redact(f"{issue.key}: could not publish the claim (the reconciler projects it): "
                                     f"{type(e).__name__}: {e}"))
            self._setup_run(r, wt, meta["code_repo"])
            if card.type == "agent" and self.preflight_enabled(card):
                self._preflight(issue, card, r, wt, base_sha)
            if card.type == "job":
                job = self._run_job(card, wt, run_dir, r)
            else:
                job = None
                extra = "\n\n".join(x for x in (r.built_on, r.integration, "" if getattr(self.adapters.get(r.vendor), "remote", False)
                                                 else reposetup.brief(self.setup_steps(meta["code_repo"])),
                                                 self._retry_context(issue),
                                                 self._skills_text(issue, card, wt), self._rules_text(card, wt)) if x)
                self._run_agent(issue, card, r, wt, run_dir, led,
                                build_prompt(led.meta, prev, body_notes(issue.body), extra,
                                             remote=bool(getattr(self._adapter_of(r), "remote", False))))
            self._finish(issue, card, r, wt, branch, base_sha, led, job)
        except LeaseLost:
            r.leftovers = "stopped"
            self.log(f"lost {issue.key}: generation {r.generation} (run {r.run_id}) is no longer current; "
                     f"stopping without touching GitHub")
            if not r.submitted:
                self._submit(issue, r, led, "blocked", {"blocked_reason": "lease lost"})
        except PreflightFailed as e:
            self._block_on_preflight(issue, card, r, led, e)
        except SetupFailed as e:
            self._block_on_setup(issue, card, r, led, wt, e)
        except VendorLimited as e:
            self._give_back_limited(issue, card, r, led, wt, e.hit)
        except LandFirst as e:
            self._give_back_to_land(issue, r, e)
        except SubmitFailed as e:
            self.log(f"{issue.key}: {e}; leaving the lease to expire so the run is retried (nothing published)")
        except Exception as e:
            import traceback
            r.leftovers = "crashed"
            what = f"{type(e).__name__}: {e}".rstrip(": ")
            where = "".join(traceback.format_exception(e)[-4:])
            self.log(self.redact(f"run {issue.key} crashed: {what}\n{where}"))
            if not r.submitted and self._submit(issue, r, led, "blocked", {
                    "blocked_reason": f"blocked: tooling: the run crashed on {self.cfg.host}: {what[:400]} (work retry; "
                                      "this attempt does not count toward max_attempts)",
                    "tooling": {"kind": "crash", "refusals": [], "reason": what[:400]},
                    "failed_checks": None}):                        # not a check failure: no automatic retry
                try:
                    self._comment(issue.repo, issue.number,
                                  f"Workcard: run `{r.run_id}` crashed on `{self.cfg.host}`:\n```\n{what}\n{tail(where, 6)}\n```")
                    self.queue.set_state(issue.repo, issue.number, "blocked")
                    r.final_state = "blocked"
                except Exception as e2:
                    self.log(f"could not publish the crash of {issue.key} (the reconciler will project it): {e2}")
                try:
                    self._triage_spent_tooling(issue, card, r, wt, what)
                except Exception as e2:
                    self.log(self.redact(f"{issue.key}: triage of the crash failed: {type(e2).__name__}: {e2}"))
        finally:
            r.procs.stop()                       # nothing started for this run outlives it on a crash
            if r.proc and r.proc.poll() is None:
                kill_tree(r.proc)
            if r.leftovers or r.lost:            # crashed or stopped: also what its finished commands left behind
                try:
                    self._leftovers(r, r.leftovers or "stopped")
                except Exception as e:
                    self.log(f"{issue.key}: could not look for leftover processes: {e}")
            with self.mu:
                self.running.pop(issue.key, None)
            self._kick_heartbeat()                   # the run ended: say so now
            if r.warm_slot is not None:
                slot = (card.repo or issue.repo, r.warm_slot)
                self._warm_taken.discard(slot)                           # keep the checkout warm ...
                if r.lost:                                                # ... unless it holds a stale generation's
                    self._warm_quarantine.add(slot)                       # work: never wipe that (restart clears)

    # -- the repository's setup steps (reposetup.py) --------------------------------------------------------------
    def setup_steps(self, repo: str) -> list[Acceptance]:
        """This machine's commands for the repo's `setup`; a step with no command for this OS is left out."""
        return self._resolve(reposetup.steps(self.cfg, repo))[0]

    def setup_checkout(self, repo: str, wt: Path, scope: ProcessScope, r: Running | None = None) -> dict | None:
        """Run the repo's setup in `wt`. None when it passed or there is none, else the stage that failed."""
        steps = self.setup_steps(repo)
        if not steps:
            return None
        started = time.monotonic()
        bad = reposetup.run(steps, wt, self.scrubbed_env(r), self._git, self.redact, scope,
                            log=lambda m: self.log(f"{r.key if r else repo}: {m}"))
        if bad is None:
            self.log(f"{r.key if r else repo}: set up in {time.monotonic() - started:.0f}s ({', '.join(a.cmd for a in steps)})")
        return bad

    def _setup_run(self, r: Running, wt: Path, code_repo: str) -> None:
        bad = self.setup_checkout(code_repo, wt, r.procs, r)
        if r.lost:
            raise LeaseLost()
        if bad:
            raise SetupFailed(bad)

    def _block_on_setup(self, issue: Issue, card: TaskCard, r: Running, led, wt: Path, e: SetupFailed) -> None:
        """Blocked as tooling: not counted toward max_attempts, and sent again by `_retry_tooling`, since a registry
        that did not answer is the usual cause."""
        reason = self.redact(reposetup.reason(e.stage, self.cfg.host))
        self.log(f"{issue.key}: {e}")
        if not self._submit(issue, r, led, "blocked", {
                "blocked_reason": reason, "failed_checks": None,
                "tooling": {"kind": "setup", "refusals": [], "reason": reason}}):
            return
        try:
            self._comment(issue.repo, issue.number, (
                f"### Workcard run `{r.run_id}` (generation {r.generation}): ❌ blocked before the agent started\n{reason}.\n\n"
                f"<details><summary>Output of <code>{e.stage['cmd']}</code></summary>\n\n```\n"
                f"{tail(e.stage.get('tail') or '', 30)}\n```\n</details>"))
            self.queue.set_state(issue.repo, issue.number, "blocked")
            r.final_state = "blocked"
        except Exception as e2:
            self.log(f"could not publish the failed setup of {issue.key} (the reconciler will project it): {e2}")
        try:
            self._triage_spent_tooling(issue, card, r, wt, reason)
        except Exception as e2:
            self.log(self.redact(f"{issue.key}: triage of the failed setup failed: {type(e2).__name__}: {e2}"))

    # -- pre-flight: a check that already fails on the base blocks the card before any tokens are spent -----------
    def preflight_enabled(self, card: TaskCard) -> bool:
        """`[defaults] preflight = true` in team.toml, or `preflight: true` on the card. Never for a correction or an
        integrator (their base is the thing under repair) nor a baseline run (it exists to record what fails)."""
        if card.fixes or card.corrects or card.integrates or card.baseline:
            return False
        if card.preflight is not None:
            return bool(card.preflight)
        return bool((self.cfg.defaults or {}).get("preflight", False))

    def _preflight(self, issue: Issue, card: TaskCard, r: Running, wt: Path, base_sha: str) -> list[dict]:
        """Run the generate steps and the checks on the untouched base, inside `[defaults] preflight_seconds`
        (default 180). A check that fails there cannot pass after the agent's work either (#266's `balance` could
        never pass on any branch), so the card blocks at once and names the check. Checks that take the Unity
        slot, time out or run out of the cap are inconclusive, not failures. Known failures (a baseline) count as
        passing, as they do for the real run. The worktree is restored to the base afterwards."""
        cap = float((self.cfg.defaults or {}).get("preflight_seconds", 180))
        code_repo = card.repo or issue.repo
        gen = self._resolve(self.generate_steps(card, list(card.scope.paths)))[0]
        checks, _ = self.resolve_checks(card)
        baselines = {a.cmd: verify.read_baseline(self.control.root, code_repo, a.cmd) for a in checks}
        started, stages, failing = time.monotonic(), [], None
        try:
            for a in [*gen, *checks]:
                remaining = cap - (time.monotonic() - started)
                if remaining <= 5:
                    break
                if a.unity:
                    continue                                   # never start the editor just to look at the base
                if names_missing_path(a.cmd or "", wt):
                    continue                                   # it checks a file the card creates: red on the base by design
                trial = a.model_copy(update={"timeout_s": int(min(a.timeout_s, remaining))})
                st = verify.run_stages([trial], wt, self.scrubbed_env(r, base_sha), {k: v for k, v in baselines.items() if v},
                                       self.redact, scope=r.procs, rerun_failed=self.rerun_failed)[0]
                st["phase"] = "preflight"
                stages.append(st)
                if r.lost:
                    raise LeaseLost()
                if st.get("timed_out") or st.get("stopped"):
                    break                                      # inconclusive: the real run decides
                if st["status"] not in verify.GOOD:
                    failing = st
                    break
        finally:
            self._git(wt, "reset", "-q", "--hard", base_sha, check=False)
            self._git(wt, "clean", "-qfd", "-e", ".foreman", check=False)
        self._evidence(r, wt, base_sha, issue.key, stages, "preflight")   # rides in the submit (suspect.py)
        if failing:
            raise PreflightFailed(failing, stages, base_sha)
        return stages

    def _block_on_preflight(self, issue: Issue, card: TaskCard, r: Running, led, e: PreflightFailed) -> None:
        reason = (f"pre-flight: `{e.stage['cmd']}` fails on the base commit {e.base_sha[:12]} before any change. "
                  f"Fix the base or the check; a card meant to fix this sets `preflight: false`.")
        failure = {"generation": r.generation, "run_id": r.run_id, "at": iso(), "vendor": r.vendor, "host": self.cfg.host,
                   "tested_sha": e.base_sha, "reason": reason,
                   "failing": [{"cmd": e.stage["cmd"], "status": e.stage["status"], "tail": tail(e.stage.get("tail") or "", 12)}],
                   "skipped": []}
        result = {"key": issue.key, "run_id": r.run_id, "generation": r.generation, "host": self.cfg.host,
                  "vendor": r.vendor, "type": card.type, "size": card.size, "ok": False, "state": "blocked",
                  "changed": False, "tested_sha": e.base_sha, "base_sha": e.base_sha, "stages": e.stages,
                  "acceptance": [{"cmd": st["cmd"], "ok": False, "status": st["status"], "tail": st["tail"]} for st in e.stages],
                  "evidence_valid": True, "usage": {}, "budget": {}, "cost_usd": 0.0, "agent_summary": "",
                  "preflight": True, "finished_at": iso()}
        if led is not None:
            write_json(led.dir / "result.json", result)
        # The agent never ran, so this says nothing about the card: it does not count toward max_attempts, and the
        # card goes back to ready by itself once the base branch moves past the red commit (_retry_base_red).
        # 2026-11-07: a harmless docker cleanup line failed `journey` on a fresh worktree and burned all 8 attempts
        # of three cards overnight while every worker sat idle.
        code_repo = card.repo or issue.repo
        if self._submit(issue, r, led, "blocked", {"blocked_reason": reason, "failed_checks": [e.stage["cmd"]],
                                                   "failure": failure,
                                                   "tooling": {"kind": "preflight", "reason": reason, "refusals": []},
                                                   "base_red": {"repo": code_repo, "sha": r.branch_head or e.base_sha,
                                                                "cmd": e.stage["cmd"], "at": iso()}}):
            self._comment(issue.repo, issue.number, self.redact(
                f"### Workcard run `{r.run_id}` (generation {r.generation}): ❌ blocked before the agent started\n"
                f"Host `{self.cfg.host}` · pre-flight on base `{e.base_sha[:12]}`\n\n{reason}\n\n"
                f"<details><summary>Failing output: <code>{e.stage['cmd']}</code></summary>\n\n```\n"
                f"{tail(e.stage.get('tail') or '', 30)}\n```\n</details>"))
            self.queue.set_state(issue.repo, issue.number, "blocked")
            r.final_state = "blocked"
        self.log(f"{issue.key}: {e}")

    def _retry_context(self, issue: Issue) -> str:
        """What the last attempt failed on, so a new generation corrects exactly that and nothing else."""
        try:
            last = (self.control.task(issue.key).get("failures") or [])[-1:]
        except Exception:
            return ""
        if not last:
            return ""
        f = last[0]
        lines = ["## Previous attempt failed", f"Generation {f.get('generation')} did not pass. Correct only what failed:"]
        for c in f.get("failing", []):
            lines += [f"- `{c['cmd']}` ({c['status']})"]
            if c.get("failures"):
                lines += ["  failing tests: " + ", ".join(f"`{t}`" for t in c["failures"][:10])]
            lines += ["```", excerpt(str(c.get("tail", "")), 14), "```"]
        if f.get("reason"):
            lines.append(f"Reason: {f['reason']}")
        guidance = self.control.task(issue.key).get("guidance")
        if guidance:
            lines += ["", "## Your team lead's guidance for this attempt", guidance]
        return "\n".join(lines)

    def _asked(self, issue, card, r, run_dir) -> dict | None:
        """The question a build agent ended its run with (`work ask`), or None. A link in the file's place is not
        read, and a question past `[cards] max_questions` is not acted on: the run is then verified like any other,
        so an agent cannot keep a card waiting by writing the file itself."""
        if card.type != "agent":
            return None
        path = Path(run_dir) / questions.FILE
        if _is_link(path) or not path.is_file():
            return None
        asked = questions.normalize(read_json(path, None))
        if asked is None:
            return None
        before, limit = len(self.control.task(issue.key).get("questions") or []), questions.max_questions(self.cfg)
        if before >= limit:
            self.log(f"{issue.key}: the agent asked a question, but the card has stopped on {before} already "
                     f"([cards] max_questions = {limit}); verifying what it left")
            return None
        return asked

    def _integration_checks(self, wt: Path, r: Running) -> list[dict]:
        """Synthetic failed checks for an integrator: a pin that never got merged, or conflict markers left in."""
        out = []
        for key, sha in r.unmerged:
            if self._git(wt, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode != 0:
                out.append(self._failed_stage("all pinned revisions are merged", f"{key} at {sha[:12]} is not in the result"))
        marks = self._git(wt, "grep", "--cached", "-l", "-E", "^(<<<<<<< |>>>>>>> )", check=False).stdout.split()
        unmerged = self._git(wt, "ls-files", "-u", check=False).stdout.split()
        files = sorted(set(marks) | {x for x in unmerged if "/" in x or "." in x})
        if files:
            out.append(self._failed_stage("no unresolved merge conflicts",
                                          "conflict markers or unmerged paths in: " + ", ".join(files[:20])))
        return out

    @staticmethod
    def _failed_stage(cmd: str, tail_text: str) -> dict:
        return {"cmd": cmd, "status": "failed", "exit_code": 1, "duration_s": 0.0, "total": None, "passed": None,
                "failed_count": None, "skipped": None, "failures": None, "new_failures": None, "report_format": None,
                "report_valid": None, "report_error": None, "timed_out": False, "tail": tail_text}

    def _submit(self, issue: Issue, r: Running, led, new_state: str, fields: dict) -> bool | None:
        """Submit to the control repo (CAS on run id + generation). True: authoritative. False: we
        lost the task (result kept as stale). None: the control repo could not be reached after
        retries; the outcome is unknown, so nothing is downgraded or published.

        A finished run is kept and its submit tried again for as long as the lease can still be ours: the run's
        worktree and result stay where they are, the heartbeat thread keeps renewing the lease, and the waits grow from
        5 s to 30 s until `lease_ttl_seconds` less a minute has passed (at least three tries). It stops early once the
        heartbeat reports the lease lost. 2026-11-24: three tries in 19 seconds against a control clone that was locked
        for eight minutes threw away #1247's finished run; the card was built a second time from nothing."""
        ok = None
        patience = max(30.0, float(self.cfg.lease_ttl_seconds) - 60)
        started, waited, attempt = time.monotonic(), 0.0, 0
        while True:
            attempt += 1
            try:
                ok = self.control.submit(issue.key, r.run_id, r.generation, led.dir if led else r.run_dir,
                                         new_state, fields, self._spend(r, led), extra=r.extra)
                break
            except Exception as e:
                wait = float(min(5 * attempt, 30))
                spent = max(waited, time.monotonic() - started)
                if attempt >= 3 and (r.lost or spent + wait > patience):
                    self.log(f"submit of {issue.key} failed (attempt {attempt}, {spent:.0f} s); giving up: {e}")
                    break
                self.log(f"submit of {issue.key} failed (attempt {attempt}); the finished run is kept, "
                         f"trying again in {wait:.0f} s: {e}")
                time.sleep(wait)
                waited += wait
        if ok is None:
            return None
        r.submitted = True
        if not ok:
            r.lost = True
            self.log(f"lost {issue.key}: generation {r.generation} no longer holds the lease; its result is kept as stale")
        else:
            self._judge_hosts([k for k in r.extra if k.startswith(suspect.DIR + "/")])
        return ok

    # -- suspect hosts (suspect.py, #68) --------------------------------------------------------------------------
    def _evidence(self, r: "Running | None", wt, sha: str, key: str, stages: list[dict], kind: str,
                  run_id: str | None = None) -> tuple[str, dict] | None:
        """This machine's conclusive check results on `sha`'s tree as a control-repo record. With a run it joins the
        run's submit (r.extra: no commit of its own). Never raises: the evidence is a second opinion, not the work."""
        try:
            tree = self._git(wt, "rev-parse", f"{sha}^{{tree}}", check=False).stdout.strip()
            made = suspect.entry(self.cfg.host, key, run_id or (r.run_id if r else "merge"), sha, tree, stages, kind)
            if made and r is not None:
                r.extra[made[0]] = made[1]
            return made
        except Exception as e:
            self.log(f"could not record the check evidence of {key}: {type(e).__name__}: {e}")
            return None

    def _judge_hosts(self, rels: list[str]) -> None:
        """After a push that added check records: a disagreement with another host, or a pass that clears this host,
        changes hostchecks/suspects.json in one more push (only then)."""
        by_tree: dict[str, list[str]] = {}
        for rel in rels:
            parts = rel.split("/")
            if len(parts) == 3:
                by_tree.setdefault(parts[1], []).append(rel)
        for tree, group in by_tree.items():
            try:
                if suspect.would_change(self.control.root, tree, group):
                    self.control.transact(lambda root, t=tree, g=group: suspect.judge(root, t, g),
                                          f"suspect hosts after tree {tree[:12]}")
                    self._log_suspects()
            except Exception as e:
                self.log(f"could not judge the check evidence on tree {tree[:12]}: {type(e).__name__}: {e}")

    def _note_checks(self, clone, sha: str, key: str, stages: list[dict], kind: str) -> None:
        """The merge queue's checks on the merged result: recorded (one push) only when they can matter
        (suspect.worth_recording), and judged in the same push."""
        made = self._evidence(None, clone, sha, key, stages, kind, run_id=f"{kind}-{new_run_id(self.cfg.host)}")
        if not made:
            return
        rel, data = made
        try:
            if not suspect.worth_recording(self.control.root, self.cfg.host, rel, data):
                return

            def mutate(root):
                write_json(root / rel, data)
                suspect.judge(root, data["tree"], [rel])
            self.control.transact(mutate, f"check evidence {key} on tree {data['tree'][:12]}")
            self._log_suspects()
        except Exception as e:
            self.log(f"could not record the merge check evidence of {key}: {type(e).__name__}: {e}")

    def _log_suspects(self) -> None:
        now_marked = {(h, c) for h, caps in suspect.marks(self.control.root).items() for c, m in caps.items()
                      if isinstance(m, dict) and m.get("marked_at")}
        before = getattr(self, "_suspects_said", None) or set()
        for h, c in sorted(now_marked - before):
            self.log(f"host {h} is now suspect for {c}: its checks fail where other hosts pass the same code "
                     f"(work doctor; work doctor --clear-suspect {h}:{c})")
        for h, c in sorted(before - now_marked):
            self.log(f"host {h} is no longer suspect for {c}")
        self._suspects_said = now_marked
        self._kick_heartbeat()

    def _suspect_reason(self, card: TaskCard) -> str:
        """Why this machine may not take the card: it is marked suspect for a capability the card needs ("" if not)."""
        try:
            mine = suspect.marked(self.control.root, self.cfg.host)
        except Exception:
            return ""
        if not mine:
            return ""
        checks, _ = self.resolve_checks(card)
        steps = [*checks, *self._resolve(self.generate_steps(card))[0]]
        needed = {*card.requires.caps, *self.implied_caps(card),
                  *(c for c in (suspect.check_cap(a.cmd or "", bool(a.unity)) for a in steps) if c)}
        if card.type == "job" and card.job:
            needed.add(card.job.runner)
        for cap, m in sorted(mine.items()):
            if any(has_caps([n], [cap]) or has_caps([cap], [n]) for n in needed):
                return (f"This machine is suspect for {cap}: {suspect.describe(m)}. Cards that need {cap} go to other "
                        f"machines (once it is fixed: work doctor --clear-suspect {self.cfg.host}:{cap}).")
        return ""

    def team_of(self, issue, card) -> "studio.Team | None":
        return studio.team_for(self.cfg, getattr(issue, "labels", []), card)

    def skill_names(self, issue, card) -> list[str]:
        if card.skills:
            return list(card.skills)
        team = self.team_of(issue, card)
        return list(team.skills) if team else []

    def _skills_text(self, issue, card, wt: Path, base: str | None = None) -> str:
        """The skills this task uses, inlined from the code repo at its base commit, so every vendor (local or
        cloud) follows the same procedure. A missing skill is named, never silently skipped. A builder's worktree is
        at that commit when it starts; for a session that judges the finished work give `base`, and the skills are
        read as committed there, not as the build left them (`_committed_text`)."""
        names = self.skill_names(issue, card)
        if not names:
            return ""
        parts, missing = [], []
        for n in names:
            if base:
                text = self._committed_text(wt, base, f".claude/skills/{n}/SKILL.md")
            else:
                try:
                    text = (Path(wt) / ".claude" / "skills" / n / "SKILL.md").read_text(encoding="utf-8")
                except OSError:
                    text = None
            if text is None:
                missing.append(n)
                continue
            parts.append(f"### Skill: {n}\n\n{text[:SKILL_MAX_CHARS]}"
                         + ("\n\n[workcard] skill truncated" if len(text) > SKILL_MAX_CHARS else ""))
        team = self.team_of(issue, card)
        head = "## Skills for this task" + (f" ({team.name} team)" if team else "")
        if missing:
            parts.append("[workcard] skills named for this task but not in the repo: " + ", ".join(missing))
        return head + "\n\nFollow these procedures; they are how this studio does this kind of work.\n\n" + "\n\n".join(parts)

    def _rules_text(self, card, wt: Path) -> str:
        """The repo's scoped rules (`.claude/rules/*.md` with a `paths:` front matter) whose paths touch the card's
        scope, inlined so Codex and cloud sessions read what Claude Code loads by path filter on its own."""
        texts = scoped_rules(Path(wt), list(card.scope.paths))
        held = self._standing(card)
        if not texts:
            return held
        return "\n\n".join(x for x in (held, "## Repository rules for your scope\n\nThese are the repository's own rules "
                                         "for the files this card touches; they bind every vendor.\n\n"
                                         + "\n\n".join(f"### {n}\n\n{t}" for n, t in texts)) if x)

    def _standing(self, card, team=None) -> str:
        """The owner's standing rules that reach this card (standing.py); "" when none do or they cannot be read."""
        try:
            return standing.text(self.cfg, card, getattr(team, "id", None) or card.team, self.control.root)
        except Exception:
            return ""

    @property
    def platform(self) -> str:
        return platform_key()

    @property
    def derived(self) -> list[str]:
        """Generated outputs (team `[defaults] derived`): rewritten by `generate`, not owned by any task."""
        return list((self.cfg.defaults or {}).get("derived") or [])

    @property
    def rerun_failed(self) -> int:
        """`[defaults] rerun_failed` (default 1, 0 disables): how many times a check that fails naming its tests runs
        again before it blocks the card (verify.run_stages). 2026-11-08: #762 lost 30 minutes to one timing-sensitive
        test that failed once and passed on the next generation."""
        try:
            return max(0, int((self.cfg.defaults or {}).get("rerun_failed", 1)))
        except (TypeError, ValueError):
            return 1

    def claim_scope(self, card: TaskCard) -> list[str]:
        """The scope that reserves files: generated outputs are left out, so every content task that
        regenerates the same aggregate file does not serialize behind the others."""
        own = [p for p in card.scope.paths if not match_any(p, self.derived)]
        return own or list(card.scope.paths)

    def _resolve(self, items) -> tuple[list[Acceptance], list[str]]:
        targets = (self.cfg.defaults or {}).get("targets") or {}
        out, missing = [], []
        for a in items:
            cmd = a.resolve(self.platform, targets)
            if cmd is None:
                missing.append(a.label)
            else:
                out.append(Acceptance(cmd=cmd, timeout_s=a.timeout_s, report=a.report,
                                      unity=True if unity_heavy(self.cfg, cmd, a.target, a.unity) else None))
        return out, missing

    def team_checks(self, card: TaskCard, changed: list[str] | None = None) -> list[Acceptance]:
        """`[defaults] checks` that apply to this card (teamchecks.py): by the files a commit changed when there is
        one, by the card's scope before that."""
        return teamchecks.for_scope(self.cfg, card) if changed is None else teamchecks.for_changes(self.cfg, card, changed)

    def team_commands(self, card: TaskCard, changed: list[str] | None = None) -> set[str]:
        """The commands, on this machine, of the team checks that run for this card and are not one of its own."""
        own = {a.cmd for a in self._resolve(card.acceptance)[0]}
        return {a.cmd for a in self._resolve(self.team_checks(card, changed))[0]} - own

    def resolve_checks(self, card: TaskCard, changed: list[str] | None = None) -> tuple[list[Acceptance], list[str]]:
        """This machine's commands for the card's checks and generate steps, and the labels of any that
        have no command on this OS (then the machine must not take the card). The team's checks for the card follow
        the card's own; one whose command the card already has runs once. `changed`: the files of the commit being
        checked, which decide the team's checks then (team_checks)."""
        checks, missing = self._resolve(card.acceptance)
        team, missing_team = self._resolve(self.team_checks(card, changed))
        seen = {a.cmd for a in checks}
        for a in team:
            if a.cmd not in seen:
                seen.add(a.cmd)
                checks.append(a)
        missing = missing + missing_team
        _, missing_gen = self._resolve(self.generate_steps(card))
        return checks, missing + missing_gen

    def generate_steps(self, card: TaskCard, paths: list[str] | None = None) -> list[Acceptance]:
        """The card's generate steps (else the team's). With `paths` (the card's scope plus what the run changed),
        a step that names `when` globs runs only if one of them is touched: regenerating content on a run that
        edited one test file costs the same ten seconds as on a content card, sixty times a day."""
        if card.generate:
            steps = list(card.generate)
        else:
            team = (self.cfg.defaults or {}).get("generate") or []
            steps = [Acceptance.model_validate({"cmd": g} if isinstance(g, str) else g) for g in team]
        if paths is None:
            return steps
        paths = [p.replace("\\", "/") for p in paths]
        return [s for s in steps if not s.when
                or scopes_overlap(list(s.when), paths) or any(match_any(p, list(s.when)) for p in paths)]

    def _touched(self, wt: Path, base_sha: str) -> list[str]:
        """Files this run has changed so far: committed on the branch, staged, unstaged or new (both sides of a move)."""
        committed = affected.changed_paths(self._git, wt, base_sha, "HEAD") or []
        pending = [l[3:] for l in self._git(wt, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                                            check=False).stdout.split("\0")
                   if not (l.startswith("??") and names.in_run_folder(l[3:]))]                      # the run's own files
        return [p.replace("\\", "/") for p in [*committed, *pending] if p]

    def effective_card(self, card: TaskCard) -> dict:
        """The card as agents and hooks see it: the team's binary-safe forbid list is added to the
        card's own, `allow_binary` paths are exempt, checks are this machine's commands, and generated
        outputs are marked so edits there are not reported as out of scope."""
        d = card.model_dump(exclude_none=True)
        team_forbid = (self.cfg.defaults or {}).get("forbid", [])
        d["scope"]["forbid"] = list(dict.fromkeys([*d["scope"].get("forbid", []), *team_forbid]))
        d["scope"]["allow"] = list(card.allow_binary)
        d["scope"]["derived"] = self.derived
        d["scope"].update(testscope.scope_fields(self.cfg, card))
        d["acceptance"] = [a.model_dump(exclude_none=True) for a in self.resolve_checks(card)[0]]
        team = sorted(self.team_commands(card))
        if team:                                       # the agent runs them itself too; this says whose they are
            d["team_checks"] = team
        gen = self._resolve(self.generate_steps(card))[0]
        if gen:
            d["generate"] = [a.model_dump(exclude_none=True) for a in gen]
        else:
            d.pop("generate", None)
        return d

    @staticmethod
    def _session_card_env(r) -> dict:
        """The card's context for the build session, under the first names (Adapter.env gives the process both). The run
        folder is the adapter's to set, and there is no tested commit while the agent works."""
        return {names.OLD_ENV_PREFIX + k: str(v) for k, v in (getattr(r, "card_env", None) or {}).items()
                if k not in ("RUN_DIR", "TESTED_SHA")}

    def _run_agent(self, issue, card, r, wt, run_dir, led, prompt) -> None:
        adapter = self._adapter_of(r)
        if getattr(adapter, "remote", False):
            return self._run_cloud(issue, card, r, wt, run_dir, led, prompt, adapter)
        (run_dir / "TASK.md").write_text(prompt, encoding="utf-8")
        ctx = RunContext(issue.key, wt, run_dir, prompt, led, run_dir / "agent.log",
                         env={**names.both(RUN_MARK_ENV, run_mark(self.cfg.home, r.run_id)), **self._tool_env(),
                              **self._session_card_env(r)},
                         private_dir=self._private_dir(issue.key, r.run_id))
        adapter.prepare(ctx)
        tree = None
        try:
            r.proc = adapter.launch(ctx)
            tree = r.procs.adopt(r.proc)
            threading.Thread(target=self._backstop, args=(card, r, led), daemon=True).start()
            adapter.consume(r.proc, ctx)
            code = r.proc.returncode
            closed = ctx.parse.get("stdin_closed")
            if (code not in (0, None) or closed) and not r.lost:
                r.agent_exit = {"code": code, "tail": self._log_tail(run_dir / "agent.log")}
                if closed:                          # the CLI never took the prompt: _tooling_cause names the fix
                    r.agent_exit["stdin_closed"] = closed
        finally:
            if r.proc and r.proc.poll() is None:     # never leave an agent editing an abandoned worktree
                r.procs.kill_all()
                kill_tree(r.proc)
            if tree:
                r.procs.forget(tree)
        if r.lost:
            raise LeaseLost()
        hit = self._limit_hit(run_dir, r.vendor, code)
        if hit and not (run_dir / "done.json").exists():   # the vendor refused the session: not this card's failure
            raise VendorLimited(hit)                 # (an agent that had declared the work done is verified as usual)

    def _run_cloud(self, issue, card, r, wt, run_dir, led, prompt, adapter) -> None:
        """Hand the task to a cloud session and wait for its pushed result (see adapters/cloud.py). The
        worker keeps the lease meanwhile; the result is verified here like any local agent's work."""
        from ..adapters import cloud
        branch = self._git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        base = self._git(wt, "rev-parse", "HEAD").stdout.strip()
        handoff = f"{branch}-agent"
        checks = [a.cmd for a in self.resolve_checks(card)[0]]
        brief = prompt + cloud.cloud_protocol(handoff, r.run_id, checks)
        (run_dir / "TASK.md").write_text(brief, encoding="utf-8")
        (wt / cloud.TASK_FILE).write_text(brief, encoding="utf-8")
        self._git(wt, "checkout", "-q", "-B", handoff)
        self._git(wt, "add", "--", cloud.TASK_FILE)
        self._commit(wt, f"fm #{issue.number}: task brief for a cloud session\n\nForeman-Run: {r.run_id}")
        push = self._git(wt, "push", "-q", "-f", "origin", f"HEAD:refs/heads/{handoff}", check=False)
        if push.returncode != 0:
            self._git(wt, "checkout", "-q", "-B", branch, base)
            r.agent_exit = {"code": push.returncode, "tail": "could not push the handoff branch: "
                            + self.redact(tail(push.stderr, 4))}
            return
        brief_sha = self._git(wt, "rev-parse", "HEAD").stdout.strip()
        ctx = RunContext(issue.key, wt, run_dir, brief, led, run_dir / "agent.log",
                         env={**self._session_card_env(r), "FOREMAN_RUN_ID": r.run_id, "FOREMAN_HANDOFF": handoff,
                              "FOREMAN_REPO": card.repo or issue.repo, "FOREMAN_HOME": str(self.cfg.home)})
        # ctx.env uses the first names inside the worker; the agent's process gets both (Adapter.env, names.both)
        result_sha, reason = None, ""
        try:
            started = adapter.start(ctx, on_proc=lambda p: setattr(r, "proc", p))
            if started["code"] not in (0, None):
                r.agent_exit = {"code": started["code"],
                                "tail": started["tail"] or self._log_tail(run_dir / "agent.log")}
                return
            session = ctx.env.get("FOREMAN_SESSION")
            if session and not r.lost:
                self._comment(issue.repo, issue.number, f"Workcard: run `{r.run_id}` handed to a cloud session "
                                                        f"({session}) on branch `{handoff}`.")
            result_sha, reason = self._wait_for_cloud(card, r, wt, led, handoff, brief_sha, adapter, ctx)
        finally:
            self._take_cloud_result(wt, branch, base, result_sha, cloud.TASK_FILE)
        if r.lost:
            raise LeaseLost()
        if reason:
            r.agent_exit = {"code": None, "tail": reason}

    def _wait_for_cloud(self, card, r, wt, led, handoff, brief_sha, adapter, ctx=None) -> tuple[str | None, str]:
        """(result commit, problem). Looks on the handoff branch, and now and then on every branch (some
        sessions push to a branch of their own). Stops at the backstop, a lost lease or a STOP request."""
        from ..adapters import cloud
        limit = card.budget.minutes * 60 * (self.cfg.backstop_factor or 3) + self.cfg.backstop_grace_seconds
        marks = (cloud.done_trailer(r.run_id), cloud.blocked_trailer(r.run_id))
        polls, last_seen, ended = 0, "", None
        while not r.lost and not (led.dir / "STOP").exists():
            # adapters that can see the session (Managed Agents) report when it ended or failed
            status, detail = adapter.check(ctx) if ctx is not None and hasattr(adapter, "check") else ("running", "")
            refs = [f"+refs/heads/{handoff}:refs/remotes/origin/{handoff}"]
            if status != "running" or (polls and adapter.full_fetch_every and polls % adapter.full_fetch_every == 0):
                refs = ["+refs/heads/*:refs/remotes/origin/*"]
            self._git(wt, "fetch", "-q", "origin", *refs, check=False)
            for mark in marks:
                found = self._git(wt, "log", "--remotes=origin", f"--grep={mark}", "--fixed-strings",
                                  "--format=%H", "-1", check=False).stdout.strip()
                if found and self._git(wt, "merge-base", "--is-ancestor", brief_sha, found, check=False).returncode == 0:
                    led.record("cloud_result", sha=found, marker=mark.split(":")[0])
                    body = self._git(wt, "log", "-1", "--format=%B", found).stdout
                    summary = cloud.summary(body, mark)
                    write_json(led.dir / "done.json", {"summary": summary})
                    if mark == marks[0]:
                        return found, ""
                    # not verified on the session's own say-so; its partial work stays on the branch for you
                    return None, f"the cloud session reported it is blocked ({found[:12]} on `{handoff}`): {summary}"
            head = self._git(wt, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{handoff}", check=False).stdout.strip()
            if head and head != brief_sha:
                last_seen = head
            if status != "running":                      # searched everything once more: no marked commit
                ended = f"{detail} without pushing a commit marked `{marks[0]}`" if status == "ended" else detail
                led.record("cloud_status", status=status, msg=detail)
                return None, ended + (f"; its latest push {last_seen[:12]} is on `{handoff}`" if last_seen else "")
            if time.monotonic() - r.started > limit:
                # the session may still be working: a snapshot of a moving branch is not a result
                led.record("backstop", msg=f"cloud session gave no {marks[0].split(':')[0]} within {int(limit)}s")
                return None, (f"the cloud session did not push a commit marked `{marks[0]}` within "
                              f"{max(1, int(limit // 60))} min (backstop)"
                              + (f"; its latest push {last_seen[:12]} is on `{handoff}`" if last_seen else ""))
            polls += 1
            deadline = time.monotonic() + adapter.poll_seconds
            while time.monotonic() < deadline and not r.lost and not (led.dir / "STOP").exists():
                time.sleep(min(1.0, adapter.poll_seconds))
        return None, "stopped before the cloud session finished"

    def _take_cloud_result(self, wt, branch, base, result_sha, task_file) -> None:
        """Back on the task branch at the base, with the session's tree (minus the brief) as uncommitted
        changes: _finish then generates, commits once and verifies, the same as for a local agent."""
        if result_sha:
            self._git(wt, "checkout", "-q", "-f", "-B", branch, result_sha)
            self._git(wt, "reset", "-q", "--soft", base)
        else:
            self._git(wt, "checkout", "-q", "-f", "-B", branch, base)
        self._git(wt, "rm", "-q", "--cached", "--ignore-unmatch", "--", task_file, check=False)
        (wt / task_file).unlink(missing_ok=True)

    @staticmethod
    def _log_tail(path: Path, lines: int = 8) -> str:
        try:
            return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])[-800:]
        except OSError:
            return ""

    def _backstop(self, card: TaskCard, r: Running, led: Ledger) -> None:
        if not self.cfg.backstop_factor:
            return
        limit = card.budget.minutes * 60 * self.cfg.backstop_factor
        while r.proc and r.proc.poll() is None and not r.lost:
            elapsed = time.monotonic() - r.started
            if elapsed > limit and not led.stop_requested():
                (led.dir / "STOP").write_text(iso(), encoding="utf-8")
                led.record("backstop", msg=f"elapsed {int(elapsed)}s > {int(limit)}s; asked agent to wrap up")
                self.log(f"backstop: {r.key} asked to checkpoint and stop")
            if elapsed > limit + self.cfg.backstop_grace_seconds:
                led.record("backstop", msg="grace period over; terminated")
                self.log(f"backstop: {r.key} terminated")
                r.procs.kill_all()
                kill_tree(r.proc)
                return
            time.sleep(1)

    def _tools_for(self, card) -> dict:
        """`unity` / `blender` resolve to the installed version the card asks for, e.g. requires
        caps [unity-6000.0] picks tools["unity-6000.0.23f1"] when several editors are installed."""
        from .. import detect
        table = detect.tools(self.cfg)
        tools = dict(table)
        for cap in card.requires.caps:
            base = cap.split("-", 1)[0]
            match = [name for name in table if name == cap or name.startswith(cap + ".") or name.startswith(cap + "-")]
            if match:
                tools[base] = table[detect.newest(match)]       # by version: as text 6000.0.9f1 is after 6000.0.23f1
        return tools

    def _run_job(self, card, wt, run_dir, r: Running | None = None):
        runner = get_runner(card.job.runner)
        timeout = card.budget.minutes * 60 * (self.cfg.backstop_factor or 1) or None
        scope = r.procs if r else ProcessScope()
        env = self.scrubbed_env(r)
        ctx = JobContext(wt, run_dir / "artifacts", card.job.args, self._tools_for(card),
                         run_dir / "job.log", timeout, self.caps, env=env,
                         settings=dict(self.cfg.unity or {}) if runner.name == "unity" else {}, scope=scope)
        command = card.job.args.get("cmd") if runner.name == "shell" else None
        text = " ".join(map(str, command)) if isinstance(command, list) else str(command or "")
        if runner.name != "unity" and not (text and unity_heavy(self.cfg, text)):
            return runner.run(ctx)
        try:                                     # a Unity job shares the limit with Unity-heavy checks
            with self._unity_slot(scope, f"{card.job.runner} job {text}".strip()):
                env.update(names.both(SLOT_HELD_ENV, "1"))
                if r:
                    self._prepare_library(card, r, wt)
                result = runner.run(ctx)
                if r and result.ok:
                    r.unity_job_ok = True
                return result
        except RunStopped:
            raise LeaseLost() from None

    def _unity_slot(self, scope: ProcessScope, what: str):
        return host_slot(self.cfg.home, "unity", self.cfg.slots.get("unity", 1), stopped=lambda: scope.stopped,
                         on_wait=lambda: self.log(f"waiting for this machine's Unity slot: {what[:160]}"))

    def _check_gate(self, scope: ProcessScope, before_unity=None):
        """For verify.run_stages: a Unity-heavy check runs under this machine's Unity slot. `before_unity` runs once
        the slot is held; the time it takes counts against neither the check's timeout nor its duration."""
        @contextmanager
        def gated(check):
            with self._unity_slot(scope, check.cmd) as waited:
                if before_unity:
                    before_unity()
                yield waited
        return lambda check: gated(check) if check.unity else nullcontext()

    def _prepare_library(self, card, r: Running, wt: Path) -> None:
        """Before a run's first Unity work: seed its Library from this machine's cache, or clear it for a cold build."""
        if r.library_prepared:
            return
        r.library_prepared = True
        rel, cold = unitycache.configured(self.cfg, card)
        log = lambda msg: self.log(f"{r.key}: {msg}")
        if cold:
            unitycache.make_cold(self._git, wt, rel, log)
        elif rel:
            unitycache.seed(self.cfg, card.repo or r.repo, rel, wt, self._git, log, stopped=lambda: r.procs.stopped)

    def _refresh_library(self, card, r: Running, wt: Path, stages: list[dict], heavy: set[str]) -> None:
        """After a run whose Unity work succeeded: its Library becomes this machine's cache. A cold run stays out."""
        rel, cold = unitycache.configured(self.cfg, card)
        ran = [st for st in stages if st["cmd"] in heavy]
        if not rel or cold or r.lost or not (ran or r.unity_job_ok) or any(st["status"] not in verify.GOOD for st in ran):
            return
        try:
            unitycache.refresh(self.cfg, card.repo or r.repo, rel, wt, self._git, lambda msg: self.log(f"{r.key}: {msg}"))
        except Exception as e:                   # an optimisation: the run's outcome is already published
            self.log(f"{r.key}: Unity Library cache not refreshed: {type(e).__name__}: {e}")

    def _finish(self, issue, card, r, wt, branch, base_sha, led, job) -> None:
        if r.lost:
            raise LeaseLost()
        run_dir = led.dir
        code_repo = card.repo or issue.repo
        asked = self._asked(issue, card, r, run_dir)       # the agent stopped on a question: nothing is verified
        if not job:
            # An agent card's checks publish what they leave in the run's artifacts folder (issue 2). Whatever is there
            # now is the agent's own session's or the pre-flight's, and must not stand in for the commit made below.
            try:
                artifacts.fresh(run_dir / artifacts.FOLDER)
            except OSError as e:
                self.log(f"{issue.key}: could not empty the run's artifacts folder: {e}")
        check_cmds, _ = self.resolve_checks(card)          # match() refused cards with a missing command
        # generated outputs are rebuilt before the commit, so the tested commit contains them and a check
        # that regenerates them leaves the worktree unchanged (instead of invalidating the evidence)
        touched = [*card.scope.paths, *self._touched(wt, base_sha)]
        gen_steps = self._resolve(self.generate_steps(card, touched))[0] if not (job and not job.ok) and not asked else []
        gate = self._check_gate(r.procs, before_unity=lambda: self._prepare_library(card, r, wt))
        generated = verify.run_stages(gen_steps, wt, self.scrubbed_env(r), {}, self.redact, scope=r.procs, gate=gate)
        if r.lost:
            raise LeaseLost()
        for st in generated:
            st["phase"] = "generate"
        gen_failed = any(st["status"] not in verify.GOOD for st in generated)
        self._git(wt, "add", "-A")
        # An integrator or correction card merges upstream commits into the worktree before the agent starts, and what they
        # bring is the card's work, not tool churn (2026-11-08: #706 lost #676's QuestContentModels.cs to this, and its
        # `dotnet test server` then failed with 'QuestObjectiveKinds does not contain Collect').
        dropped = [] if integrates_upstream(card, r) or asked else self._drop_churn(wt, base_sha, card, led, gen_steps)
        if dropped:
            self.log(f"{issue.key}: reverted {len(dropped)} out-of-scope file(s) the agent never edited: {', '.join(dropped[:5])}"
                     + (" ..." if len(dropped) > 5 else ""))
            notes = run_dir / "notes.md"
            prev = agent_text(notes)
            if _is_link(notes):                      # never written through a link the agent left in its place
                notes.unlink()
            line = (f"- Workcard reverted {len(dropped)} out-of-scope file(s) the agent never edited (tool or import churn): "
                    f"{', '.join(dropped[:12])}" + (" ..." if len(dropped) > 12 else ""))
            notes.write_text(prev + ("\n" if prev and not prev.endswith("\n") else "") + line + "\n", encoding="utf-8")
        if self._git(wt, "diff", "--cached", "--quiet", check=False).returncode != 0:
            self._commit(wt, f"fm #{issue.number}: {card.goal}\n\nForeman-Run: {r.run_id}\n"
                             f"Foreman-Generation: {r.generation}\nForeman-Vendor: {r.vendor}")
        tested_sha = self._git(wt, "rev-parse", "HEAD").stdout.strip()
        has_commits = tested_sha != base_sha
        team_cmds, no_command = set(), []
        if teamchecks.entries(self.cfg) and teamchecks.applies(card):
            # The team's checks are decided by what this commit changed, not by the scope the card was claimed with: a
            # card scoped to `**` that changed only docs skips the browser suite, and one that left its scope does not.
            changed_files = affected.changed_paths(self._git, wt, base_sha, tested_sha) if has_commits else []
            check_cmds, _ = self.resolve_checks(card, changed=changed_files)
            team_cmds = self.team_commands(card, changed_files)
            no_command = self._resolve(self.team_checks(card, changed_files))[1]
        # Affected-test selection (affected.py): an opted-in card runs only the tests its own changes reach; the merge
        # queue still runs every check as written on the merged result.
        narrowing = affected.plan(
            self.cfg, card, check_cmds,
            (affected.changed_paths(self._git, wt, base_sha, tested_sha) if has_commits else []),
            wt, integrating=bool(card.integrates or r.integrated_shas or r.unmerged))             if card.type == "agent" and affected.wanted(self.cfg, card) else []
        run_cmds = affected.apply(check_cmds, narrowing)
        baselines = {ran.cmd: verify.read_baseline(self.control.root, code_repo, a.cmd)
                     for a, ran in zip(check_cmds, run_cmds)}
        checked = verify.run_stages(run_cmds, wt, self.scrubbed_env(r, tested_sha),
                                    {k: v for k, v in baselines.items() if v}, self.redact,
                                    skip_all=bool(job and not job.ok) or gen_failed or bool(asked),
                                    scope=r.procs, gate=gate, rerun_failed=self.rerun_failed)
        decided = {d["cmd"]: d for d in narrowing if d["narrowed"]}
        for a, ran, st in zip(check_cmds, run_cmds, checked):
            if a.cmd in team_cmds:
                st["source"] = "team"                  # `[defaults] checks`, not the card's own text
            if ran.cmd != a.cmd:                       # the stage keeps the card's command; `narrowed` says what ran
                d = decided.get(a.cmd) or {}
                st["narrowed"] = {"ran": ran.cmd, "selected": d.get("selected"), "changed": d.get("changed")}
                st["cmd"] = a.cmd
        stages = generated + checked
        for label in no_command:                       # the commit reached paths whose team check this OS cannot run
            stages.append({**self._failed_stage(label, f"[defaults] checks: no command for {self.platform}; the commit "
                                                        "changes files this team check is for"), "source": "team"})
        if card.integrates or r.unmerged:
            stages = stages + self._integration_checks(wt, r)
        done = read_json(run_dir / "done.json", {}) or {}
        binary = self._binary_violations(card, wt, base_sha, r.integrated_shas) if card.type == "agent" else []
        locked = self._locked_changes(card, wt, r, base_sha) if card.type == "agent" and not asked else []
        if job and job.metrics:
            metrics.add(run_dir, job.metrics)
        values = metrics.read(run_dir)
        checks = metrics.evaluate(card.metrics, values)
        valid, invalid_reason = verify.worktree_state(self._git, wt, tested_sha,
                                                       ignore=[a.report for a in check_cmds if a.report])
        checks_ok = all(st["status"] in verify.GOOD for st in stages) and (job.ok if job else True) \
            and not binary and not locked and all(c["ok"] for c in checks)
        ok = checks_ok and valid and not asked
        if card.baseline and valid and not has_commits and not asked:   # only a clean run on the base itself defines known failures
            r.extra.update(verify.baseline_records(code_repo, stages, tested_sha, verify.environment(self.cfg)))
        if values or checks:
            series = metrics.safe_series(card.series or issue.key.replace("/", "__").replace("#", "-"))
            r.extra[f"metrics/{series}/{r.run_id}.json"] = metrics.series_record(r.run_id, values, checks, ok, iso())
        publish = card.publish or (self.cfg.defaults or {}).get("publish") or "draft_pr"
        push_error = None
        if ok and has_commits and publish != "none":
            # exactly the tested commit, to this generation's own branch
            push = self._git(wt, "push", "-q", "origin", f"{tested_sha}:refs/heads/{branch}", check=False)
            if push.returncode != 0:
                push_error = self.redact(tail(push.stderr, 10))
        no_change = card.type == "agent" and not has_commits and not card.baseline and not asked
        if asked:
            new_state = "blocked"                      # on the question: nothing was checked, nothing failed
        elif card.baseline:
            new_state = "done" if valid and not has_commits else "blocked"
        elif not ok or push_error or no_change:
            new_state = "blocked"                      # a code task with nothing to review never counts as delivered
        else:
            new_state = "verified" if has_commits else "done"
        summary = led.summary()
        # a job's runner names its files; an agent card's are what its checks left in the artifacts folder
        produced, left_out = ([(Path(a), Path(a).name) for a in job.artifacts], []) if job else \
            artifacts.select(self.cfg, artifacts.collect(run_dir / artifacts.FOLDER))
        evidence = verify.evidence(tested_sha, base_sha, stages, verify.environment(self.cfg),
                                   [p for p, _ in produced], valid, invalid_reason,
                                   names=[n for _, n in produced], skipped=left_out)
        write_json(run_dir / "evidence.json", evidence)
        result = {"key": issue.key, "run_id": r.run_id, "generation": r.generation, "host": self.cfg.host,
                  "vendor": r.vendor, "type": card.type, "size": card.size, "ok": ok, "state": new_state,
                  "changed": has_commits, "tested_sha": tested_sha, "base_sha": base_sha, "branch": branch,
                  "code_repo": code_repo, "publish": publish, "stages": stages,
                  "acceptance": [{"cmd": st["cmd"], "ok": st["status"] in verify.GOOD, "status": st["status"],
                                  "tail": st["tail"]} for st in stages],
                  "evidence_valid": valid, "evidence_invalid_reason": invalid_reason or None,
                  "usage": summary["used"], "budget": summary["budget"], "cost_usd": summary["used"].get("usd"),
                  "billing": money.billing(self.cfg, r.vendor), **self._run_setup(r, led),
                  "agent_summary": done.get("summary", ""), "artifacts": [], "backstop": led.stop_requested(),
                  "finished_at": iso(), "pr": None, "push_error": push_error, "binary_violations": binary,
                  "locked_violations": locked,
                  "metrics": values, "metric_checks": checks, "series": card.series, "agent_exit": r.agent_exit,
                  "inputs": r.inputs, "narrowed": narrowing or None,
                  "flaky": flaky_checks(stages)}
        if r.lost:
            write_json(run_dir / "result.json", result)
            raise LeaseLost()
        result["card"] = self._card_version(issue, r)
        if job:
            result["artifacts"] = artifacts.put(self.cfg, issue.key, r.run_id, job.artifacts)
        else:
            # Whether the checks passed or not: the recording of a failing walkthrough is what the next agent and the
            # reviewer need. A store that cannot be reached must not cost the card its result.
            try:
                result["artifacts"] = artifacts.put(self.cfg, issue.key, r.run_id, [p for p, _ in produced],
                                                    names=[n for _, n in produced])
            except Exception as e:
                why = self.redact(f"could not be published: {type(e).__name__}: {str(e)[:200]}")
                self.log(f"{issue.key}: the checks' artifacts {why}")
                left_out = left_out + [{"name": n, "mb": None, "why": why} for _, n in produced]
            if left_out:
                result["artifacts_skipped"] = left_out
        write_json(run_dir / "result.json", result)
        fields = {"base": base_sha, "branch": branch, "code_repo": code_repo, "last_result": result["ok"],
                  "publish": publish, "published": False, "title": issue.title, "inputs": r.inputs,
                  "built_against": result["card"], "narrowed": narrowing or None}
        scope_missed = scope_mismatch(card, dropped) if no_change else ""
        if scope_missed:                               # 2026-11-10b: not "no changes": the scope reverted all of it
            fields["blocked_reason"] = scope_missed
        elif no_change and r.agent_exit and r.agent_exit["code"] is None:   # not a crash: e.g. a cloud session's report
            fields["blocked_reason"] = f"{r.agent_exit['tail'][:600]} (work retry when it is resolved)"
        elif no_change:
            ex = r.agent_exit
            fields["blocked_reason"] = (
                f"the {r.vendor} agent exited with code {ex['code']} and changed nothing"
                + (f": {ex['tail'].splitlines()[-1][:200]}" if ex["tail"].strip() else "")
                + " (fix the agent setup, then work retry)") if ex else                 "no changes: nothing to review (cancel it, or fix the card and work retry)"
        elif locked:
            fields["blocked_reason"] = locked_reason(locked)
        failing = [st for st in stages if st["status"] not in verify.GOOD and st["status"] != "unrun"]
        checks_passed = bool(stages) and all(st["status"] in verify.GOOD for st in stages)
        tooling = None if scope_missed or asked else self._tooling_cause(card, r, run_dir, new_state, has_commits,
                                                                         no_change, checks_passed)
        if asked:
            # The work so far is kept for reference, unverified, the way a tooling block keeps its own. The next
            # generation starts from the base: a later run never gets an earlier one's worktree.
            kept = None
            if has_commits and publish != "none":
                push = self._git(wt, "push", "-q", "origin", f"{tested_sha}:refs/heads/{branch}", check=False)
                kept = branch if push.returncode == 0 else None
            asked = questions.entry(asked, r.generation, r.run_id, kept)
            earlier = [q for q in self.control.task(issue.key).get("questions") or [] if isinstance(q, dict)]
            fields["questions"] = earlier + [asked]
            fields["blocked_reason"] = questions.reason(asked)
            result["question"] = asked
        if tooling:
            fields["tooling"] = result["tooling"] = tooling
            fields["blocked_reason"] = tooling["reason"]
            if has_commits and publish != "none" and not push_error:      # keep the agent's work for the next attempt
                push = self._git(wt, "push", "-q", "origin", f"{tested_sha}:refs/heads/{branch}", check=False)
                tooling["kept"] = branch if push.returncode == 0 else None
        if card.type == "agent":
            self._judge_vendor(r, run_dir, tooling)
        by_checks = new_state == "blocked" and bool(failing) and not no_change and not push_error and not tooling
        fields["failed_checks"] = [st["cmd"] for st in failing] if by_checks else None
        fields["test_proof"] = None                          # of this run only: set below for a verified commit
        fields["flaky"] = result["flaky"] or None            # control.submit adds them to flakes/<repo>.json
        if new_state == "blocked" and not asked:        # a question is no failure: nothing repeats, nothing is corrected
            fields["failure"] = {
                "generation": r.generation, "run_id": r.run_id, "at": iso(), "vendor": r.vendor, "host": self.cfg.host,
                "tested_sha": tested_sha, "reason": fields.get("blocked_reason") or push_error or None,
                "cause": None if tooling or push_error else state.block_cause("scope") if scope_missed else _block_cause(
                    no_change, failing, binary, [c for c in checks if not c["ok"]], valid, locked),
                "card": r.card_digest or None,
                "failing": [{"cmd": st["cmd"], "status": st["status"], "exit_code": st.get("exit_code"),
                             "reruns": st.get("reruns") or 0, "tail": excerpt(st.get("tail") or "", 16),
                             "failures": (st.get("new_failures") or st.get("failures") or [])[:20]} for st in failing],
                "skipped": [{"cmd": st["cmd"], "status": "unrun"} for st in stages if st["status"] == "unrun"]
                + [{"cmd": st["cmd"], "skipped": st["skipped"]} for st in stages if st.get("skipped")]}
        team = self.team_of(issue, card)
        if team:
            fields["team"] = result["team"] = team.id
        if new_state == "verified":
            fields["verified"] = {"sha": tested_sha, "base": base_sha, "branch": branch, "run_id": r.run_id,
                                  "generation": r.generation, "vendor": r.vendor, "at": iso()}
            changes = risk.changes(self._git, wt, base_sha, tested_sha)
            own = self._own_changes(wt, base_sha, r.integrated_shas, tested_sha)
            if own is not None:                       # integrated upstream work is judged on its own card, not here
                changes = [c for c in changes if c["path"] in set(own)]
            result["extra_tests"] = testscope.extra_files(self.cfg, card, changes, self.derived)
            proof = self._prove_tests(issue, card, r, wt, base_sha, tested_sha, run_cmds, checked)
            if proof:
                result["test_proof"] = evidence["test_proof"] = proof
                write_json(run_dir / "evidence.json", evidence)
            fields["test_proof"] = proof
            fields["risk"] = result["risk"] = risk.assess(
                changes, [a.cmd for a in check_cmds],
                [st for st in stages if st.get("phase") != "generate"], card, team,
                studio.studio(self.cfg).get("high_risk"), self.derived, limits=studio.risk_limits(self.cfg, team),
                proof=proof)
            if publish in ("draft_pr", "pr"):         # in the same push as `verified`: no other machine opens it
                fields["publishing"] = publish_claim(self.cfg.host, r.generation)
        if team or new_state == "verified":
            write_json(run_dir / "result.json", result)
        if tested_sha and not r.lost:
            self._evidence(r, wt, tested_sha, issue.key, stages, "build")      # rides in the submit (suspect.py)
        submitted = self._submit(issue, r, led, new_state, fields)
        if submitted is None:
            raise SubmitFailed("could not reach the control repo to submit")
        if not submitted:
            raise LeaseLost()                        # someone else owns the task now: publish nothing
        # Authoritative now: project the outcome to GitHub (only the current generation gets here).
        if new_state == "verified" and publish in ("draft_pr", "pr"):
            try:
                result["pr"] = self.queue.open_pr(code_repo, branch, self.cfg.repo(code_repo).base,
                                                  f"#{issue.number} {issue.title}",
                                                  self.redact(self._report(issue, card, result, True)),
                                                  draft=publish == "draft_pr")
                self.control.mark_published(issue.key, r.generation, result["pr"])
            except Exception as e:                   # the reconciler opens it later from control state
                self.log(f"could not open the PR for {issue.key} yet: {e}")
        self._comment(issue.repo, issue.number, self._report(issue, card, result, False))
        notes = agent_text(run_dir / "notes.md", NOTES_COMMENT_CHARS)   # the file itself, and short enough to post
        if notes.strip():
            self._comment(issue.repo, issue.number, "Notes from the agent:\n\n" + notes)
        self.queue.set_state(issue.repo, issue.number, new_state)
        r.final_state = new_state
        if asked:
            try:
                self.queue.set_flag(issue.repo, issue.number, "question", True)
            except Exception as e:                   # a label for people to filter on; the record is what counts
                self.log(self.redact(f"{issue.key}: could not label the question: {type(e).__name__}: {e}"))
        self._refresh_library(card, r, wt, stages, {a.cmd for a in [*gen_steps, *check_cmds] if a.unity})
        self.log(f"finished {issue.key} g{r.generation}: {'PASS' if ok else 'FAIL'} -> {new_state} "
                 f"({format_summary(summary, money.billing(self.cfg, r.vendor))})")
        stopped = new_state == "blocked" and self._say_stopped(issue, r)
        # A tooling block is retried by Workcard first (_retry_tooling); once those retries are used up it is triaged
        # like any other block, so the lead or the director decides instead of the card waiting for a person.
        spent = bool(tooling) and state.tooling_retries_spent(self.control.task(issue.key), config.tooling_retries(self.cfg))
        if new_state == "blocked" and team and team.lead and card.type == "agent" and not r.lost and (not tooling or spent) \
                and not stopped and not asked and studio.studio(self.cfg).get("triage", True):
            try:
                with self._reviewing(issue.key, "lead triage", self._acting_lead(team)[0] or team.lead):
                    self._lead_triage(issue, card, team, wt, result)
            except Exception as e:
                self.log(self.redact(f"{issue.key}: lead triage failed: {type(e).__name__}: {e}"))
        if new_state == "verified" and team and not r.lost:
            needed = team.reviews_for(result["risk"]["tier"])
            for role in needed:
                latest = mandate.review_round(self.cfg, self.control.task(issue.key), tested_sha)["latest"]
                if not mandate.role_ready(self.cfg, role, latest, needed):
                    continue                          # its `after` roles have not passed yet: the reconciler runs it later
                bound_to = ((self.cfg.reviews or {}).get(role) or {}).get("vendor")
                if bound_to and bound_to in self._limits() and self._review_vendor(role, r.vendor) is None:
                    self.log(f"{issue.key}: the {role} review is held: {limits.line(self._limits()[bound_to])}")
                    continue                          # not dispatched, not counted: the reconciler sends it when it lifts
                if bound_to and \
                        not self.control.take_review(issue.key, tested_sha, role, config.review_max_attempts(self.cfg), 0, self.boot):
                    continue
                try:
                    self._role_review(role, issue, card, team, wt, result)
                except Exception as e:
                    self.log(self.redact(f"{issue.key}: {role} review failed: {type(e).__name__}: {e}"))
        waits = mandate.lead_waits_for(self.cfg, self.control.task(issue.key), tested_sha) \
            if new_state == "verified" and team else []
        if waits:
            self.log(f"{issue.key}: the {team.name} lead waits for the {', '.join(waits)} review(s)")
        lead_held = self._lead_held({"team": team.id}) if new_state == "verified" and team else ""
        if lead_held:                                 # the reconciler runs it once the limit lifts (or is cleared)
            self.log(f"{issue.key}: the {team.name} lead review is held: {lead_held}")
        if new_state == "verified" and team and team.may_accept(result["risk"]["tier"], result["risk"]) and not waits \
                and not lead_held:
            try:
                if self.control.take_review(issue.key, tested_sha, "lead", config.review_max_attempts(self.cfg), 0, self.boot):
                    with self._reviewing(issue.key, "lead review", self._acting_lead(team)[0] or team.lead):
                        self._run_lead_review(issue, card, team, wt, result)
                    self._studio_accept(issue.repo, keys=[issue.key])
            except Exception as e:                   # the director still sees it under Needs you
                self.log(self.redact(f"{issue.key}: lead review failed: {type(e).__name__}: {e}"))

    def _prove_tests(self, issue: Issue, card: TaskCard, r: Running, wt: Path, base_sha: str, tested_sha: str,
                     checks: list[Acceptance], stages: list[dict]) -> dict | None:
        """Run the verified commit's test checks with its tests kept and everything else it changed put back to the
        commit the agent started from (testproof.py). None when the card does not ask for it or changed no test. What
        happens here never costs the card its result, and the worktree is at the tested commit again afterwards: the
        reviews that follow may use it."""
        if not testproof.enabled(self.cfg, card) or r.unmerged:
            return None
        proof = None
        try:
            proof = self._run_proof(issue, card, r, wt, r.start_sha or base_sha, tested_sha, checks, stages)
        except Exception as e:
            self.log(self.redact(f"{issue.key}: could not run the tests against the old code: {type(e).__name__}: {e}"))
            proof = {"status": "unclear", "cmd": "", "tests": [], "reason": f"it could not be run ({type(e).__name__})"}
        if r.lost:
            raise LeaseLost()
        if proof:
            self.log(f"{issue.key}: tests: {testproof.line(proof)}")
        return proof

    def _run_proof(self, issue: Issue, card: TaskCard, r: Running, wt: Path, start: str, tested_sha: str,
                   checks: list[Acceptance], stages: list[dict]) -> dict | None:
        changed = self._changed_files(wt, start, tested_sha)
        tests, code = testproof.split(changed, testproof.globs(self.cfg))
        if not tests:
            return None
        skipped = lambda why: {"status": "skipped", "files": tests[:testproof.SHOWN], "cmd": "", "tests": [], "reason": why}
        if not code:
            return skipped("the card changed only tests")
        again = testproof.worth_running(checks)
        if not again:
            return skipped("no check runs tests without the Unity slot")
        took = {a.cmd: st.get("duration_s") for a, st in zip(checks, stages)}
        baselines = {a.cmd: verify.read_baseline(self.control.root, card.repo or issue.repo, a.cmd) for a in again}
        # Its own run folder: the artifacts folder holds the files of the verified commit, which are already published
        folder = fresh_dir(wt / names.RUN_FOLDER / "test-proof")
        (folder / artifacts.FOLDER).mkdir()
        env = {**self.scrubbed_env(r), **names.both("RUN_DIR", str(folder))}
        ran, already = [], []
        swapped = testproof.old_mtimes(wt, code)
        try:
            self._put_back(wt, start, {p: changed[p] for p in code})
            testproof.touch_changed(wt, swapped)
            for a in again:                            # one failure is the proof: the rest need not run
                trial = a.model_copy(update={"timeout_s": testproof.timeout_for(a, took.get(a.cmd))})
                st = verify.run_stages([trial], wt, env, {k: v for k, v in baselines.items() if v}, self.redact,
                                       scope=r.procs, keep_output=True)[0]
                ran.append(st)
                if a.report:
                    already += testproof.passed_names(wt / a.report)
                if r.lost or testproof.judge([st])["status"] == "fails":
                    break
        finally:
            old = testproof.old_mtimes(wt, code)
            self._git(wt, "reset", "-q", "--hard", tested_sha)
            self._git(wt, "clean", "-qfd", "-e", names.RUN_FOLDER, check=False)
            testproof.touch_changed(wt, old)
        proof = {**testproof.judge(ran), "files": tests[:testproof.SHOWN]}
        if already:
            diff = self._git(wt, "--literal-pathspecs", "diff", "-U0", "--no-renames", start, tested_sha, "--", *tests).stdout
            added = "\n".join(l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++"))
            proof["already_pass"] = testproof.newly_written(already, added)
        return proof

    def _put_back(self, wt: Path, start: str, changed: dict[str, str]) -> None:
        """These files as they were at `start`: an added one goes, any other gets its old content."""
        added = [p for p, status in changed.items() if status == "A"]
        rest = [p for p, status in changed.items() if status != "A"]
        for args, paths in ((["rm", "-q", "-f"], added), (["checkout", "-q", start], rest)):
            for i in range(0, len(paths), 100):            # a command line has a limit, on Windows a short one
                self._git(wt, "--literal-pathspecs", *args, "--", *paths[i:i + 100])

    def _say_stopped(self, issue: Issue, r: Running) -> bool:
        """This run stopped the card for a repeated block (state.track_repeat): say so once, naming the cause. No lead
        triage follows: a lead's retry would only run the same block again."""
        rec = self.control.task(issue.key)
        rb = rec.get("repeat_block") or {}
        if not rb.get("stopped") or rb["stopped"] != r.generation:
            return False
        self.log(f"{issue.key}: stopped after {rb['count']} identical blocks: {rb['cause'][:200]}")
        try:
            self._comment(issue.repo, issue.number, self.redact(state.repeat_note(rec)))
        except Exception as e:
            self.log(f"{issue.key}: could not comment on the stop: {e}")
        return True

    def _card_version(self, issue: Issue, r: Running) -> dict | None:
        """{version, changed}: which approved text of the card this run followed (v1 = the first one a run started on),
        and whether the card was edited while it ran: a result built against the old text then fails review against
        the new one (the minimap added to #370 mid-run)."""
        if not r.card_digest:
            return None
        seen = self.control.task(issue.key).get("card_digests") or [r.card_digest]
        version = seen.index(r.card_digest) + 1 if r.card_digest in seen else len(seen)
        try:
            now_digest = approval.digest(self.queue.get(issue.repo, issue.number))
        except Exception:
            now_digest = r.card_digest                      # cannot tell: no false alarm
        return {"version": version, "changed": now_digest != r.card_digest}

    def _tooling_cause(self, card, r: Running, run_dir: Path, new_state: str, has_commits: bool, no_change: bool,
                       checks_passed: bool = False) -> dict | None:
        """{kind, reason, refusals}: why a blocked agent run is the tooling's fault, not the card's, or None. Either the
        agent's transcript shows refused commands (it could not build or test, so it coded blind), or the agent process
        failed without changing anything. Such a run is labelled `blocked: tooling`: it does not count toward
        `max_attempts`, a mandate does not retry it on its own, and its commit is pushed to its branch so the work
        survives. Workcard retries it by itself a bounded number of times (`_retry_tooling`); only after those does a lead
        triage it. The reason names the refused tools and commands, deduplicated.
        A refused Workcard report tool (foreman_done, _note, ...) is no tooling refusal when the run's checks passed:
        the work was built and checked, only the report failed to arrive (2026-11-08)."""
        if new_state != "blocked" or card.type != "agent" or card.baseline or r.lost:
            return None
        try:
            text = (run_dir / "agent.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        refusals = verify.refused_tools(text)
        if checks_passed:
            refusals = [x for x in refusals if not verify.is_report_tool(x)]
        if refusals:
            shown = ", ".join(refusals[:8]) + (f" and {len(refusals) - 8} more" if len(refusals) > 8 else "")
            return {"kind": "permission", "refusals": refusals,
                    "reason": (f"blocked: tooling: the agent was refused {len(refusals)} tool(s): {shown}"
                               + (", with changes it could not test" if has_commits else "")
                               + ". Allow what it needs ([adapters.claude] allow in team.toml) or fix the machine, then "
                                 "work retry. This attempt does not count toward max_attempts.")}
        ex = r.agent_exit
        if no_change and ex and ex.get("stdin_closed"):
            last = [l for l in (ex.get("tail") or "").splitlines() if l.strip() and not l.startswith(NOTE_PREFIXES)]
            return {"kind": "prompt-delivery", "refusals": [],
                    "reason": (f"blocked: tooling: the {r.vendor} agent closed its stdin before taking the prompt "
                               f"({ex['stdin_closed'][:120]}) and changed nothing (exit code {ex.get('code')})"
                               + (f": {last[-1][:200]}" if last else "")
                               + f". If it does not read stdin, set prompt = \"file\" (args with {{prompt_file}}) or "
                                 f"prompt = \"arg\" (args with {{prompt}}) under [adapters.{r.vendor}], then work retry. "
                                 "This attempt does not count toward max_attempts.")}
        said = vendorhold.sign(text) if no_change else ""
        if no_change and said and not (ex and ex.get("code") not in (None, 0)):
            return {"kind": "no-work", "refusals": [], "said": said,
                    "reason": (f"blocked: tooling: the {r.vendor} agent cannot work on {self.cfg.host}: {said}. Fix it "
                               "there, then work retry. This attempt does not count toward max_attempts.")}
        if no_change and not (ex and ex.get("code") not in (None, 0)) and self._did_no_work(r, run_dir):
            return {"kind": "no-work", "refusals": [],
                    "reason": (f"blocked: tooling: the {r.vendor} agent started on {self.cfg.host} and stopped without a "
                               "single tool call or token" + (f" (exit code {ex.get('code')})" if ex else "")
                               + ". Look at its output in agent.log there. This attempt does not count toward "
                                 "max_attempts.")}
        if no_change and ex and ex.get("code") not in (None, 0):
            return {"kind": "agent-exit", "refusals": [], **({"said": said} if said else {}),
                    "reason": (f"blocked: tooling: the {r.vendor} agent exited with code {ex['code']} and changed nothing"
                               + (f": {ex['tail'].splitlines()[-1][:200]}" if (ex.get("tail") or "").strip() else "")
                               + ". Fix the agent setup, then work retry. This attempt does not count toward max_attempts.")}
        return None

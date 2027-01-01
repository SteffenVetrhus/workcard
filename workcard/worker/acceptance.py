"""Accepting verified work in a team's name, the merge queue, and the report of a finished run.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import threading

from .. import affected, mergeq, state, studio, testproof
from ..util import iso

ARTIFACT_LINES = 30          # links listed in a result comment; a check may leave a screenshot per step


class AcceptanceMixin:
    """Accepting verified work in a team's name, the merge queue, and the report of a finished run."""

    def studio_decision(self, rec: dict) -> dict:
        return studio.decision(self.cfg, rec, self.control.task)

    def _run_merge_queue(self, once: bool = False) -> None:
        """Land accepted work (mergeq.py). In the background, so a long merged check never stalls claiming."""
        queue_on = mergeq.enabled(self.cfg) and mergeq.queue_here(self.cfg)            # `[merge] hosts`
        full = bool(mergeq.full_checks(self.cfg)) and mergeq.full_check_here(self.cfg)   # `[merge] full_check_hosts`
        if not (queue_on or full) or self.paused:
            return
        if getattr(self, "_merge_thread", None) is not None and self._merge_thread.is_alive():
            return

        def work():
            q = mergeq.MergeQueue(self)
            for r in self.cfg.repos:
                try:
                    if queue_on:
                        q.run(r.name)
                    if full:
                        line = mergeq.MainCheck(q).run(r.name)
                        if line:
                            self.log(line)
                except Exception as e:
                    self.log(self.redact(f"merge queue {r.name} failed: {type(e).__name__}: {e}"))
        if once:
            work()
            return
        self._merge_thread = threading.Thread(target=work, daemon=True)
        self._merge_thread.start()
        self._kick_heartbeat()

    def _studio_accept(self, repo: str, keys: list[str] | None = None) -> None:
        """Accept verified work the team leads may accept on their own (policy and verdicts in control state)."""
        if not studio.teams(self.cfg):
            return
        from ..accept import tag_accepted
        for rec in self.control.tasks():
            if rec.get("state") != "verified" or not rec["key"].startswith(repo + "#") or (keys and rec["key"] not in keys):
                continue
            d = self.studio_decision(rec)
            if d.get("would_accept"):
                self._record_trial(rec, studio.teams(self.cfg)[d["team"]])
            if not d.get("accept"):
                continue
            team = studio.teams(self.cfg)[d["team"]]
            sha = rec["verified"]["sha"]
            tag = state.accepted_tag(rec["key"])
            args = (self.cfg, state.code_repo(rec), tag, sha)
            err = tag_accepted(*args, move=True) if rec.get("rebased") else tag_accepted(*args)
            if err:
                self.log(f"{rec['key']}: lead acceptance waits: could not create tag {tag}: {err}")
                continue
            out: dict = {}
            ok, msg = self.control.accept(rec["key"], sha, studio.lead_identity(team), out=out)
            self.log(f"{rec['key']}: {msg}")
            if ok and not out.get("already"):
                r_repo, _, n = rec["key"].rpartition("#")
                self.queue.set_state(r_repo, int(n), "accepted")
                self._comment(r_repo, int(n), f"Workcard: accepted `{sha}` in the name of the **{team.name}** team "
                                              f"(lead review passed, risk {rec['risk']['tier']}: "
                                              f"{'; '.join(rec['risk']['reasons'])[:300]}). Merging stays with you.")

    def _record_trial(self, rec: dict, team) -> None:
        """`trial = true`: the lead would have accepted this commit. Written down once per commit, so that
        `work stats --reviews` can set it beside what the person decides, and said on the card."""
        key, sha, tier = rec["key"], rec["verified"]["sha"], (rec.get("risk") or {}).get("tier")
        if studio.on_trial(rec):
            return

        def mutate(root):
            r = state.read(root, key)
            if r["state"] != "verified" or (r.get("verified") or {}).get("sha") != sha or studio.on_trial(r):
                return False
            r["trial"] = (r.get("trial") or []) + [{"sha": sha, "team": team.id, "tier": tier, "at": iso()}]
            state.write(root, r, f"trial: the {team.name} lead would have accepted {sha[:12]}")
            return True
        if self.control.transact(mutate, f"trial {key}") is not True:
            return
        self.log(f"{key}: on trial: the {team.name} lead would have accepted {sha[:12]} ({tier} risk)")
        repo, _, n = key.rpartition("#")
        self._comment(repo, int(n), f"Workcard: on trial: the **{team.name}** lead would have accepted `{sha[:12]}` ({tier} risk, "
                                    f"its review passed). Nothing is accepted: you decide, with "
                                    f"`work accept {key} --sha {sha[:12]}`.")

    def _report(self, issue, card, result, for_pr: bool) -> str:
        if result.get("question") and not for_pr:
            from .. import questions
            asked = len(self.control.task(issue.key).get("questions") or []) or 1
            return questions.comment(issue.key, result["question"], asked, questions.max_questions(self.cfg))
        icon = {"verified": "✅ verified", "done": "✅ done", "blocked": "❌ blocked"}.get(result["state"], result["state"])
        lines = [f"### Workcard run `{result['run_id']}` (generation {result['generation']}): {icon}",
                 f"Host `{result['host']}` · vendor `{result['vendor']}` · size {result['size']} · "
                 f"tested `{result['tested_sha'][:12]}` on base `{result['base_sha'][:12]}`", ""]
        if result["agent_summary"]:
            lines += ["**Summary:** " + result["agent_summary"], ""]
        names = {"passed": "passed", "no_new_failures": "no new failures", "flaky": "passed after a rerun",
                 "failed": "FAILED", "unrun": "not run"}
        lines += ["| check | result | time |", "|---|---|---|"]
        lines += [f"| {'generate: ' if st.get('phase') == 'generate' else ''}`{st['cmd']}` | {names.get(st['status'], st['status'])}"
                  + (f" ({len(st['failures'] or [])} known failure(s))" if st["status"] == "no_new_failures" else "")
                  + (f" (flaky: {', '.join(f'`{t}`' for t in (st.get('flaky') or [])[:5])})" if st["status"] == "flaky" else "")
                  + (f", {st['skipped']} skipped" if st.get("skipped") else "")
                  + (f", narrowed: `{st['narrowed']['ran']}`" if st.get("narrowed") else "")
                  + f" | {'' if st['duration_s'] is None else str(st['duration_s']) + ' s'} |" for st in result["stages"]]
        if result.get("narrowed"):
            lines += ["", "**Test selection:**"] + [f"- {affected.describe(d)}" for d in result["narrowed"]]
        if result.get("test_proof"):
            lines += ["", ("⚠️ " if result["test_proof"]["status"] == "passes" else "") + "**Tests without the change:** "
                      + testproof.line(result["test_proof"]) + "."]
        if not result["evidence_valid"]:
            lines += ["", f"⚠️ Evidence invalid: {result['evidence_invalid_reason']}"]
        cv = result.get("card") or {}
        if cv.get("changed"):
            # 2026-11-28: this said "`work retry` to rebuild" for every outcome; `work retry` refuses a verified card
            how = (f"`work approve {issue.key}` the new text, then `work retry {issue.key}` to build it." if result["state"] == "blocked" else
                   f"build the new text on this commit with a correction: `work correct {issue.key} --note "
                   f"\"<what the new text asks for>\"` (a verified card is not rebuilt by a retry)."
                   if result["state"] == "verified" else "file a new card for the new text.")
            lines += ["", f"⚠️ The card was edited while this run was building: this result follows **v{cv['version']}** "
                          f"of the card, not its current text. Review it against v{cv['version']}, or {how}"]
        elif cv and result["state"] == "verified":
            lines += ["", f"Built against v{cv['version']} of the card."]
        if result.get("tooling"):
            t = result["tooling"]
            lines += ["", f"⚠️ {t['reason']}" + (f" The changes are on `{t['kept']}`." if t.get("kept") else "")]
        if result.get("metric_checks"):
            lines += ["", "| quality gate | value | budget | result |", "|---|---|---|---|"]
            lines += [f"| {c['metric']} | {c['value'] if c['value'] is not None else 'not reported'} | {c['rule']} | "
                      f"{'pass' if c['ok'] else 'FAIL'} |" for c in result["metric_checks"]]
        u, b = result["usage"], result["budget"]
        lines += ["", "| metric | used | budget |", "|---|---|---|"]
        lines += [f"| {m} | {'unknown' if u[m] is None else u[m]} | {b.get(m, '-')} |" for m in u]
        if result["backstop"]:
            lines += ["", "⚠️ Runaway backstop triggered: consider splitting this task."]
        if result.get("binary_violations"):
            lines += ["", "⚠️ Changed files that must not be edited by agents (scenes/prefabs/art). "
                          "Add them to the card's `allow_binary` if intended:"]
            lines += [f"- `{f}`" for f in result["binary_violations"][:20]]
        if result.get("locked_violations"):
            lines += ["", "⚠️ Changed files the card locks (`scope.forbid`):"]
            lines += [f"- `{f}`" for f in result["locked_violations"][:20]]
        if result["artifacts"]:
            shown = result["artifacts"][:ARTIFACT_LINES]
            lines += ["", "**Artifacts:**"] + [f"- {a}" for a in shown]
            if len(result["artifacts"]) > len(shown):
                lines.append(f"- and {len(result['artifacts']) - len(shown)} more (all are in the run's `result.json`)")
        if result.get("artifacts_skipped"):
            left = result["artifacts_skipped"]
            lines += ["", "⚠️ Not published:"] + [
                f"- `{s['name']}`" + (f" ({s['mb']} MB)" if s.get("mb") is not None else "") + f": {s['why']}"
                for s in left[:ARTIFACT_LINES]]
            if len(left) > ARTIFACT_LINES:
                lines.append(f"- and {len(left) - ARTIFACT_LINES} more")
        for st in result["stages"]:
            if st["status"] == "flaky":
                lines += ["", f"⚠️ `{st['cmd']}` passed after a rerun: flaky "
                              + ", ".join(f"`{t}`" for t in (st.get("flaky") or [])[:20])
                              + f" (first run exit {st.get('first_exit_code')}). The flake is counted in `work status`; "
                                "file a fix card for the test."]
        failed = [st for st in result["stages"] if st["status"] == "failed"]
        if failed and not for_pr:
            ids = failed[0].get("new_failures") or failed[0].get("failures") or []
            if ids:                                   # the failing tests first: they are what the next attempt fixes
                lines += ["", ("New failures: " if failed[0].get("new_failures") else "Failing tests: ")
                          + ", ".join(f"`{t}`" for t in ids[:20]) + (f" (+{len(ids) - 20} more)" if len(ids) > 20 else "")
                          + f" (exit code {failed[0].get('exit_code')}"
                          + ("; failed again on the rerun" if failed[0].get("reruns") else "") + ")"]
            lines += ["", f"<details open><summary>Failing output: <code>{failed[0]['cmd']}</code></summary>",
                      "", "```", failed[0]["tail"], "```", "</details>"]
        if result.get("push_error"):
            lines += ["", f"Push failed:\n```\n{result['push_error']}\n```"]
        if result.get("risk"):
            team = studio.teams(self.cfg).get(result.get("team") or "")
            rk = result["risk"]
            who = (f"The {team.name} lead reviews it and says whether it would accept it (on trial); you decide."
                   if team and team.trial and team.may_accept(rk["tier"], rk) else
                   f"The {team.name} lead reviews it and may accept it." if team and team.may_accept(rk["tier"], rk)
                   else "It needs the director's sign-off.")
            lines += ["", f"**Risk: {rk['tier']}** ({'; '.join(rk['reasons'])}). "
                          + (f"Team: {team.name}. " if team else "") + who]
        if result["state"] == "verified":
            lines += ["", f"**Ready for review.** Accept exactly this commit with "
                          f"`work accept {issue.key} --sha {result['tested_sha']}` (a listed reviewer), "
                          f"or approve the PR at that head. For a correction, use **Request changes** on the PR, or a "
                          f"comment review that starts with `/changes`. Merging stays with a person."]
        if for_pr:
            ref = f"#{issue.number}" if result["code_repo"] == issue.repo else issue.key
            lines += ["", f"Closes {ref}"]
        return "\n".join(lines)

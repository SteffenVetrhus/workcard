"""Keeping the board, the control repo and GitHub in agreement: expired leases and orphans, card states, pull requests, landed corrections, retries Workcard makes by itself, mandates, schedules and worktree collection.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from .. import approval, artifacts, config, flow, followups, forecast, mandate, metrics, state, studio
from .. import worktrees
from ..control import PR_CLOSING_STATES, publish_claim_held
from ..queue import STATES as QUEUE_STATES
from ..queue import Issue, split_key
from ..taskspec import CardError, TaskCard, parse_card
from ..util import (iso, now)
from .common import ARTIFACT_EXPIRY_S, GC_EVERY_S, LATE_RESOLVE, MERGE_CHECK_S, RECONCILE_EVERY_S, Running, new_run_id, schedule_due


class ReconcileMixin:
    """Keeping the board, the control repo and GitHub in agreement: expired leases and orphans, card states, pull requests, landed corrections, retries Workcard makes by itself, mandates, schedules and worktree collection."""

    # -- lease housekeeping -------------------------------------------------------------------
    def requeue_expired(self) -> None:
        """Expired leases belong to silent workers. Take each over with a short-lived marker
        (one worker wins), relabel, and only then drop the marker. A failure leaves the marker to
        expire, so the next attempt retries instead of leaving the issue stuck."""
        for c in self.control.claims():
            key = c["key"]
            if not c["expired"] or key in self.running:
                continue
            marker = f"requeue-{new_run_id(self.cfg.host)}"
            try:
                if not self.control.take_expired(key, c["run_id"], marker):
                    continue
                repo, num = split_key(key)
                issue = self.queue.get(repo, num)
                if not issue.closed and self.control.task(key)["state"] in state.CLAIMABLE:
                    self.queue.set_state(repo, num, "ready")
                    self._comment(repo, num, "Workcard: lease expired (worker went silent). Requeued; "
                                             "the next run resumes from the last checkpoint.")
                    self.log(f"requeued expired lease {key}")
                else:
                    self.log(f"dropped stale lease {key} (issue is fm:{issue.state})")
                self.control.drop_claim(key, marker)
            except Exception as e:
                self.log(f"requeue of {key} failed, will retry: {e}")

    def requeue_orphans(self) -> list[str]:
        """At start-up: a live lease of this host and home whose run is not in this process belongs to a worker
        that was killed (2026-11-09: stopped for an update, its leases blocked overlapping cards on both laptops
        for ten minutes). Requeue each at once, as an expired lease would be. A run that submitted has no claim
        left, so it is never touched."""
        self.control.refresh()
        done = []
        for c in self.control.claims():
            key = c["key"]
            if c["expired"] or key in self.running or not self.control.orphaned_here(c):
                continue                               # expired ones go through requeue_expired on the first tick
            marker = f"requeue-{new_run_id(self.cfg.host)}"
            try:
                if not self.control.take_orphaned(key, c["run_id"], marker):
                    continue
                repo, num = split_key(key)
                issue = self.queue.get(repo, num)
                if not issue.closed and self.control.task(key)["state"] in state.CLAIMABLE:
                    self.queue.set_state(repo, num, "ready")
                    self._comment(repo, num, f"Workcard: the worker on {self.cfg.host} restarted; requeued its "
                                             "unfinished run, resuming from the last checkpoint.")
                    self.log(f"requeued {key} (run {c['run_id']} of an earlier worker on this machine)")
                else:
                    self.log(f"dropped the lease of {key} left by an earlier worker (issue is fm:{issue.state})")
                self.control.drop_claim(key, marker)
                done.append(key)
            except Exception as e:
                self.log(f"requeue of {key} failed; its lease expires instead: {e}")
        return done

    def reconcile_claimed(self, force: bool = False) -> None:
        """Issues labelled fm:claimed that no lease covers (a crash between steps, a manual
        release) would otherwise wait forever."""
        if not force and time.monotonic() - self._last_reconcile < RECONCILE_EVERY_S:
            return
        self._last_reconcile = time.monotonic()
        for repo in self.cfg.repos:
            try:
                claimed = [i for i in self.queue.list(repo.name, "claimed") if i.key not in self.running]
                if not claimed:
                    continue
                self.control.refresh()       # leases are pushed before labels: this view is current
                for i in claimed:
                    if self.control.lease(i.key) is not None:
                        continue
                    rec = self.control.task(i.key)
                    if rec["state"] == "claimed":                       # a run vanished between steps
                        self.control.set_task_state(i.key, "ready", expect=("claimed",))
                        rec["state"] = "ready"
                    if rec["state"] in state.CLAIMABLE:
                        self.queue.set_state(repo.name, i.number, "ready")
                        self._comment(repo.name, i.number, "Workcard: marked claimed but no worker holds "
                                                           "it. Requeued.")
                        self.log(f"reconciled orphaned claim {i.key}")
                    elif rec["state"] in QUEUE_STATES:                  # finished: just fix the label
                        self.queue.set_state(repo.name, i.number, rec["state"])
            except Exception as e:
                self.log(f"reconcile {repo.name} failed: {e}")

    def _load_mandates(self) -> dict[str, list]:
        """Active milestone mandates with their usage, for this pass. Lists every repo up front (the
        spend and attempt limits span repos); returns those listings so each repo is listed once."""
        self._mandates, self._eff_ms = {}, {}
        try:
            active = mandate.active(self.control.mandates())
        except Exception as e:
            self.log(f"cannot read mandates: {e}")
            return {}
        if not active:
            return {}
        listed = {}
        for repo in self.cfg.repos:
            try:
                listed[repo.name] = self.queue.list(repo.name)
            except Exception as e:
                self.log(f"cannot list {repo.name}: {e}")
        everything = [i for group in listed.values() for i in group]
        cards = forecast.cards_for(everything)
        self._eff_ms = {k: c.milestone for k, c in cards.items() if c}
        results, recs = self.control.results(), {r["key"]: r for r in self.control.tasks()}
        self._mandates = {n: (m, mandate.status(m, everything, results, recs, self.cfg.subscription))
                          for n, m in active.items()}
        return listed

    def _auto_rebuild(self, issues: list) -> None:
        """Under a mandate with auto_rebuild: a verified task whose upstream commit moved is sent back
        for a new generation, while attempts and spend allow. Waits while an upstream is being redone."""
        for name, (m, st) in getattr(self, "_mandates", {}).items():
            if not m["policy"].get("auto_rebuild"):
                continue
            for i in issues:
                if self._eff_ms.get(i.key) != name or i.closed or i.state not in ("verified", "review", "done"):
                    continue
                rec = self.control.task(i.key)
                rebuildable = rec["state"] == "verified" or (rec["state"] == "done" and rec.get("kind") == "job")
                stale = state.stale_inputs(rec, self.control.task) if rebuildable else []
                if not stale or any(s["now"] is None for s in stale):
                    continue
                reason = mandate.block_reason(m, st, i.key, state.attempts(rec), rec.get("tooling_streak") or 0)
                if reason:
                    self._skip_once(i.key, f"rebuild:{rec['generation']}", reason)
                    continue
                if self.control.rebuild_stale(i.key, f"mandate:{name}"):
                    self.queue.set_state(i.repo, i.number, "ready")
                    self.log(f"mandate {name}: rebuilding {i.key}, {', '.join(s['key'] for s in stale)} moved")
            self._retry_failed_checks(name, m, st, issues)

    def _announce_mandate_limits(self, issues: list) -> None:
        """A mandate that caps (spend, or a card out of attempts) stops its milestone; one at 80% of its spend is about
        to. Say so once, on the milestone's issue, so the board does not sit idle with only worker.log knowing. The
        first worker to write the marker comments; a new approval (a new digest) may warn again."""
        for name, (m, st) in getattr(self, "_mandates", {}).items():
            items = [(lim, True) for lim in st.get("limits", [])] + [(w, False) for w in st.get("warnings", [])]
            if not items:
                continue
            target = mandate.milestone_issue(issues, name)
            for item, capped in items:
                tag = f"{item['kind']}-{metrics.safe_series(item.get('key') or '')}".rstrip("-")
                marker = f"mandate-alerts/{mandate.slug(name)}/{str(m.get('digest', ''))[:12]}-{tag}.json"
                if (self.control.root / marker).exists():
                    continue
                try:
                    if not self.control.write_once(marker, {"milestone": name, "detail": item["detail"], "at": iso(),
                                                            "host": self.cfg.host, "issue": target.key if target else None}):
                        continue
                    if target is not None:
                        self._comment(target.repo, target.number, mandate.alert_text(m, item, capped))
                    self.log(f"mandate {name}: {'limit reached' if capped else 'warning'}: {item['detail']}"
                             + (f" (said so on {target.key})" if target else ""))
                except Exception as e:
                    self.log(f"mandate {name}: could not announce {item['detail']}: {e}")

    def _publish_handoffs(self, issues: list) -> None:
        """When a milestone's candidate is playable (built, current, reviews passed, packaged), record the
        handoff once for that exact commit and queue the alert. Anything else changes nothing."""
        self._handoffs_now = []
        if not getattr(self, "_mandates", None):
            return
        results, recs = self.control.results(), {r["key"]: r for r in self.control.tasks()}
        for name, (m, _) in self._mandates.items():
            cand = mandate.candidate(issues, recs, name, m["policy"], results)
            if not cand or not cand["playable"]:
                continue
            h = mandate.handoff(m, cand, results, recs)
            if self.control.write_handoff(h):
                self.log(f"mandate {name}: playable build at {h['sha'][:12]}")
            self._handoffs_now.append(h)

    def _retry_failed_checks(self, name: str, m: dict, st: dict, issues: list) -> None:
        """A card blocked because its checks failed gets a new generation that sees exactly what failed
        (the failure is kept in its history), while attempts and spend allow. Anything else needs a person."""
        for i in issues:
            if self._eff_ms.get(i.key) != name or i.closed or i.state != "blocked":
                continue
            rec = self.control.task(i.key)
            if rec["state"] != "blocked" or not rec.get("failed_checks") or rec.get("tooling"):
                continue                                       # a tooling block waits for a person
            reason = state.repeat_stop(rec, approval.digest(i)) or \
                mandate.block_reason(m, st, i.key, state.attempts(rec), rec.get("tooling_streak") or 0)
            if reason:
                self._skip_once(i.key, f"retry:{rec['generation']}", reason)
                continue
            if self.control.set_task_state(i.key, "ready", expect=("blocked",), retried_by=f"mandate:{name}",
                                           failed_checks=None):
                self.queue.set_state(i.repo, i.number, "ready")
                self.log(f"mandate {name}: retrying {i.key} after failed checks: {', '.join(rec['failed_checks'])[:200]}")

    def _retry_base_red(self, repo: str, issues: list) -> None:
        """A card blocked by pre-flight (a check red on the untouched base) goes back to ready as soon as its code
        repo's base branch points at a different commit: the base was fixed or moved, so the next run re-checks it.
        Pre-flight blocks are not attempts, so this never spends the card's mandate; a base that stays red keeps it
        blocked without any run at all."""
        heads: dict[str, str | None] = {}
        for i in issues:
            if i.closed or i.state != "blocked":
                continue
            rec = self.control.task(i.key)
            red = rec.get("base_red")
            if rec.get("state") != "blocked" or not red or not red.get("sha"):
                continue
            code_repo = red.get("repo") or repo
            if code_repo not in heads:
                heads[code_repo] = self._base_head(code_repo)
            head = heads[code_repo]
            if not head or head == red["sha"]:
                continue
            if self.control.set_task_state(i.key, "ready", expect=("blocked",), retried_by="base-moved",
                                           failed_checks=None, tooling=None, base_red=None, blocked_reason=None):
                self.queue.set_state(i.repo, i.number, "ready")
                self.log(f"{i.key}: base moved {red['sha'][:12]} -> {head[:12]} since its pre-flight failed; ready again")

    def _take_change_requests(self, rec: dict, listed: list[str], code_repo: str) -> dict:
        """A listed reviewer asked for changes on the card's pull request, at exactly the verified commit: their text and
        line comments are recorded as a defect, and a correction is filed, approved by them, as `work correct --now`
        does. Each review is taken once. Anyone else's review is not read further than its author. Returns the
        card's record as it is afterwards."""
        from .. import people
        key, sha = rec["key"], rec["verified"]["sha"]
        names_ = {x.lower() for x in listed}
        for q in self.queue.pr_change_requests(code_repo, rec["verified"]["branch"]):
            who, rid = q["login"], q["id"]
            if who.lower() not in names_ or not rid:
                continue
            if q["commit"] != sha:
                self._skip_once(key, f"changes:{rid}", f"{who} asked for changes on {str(q['commit'])[:12]}, not on the verified "
                                                       f"commit {sha[:12]}; not taken")
                continue
            had = next((r for r in rec.get("reviews") or [] if r.get("github_review") == rid), None)
            if had and (had.get("correction") or had.get("no_correction")):
                continue
            refused = people.check_card(self.cfg, self.control, self.queue, people.ACCEPT, key, login=who)
            if refused:
                self._skip_once(key, f"changes:{rid}", f"change request on GitHub not taken: {refused}")
                continue
            if not had:
                lines = [f"- `{c['path']}:{c['line']}`: {c['body']}" if c.get("line") else f"- `{c['path']}`: {c['body']}"
                         for c in self.queue.pr_review_comments(code_repo, q["pr"], rid) if c["body"]]
                note = "\n".join(x for x in (q["body"], "\n".join(lines)) if x)
                if not note:
                    self._skip_once(key, f"changes:{rid}", f"{who} asked for changes on GitHub without saying which; not taken")
                    continue
                ok, msg = self.control.add_review(key, sha, who, f"github-{who}", "defect", note,
                                                  extra={"github_review": rid})
                self.log(f"{key}: {msg}")
                if not ok:                           # another machine took it, or the card moved on
                    return self.control.task(key)
            if people.check_card(self.cfg, self.control, self.queue, people.RELEASE, key, login=who):
                new, why = mandate.settle(self.queue, self.control, self.cfg, key, sha, force=True)
                self._say_needs_approval(key, new, why)
                outcome = "filed" if new else "left_out"
            else:
                new, why, outcome = mandate.correct_as_person(self.queue, self.control, self.cfg, key, sha, who, True,
                                                              "changes requested on GitHub")
            said = f"correction {new}" if new else "no correction"
            self.log(f"{key}: {who} asked for changes on GitHub -> {said} ({outcome})")
            waits = f", which waits for `work approve {new}`" if new and outcome == "filed" and mandate.needs_approval(why) else ""
            self._comment(code_repo, q["pr"], (
                f"Workcard: the changes {who} asked for are in {said}{waits}. Its result comes as a new pull request." if new else
                f"Workcard: the changes {who} asked for are recorded, but no correction was filed: {why}."))
            rec = self.control.task(key)
        return rec

    def _retry_tooling(self, repo: str, issues: list) -> None:
        """A card blocked for tooling (a crash on a GitHub or network error, an agent that exited without a change, a
        refused tool, a prompt that was not delivered) goes back to ready by itself, `[defaults] tooling_retries` times in
        a row (default 2), each after `tooling_retry_minutes` (default 5), and says so once on the card. Any machine's
        pass does it, so the retry may land on another host. Such a run never counted toward `max_attempts`, so this
        spends nothing of a mandate. After the last retry the block is triaged like any other (`_finish`,
        `_triage_spent_tooling`): the lead, then the director, then the person.
        2026-11-26: until now every tooling block waited for a person's `work retry`; #1553 sat an hour on 25 Nov for one
        failed `gh issue edit`, and a weekend has nobody to type it."""
        retries, wait_s = config.tooling_retries(self.cfg), config.tooling_retry_seconds(self.cfg)
        if retries <= 0:
            return
        for i in issues:
            if i.closed or i.state != "blocked" or i.key in self.running:
                continue
            rec = self.control.task(i.key)
            if not state.tooling_retry_due(rec, retries, wait_s):
                continue
            n, kind = int(rec.get("tooling_streak") or 0), (rec.get("tooling") or {}).get("kind") or "tooling"
            gen = rec.get("generation")

            def mutate(root, key=i.key, gen=gen, n=n, kind=kind):
                r = state.read(root, key)
                if r["state"] != "blocked" or r.get("generation") != gen or not r.get("tooling"):
                    return False                       # another machine retried it, or a person moved it on
                r.update(state="ready", retried_by="foreman:tooling", failed_checks=None, tooling=None,
                         tooling_retry={"n": n, "of": retries, "kind": kind, "at": iso(), "by": self.cfg.host})
                r.pop("blocked_reason", None)
                state.write(root, r, f"tooling block ({kind}): automatic retry {n} of {retries}")
                return True
            try:
                if not self.control.transact(mutate, f"tooling retry {i.key}"):
                    continue
                self.log(f"{i.key}: tooling block ({kind}); retrying by itself, {n} of {retries}")
                self.queue.set_state(i.repo, i.number, "ready")
                self._comment(i.repo, i.number,
                              f"Workcard: that block was the tooling's, not the card's ({kind}); it is ready again "
                              f"(automatic retry {n} of {retries}, not counted toward max_attempts). If it blocks the "
                              "same way after the last retry, the team lead and the director decide.")
            except Exception as e:                     # the state is authoritative; the label follows on a later pass
                self.log(self.redact(f"{i.key}: tooling retry not fully published: {type(e).__name__}: {e}"))

    def _triage_spent_tooling(self, issue: Issue, card: TaskCard, r: Running, wt: Path | None, what: str) -> None:
        """A run that crashed (no result, perhaps no worktree) after the automatic tooling retries were used up: the
        lead triages it when there is a clean worktree to read. Otherwise the automatic director gets it, as for any
        block no lead could triage: a triage in a worktree the crash left changed would be void for changes it never
        made, and without a worktree no lead session can run at all (the director then says so on the card). With
        retries left this does nothing: `_retry_tooling` sends the card again."""
        if r.lost or card.type != "agent" or not studio.studio(self.cfg).get("triage", True):
            return
        rec = self.control.task(issue.key)
        if rec.get("generation") != r.generation or \
                not state.tooling_retries_spent(rec, config.tooling_retries(self.cfg)):
            return
        team = self.team_of(issue, card)
        if not team:
            return
        here = wt if wt is not None and Path(wt).exists() else None
        result = {"key": issue.key, "run_id": r.run_id, "generation": r.generation, "tested_sha": "", "base_sha": "",
                  "stages": [], "state": "blocked", "push_error": None, "crash": what[:400]}
        if team.lead and here is not None and not self._review_dirty(here):
            with self._reviewing(issue.key, "lead triage", self._acting_lead(team)[0] or team.lead):
                self._lead_triage(issue, card, team, here, result)
        else:
            self._director_turn(issue, card, team, here, result, {
                "kind": "no-triage", "why": "the run crashed" + (
                    " before it had a worktree" if here is None else " and left its worktree changed"
                    if team.lead else " and the team has no lead to triage it")})

    def _base_head(self, code_repo: str) -> str | None:
        """The commit the repo's base branch points at on origin now, or None when it cannot be read."""
        try:
            rc = self.cfg.repo(code_repo)
            out = self._git(self._repo_dir(code_repo), "ls-remote", "origin", f"refs/heads/{rc.base}", check=False).stdout.split()
            return out[0] if out else None
        except Exception:
            return None


    # -- control state is authoritative; GitHub is a projection --------------------------------
    def reconcile_states(self, repo: str, issues: list) -> None:
        """Roll up parents, detect merges, take PR approvals from listed reviewers, and project the
        control repo's task states onto labels (issues whose labels drifted or whose publish failed)."""
        recs = {r["key"]: r for r in self.control.tasks() if r["key"].startswith(repo + "#")}
        cards = {}
        for i in issues:
            try:
                cards[i.key] = parse_card(i.body)
            except CardError:
                pass
        # planned parents are done when every child is accepted, merged or done
        children: dict[str, list] = {}
        for k, c in cards.items():
            if c.parent is not None:
                children.setdefault(f"{repo}#{c.parent}", []).append(k)
        for i in issues:
            kids = children.get(i.key)
            # decided from control state, not the parent's label (a label may already say done)
            if kids and not state.satisfied(recs.get(i.key)) and \
                    all(state.satisfied(recs.get(k), self.control.task) for k in kids):
                if self.control.set_task_state(i.key, "done", expect=(None, "ready", "planned"), kind="parent"):
                    recs[i.key] = self.control.task(i.key)
                    self.log(f"{i.key}: all children delivered -> done")
                    if getattr(cards.get(i.key), "source", None):      # planned from a plain issue: its author hears
                        from .. import sources
                        if sources.tell(self.cfg, self.queue, self.control, cards[i.key], i.key, "done"):
                            self.log(f"{i.key}: told its source {cards[i.key].source} that the work is done")
        self._follow_github_closes(repo, issues, recs)
        # merges are established by git ancestry of the accepted commit, never by a label
        accepted = [r for r in recs.values() if r.get("state") == "accepted"]
        if accepted and time.monotonic() - self._last_merge_check.get(repo, 0) > MERGE_CHECK_S:
            self._last_merge_check[repo] = time.monotonic()
            for rec in accepted:
                if self._merged(rec):
                    self.control.set_task_state(rec["key"], "merged", expect=("accepted",),
                                                merged={"into": self.cfg.repo(rec.get("code_repo") or repo).base,
                                                        "at": iso()})
                    recs[rec["key"]] = self.control.task(rec["key"])
                    self.log(f"{rec['key']}: accepted commit is in the base branch -> merged")
                    if cards.get(rec["key"]) is not None:
                        try:
                            self.resolve_corrected(rec, cards[rec["key"]], cards)
                        except Exception as e:
                            self.log(f"{rec['key']}: could not resolve the task it corrects yet: {e}")
        self._resolve_landed_corrections(recs, cards)
        # a PR approval accepts only when a listed reviewer approved exactly the verified head
        from ..people import reviewers as listed_reviewers
        listed = listed_reviewers(self.cfg)         # with people configured, accept() also checks the card's team
        if listed:
            from ..accept import accept
            for rec in [r for r in recs.values() if r.get("state") == "verified" and r.get("verified")]:
                v = rec["verified"]
                try:                                 # before the approvals: a change request stands against them
                    rec = self._take_change_requests(rec, listed, rec.get("code_repo") or repo)
                except Exception as e:
                    self.log(self.redact(f"{rec['key']}: could not take a change request from GitHub: {type(e).__name__}: {e}"))
                for a in self.queue.pr_approvals(rec.get("code_repo") or repo, v["branch"]):
                    if a["login"] in listed and a.get("commit") == v["sha"]:
                        if state.open_defects(rec):      # a person overrides that explicitly; a PR approval is not it
                            self._skip_once(rec["key"], "defect:" + v["sha"], "PR approved, but a defect review is open "
                                            f"on this commit; not accepted (`work accept {rec['key']} --sha {v['sha']} --override-defect`)")
                            break
                        from .. import people
                        refused = people.check_card(self.cfg, self.control, self.queue, people.ACCEPT, rec["key"],
                                                    login=a["login"])
                        if refused:                  # an owner of another team approved it: said once, not each pass
                            self._skip_once(rec["key"], f"people:{a['login']}:{v['sha']}", f"PR approval not taken: {refused}")
                            continue
                        ok, msg = accept(self.cfg, self.queue, self.control, rec["key"], v["sha"], a["login"],
                                         via="PR approval")
                        self.log(f"{rec['key']}: {msg}")
                        if ok:
                            recs[rec["key"]] = self.control.task(rec["key"])
                        break
        # PRs that should exist but could not be opened when the task was verified
        for rec in recs.values():
            if rec.get("state") == "verified" and rec.get("publish") in ("draft_pr", "pr") \
                    and rec.get("published") is False and rec["key"] not in self.running:
                v = rec.get("verified") or {}
                code_repo = state.code_repo(rec)
                # the verifying worker (or another reconciler) holds the publish claim: opening a PR here
                # too would race it and leave two PRs for one head
                if publish_claim_held(rec, by_other_than=self.cfg.host) or \
                        not self.control.claim_publish(rec["key"], v.get("generation", rec["generation"])):
                    continue
                try:
                    number = rec["key"].rpartition("#")[2]
                    ref = f"#{number}" if code_repo == repo else rec["key"]
                    url = self.queue.open_pr(code_repo, v["branch"], self.cfg.repo(code_repo).base,
                                             f"#{number} {rec.get('title', '')}".strip(),
                                             f"Verified at `{v['sha']}` (generation {v['generation']}); evidence in "
                                             f"the control repo under runs/. Ready for review.\n\nCloses {ref}",
                                             draft=rec["publish"] == "draft_pr")
                    self.control.mark_published(rec["key"], v["generation"], url)
                    self.log(f"{rec['key']}: opened its PR")
                except Exception as e:
                    self.log(f"{rec['key']}: PR still not opened: {e}")
        self._close_stale_prs(repo, recs)
        try:
            self._review_rounds(repo, recs, {i.key: i for i in issues})
        except Exception as e:
            self.log(self.redact(f"review rounds in {repo} failed: {type(e).__name__}: {e}"))
        try:
            self._studio_accept(repo)
        except Exception as e:
            self.log(f"studio acceptance in {repo} failed: {e}")
        try:
            followups.sweep(self, repo, recs, {i.key: i for i in issues})
        except Exception as e:
            self.log(self.redact(f"follow-up notes in {repo} failed: {type(e).__name__}: {e}"))
        # projection: labels follow the control state (skip what this machine is publishing right now)
        behind = [i for i in issues if (recs.get(i.key) or {}).get("state") not in (None, i.state)
                  and (recs.get(i.key) or {}).get("state") in QUEUE_STATES and i.key not in self.running]
        if behind:
            # `recs` and `issues` were read at the start of this pass. A card another machine runs may have moved on
            # since: its record said `claimed`, that machine has verified it and written `fm:verified`, and writing
            # `claimed` now would put the old label back until the next pass. The state is read again, from a
            # control repo fetched now: a state is pushed before its label is written, so this view is not behind it.
            try:
                self.control.refresh()
            except Exception as e:
                self.log(f"labels in {repo} not projected this pass: the control repo could not be read ({e})")
                behind = []
        for i in behind:
            want = self.control.task(i.key).get("state")
            if want and want in QUEUE_STATES and i.key not in self.running:
                self.queue.set_state(i.repo, i.number, want)       # a label that is right already is left alone

    def _close_stale_prs(self, repo: str, recs: dict) -> None:
        """Close PRs that no longer stand for current work: the PR of a cancelled or superseded task, and a
        PR of an earlier generation that a newer one replaced. Branches are kept (pinned work may use them)."""
        for rec in recs.values():
            if rec["key"] in self.running:
                continue
            urls = list(rec.get("prs_to_close") or [])
            reason = {"cancelled": "the task was cancelled",
                      "superseded": f"the task was superseded by {rec.get('superseded_by', 'a correction')}"}
            if rec.get("state") in PR_CLOSING_STATES and rec.get("pr") and not rec.get("pr_closed"):
                urls.append(rec["pr"])
            for url in dict.fromkeys(urls):
                why = reason.get(rec.get("state")) if url == rec.get("pr") else \
                    f"generation {rec.get('generation')} replaced it ({rec.get('pr')})"
                try:
                    self.queue.close_pr(state.code_repo(rec), url, f"Workcard: closing this PR because {why}. "
                                                                  "The branch is kept.")
                    self.control.mark_pr_closed(rec["key"], url)
                    self.log(f"{rec['key']}: closed PR {url} ({why})")
                except Exception as e:
                    self.log(f"{rec['key']}: could not close PR {url} yet: {e}")

        if flow.one_pr(self.cfg):
            self._one_pr_per_job(recs)

    def _one_pr_per_job(self, recs: dict) -> None:
        """`[flow] one_pr_per_job`: an open job shows one PR, its last correction's. The others are closed with a link
        (their branches and commits stay: reviews and the merge queue pin them) and the right one is reopened if that
        correction is cancelled. The control repo decides which machine does it; a failed GitHub call gives it back."""
        close, reopen = flow.pr_plan(list(recs.values()))
        for rec, keep in [*close, *((r, None) for r in reopen)]:
            key, url, by = rec["key"], rec["pr"], keep["pr"] if keep else None
            try:
                if not self.control.mark_pr_superseded(key, url, by):
                    continue
                try:
                    if keep:
                        self.queue.close_pr(state.code_repo(rec), url, f"Workcard: {by} ({keep['key']}) replaces this PR: "
                                            "one pull request per job. The branch is kept.")
                    else:
                        self.queue.reopen_pr(state.code_repo(rec), url, "Workcard: this PR stands for its job again.")
                except Exception:
                    self.control.mark_pr_superseded(key, url, None if keep else "(not reopened yet)")
                    raise
                self.log(f"{key}: " + (f"closed PR {url}, {by} replaces it" if keep else f"reopened PR {url}"))
            except Exception as e:
                self.log(f"{key}: could not {'close' if keep else 'reopen'} PR {url} yet: {e}")

    def _follow_github_closes(self, repo: str, issues: list, recs: dict) -> None:
        """An issue closed on GitHub by hand (or by merging its PR there) ends its task: merged when its verified
        commit reached the base branch, otherwise cancelled. Without this, Workcard keeps showing work as verified,
        blocked or ready long after the person moved on."""
        for i in issues:
            rec = recs.get(i.key)
            if not i.closed or not rec or i.key in self.running:
                continue
            st = rec.get("state")
            if st not in ("verified", "blocked", "ready", "proposed", "planned", "accepted", None):
                continue
            if st == "accepted":
                # accepted but closed: merged if its commit landed (the merge check below); otherwise the director
                # dropped it (e.g. main already holds a newer version), so it is superseded and leaves the queue
                if self._merged(rec):
                    continue
                if self.control.set_task_state(i.key, "superseded", expect=("accepted",),
                                               superseded={"at": iso(), "reason": "issue closed on GitHub"}):
                    recs[i.key] = self.control.task(i.key)
                    try:
                        self.queue.set_state(i.repo, i.number, "superseded")
                    except Exception:
                        pass
                    self.log(f"{i.key}: superseded: accepted but its issue was closed on GitHub without merging")
                continue
            sha = (rec.get("verified") or {}).get("sha") if st == "verified" else None
            if sha and self._merged(rec, sha):
                ok = self.control.set_task_state(i.key, "merged", expect=("verified",),
                                                 merged={"into": self.cfg.repo(state.code_repo(rec)).base, "at": iso(),
                                                         "via": "github", "sha": sha, "accepted": False})
                label, why = "merged", "its verified commit is in the base branch (merged on GitHub)"
            else:
                ok = self.control.set_task_state(i.key, "cancelled", expect=(st,),
                                                 cancelled={"at": iso(), "reason": "issue closed on GitHub"})
                label, why = "cancelled", "its issue was closed on GitHub"
            if ok:
                recs[i.key] = self.control.task(i.key)
                try:
                    self.queue.set_state(i.repo, i.number, label)
                except Exception:
                    pass
                self.log(f"{i.key}: {label}: {why}")

    def resolve_corrected(self, rec: dict, card: TaskCard | None, cards: dict | None = None,
                          states: tuple = state.RESOLVABLE) -> str | None:
        """A correction (`fixes:` / `corrects:`, both if a card sets both) has merged: every task it corrected, up the
        whole chain (A <- B <- C: C merging resolves B and A), leaves the director's desk. Each is merged when its own
        commit is now in the base branch (a `fixes:` card builds on it), else superseded by the merged correction.
        Idempotent: an already resolved task is walked through, never changed, so the reconciler re-runs it on every
        pass (reconcile_states) and a resolve that failed at merge time is retried there. Returns the first task's
        new state, or None when there was nothing left to resolve."""
        first, seen = None, {rec["key"]}
        todo = state.correction_targets(rec["key"], card, rec)
        while todo:
            okey = todo.pop(0)
            if okey in seen:
                continue
            seen.add(okey)
            orig = self.control.task(okey)
            new = self._resolve_one(rec, okey, orig, states)
            first = first or new
            if new or orig.get("state") in ("superseded", "merged"):      # walk on up through what is resolved
                todo += state.correction_targets(okey, self._card_of(okey, cards), self.control.task(okey))
        return first

    def _card_of(self, key: str, cards: dict | None = None) -> TaskCard | None:
        if cards and key in cards:
            return cards[key]
        try:
            repo, _, n = key.rpartition("#")
            return parse_card(self.queue.get(repo, int(n)).body)
        except Exception:
            return None

    def _resolve_one(self, rec: dict, okey: str, orig: dict, states: tuple = state.RESOLVABLE) -> str | None:
        """Resolve one task that the merged correction `rec` corrected (directly or through the chain)."""
        st = orig.get("state")
        if st not in states or not orig.get("generation"):
            return None
        repo, _, target = okey.rpartition("#")
        sha = (orig.get("accepted") or orig.get("verified") or {}).get("sha")
        if sha and self._merged(orig, sha):
            ok = self.control.set_task_state(okey, "merged", expect=(st,), merged={
                "into": self.cfg.repo(state.code_repo(orig)).base, "at": iso(), "via": f"correction {rec['key']}",
                "sha": sha, "accepted": st == "accepted"})
            new, why = "merged", f"its commit landed with its correction {rec['key']}"
        else:
            ok = self.control.set_task_state(okey, "superseded", expect=(st,), superseded_by=rec["key"],
                                             superseded={"at": iso(), "reason": f"its correction {rec['key']} merged"})
            new, why = "superseded", f"its correction {rec['key']} merged"
        if not ok:
            return None
        try:
            self.queue.set_state(repo, int(target), new)
            self._comment(repo, int(target), f"Workcard: {new}: {why}. Nothing more to decide here.")
        except Exception as e:
            self.log(f"{okey}: {new}, but the label waits for the reconciler: {e}")
        self.log(f"{okey}: {new} ({why})")
        return new

    def _resolve_landed_corrections(self, recs: dict, cards: dict) -> None:
        """Every pass: a merged correction whose chain still has an open original (its resolve failed, or ran
        before the chain was known) resolves it now. Cheap: it only acts where an original is still open."""
        lookup = lambda k: recs.get(k) or self.control.task(k)
        for rec in [r for r in recs.values() if r.get("state") == "merged"]:
            card = cards.get(rec["key"])
            todo, seen, open_ = state.correction_targets(rec["key"], card, rec), {rec["key"]}, False
            while todo and not open_:
                k = todo.pop(0)
                if k in seen:
                    continue
                seen.add(k)
                o = lookup(k)
                if o.get("state") in LATE_RESOLVE and o.get("generation"):
                    open_ = True
                elif o.get("state") in ("superseded", "merged"):
                    todo += state.correction_targets(k, cards.get(k), o)
            if not open_:
                continue
            try:
                if self.resolve_corrected(rec, card, cards, LATE_RESOLVE):
                    recs.update({r["key"]: r for r in self.control.tasks() if r["key"] in recs})
            except Exception as e:
                self.log(f"{rec['key']}: could not resolve the task it corrects yet: {e}")

    def _merged(self, rec: dict, sha: str | None = None) -> bool:
        """Merged = the accepted commit is in the base branch, or GitHub merged the task's PR while
        its head was exactly the accepted commit (squash and rebase merges create new commits)."""
        code_repo = state.code_repo(rec)
        repo_dir = self._repo_dir(code_repo)
        sha = sha or (rec.get("accepted") or {}).get("sha")
        if not sha:
            return False
        branch = (rec.get("verified") or {}).get("branch") or rec.get("branch")
        if branch:
            pr = self.queue.pr_merge(code_repo, branch)
            if pr.get("merged") and pr.get("head") == sha:
                return True
        if not (repo_dir / ".git").exists():
            return False
        with self._repo_lock(code_repo):
            self._git(repo_dir, "fetch", "-q", "origin", check=False)
            base = self.cfg.repo(code_repo).base
            return self._git(repo_dir, "merge-base", "--is-ancestor", sha, f"origin/{base}", check=False).returncode == 0

    def _keep_failed(self) -> str:
        return worktrees.keep_policy(self.cfg)

    def _expire_artifacts(self) -> None:
        """`[artifacts] keep_days`: drop the stored files of finished cards (artifacts.expire). Every few hours is
        enough, and a `gh-release` store is asked over the network. Never raises."""
        if artifacts.keep_days(self.cfg) is None:
            return
        last = getattr(self, "_last_artifact_expiry", None)
        if last is not None and time.monotonic() - last < ARTIFACT_EXPIRY_S:
            return
        self._last_artifact_expiry = time.monotonic()
        try:
            gone = artifacts.expire(self.cfg, lambda key: self.control.task(key).get("state"))
        except Exception as e:
            self.log(f"artifact retention failed: {type(e).__name__}: {e}")
            return
        if gone:
            self.log(f"artifact retention: removed the files of {len(gone)} finished run(s) "
                     f"(older than [artifacts] keep_days = {artifacts.keep_days(self.cfg):g})")

    def _collect_worktrees(self, force: bool = False) -> list[Path]:
        """Free the disk. A finished task's worktrees (merged, done, cancelled, superseded) go at once (or after
        `[defaults] gc_days`). Of an open task, the running generation and the verified one (review evidence) stay;
        of its failed generations `keep_failed_worktrees` keeps the latest (default), all, or none. At most
        `max_failed_worktrees` failed ones stay on this machine, the oldest go first. Warm Unity checkouts are never
        touched. Returns the removed folders.

        `force` is the low-disk call: it skips the throttle and ignores `gc_days` (a grace period is a luxury the
        machine no longer has; 2026-11-28 WIN filled its disk behind finished cards' worktrees). A folder with no
        `.foreman/card.json` (a run that died before writing it) belongs to no card: it goes once nothing runs there
        and it is `worktrees.ORPHAN_AGE_S` old."""
        if not force and time.monotonic() - self._last_gc < GC_EVERY_S:
            return []
        self._last_gc = time.monotonic()
        self._expire_artifacts()
        with self.mu:
            running = {k: r.generation for k, r in self.running.items()}
        doomed = worktrees.plan(self.cfg, self.control, running, pressure=force, keep_failed=self._keep_failed())
        removed = []
        for wt, repo, key, why in doomed:
            if (self._repo_dir(repo) / ".git").exists():
                with self._repo_lock(repo):
                    self._git(self._repo_dir(repo), "worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
            if not wt.exists():
                removed.append(wt)
                self.log(f"collected worktree {wt.parent.name}/{wt.name} ({key}: {why})")
        return removed

    def _run_schedules(self, at=None) -> list[int]:
        """File due scheduled cards (e.g. the nightly build). The first worker to write the day's marker
        files it; defined in team.toml (the trusted control repo), so it is approved on creation."""
        from datetime import datetime
        local = at or datetime.now()
        day = local.strftime("%Y-%m-%d")
        filed = []
        for sch in self.cfg.schedules or []:
            name = sch.get("name") or "schedule"
            if (name, day) in self._fired or not schedule_due(sch, local):
                continue
            self._fired.add((name, day))
            marker = f"schedules/{metrics.safe_series(name)}/{day}.json"
            try:
                if not self.control.write_once(marker, {"name": name, "host": self.cfg.host, "at": iso()}):
                    continue
                filed.append(self._file_scheduled(sch, name))
                self.log(f"schedule {name}: filed {filed[-1]}")
            except Exception as e:
                self.log(f"schedule {name} failed: {e}")
        return filed

    def _file_scheduled(self, sch: dict, name: str) -> int:
        from .. import recipes
        from ..taskspec import TaskCard, render_body
        repo = sch.get("repo") or (self.cfg.repos[0].name if len(self.cfg.repos) == 1 else None)
        if not repo:
            raise ValueError("schedule needs `repo` when several repos are configured")
        by = f"schedule:{name}"
        if sch.get("recipe"):
            found = recipes.find(self.cfg, repo, cwd=self.cfg.home)
            n, _ = recipes.file(self.cfg, self.queue, self.control, repo, found, sch["recipe"],
                                dict(sch.get("params") or {}), approve_by=by, scheduled=True)
            return n
        card = TaskCard.model_validate(sch["card"])
        title, body = sch.get("title") or f"{name} {iso()[:10]}", render_body(card, f"Scheduled by `{name}` in team.toml.")
        n = self.queue.create(repo, title, body, ["fm:proposed"])
        approval.record_written(self.control, self.queue, repo, n, by, body, title)   # TextChanged: it stays proposed
        self.queue.set_state(repo, n, "ready")
        return n

    def _daily_history(self, issues: list) -> None:
        """Once a day, the first worker records done/scope per milestone for the burn-up chart."""
        day = now().strftime("%Y-%m-%d")
        if getattr(self, "_history_day", None) == day or not issues:
            return
        try:
            self.control.write_once(f"history/{day}.json", {"date": day, "milestones": forecast.milestone_counts(issues)})
            self._history_day = day
        except Exception as e:
            self.log(f"history snapshot failed: {e}")

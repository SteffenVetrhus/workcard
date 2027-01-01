"""Reviews of a verified commit: dispatching review roles and the lead's review, who reviews, rounds and their attempts, and settling a round.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import shutil
import threading
from contextlib import contextmanager
from pathlib import Path

from .. import approval, config, followups, limits, mandate, names, reviewbar, state, studio
from ..taskspec import CardError, parse_card
from ..util import ProcessScope, read_json
from .briefs import _record_file, lead_prompt, review_prompt
from .common import LEAD_DIFF_CHARS, REVIEW_BY, SKILL_MAX_CHARS, _age_min, fresh_dir
from .session_results import automated_verdict


class ReviewsMixin:
    """Reviews of a verified commit: dispatching review roles and the lead's review, who reviews, rounds and their attempts, and settling a round."""

    @contextmanager
    def _reviewing(self, key: str, kind: str, vendor: str):
        """Mark what a slot does while a review (or triage) runs, so the heartbeat shows it. With `[slots] review = N`
        in worker.toml, a review moves to one of N review slots when one is free and gives its agent slot back to
        builds; without it (the default), or with every review slot taken, the review keeps the slot it has."""
        with self.mu:
            users = self._slot_users_locked()
            review_free = sum(1 for u in users if u["slot"] == "review") < int(self.cfg.slots.get("review", 0) or 0)
            r = self.running.get(key)
            side = r is None
            if r is not None:
                r.activity = kind
                r.review_slot = r.review_slot or review_free
            else:
                self._side[key] = {"key": key, "kind": kind, "vendor": vendor,
                                   "slot": "review" if review_free else "agent"}
        self._kick_heartbeat()
        try:
            yield
        finally:
            with self.mu:
                if side:
                    self._side.pop(key, None)
                elif self.running.get(key) is r:
                    r.activity = "finishing"    # a review slot it took stays taken until the run ends: no overcommit
            self._kick_heartbeat()

    # -- review roles Workcard dispatches itself ------------------------------------------------------------
    def _review_over(self, issue, sha: str, role: str, why: str, detail: str = "") -> dict | None:
        """The dispatched review of `role` ended (`why`: state.REVIEW_ENDINGS, or "recorded" for a verdict): close its
        attempt in the control repo. A stop of this worker ends it as "interrupted", which is given back, not counted.
        When a counted ending uses up the attempts, say once, on the card, how many times it tried and why each ended.
        Returns the dispatch record, or None when none was open (nothing was dispatched for it, or it was closed already).
        2026-11-25: a review killed by an `work update` ended with "no verdict" and waited for a person for four hours."""
        if why in ("no verdict", "timeout", "error") and self.stop.is_set():
            why, detail = "interrupted", "the worker was stopping"
        d = self.control.review_ended(issue.key, sha, role, why, detail=detail)
        if d is None:
            return None
        n, mx = int(d.get("attempts") or 0), config.review_max_attempts(self.cfg)
        if why != "recorded":
            self.log(f"{issue.key}: the {role} review {state.REVIEW_ENDINGS.get(why, why)}"
                     + (f" ({detail[:200]})" if detail else "") + (f"; attempt {n} of {mx}" if why not in state.REVIEW_UNCOUNTED else ""))
        if why not in state.REVIEW_UNCOUNTED and why != "recorded" and n >= mx:
            self._review_gave_up(issue, sha, role)
        return d

    def _review_gave_up(self, issue, sha: str, role: str) -> None:
        """The attempts of `role` are used up: say so once, with each attempt's ending; the card is the director's from here."""
        mx = config.review_max_attempts(self.cfg)
        if not self.control.stop_review(issue.key, sha, role):
            return
        line = state.review_attempt_line(self.control.task(issue.key), role, mx, sha) or f"{role} review: attempts used up"
        self.log(f"{issue.key}: {line}")
        try:
            self._comment(issue.repo, issue.number, "Workcard: " + line + ".")
        except Exception as e:
            self.log(f"{issue.key}: could not comment that the {role} review stopped: {e}")
        self._director_after_review(issue, sha, role, line)

    def _role_review(self, role: str, issue, card, team, wt: Path, result: dict) -> dict | None:
        """The attempt around `_role_review_run`: a verdict closes it, anything else ends it (see `_review_over`)."""
        sha = result["tested_sha"]
        try:
            v = self._role_review_run(role, issue, card, team, wt, result)
        except (KeyboardInterrupt, SystemExit):
            self._review_over(issue, sha, role, "interrupted", "the worker was stopped")
            raise
        except Exception as e:
            self._review_over(issue, sha, role, "error", f"{type(e).__name__}: {e}")
            raise
        self._review_over(issue, sha, role, "recorded" if v else "error", "" if v else "no verdict was recorded")
        return v

    def _role_review_run(self, role: str, issue, card, team, wt: Path, result: dict) -> dict | None:
        """A review role a team requires (`require_reviews`) that `[reviews.<role>] vendor = ...` binds to an adapter:
        Workcard runs it on the verified commit (locally, or as a read-only cloud session) and records the verdict as
        `work review --role <role>` would. The brief inlines `.claude/skills/<role>-review/SKILL.md` when the repo has
        one, so the procedure is the repo's. Nothing is accepted here; studio.decision still needs the lead's pass."""
        vendor = ((self.cfg.reviews or {}).get(role) or {}).get("vendor")
        if not vendor:
            return None                                   # a person records this role with work review
        built_by = result.get("vendor")
        avoid = self._silent_reviewers(issue.key, result["tested_sha"], role)
        pick = self._review_vendor(role, built_by, avoid=avoid)
        if pick is None:
            held = self._limits().get(vendor)
            self.log(f"{issue.key}: the {role} reviewer ({vendor}) "
                     + (f"is {limits.describe(held)}; the review is held" if held else "cannot run on this machine"))
            d = self._review_over(issue, result["tested_sha"], role, "limit" if held else "not run",
                                  limits.line(held) if held else "no reviewer can run here")
            # 2026-11-26: a review held for a limit said so only in the worker's log. The hold has an end (the limit's
            # own time); say it once per limit on the card, not on every pass.
            if held and d and sum(1 for h in d.get("history") or [] if isinstance(h, dict) and h.get("why") == "limit"
                                  and h.get("detail") == limits.line(held)[:300]) == 1:
                try:
                    self._comment(issue.repo, issue.number,
                                  f"Workcard: the {role} review is held: {limits.line(held)} and no other reviewer can "
                                  "stand in on this machine. It does not count as an attempt and is sent again by "
                                  f"itself once the limit lifts (or after `work limits clear {vendor}`).")
                except Exception as e:
                    self.log(f"{issue.key}: could not comment on the held {role} review: {e}")
            return None
        stand_in = ""
        if pick[0] != vendor:
            stand_in = (f"{vendor} is over its usage limit" if vendor in self._limits() else
                        f"{vendor}'s last attempt at this review ended without a verdict"
                        if self._family(vendor) in {self._family(v) for v in avoid} else
                        f"{built_by} built {result['tested_sha'][:12]}")
            self.log(f"{issue.key}: {stand_in}, so {pick[0]} runs its {role} review")
            stand_in = f"stand-in for `{vendor}`: {stand_in}"
        vendor, same = pick
        adapter = self.adapters[vendor]
        sha, key = result["tested_sha"], issue.key
        code_repo = card.repo or issue.repo
        try:
            fresh = self._review_checkout(code_repo, sha, f"{issue.number}-{role}")
            self._setup_review(key, code_repo, fresh, adapter)
        except Exception as e:                            # no checkout: review in the run's tree, as before
            self.log(self.redact(f"{key}: no fresh checkout for the {role} review ({e}); using the run's worktree"))
            fresh = None
            if wt is None:
                self._review_over(issue, sha, role, "error", f"no checkout to review in: {e}")
                return None
        try:
            with self._reviewing(issue.key, f"{role} review", vendor):
                return self._role_review_in(role, issue, card, team, Path(fresh or wt), result, vendor, adapter,
                                            same_vendor=same, stand_in=stand_in)
        except Exception as e:                            # closed here, where the vendor is known: the next attempt
            self._review_over(issue, sha, role, "error", self._by(vendor, f"{type(e).__name__}: {e}"))   # goes elsewhere
            raise
        finally:
            if fresh is not None:
                self._drop_review_checkout(code_repo, fresh)

    def _setup_review(self, key: str, code_repo: str, checkout: Path, adapter) -> None:
        """The repo's setup in a reviewer's checkout, so that it can run the checks. A review needs it less than a
        build: when it fails the review goes on and judges the diff. A remote reviewer does not use this checkout."""
        if getattr(adapter, "remote", False):
            return
        try:
            bad = self.setup_checkout(code_repo, checkout, ProcessScope())
        except Exception as e:
            bad = {"cmd": "setup", "tail": f"{type(e).__name__}: {e}"}
        if bad:
            self.log(self.redact(f"{key}: the review's checkout could not be set up (`{bad['cmd']}`); it reviews without"))

    def _review_usable(self, vendor: str | None) -> bool:
        a = self.adapters.get(vendor or "")
        if a is None or (getattr(a, "remote", False) and not getattr(a, "ask", None)):
            return False
        return vendor not in self._limits()        # over its usage limit: not usable on any machine

    def _silent_reviewers(self, key: str, sha: str, role: str) -> set[str]:
        """Vendors whose attempt at this review of `sha` ended without a usable verdict: no verdict, out of time, void
        (it changed the worktree) or failed to run. 2026-11-26: the same reviewer failed the same way three times, was
        sent again, failed three more times, and the card waited for a person; the next attempt goes to another
        reviewer instead. Later the same day: only "wrote no verdict" was read, so a void review went back to the
        reviewer that had just edited the tree (#1658, three times in a row) and a review that failed to start went
        back to the adapter that could not start it (#1728, WinError 206 three times in twelve minutes). The vendor
        of an attempt is read from its detail: "<vendor> wrote no verdict", or the "[<vendor>] " in front of a void
        or failed one (`_by`)."""
        d = ((self.control.task(key) or {}).get("review_dispatch") or {}).get(role) or {}
        if not isinstance(d, dict) or d.get("sha") != sha:
            return set()
        out = set()
        for h in d.get("history") or []:
            if not isinstance(h, dict) or h.get("why") not in ("no verdict", "timeout", "void", "error"):
                continue
            detail = str(h.get("detail") or "")
            m = REVIEW_BY.match(detail)
            if m:
                out.add(m.group(1))
            elif " wrote no verdict" in detail:
                out.add(detail.split(" wrote no verdict")[0])
        return out

    @staticmethod
    def _by(vendor: str, detail: str) -> str:
        """An attempt's ending with the vendor that ran it in front, as `_silent_reviewers` reads it back."""
        return f"[{vendor}] {detail}"

    def _lead_for_review(self, team, key: str, sha: str) -> tuple[str | None, str]:
        """`_acting_lead` for a lead review of `sha`, turned away from a lead whose last attempt at it ended without
        a usable verdict when `[studio] lead_fallback` names a vendor of another family that can run here.
        2026-11-26: the lead review was not rotated at all, so #1685 and #1708 each sent the same lead three times in
        ten minutes. With no such fallback the lead tries again, as before."""
        vendor, why = self._acting_lead(team)
        if vendor is None:
            return vendor, why
        silent = {self._family(v) for v in self._silent_reviewers(key, sha, "lead")}
        if self._family(vendor) in silent:
            held = self._limits()
            for v in limits.fallbacks(self.cfg, "lead_fallback"):
                if v not in held and self._family(v) not in silent and self._review_usable(v):
                    return v, f"{vendor}'s last attempt at this review ended without a verdict"
        return vendor, why

    def _review_vendor(self, role: str, built_by: str | None, avoid=()) -> tuple[str, bool] | None:
        """(vendor, same_vendor) for a dispatched review role on this machine, or None when it cannot run here.
        An independent review (and any role with `prefer_other_vendor = true`) should not be judged by the vendor
        that built the commit (#881: codex built it and codex reviewed it): when `[reviews.<role>] vendor` is the
        builder's vendor family, the role's `fallback = [...]` vendors are tried, then any other local agent of
        another family on this machine. Only when none can run is the builder's own vendor used, and the review is
        recorded as same-vendor. Cloud vendors are only tried when `fallback` names them (they cost money).
        `avoid` (see `_silent_reviewers`) is compared by vendor family (2026-11-26 audit): compared by name, on a
        machine with both, the billed `claude-api` (the same CLI with the same weakness) could follow a silent `claude`."""
        rc = (self.cfg.reviews or {}).get(role) or {}
        want = rc.get("vendor")
        if not want:
            return None
        silent = {self._family(v) for v in avoid or ()}
        limited = want in self._limits()           # over its usage limit: the fallbacks stand in, as for a same-vendor review
        if self._family(want) in silent and not limited:   # it already ended without a verdict here: another reviewer goes next
            listed = [v for v in rc.get("fallback") or [] if v != want]
            local = sorted(v for v, a in self.adapters.items() if not getattr(a, "remote", False))
            for v in dict.fromkeys([*listed, *local]):
                if (self._family(v) not in silent and v not in self._limits() and self._review_usable(v)
                        and (not built_by or self._family(v) != self._family(built_by))):
                    return v, False                        # none left: the bound reviewer tries again, as before
        if not limited and (not built_by or self._family(want) != self._family(built_by)):
            return (want, False) if self._review_usable(want) else None
        if limited or rc.get("prefer_other_vendor", role == "independent"):
            listed = [v for v in rc.get("fallback") or [] if v != want]
            local = sorted(v for v, a in self.adapters.items() if not getattr(a, "remote", False))
            order = list(dict.fromkeys([*listed, *local]))
            quiet = [x for x in order if self._family(x) in silent]                      # a silent one goes last
            for v in [*(x for x in order if x not in quiet), *quiet]:
                if v != want and self._review_usable(v) and (not built_by or self._family(v) != self._family(built_by)):
                    return v, False
        return (want, True) if self._review_usable(want) else None       # (never a limited vendor: the review is held)

    def _role_review_in(self, role, issue, card, team, wt: Path, result: dict, vendor: str, adapter,
                        same_vendor: bool = False, stand_in: str = "") -> dict | None:
        sha, base, key = result["tested_sha"], result["base_sha"], issue.key
        review_dir = fresh_dir(Path(wt) / ".foreman" / f"review-{role}")   # nothing an earlier agent left counts
        diff = self._git(wt, "diff", "--stat", "--patch", f"{base}..{sha}", check=False).stdout
        if len(diff) > LEAD_DIFF_CHARS:
            diff = diff[:LEAD_DIFF_CHARS] + f"\n[workcard] diff truncated at {LEAD_DIFF_CHARS} characters; read the files"
        # the role's procedure and the review bar as committed on the base, never as the reviewed commit left them
        text = self._committed_text(wt, base, f".claude/skills/{role}-review/SKILL.md")
        skills = f"## Procedure: {role}-review\n\n{text[:SKILL_MAX_CHARS]}" if text else ""
        skills = "\n\n".join(x for x in (self._standing(card, team), self._stage_evidence(result, wt), skills) if x)
        prompt = review_prompt(self.cfg, role, vendor, team, issue, card, result, diff, skills,
                               record_file=_record_file(adapter, review_dir / "verdict.json"),
                               bar_file=reviewbar.bar_file_text(self.cfg, wt, read=self._reader(wt, base)),
                               correction=self._correction_info(issue, card))
        self._lead_session(adapter, issue, card, team, wt, review_dir, prompt, f"review-{role}", result["run_id"], sha,
                           vendor=vendor)
        if self._review_limited(issue, sha, role, review_dir, vendor, f"{role} review"):
            return None
        head = self._git(wt, "rev-parse", "HEAD").stdout.strip()
        dirty = self._review_dirty(wt)
        v = read_json(review_dir / "verdict.json") or {}
        if head != sha or dirty:
            why = "it changed the worktree" if dirty else f"it moved HEAD to {head[:12]}"
            self._git(wt, "checkout", "-q", "-f", sha, check=False)
            self._git(wt, "clean", "-qfd", "-e", ".foreman", check=False)
            if self._review_over(issue, sha, role, "void", self._by(vendor, why)) is None:   # not a dispatched one: nothing sends it again
                self._comment(issue.repo, issue.number, f"Workcard: the {role} review was void ({why}).")
            return None
        v = automated_verdict(v)              # pass-with-followup is a person's override, never an agent's
        bad = v.get("verdict") not in ("pass", "defect")
        if bad:
            if self._review_over(issue, sha, role, "timeout" if (review_dir / "TIMEOUT").exists() else "no verdict",
                                 f"{vendor} wrote no verdict") is None:
                self._comment(issue.repo, issue.number, f"Workcard: the {role} reviewer ({vendor}) gave no verdict; "
                                                        f"record one with `work review {key} --sha {sha} --role {role} ...`.")
            return None
        extra = {"same_vendor": True, "built_by": result.get("vendor")} if same_vendor else None
        if stand_in:                          # on the record too, next to the verdict (`work why`, the dashboard)
            extra = {**(extra or {}), "acting_vendor": vendor, "stand_in": stand_in}
        notes = state.clean_followup_notes(v.get("followup_notes")) if v["verdict"] == "pass" else []
        ok, msg = self.control.add_review(key, sha, f"{role}:{vendor}", role, v["verdict"], v.get("note", ""),
                                          **({"extra": extra} if extra else {}), **({"followup_notes": notes} if notes else {}))
        self.log(f"{key}: {msg}")
        if not ok:
            return None
        icon = "✅" if v["verdict"] == "pass" else "🛠️"
        same = (f" (same-vendor review: `{vendor}` also built this commit; no other vendor could review it here)"
                if same_vendor else "")
        # Owner ruling 2026-11-26: another vendor (Antigravity on Gemini included) may stand in as the independent
        # reviewer, and the verdict comment must say so: a pass from a stand-in opens the way to acceptance and merge.
        same += f"\n\n**Stand-in review** by `{vendor}` ({stand_in})." if stand_in else ""
        self._comment(issue.repo, issue.number, self.redact(
            f"{icon} **{role} review** of `{sha[:12]}` by `{vendor}`: **{v['verdict']}**{same}\n\n{v.get('note', '')}"
            + followups.comment_lines(notes)))
        self._settle_round(issue, sha, role)
        return v

    def _review_limited(self, issue, sha: str, role: str, run_dir: Path, vendor: str, what: str) -> dict | None:
        """The review session that just ended was refused for `vendor`'s usage limit: its attempt is given back (not
        counted, no "wrote no verdict"), the limit is on record for every machine, and one comment says the review is
        sent again by itself. Returns the limit record, or None when the session was not refused. A session that did
        leave a verdict is never treated as refused."""
        if (read_json(Path(run_dir) / "verdict.json") or {}).get("verdict"):
            return None
        hit = self._limit_hit(run_dir, vendor)
        if not hit:
            return None
        if self._review_over(issue, sha, role, "limit", limits.line(hit)) is not None:
            try:
                self._comment(issue.repo, issue.number,
                              f"Workcard: the {what} did not run: `{vendor}` is over its usage limit until "
                              f"{limits.when(hit)}. It does not count as an attempt and is sent again by itself"
                              + (", by another reviewer where one is configured." if role != "lead" else
                                 " (by a `[studio] lead_fallback` vendor when one is set)."))
            except Exception as e:
                self.log(f"{issue.key}: could not comment on the held {what}: {e}")
        return hit

    def _lead_held(self, rec: dict) -> str:
        """Why the lead review of this record must not be dispatched now ("" when it may): the team's lead is over its
        usage limit and no `[studio] lead_fallback` vendor can stand in on this machine. Held, the dispatch is not
        even claimed, so nothing is counted and nothing is written until the limit lifts or is cleared."""
        team = studio.teams(self.cfg).get(rec.get("team") or "")
        if not team or not team.lead:
            return ""
        vendor, why = self._acting_lead(team)
        return "" if vendor else why

    def _review_rounds(self, repo: str, recs: dict, issues: dict) -> None:
        """Keep every verified commit's review round moving. A required review that was never dispatched (the card
        was verified before the team required it, its reviewer could not run, its review was void, gave no verdict or was
        killed with the worker) is dispatched again, at most `[reviews] max_attempts` counted times per commit and role,
        `retry_minutes` apart, claimed in the control repo so two machines never run the same one. An attempt cut short
        by a stop or restart is given back. When the attempts are used up the card says how often it tried and why each
        ended, and it is the director's (studio.decision). A round still open after `review_timeout_minutes` files its
        correction with the findings it has; one whose missing reviews are all held back by a defect does so at once.

        The reviews themselves run on their own threads (`_side_start`), never in this pass: the pass only decides and
        claims. 2026-11-26: they ran here, in the tick thread, and for as long as a session took (up to twice
        `lead_minutes`) this machine claimed nothing, started no merge pass and requeued no expired lease: 174 minutes
        inside 35 reviews on 25 Nov, 242 minutes inside 36 on 26 Nov, on one machine. How many run at once is
        `[slots] review` (default 0: one at a time, as before, in an agent slot; `_side_room`). A single pass
        (`work worker --once`, a test) still runs at most one, to its end, before it returns."""
        ran = False
        mx, wait_s = config.review_max_attempts(self.cfg), config.review_retry_seconds(self.cfg)
        busy = self._side_alive()
        for rec in list(recs.values()):
            v = rec.get("verified") or {}
            if rec.get("state") != "verified" or not v.get("sha") or rec["key"] in self.running or rec["key"] in busy:
                continue
            sha, key = v["sha"], rec["key"]
            rnd = mandate.review_round(self.cfg, rec, sha, mandate.void_among(rec, sha, recs))
            if rnd["defects"] and rnd["missing"] and not rnd["filed"]:
                # 2026-11-28: any defect used to end dispatching for the commit. With `[reviews.<role>] after` or
                # `blocks_lead`, the roles behind the one that failed could then never start, and the round stood open
                # until the timeout (120 minutes by default) before its one correction was filed. Now a round whose
                # missing reviews can none of them start closes on this pass, and the reviews that are not held back
                # by the defect still go out below, so the one correction carries every finding.
                stuck = mandate.never_starts(self.cfg, rec, sha)
                timed_out = _age_min(rnd["opened"]) >= mandate.round_timeout_min(self.cfg)
                if timed_out or len(stuck) == len(rnd["missing"]):
                    k, why = mandate.settle(self.queue, self.control, self.cfg, key, sha, force=timed_out)
                    how = "timed out" if timed_out else \
                        f"cannot complete (the {', '.join(stuck)} review(s) wait for a role that found a defect)"
                    if (key, f"round:{sha}:{k or why}") not in self._skipped:        # said once, not on every pass
                        self._skipped.add((key, f"round:{sha}:{k or why}"))
                        self.log(f"{key}: review round {how} -> " + (f"correction {k}" if k else why))
                    self._say_needs_approval(key, k, why)
                    continue
            elif rnd["defects"]:
                continue                                  # a defect is already decided by the director or a correction
            if self._tend_reviews(rec, issues.get(key), sha, rnd["missing"], mx):
                rec = self.control.task(key)              # a dispatch was closed or re-armed: read the record again
            if ran if not self._background_reviews else not self._side_room():
                continue
            bound = [role for role in rnd["missing"] if role != "lead"
                     and ((self.cfg.reviews or {}).get(role) or {}).get("vendor") in self.adapters
                     and self._review_vendor(role, v.get("vendor")) is not None
                     and mandate.role_ready(self.cfg, role, rnd["latest"], mandate.required_roles(self.cfg, rec))]
            lead_due = not bound and "lead" in rnd["missing"] and not mandate.lead_waits_for(self.cfg, rec, sha)
            if lead_due and (held := self._lead_held(rec)):
                self._skip_once(key, "lead-limit:" + held, f"the lead review is held: {held}")
                continue
            if lead_due and not self._lead_backfill_ready(rec, issues.get(key), v):
                continue                                  # nothing a lead could review here: no dispatch is claimed for it
            if lead_due and self.control.take_review(key, sha, "lead", mx, wait_s, self.boot):
                def lead_work(rec=rec, issue=issues.get(key), v=v, key=key):
                    try:
                        self._backfill_lead(rec, issue, v)
                    except Exception as e:                # the attempt is closed (counted); a later pass sends it again
                        self.log(self.redact(f"{key}: backfilled lead review failed: {type(e).__name__}: {e}"))
                self._side_start(key, lead_work)
                ran = True
                continue
            for role in bound:
                if not self.control.take_review(key, sha, role, mx, wait_s, self.boot):
                    continue
                listed = issues.get(key)
                issue = self._at_approved_text(listed)
                result = read_json(self.control.root / "runs" / state.key_path(key) / str(v.get("run_id")) / "result.json")
                if listed is not None and issue is None:
                    self._close_unrun(key, listed, sha, role, f"the card is not at an approved text: {approval.NOT_APPROVED_TEXT}")
                    continue
                if issue is None or not result or result.get("tested_sha") != sha:
                    self._close_unrun(key, issue, sha, role, "the issue or the run's result is not readable here")
                    continue
                try:
                    card = parse_card(issue.body)
                except CardError:
                    self._close_unrun(key, issue, sha, role, "the card does not parse")
                    continue
                team = self.team_of(issue, card)
                if not team:
                    self._close_unrun(key, issue, sha, role, "no team owns the card")
                    continue
                d = state.review_dispatch(self.control.task(key), role, sha) or {}
                self.log(f"{key}: the required {role} review "
                         + (f"ended without a verdict (attempt {d.get('attempts')} of {mx}); dispatching it again on {sha[:12]}"
                            if d.get("history") else f"never reported on {sha[:12]}; dispatching it now"))
                def role_work(role=role, issue=issue, card=card, team=team, result=result, key=key):
                    try:
                        self._role_review(role, issue, card, team, None, result)
                    except Exception as e:
                        self.log(self.redact(f"{key}: backfilled {role} review failed: {type(e).__name__}: {e}"))
                self._side_start(key, role_work)
                ran = True
                break

    def _side_alive(self) -> dict:
        """{key: thread} of the backfilled reviews running on this machine now (finished ones are dropped)."""
        with self.mu:
            for k in [k for k, t in self._side_threads.items() if not t.is_alive()]:
                del self._side_threads[k]
            return dict(self._side_threads)

    def _side_room(self) -> bool:
        """Whether another backfilled review may start here now. With `[slots] review = N` (worker.toml, or team.toml
        for every machine): up to N at once, each in a review slot while one is free. Without it (the default): one at
        a time, in an agent slot, which is what the tick thread amounted to before 2026-11-26; only the standing
        still is gone."""
        return len(self._side_alive()) < max(1, int(self.cfg.slots.get("review", 0) or 0))

    def _side_start(self, key: str, work) -> None:
        """Run one claimed, backfilled review: on its own thread while the worker serves, in place for a single pass.
        The dispatch is already claimed in the control repo (`take_review`), so no other machine and no later pass
        starts it again; `_tend_reviews` closes it should this worker die under it. `work` logs its own failure."""
        if not self._background_reviews:
            work()
            return
        t = threading.Thread(target=work, daemon=True, name=f"review {key}")
        with self.mu:
            self._side_threads[key] = t
        t.start()
        self._kick_heartbeat()

    def _lead_backfill_ready(self, rec: dict, issue, v: dict) -> bool:
        """Whether `_backfill_lead` would run a lead review of this record: the issue, its card and the run's result
        are readable here and the team's lead may accept its risk. Checked before the dispatch is claimed. Until
        2026-11-26 it was checked after: a card that failed it kept an open dispatch nobody ran, which `_tend_reviews`
        closed as "never reported" 45 minutes later and counted as an attempt."""
        result = read_json(self.control.root / "runs" / state.key_path(rec["key"]) / str(v.get("run_id")) / "result.json")
        issue = self._at_approved_text(issue)
        if issue is None or not result or result.get("tested_sha") != v.get("sha"):
            return False
        try:
            card = parse_card(issue.body)
        except CardError:
            return False
        team = self.team_of(issue, card)
        risk_ = result.get("risk") or rec.get("risk") or {}
        return bool(team and team.may_accept(risk_.get("tier"), risk_))

    def _at_approved_text(self, issue):
        """`issue` at the text it was approved at, or None when there is no issue or nothing shows that text
        (approval.approved_issue). Every session started for a card that already ran (a backfilled review, the lead's
        review, a director turn) takes its card from this, never from the listing row.
        2026-12-13: they parsed the issue as it read at that moment. Its goal went into the brief and its checks
        became the session's allow rules, so an edit nobody approved told a reviewer what to run and allowed it."""
        if issue is None:
            return None
        try:
            return approval.approved_issue(self.control, issue)
        except Exception:
            return None

    def _committed_text(self, wt, base: str, rel: str) -> str | None:
        """The file `rel` as committed at `base` (the commit the reviewed work was built on), or None when it is not
        there. What tells a judging session how to judge (the review bar, a role's procedure, the team's skills) is
        read with this.
        2026-12-13: those files were read from the checkout of the commit under review, with the words "this
        repository bar wins over the built-in one". A card whose scope covers the bar file could rewrite the bar it was
        then judged by. With no base known (no diff either) the checkout's own file is read, as before."""
        if not base:
            try:
                return (Path(wt) / rel).read_text(encoding="utf-8")
            except OSError:
                return None
        shown = self._git(wt, "show", f"{base}:{rel}", check=False)
        return shown.stdout if shown.returncode == 0 else None

    def _reader(self, wt, base: str):
        return lambda rel: self._committed_text(wt, base, rel)

    def _close_unrun(self, key: str, issue, sha: str, role: str, why: str) -> None:
        """A dispatch was claimed but this machine could not start it (no issue, no result, no card, no team): close it as a
        counted failure, so it is not left open and the attempts still run out."""
        self.log(f"{key}: the {role} review could not start: {why}")
        if issue is not None:
            self._review_over(issue, sha, role, "error", why)
        else:
            self.control.review_ended(key, sha, role, "error", detail=why)

    def _tend_reviews(self, rec: dict, issue, sha: str, missing: list, mx: int) -> bool:
        """Housekeeping of the dispatch records of `missing` reviews of one verified commit. Returns True when it changed one.
        - A dispatch still open that THIS worker home started in an earlier worker start (a stop, a pause for `work update`,
          a crash) was killed with that worker: it is closed as interrupted, which gives the attempt back, so the review is
          sent again at once. A stop is told from a crash by the start (`boot`) the record names: this worker is a new
          one, so the old one is gone, however it went; a crash is not told apart and is also given back.
        - An open dispatch of ANOTHER machine is left to it until it is older than twice the lead's time: then that worker
          never reported (it was stopped, or it died), and it is closed as a counted ending (here a stop cannot be told
          from a crash). The machine's own new worker would have closed it sooner, uncounted.
        - Attempts used up: said once on the card (a record from before attempts were tracked, with no history, is given a
          clean slate once: its count included reviews an update killed)."""
        changed = False
        stale_min = 2 * float(studio.studio(self.cfg).get("lead_minutes") or 15) + 15
        for role in missing:
            d = state.review_dispatch(rec, role, sha)
            if not d:
                continue
            if d.get("open"):
                mine = d.get("home") == str(self.cfg.home) and d.get("boot") and d.get("boot") != self.boot
                if mine:
                    why, detail = "interrupted", "the worker that ran it was stopped or restarted"
                elif _age_min(d.get("started") or d.get("at")) >= stale_min:
                    why, detail = "stale", f"started on {d.get('by')} at {state.when(d.get('started') or d.get('at'))} and never reported"
                else:
                    continue
                boot = d.get("boot")
                closed = self.control.review_ended(rec["key"], sha, role, why, detail=detail,
                                                   only_if=lambda x, boot=boot: x.get("boot") == boot and x.get("open"))
                if closed is not None:
                    changed = True
                    self.log(f"{rec['key']}: the {role} review {state.REVIEW_ENDINGS[why]}: {detail}")
                    if why not in state.REVIEW_UNCOUNTED and int(closed.get("attempts") or 0) >= mx and issue is not None:
                        self._review_gave_up(issue, sha, role)
                continue
            if int(d.get("attempts") or 0) >= mx and not d.get("stopped"):
                if "open" not in d and not d.get("history"):
                    if self.control.review_again(rec["key"], role, "foreman: counted by an older worker, which could not tell a killed review"):
                        self.log(f"{rec['key']}: the {role} review had {d.get('attempts')} dispatches from before attempts were tracked; "
                                 "counting afresh")
                        changed = True
                elif issue is not None:
                    self._review_gave_up(issue, sha, role)
                    changed = True
        return changed

    def _backfill_lead(self, rec: dict, issue, v: dict) -> bool:
        """The lead's review, run once the roles it waits for have passed: in a fresh checkout of the verified sha,
        then the studio may accept as usual."""
        result = read_json(self.control.root / "runs" / state.key_path(rec["key"]) / str(v.get("run_id")) / "result.json")
        issue = self._at_approved_text(issue)
        if issue is None or not result or result.get("tested_sha") != v["sha"]:
            return False
        try:
            card = parse_card(issue.body)
        except CardError:
            return False
        team = self.team_of(issue, card)
        if not team or not team.may_accept((result.get("risk") or rec.get("risk") or {}).get("tier"), result.get("risk") or rec.get("risk") or {}):
            return False
        result = {**result, "risk": result.get("risk") or rec.get("risk")}
        code_repo = card.repo or issue.repo
        rwt = self._review_checkout(code_repo, v["sha"], f"{issue.number}-lead")
        try:
            self._setup_review(rec["key"], code_repo, rwt, self.adapters.get(self._acting_lead(team)[0] or team.lead))
            self.log(f"{rec['key']}: the reviews the lead waited for have passed; the lead reviews now")
            with self._reviewing(issue.key, "lead review", self._acting_lead(team)[0] or team.lead):
                self._run_lead_review(issue, card, team, rwt, result)
        finally:
            self._drop_review_checkout(code_repo, rwt)
        self._studio_accept(issue.repo, keys=[issue.key])
        return True

    def _stage_evidence(self, result: dict, wt: Path) -> str:
        """The run's evidence for a reviewer: local image and report files are copied into `.foreman/evidence/` of
        the review checkout (so any vendor can open them without access outside its workspace), URLs are listed.
        A visual review then looks at the frames instead of judging from the diff."""
        refs = [str(a) for a in result.get("artifacts") or []][:24]
        if not refs:
            return ""
        dest, made = Path(wt) / ".foreman" / "evidence", False
        lines = []
        for ref in refs:
            src = Path(ref)
            if "://" not in ref and src.is_file():
                try:
                    if not made:                       # a new folder: never copied through a link an agent left there
                        fresh_dir(dest)
                        made = True
                    name, n = src.name, 1
                    while (dest / name).exists():                      # `step1/shot.png` and `step2/shot.png`
                        n += 1
                        name = f"{src.stem}-{n}{src.suffix}"
                    shutil.copy2(src, dest / name)
                    lines.append(f"- `.foreman/evidence/{name}`" + (" (image: open it and look)" if
                                 src.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif") else ""))
                    continue
                except (OSError, RuntimeError):
                    pass
            lines.append(f"- {ref}")
        return ("## Evidence from the verified run\n\nJudge what was produced, not only the diff. For art, measure "
                "instead of describing: `work measure saturation <img>`, `work measure seam <img> --axis x`, "
                "`work measure palette-distance <img> --ref <mood>` print numbers you can cite.\n\n" + "\n".join(lines))

    def _settle_round(self, issue, sha: str, role: str) -> None:
        """A verdict arrived: if the commit's review round is now complete and holds a defect, one correction is
        filed with every finding. Waiting for the other reviews is normal and not flagged."""
        k, why = mandate.settle(self.queue, self.control, self.cfg, issue.key, sha)
        if why == "no defect on this commit":
            return
        self.log(f"{issue.key}: {role} verdict -> " + (f"correction {k}" + (f" ({why})" if mandate.joined(why) else "")
                                                        if k else f"no correction ({why})"))
        self._say_needs_approval(issue.key, k, why)
        if not k and not mandate.is_waiting(why):
            self._comment(issue.repo, issue.number, f"⚠️ Workcard: **no correction task was filed** for this defect: "
                                                    f"{why}. It stays open on this exact commit until a person files "
                                                    f"a fix or overrides it (`work accept {issue.key} --sha {sha} --override-defect`).")

    # -- the studio: team leads review and accept within their policy ---------------------------------
    def _lead_review(self, issue, card, team, wt: Path, result: dict) -> dict | None:
        """The team lead reviews exactly the verified commit with the team's skills and records a verdict.
        It may read and run checks, never change anything: a review that leaves the worktree changed is void."""
        sha, base, key = result["tested_sha"], result["base_sha"], issue.key
        # the lead; a `lead_fallback` (or another local family) while it is over its usage limit; a `lead_fallback`
        # after its own attempt at this commit ended without a verdict
        lead_vendor, stand_in = self._lead_for_review(team, key, sha)
        if lead_vendor is None:
            self.log(f"{key}: the {team.name} lead review is held: {stand_in}")
            self._review_over(issue, sha, "lead", "limit", stand_in)
            return None
        adapter = self.adapters.get(lead_vendor)
        if adapter is None or (getattr(adapter, "remote", False) and not getattr(adapter, "ask", None)):
            self.log(f"{key}: the {team.name} lead ({team.lead}) cannot run on this machine; the director decides")
            self._review_over(issue, sha, "lead", "not run", "the lead cannot run here")
            return None
        if stand_in:
            self.log(f"{key}: lead review by {lead_vendor} ({stand_in})")
        review_dir = fresh_dir(Path(wt) / ".foreman" / "lead-review")      # nothing the builder left counts
        diff = self._git(wt, "diff", "--stat", "--patch", f"{base}..{sha}", check=False).stdout
        if len(diff) > LEAD_DIFF_CHARS:
            diff = diff[:LEAD_DIFF_CHARS] + f"\n[workcard] diff truncated at {LEAD_DIFF_CHARS} characters; read the files"
        prompt = lead_prompt(self.cfg, team, issue, card, result, diff,
                             "\n\n".join(x for x in (self._standing(card, team),
                                                     self._skills_text(issue, card, wt, base=base)) if x),
                             record_file=_record_file(adapter, review_dir / "verdict.json"),
                             bar_file=reviewbar.bar_file_text(self.cfg, wt, read=self._reader(wt, base)),
                             correction=self._correction_info(issue, card))
        try:
            self._lead_session(adapter, issue, card, team, wt, review_dir, prompt, "lead-review", result["run_id"], sha,
                               **({"vendor": lead_vendor} if stand_in else {}))     # (the default is the team's lead)
        except Exception as e:                # closed with its vendor, so the next attempt can go to a fallback lead
            self._review_over(issue, sha, "lead", "error", self._by(lead_vendor, f"{type(e).__name__}: {e}"))
            raise
        if self._review_limited(issue, sha, "lead", review_dir, lead_vendor, f"{team.name} lead review"):
            return None
        head = self._git(wt, "rev-parse", "HEAD").stdout.strip()
        dirty = self._review_dirty(wt)
        v = read_json(review_dir / "verdict.json") or {}
        lead = studio.lead_identity(team)
        if head != sha or dirty:
            why = "it changed the worktree" if dirty else f"it moved HEAD to {head[:12]}"
            self._git(wt, "checkout", "-q", "-f", sha, check=False)
            self._git(wt, "clean", "-qfd", "-e", ".foreman", check=False)
            if self._review_over(issue, sha, "lead", "void", self._by(lead_vendor, why)) is None:
                self._comment(issue.repo, issue.number, f"Workcard: the {team.name} lead's review was void ({why}); "
                                                        "the director decides on this one.")
            return None
        v = automated_verdict(v)              # pass-with-followup is a person's override, never an agent's
        bad = v.get("verdict") not in ("pass", "defect")
        if bad:
            if self._review_over(issue, sha, "lead", "timeout" if (review_dir / "TIMEOUT").exists() else "no verdict",
                                 f"{lead_vendor} wrote no verdict") is None:
                self._comment(issue.repo, issue.number, f"Workcard: the {team.name} lead gave no verdict; the director decides.")
            return None
        notes = state.clean_followup_notes(v.get("followup_notes")) if v["verdict"] == "pass" else []
        ok, msg = self.control.add_review(key, sha, lead, "lead", v["verdict"], v.get("note", ""),
                                          **({"extra": {"acting_vendor": lead_vendor, "instead_of": team.lead}}
                                             if stand_in else {}),
                                          **({"followup_notes": notes} if notes else {}))
        self.log(f"{key}: {msg}")
        if not ok:
            return None
        icon = "✅" if state.passed(v["verdict"]) else "🛠️"
        acting = f"\n\nLead review by {lead_vendor} ({stand_in})." if stand_in else ""
        self._comment(issue.repo, issue.number, self.redact(
            f"{icon} **{team.name} lead review** of `{sha[:12]}`: **{v['verdict']}** "
            f"(risk {result['risk']['tier']}){acting}\n\n{v.get('note', '')}" + followups.comment_lines(notes)))
        if v["verdict"] == "defect":
            self._lead_defect(issue, card, team, v.get("note", ""), sha)
        else:
            self._settle_round(issue, sha, "lead")
        return v

    def _run_lead_review(self, issue, card, team, wt: Path, result: dict) -> dict | None:
        """`_lead_review` as one counted attempt (see `_role_review`)."""
        sha = result["tested_sha"]
        try:
            v = self._lead_review(issue, card, team, wt, result)
        except (KeyboardInterrupt, SystemExit):
            self._review_over(issue, sha, "lead", "interrupted", "the worker was stopped")
            raise
        except Exception as e:
            self._review_over(issue, sha, "lead", "error", f"{type(e).__name__}: {e}")
            raise
        self._review_over(issue, sha, "lead", "recorded" if v else "error", "" if v else "no verdict was recorded")
        return v

    def _correction_info(self, issue, card) -> dict | None:
        """What a review of a correction is told: the findings it was filed for and how deep the chain is (None for a
        first review). A read that fails leaves the open brief, never a failed review."""
        try:
            return reviewbar.correction_info(card, issue.key, self.control.task(issue.key), self._card_of,
                                             self.control.task)
        except Exception as e:
            self.log(f"{issue.key}: could not tell whether it is a correction: {type(e).__name__}: {e}")
            return None

    def _review_dirty(self, wt: Path) -> str:
        """What a review or triage changed in the worktree, outside Workcard's own `.foreman/` (its brief, ledger,
        evidence and the verdict file a sandboxed reviewer writes itself live there, ignored or not). A file the
        repository tracks in that folder is not Workcard's own: a change to it counts (issue 6)."""
        out = []
        for line in self._git(wt, "status", "--porcelain", check=False).stdout.splitlines():
            path = line[3:].split(" -> ")[-1].strip().strip('"').replace("\\", "/")
            if not (names.in_run_folder(path) and line.startswith("??")):
                out.append(line)
        return "\n".join(out).strip()

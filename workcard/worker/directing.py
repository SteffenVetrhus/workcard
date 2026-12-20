"""The automatic director: its turns on a card that reached the director's desk, the idle alarm, and what it may release, retire or hand to the owner.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import threading
from pathlib import Path

from .. import approval, config, director, forecast, limits, mandate, state, studio
from ..queue import Issue
from ..taskspec import CardError, body_notes, parse_card
from ..util import (iso, now,
                   read_json)
from .briefs import _record_file, director_prompt
from .common import DIRECTOR_ROLE, DIRECTOR_RULES, LEAD_DIFF_CHARS, OLD_DIRECTOR_RULES, fresh_dir
from .session_results import _reviewer_json


class DirectingMixin:
    """The automatic director: its turns on a card that reached the director's desk, the idle alarm, and what it may release, retire or hand to the owner."""

    # -- the automatic director ([studio] director_agent, director.py) --------------------------------------------------
    def _director_after_review(self, issue, sha: str, role: str, line: str) -> None:
        """A dispatched review ran out of attempts (`_review_gave_up`): the automatic director's second trigger."""
        if not director.agent(self.cfg):
            return
        try:
            listed, issue = issue, self._at_approved_text(issue)
            if issue is None:
                self.log(f"{listed.key}: no automatic director turn: the card is not at an approved text")
                return
            card = parse_card(issue.body)
            team = self.team_of(issue, card)
            rec = self.control.task(issue.key)
            v = rec.get("verified") or {}
            result = read_json(self.control.root / "runs" / state.key_path(issue.key) / str(v.get("run_id")) / "result.json")
            if not result or result.get("tested_sha") != sha:
                result = {"run_id": str(v.get("run_id") or "review"), "tested_sha": sha, "base_sha": v.get("base") or "",
                          "generation": rec.get("generation"), "stages": []}
            self._director_turn(issue, card, team, None, result, {"kind": "review", "role": role, "sha": sha, "line": line})
        except Exception as e:
            self.log(self.redact(f"{issue.key}: the automatic director could not start: {type(e).__name__}: {e}"))

    def _director_turn(self, issue, card, team, wt, result: dict, trigger: dict) -> dict | None:
        """One turn of the automatic director on a card that just landed on the director's desk (`trigger`:
        {"kind": director.TRIGGERS, ...}). It runs like a lead's triage: a read-only session (`_lead_session`) that
        ends with one `work director ...` command, at most `[studio] director_turns` times per card. Returns the
        applied decision's record entry. Anything else (no `director_agent`, not its card, the limit, an adapter
        that cannot run here, a void session, no decision, a refused one) returns None and changes nothing: the
        card waits for the person exactly as before, with a comment saying why when a turn was due. It never
        raises: a failure here must not undo the triage or the review that led to it."""
        if not director.agent(self.cfg):
            return None
        try:
            return self._director_turn_in(issue, card, team, wt, result, trigger)
        except Exception as e:
            self.log(self.redact(f"{issue.key}: the automatic director failed: {type(e).__name__}: {e}"))
            try:
                self._director_undecided(issue, trigger, f"it failed to run ({type(e).__name__})")
            except Exception:
                pass
            return None

    def _director_turn_in(self, issue, card, team, wt, result: dict, trigger: dict, _again: bool = False) -> dict | None:
        key, kind = issue.key, trigger["kind"]
        alarm = bool(trigger.get("alarm"))             # an idle-alarm turn: outside the turn limit, and quiet
        rec = self.control.task(key)
        go, why = director.wants_turn(self.cfg, rec, kind, team, alarm=alarm)
        if not go:
            if why:
                self._director_undecided(issue, trigger, why)
            return None
        # the director's adapter, or a `[studio] director_fallback` vendor while it is over its usage limit
        name, stand_in = self._acting(director.agent(self.cfg), "director_fallback")
        if name is None:                               # held: no turn is used
            self._director_undecided(issue, trigger, f"its adapter `{director.agent(self.cfg)}` cannot run: {stand_in}")
            return None
        if stand_in:
            self.log(f"{key}: automatic director by {name} ({stand_in})")
        adapter = self.adapters.get(name)
        if adapter is None or (getattr(adapter, "remote", False) and not getattr(adapter, "ask", None)):
            self._director_undecided(issue, trigger, f"its adapter `{name}` cannot run on this machine")
            return None
        gen, was = rec.get("generation"), rec["state"]
        sha = result.get("tested_sha") or ""

        def take(root):                                # the turn is counted before it runs: a crash cannot repeat it
            r = state.read(root, key)
            if r["state"] != was or r.get("generation") != gen:
                return False
            if alarm:                                  # paced by the hour, not by the turn limit; one machine wins
                if not director.alarm_due(self.cfg, r, now()):
                    return False
                r["director_alarm_at"] = iso()
                state.write(root, r, "automatic director: idle-alarm turn")
                return True
            if director.turns_used(r) >= director.turns(self.cfg):
                return False
            r["director_turns"] = director.turns_used(r) + 1
            state.write(root, r, f"automatic director: turn {r['director_turns']}")
            return True
        if not self.control.transact(take, f"director turn {key}"):
            return None
        code_repo, fresh = card.repo or issue.repo, None
        if wt is None:                                 # a review that gave up, an idle alarm: no run worktree is at hand
            failed = None
            try:
                tip = f"origin/{self.cfg.repo(code_repo).base}"
            except Exception:
                tip = ""
            for at_sha in dict.fromkeys(s for s in (sha, result.get("base_sha") or "", tip) if s):
                try:                                   # a blocked run's commit may never have been pushed: its base then
                    fresh = self._review_checkout(code_repo, at_sha, f"{issue.number}-director")
                    break
                except Exception as e:
                    failed = e
            if fresh is None:
                self._director_undecided(issue, trigger, f"no checkout to read ({type(failed).__name__})")
                return None
        try:
            with self._reviewing(key, "director triage", name):
                raw, void = self._director_session(adapter, name, issue, card, team, Path(fresh or wt), result, rec, trigger)
        finally:
            if fresh is not None:
                self._drop_review_checkout(code_repo, fresh)
        limited = None if director.read(raw)[0] else self._limit_hit(Path(fresh or wt) / ".foreman" / "director", name)
        if limited:
            # its vendor refused the session: the turn is handed back, and a fallback director (if any) takes it now
            def untake(root):
                r = state.read(root, key)
                if r["state"] != was or r.get("generation") != gen or director.turns_used(r) <= 0:
                    return False
                r["director_turns"] = director.turns_used(r) - 1
                state.write(root, r)
                return True
            if not alarm:
                self.control.transact(untake, f"director turn handed back {key}")
            if not alarm and not _again and self._acting(director.agent(self.cfg), "director_fallback")[0]:
                return self._director_turn_in(issue, card, team, wt, result, trigger, _again=True)
            self._director_undecided(issue, trigger, f"its adapter `{name}` cannot run: {limits.line(limited)}")
            return None
        if void:
            self._director_undecided(issue, trigger, f"{void}, so its turn is void")
            return None
        decision, why = director.read(raw)
        if decision is None:
            self._director_undecided(issue, trigger, why)
            return None
        action, note = decision["action"], decision["note"]
        entry = {"action": action, "note": note, "by": director.identity(self.cfg), "generation": gen, "trigger": kind,
                 "at": iso()}
        amended = None
        if alarm:
            entry["alarm"] = True
            if action == "owner":                      # nothing new to say: the person was told when it first landed
                self.log(f"{key}: idle alarm: the automatic director ({name}) still hands it to the owner")
                return None
        if action in ("amend", "retry", "approve", "supersede") and was != "blocked":
            self._director_undecided(issue, trigger, f"{action} is for a blocked card; this one is {was}", note=note)
            return None
        if action == "correct":
            new = refused = None
            if was != "verified":
                refused = f"correct is for a verified card with a review defect; this one is {was}"
            else:
                new, refused = mandate.director_correction(self.queue, self.control, self.cfg, key, note,
                                                           director.identity(self.cfg))
            if not new:
                self._director_undecided(issue, trigger, refused, note=note)
                return None
            entry.update(correction=new, sha=(rec.get("verified") or {}).get("sha"))
        other = None
        if action in ("approve", "supersede"):
            other, refused = self._director_other(issue, team, rec, decision)
            if other is None:
                self._director_undecided(issue, trigger, refused, note=note)
                return None
        if action == "approve":
            waits, refused = self._director_wait_on(issue, rec, other.number)
            if waits is None:
                self._director_undecided(issue, trigger, refused, note=note)
                return None
            self._director_release(issue, other)
            entry.update(released=other.key, changes=[f"released {other.key}"] + waits)
        if action == "supersede":
            if other.state == "proposed":
                self._director_release(issue, other)
            entry.update(superseded_by=other.key)
        if action == "review-again":
            role = decision["role"]
            if kind != "review":
                why = "review-again is only for a review that ran out of attempts"
            elif director.reviewed_again(rec, role, sha):
                why = f"it already sent the {role} review of {sha[:12]} again once"
            elif role not in state.review_gave_up(rec, config.review_max_attempts(self.cfg), sha):
                why = f"the {role} review of {sha[:12]} did not run out of attempts"
            elif role not in self.control.review_again(key, role, director.identity(self.cfg),
                                                       why="sent again by the automatic director"):
                why = f"the {role} review could not be sent again"
            else:
                why = ""
            if why:
                self._director_undecided(issue, trigger, why, note=note)
                return None
            entry.update(role=role, sha=sha)
        if action == "amend":
            amended, refused = self._apply_amend(issue, team, rec, decision["amend"], as_director=True)
            if amended is None:
                self._director_undecided(issue, trigger, refused, proposed=decision["amend"], note=note)
                return None
            entry.update(amend=amended["amend"], changes=amended["changes"])

        def mutate(root):                              # the only state this ever writes is `ready`, from `blocked`
            r = state.read(root, key)
            if r["state"] != was or r.get("generation") != gen:
                return False
            r["director"] = (r.get("director") or [])[-9:] + [entry]
            if action in ("amend", "retry", "approve") and r["state"] == "blocked":
                r["guidance"] = note
                r["state"] = "ready"
                r.pop("blocked_reason", None)
                if amended and amended.get("team"):
                    r["team"] = amended["team"]
            if action == "supersede":
                r.update(state="superseded", superseded_by=other.key)
                self.control._claim_file(root, key).unlink(missing_ok=True)
            state.write(root, r, f"automatic director: {action}")
            return True
        if not self.control.transact(mutate, f"director {key}"):
            return None
        changes = (amended or {}).get("changes") or entry.get("changes") or []
        listed = ("\n\n" + "\n".join(f"- {c}" for c in changes)) if changes else ""
        tail = {"amend": "The card is amended; running it again.", "retry": "Running it again with this guidance.",
                "review-again": f"The {entry.get('role')} review is sent again.",
                "correct": f"Correction {entry.get('correction')} is filed and released; it is reviewed against this "
                           "note, not the wider finding.",
                "approve": f"{entry.get('released')} is released, and this card runs again once it has merged.",
                "supersede": f"{entry.get('superseded_by')} replaces this card; the cards that waited for it now wait "
                             "for that one.",
                "owner": "It waits for you: nothing else moves it."}[action]
        acting = f"\n\nDirector session by {name} ({stand_in})." if stand_in else ""
        self._comment(issue.repo, issue.number, self.redact(
            f"🧭 **Director (automatic)**: **{director.LABEL.get(action, action)}**{listed}{acting}\n\n{note}\n\n{tail}"))
        self.log(f"{key}: automatic director ({name}): {action}")
        if action in ("amend", "retry", "approve"):
            self.queue.set_state(issue.repo, issue.number, "ready")
        if action == "supersede":
            self._director_retire(issue, other, note)
        if action == "owner":
            self._notify_owner(issue, entry)
        return entry

    def _director_other(self, issue, team, rec: dict, decision: dict) -> tuple[Issue | None, str]:
        """The card `work director approve <key>` releases or `work director supersede --by <key>` names, when the
        automatic director may use it: (issue, "") or (None, why not). A proposed card must pass
        director.release_problem; a replacement that already runs must still be live and tied to this card."""
        action = decision["action"]
        number = director.card_number(decision["target"] if action == "approve" else decision["by"])
        if action == "supersede" and decision.get("target") and director.card_number(decision["target"]) != issue.number:
            return None, f"it may only supersede the card on its desk (#{issue.number}), not {decision['target']}"
        if number == issue.number:
            return None, f"#{number} is the card on the desk itself"
        try:
            other = self.queue.get(issue.repo, number)
        except Exception:
            return None, f"there is no card #{number} in {issue.repo}"
        note = self._lead_note(rec)
        if other.state == "proposed" and not other.closed or action == "approve":
            cards = forecast.cards_for(self.queue.list(issue.repo))
            ms = lambda k: getattr(cards.get(k), "milestone", None)
            filers = None
            if self.cfg.queue_backend == "github":           # the offline file queue has no authors to go by
                from .. import people
                try:
                    own = people.whoami(self.cfg)
                except Exception:
                    own = None
                filers = director.trusted_filers(self.cfg, own)
            why = director.release_problem(self.cfg, issue, team.id if team else None, ms(issue.key), other,
                                           ms(other.key), note, filers=filers)
            return (None, why) if why else (other, "")
        if number < issue.number:
            return None, f"#{number} was filed before #{issue.number}, so it does not replace it"
        st = self.control.task(other.key).get("state") or other.state
        if st in ("cancelled", "superseded") or (other.closed and st not in ("accepted", "merged", "done")):
            return None, f"#{number} is {st or 'closed'}: it replaces nothing"
        if not director.linked(issue, other, note):
            return None, (f"nothing ties #{number} to #{issue.number}: the lead's escalation does not name it and it "
                          f"does not name #{issue.number}")
        return other, ""

    def _director_wait_on(self, issue, rec: dict, number: int) -> tuple[list[str] | None, str]:
        """Make the blocked card wait for the prerequisite the automatic director releases: `depends_on` gets its
        number, the notes say so, and the new text is pinned as approved by the director agent (as an amendment
        is). ([what changed], "") or (None, why it is refused). Only a card whose current text is approved."""
        from ..taskspec import render_body
        try:
            live = self.queue.get(issue.repo, issue.number)
            card = parse_card(live.body)
        except Exception as e:
            return None, f"the card could not be read ({type(e).__name__})"
        if not approval.is_approved(self.control, live):
            return None, "the card was edited since it was approved"
        if number in card.depends_on:
            return [], ""
        card.depends_on = sorted(set(card.depends_on) | {number})
        line = f"Waits for #{number}, which the automatic director released on {iso()[:10]}."
        notes = body_notes(live.body)
        body = render_body(card, f"{notes}\n\n{line}" if notes else line)
        try:
            self.queue.edit_body(issue.repo, issue.number, body)
            approval.record_written(self.control, self.queue, issue.repo, issue.number, director.identity(self.cfg), body)
        except approval.TextChanged:                   # someone else's edit landed on it: theirs to approve, not ours
            return None, "the card was edited while it was being rewritten"
        except Exception as e:
            try:
                self.queue.edit_body(issue.repo, issue.number, live.body)
            except Exception:
                pass
            return None, f"the card could not be rewritten ({type(e).__name__})"
        return [f"depends_on + #{number}"], ""

    def _director_release(self, issue, other) -> None:
        """Release a proposed card the automatic director may release (`_director_other` said so): pin its text as
        approved by the director agent and make it ready."""
        approval.record(self.control, [other], director.identity(self.cfg))
        self.queue.set_state(other.repo, other.number, "ready")
        self._comment(other.repo, other.number, self.redact(
            f"🧭 **Director (automatic)**: released for #{issue.number}. It was filed for that card, in its team and "
            "milestone, and it is a valid card with no person-only path."))

    def _director_retire(self, issue, other, note: str) -> None:
        """After the record says `superseded`: the label, the dependents' wait moved to the replacement, the issue
        closed. Each step alone may fail without undoing the decision (the reconciler projects the state again)."""
        from .. import actions
        try:
            self.queue.set_state(issue.repo, issue.number, "superseded")
        except Exception as e:
            self.log(f"{issue.key}: could not label it superseded: {e}")
        moved = []
        for dep, dep_card in actions.dependents(self.queue, issue.key):
            if dep.number == other.number:
                continue
            try:
                actions.move_dependency(self.queue, self.control, dep, dep_card, issue.number, other.number,
                                        director.identity(self.cfg), "by the automatic director")
                moved.append(dep.key)
            except Exception as e:
                self.log(f"{dep.key}: could not move its wait from #{issue.number} to #{other.number}: {e}")
        if moved:
            self.log(f"{issue.key}: superseded by {other.key}; now waiting for it: {', '.join(moved)}")
        try:
            self.queue.close_issue(issue.repo, issue.number)
        except Exception as e:
            self.log(f"{issue.key}: could not close the superseded issue: {e}")

    def _related_cards(self, issue, rec: dict) -> list[str]:
        """One line per card filed after this one that it is tied to (director.linked): what `approve` and
        `supersede` may name."""
        note = self._lead_note(rec)
        out = []
        try:
            issues = self.queue.list(issue.repo)
        except Exception:
            return out
        cards = forecast.cards_for(issues)
        for other in issues:
            if other.number <= issue.number or not director.linked(issue, other, note):
                continue
            c = cards.get(other.key)
            team = studio.team_for(self.cfg, getattr(other, "labels", []), c) if c else None
            out.append(f"- #{other.number} ({'closed, ' if other.closed else ''}fm:{other.state}, team "
                       f"{team.id if team else 'none'}, milestone {getattr(c, 'milestone', None) or 'none'}): {other.title[:120]}")
        return out[:12]

    # -- the idle alarm (issue 112) ------------------------------------------------------------------------------------
    def _idle_alarm(self, issues: list, started: int, once: bool = False) -> None:
        """While this machine has a free slot and started nothing this pass, every card that has waited on the
        director's desk for `[studio] idle_alarm_minutes` gets a fresh automatic-director turn (at most once an
        hour per card, outside the turn limit), and one `stalled` notice says so. 2026-11-28: three cards the
        director had handed to the owner kept two machines idle for 3 to 14 hours, although the cards that would
        have settled them were filed in the meantime."""
        if started or not director.agent(self.cfg) or director.idle_alarm_minutes(self.cfg) <= 0:
            return
        with self.mu:
            busy = len(self.running)
        slots = int((self.cfg.slots or {}).get("agent", 0) or 0) if isinstance(self.cfg.slots, dict) else 0
        if slots and busy >= slots:                    # no free agent slot: the machine is not idle
            return
        thread = getattr(self, "_alarm_thread", None)
        if thread is not None and thread.is_alive():
            return
        at, due = now(), []
        tries = config.review_max_attempts(self.cfg)
        for i in issues:
            if i.closed or i.state not in ("blocked", "verified"):
                continue
            rec = self.control.task(i.key)
            trigger = director.desk_trigger(rec, tries)
            if trigger and director.alarm_due(self.cfg, rec, at):
                due.append((i, rec, trigger))
        if not due:
            return

        def work():
            from ..notify import Notifier
            try:
                n = Notifier(self.cfg, self.control, self.log)
                for text in n.deliver([director.alarm_event(self.cfg.host, [i.key for i, _, _ in due],
                                                            director.idle_alarm_minutes(self.cfg), at)]):
                    self.log(f"notified: {text[:80]}")
            except Exception as e:
                self.log(f"notifications failed: {e}")
            for i, rec, trigger in due:
                try:
                    self._alarm_turn(i, rec, trigger)
                except Exception as e:
                    self.log(self.redact(f"{i.key}: idle-alarm turn failed: {type(e).__name__}: {e}"))
        if once:
            work()
            return
        self._alarm_thread = threading.Thread(target=work, daemon=True)
        self._alarm_thread.start()

    def _alarm_turn(self, issue, rec: dict, trigger: dict) -> dict | None:
        """One idle-alarm turn on a card still on the desk, from a fresh checkout (no run worktree is at hand)."""
        listed, issue = issue, self._at_approved_text(issue)
        if issue is None:
            raise CardError(f"{listed.key} is not at an approved text: {approval.NOT_APPROVED_TEXT}")
        card = parse_card(issue.body)
        team = self.team_of(issue, card)
        run_id = str((rec.get("verified") or {}).get("run_id") or rec.get("run_id") or "alarm")
        result = read_json(self.control.root / "runs" / state.key_path(issue.key) / run_id / "result.json") or {}
        if not result.get("tested_sha"):
            sha = (rec.get("verified") or {}).get("sha") or ""
            result = {**result, "run_id": run_id, "tested_sha": sha, "base_sha": (rec.get("verified") or {}).get("base") or "",
                      "generation": rec.get("generation"), "stages": result.get("stages") or []}
        result.setdefault("run_id", run_id)
        self.log(f"{issue.key}: idle alarm: on the director's desk since "
                 f"{state.when(director.desk_since(rec).isoformat())}; the automatic director looks again")
        return self._director_turn_in(issue, card, team, None, result, {**trigger, "alarm": True})

    def _director_session(self, adapter, name: str, issue, card, team, wt: Path, result: dict, rec: dict,
                          trigger: dict) -> tuple[dict, str]:
        """Run the director's read-only session in `wt`. (what it left in director.json, why the session is void or "")."""
        ddir = fresh_dir(Path(wt) / ".foreman" / "director")   # never a decision file from an earlier session or another agent
        sha, base = result.get("tested_sha") or "", result.get("base_sha") or ""
        diff = self._git(wt, "diff", "--stat", "--patch", f"{base}..{sha}", check=False).stdout if base and sha else ""
        if len(diff) > LEAD_DIFF_CHARS:
            diff = diff[:LEAD_DIFF_CHARS] + "\n[workcard] diff truncated"
        rules, rules_path = "", DIRECTOR_RULES
        for path in (DIRECTOR_RULES, OLD_DIRECTOR_RULES) if base else ():   # as committed: never a file a run left
            shown = self._git(wt, "show", f"{base}:{path}", check=False)
            if shown.returncode == 0:
                rules, rules_path = shown.stdout, path
                break
        hosts = sorted({str(w.get("host")) for w in self.control.workers() if w and w.get("host")})
        prompt = director_prompt(self.cfg, team, issue, card, result, rec, diff, trigger, hosts, rules,
                                 record_file=_record_file(adapter, ddir / "director.json"),
                                 turns_left=director.turns(self.cfg) - director.turns_used(rec) - 1,
                                 related=self._related_cards(issue, rec), rules_path=rules_path)
        dirty0 = self._review_dirty(wt)                # a lead's void triage may have left changes: only new ones count
        head0 = self._git(wt, "rev-parse", "HEAD", check=False).stdout.strip()
        self._lead_session(adapter, issue, card, team, wt, ddir, prompt, DIRECTOR_ROLE, result["run_id"], sha, vendor=name)
        raw = _reviewer_json(ddir / "director.json")
        if self._review_dirty(wt) != dirty0:
            return raw, "it changed the worktree"
        head = self._git(wt, "rev-parse", "HEAD", check=False).stdout.strip()
        if head != head0:
            return raw, f"it moved HEAD to {head[:12]}"
        return raw, ""

    def _director_undecided(self, issue, trigger: dict, why: str, proposed=None, note: str = "") -> None:
        """A due turn of the automatic director that changed nothing: say so once on the card, keep it in the record
        (`work why` shows it), and leave the card to the person as before."""
        key = issue.key
        if trigger.get("alarm"):                       # an idle-alarm turn that changed nothing: the card is as it was
            self.log(f"{key}: idle alarm: the automatic director changed nothing ({why})")
            return
        entry = {"action": director.UNDECIDED, "note": why, "by": director.identity(self.cfg), "trigger": trigger.get("kind"),
                 "at": iso()}
        if proposed:
            entry["proposed_amend"] = proposed
        if note:
            entry["said"] = note

        def mutate(root):
            r = state.read(root, key)
            entry["generation"] = r.get("generation")
            r["director"] = (r.get("director") or [])[-9:] + [entry]
            state.write(root, r)
            return True
        try:
            self.control.transact(mutate, f"director {key}")
        except Exception as e:
            self.log(f"{key}: could not record the automatic director's turn: {e}")
        self.log(f"{key}: the automatic director could not decide: {why}")
        said = f"\n\nIts note: {note}" if note else ""
        self._comment(issue.repo, issue.number, self.redact(
            f"Workcard: the automatic director could not decide ({why}); it waits for you.{said}"))
        # 2026-11-26: only the `owner` decision sent a notice, so a card the director gave up on waited for a person
        # who was never told. It is the same hand-over, so it is the same `owner` notice.
        self._notify_owner(issue, {**entry, "note": f"the automatic director could not decide ({why}); it waits for you"})

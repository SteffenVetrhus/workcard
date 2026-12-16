"""Team leads' sessions: running a lead locally or in the cloud, triaging a blocked card, and applying a lead's amendment.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import threading
from pathlib import Path

from .. import amend, approval, director, mandate, money, state, studio
from ..adapters import RunContext
from ..control import key_path
from ..ledger import Ledger
from ..runtools import TRIAGE_ACTIONS
from ..taskspec import parse_card
from ..util import (ProcessScope, iso, kill_tree, read_json, write_json)
from .briefs import _record_file, triage_prompt
from .common import DIRECTOR_ROLE, LEAD_DIFF_CHARS, SESSION_EXIT, _int_setting, fresh_dir
from .session_results import _amend_of, director_from_output, parse_lead_command, verdict_from_output


class LeadsMixin:
    """Team leads' sessions: running a lead locally or in the cloud, triaging a blocked card, and applying a lead's amendment."""

    def _lead_session(self, adapter, issue, card, team, wt: Path, run_dir: Path, prompt: str, role: str,
                      run_id: str, sha: str, vendor: str | None = None) -> dict:
        """Run the team lead (a local vendor) in the task's worktree with a read-only brief. Its cost is recorded as
        spend and, under runs/, against the team, so the Studio tab counts what the lead costs. `vendor` names a
        different adapter for a dispatched review role; the default is the team's lead."""
        vendor = vendor or team.lead
        eff = self.effective_card(card)
        minutes = float((studio.studio(self.cfg).get("lead_minutes")) or 15)
        eff["budget"] = {**eff.get("budget", {}), "minutes": minutes, "files": 0}
        eff["scope"] = {**eff.get("scope", {}), "paths": [], "tests": []}   # every edit is out of scope
        lead_run = f"{run_id}-{role}"
        led = Ledger.create(run_dir, eff, {"key": issue.key, "title": issue.title, "run_id": lead_run,
                                           "vendor": vendor, "host": self.cfg.host, "role": role,
                                           "team": team.id if team else None, "sha": sha, "started_at": iso()},
                            measures=self._measures(vendor))
        (run_dir / "TASK.md").write_text(prompt, encoding="utf-8")
        if getattr(adapter, "remote", False):
            self._lead_in_cloud(adapter, issue, card, run_dir, prompt, led, minutes, sha, role=role)
        else:
            ctx = RunContext(issue.key, wt, run_dir, prompt, led, run_dir / "agent.log",
                             private_dir=self._private_dir(issue.key, lead_run))
            adapter.prepare(ctx)
            proc = adapter.launch(ctx)
            scope = ProcessScope()
            tree = scope.adopt(proc)
            def _timed_out():
                try:
                    (run_dir / "TIMEOUT").write_text(iso(), encoding="utf-8")      # tells "no verdict" from "ran out of time"
                except OSError:
                    pass
                scope.kill_all()
            timer = threading.Timer(minutes * 60 * 2, _timed_out)
            timer.start()
            try:
                adapter.consume(proc, ctx)
            finally:
                timer.cancel()
                if proc.poll() is None:
                    scope.kill_all()
                    kill_tree(proc)
                scope.forget(tree)
            try:                                       # for _limit_hit: a refusal printed as plain text needs the exit code
                (run_dir / SESSION_EXIT).write_text(str(proc.returncode), encoding="utf-8")
            except OSError:
                pass
            if role == DIRECTOR_ROLE:
                director_from_output(run_dir)
            else:
                verdict_from_output(run_dir)
        # The session is over: its folder stays in the worktree (kept worktrees keep it for days), and an MCP
        # verdict from a person standing there must be refused, not written into a folder nobody reads again
        # (final review of #57). runtools.run_live reads this marker.
        if not (run_dir / "result.json").exists():
            write_json(run_dir / "result.json", {"ended": iso(), "role": role, "run_id": lead_run})
        used = led.summary()["used"]
        from ..dashboard import _run_session
        record = {"key": issue.key, "run_id": lead_run, "role": role, "team": team.id if team else None, "vendor": vendor,
                  "sha": sha, "type": "lead", "ok": True, "usage": used, "cost_usd": used.get("usd"), "finished_at": iso(),
                  "billing": money.billing(self.cfg, vendor),
                  "session": _run_session(run_dir)}
        try:
            self.control.release(issue.key, lead_run, None, (vendor, used.get("tokens") or 0, used.get("usd") or 0.0)
                                 if used.get("tokens") or used.get("usd") else None,
                                 extra={f"runs/{key_path(issue.key)}/{lead_run}/lead.json": record})
        except Exception as e:
            self.log(f"{issue.key}: could not record the lead's cost: {e}")
        return used

    def _lead_in_cloud(self, adapter, issue, card, run_dir: Path, prompt: str, led, minutes: float, sha: str,
                       role: str = "") -> None:
        """A lead on Managed Agents: one read-only session on the code repo. Its final message ends with the same
        `work verdict ...` / `work triage ...` line a local lead would run; it is parsed into the same file. The session
        sees the commit under review when it was pushed, else the base (the diff is in the brief either way)."""
        code_repo = card.repo or issue.repo
        rec = self.control.task(issue.key)
        branch = (rec.get("verified") or {}).get("branch")
        ref = sha if branch and sha and rec.get("publish", "draft_pr") != "none" else self.cfg.repo(code_repo).base
        try:
            text, usage = adapter.ask(prompt, code_repo, ref, self.cfg.home, minutes,
                                      on_session=lambda sid: led.record("cloud_session", session=sid))
        except Exception as e:
            self.log(self.redact(f"{issue.key}: cloud lead failed: {type(e).__name__}: {e}"))
            return
        (run_dir / "agent.log").write_text(self.redact(text), encoding="utf-8")
        led.record("usage", tokens_total=usage.get("tokens"), usd=usage.get("usd"))
        cmd = parse_lead_command(text) if role != DIRECTOR_ROLE else None
        if cmd:
            kind, action, note = cmd
            write_json(run_dir / ("verdict.json" if kind == "verdict" else "triage.json"),
                       {("verdict" if kind == "verdict" else "action"): action, "note": note[:3000], "at": iso(),
                        **_amend_of(text, action)})
        decided = director.parse_command(text) if role == DIRECTOR_ROLE else None
        if decided:                                   # the automatic director's `work director ...` line
            write_json(run_dir / "director.json", {**decided, "at": iso()})
        if branch and sha:                            # a cloud lead must not have pushed to the branch it reviewed
            tip = self._git(self._repo_dir(code_repo), "ls-remote", "origin", f"refs/heads/{branch}", check=False).stdout.split()
            if tip and tip[0] != sha:
                (run_dir / "verdict.json").unlink(missing_ok=True)
                (run_dir / "triage.json").unlink(missing_ok=True)
                (run_dir / "director.json").unlink(missing_ok=True)
                self._comment(issue.repo, issue.number, f"Workcard: the cloud lead's review is void: `{branch}` moved "
                                                        f"to `{tip[0][:12]}` during the review.")

    def _triage_limited(self, issue, card, team, wt: Path, result: dict, why: str) -> None:
        """No lead can triage this block: the lead's vendor is over its usage limit and no `[studio] lead_fallback`
        vendor can stand in here. Nothing is counted (`lead_retries` and `lead_amends` stay as they were) and the lead
        is not said to have failed; the card goes to the director's desk, where the automatic director answers first."""
        self.log(f"{issue.key}: no lead triage: {why}")
        self._comment(issue.repo, issue.number, f"Workcard: the {team.name} lead did not triage this block: {why}. "
                                                "No retry was used.")
        self._director_turn(issue, card, team, wt, result, {"kind": "no-triage", "why": f"no lead could run ({why})"})
        return None

    def _lead_triage(self, issue, card, team, wt: Path, result: dict, _again: bool = False) -> dict | None:
        """The team lead diagnoses a blocked run: retry with guidance (within `lead_retries`), split, escalate, or
        amend the card itself and rerun it (within `lead_amends`, inside its own team's paths; amend.py)."""
        key = issue.key
        lead_vendor, stand_in = self._acting_lead(team)   # the lead, or a `lead_fallback` while it is over its usage limit
        if lead_vendor is None:
            return self._triage_limited(issue, card, team, wt, result, stand_in)
        adapter = self.adapters.get(lead_vendor)
        if adapter is None or (getattr(adapter, "remote", False) and not getattr(adapter, "ask", None)):
            return None
        if stand_in:
            self.log(f"{key}: lead triage by {lead_vendor} ({stand_in})")
        rec = self.control.task(key)
        triage_dir = fresh_dir(Path(wt) / ".foreman" / "lead-triage")      # nothing the builder left counts
        sha = result.get("tested_sha") or ""
        base = result.get("base_sha") or ""
        diff = self._git(wt, "diff", "--stat", "--patch", f"{base}..{sha}", check=False).stdout if base and sha else ""
        if len(diff) > LEAD_DIFF_CHARS:
            diff = diff[:LEAD_DIFF_CHARS] + "\n[workcard] diff truncated"
        retries_left = int(studio.studio(self.cfg).get("lead_retries", 1)) - int(rec.get("lead_retries") or 0)
        amends_left = _int_setting(studio.studio(self.cfg).get("lead_amends"), amend.DEFAULT_AMENDS) \
            - int(rec.get("lead_amends") or 0)
        prompt = triage_prompt(self.cfg, team, issue, card, result, rec, diff, self._skills_text(issue, card, wt, base=base),
                               self.control.latest_checkpoint(key), retries_left,
                               record_file=_record_file(adapter, triage_dir / "triage.json"), amends_left=amends_left)
        self._lead_session(adapter, issue, card, team, wt, triage_dir, prompt, "lead-triage", result["run_id"], sha,
                           **({"vendor": lead_vendor} if stand_in else {}))
        t = read_json(triage_dir / "triage.json") or {}
        if t.get("action") not in TRIAGE_ACTIONS and self._limit_hit(triage_dir, lead_vendor):
            # the lead's vendor refused the session: nothing was triaged and nothing is counted. A fallback lead takes
            # it now (the limit is on record, so `_acting_lead` no longer names this vendor); with none, the director.
            if not _again and self._acting_lead(team)[0]:
                return self._lead_triage(issue, card, team, wt, result, _again=True)
            return self._triage_limited(issue, card, team, wt, result, self._acting_lead(team)[1]
                                        or f"{lead_vendor} is over its usage limit")
        dirty = self._review_dirty(wt)
        if dirty or t.get("action") not in TRIAGE_ACTIONS:
            self._comment(issue.repo, issue.number, f"Workcard: the {team.name} lead could not triage this block "
                                                    f"({'it changed the worktree' if dirty else 'no decision'}); it waits for you.")
            self._director_turn(issue, card, team, wt, result, {
                "kind": "no-triage", "why": "its triage changed the worktree, so it is void" if dirty
                else "its triage ended with no decision"})
            return None
        action = t["action"]
        if action == "retry" and retries_left <= 0:
            action = "escalate"
            t["note"] = f"(retry limit reached) {t.get('note', '')}"
        amended = None                                 # {"amend", "changes"} once the card is rewritten and approved
        if action == "amend":
            if amends_left <= 0:
                refused = "amend limit reached"
            else:
                amended, refused = self._apply_amend(issue, team, rec, t.get("amend"))
            if amended is None:
                action = "escalate"
                t["note"] = f"({refused}) {t.get('note', '')}"
        entry = {"action": action, "note": t.get("note", ""), "by": studio.lead_identity(team),
                 "generation": rec.get("generation"), "at": iso()}
        if amended:
            entry["amend"] = amended["amend"]
            entry["changes"] = amended["changes"]
        elif t.get("action") == "amend" and amend.clean(t.get("amend")):
            entry["proposed_amend"] = amend.clean(t.get("amend"))    # refused: the director sees what the lead wanted

        def mutate(root):
            r = state.read(root, key)
            if r["state"] != "blocked" or r.get("generation") != rec.get("generation"):
                return False
            r["triage"] = (r.get("triage") or [])[-9:] + [entry]
            if action == "retry":
                r["guidance"] = entry["note"]
                r["lead_retries"] = int(r.get("lead_retries") or 0) + 1
                r["state"] = "ready"
                r.pop("blocked_reason", None)
            elif action == "amend":                    # like a retry, but it does not use up `lead_retries`
                r["guidance"] = entry["note"]
                r["lead_amends"] = int(r.get("lead_amends") or 0) + 1
                r["state"] = "ready"
                r.pop("blocked_reason", None)
            state.write(root, r, f"lead triage: {action}")
            return True
        if not self.control.transact(mutate, f"triage {key}"):
            return None
        icon = {"retry": "🔁", "split": "✂️", "escalate": "📣", "amend": "🩹"}[action]
        listed = f"\n\nLead triage by {lead_vendor} ({stand_in})." if stand_in else ""
        if amended:
            listed += "\n\n" + "\n".join(f"- {c}" for c in amended["changes"])
        elif entry.get("proposed_amend"):
            want = entry["proposed_amend"]
            listed += "\n\nThe amendment the lead asked for (not applied):\n" + "\n".join(
                [f"- check `{c['replace']}` → `{c['with']}`" for c in want["checks"]]
                + [f"- scope + `{p}`" for p in want["scope_add"]])
        tail = {"retry": "Retrying with this guidance.", "amend": "The card is amended; running it again."}.get(
            action, "This needs the director.")
        self._comment(issue.repo, issue.number, self.redact(
            f"{icon} **{team.name} lead triage**: **{action}**{listed}\n\n{entry['note']}\n\n{tail}"))
        if action in ("retry", "amend"):
            self.queue.set_state(issue.repo, issue.number, "ready")
        if action == "escalate":                       # the director's desk: the automatic director answers first
            self._director_turn(issue, card, team, wt, result, {"kind": "escalate", "entry": entry})
        return entry

    def _apply_amend(self, issue, team, rec: dict, raw, as_director: bool = False) -> tuple[dict | None, str]:
        """Validate a lead's amendment of a blocked card and, when it holds, rewrite the issue body with the amended
        card (notes kept, one line added) and pin the new text as approved by `lead:<team>`, so the worker does not
        refuse it as edited since approval. ({"amend", "changes"}, "") or (None, why it is refused): a refusal
        changes nothing and the triage becomes an escalation. Only a card whose current text is approved is amended,
        so an edit nobody approved is never approved by this. `as_director`: the automatic director's amendment
        (director.plan: any team's paths, a team move, a host), pinned as approved by `director-agent:<adapter>`."""
        from ..taskspec import body_notes, render_body
        key = issue.key
        try:
            live = self.queue.get(issue.repo, issue.number)
            card = parse_card(live.body)
        except Exception as e:
            return None, f"amend refused: the card could not be read ({type(e).__name__})"
        if not approval.is_approved(self.control, live):
            return None, "amend refused: the card was edited since it was approved"
        now_rec = self.control.task(key)
        if now_rec.get("state") != "blocked" or now_rec.get("generation") != rec.get("generation"):
            return None, "amend refused: the task is no longer blocked on this run"
        if as_director:
            hosts = [str(w.get("host")) for w in self.control.workers() if w and w.get("host")]
            new_card, changes, why = director.plan(self.cfg, card, raw, hosts, team.id if team else None)
        else:
            new_card, changes, why = amend.plan(self.cfg, team, card, raw, studio.studio(self.cfg).get("high_risk"))
        if new_card is None:
            return None, f"amend refused: {why}"
        notes = body_notes(live.body)
        line = director.notes_line(iso()[:10], changes) if as_director else amend.notes_line(team, iso()[:10], changes)
        by = director.identity(self.cfg) if as_director else studio.lead_identity(team)
        body = render_body(new_card, f"{notes}\n\n{line}" if notes else line)
        try:
            self.queue.edit_body(issue.repo, issue.number, body)
        except Exception as e:
            return None, f"amend refused: the issue could not be rewritten ({type(e).__name__})"
        try:
            approval.record_written(self.control, self.queue, issue.repo, issue.number, by, body)
        except approval.TextChanged:                   # someone else's edit landed on it: theirs to approve, not ours
            return None, "amend refused: the card was edited while it was being amended"
        except Exception as e:                         # an edited card nobody approved would wait unseen: put it back
            try:
                self.queue.edit_body(issue.repo, issue.number, live.body)
            except Exception:
                pass
            return None, f"amend refused: the amended card could not be approved ({type(e).__name__})"
        if as_director:
            return {"amend": director.clean_amend(raw), "changes": changes, "team": new_card.team}, ""
        return {"amend": amend.clean(raw), "changes": changes}, ""

    # -- approve and supersede (issue 112) -----------------------------------------------------------------------------
    def _lead_note(self, rec: dict) -> str:
        """The lead's escalation of the run the card is still on (what names its prerequisite or replacement)."""
        tri = next((t for t in reversed(rec.get("triage") or []) if isinstance(t, dict)), None) or {}
        return str(tri.get("note") or "") if tri.get("generation") == rec.get("generation") else ""

    def _lead_defect(self, issue, card, team, note: str, sha: str) -> None:
        """A defect under a milestone mandate becomes a scoped correction (as a specialist's defect does). When no
        correction can be filed, nothing would fix it: say so on the issue and on the director's desk."""
        k, why = mandate.route_defect(self.queue, self.control, self.cfg, issue.key, sha, "lead",
                                      note or f"defect found in the {team.name} lead review", f"lead:{team.id}")
        self.log(f"{issue.key}: lead defect -> " + (f"correction {k}" if k else f"no correction ({why})"))
        self._say_needs_approval(issue.key, k, why)
        if not k and not mandate.is_waiting(why):
            self._comment(issue.repo, issue.number, f"⚠️ Workcard: **no correction task was filed** for this defect: {why}. "
                                                    "It stays open on this exact commit until a person files a fix or "
                                                    f"overrides it (`work accept {issue.key} --sha {sha} --override-defect`).")

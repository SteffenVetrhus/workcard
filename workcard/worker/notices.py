"""What Workcard tells people: issue comments, notifications, stalled-card events and owner notices.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations


from .. import director, forecast, mandate
from ..util import (iso, now)


class NoticesMixin:
    """What Workcard tells people: issue comments, notifications, stalled-card events and owner notices."""

    def _comment(self, repo: str, number: int, body: str) -> None:
        self.queue.comment(repo, number, self.redact(body))

    def _notify(self, issues: list, spend: tuple[dict, dict]) -> None:
        from .. import notify
        from ..notify import Notifier
        n = Notifier(self.cfg, self.control, self.log)
        # 2026-11-26: with the webhook variable missing this returned without a word, on every pass, for days. The
        # reason is now logged when it appears (and when it goes away), and the heartbeat carries it (`notify_problem`).
        problem = n.problem()
        if problem != getattr(self, "_notify_problem", None):
            self.log(f"notices cannot be sent from this machine: {problem}" if problem
                     else "notices can be sent from this machine again")
            self._notify_problem = problem
            self._kick_heartbeat()
        if not n.enabled:
            return
        try:
            for text in n.retry_pending():           # a post that failed, or a notice kept while the variable was missing
                self.log(f"notified (after a wait): {text[:80]}")
        except Exception as e:
            self.log(f"notice retry failed: {type(e).__name__}")
        try:
            said = getattr(self, "_silent_said", None) or set()
            quiet = [e for e in notify.silent_events(self.cfg, self.control.workers(), self.cfg.host) if e[1] not in said]
            if quiet:
                for text in n.deliver(quiet):
                    self.log(f"notified: {text[:80]}")
                self._silent_said = said | {e[1] for e in quiet}     # on record now (sent, or kept for a retry)
        except Exception as e:
            self.log(f"silent-worker notice failed: {type(e).__name__}")
        try:
            results = self.control.results()
            forecasts = None
            if self.cfg.milestones:
                up = [w for w in self.control.workers() if w]
                from ..why import agent_capacity
                capacity = sum(agent_capacity(w) for w in up) or 1     # agent slots plus each vendor's own pool (#102)
                forecasts = forecast.forecast(self.cfg, issues, results, capacity)
            hits = [{"milestone": name, "limits": st["limits"], "warnings": st.get("warnings", [])}
                    for name, (_, st) in getattr(self, "_mandates", {}).items() if st["limits"] or st.get("warnings")]
            for text in n.scan(issues, results, spend[0], spend[1], forecasts, self.control.metric_series(), mandates=hits,
                               handoffs=getattr(self, "_handoffs_now", [])):
                self.log(f"notified: {text[:80]}")
        except Exception as e:
            self.log(f"notifications failed: {e}")
        try:
            event = self._stalled_event(issues)
            if event and getattr(self, "_stall_sent", None) != event[1]:
                for text in n.deliver([event]):
                    self.log(f"notified: {text[:80]}")
                self._stall_sent = event[1]          # sent, or another worker already had: not offered again
        except Exception as e:
            self.log(f"stall notice failed: {e}")
        try:
            events = self._update_events()
            if events:
                for text in n.deliver(events):
                    self.log(f"notified: {text[:80]}")
                self._update_notices.update(e[1] for e in events)    # sent, or another worker already had
        except Exception as e:
            self.log(f"update notice failed: {e}")

    def _stalled_event(self, issues: list, at=None) -> tuple | None:
        """The `stalled` notice (`[notify] stalled_after_minutes`), once it is due: this worker has seen the full stop
        (notify.stall) on every pass for that many minutes and no task changed state meanwhile. One stall is one id,
        so every worker offers the same event and it is posted once; work that moves and stops again is a new one."""
        from .. import notify
        minutes = notify.stall_minutes(self.cfg)
        if minutes is None:
            return None
        at = at or now()
        with self.mu:
            mine = {"running": list(self.running), "slot_users": self._slot_users_locked()}
        merging = getattr(self, "_merge_thread", None) is not None and self._merge_thread.is_alive()
        own = {"host": self.cfg.host, "heartbeat": iso(at), **mine, "why": dict(self._why), "paused": self.paused_here or self.host_pause is not None,
               "team_paused": False, "updating": getattr(self, "_updating", None)}
        others = [w for w in self.control.workers() if w and w.get("host") != self.cfg.host]
        s = None if merging else notify.stall(self.cfg, self.control, issues, [own, *others], at)
        if not s:
            self._stall_seen = None
            return None
        seen = getattr(self, "_stall_seen", None)
        if not seen or seen[0] != s["id"]:
            self._stall_seen = seen = (s["id"], at)
        lasted = (at - seen[1]).total_seconds() / 60
        if s["minutes"] is not None:
            lasted = min(lasted, s["minutes"])
        return ("stalled", s["id"], notify.stall_text(s, lasted)) if lasted >= minutes else None

    def notify_main_red(self, repo: str, key: str, base: str, why: str) -> None:
        """Main is red and `on_red = "fix_first"` could not scope a card for it: with `stalled_after_minutes` set the
        person hears it at once, because nothing will fix it until they look."""
        from .. import notify
        if notify.stall_minutes(self.cfg) is None:
            return
        try:
            n = notify.Notifier(self.cfg, self.control, self.log)
            for text in n.deliver([notify.main_red_event(repo, key, base, why, n._link(key))]):
                self.log(f"notified: {text[:80]}")
        except Exception as e:
            self.log(f"notifications failed: {e}")

    def _notify_team_file(self) -> None:
        """team.toml does not parse and only a person can repair it: with notices configured they hear it once (one id
        per broken file, so the machines that see it post it once between them)."""
        from .. import notify
        try:
            event = notify.team_file_event(self.cfg)
            for text in notify.Notifier(self.cfg, self.control, self.log).deliver([event] if event else []):
                self.log(f"notified: {text[:80]}")
        except Exception as e:
            self.log(f"notifications failed: {e}")

    def _notify_hold(self, vendor: str, hold: dict, text: str) -> None:
        """The owner hears of the first hold in a row (a broken login is fixed by a person on that machine)."""
        if int(hold.get("streak") or 1) != 1:
            return
        from .. import notify
        try:
            event = ("owner", f"vendor-hold:{self.cfg.host}:{vendor}:{hold['since']}",
                     f"🔧 **{vendor} cannot work on {self.cfg.host}**: {text}. Its cards go to other agents and machines "
                     "meanwhile.")
            for line in notify.Notifier(self.cfg, self.control, self.log).deliver([event]):
                self.log(f"notified: {line[:80]}")
        except Exception as e:
            self.log(f"notifications failed: {e}")

    def _notify_owner(self, issue, entry: dict) -> None:
        """Tell the person now that the automatic director handed them a card: the same Discord channel and the same
        once-only record as every other notification (notify.py), without waiting for the next pass."""
        from ..notify import Notifier
        try:
            from ..notify import mention
            n = Notifier(self.cfg, self.control, self.log)
            tag = mention(self.cfg, self.control.task(issue.key), self.control.task)
            for text in n.deliver([director.owner_event(issue.key, issue.title, entry, n._link(issue.key), tag)]):
                self.log(f"notified: {text[:80]}")
        except Exception as e:
            self.log(f"notifications failed: {e}")

    def _say_needs_approval(self, key: str, k, why: str) -> None:
        """A correction was filed but no mandate could approve it: say so on the issue, loudly, with the command.
        A finding that joined the correction already filed for the commit (mandate.join_correction) is said too."""
        if k and mandate.needs_approval(why):
            repo, _, n = key.rpartition("#")
            self._comment(repo, int(n), f"⚠️ Workcard: correction **{k}** "
                                                    + ("now carries this finding" if mandate.joined(why) else "was filed for this defect")
                                                    + f", but it is **NOT APPROVED** and nothing runs it until you approve it: "
                                                    f"`work approve {k}`. ({why})")
        elif k and mandate.joined(why):
            repo, _, n = key.rpartition("#")
            self._comment(repo, int(n), f"Workcard: no new correction was filed: {why}.")

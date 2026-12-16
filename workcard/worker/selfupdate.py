"""Updating Workcard on this machine without a person: when to drain, the update itself, and the housekeeping around it.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import time

from .. import config
from ..util import (iso, now)


class SelfUpdateMixin:
    """Updating Workcard on this machine without a person: when to drain, the update itself, and the housekeeping around it."""

    def _update_facts(self, st: dict, target: str | None):
        """What autoupdate.decide needs to know about this worker right now (no process scan, no stagger rule yet)."""
        from datetime import datetime
        from .. import autoupdate
        from ..detect import in_packaged_app
        from ..update import attempts, failed_target, install_info, update_failed
        with self.mu:
            running = len(self.running) + len(self._side)
        running += len([k for k in self._side_alive() if k not in self._side])   # a review thread still fetching its checkout
        try:
            claims = sum(1 for c in self.control._active_claims(self.control.root) if c.get("worker") == self.cfg.host)
        except Exception:
            claims = 1                               # cannot tell: not idle
        merging = getattr(self, "_merge_thread", None) is not None and self._merge_thread.is_alive()
        failed = update_failed(self.cfg.home)
        tries = attempts(self.cfg.home)
        return autoupdate.Facts(auto=st["auto"], running=running, claims=claims, merging=merging,
                                paused=self.paused_here, team_paused=self.team_pause is not None,
                                quiet=autoupdate.in_quiet_hours(st["quiet_hours"], datetime.now()),
                                failed=failed, installed=install_info()["commit"], target=target,
                                packaged=in_packaged_app(), stop_apps=st["stop_apps"],
                                failed_target=failed_target(self.cfg.home) if failed else None,
                                tried=autoupdate.tried(tries, target), failures=len(autoupdate.failures(tries, now())))

    def _update_housekeeping(self) -> None:
        """What an update can leave behind, cleared without a person (2026-11-26: one machine carried `update_failed`
        for days although it had been repaired by hand and ran the target commit, and that stale marker would have
        held every automatic update, there and on the other machines):
        - attempts get their result (ok / failed) once no install is running;
        - UPDATE-FAILED goes when the installed commit is the one the failed update was heading for, or the commit
          the source points at now, however it got installed;
        - a PAUSED the automatic update wrote goes when no install is running: it is not a person's pause."""
        from .. import autoupdate, update as upd, updatelock
        home = self.cfg.home
        mine = getattr(self, "_updating", None)
        if mine and not mine.get("phase"):           # this process just handed over to the install script
            return
        if updatelock.read(home) is not None:        # an install is running
            return
        installed = upd.install_info()["commit"]
        for a in upd.settle_attempts(home, installed):
            if a["result"] == "failed":
                self.log(f"the automatic update to {str(a.get('to'))[:7]} failed (this install is at "
                         f"{(installed or 'no commit')[:7]}); that commit is not tried again")
        failed = upd.update_failed(home)
        if failed and installed:
            target = upd.failed_target(home)
            if not autoupdate.same_commit(installed, target):
                spec = str((self.cfg.update or {}).get("source") or "")
                if getattr(self, "_update_targets", None) is None:
                    self._update_targets = autoupdate.TargetCache()
                target, _ = self._update_targets.get(spec, upd.expected_commit, upd.source_ref, time.monotonic())
            if autoupdate.same_commit(installed, target):
                (home / upd.FAILED_MARKER).unlink(missing_ok=True)
                self.log(f"cleared UPDATE-FAILED: this install is at the target commit {installed[:7]} ({failed})")
                self._kick_heartbeat()
        reason = upd.pause_reason(home)
        if reason and reason.startswith(upd.AUTO_PAUSE):
            (home / "PAUSED").unlink(missing_ok=True)
            self.log(f"lifted the pause the automatic update left behind ({reason}); claiming again")
            self._kick_heartbeat()

    def _end_drain(self) -> None:
        """Stop draining (the update is not happening now): the record no longer says so and new work starts again."""
        if getattr(self, "_drain", None) is None:
            return
        self._drain = None
        self._updating = None
        self._kick_heartbeat()

    def _auto_update(self) -> bool:
        """The automatic update (`[update] auto = "idle"` or `"drain"`, see autoupdate.py). True when nothing new may
        start on this tick: the update was handed to the script `work update` uses (which then stops this worker), or
        this worker is draining for it.

        idle: only with nothing to do. drain: behind the target and this machine's turn is enough; the worker then
        records `updating: {phase: draining}` (one machine at a time, by the same transaction as the update itself),
        starts nothing new, and installs once its running work has finished. If work still runs after
        `[update] drain_minutes` it gives up, claims again and tries later."""
        import dataclasses
        from .. import autoupdate, update as upd
        cfg = self.cfg
        for w in cfg.warnings:                       # a bad [update] edit: the old settings stay in use, said once
            if w.startswith("[update]"):
                self._skip_once("*", f"update-settings:{w}", w)
        st, bad = autoupdate.settings(cfg.update)
        if bad:                                      # bad from the start (no earlier settings to keep): off
            self._skip_once("*", f"update-settings:{bad}", f"{'; '.join(bad)}; automatic updates stay off")
        if st["auto"] not in autoupdate.AUTO:
            self._end_drain()
            self._update_state = {"auto": st["auto"], "target": None, "hold": None, "wait": None}
            return False
        mode = st["auto"]
        spec = str((cfg.update or {}).get("source") or "")
        if getattr(self, "_update_targets", None) is None:
            self._update_targets = autoupdate.TargetCache()
        records = None

        def peers():                                 # the worker records, read once per pass
            nonlocal records
            if records is None:
                records = [w for w in self.control.workers() if w]
            return records
        if mode == "drain" or self._update_targets.peek():
            # another worker runs, or resolved, a commit this one has not heard of: look the target up now
            if autoupdate.peer_news(peers(), cfg.host, upd.install_info()["commit"], self._update_targets.peek(),
                                    self._peer_commits):
                self._update_targets.expire()
        target, why = self._update_targets.get(spec, upd.expected_commit, upd.source_ref, time.monotonic())
        if target:
            self._skipped.discard(("*", "update-target"))
        else:
            self._skip_once("*", "update-target", f"idle updates do nothing: {why}")
        facts = self._update_facts(st, target)
        go, code, text = autoupdate.decide(facts)
        rule = lambda records: autoupdate.stagger(cfg.host, target, records, now(), st["settle_minutes"] * 60,
                                                  config.silent_after_seconds(cfg), grace_s=config.silent_grace_seconds(cfg))
        on = lambda: code in ("go", "drain")
        if on() and getattr(self, "_update_gave_up", None) == target:
            go, code, text = False, "no-target", "the install could not be started from this worker (see worker.log)"
        if on():
            facts = dataclasses.replace(facts, turn=rule(peers()))
            go, code, text = autoupdate.decide(facts)
        if on() and not st["stop_apps"]:             # last, because it lists every process on the machine
            facts = dataclasses.replace(facts, apps=tuple(upd.app_servers()))
            go, code, text = autoupdate.decide(facts)
            if code == "apps":
                self._skip_once("*", f"update-apps:{target}", f"idle: the update to {target[:7]} waits for the apps "
                                f"that run `work mcp` to close ({'; '.join(facts.apps)[:300]}); work update does it now, "
                                "and so does [update] stop_apps = true")
        if code == "failed-often":
            self._skip_once("*", f"update-failed-often:{target}", f"no automatic update to {target[:7]}: {text}")
        self._update_state = {"auto": mode, "target": target, "hold": text if code in autoupdate.HOLDS else None,
                              "wait": text if code not in ("go", "current", "off") else None}
        if code == "drain":
            return self._drain_for(target, facts, st, rule, text)
        self._drain_retry_at = 0.0 if go else self._drain_retry_at
        if not go:
            self._end_drain()
            return False
        self._drain = None                           # drained (or never had to): the record below replaces it
        self._updating = {"since": iso(), "to": target, "from": facts.installed}
        try:
            if not self.control.start_update(self._updating, rule):
                self._updating = None                # another worker went first between the look and the write
                return False
            self.log(f"{mode}: updating {facts.installed[:7]} -> {target[:7]}")
            started = upd.start_unattended(cfg, spec, target, say=self.log)
        except Exception:
            self._updating = None
            raise
        if not started:                              # said by start_unattended; not tried again for this commit
            self._updating = None                    # the next heartbeat takes "updating" out of the record
            self._update_gave_up = target
            self._update_state["hold"] = self._update_state["wait"] = \
                "the install could not be started from this worker (see worker.log)"
            return False
        self._idle = f"Updating Workcard to {target[:7]} (update.log)."
        self._kick_heartbeat()
        return True

    def _drain_for(self, target: str, facts, st: dict, rule, text: str) -> bool:
        """Work is running and everything else says update: start, continue or give up the drain. True while
        draining (the tick then starts nothing new)."""
        from .. import autoupdate
        drain = getattr(self, "_drain", None)
        if drain and drain["to"] != target:          # the source moved on while draining: drain for the new commit
            self._end_drain()
            drain = None
        if drain is None:
            wait = getattr(self, "_drain_retry_at", 0.0) - time.monotonic()
            if wait > 0:
                self._update_state["wait"] = (f"the last drain gave up after {st['drain_minutes']:g} min with work still "
                                              f"running; it drains again in {int(wait // 60) + 1} min")
                return False
            updating = {"since": iso(), "to": target, "from": facts.installed, "phase": "draining"}
            if not self.control.start_update(updating, rule):
                return False                         # another worker went first between the look and the write
            self._drain = {"to": target, "since": updating["since"], "mono": time.monotonic()}
            self._updating = updating
            self.log(f"drain: behind {target[:7]} and it is this machine's turn: nothing new starts here; the update "
                     f"installs when the running work has finished ({text[len('draining: '):]}; at most "
                     f"{st['drain_minutes']:g} min)")
            self._kick_heartbeat()
        elif time.monotonic() - drain["mono"] > st["drain_minutes"] * 60:
            self._end_drain()
            self._drain_retry_at = time.monotonic() + autoupdate.DRAIN_RETRY_S
            self.log(f"drain: work is still running after {st['drain_minutes']:g} min ({text[len('draining: '):]}); "
                     f"claiming again, the next drain for {target[:7]} starts in {autoupdate.DRAIN_RETRY_S // 60} min")
            self._update_state["wait"] = f"the last drain gave up after {st['drain_minutes']:g} min with work still running"
            return False
        self._idle = f"Draining for the update to {target[:7]} ({text[len('draining: '):]}); nothing new starts."
        return True

    def _update_events(self) -> list[tuple]:
        """The `owner` notices about updates this worker has not offered yet: another worker that did not come back
        from its update (it cannot say so itself), and this machine having stopped updating itself after three
        failed tries in 24 hours."""
        from .. import autoupdate, update as upd
        events = autoupdate.down_events([w for w in self.control.workers() if w], now(), self.cfg.host)
        held = autoupdate.held_event(self.cfg.host, upd.attempts(self.cfg.home), now())
        if held:
            events.append(held)
        return [e for e in events if e[1] not in self._update_notices]

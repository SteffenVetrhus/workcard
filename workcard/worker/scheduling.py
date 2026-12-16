"""Choosing what this machine starts next: ready cards, flow limits, slots and pools, matching a card to a vendor, and everything a card can be waiting for.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import fnmatch
import threading

from .. import approval, config, flow, forecast, limits, mandate, mergeq, state
from ..queue import Issue
from ..resources import has_caps
from ..runners import get_runner
from ..taskspec import CardError, TaskCard, parse_card
from ..util import (scopes_overlap)
from .common import Running, new_run_id


class SchedulingMixin:
    """Choosing what this machine starts next: ready cards, flow limits, slots and pools, matching a card to a vendor, and everything a card can be waiting for."""

    def _start_ready(self, ready: list, spend: tuple[dict, dict], indexes: dict[str, dict]) -> int:
        started = 0
        for issue in ready:
            try:
                if self._try_start(issue, spend, indexes.get(issue.repo)):
                    started += 1
            except Exception as e:
                self.log(f"cannot start {issue.key}: {e}")
        return started

    def _flow_begin(self, issues: list) -> None:
        """This pass's view of the open jobs (`[flow] max_open_jobs`), and the cards of open jobs that could start now:
        a new card that touches the same files lets them go first (flow.Snapshot.goes_first)."""
        cards = {}
        for i in issues:
            try:
                cards[i.key] = parse_card(i.body)
            except CardError:
                cards[i.key] = None
        snap = flow.Snapshot(self.cfg, self.control.tasks(), cards, {i.key for i in issues if i.closed})
        self._flow_fixes = []
        for i in issues:
            card = cards[i.key]
            if i.closed or i.state != "ready" or card is None or i.key in self.running or not snap.job(i.key):
                continue
            if self._could_start(i, card):           # one that waits for something else must not hold others back
                self._flow_fixes.append((i.key, card.repo or i.repo, self._clash_facts(card)))
        self._flow = snap

    def _clash_facts(self, card: TaskCard) -> dict:
        shared = {g for g, v in (self.cfg.groups or {}).items() if (v or {}).get("shared")}
        return {"kind": card.type, "scope": self.claim_scope(card), "exclusive": list(card.exclusive),
                "parallel_safe": card.parallel_safe, "groups": [g for g in card.groups if g not in shared]}

    def _could_start(self, issue: Issue, card: TaskCard) -> bool:
        """Nothing but a free machine stands between this ready card and a run."""
        rec = self.control.task(issue.key)
        if rec["state"] not in state.CLAIMABLE or not card.claimable or forecast.frozen(self.cfg, card) \
                or not approval.is_approved(self.control, issue) or state.repeat_stop(rec, approval.digest(issue)) \
                or self._waiting_for(issue, card):
            return False
        ms = getattr(self, "_eff_ms", {}).get(issue.key) or card.milestone
        entry = getattr(self, "_mandates", {}).get(ms) if ms else None
        return not (entry and mandate.block_reason(*entry, issue.key, state.attempts(rec), rec.get("tooling_streak") or 0))

    def _idle_reason(self, started: int, why: dict) -> str:
        with self.mu:
            busy = len(self.running)
        if not self.adapters and not any(r for r in why.values()):
            tried = "; ".join(f"{v}: {m}" for v, m in self.unavailable.items())
            return "No agent is usable on this machine" + (f" ({tried})." if tried else ".")
        if busy and not why and not started:
            return f"Running {busy} task(s); nothing else is ready."
        if why:
            first = next(iter(why.values()))
            hold = next((r for r in why.values() if str(r).startswith(mergeq.HOLD_TEXT)), None)
            if hold:                             # say the one cause plainly, not whichever card happened to be first
                return f"{hold}. {len(why)} ready task(s) not started."
            wip = next((m.group(0) for r in why.values() if (m := flow.WIP_RE.search(str(r)))), None)
            if wip:
                return f"{wip}. {len(why)} ready task(s) not started."
            return f"{len(why)} ready task(s) not started. First: {first}"
        return "" if busy or started else "Nothing is ready to start."

    def _skip_once(self, key: str, tag: str, msg: str) -> None:
        if (key, tag) not in self._skipped:
            self._skipped.add((key, tag))
            self.log(f"skip {key}: {msg}")

    def _blocked(self, key: str, reason: str) -> bool:
        """Remember why a ready card did not start this pass (published in the heartbeat)."""
        getattr(self, "_why_now", {})[key] = reason
        return False

    def _block_invalid(self, issue: Issue, error: str) -> None:
        """A ready card that no worker can ever run (a placeholder in a check, bad YAML) must not sit in fm:ready
        looking like work that is about to happen: it goes to blocked, with the error on the issue, once."""
        key = issue.key
        if self.control.task(key).get("state") != "ready":
            return

        def mutate(root):
            rec = state.read(root, key)
            if rec["state"] != "ready":
                return False
            rec["state"] = "blocked"
            rec["blocked_reason"] = f"invalid card: {error[:400]} (fix the card text, then work approve and work retry)"
            state.write(root, rec, "invalid card")
            return True
        try:
            if not self.control.transact(mutate, f"block invalid {key}"):
                return
            self.queue.set_state(issue.repo, issue.number, "blocked")
            self._comment(issue.repo, issue.number,
                          f"Workcard: this card cannot run as written: {error}\n\nFix the card text, then `work approve` "
                          f"(the text changed) and `work retry {key}`.")
            self.log(f"{key}: invalid card -> blocked")
        except Exception as e:
            self.log(f"{key}: could not mark the invalid card blocked: {e}")

    UNLISTED_MAX = 20                             # single reads per pass for approved cards the listing lacks

    def _unlisted_approved(self, repo: str, issues: list) -> list:
        """Approved cards (control repo `approved/`) the board listing does not have, read one by one. A read also adds
        the row to the cached listing, so this costs nothing once the listing has them. An issue that cannot be read is
        not asked for again by this process.
        Issue 123 (2026-12-02): two machines' listings lacked three cards filed and approved an hour before, while a
        third machine's had them; the incremental listing had stopped picking up changes there."""
        folder = self.control.root / "approved" / repo.replace("/", "__")
        if not folder.is_dir():
            return []
        listed = {i.number for i in issues}
        gone = self.__dict__.setdefault("_unlisted_gone", set())
        missing = sorted((int(f.stem) for f in folder.glob("*.json") if f.stem.isdigit()), reverse=True)
        missing = [n for n in missing if n not in listed and f"{repo}#{n}" not in gone][:self.UNLISTED_MAX]
        found = []
        for n in missing:
            try:
                found.append(self.queue.get(repo, n))
            except Exception:
                gone.add(f"{repo}#{n}")
        if found:
            self.log(f"the {repo} listing lacked approved card(s) {', '.join('#' + str(i.number) for i in found)}; "
                     "read them directly")
        return found

    def _fresh_if_listing_stale(self, issue: Issue) -> Issue | None:
        """The live issue when the listed text fails its approval only because the listing is stale: read the one issue
        fresh (which also refreshes the cached listing row) and return it when its text differs, is approved and it is
        still in the same state. None means the refusal stands.
        Issue 123 (2026-12-02): GitHub's incremental listing kept the pre-edit body of 13 re-approved cards for over an
        hour; workers refused them as "edited since approval" and two machines sat idle."""
        try:
            fresh = self.queue.get(issue.repo, issue.number)
        except Exception as e:
            self.log(f"{issue.key}: could not reread the card to check its approval: {e}")
            return None
        if (fresh.title, fresh.body) == (issue.title, issue.body) or fresh.closed or fresh.state != issue.state:
            return None
        if not approval.is_approved(self.control, fresh):
            return None
        self.log(f"{issue.key}: the board listing had an older text of this card; the live text is approved")
        return fresh

    def _try_start(self, issue: Issue, spend: tuple[dict, dict], index: dict | None = None) -> bool:
        if issue.key in self.running:
            return False
        try:
            card = parse_card(issue.body)
        except CardError as e:
            self._skip_once(issue.key, "card:" + issue.body[-64:], f"invalid card ({e})")
            self._block_invalid(issue, str(e))
            return self._blocked(issue.key, f"Invalid card: {e}")
        if not card.claimable:
            self._skip_once(issue.key, "size", f"size {card.size} must be decomposed (`work plan`)")
            return self._blocked(issue.key, f"Size {card.size} must be decomposed first (`work plan`).")
        held = self._red_hold(issue, card, index)
        if held:                                  # `[merge] on_red = "fix_first"`: nothing else starts in this repo
            self._skip_once(issue.key, "red-hold:" + held, f"main is red ({held}); fix first")
            return self._blocked(issue.key, f"{mergeq.HOLD_TEXT} ({held}); fix first (`[merge] on_red`)")
        if forecast.frozen(self.cfg, card):
            self._skip_once(issue.key, "freeze", f"milestone {card.milestone} is frozen (only P0 or hotfix cards run)")
            return self._blocked(issue.key, f"Milestone {card.milestone} is frozen (only P0 or hotfix cards run).")
        if not approval.is_approved(self.control, issue):
            fresh = self._fresh_if_listing_stale(issue)
            if fresh is not None:                 # issue 123: the listing kept a pre-edit body; judge the live text
                return self._try_start(fresh, spend, index)
            self._skip_once(issue.key, "approval:" + approval.digest(issue),
                            "not approved, or edited since approval (run `work approve`)")
            return self._blocked(issue.key, "Not approved, or edited since approval (`work approve`).")
        stop = state.repeat_stop(self.control.task(issue.key), approval.digest(issue))
        if stop:                                  # however it came back to ready, it would block the same way
            self._skip_once(issue.key, "repeat:" + approval.digest(issue), stop)
            return self._blocked(issue.key, stop[0].upper() + stop[1:] + ".")
        snap = getattr(self, "_flow", None)
        if snap is not None:                       # `[flow] max_open_jobs`; the claim decides again on the latest state
            wip = snap.blocked(issue.key, card)
            if wip:
                self._skip_once(issue.key, "wip:" + wip, wip)
                return self._blocked(issue.key, wip[0].upper() + wip[1:] + ".")
            first = snap.goes_first(issue.key, card, self._clash_facts(card), self._flow_fixes)
            if first:
                self._skip_once(issue.key, "fix-first:" + first, f"{first} of an open job goes first on the same files")
                return self._blocked(issue.key, f"Waiting: {first} of an open job goes first on the same files or group.")
        self._match_reason = ""
        allowed = None
        ms = getattr(self, "_eff_ms", {}).get(issue.key) or card.milestone
        entry = getattr(self, "_mandates", {}).get(ms) if ms else None
        if entry:
            m, st = entry
            trec = self.control.task(issue.key)
            reason = mandate.block_reason(m, st, issue.key, state.attempts(trec), trec.get("tooling_streak") or 0)
            if reason:
                self._skip_once(issue.key, f"mandate:{self.control.task(issue.key)['generation']}", reason)
                return self._blocked(issue.key, reason)
            allowed = m["policy"].get("vendors")
        from ..pins import apply as pinned       # `work pin`: a host pin in the task record, outside the approved text
        choice = self.match(pinned(card, self.control.task(issue.key)), *spend, allowed=allowed)
        if not choice:
            return self._blocked(issue.key, self._match_reason or "No agent or slot on this machine can take it.")
        vendor, slot = choice
        waiting = self._waiting_for(issue, card)
        if waiting:
            return self._blocked(issue.key, waiting)
        if self._conflicts(issue, card):
            return self._blocked(issue.key, "Another running task in this repo touches the same files or is not parallel-safe.")
        if self.control.active_claim(issue.key):
            return False
        rec_state = self.control.task(issue.key)["state"]
        if rec_state not in state.CLAIMABLE:             # a label can lag the control repo: it decides
            # 2026-11-28: this said "use work retry" for every state, and `work retry` refuses all of them but blocked
            todo = (f"`work retry {issue.key}` sends it back to ready" if rec_state == "blocked" else
                    f"nothing to retry: the label is set back on the next pass, and `work why {issue.key}` says what it waits for")
            self._skip_once(issue.key, "state:" + str(rec_state),
                            f"labelled ready but the control repo says {rec_state} ({todo})")
            return self._blocked(issue.key, f"Labelled ready but the control repo says {rec_state} ({todo}).")
        run_id = new_run_id(self.cfg.host)
        generation = self.control.claim(
            issue.key, run_id, vendor, scope=self.claim_scope(card), exclusive=card.exclusive,
            parallel_safe=card.parallel_safe, kind=card.type, groups=card.groups,
            shared_groups=tuple(g for g, v in (self.cfg.groups or {}).items() if (v or {}).get("shared")),
            corrects=f"{issue.repo}#{card.corrects}" if card.corrects else None, code_repo=card.repo or issue.repo,
            fixes=f"{issue.repo}#{card.fixes}" if card.fixes else None,
            integrates=[f"{issue.repo}#{n}" for n in card.integrates],
            reserves=card.reserves, budgets=self.cfg.budgets, builds_on=[k for k, _ in self._early_deps(issue, card)],
            **({"wip_exempt": snap.exempt(card), "serves": snap.serves(issue.key)} if snap is not None else {}))
        if not generation:
            refusal = getattr(self.control, "last_refusal", "")
            if refusal and refusal != "already claimed":
                self._skip_once(issue.key, "refused:" + refusal, f"waiting: {refusal}")
                return self._blocked(issue.key, f"Waiting: {refusal}.")
            return False
        r = Running(issue.key, run_id, vendor, slot, issue.repo, self.claim_scope(card), card.parallel_safe)
        r.adapter = self.adapters.get(vendor)
        r.generation = generation
        r.thread = threading.Thread(target=self._run_task, args=(issue, card, r), daemon=True)
        with self.mu:
            self.running[issue.key] = r
        self._kick_heartbeat()                       # work held: the next beat is now, at the active rhythm
        self.log(f"claimed {issue.key} generation {generation} -> {vendor} ({slot} slot) run {run_id}")
        r.thread.start()
        return True

    def _red_hold(self, issue: Issue, card: TaskCard, index: dict | None = None) -> str | None:
        """The Main red card this ready card must wait for (mergeq.red_hold), or None: no hold on its code repo, or
        the card is that card, a correction or merge fix whose `fixes` / `corrects` / `integrates` chain leads to it,
        or a `hotfix: true` card."""
        held = mergeq.red_hold(self.cfg, self.control, card.repo or issue.repo)
        if not held:
            return None

        def parents(key: str) -> list[str]:
            repo, _, n = key.rpartition("#")
            if key == issue.key:
                c = card
            else:
                try:
                    other = index.get(int(n)) if index and repo == issue.repo else None
                    c = parse_card((other or self.queue.get(repo, int(n))).body)
                except Exception:
                    c = None
            return mergeq.card_parents(c, repo)
        return None if mergeq.serves_hold(held, issue.key, parents, hotfix=bool(card.hotfix)) else held

    def _slot_for(self, vendor: str) -> str:
        """The slot pool a vendor's run takes. Cloud sessions run elsewhere: they use the `cloud` slot, not this
        machine's agent slots. `[adapters.<name>] slot = "api"` gives a vendor its own pool (config.adapter_pool;
        2026-11-27, #102: claude-api cards waited behind codex and claude builds for the two agent slots)."""
        return config.adapter_pool((self.cfg.adapters or {}).get(vendor),
                                   bool(getattr(self.adapters.get(vendor), "remote", False)))

    def _pools(self) -> dict[str, list[str]]:
        """{pool: [vendors]} for the vendors this machine has: what the heartbeat publishes as `pools`."""
        out: dict[str, list[str]] = {}
        for v in self.adapters:
            out.setdefault(self._slot_for(v), []).append(v)
        return out

    def _busy_reason(self, vendors: list[str]) -> str:
        """Why none of these vendors has a free slot, pool by pool. "All agent slots on this machine are busy." for the
        plain case; a vendor's own pool is named, and a pool this machine sets no size for says how to give it one."""
        parts = []
        for pool in dict.fromkeys(self._slot_for(v) for v in vendors):
            names = ", ".join(v for v in vendors if self._slot_for(v) == pool)
            total = int((self.cfg.slots or {}).get(pool, 0) or 0)
            if pool in (config.AGENT_POOL, config.CLOUD_POOL):
                parts.append(f"All {pool} slots on this machine are busy.")
            elif total <= 0:
                parts.append(f"{names} run(s) in the `{pool}` slot pool, and this machine has no {pool} slots "
                             f"(set [slots] {pool} = N in worker.toml to run them here).")
            else:
                parts.append(f"All {pool} slots on this machine are busy ({names}).")
        return " ".join(parts) or "All agent slots on this machine are busy."

    def _has_cloud(self) -> bool:
        return any(getattr(a, "remote", False) for a in self.adapters.values())

    def _room_for(self, vendor: str) -> str:
        """Why this machine's load keeps this vendor from starting, or ""."""
        room = getattr(self, "_no_room", None) or {}
        return room.get("cloud" if getattr(self.adapters.get(vendor), "remote", False) else "local", "")

    def _slot_users_locked(self) -> list[dict]:
        """Everything that holds a slot on this machine now (call with self.mu held): builds and jobs, and the
        lead reviews, role reviews and triage that run on after a build was submitted (its claim is gone by then,
        so counting claims showed 0 / 2 while both slots were busy reviewing), plus reviews the reconciler runs."""
        out = [{"key": r.key, "kind": "job" if r.vendor.startswith("job:") else r.activity,
                "slot": "review" if r.review_slot else r.slot, "vendor": r.vendor} for r in self.running.values()]
        return out + [dict(u) for u in self._side.values()]

    def _slot_free(self, slot: str) -> bool:
        with self.mu:
            used = sum(1 for u in self._slot_users_locked() if u["slot"] == slot)
        return used < int(self.cfg.slots.get(slot, 0))

    def match(self, card: TaskCard, spend: dict, month_usd: dict | None = None,
              allowed: list | None = None) -> tuple[str, str] | None:
        """Pick (vendor-or-runner, slot) for this card on this machine, or None.
        spend = tokens today per vendor; month_usd = dollars this month per vendor (all machines)."""
        _, missing_cmds = self.resolve_checks(card)
        pinned = [h.lower() for h in card.requires.host]
        if pinned and not any(fnmatch.fnmatch(self.cfg.host.lower(), h) for h in pinned):
            self._match_reason = f"Pinned to {', '.join(card.requires.host)} (requires.host); this is {self.cfg.host}."
            return None
        if missing_cmds:
            self._match_reason = (f"No command for {self.platform} in: {', '.join(missing_cmds)} "
                                  f"(add `os.{self.platform}` / `os.posix`, or a `[defaults] targets` entry).")
            return None
        suspected = self._suspect_reason(card)       # its checks fail here where other hosts pass (suspect.py, #68)
        if suspected:
            self._match_reason = suspected
            return None
        if card.type == "job":
            busy = (getattr(self, "_no_room", None) or {}).get("local")
            if busy:
                self._match_reason = f"This machine is too busy to start local work: {busy}."
                return None
            try:
                runner = get_runner(card.job.runner)
            except KeyError:
                self._match_reason = f"Unknown job runner {card.job.runner!r}."
                return None
            needed = card.requires.caps + ([runner.name] if runner.name in ("blender", "unity") else [])
            slot = runner.slot(card)
            missing = [c for c in needed if not has_caps(self.caps, [c])]
            if missing:
                self._match_reason = f"This machine lacks: {', '.join(missing)}."
            elif not self._slot_free(slot):
                self._match_reason = f"All {slot} slots on this machine are busy."
            if has_caps(self.caps, needed) and self._slot_free(slot):
                return f"job:{runner.name}", slot
            return None
        want = card.requires.agent
        if want == "human":
            self._match_reason = "Needs a human (agent: human); no worker will take it."
            return None
        missing = [c for c in card.requires.caps if not has_caps(self.caps, [c])]
        if missing:
            self._match_reason = f"This machine lacks: {', '.join(missing)}."
            return None
        month_usd = month_usd or {}
        subs, no_sub = self.cfg.substitutes(card, self.implied_caps(card)) if want != "any" else ([], "")

        def fits(v: str, a) -> bool:          # the card's agent, its family, or a team.toml [routing] substitute
            fam = getattr(a, "family", v)
            return want in ("any", v, fam) or v in subs or fam in subs
        held = self._limits()                      # over its usage limit: out for every machine until it lifts
        fitting = [v for v, a in self.adapters.items() if fits(v, a) and (allowed is None or v in allowed)]
        candidates = [v for v in fitting if v not in held]
        if fitting and not candidates:             # the card's only vendor(s) here: it waits, it is not rerouted
            self._match_reason = ("; ".join(limits.line(held[v]) for v in fitting)
                                  + (f" (the card needs agent {want})." if want != "any" else "."))
            return None
        picked = self._pick_vendor(card, spend, month_usd, allowed, candidates, fits)
        if picked:
            return picked
        if subs:      # a substitute only adds options: when none is usable the card gets exactly what it had without one
            reason = self._match_reason
            native = lambda v, a: want in ("any", v, getattr(a, "family", v))  # noqa: E731
            picked = self._pick_vendor(card, spend, month_usd, allowed,
                                       [v for v in candidates if native(v, self.adapters[v])], native)
            if picked:
                return picked
            self._match_reason = self._match_reason or reason
        idle = [v for v, a in self.adapters.items() if not fits(v, a) and (allowed is None or v in allowed)
                and v not in held and not self._room_for(v) and self._slot_free(self._slot_for(v)) and self._vendor_may_run(v, card, want)]
        if idle:      # say plainly that an idle vendor here was kept off by the card's agent, and how to change that
            why = no_sub or f"not in [routing.substitute] {want}"   # one line: Python 3.11 refuses line breaks in {…}
            self._match_reason = (f"{', '.join(idle)} idle on {self.cfg.host}: card needs agent {want} ({why}). "
                                  + (self._match_reason or ""))
        return None

    def _waiting_for(self, issue: Issue, card: TaskCard) -> str:
        """Why the card cannot be released yet, or "". `depends_on`, `base_from` and `corrects` need
        accepted or merged work (jobs and planned parents: done); `after` and `build_on` are released
        by a verified commit. A closed or cancelled issue never counts."""
        accepted = [n for n in card.dependencies if not state.satisfied(self.control.task(f"{issue.repo}#{n}"), self.control.task)]
        if accepted:
            return "Waiting for " + ", ".join(f"#{n}" for n in accepted) + " to be accepted or merged."
        landing = self._waiting_to_land(issue, card)
        if landing:
            return landing
        unpinned = [n for n in card.pinned_dependencies if state.pin(self.control.task(f"{issue.repo}#{n}"), self.control.task) is None]
        if unpinned:
            return "Waiting for " + ", ".join(f"#{n}" for n in unpinned) + " to produce a verified commit."
        return ""

    def _waiting_to_land(self, issue: Issue, card: TaskCard) -> str:
        """With the merge queue on, an accepted dependency has not reached the base branch yet. A card that starts
        from the branch head then starts on that head plus the dependency's accepted commit (`_build_on_accepted`;
        2026-11-26: it waited for the merge, and 14 of 17 ready cards sat in `depends_on` chains with slots free). It
        still waits for the landing when `[merge] start_on_accepted = false`, when the dependency's own merge failed
        (its fix task brings it in), or when an earlier run found that the dependency does not merge cleanly onto the
        base (`land_first` on the record). A card that starts from an exact commit (`base`, `build_on`, `fixes`,
        `base_from`, `corrects`) gets what it named; the branch head has no bearing on it."""
        if not self._starts_from_head(card):
            return ""
        early = {k for k, _ in self._early_deps(issue, card)}
        pending = []
        for n in card.depends_on:
            key = f"{issue.repo}#{n}"
            rec = self.control.task(key)
            if not state.landed(rec, self.control.task) and key not in early:
                fail = (rec.get("merge_failure") or {}).get("detail")
                pending.append(f"#{n}" + (f" (merge failed: {fail})" if fail else ""))
        if not pending:
            return ""
        base = self.cfg.repo(card.repo or issue.repo).base
        return f"Waiting for {', '.join(pending)} to land on {base} (accepted; the merge queue has not merged it yet)."

    def _starts_from_head(self, card: TaskCard) -> bool:
        """A card whose base is the head of the base branch, under a merge queue: the only kind that has to care
        whether an accepted dependency has landed."""
        return bool(mergeq.enabled(self.cfg)) and not card.base and card.start_from is None \
            and card.base_from is None and card.corrects is None

    def _early_deps(self, issue: Issue, card: TaskCard) -> list[tuple[str, dict]]:
        """[(dependency key, state.accepted_pin)] for the `depends_on` cards this card would be built on before they
        land: accepted, not merged, their own merge not failed. [] when the card does not start from the branch head,
        the setting is off, or the card was told to wait for the landing (`land_first`)."""
        if not card.depends_on or not self._starts_from_head(card) or not mergeq.start_on_accepted(self.cfg):
            return []
        if self.control.task(issue.key).get("land_first"):
            return []
        out = []
        for n in card.depends_on:
            key = f"{issue.repo}#{n}"
            rec = self.control.task(key)
            if state.landed(rec, self.control.task):
                continue
            pin = state.accepted_pin(rec, self.control.task)
            if pin:
                out.append((key, pin))
        return out

    def _deps_done(self, issue: Issue, card: TaskCard, index: dict | None = None) -> bool:
        return not self._waiting_for(issue, card)

    def _pins(self, issue: Issue, card: TaskCard) -> dict:
        """The upstream commits this run builds on, read once so the base and the record agree."""
        pins = {}
        for n in card.pinned_dependencies:
            key = f"{issue.repo}#{n}"
            p = state.pin(self.control.task(key), self.control.task)
            if p is None:
                raise ValueError(f"{key} has no verified commit to build on (it changed since this card was released)")
            pins[key] = p
        return pins

    def _conflicts(self, issue: Issue, card: TaskCard) -> bool:
        with self.mu:
            # every agent run, whatever its pool (agent, cloud, or a vendor's own such as `api`): two runs in
            # different pools must still never edit overlapping paths. Jobs are matched on their own slots.
            same_repo = [r for r in self.running.values() if r.repo == issue.repo and not r.vendor.startswith("job:")]
        if card.type == "job":
            return False
        for r in same_repo:
            if not card.parallel_safe or not r.parallel_safe or scopes_overlap(self.claim_scope(card), r.scope):
                return True
        return False

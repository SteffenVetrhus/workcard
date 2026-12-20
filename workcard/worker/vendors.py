"""Agent vendors on this machine: building adapters, usage limits, whose identity a run acts under, the environment a vendor gets, choosing a vendor for a card, and holding back one that cannot work here.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from .. import names
from .. import limits, money
from .. import taskgraph, vendorhold
from ..adapters import get_adapter
from ..adapters.base import redact, secret_names, source_names
from ..ledger import Ledger
from ..queue import Issue
from ..resources import has_caps
from ..taskspec import TaskCard
from ..util import (RUN_MARK_ENV, read_json, run_mark)
from .common import Running, SESSION_EXIT


class VendorsMixin:
    """Agent vendors on this machine: building adapters, usage limits, whose identity a run acts under, the environment a vendor gets, choosing a vendor for a card, and holding back one that cannot work here."""

    def _adapter_settings(self) -> dict:
        """What each vendor's adapter is built from: a change to any of these rebuilds that vendor."""
        cfg = self.cfg
        return {v: repr((cfg.adapters or {}).get(v)) for v in cfg.vendors}

    def _build_adapters(self) -> None:
        """Build the vendor CLIs from `vendors` and the [adapters] settings (team.toml and worker.toml)."""
        self._install_adapters(*self._make_adapters())

    def _make_adapters(self) -> tuple[dict, dict, set]:
        cfg, adapters, unavailable = self.cfg, {}, {}
        secret_sources = source_names(cfg.adapters)      # env_from sources, and what api_key_env, token_env and
        if (cfg.notify or {}).get("discord_webhook_env"):   # github_token_env name (the worker reads those itself)
            secret_sources.add(cfg.notify["discord_webhook_env"])       # the webhook URL is a secret too
        for v in cfg.vendors:
            a = get_adapter(v, cfg.adapters.get(v))
            a.strip_names = secret_sources - set(a.env_from.values())   # no adapter sees another's key
            if a.available():
                adapters[v] = a
                continue
            if a.missing_env():
                unavailable[v] = f"env var(s) {', '.join(a.missing_env())} not set"
            elif a.kind == "managed":
                unavailable[v] = 'the anthropic package is not installed (pip install "workcard[managed]")'
            else:
                unavailable[v] = f"command {a.command!r} not on PATH"
            self._log(f"[{cfg.host}] vendor {v!r} not available ({unavailable[v]})")
        return adapters, unavailable, secret_names(cfg.adapters) | {n.upper() for n in secret_sources}

    def _install_adapters(self, adapters: dict, unavailable: dict, names: set, keep: dict | None = None) -> None:
        keep = keep or {}
        built = self._adapter_settings()
        for v in keep:                           # still on the old settings: rebuilt once its runs have finished
            built[v] = (getattr(self, "_adapters_built", None) or {}).get(v)
        self.secret_names = names
        self.adapters = {**adapters, **keep}
        self.unavailable = {v: why for v, why in unavailable.items() if v not in keep}
        self._adapters_built = built

    def _sync_adapters(self) -> None:
        """`vendors` and [adapters.*] changes (team.toml or worker.toml) reach this worker on the next tick. A vendor
        with a run in progress keeps its adapter until that run is over (then the next tick rebuilds it), and the run
        keeps the object it started with either way (Running.adapter); a vendor taken out of `vendors` takes no new
        work at once."""
        want = self._adapter_settings()
        old = dict(getattr(self, "_adapters_built", None) or {})
        if want == old:
            self._adapters_deferred = None
            return
        busy = {r.vendor for r in list(self.running.values())}
        deferred = getattr(self, "_adapters_deferred", None)
        if deferred and deferred[0] == want and deferred[1] <= busy:
            return                              # only vendors still busy differ: already logged, nothing to rebuild
        try:
            adapters, unavailable, names = self._make_adapters()
        except Exception as e:                  # a bad edit must not stop the worker; the old settings stay in use
            self._adapters_built = want
            self.log(f"ignoring the new adapter settings: {type(e).__name__}: {e}")
            return
        keep = {v: self.adapters[v] for v in want if v in busy and v in self.adapters and v in old and old[v] != want[v]}
        before = set(self.adapters)
        self._install_adapters(adapters, unavailable, names, keep)
        self._adapters_deferred = (want, frozenset(keep)) if keep else None
        added, removed = sorted(set(self.adapters) - before), sorted(before - set(self.adapters))
        changed = sorted(v for v in want if v in old and old[v] != want[v] and v not in keep and v in self.adapters)
        bits = [f"{label} {', '.join(vs)}" for label, vs in (("added", added), ("removed", removed), ("rebuilt", changed))
                if vs]
        if keep:
            bits.append(f"{', '.join(sorted(keep))} once their running runs finish")
        self.log("adapter settings changed; new runs use them" + (f" ({'; '.join(bits)})" if bits else ""))

    def _adapter_of(self, r: "Running"):
        """The adapter a run started with (it outlives a settings change or the vendor's removal)."""
        return r.adapter if r.adapter is not None else self.adapters.get(r.vendor)

    def _run_setup(self, r: "Running", led) -> dict:
        """{"model", "effort"} a run's result records: the model the vendor reported (else the one its config names) and
        the effort it ran at. `work stats` calibrates budgets on each vendor's latest setup only, since a new model or
        effort spends tokens differently."""
        adapter = self._adapter_of(r)
        try:
            effort = adapter.effort_level() if adapter is not None else None
        except Exception:
            effort = None
        return {"model": led.state().get("model") or taskgraph.configured_model(self.cfg, r.vendor), "effort": effort}

    # -- a vendor over its usage limit (limits.py) ---------------------------------------------
    def _limits(self) -> dict:
        """{vendor: record} for the usage limits that hold now, from the control repo (every machine reads the same)."""
        try:
            return limits.active(self.control.root)
        except Exception:
            return {}

    def _unavailable_now(self) -> dict:
        """What the heartbeat publishes as `unavailable`: vendors this machine cannot start (a missing command or key)
        and vendors it has that are over their usage limit."""
        mine = set(self.adapters) | set(self.cfg.vendors or [])
        held = {v: vendorhold.describe(v, h) for v, h in self._holds(fresh=True).items() if v in mine}
        return {**self.unavailable, **held, **{v: limits.describe(r) for v, r in self._limits().items() if v in mine}}

    def _limit_hit(self, run_dir: Path, vendor: str, exit_code: int | None = None) -> dict | None:
        """Whether the session that just ended in `run_dir` was refused for the vendor's usage limit. A hit is recorded
        for every machine (`limits/<vendor>.json`) and returned as that record; None otherwise. Never raises."""
        try:
            log = Path(run_dir) / "agent.log"
            with open(log, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - limits.TAIL_CHARS))
                text = f.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        if exit_code is None:
            try:
                exit_code = int((Path(run_dir) / SESSION_EXIT).read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                exit_code = None
        try:
            hit = limits.detect(text, exit_code, vendor, default_minutes=limits.default_wait(self.cfg))
        except Exception as e:
            self.log(f"could not read {vendor}'s output for a usage limit: {type(e).__name__}: {e}")
            return None
        if not hit:
            return None
        rec = limits.record(vendor, hit["until"], self.redact(hit["message"]), self.cfg.host)
        try:
            rec = self.control.record_limit(vendor, hit["until"], self.redact(hit["message"])) or rec
        except Exception as e:                   # this machine still routes around it for this pass; the next hit retries
            self.log(f"could not record the usage limit of {vendor}: {e}")
        self.log(f"{limits.line(rec)} ({rec.get('message', '')[:160]}); routing around it "
                 f"(`work limits clear {vendor}` once it is back)")
        self._kick_heartbeat()
        return rec

    def _acting(self, vendor: str, fallback_key: str) -> tuple[str | None, str]:
        """(vendor to run, note) for a lead or the automatic director: `vendor` itself with no note, or, while it is
        over its usage limit, the first usable entry of `[studio] <fallback_key>` with the note "<vendor> is over its
        usage limit". (None, why) when it is limited and no fallback can run here."""
        held = self._limits()
        if vendor not in held:
            return vendor, ""
        why = f"{vendor} is over its usage limit"
        for v in limits.fallbacks(self.cfg, fallback_key):
            if v != vendor and v not in held and self._review_usable(v):
                return v, why
        # 2026-11-26: codex was lead of every team and the director, `lead_fallback` and `director_fallback` were
        # both ["claude"], and with both over their limit every lead review, triage and director turn was held while
        # a third local agent sat idle. The next usable local vendor of a family that is not out stands in. Never a
        # cloud adapter and never one billed per use (`claude-api`): those cost money, so only a fallback names them.
        out = {self._family(v) for v in (vendor, *held)}
        for v in sorted(self.adapters):
            if (v not in held and self._family(v) not in out and not getattr(self.adapters[v], "remote", False)
                    and money.billing(self.cfg, v) != money.API and self._review_usable(v)):
                return v, f"{why} and no `[studio] {fallback_key}` vendor can run here"
        # What remains is a hold with an end: the limit's own `until` (a record past it is ignored, limits.live).
        return None, (f"{limits.line(held[vendor])} and no other vendor can stand in on this machine; it is sent again "
                      f"by itself once the limit lifts (or after `work limits clear {vendor}`)")

    def _acting_lead(self, team) -> tuple[str | None, str]:
        return self._acting(team.lead, "lead_fallback")

    # -- secrets ------------------------------------------------------------------------------
    def scrubbed_env(self, r: "Running | None" = None, tested_sha: str | None = None) -> dict:
        """Environment for acceptance commands and jobs: they run code the agent may have
        written, so no API keys or GitHub tokens. With a run, its processes carry the run's mark (see _leftovers)
        and the card's context (names.CARD_ENV: WORKCARD_CARD, WORKCARD_BRANCH, ...), set after the scrubbing so that
        nothing on the machine stands in for it. `tested_sha` is the commit a check runs on, once there is one."""
        env = {k: v for k, v in os.environ.items() if k.upper() not in self.secret_names}
        env = names.card_env(env, {**(getattr(r, "card_env", None) or {}), "TESTED_SHA": tested_sha})
        if r is not None:
            env.update(names.both(RUN_MARK_ENV, run_mark(self.cfg.home, r.run_id)))
        env.update(self._tool_env(env))                # issue 108: a check finds Blender through BLENDER, wherever it is
        return env

    def _tool_env(self, env: dict | None = None) -> dict:
        """{"BLENDER": path} from the tool table (detect.tool_env), for checks, jobs and the builder's own session: the
        builder runs the same repository scripts as the checks. Never raises."""
        try:
            from .. import detect
            return detect.tool_env(detect.tools(self.cfg), env)
        except Exception:
            return {}

    def redact(self, text: str) -> str:
        return redact(text, self.secret_names)

    def _pick_vendor(self, card: TaskCard, spend: dict, month_usd: dict, allowed: list | None, candidates: list,
                     fits) -> tuple[str, str] | None:
        """The vendor half of `match`: the first candidate that may run, has room, a slot and is under its caps."""
        want = card.requires.agent
        excluded = [v for v in candidates if not self._vendor_may_run(v, card, want)]
        if candidates and len(excluded) == len(candidates):
            self._match_reason = self._match_reason or f"No vendor here may run it: {'; '.join(self._vendor_why.get(v, v) for v in excluded)}."
            return None
        candidates = [v for v in candidates if v not in excluded]
        roomy = [v for v in candidates if not self._room_for(v)]
        if candidates and not roomy:
            self._match_reason = f"This machine is too busy to start this work: {self._room_for(candidates[0])}."
            return None
        candidates = roomy
        free = [v for v in candidates if self._slot_free(self._slot_for(v))]
        if candidates and not free:
            self._match_reason = self._busy_reason(candidates) + (
                f" Not offered to: {'; '.join(self._vendor_why.get(v, v) for v in excluded)}." if excluded else "")
            return None
        candidates = free
        if not candidates and allowed is not None and any(fits(v, a) for v, a in self.adapters.items()):
            self._match_reason = f"The milestone mandate only allows {', '.join(allowed) or 'no agents'}; none of those is available here."
            return None
        if not candidates:
            gone = [f"{v}: {m}" for v, m in self.unavailable.items() if want in ("any", v) or fits(v, None)]
            self._match_reason = (f"No agent matching {want!r} is available on this machine"
                                  + (f" ({'; '.join(gone)})." if gone else "."))
            return None

        def under_caps(v: str) -> bool:
            tok_cap, usd_cap = (self.cfg.daily_tokens or {}).get(v), (self.cfg.monthly_usd or {}).get(v)
            measured = set(getattr(self.adapters[v], "measures", ()) or ())
            if usd_cap and "usd" not in measured and getattr(self.adapters[v], "usd_if_reported", False):
                # 2026-11-28: a generic stream-json CLI records dollars when its events carry them, but nothing promises
                # that they do. A dollar cap holds it once a run has reported some; until then it stays unused, as
                # before, so a cap is never left unenforced without anyone knowing.
                if self._has_reported_usd(v, month_usd):
                    measured.add("usd")
                else:
                    self._match_reason = (
                        f"{v} is not used: it has a [monthly_usd] cap in team.toml, and no run of {v} has reported a "
                        f"dollar figure yet, so Workcard cannot tell whether the cap would hold. Remove [monthly_usd] {v} "
                        f"(`work team edit`) until one card has run on {v}, then set it again; or cap [daily_tokens] {v} "
                        "instead.")
                    self._skip_once("*", f"cap-usd:{v}", self._match_reason)
                    return False
            if (tok_cap and "tokens" not in measured) or (usd_cap and "usd" not in measured):
                self._skip_once("*", f"cap:{v}", f"vendor {v} has a cap but cannot report that usage; not using it")
                return False
            over = (tok_cap and spend.get(v, 0) >= tok_cap) or (usd_cap and month_usd.get(v, 0) >= usd_cap)
            if over:
                self._match_reason = f"{v} reached its {'daily token' if tok_cap and spend.get(v, 0) >= tok_cap else 'monthly dollar'} cap."
            return not over

        if self.cfg.prefer:
            ordered = [v for v in self.cfg.prefer if v in candidates] + [v for v in candidates if v not in self.cfg.prefer]
            for i, v in enumerate(ordered):
                if under_caps(v):
                    return v, self._slot_for(v)
                if i == 0 and not self.cfg.fallback_to_subscription:
                    return None          # preferred (e.g. API credits) is capped: stop rather than fall back
            self._match_reason = self._match_reason or "No usable agent is under its cap."
            return None
        options = []
        for v in candidates:
            if under_caps(v):
                cap = (self.cfg.daily_tokens or {}).get(v)
                options.append((spend.get(v, 0) / cap if cap else 0.0, v))
        if not options:
            return None
        best = min(options)[1]
        return best, self._slot_for(best)

    def _has_reported_usd(self, v: str, month_usd: dict) -> bool:
        """Whether a run of this vendor has reported dollars: this month's total says so, else any spend record in the
        control repo (every day, every machine). The records are read at most once a minute per vendor, and a yes is
        kept, since it cannot become a no."""
        if month_usd.get(v, 0) > 0:
            return True
        at, seen = self._usd_seen.get(v, (None, False))
        if not seen and (at is None or time.monotonic() - at >= 60):
            seen = self.control.spend_usd_reported(v)
            self._usd_seen[v] = (time.monotonic(), seen)
        return seen

    IMPLIED_CAPS = {"dotnet": "dotnet", "docker": "docker", "pwsh": "pwsh", "powershell": "os-windows",
                    "make": "make", "cmd": "os-windows"}

    def implied_caps(self, card: TaskCard, generate: bool = True) -> list[str]:
        """Capabilities a card's checks need that its `requires.caps` may not name: the program each check starts
        (`dotnet test` needs dotnet) and the Unity editor for a Unity-heavy check, and with `generate` (the default)
        the programs of the generate steps too (`powershell.exe ... build.ps1 content` needs os-windows). The machine
        that verifies runs all of them; a cloud sandbox is judged without the generate steps (`_vendor_may_run`)."""
        need = set()
        checks, _ = self.resolve_checks(card)
        for a in [*checks, *(self._resolve(self.generate_steps(card))[0] if generate else [])]:
            text = (a.cmd or "").strip()
            first = text[1:].split(text[0], 1)[0] if text[:1] in ('"', "'") else (text.split() or [""])[0]
            prog = Path(first.replace("\\", "/")).name.lower().removesuffix(".exe")
            if prog in self.IMPLIED_CAPS:
                need.add(self.IMPLIED_CAPS[prog])
            elif prog.endswith(".ps1"):
                need.add("pwsh")
            if a.unity:
                need.add("unity")
        if card.type == "job" and card.job and card.job.runner in ("unity", "blender"):
            need.add(card.job.runner)
        return sorted(need)

    def _vendor_may_run(self, v: str, card: TaskCard, want: str) -> bool:
        """`requires.exclude_vendors` (a name, or "cloud" for every remote session), a host pin (a cloud session does
        not run on the pinned machine unless the card names that vendor), and for a cloud vendor the capabilities its
        sandbox declares (`[adapters.<name>] caps`, default git, python, node, os-linux).

        The sandbox is judged on what the agent itself does there: the card's `requires.caps` and the programs of its
        checks, which the agent runs while it works (a .NET card in a sandbox without dotnet cannot build: claude-managed
        was switched off on 2026-11-06 for that). The generate steps are left out: the worker runs them, here, after the
        session returns, and runs every check again here. 2026-11-27 (#86): the team's `powershell.exe ... build.ps1
        content` step implied os-windows, so the Linux sandbox was refused for every card, docs cards included. This
        machine verifies the run, so it must have the full list, generate steps included."""
        a = self.adapters[v]
        remote = bool(getattr(a, "remote", False))
        self._vendor_why = getattr(self, "_vendor_why", {})
        held = None if remote else self._holds().get(v)
        if held:
            self._vendor_why[v] = vendorhold.describe(v, held)
            return False
        ex = {x.lower() for x in card.requires.exclude_vendors}
        if v.lower() in ex or (remote and "cloud" in ex):
            self._vendor_why[v] = f"{v} is excluded by the card (requires.exclude_vendors)"
            return False
        if not remote:
            return True
        if card.requires.host and want != v:
            self._vendor_why[v] = f"{v} runs in the cloud, and the card is pinned to a host (requires.host)"
            return False
        sandbox = list(getattr(a, "caps", ()) or ())
        in_sandbox = [*card.requires.caps, *self.implied_caps(card, generate=False)]
        lacking = [c for c in dict.fromkeys(in_sandbox) if not has_caps(sandbox, [c])]
        if lacking:
            self._vendor_why[v] = (f"{v}'s sandbox lacks {', '.join(lacking)} (it declares {', '.join(sandbox) or 'nothing'}; "
                                   f"set [adapters.{v}] caps to change that)")
            return False
        here = [c for c in self.implied_caps(card) if not has_caps(self.caps, [c])]
        if here:                       # the generate steps and checks run on this machine once the session is back
            self._vendor_why[v] = (f"{v}'s run is verified on {self.cfg.host}, which lacks {', '.join(here)} "
                                   f"(needed by the card's checks or the generate steps)")
            return False
        return True
            # Worktrees are never deleted here: not ours after a takeover, and evidence for review
            # otherwise. Old ones are collected once their task is merged, done or cancelled.

    def _give_back_limited(self, issue: Issue, card: TaskCard, r: Running, led, wt: Path | None, hit: dict) -> None:
        """A build whose vendor refused the session for its usage limit (2026-11-26: such runs were reported as
        "blocked: no changes"). The card goes back to ready as if the run had not happened: no block, no failure, and
        the generation is handed back once the run's worktree is removed (a warm checkout is reset by the next run
        anyway). One comment says so. Whatever the session left in the worktree is dropped with it; a checkpoint the
        agent wrote is kept in the control repo and the next run resumes from it."""
        key, code_repo = issue.key, card.repo or issue.repo
        keep = spend = None
        worked = False
        try:                                           # read before the worktree (and the ledger in it) goes
            spend = self._spend(r, led)
            worked = bool(led is not None and (led.summary()["used"].get("tool_calls") or 0))
        except Exception:
            pass
        try:
            if led is not None:                        # the run's ledger and log, kept after its worktree is gone
                keep = self.cfg.home / "limited" / r.run_id
                shutil.rmtree(keep, ignore_errors=True)
                shutil.copytree(led.dir, keep)
        except OSError:
            keep = None
        rewind = r.warm_slot is not None
        if not rewind and wt is not None and keep is not None:
            try:
                with self._repo_lock(code_repo):
                    self._git(self._repo_dir(code_repo), "worktree", "remove", "--force", str(wt), check=False)
                    if Path(wt).exists():
                        shutil.rmtree(wt, ignore_errors=True)
                    self._git(self._repo_dir(code_repo), "worktree", "prune", check=False)
                rewind = not Path(wt).exists()
            except Exception as e:
                self.log(f"{key}: could not remove the worktree of the refused run: {e}")
        try:
            ok = self.control.release_unattempted(key, r.run_id, r.generation, keep or (led.dir if led else None),
                                                  spend, rewind, limits.line(hit))
        except Exception as e:                         # the lease expires and the card is requeued as usual
            self.log(f"{key}: could not give the run back ({e}); its lease expires instead")
            return
        finally:
            if keep is not None:
                shutil.rmtree(keep, ignore_errors=True)
        r.submitted = True
        if not ok:
            r.lost = True
            self.log(f"lost {key}: generation {r.generation} no longer holds the lease")
            return
        self.log(f"{key}: {limits.line(hit)}; run {r.run_id} given back, not counted"
                 + ("" if rewind else f" (generation {r.generation} stays used; it does not count toward max_attempts)"))
        try:
            self.queue.set_state(issue.repo, issue.number, "ready")
            r.final_state = "ready"
            self._comment(issue.repo, issue.number,
                          f"Workcard: `{r.vendor}` is over its usage limit until {limits.when(hit)}; "
                          + ("the run was cut short before it finished and is dropped. " if worked else
                             "this card was not attempted. ")
                          + "It is ready again and does not count as a failed run; another agent takes it "
                          f"where the card allows one, otherwise it waits (`work limits clear {r.vendor}` once the "
                          "limit is lifted).")
        except Exception as e:
            self.log(f"could not publish that {key} was given back (the reconciler will project it): {e}")

    def _measures(self, vendor: str, r: "Running | None" = None) -> set[str]:
        """Which usage numbers this run can actually measure (the rest are recorded as unknown)."""
        if vendor.startswith("job:"):
            return set()
        adapter = self._adapter_of(r) if r is not None else self.adapters.get(vendor)
        return set(getattr(adapter, "measures", ()) or ())

    def _spend(self, r: Running, led: Ledger | None) -> tuple | None:
        if led is None or r.vendor.startswith("job:"):
            return None
        used = led.summary()["used"]
        return (r.vendor, used.get("tokens") or 0, used.get("usd") or 0.0)

    HOLD_KINDS = ("no-work", "agent-exit", "prompt-delivery")    # the agent's setup here failed, not the card

    def _holds(self, fresh: bool = False) -> dict:
        """The vendors held on this machine (vendorhold.active), read at most every few seconds: matching asks once
        per card and vendor on every pass."""
        at, cached = getattr(self, "_holds_cache", (0.0, {}))
        if fresh or time.monotonic() - at > 5:
            cached = vendorhold.active(self.cfg.home)
            self._holds_cache = (time.monotonic(), cached)
        return cached

    def _judge_vendor(self, r: Running, run_dir: Path, tooling: dict | None) -> None:
        """After a local agent run: hold its vendor on this machine when the setup failed it (vendorhold), lift the
        hold when it did work. Never raises: a run's result must not depend on this."""
        try:
            a = self.adapters.get(r.vendor)
            if a is None or getattr(a, "remote", False):
                return
            if tooling and tooling.get("kind") in self.HOLD_KINDS:
                hold = vendorhold.place(self.cfg.home, r.vendor, tooling.get("said") or tooling["kind"], r.run_id)
                self._holds(fresh=True)
                text = vendorhold.describe(r.vendor, hold)
                self.log(f"hold: {text}")
                self._notify_hold(r.vendor, hold, text)
            elif not self._did_no_work(r, run_dir):
                if vendorhold.clear(self.cfg.home, r.vendor) and self._holds(fresh=True) is not None:
                    self.log(f"hold lifted: {r.vendor} did work on this machine again ({r.run_id})")
        except Exception as e:
            self.log(f"could not judge {r.vendor}'s run for a hold: {type(e).__name__}: {e}")

    def _did_no_work(self, r: Running, run_dir: Path) -> bool:
        """The run recorded no tool call and no token although its vendor reports both (vendorhold.did_no_work)."""
        a = self.adapters.get(r.vendor)
        if a is None:
            return False
        used = read_json(Path(run_dir) / "state.json", {}) or {}
        return vendorhold.did_no_work(used, getattr(a, "measures", ()), bool(getattr(a, "remote", False)))

    def _family(self, vendor: str | None) -> str:
        a = self.adapters.get(vendor or "")
        try:
            return (a.family if a is not None else None) or str(vendor)
        except Exception:
            return str(vendor)

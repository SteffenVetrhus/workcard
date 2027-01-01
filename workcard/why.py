"""`work why <n>`: why a card is not running (or not moving), from every machine's point of view.

Each worker already publishes, in its heartbeat, the reason it did not start each ready card. This reads those
reasons from all live workers together with what the control repo knows (state, approval, holds, budgets, mandate
limits, review rounds, merge failures), so one command answers "why isn't this running" across all laptops.

`reasons` and `next_move` are pure (recorded facts in, findings out) so the dashboard's task page shows the same
answer as the command; `explain` gathers the facts and prints them.
"""
from __future__ import annotations

from . import approval, flow, state
from .config import worker_silent
from .taskspec import CardError, parse_card
from .util import now, parse_iso, scopes_overlap

STOP, NOTE, RUN, OK, WARN = "✖", "·", "▸", "✔", "!"


def _alive(cfg, w: dict) -> bool:
    return not worker_silent(cfg, w)


def _short_key(key: str) -> str:
    return "#" + key.rpartition("#")[2] if "#" in str(key) else str(key)


def slot_users(w: dict) -> list[dict] | None:
    """What holds this worker's slots ([{key, kind, slot, vendor}]), or None for a worker too old to report it."""
    users = w.get("slot_users")
    return list(users) if isinstance(users, list) else None


def own_pools(w: dict) -> list[str]:
    """The vendor slot pools a worker publishes besides `agent` and `cloud` (`[adapters.<name>] slot`, #102), e.g.
    ["api"]. [] for a worker that has none, or is too old to publish `pools`."""
    pools = w.get("pools")
    return sorted(p for p in pools if p not in ("agent", "cloud")) if isinstance(pools, dict) else []


def agent_capacity(w: dict) -> int:
    """How many agent runs this worker takes at once on this machine: its `agent` slots plus the slots of each
    vendor's own pool (cloud sessions are not counted, as before). The number forecasts and stall notices use."""
    slots = w.get("slots") or {}
    total = 0
    for p in ["agent", *own_pools(w)]:
        try:
            total += int(slots.get(p, 0) or 0)
        except (TypeError, ValueError):
            pass
    return total


def slots_line(w: dict, slot: str = "agent") -> str:
    """'2 / 2: #854 build, #898 lead review' for one worker's agent slots (and its review slots and each vendor's own
    pool, when it has some), from the heartbeat's slot users. "" for a worker too old to report them."""
    users = slot_users(w)
    if users is None:
        return ""
    total = (w.get("slots") or {}).get(slot)
    mine = [u for u in users if u.get("slot") == slot]
    text = f"{len(mine)} / {total if total is not None else '-'}"
    if mine:
        text += ": " + ", ".join(f"{_short_key(u.get('key'))} {u.get('kind') or 'build'}" for u in mine)
    review_total = int((w.get("slots") or {}).get("review") or 0)
    if slot == "agent" and review_total:
        text += f"; review slots {slots_line(w, 'review')}"
    if slot == "agent":
        for p in own_pools(w):                        # e.g. "; api slots 1 / 2: #77 build (claude-api)"
            vendors = w["pools"].get(p) or []
            text += f"; {p} slots {slots_line(w, p)}" + (f" ({', '.join(vendors)})" if vendors else "")
    return text


def why_age(w: dict) -> str:
    """'as of 2 min ago': when the worker last worked out why its ready cards did not start. The heartbeat is
    fresher than that pass while a long review holds the loop, so the reasons can lag the slots column."""
    at = w.get("why_at")
    if not at:
        return ""
    try:
        sec = max(0, int((now() - parse_iso(at)).total_seconds()))
    except Exception:
        return ""
    return "as of just now" if sec < 60 else f"as of {sec // 60} min ago"


def worker_reasons(cfg, workers: list[dict], key: str) -> list[tuple[str, str]]:
    """(host, reason) from each live worker that published one for `key`."""
    return [(w.get("host", "?"), (w.get("why") or {})[key]) for w in workers
            if w and _alive(cfg, w) and (w.get("why") or {}).get(key)]


def short(cfg, workers: list[dict], key: str) -> str:
    """One line for `work status`: the reason the live workers agree on, else the first one with its host."""
    found = worker_reasons(cfg, workers, key)
    if not found:
        return ""
    reasons = {r for _, r in found}
    text = found[0][1] if len(reasons) == 1 else f"{found[0][0]}: {found[0][1]}"
    return text if len(text) <= 90 else text[:89] + "…"


def _followups(reviews: list[dict]) -> list[str]:
    """A pass that left a finding open: who passed it and which card carries it (the audit trail of the override)."""
    return [f"  ! {r.get('role')} review by {r.get('by')}: "
            f"{state.verdict_text({**r, 'verdict': state.PASS_WITH_FOLLOWUP})}" for r in reviews]


def failure_lines(rec: dict) -> list[str]:
    """Each failing check of the task's last failure with its exit code and the tests it named (the failure record the
    worker submits; see worker._finish). Nothing when the record has none."""
    last = (rec.get("failures") or [])[-1:]
    out = []
    for f in last:
        for c in f.get("failing") or []:
            code = c.get("exit_code")
            line = f"  · `{c.get('cmd')}` {c.get('status')}" + (f" (exit code {code})" if code is not None else "")
            tests = c.get("failures") or []
            if tests:
                line += ": failing tests " + ", ".join(tests[:8]) + (f" (+{len(tests) - 8} more)" if len(tests) > 8 else "")
            if c.get("reruns"):
                line += f"; failed again on {c['reruns']} rerun(s)"
            out.append(line)
    return out


def flaky_lines(rec: dict) -> list[str]:
    """The checks of the task's current run that passed only after a rerun, with the flaky tests."""
    return [f"  · `{c.get('cmd')}` passed after a rerun: flaky " + ", ".join((c.get("tests") or [])[:8])
            for c in rec.get("flaky") or []]


def proof_lines(rec: dict) -> list[str]:
    """What running the card's tests against the code as it was before showed (testproof.py)."""
    from .testproof import line
    said = line(rec.get("test_proof"))
    return [f"  · tests: {said}"] if said else []


def _listed(queue, repo: str) -> list:
    try:
        return queue.list(repo)
    except Exception:
        return []


def reasons(cfg, key: str, issue_state: str | None, card, rec: dict, others: list[dict], workers: list[dict],
            claims: list[dict], locks: list[dict] = (), pause: dict | None = None, approved: bool | None = None,
            mandate_limits: list[dict] = (), budgets: dict | None = None, corrections: dict | None = None,
            dead=(), wip: str = "") -> list[tuple[str, str]]:
    """Pure: every finding about `key` as (icon, text), from recorded facts only. `card` is the parsed card or None
    (then nothing can run it). `approved` is whether the approval pin matches the card's text (None: not checked).
    `mandate_limits` are the milestone's active limits (mandate.status(...)["limits"]) when the caller has them.
    `wip`: what `[flow] max_open_jobs` says about it (flow.Snapshot.blocked).
    `corrections` (state.corrections_of) and `dead` (closed issue keys) let a verified card that a correction was
    filed against say it lands with, or waits on, that correction."""
    from . import mandate, studio
    from .control import budget_shortfall
    repo = key.rpartition("#")[0]
    rec = rec or {}
    st = rec.get("state")
    out: list[tuple[str, str]] = []
    if card is None:
        return [(STOP, "the card does not parse, so no worker can take it")]
    by_key = {r["key"]: r for r in others if r and r.get("key")}
    workers = [w for w in workers if w]
    if pause:
        out.append((STOP, f"the whole team is paused by {pause.get('by')}: {pause.get('reason') or 'no reason given'} "
                          "(work resume --all)"))
    live = [w for w in workers if _alive(cfg, w)]
    if not live:
        out.append((STOP, "no worker is reporting: start one (work worker start) or check work doctor on each machine"))
    paused_here = [w["host"] for w in live if w.get("paused") and not w.get("host_paused")]
    if paused_here:
        out.append((WARN, f"paused on {', '.join(paused_here)} (work worker resume there)"))
    for w in live:                                   # paused from elsewhere (`work pause --host`, hostpause.py)
        if w.get("paused") and w.get("host_paused"):
            out.append((WARN, f"{w['host']} is {w.get('paused_reason') or 'paused'} (work resume --host {w['host']})"))

    if issue_state == "proposed" or st is None and issue_state == "proposed":
        out.append((STOP, "proposed: not released. " + ("work approve it" if card.claimable else "too big: work plan it first")))
        return out
    if st in ("ready", None) and issue_state in ("ready", None):
        if approved is False:
            out.append((STOP, f"not approved at its current text (edited since?): work approve {key}"))
        for d in card.dependencies:
            dk = f"{repo}#{d}"
            ds = (by_key.get(dk) or {}).get("state")
            if not state.satisfied(by_key.get(dk), lambda k: by_key.get(k) or {}):
                out.append((STOP, f"waits for #{d} to be accepted (it is {ds or 'not started'})"))
        for d in card.pinned_dependencies:
            dk = f"{repo}#{d}"
            ds = (by_key.get(dk) or {}).get("state")
            if state.pin(by_key.get(dk), lambda k: by_key.get(k) or {}) is None:
                out.append((STOP, f"waits for #{d} to produce a verified commit (it is {ds or 'not started'})"))
        lineage = state.ancestry(others, [f"{repo}#{x}" for x in (card.corrects, card.fixes) if x]
                                 + [f"{repo}#{x}" for x in card.integrates]) | {key}
        mine = list(card.scope.paths) + list(card.exclusive)
        for o in others:
            if not o or o.get("key") in lineage or o.get("state") not in state.HOLDING:
                continue
            reserved = studio.live_holds(cfg, o)             # the claim's own rule: a parked card reserves less
            held = reserved["exclusive"]
            if held and scopes_overlap(mine, held):
                out.append((STOP, f"{o['key']} ({o['state']}) holds exclusive paths {', '.join(held[:3])} that this card's "
                                  "scope overlaps; it is released when that task merges or is cancelled"))
            groups = set(reserved["groups"]) & set(card.groups)
            if groups:
                out.append((STOP, f"group {', '.join(sorted(groups))} is held by {o['key']} ({o['state']})"))
        for c in claims:
            if c["key"] in lineage or c.get("repo") != (card.repo or repo) or c.get("expired") or c.get("vendor") == "requeue":
                continue
            if scopes_overlap(list(card.scope.paths), (c.get("scope") or []) + (c.get("exclusive") or [])):
                out.append((STOP, f"scope overlaps {c['key']}, running on {c['worker']} until {c.get('expires_at')}"))
        if wip:
            out.append((STOP, wip))
        short_ = budget_shortfall(others, key, lineage, card.reserves, budgets if budgets is not None else (cfg.budgets or {}))
        if short_:
            out.append((STOP, short_))
        for lock in locks:
            if lock.get("repo") == repo and scopes_overlap(mine, [lock["pattern"]]):
                out.append((STOP, f"locked by {lock['owner']}: {lock['pattern']} (work unlock)"))
        for lim in mandate_limits:
            if lim.get("key") in (None, key):
                out.append((STOP, f"mandate {card.milestone}: {lim['detail']}"))
        ages = {w.get("host"): why_age(w) for w in workers}
        for host, reason in worker_reasons(cfg, workers, key):
            out.append((NOTE, f"{host}: {reason}" + (f" ({ages[host]})" if ages.get(host) else "")))
        for w in live:
            if w.get("idle"):
                line = slots_line(w)
                out.append((NOTE, f"{w['host']} idle: {w['idle']}" + (f" ({ages[w['host']]})" if ages.get(w["host"]) else "")
                                  + (f" [slots {line}]" if line else "")))
        if not out:
            out.append((OK, "nothing blocks it; the next worker pass should claim it"))
    elif st == "claimed":
        out.append((RUN, f"running on {rec.get('worker')} (generation {rec.get('generation')})"))
    elif st == "verified":
        sha = (rec.get("verified") or {}).get("sha")
        dec = studio.decision(cfg, rec, lambda k: by_key.get(k) or {}, corrections, dead)
        if dec["owner"] == "correction":
            out.append((RUN, f"verified at {str(sha)[:12]}; no review needed here: {dec['why']}"
                             + ("" if dec["wait"]["lands"] else " (review the correction, not this card)")))
        else:
            out.append((RUN, f"verified at {str(sha)[:12]}; {dec['owner']} decides: {dec['why'] or 'ready to accept'}"))
        out += [(NOTE, line.removeprefix("  · ")) for line in [*flaky_lines(rec), *proof_lines(rec)]]
        void = mandate.void_among(rec, sha, by_key)
        rnd = mandate.review_round(cfg, rec, sha, void)
        if rnd["missing"]:
            from .config import review_max_attempts
            gave_up = state.review_gave_up(rec, review_max_attempts(cfg), sha)
            out.append((WARN if gave_up else NOTE, f"reviews still out: {', '.join(rnd['missing'])}"))
            for role in rnd["missing"]:                  # attempt 2 of 3, the last one ended with no verdict at 13:15
                line = state.review_attempt_line(rec, role, review_max_attempts(cfg), sha)
                if line:
                    out.append((WARN if role in gave_up else NOTE, line))
        for r in rec.get("reviews") or []:
            if r.get("sha") == sha and r.get("same_vendor"):
                out.append((NOTE, f"same-vendor review: {r.get('role')} by {r.get('by')}, and {r.get('built_by')} built "
                                  "this commit (no other vendor could review it)"))
        if rnd["defects"] and not rnd["filed"]:
            out.append((NOTE, f"defects without a correction yet: {', '.join(d['role'] for d in rnd['defects'])}"))
            if void:                 # 2026-11-28: the cancelled correction still read as "filed", so this was silent
                out.append((WARN, f"correction {', '.join(_short_key(k) for k in sorted(void))} for this commit was "
                                  f"cancelled; nothing carries its findings. File a new one: work correct {key} --note "
                                  '"<what must hold>"'))
        out += [(WARN, line.removeprefix("  ! ")) for line in _followups(state.current_followups(rec))]
        out += director_lines(cfg, rec)
    elif st == "accepted":
        acc = rec.get("accepted") or {}
        out.append((NOTE, f"accepted by {acc.get('by') or '?'} at {state.when(acc.get('at'))} "
                          f"(sha {str(acc.get('sha') or '')[:7]})"))
        out += [(WARN, line.removeprefix("  ! ")) for line in _followups(acc.get("followups") or [])]
        fail = rec.get("merge_failure") or {}
        if fail:
            out.append((STOP, f"merge queue: {fail.get('detail')}"))
            if fail.get("fix"):
                out.append((NOTE, f"{'waits for' if fail.get('waits_for') else 'fix task'} {fail['fix']} "
                                  f"({(by_key.get(fail['fix']) or {}).get('state') or 'not started'})"))
        else:
            out.append((RUN, "accepted; the merge queue takes it on its next pass"))
    elif st == "blocked":
        out.append((STOP, f"blocked: {rec.get('blocked_reason') or 'see its last run comment'} (work retry after fixing it)"))
        if state.repeat_stop(rec):
            out.append((STOP, state.repeat_stop(rec)))
        out += [(NOTE, line.removeprefix("  · ")) for line in failure_lines(rec)]
        out += director_lines(cfg, rec)
    elif st == "superseded":
        out.append((RUN, f"superseded: its correction {rec.get('superseded_by') or ''} carries the work".replace("  ", " ")))
    else:
        out.append((RUN, f"{st}: nothing more runs for it"))
    out += [(NOTE, line.removeprefix("  · ")) for line in selection_lines(rec)]
    return out


def director_lines(cfg, rec: dict) -> list[tuple[str, str]]:
    """What the automatic director ([studio] director_agent) did on a blocked or verified card: its last turns, how
    many it has used, and whether it handed the card to the person."""
    from . import director
    return [(WARN if yours else NOTE, text) for yours, text in director.why_lines(cfg, rec)]


def is_idle_note(text: str) -> bool:
    """A "<host> idle: ..." line from `reasons`: about the machine, not about this card."""
    head = text.split(": ", 1)[0]
    return head.endswith(" idle") and " " in head.strip() and len(head.split()) == 2


def next_move(cfg, key: str, issue_state: str | None, card, rec: dict, findings: list[tuple[str, str]],
              claim: dict | None = None, others: list[dict] = (), corrections: dict | None = None, dead=()) -> dict:
    """Pure: who has the next move on this task and why, in plain words, from `reasons(...)`'s findings.
    {"who": "you" | "<host>" | "the <team> lead" | "a worker" | "the merge queue" | "nobody", "why": str}
    `others`, `corrections` and `dead` are what `reasons` was given, so a verified card a correction owns names it."""
    from . import studio
    rec = rec or {}
    st = rec.get("state") or issue_state
    stops = [t for icon, t in findings if icon == STOP]
    if card is None:
        return {"who": "you", "why": "the card does not parse; fix the issue body so a worker can take it"}
    if issue_state == "proposed" and st in (None, "proposed"):
        return {"who": "you", "why": "it is proposed, not released: approve it (work approve) or plan it"}
    if st in (None, "ready"):
        if stops:
            return {"who": "nobody yet", "why": "it cannot start: " + stops[0]}
        notes = [t for icon, t in findings if icon == NOTE and not is_idle_note(t)]
        if notes:                                   # as work why: a worker's own reason for this card is not "nothing blocks it"
            return {"who": "nobody yet", "why": "no worker has taken it: " + notes[0]}
        return {"who": "a worker", "why": "nothing blocks it; the next free worker claims it"}
    if st == "claimed":
        host = (claim or {}).get("worker") or rec.get("worker") or "a worker"
        return {"who": host, "why": f"it is running there (generation {rec.get('generation')})"}
    if st == "verified":
        by_key = {r["key"]: r for r in others if r and r.get("key")}
        dec = studio.decision(cfg, rec, lambda k: by_key.get(k) or {}, corrections, dead)
        if dec["owner"] == "correction":
            return {"who": "nobody", "why": "no review needed here: " + dec["why"]
                    + ("" if dec["wait"]["lands"] else " (review the correction, not this card)")}
        team = studio.teams(cfg).get(dec.get("team") or "")
        who = f"the {team.name} lead" if dec["owner"] == "lead" and team else "you"
        return {"who": who, "why": dec["why"] or "its checks passed; accept the verified commit"}
    if st == "accepted":
        fail = rec.get("merge_failure") or {}
        if fail:
            fix = fail.get("fix")
            return {"who": "you" if not fix else "the merge queue",
                    "why": f"accepted, but it cannot land: {fail.get('detail')}" + (f"; waits for {fix}" if fix else "")}
        return {"who": "the merge queue", "why": "accepted; it lands on the queue's next pass"}
    if st == "blocked":
        return {"who": "you", "why": (rec.get("blocked_reason") or "its checks failed") + " (work retry after fixing it)"}
    if st == "superseded":
        return {"who": "nobody", "why": f"its correction {rec.get('superseded_by') or ''} carries the work".replace("  ", " ")}
    if st in ("merged", "done"):
        return {"who": "nobody", "why": "finished"}
    if st == "cancelled":
        return {"who": "nobody", "why": "cancelled" + (f": {rec.get('reason')}" if rec.get("reason") else "")}
    return {"who": "nobody", "why": f"{st}: nothing more runs for it"}


def explain(cfg, queue, control, key: str, detail: dict | None = None) -> list[str]:
    """The lines `work why` printed before 2026-11-27 and the MCP foreman_why tool still returns. With `detail` (a dict),
    the facts behind them are filled in too: title, label, findings, extra lines and the next move (cli renders them)."""
    from . import mandate
    repo, _, n = key.rpartition("#")
    control.refresh()
    issue = queue.get(repo, int(n))
    rec = control.task(key)
    st = rec.get("state")
    out = [f"{key}  {issue.title}", f"  label fm:{issue.state}, control state {st or 'not started'}"]
    try:
        card = parse_card(issue.body)
    except CardError as e:
        if detail is not None:
            detail.update(title=issue.title, label=out[1].strip(), state=st or issue.state, issue_state=issue.state, extra=[],
                          findings=[(STOP, f"the card does not parse, so no worker can take it: {e}")],
                          move={"who": "you", "why": "the card does not parse; fix the issue body so a worker can take it"})
        return out + [f"  ✖ the card does not parse, so no worker can take it: {e}"]
    others = control.tasks()
    limits: list[dict] = []
    if card.milestone and st in ("ready", None) and issue.state in ("ready", None):
        m = mandate.active(control.mandates()).get(card.milestone)
        if m:
            issues = [i for r in cfg.repos for i in queue.list(r.name)]
            by_key = {r["key"]: r for r in others}
            limits = mandate.status(m, issues, control.results(), by_key, getattr(cfg, "subscription", None))["limits"]
    approved = approval.is_approved(control, issue) if st in ("ready", None) and issue.state in ("ready", None) else None
    corrections, dead = None, ()
    if st == "verified":                         # a filed correction owns a verified card: it lands with it or waits on it
        cards, listed = {key: card}, [i for r in cfg.repos for i in _listed(queue, r.name)]
        for i in listed:
            try:
                cards[i.key] = parse_card(i.body)
            except Exception:
                cards[i.key] = None
        corrections, dead = state.corrections_of(others, cards), {i.key for i in listed if i.closed}
    wip = ""
    if st in ("ready", None) and flow.limit(cfg):
        cards, listed = {}, [i for r in cfg.repos for i in _listed(queue, r.name)]
        for i in listed:
            try:
                cards[i.key] = parse_card(i.body)
            except CardError:
                cards[i.key] = None
        wip = flow.Snapshot(cfg, others, {**cards, key: card}, {i.key for i in listed if i.closed}).blocked(key, card)
    claims, workers = control.claims(), [w for w in control.workers() if w]
    found = reasons(cfg, key, issue.state, card, rec, others, workers, claims,
                    control.locks(), control.team_paused(), approved, limits, corrections=corrections, dead=dead, wip=wip)
    from .pins import why_lines as pin_lines
    pins = pin_lines(rec, card)
    if detail is not None:
        claim = next((c for c in claims if c.get("key") == key), None)
        detail.update(title=issue.title, label=out[1].strip(), findings=found, extra=pins + followup_note_lines(rec),
                      hosts=[w.get("host") for w in workers], source=card.source,
                      state=st or issue.state, issue_state=issue.state,
                      move=next_move(cfg, key, issue.state, card, rec, found, claim, others, corrections, dead))
    return out + [f"  {icon} {text}" for icon, text in found] + pins + followup_note_lines(rec)


def followup_note_lines(rec: dict) -> list[str]:
    """The follow-up notes passing reviews left on the commit (they stop nothing) and where they were collected."""
    notes = state.pass_notes(rec)
    if not notes:
        return []
    got = rec.get("followups_collected") or {}
    out = [f"  · {len(notes)} follow-up note(s) from passing reviews; "
           + ("collected on the Follow-ups card of " + got["scope"].split("|", 1)[-1] if got else
              "they are collected once the card is accepted")]
    return out + [f"      {n['role']}: {n['note']}" for n in notes]


def selection_lines(rec: dict) -> list[str]:
    """Which tests the last run of the card selected and why (affected.py), for verified and later states."""
    from .affected import describe
    if rec.get("state") not in ("verified", "accepted", "merged", "blocked", "done"):
        return []
    return [f"  · {describe(d)}" for d in rec.get("narrowed") or []]

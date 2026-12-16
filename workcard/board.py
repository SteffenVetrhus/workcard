"""The status board as text lines; shared by `work status` and the MCP `foreman_status` tool."""
from __future__ import annotations

from .config import worker_silent
from .taskspec import CardError, parse_card
from .util import now, parse_iso
from .why import short, slots_line


def status_lines(cfg, queue, control, repo: str | None = None, include_closed: bool = False) -> list[str]:
    out = []
    team_pause = None
    try:
        control.refresh()
        if isinstance(getattr(control, "read_note", None), str):
            out.append(f"({control.read_note})")          # a read-only refresh that found the clone in use (#71)
        workers, claims, spend = control.workers(), control.claims(), control.spend()
        month = control.spend_usd_month()
        team_pause = control.team_paused()
    except Exception as e:
        workers, claims, spend, month = [], [], {}, {}
        out.append(f"(control repo unavailable: {e})")
    if team_pause:
        out.append(f"TEAM PAUSED by {team_pause.get('by')} since {team_pause.get('at')}"
                   + (f": {team_pause['reason']}" if team_pause.get("reason") else "") + "  (work resume --all)")
    try:
        from . import limits
        out += [f"LIMIT: {limits.line(r)}; it is not used until then  (work limits clear {v} once it is topped up or reset)"
                for v, r in sorted(limits.active(control.root).items())]
    except Exception:
        pass
    top = len(out)                         # NEEDS YOU goes here once the board is listed
    out.append("WORKERS")
    # 2026-11-09: the director on one laptop could not see that the other ran an old version after a failed work update
    failed_here = _update_failed_here(cfg)
    if failed_here:
        out.append(f"  UPDATE FAILED on this machine: {failed_here}  (see {cfg.home / 'update.log'}; work update again)")
    from .autoupdate import team_target
    target = team_target(workers)          # the commit `[update] source` points at, as the workers resolved it
    for w in workers:
        if not w:
            continue
        age = int((now() - parse_iso(w["heartbeat"])).total_seconds())
        ld = w.get("load", {})
        out.append(f"  {w['host']:<20} {'SILENT' if worker_silent(cfg, w) else 'up':<6} {age:>5}s ago  "
                   f"vendors={','.join(w.get('vendors', []))} "
                   + (f"slots={slots_line(w)} " if slots_line(w) else f"running={len(w.get('running', []))} ")
                   + f"cpu={ld.get('cpu_percent')}% caps={','.join(w.get('caps', []))}{worker_flags(w, target)}")
    from . import hostpause                 # `work pause --host` records the named worker has not picked up yet
    seen = {str(w.get("host", "")).lower(): w for w in workers if w}
    for rec in hostpause.all_paused(control.root) if hasattr(control, "root") else []:
        w = seen.get(str(rec.get("host", "")).lower())
        if not (w and w.get("paused") and w.get("host_paused")):
            out.append(f"  {rec.get('host', '?'):<20} {hostpause.describe(rec)}: not picked up yet "
                       f"({'an older Workcard ignores it' if w and 'host_paused' not in w else 'on its next tick'}; "
                       f"work resume --host {rec.get('host', '?')})")
    out.append("CLAIMS")
    for c in sorted(claims, key=lambda c: c["key"]):
        out.append(f"  {c['key']:<36} {c['worker']:<20} {c['vendor']:<14} "
                   f"{'EXPIRED' if c['expired'] else 'until ' + c['expires_at']}")
    caps = cfg.daily_tokens or {}
    out.append("SPEND TODAY  " + ("  ".join(f"{v}: {spend.get(v, 0):,}" + (f"/{caps[v]:,}" if v in caps else "")
                                            for v in sorted(set(spend) | set(caps))) or "nothing yet"))
    try:
        month_tokens = control.spend_tokens_month()
    except Exception:
        month_tokens = {}
    out.append(spend_month_line(cfg, month, month_tokens))
    budgets = getattr(cfg, "budgets", None) or {}
    if budgets:
        try:
            from .control import budget_reserved
            held = budget_reserved(control.tasks())
        except Exception:
            held = {}
        parts = []
        for name, b in sorted(budgets.items()):
            total = (b or {}).get("total") if isinstance(b, dict) else b
            if total is not None:
                parts.append(f"{name}: {held.get(name, 0):,.0f}/{float(total):,.0f}")
        if parts:
            out.append("BUDGETS      " + "  ".join(parts) + "  (reserved by live cards)")
    try:
        from .flow import jobs_line
        jobs = jobs_line(cfg, control.tasks())
    except Exception:
        jobs = ""
    if jobs:
        out.append(f"OPEN WORK    {jobs}")
    out += flake_lines(control, repo)
    listed = {}
    for r in ([cfg.repo(repo)] if repo else cfg.repos):
        try:
            listed[r.name] = queue.list(r.name)
        except Exception as e:
            listed[r.name] = []
            out.append(f"(cannot list {r.name}: {e})")
    every = [i for group in listed.values() for i in group]
    out[top:top] = attention_lines(cfg, control, every)
    out[top:top] = stalled_lines(cfg, control, every, workers)
    out += mandate_lines(control, every, getattr(cfg, "subscription", None))
    rn = review_needs(cfg, control, every)
    waits = rn["waits"]
    if rn["need"] or rn["lead"] or rn["mandate"] or rn["waiting"] or rn.get("approve"):
        out.append(review_line(rn))
    for r in ([cfg.repo(repo)] if repo else cfg.repos):
        out.append(f"BOARD {r.name}")
        for i in listed[r.name]:
            if i.closed and not include_closed:
                continue
            try:
                c = parse_card(i.body)
                info = f"[{c.size:<4}] {c.type:<5} {c.requires.agent:<6}" + (
                    f"  child of #{c.parent}" if c.parent else "") + (
                    "  needs-plan" if not c.claimable and i.state == "proposed" else "") + (
                    "  NOT-APPROVED" if i.state == "ready" and not _approved(control, i) else "") + (
                    f"  caps={','.join(c.requires.caps)}" if c.requires.caps else "")
            except CardError as e:
                info = f"INVALID CARD: {str(e)[:60]}"
            line = f"  #{i.number:<5} {('fm:' + (i.state or '?')):<12} {info}  {i.title[:50]}"
            reason = short(cfg, workers, i.key) if i.state == "ready" else ""
            if i.key in waits and not i.closed:
                reason = waits[i.key]["label"]
            out.append(line + (f"  ← {reason}" if reason else ""))
    return out


def stalled_lines(cfg, control, issues: list, workers: list) -> list[str]:
    """One line when the whole team has stood still for `[notify] stalled_after_minutes` (notify.stall): what the
    `stalled` notice says. Nothing without the setting."""
    from . import notify
    minutes = notify.stall_minutes(cfg)
    if minutes is None:
        return []
    try:
        s = notify.stall(cfg, control, issues, workers)
    except Exception:
        return []
    if not s or (s["minutes"] is not None and s["minutes"] < minutes):
        return []
    return [s["line"]]


def flake_lines(control, repo: str | None = None, limit: int = 5) -> list[str]:
    """`FLAKY TESTS` for `work status`: the tests that most often failed once and passed on the rerun, from the control
    repo's flake ledger (control.record_flakes), so the director can file a fix card. Nothing when none flaked."""
    from .control import top_flakes
    try:
        rows = top_flakes(control.flakes(repo), limit=limit)
    except Exception:
        return []
    if not rows:
        return []
    out = ["FLAKY TESTS  (passed after a rerun; file a fix card for the test)"]
    for r in rows:
        cards = ", ".join("#" + c.split(" ")[0].rpartition("#")[2] for c in r["cards"][-3:])
        out.append(f"  {r['count']:>3}x  {r['test'][:70]:<70}  last {str(r['last_seen'])[:10]}  {r['repo']}"
                   + (f"  cards {cards}" if cards else ""))
    return out


def review_needs(cfg, control, issues: list) -> dict:
    """studio.review_needs for the listed issues: the same rule, cards (milestones inherited), records and live
    mandates as the dashboard's needs_you.review_count and the studio desk, so `work status` counts what they count."""
    from . import forecast, mandate, studio
    try:
        recs = {r["key"]: r for r in control.tasks() if r and r.get("key")}
    except Exception:
        recs = {}
    try:
        mandated = set(mandate.active(control.mandates()))
    except Exception:
        mandated = set()
    return studio.review_needs(cfg, issues, forecast.cards_for(issues), recs, mandated)


def review_line(rn: dict) -> str:
    parts = [f"{len(rn['need'])} need review"]
    if rn["lead"]:
        parts.append(f"{len(rn['lead'])} with a team lead")
    if rn["mandate"]:
        parts.append(f"{len(rn['mandate'])} feed a mandate's candidate")
    if rn["waiting"]:
        parts.append(f"{len(rn['waiting'])} wait on their correction (not counted)")
    approve = rn.get("approve") or []
    if approve:
        shown = ", ".join(f"work approve {k}" for k, _ in approve[:3]) + (" ..." if len(approve) > 3 else "")
        parts.append(f"{len(approve)} correction(s) NEED APPROVAL ({shown})")
    return "REVIEW       " + ", ".join(parts)


def worker_flags(w: dict, target: str | None = None) -> str:
    """What a worker's heartbeat says about its install: `fm 0.1.0@abc1234`, a pause with its reason, a failed update,
    and with update when idle (2026-11-24) `behind <target commit>` and `UPDATING to <commit> since <time>`.
    The version and commit come from the heartbeat (2026-11-09), so two machines can be compared from either one."""
    parts = []
    if w.get("version"):
        parts.append(f"workcard {w['version']}" + (f"@{w['commit'][:7]}" if w.get("commit") else ""))
    if w.get("paused") and w.get("host_paused"):    # `work pause --host` from any machine (hostpause.py)
        parts.append(f"PAUSED from the control repo, {(w.get('paused_reason') or 'paused').strip()} "
                     f"(work resume --host {w.get('host')})")
    elif w.get("paused"):
        reason = (w.get("paused_reason") or "").strip()
        parts.append("PAUSED here" + (f": {reason}" if reason and reason != "paused" else "") + " (work worker resume)")
    if w.get("suspect"):                    # its checks fail where other hosts pass (suspect.py)
        parts.append(f"SUSPECT for {', '.join(sorted(w['suspect']))} (work doctor)")
    from .autoupdate import status_flags
    parts += status_flags(w, target, now())
    if w.get("update_failed"):
        parts.append(f"UPDATE FAILED: {w['update_failed']}")
    return "".join("  " + p for p in parts)


def _update_failed_here(cfg) -> str | None:
    try:
        from .update import update_failed
        return update_failed(cfg.home)
    except Exception:
        return None


def spend_month_line(cfg, month: dict, tokens: dict | None = None) -> str:
    """Money this month per vendor, never mixing kinds: `$` is billed (API key, Managed Agents), `≈$… sub` is a
    subscription's list-price equivalent (not billed), and a plan vendor that reports no cost (Codex on ChatGPT,
    cloud sessions) shows its plan usage in tokens: Workcard does not invent a price for it."""
    tokens = tokens or {}
    from . import money
    ucaps = cfg.monthly_usd or {}
    vendors = sorted(set(month) | set(ucaps) | set((cfg.adapters or {}).keys()) & set(getattr(cfg, "vendors", []) or []))
    parts = []
    for v in vendors:
        usd, bill = month.get(v, 0.0), money.billing(cfg, v)
        if not money.reports_cost(cfg, v) and not usd and v not in ucaps:
            used = tokens.get(v, 0)
            if bill == money.SUBSCRIPTION:
                parts.append(f"{v}: plan, {_short(used)} tokens" if used else f"{v}: plan")
            else:
                parts.append(f"{v}: billed, cost not reported" + (f" ({_short(used)} tokens)" if used else ""))
            continue
        text = f"{v}: ${usd:.2f}" if bill == money.API else f"{v}: ≈${usd:.2f} sub"
        if v in ucaps:
            text += f"/${ucaps[v]:.2f}" + (" (at its cap: Workcard starts nothing new on it)" if usd >= ucaps[v] else "")
        parts.append(text)
    s = money.split(cfg, month)
    tail = f"   = billed ${s['billed']:.2f}" + (f", plan usage ≈${s['equivalent']:.2f} (not billed)" if s["equivalent"] else "")
    return "SPEND MONTH  " + ("  ".join(parts) + tail if parts else "nothing yet")


def _short(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1_000_000 else f"{n / 1e3:.0f}k" if n >= 1000 else str(n)


def mandate_lines(control, issues: list, subscription=None) -> list[str]:
    """Each active mandate's spend against its limit, and what stopped it: a capped mandate leaves ready cards idle,
    which used to show only in each worker's log."""
    from . import mandate
    try:
        active = mandate.active(control.mandates())
        if not active:
            return []
        results, recs = control.results(), {r["key"]: r for r in control.tasks()}
    except Exception:
        return []
    out = ["MANDATES"]
    for name, m in sorted(active.items()):
        st = mandate.status(m, issues, results, recs, subscription)
        cap = f"/${st['usd_cap']:g}" if st["usd_cap"] is not None else ""
        if st.get("usd_meter", 0) > st["usd_used"]:
            cap += f" (+${st['usd_meter'] - st['usd_used']:.2f} on subscription, not counted)"
        flag = ("  paused at your limit: no new card of it starts" if st["limits"]
                else ("  near your limit: work continues" if st["warnings"] else ""))
        out.append(f"  {name:<30} ${st['usd_used']:.2f}{cap}  attempts<={st['max_attempts']}{flag}")
        for item in st["limits"]:
            out.append(f"    LIMIT: {item['detail']} (work mandate approve \"{name}\" --max-usd ... / --max-attempts ...)")
        for item in st["warnings"]:
            out.append(f"    warning: {item['detail']}")
    return out


def starving(cfg, control, issues: list) -> list[tuple]:
    """(issue, reason) for every approved ready card that no worker will start: its milestone's mandate is capped,
    the card used its attempts under the mandate, or its milestone is frozen. 2026-11-09: a capped milestone starved
    cards silently; only each worker's log said why."""
    from . import forecast, mandate
    try:
        live = mandate.active(control.mandates())
        results, recs = (control.results(), {r["key"]: r for r in control.tasks()}) if live else ([], {})
    except Exception:
        return []
    cards = forecast.cards_for(issues)
    stats = {name: mandate.status(m, issues, results, recs, getattr(cfg, "subscription", None))
             for name, m in live.items()}
    out = []
    for i in issues:
        c = cards.get(i.key)
        if i.closed or i.state != "ready" or c is None or not c.claimable or not _approved(control, i):
            continue
        reason = ""
        if c.milestone in live:
            st, m = stats[c.milestone], live[c.milestone]
            rec = recs.get(i.key) or {}
            reason = mandate.block_reason(m, st, i.key, state_attempts(rec), rec.get("tooling_streak") or 0)
            if reason:
                reason = f"milestone {c.milestone!r}: {reason}"
            else:
                reason = mandate.vendor_block(cfg, c, m)
        if not reason and forecast.frozen(cfg, c):
            reason = f"milestone {c.milestone!r} is frozen (only P0 or hotfix cards run)"
        if reason:
            out.append((i, reason))
    return out


def state_attempts(rec: dict) -> int:
    from .state import attempts
    return attempts(rec)


def attention_lines(cfg, control, issues: list) -> list[str]:
    """What waits on a person, at the top of work status: ready cards that are not approved (an edit drops the
    approval) and ready cards that will never start (capped or frozen milestone)."""
    from .mandate import waiting_corrections
    unapproved = [i for i in issues if not i.closed and i.state == "ready" and not _approved(control, i)]
    hungry = starving(cfg, control, issues)
    waiting = waiting_corrections(issues)
    if not unapproved and not hungry and not waiting:
        return []
    out = ["NEEDS YOU"]
    for i, orig in waiting:
        out.append(f"  {i.key:<20} correction #{i.number} for #{orig} waits for work approve {i.key}  {i.title[:50]}")
    for i in unapproved:
        out.append(f"  {i.key:<20} needs work approve {i.key}: ready but NOT-APPROVED (edited since approval?)  {i.title[:50]}")
    for i, why in hungry:
        out.append(f"  {i.key:<20} STARVING: {why}  {i.title[:50]}")
    return out


def _approved(control, issue) -> bool:
    from .approval import is_approved
    try:
        return is_approved(control, issue)
    except Exception:
        return True                     # control repo unavailable: no false alarms

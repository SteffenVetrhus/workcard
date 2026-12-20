"""`work dashboard`: a local, read-only web view of what Workcard already records.

Everything comes from existing state: the control repo (workers, leases, run snapshots copied by
heartbeats, results, spend) and the queue (issues and their cards). Nothing new is tracked.
The server binds 127.0.0.1 only; its only mutating endpoint is /api/action (this page's token and origin). Secrets are never included:
the state carries no config or environment, and the JSON is redacted before it is served.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from . import config, forecast, insights, mandate as mandate_mod, money, questions, state as task_state, studio
from .adapters.base import redact, secret_names
from .control import key_path
from .planner import _index
from .taskspec import CardError, parse_card
from .util import now, parse_iso, read_json

TEMPLATE = Path(__file__).parent / "templates" / "dashboard.html"
NETWORK_TIMEOUT_S = 20.0        # a state build waits this long for a fetch or a GitHub listing, then uses the last one
MILESTONES_FRESH_S = 300.0      # GitHub milestones change rarely: listed again at most this often
WARN_AT = 0.8
CLOUD_RECENT_DAYS = 7           # the cloud table lists sessions that finished within this many days
METERS = ("minutes", "tool_calls", "tokens")


def _open_work(issue) -> bool:
    """Still somebody's to deal with: not delivered, and not closed or cancelled (a cancelled card whose last run
    hit the backstop used to stay on the director's desk for good)."""
    return not (issue.finished or issue.closed or issue.state == "cancelled")


def _card(issue):
    try:
        return parse_card(issue.body)
    except CardError:
        return None


def _pct(used, cap):
    return round(100 * used / cap) if cap else None


def _latest_by_key(results: list[dict]) -> dict:
    latest = {}
    for r in results:
        if r.get("key") and (r["key"] not in latest or r.get("run_id", "") > latest[r["key"]].get("run_id", "")):
            latest[r["key"]] = r
    return latest


def _first_try_pass_rate(results: list[dict]) -> float | None:
    first = {}
    for r in results:
        k = r.get("key")
        if k and (k not in first or r.get("run_id", "") < first[k].get("run_id", "")):
            first[k] = r
    return round(100 * sum(bool(r.get("ok")) for r in first.values()) / len(first)) if first else None


TASK_ORDER = ("blocked", "verified", "review", "claimed", "ready", "planned", "proposed", "accepted", "merged",
              "done", "backlog", "cancelled", "superseded")


def _clip(text, n: int) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


def _next_action(i, card, rec, res, claim, unmet, unpinned=(), stale=()) -> str:
    st = i.state or "backlog"
    sha = ((rec.get("verified") or {}).get("sha") or res.get("tested_sha") or "")[:12]
    if card is None:
        return "Plain issue, not a Workcard card. Add a task card to let a worker run it."
    if stale and st in ("verified", "review", "accepted", "blocked"):
        return ("Stale: built on an older revision of " + ", ".join(s["key"] for s in stale)
                + f". Rebuild it on the current one (`work retry {i.key}`).")
    if st == "blocked":
        return rec.get("blocked_reason") or "Fix the failing check, then `work retry`."
    if st in ("verified", "review"):
        defects = task_state.open_defects(rec)
        if defects:
            return ("Open defect on this commit: " + "; ".join(task_state.defect_line(d) for d in defects)
                    + f". Get it fixed, or override: `work accept {i.key} --sha {(rec.get('verified') or {}).get('sha')} --override-defect`.")
        return f"Review the PR and accept that exact commit: `work accept {i.key} --sha {sha}`." if sha else "Review the PR and accept it."
    if st == "claimed":
        return f"Running on {claim['worker']}." if claim else "Claimed; waiting for a worker heartbeat."
    if st == "ready":
        if unmet:
            return "Waiting on " + ", ".join(f"#{n}" for n in unmet) + " to finish."
        if unpinned:
            return "Waiting for " + ", ".join(f"#{n}" for n in unpinned) + " to produce a verified commit."
        return "Ready; no worker has claimed it yet."
    if st == "proposed":
        return f"Awaiting approval: `work approve {card.parent or i.number}`."
    if st == "planned":
        return "Parent of other cards; progress follows its children."
    if st == "accepted":
        return "Accepted; waiting for the commit to reach the base branch."
    return ""


def _gates(i, card, rec, res, pr, accepted, stale=()) -> list[dict]:
    """The separate gates a change passes: automated checks, evidence, review, owner acceptance.
    status: pass | fail | pending | na (not applicable yet)."""
    stages = res.get("acceptance") or []
    if not res:
        auto = ("na", "not run yet")
    elif stages and all(a.get("ok") for a in stages) and res.get("ok"):
        auto = ("pass", f"{len(stages)} check(s) passed")
    elif stages or not res.get("ok"):
        bad = [a for a in stages if not a.get("ok")]
        auto = ("fail", f"{len(bad)} of {len(stages)} check(s) failed" if bad else "run failed")
    else:
        auto = ("pass", "no checks defined")
    if stale and auto[0] != "na":
        auto = ("stale", "built on an older revision of " + ", ".join(s["key"] for s in stale))
    arts = res.get("artifacts") or []
    if res.get("evidence_valid") is False:
        ev = ("fail", res.get("evidence_invalid_reason") or "evidence invalid")
    elif arts:
        ev = ("pass", f"{len(arts)} artifact(s) attached")
    else:
        ev = ("na" if not res else "pending", "no captures or logs attached")
    if stale and ev[0] == "pass":
        ev = ("stale", "captured on an older revision")
    if i.state in ("accepted", "merged", "done") or accepted:
        rv = ("pass", "; ".join(["reviewed", *(_followup_line(r) for r in (accepted or {}).get("followups") or [])]))
    elif pr:
        rv = ("pending", "PR open, waiting for a reviewer")
    elif i.state in ("verified", "review"):
        rv = ("pending", "verified; PR not published yet")
    else:
        rv = ("na", "")
    if accepted:
        ac = ("pass", f"accepted by {accepted.get('by') or accepted.get('login') or 'owner'}")
    elif i.state in ("verified", "review"):
        ac = ("pending", "waiting for owner acceptance of this exact commit")
    elif i.state in ("accepted", "merged", "done"):
        ac = ("pass", "accepted")
    else:
        ac = ("na", "")
    return [{"gate": g, "status": st, "detail": d} for g, (st, d) in
            (("Automated checks", auto), ("Evidence", ev), ("Review", rv), ("Owner acceptance", ac))]


def _evidence(res: dict, limit: int = 8) -> list[dict]:
    out = []
    for ref in (res.get("artifacts") or [])[:limit]:
        ref = str(ref)
        out.append({"ref": ref, "name": ref.replace("\\", "/").rsplit("/", 1)[-1],
                    "image": ref.lower().endswith(IMAGE_EXT)})
    return out


def _owner(i, card, rec, stale, claim, live) -> str:
    """Who has the next move on this task: you, Workcard, a worker or a reviewer."""
    st = i.state or "backlog"
    if card is None or st in ("backlog", "proposed", "planned"):
        return "you"
    auto = bool(live and live.get("auto") and not live.get("limited"))
    if st == "claimed":
        return (claim or {}).get("worker") or "a worker"
    if st == "ready":
        return "next free worker"
    if st == "blocked":
        return "Workcard (retrying)" if auto and rec.get("failed_checks") and not task_state.repeat_stop(rec) else "you"
    if st in ("verified", "review"):
        if live:                                  # under a mandate you review the integrated build, not the parts
            if live.get("playable") and live.get("head") == i.key:
                return "you (playthrough)"
            return "Workcard (rebuilding)" if stale and auto else "Workcard (feeds the candidate)"
        return "Workcard (rebuilding)" if stale and auto else "you (review)"
    if st == "accepted":
        return "you (merge)"
    return ""


def _tasks_view(issues, cards, by_key, latest, claims, control, workers=(), live_mandates=None, recs=None,
                waits=None) -> list[dict]:
    if recs is None:
        recs = {r.get("key"): r for r in task_state.all_tasks(control.root)}
    if waits is None:
        waits = task_state.correction_waits(issues, cards, recs)
    claim_by = {c["key"]: c for c in claims if c.get("vendor") != "requeue"}
    up = [w for w in workers if w["status"] != "silent"]
    rows = []
    for i in issues:
        card, rec, res = cards.get(i.key), recs.get(i.key, {}), latest.get(i.key, {})
        if i.closed and i.state in (None, "cancelled", "superseded"):
            continue
        claim = claim_by.get(i.key)
        unmet = [n for n in (card.depends_on if card else [])
                 if not (by_key.get(f"{i.repo}#{n}") and by_key[f"{i.repo}#{n}"].finished)]
        lookup = lambda k: recs.get(k) or {}
        unpinned = [n for n in (card.pinned_dependencies if card else []) if task_state.pin(lookup(f"{i.repo}#{n}"), lookup) is None]
        stale = task_state.stale_inputs(rec, lookup)
        verified, accepted = rec.get("verified") or {}, rec.get("accepted") or {}
        why = [{"host": w["host"], "reason": w["why"][i.key], "age": w.get("why_age") or ""}
               for w in up if i.key in w["why"]]
        row = {"key": i.key, "number": i.number, "repo": i.repo, "title": i.title, "state": i.state or "backlog",
               "is_card": card is not None, "next": _next_action(i, card, rec, res, claim, unmet, unpinned, stale),
               "vendor": (claim or res).get("vendor"), "host": (claim or {}).get("worker") or res.get("host"),
               "pr": rec.get("pr") or res.get("pr"), "sha": verified.get("sha") or res.get("tested_sha"),
               "check": None if not res else ("passed" if res.get("ok") else "failed"),
               "accepted_by": accepted.get("by") or accepted.get("login"), "why_waiting": why,
               "failures": [{**f, "failing": [{**c, "tail": _clip(c.get("tail"), 600)} for c in f.get("failing", [])]}
                            for f in (rec.get("failures") or [])[-5:]],
               "reviews": [{**{k: r.get(k) for k in ("role", "verdict", "by", "sha", "note", "at", "followup",
                                                     "same_vendor", "built_by", "followup_notes")},
                            "passed": task_state.passed(r.get("verdict")), "text": task_state.verdict_text(r)}
                           for r in rec.get("reviews") or []],
               "followups": [_followup_line(r) for r in task_state.current_followups(rec)]
                            or [_followup_line(r) for r in (accepted.get("followups") or [])],
               "open_defects": [task_state.defect_line(d) for d in task_state.open_defects(rec)],
               "review_attempts": task_state.review_pending_lines(rec, config.review_max_attempts(getattr(control, "cfg", None))),
               "stale": stale, "inputs": [{"key": k, "sha": (v or {}).get("sha")} for k, v in (rec.get("inputs") or {}).items()]}
        row["milestone"] = (card.milestone if card else None) or i.milestone
        row["owner"] = _owner(i, card, rec, stale, claim, (live_mandates or {}).get(row["milestone"]))
        wait = waits.get(i.key)
        row["correction"] = wait
        if wait and wait["stuck"]:                 # its correction merged but this was never resolved: yours
            row["next"] = f"Not resolved: {wait['label']}."
        elif wait:                                 # it waits on its correction, not on you (state.correction_wait)
            row["owner"] = "Workcard (correction)"
            row["next"] = (f"No review needed: {wait['label']}." if wait["lands"]
                           else f"Waits on its correction: {wait['label']}. Review the correction, not this card.")
        if i.state == "ready" and not claim and not unmet and not unpinned:
            if not up:
                row["next"] = "Ready, but no worker is reporting in. Start one with `work worker`."
            elif why and len(why) == len(up):
                row["next"] = "Not started: " + "; ".join(f"{w['host']}: {w['reason']}"
                                                          + (f" ({w['age']})" if w.get("age") else "") for w in why)
            elif why:
                row["next"] = "Ready; " + ", ".join(w["host"] for w in why) + " cannot take it, others have not claimed it yet."
        if card:
            row.update(goal=_clip(card.goal, 400), priority=card.priority, milestone=card.milestone, size=card.size,
                       parent=card.parent, depends_on=sorted(set(card.depends_on) | set(card.pinned_dependencies)),
                       waiting_on=sorted(set(unmet) | set(unpinned)),
                       acceptance=[_clip(getattr(a, "label", a), 200) for a in card.acceptance])
        row["gates"] = _gates(i, card, rec, res, row["pr"], accepted, stale)
        row["evidence"] = _evidence(res)
        if res:
            row["run"] = {"run_id": res.get("run_id"), "finished_at": res.get("finished_at"), "base_sha": res.get("base_sha"),
                          "branch": res.get("branch"), "summary": _clip(res.get("agent_summary"), 600),
                          "evidence_valid": res.get("evidence_valid"), "evidence_invalid_reason": res.get("evidence_invalid_reason"),
                          "push_error": _clip(res.get("push_error"), 300), "cost_usd": res.get("cost_usd"),
                          "billing": res.get("billing") or money.billing(getattr(control, "cfg", None), res.get("vendor")),
                          "agent_exit": res.get("agent_exit"),
                          "stages": [{"cmd": _clip(a.get("cmd"), 200), "ok": a.get("ok"), "status": a.get("status"),
                                      "tail": _clip(a.get("tail"), 600)} for a in (res.get("acceptance") or [])]}
        row["history"] = [{"at": h.get("at"), "event": h.get("event"), "state": h.get("state")}
                          for h in (rec.get("history") or [])[-8:]]
        rows.append(row)
    rank = {s: n for n, s in enumerate(TASK_ORDER)}
    return sorted(rows, key=lambda r: (rank.get(r["state"], 99), r["repo"], r["number"]))


def _with_github(rows: list[dict], gh: list[dict]) -> list[dict]:
    """Attach each milestone's GitHub counts and link. A milestone with no Workcard cards yet is still
    shown, tracked by its GitHub issue counts, instead of being invisible."""
    by_name: dict[str, list[dict]] = {}
    for g in gh:
        by_name.setdefault(g["name"], []).append(g)
    out = []
    for row in rows:
        mine = by_name.get(row["name"], [])
        row = dict(row)
        if mine:
            row["github"] = {"open": sum(g["open"] for g in mine), "closed": sum(g["closed"] for g in mine),
                             "url": mine[0].get("url") if len(mine) == 1 else None,
                             "state": "closed" if all(g["state"] == "closed" for g in mine) else "open",
                             "description": mine[0].get("description") or ""}
            if not row["scope"] and (row["github"]["open"] or row["github"]["closed"]):
                row.update(scope=row["github"]["open"] + row["github"]["closed"], done=row["github"]["closed"],
                           remaining=row["github"]["open"], status="github" if row["github"]["open"] else "done")
        out.append(row)
    return out


def _classify(cfg, rows: list[dict]) -> list[dict]:
    """Last word on each milestone row after GitHub counts were merged in: a standing lane is never finished, has no
    percentage, date or forecast; any other milestone with no open cards is `finished` (the page folds those away)."""
    out = []
    for row in rows:
        row = dict(row)
        if forecast.is_lane(cfg, row["name"]):
            row.update(lane=True, status="lane", finished=False, due=None, freeze=None, p50=None, p85=None)
        else:
            row["lane"] = False
            row["finished"] = row.get("status") == "done"
        out.append(row)
    return out


def _with_mandates(rows: list[dict], mandates: list[dict], issues, results, recs, handoffs=(), feedback=()):
    """Attach each milestone's mandate, usage, candidate, latest handoff and owner feedback. Also returns
    the limits and ready builds that need the owner, and which milestones Workcard is driving itself."""
    by_name = {m["milestone"]: m for m in mandates}
    cards = forecast.cards_for(issues)
    proposed: dict[str, int] = {}
    for i in issues:
        c = cards.get(i.key)
        if c and c.milestone and i.state == "proposed" and not i.closed and c.claimable:
            proposed[c.milestone] = proposed.get(c.milestone, 0) + 1
    out, limits, builds, live_map = [], [], [], {}
    for row in rows:
        row, m = dict(row), by_name.get(row["name"])
        if m:
            st = mandate_mod.status(m, issues, results, recs)
            live = not m.get("revoked") and mandate_mod.intact(m)
            row["mandate"] = {"by": m["by"], "at": m["at"], "criteria": m.get("criteria") or [], "policy": m["policy"],
                              "cards": len(m["cards"]), "revoked": bool(m.get("revoked")), "intact": mandate_mod.intact(m),
                              "usd_used": st["usd_used"], "limits": st["limits"] if live else []}
            row["mandate"]["warnings"] = st.get("warnings", []) if live else []
            if live:
                limits += [{"milestone": row["name"], **lim} for lim in st["limits"]]
                live_map[row["name"]] = {"auto": bool(m["policy"].get("auto_rebuild")), "limited": bool(st["limits"]),
                                         "head": None, "playable": False}
        elif proposed.get(row["name"]):
            row["awaiting_mandate"] = proposed[row["name"]]
        cand = mandate_mod.candidate(issues, recs, row["name"], (m or {}).get("policy"), results)
        if cand:
            cand["failures"] = [{"generation": f.get("generation"), "failing": [c["cmd"] for c in f.get("failing", [])],
                                 "skipped": len(f.get("skipped", []))} for f in cand["failures"]]
            cand["inputs"] = {k: (v or {}).get("sha") for k, v in cand["inputs"].items()}
            row["candidate"] = cand
            if row["name"] in live_map:
                live_map[row["name"]].update(head=cand["head"], playable=cand["playable"])
        mine = sorted((h for h in handoffs if h.get("milestone") == row["name"]), key=lambda h: h.get("at", ""))
        if mine:
            current = bool(cand and cand["playable"] and cand["sha"] == mine[-1]["sha"])
            # an earlier build is kept for reference only while its milestone is open and approved: a finished milestone or
            # one with no active mandate has nothing newer coming, so "superseded" there is noise (2026-11-25)
            row["handoff"] = {**mine[-1], "current": current,
                              "show": current or bool(m and live and not row.get("finished"))}
            if current:
                builds.append({"milestone": row["name"], "sha": mine[-1]["sha"]})
        notes = [e for e in feedback if e.get("milestone") == row["name"]][-5:]
        if notes:
            row["feedback"] = [{k: e.get(k) for k in ("text", "by", "at", "correction", "refused")} for e in notes]
        out.append(row)
    return out, limits, builds, live_map


def _vendor_order(cfg, vendors) -> list[str]:
    ordered = [v for v in (cfg.prefer or []) if v in vendors]
    return ordered + sorted(v for v in vendors if v not in ordered)


def _snapshot(control, claim: dict) -> dict:
    """Usage of a running task from the latest heartbeat copy of its ledger."""
    d = control.root / "runs" / key_path(claim["key"]) / claim["run_id"]
    st, card = read_json(d / "state.json", {}) or {}, (read_json(d / "card.json", {}) or {}).get("card", {})
    budget = card.get("budget", {})
    minutes = round((now() - parse_iso(st["started_at"])).total_seconds() / 60, 1) if st.get("started_at") else None
    used = {"minutes": minutes, "tool_calls": st.get("tool_calls"), "tokens": st.get("tokens")}
    is_job = claim.get("vendor", "").startswith("job:")
    meters = []
    for m in (("minutes",) if is_job else METERS):
        cap = budget.get(m)
        pct = _pct(used[m] or 0, cap) if used[m] is not None else None
        meters.append({"metric": m, "used": used[m], "budget": cap, "percent": pct,
                       "warn": pct is not None and pct >= WARN_AT * 100})
    return {"meters": meters, "snapshot": bool(st)}


def session_url(session: str | None) -> str | None:
    """Where a person can watch a cloud session: Managed Agents (sesn_) in the Console, Claude Code (session_) on claude.ai."""
    if not session:
        return None
    if session.startswith("https://"):
        return session
    if session.startswith("sesn_"):
        return f"https://platform.claude.com/workspaces/default/sessions/{session}"
    if session.startswith("session_"):
        return f"https://claude.ai/code/{session}"
    return None


def _run_session(run_dir: Path) -> str | None:
    """The cloud session a run used, from its ledger (recorded when the session started)."""
    try:
        lines = (run_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if '"cloud_session"' in line:
            try:
                return json.loads(line).get("session")
            except ValueError:
                continue
    return None


def _vendor_family(cfg, vendor: str) -> str:
    a = (cfg.adapters or {}).get(vendor) or {}
    kind = a.get("kind") or vendor
    if kind == "managed":
        return "claude"
    if kind == "cloud":
        return a.get("family") or "claude"
    return kind if kind in ("claude", "codex") else vendor


def _cards_needing(cfg, vendor: str, issues: list, cards: dict, others: set) -> list[str]:
    """Open cards a cap on this vendor holds up: the ones that name it (`requires.agent`), and the ones it could
    run that no other vendor on a live machine (`others`, not itself near its cap) can take instead. A capped
    vendor nothing waits on (claude-managed off by a $1 cap while codex and claude work) holds nothing up."""
    fam = _vendor_family(cfg, vendor)
    out = []
    for i in issues:
        card = cards.get(i.key)
        if i.closed or card is None or i.state in ("merged", "done", "cancelled", "superseded", "accepted", "verified"):
            continue
        want = getattr(card.requires, "agent", "any")
        if want == vendor:
            out.append(i.key)
        elif want == "any" and not others:
            out.append(i.key)
        elif want == fam and not any(_vendor_family(cfg, o) == fam for o in others):
            out.append(i.key)
    return out


def _other_vendors(cfg, workers: list, vendor: str, capped: set) -> set:
    return {v for w in workers if w.get("status") == "up" for v in w.get("vendors") or []} - capped - {vendor}


def _cap_note(cfg, vendor: str, percent) -> str:
    """The plain words for a cap that holds nothing up: what happens next, not a warning."""
    kind = ((cfg.adapters or {}).get(vendor) or {}).get("kind")
    where = "cloud worker" if kind in ("cloud", "managed") else "vendor"
    state = "off by your cap" if (percent or 0) >= 100 else f"at {percent}% of your cap"
    return f"{vendor}: {where} {state}, nothing waits on it"


def _cloud_view(cfg, control, claims, results, lead_runs, month, by_key, workers, cards=None, issues=None,
                capped=frozenset()) -> dict | None:
    """Cloud agents at a glance: what runs now (with a link to watch it), what ran recently, spend against caps."""
    vendors = [v for v, a in (cfg.adapters or {}).items() if (a or {}).get("kind") in ("cloud", "managed")]
    if not vendors:
        return None
    title = lambda k: by_key[k].title if k in by_key else ""
    running = []
    for c in claims:
        if c.get("vendor") not in vendors:
            continue
        d = control.root / "runs" / key_path(c["key"]) / c["run_id"]
        st = read_json(d / "state.json", {}) or {}
        session = _run_session(d)
        minutes = round((now() - parse_iso(st["started_at"])).total_seconds() / 60, 1) if st.get("started_at") else None
        running.append({"key": c["key"], "title": title(c["key"]), "vendor": c["vendor"], "host": c.get("worker"),
                        "session": session, "url": session_url(session), "minutes": minutes, "usd": st.get("usd")})
    recent = []
    for r in results:
        if r.get("vendor") in vendors and r.get("finished_at"):
            session = _run_session(control.root / "runs" / key_path(r["key"]) / r["run_id"])
            recent.append({"key": r["key"], "title": title(r["key"]), "vendor": r["vendor"], "role": "task",
                           "state": r.get("state"), "ok": r.get("ok"), "usd": r.get("cost_usd"), "at": r["finished_at"],
                           "billing": r.get("billing") or money.billing(cfg, r.get("vendor")),
                           "session": session, "url": session_url(session)})
    for r in lead_runs:
        if r.get("vendor") in vendors and r.get("finished_at"):
            recent.append({"key": r["key"], "title": title(r["key"]), "vendor": r["vendor"],
                           "role": (r.get("role") or "lead").replace("lead-", "lead "), "state": "done", "ok": True,
                           "usd": r.get("cost_usd"), "at": r["finished_at"], "session": r.get("session"),
                           "billing": r.get("billing") or money.billing(cfg, r.get("vendor")),
                           "url": session_url(r.get("session"))})
    since = now() - timedelta(days=CLOUD_RECENT_DAYS)     # older sessions are history, not something to look at
    recent = [x for x in recent if parse_iso(x["at"]) >= since]
    recent.sort(key=lambda x: x["at"], reverse=True)
    slots = sum(w.get("cloud_slots", 0) for w in workers if w.get("status") == "up")
    def cap_view(v: str) -> dict:
        cap = (cfg.monthly_usd or {}).get(v)
        pct = _pct(month.get(v, 0.0), cap)
        if not cap or pct is None or pct < WARN_AT * 100 or \
                _cards_needing(cfg, v, issues or [], cards or {}, _other_vendors(cfg, workers, v, set(capped))):
            return {}
        return {"cap_note": _cap_note(cfg, v, pct), "cap_intended": True}
    rows = [{"vendor": v, "kind": cfg.adapters[v].get("kind"), "usd_month": round(month.get(v, 0.0), 2),
             "cap": (cfg.monthly_usd or {}).get(v), "billing": money.billing(cfg, v),
             "reported": money.reports_cost(cfg, v), **cap_view(v)} for v in vendors]
    # 2026-11-25: nothing running or queued: the panel is one line (spend against the cap, and why a vendor is off), not
    # eight slots, a KPI card per vendor and an empty table
    queued = [i.key for i in issues or [] if i.state == "ready" and not i.closed and cards and cards.get(i.key)
              and getattr(cards[i.key].requires, "agent", None) in vendors]
    idle = not running and not queued
    spent = " · ".join(f"{r['vendor']} ${r['usd_month']:.2f}" + (f" of ${r['cap']:g} this month" if r["cap"] else " this month")
                       + (f" ({r['cap_note']})" if r.get("cap_note") else "") for r in rows)
    return {"vendors": rows, "running": running, "recent": recent[:12], "slots_total": slots, "slots_used": len(running),
            "queued": len(queued), "idle": idle, "summary": "No cloud run is running or queued · " + spent if idle else ""}



def _own_pools(w: dict, users) -> list[dict]:
    """A worker's vendor pools besides agent and cloud (`[adapters.<name>] slot`, #102), with what holds them."""
    from .why import own_pools
    out = []
    for p in own_pools(w):
        try:
            total = int((w.get("slots") or {}).get(p) or 0)
        except (TypeError, ValueError):
            total = 0
        out.append({"name": p, "total": total, "vendors": list((w.get("pools") or {}).get(p) or []),
                    "used": sum(1 for u in users or [] if u.get("slot") == p)})
    return out

def human_kind(title: str, card) -> str:
    """What a person's own card asks of them, from its words (a card has no field for it): a play-check (play the
    build and say how it feels), a decision, or work at a particular machine. Anything else is plain `todo`."""
    text = f"{title} {getattr(card, 'goal', '') or ''}".lower()
    req = getattr(card, "requires", None)
    if "play-check" in text or "playcheck" in text or "playtest" in text or "play check" in text:
        return "play"
    if re.search(r"\b(decide|decision|choose|pick between|sign off on)\b", text):
        return "decision"
    if req is not None and (req.caps or req.host):
        return "machine"
    return "todo"


def _clip_text(text: str | None, n: int) -> str:
    one = " ".join(str(text or "").split())
    return one if len(one) <= n else one[:n - 1].rstrip() + "…"


def build_state(cfg, queue, control, repo: str | None = None, root: int | None = None, days: int = 7,
                remote: "_Remote | None" = None) -> dict:
    """Pure state builder (no server): the dict behind /api/state.

    `remote` (the server passes one) bounds every network read (the control repo's fetch, GitHub listings) by a
    deadline and keeps its last good answer, so a slow network makes the state older, never the build endless."""
    net = remote or _Remote(timeout=None)
    warnings: list[str] = []
    # a read: it never waits for or resets the worker's clone (#71); its buttons refresh through their transactions
    net.call("control", getattr(control, "read_refresh", control.refresh), None, max_age=net.control_fresh_s,
             warnings=warnings, strict=remote is None)
    if isinstance(getattr(control, "read_note", None), str):
        warnings.append(control.read_note)
    config.reload_shared(cfg)          # 2026-11-25: team.toml was read once at start, so a team's lead and the milestones went stale
    t = now()
    claims = [c for c in control.claims() if not c["expired"]]
    results = control.results()
    latest = _latest_by_key(results)
    recs = {r.get("key"): r for r in task_state.all_tasks(control.root)}
    lead_runs = control.lead_runs()
    if remote is not None:       # the task page reads these instead of walking runs/ again on every click (#117)
        remote._store("runs", {"results": results, "lead_runs": lead_runs, "recs": recs})
    spend_today, month = control.spend(), control.spend_usd_month()

    # -- workers
    workers, disk_alerts = [], []
    for w in control.workers():
        if not w:
            continue
        age = (t - parse_iso(w["heartbeat"])).total_seconds()
        silent = config.worker_silent(cfg, w)
        from .why import slot_users, slots_line, why_age
        users = slot_users(w)
        if users is None:                        # a worker from before slot users: count its build claims
            used = sum(1 for c in claims if c["worker"] == w["host"] and not c.get("vendor", "").startswith("job:")
                       and c.get("vendor") != "requeue")
        else:                                    # builds and the reviews that hold a slot once a build submitted
            used = sum(1 for u in users if u.get("slot") == "agent")
        total_agent = (w.get("slots") or {}).get("agent")
        # 2026-11-25: "3 / 2". A review of a submitted build is tagged "agent" when every review slot is taken, and may start
        # while builds hold both agent slots; the heartbeat then lists 3 users for 2 slots. Show the slots as full, never
        # over, and the reviews running beyond them (plus those in review slots) on their own.
        over = max(0, used - int(total_agent)) if total_agent is not None else 0
        review_used = (sum(1 for u in users if u.get("slot") == "review") if users is not None else 0) + over
        used -= over
        disk = (w.get("load") or {}).get("free_disk_gb")
        disk_floor = float(getattr(cfg, "min_free_disk_gb", 0) or 0)
        if not silent and disk is not None and disk_floor and disk < disk_floor:
            disk_alerts.append({"label": "Disk low", "title": f"{w['host']} has {disk}GB free",
                                "why": f"under min_free_disk_gb ({disk_floor:g}GB): it claims nothing until space is freed",
                                "cmd": "work doctor"})
        if not silent and w.get("busy_no_claim"):
            disk_alerts.append({"label": "Host busy", "title": f"{w['host']} is busy with no claim",
                                "why": f"cpu {(w.get('load') or {}).get('cpu_percent')}% while Workcard runs nothing there: "
                                       "something else, or a leftover of a crashed run, holds the machine, so it claims "
                                       "no work. A worker that starts kills what earlier runs of its home left running.",
                                "cmd": None})
        workers.append({"host": w["host"], "vendors": w.get("vendors", []), "agent_slots_used": used,
                        "free_disk_gb": disk,
                        "cloud_slots": int((w.get("slots") or {}).get("cloud") or 0),
                        "agent_slots_total": total_agent, "paused": bool(w.get("paused")),
                        "version": w.get("version"), "commit": w.get("commit"), "caps": w.get("caps") or [],
                        "paused_reason": w.get("paused_reason"), "heartbeat": w.get("heartbeat"),
                        "review_slots_used": review_used, "review_overflow": over,
                        "slot_users": [] if silent or users is None else
                        [{k: u.get(k) for k in ("key", "kind", "slot", "vendor")} for u in users],
                        "slots_text": "" if silent else slots_line(w),
                        "review_slots_total": int((w.get("slots") or {}).get("review") or 0),
                        # each vendor's own pool (#102), e.g. [{"name": "api", "used": 1, "total": 2, "vendors": [...]}]
                        "pools": [] if silent else _own_pools(w, users),
                        "suspect": dict(w.get("suspect") or {}),     # {cap: why} (suspect.py, #68)
                        "why_at": w.get("why_at"), "why_age": "" if silent else why_age(w),
                        "team_paused": bool(w.get("team_paused")),
                        "status": "silent" if silent else ("paused" if w.get("paused") or w.get("team_paused") else "up"),
                        "silent_minutes": int(age // 60) if silent else 0,
                        "idle": "" if silent else _clip(w.get("idle"), 300),
                        "unavailable": {v: _clip(m, 160) for v, m in (w.get("unavailable") or {}).items()},
                        "why": {} if silent else {k: _clip(m, 300) for k, m in (w.get("why") or {}).items()}})

    # -- issues
    repos = [cfg.repo(repo)] if repo else cfg.repos
    issues = []
    for r in repos:
        issues += net.call(f"issues {r.name}", lambda name=r.name: queue.list(name), [], warnings=warnings) or []
    by_key = {i.key: i for i in issues}
    cards = forecast.cards_for(issues)            # milestones set on GitHub count, inherited down the tree
    # what the board shows and counts: a correction also takes the milestone of the card it corrects (never written back)
    shown_cards = forecast.cards_for(issues, corrections=True)
    gh_milestones = []
    for r in repos:                                 # no gh access: the Workcard-only view still works
        rows = net.call(f"milestones {r.name}", lambda name=r.name: queue.milestones(name), [],
                        max_age=net.milestones_fresh_s, warnings=warnings, quiet=True) or []
        gh_milestones += [{**m, "repo": r.name} for m in rows]
    by_repo: dict[str, list] = {}
    for i in issues:
        by_repo.setdefault(i.repo, []).append(i)
    kids_by_key = {}                                  # issue numbers repeat across repos: index per repo
    for name, group in by_repo.items():
        for n, children in _index(group)[1].items():
            kids_by_key[f"{name}#{n}"] = children

    def leaves_under(i) -> list:
        nodes, stack, seen = [], list(kids_by_key.get(i.key, [])), {i.key}
        while stack:                                   # planner.descendants, on the index built once above
            x = stack.pop(0)
            if x.key in seen:
                continue
            seen.add(x.key)
            nodes.append(x)
            stack.extend(kids_by_key.get(x.key, []))
        return [x for x in nodes or [i] if not kids_by_key.get(x.key) and cards.get(x.key) and cards[x.key].claimable]

    # cancelled and superseded cards are no work (milestone_counts does the same): left in, "Shipped 435 of 598" read as 27% unfinished for good
    all_leaves = [i for i in issues if not kids_by_key.get(i.key) and cards.get(i.key) and cards[i.key].claimable
                  and i.state not in forecast.DEAD]
    caps_tokens = sum((cfg.daily_tokens or {}).values()) or None
    caps_usd = sum(c for v, c in (cfg.monthly_usd or {}).items() if money.billing(cfg, v) == money.API) or None
    money_month = money.split(cfg, month)
    usd_month = money_month["billed"]                 # billed only: a plan's list-price equivalent is not spend
    kpis = {
        "leaves_done": sum(i.finished for i in all_leaves), "leaves_total": len(all_leaves),
        "first_try_pass_rate": _first_try_pass_rate(results),
        "tokens_today": sum(spend_today.values()), "tokens_cap": caps_tokens,
        "usd_month": usd_month, "usd_cap": caps_usd, "usd_reported": round(sum(month.values()), 2),
        "usd_equivalent": money_month["equivalent"], "usd_by_vendor": money_month["by_vendor"],
    }

    # -- needs you
    needs = {"blocked": [], "backstop": [], "review_count": 0, "awaiting_approval": [], "near_cap": [], "alerts": [],
             "waiting_on_correction": [], "questions": []}
    needs["alerts"] += disk_alerts
    team_pause = control.team_paused() if hasattr(control, "team_paused") else None
    if team_pause:
        needs["alerts"].append({"label": "Team paused", "title": f"Every worker is paused by {team_pause.get('by')}",
                                "why": (team_pause.get("reason") or "running tasks finish; nothing new starts")
                                + f" (since {team_pause.get('at')})", "cmd": "work resume --all"})
    for i in issues:
        if i.closed:
            continue
        asked = questions.open_question(recs.get(i.key)) if i.state == "blocked" else None
        if asked:                                    # waits for an answer, not for a fix (questions.py)
            needs["questions"].append({"key": i.key, "title": i.title, "question": asked["question"],
                                       "options": asked.get("options") or [], "context": asked.get("context") or ""})
        elif i.state == "blocked":
            res = latest.get(i.key, {})
            failing = next((a["cmd"] for a in res.get("acceptance", []) if not a.get("ok")), None)
            needs["blocked"].append({"key": i.key, "title": i.title, "failing_cmd": failing})
        if i.state == "planned":
            waiting = [k for k in kids_by_key.get(i.key, []) if k.state == "proposed"]
            if waiting:
                needs["awaiting_approval"].append({"key": i.key, "title": i.title, "proposed": len(waiting)})
    for key, res in latest.items():
        if res.get("backstop") and key in by_key and _open_work(by_key[key]):
            needs["backstop"].append({"key": key, "title": by_key[key].title, "run_id": res.get("run_id")})
    needs["cap_info"] = []
    near = []
    for v, cap in (cfg.daily_tokens or {}).items():
        if cap and spend_today.get(v, 0) >= WARN_AT * cap:
            near.append({"vendor": v, "kind": "daily tokens", "percent": _pct(spend_today.get(v, 0), cap)})
    for v, cap in (cfg.monthly_usd or {}).items():
        if cap and month.get(v, 0) >= WARN_AT * cap:
            near.append({"vendor": v, "kind": "monthly usd" if money.billing(cfg, v) == money.API
                         else "monthly usd (plan list-price equivalent)", "percent": _pct(month.get(v, 0), cap)})
    capped = {c["vendor"] for c in near}
    for c in near:
        waiting = _cards_needing(cfg, c["vendor"], issues, cards, _other_vendors(cfg, workers, c["vendor"], capped))
        if waiting:
            needs["near_cap"].append({**c, "waiting": waiting[:5]})
        else:                                     # a deliberate cap (claude-managed at $1, cloud off): nothing waits
            needs["cap_info"].append({**c, "note": _cap_note(cfg, c["vendor"], c["percent"])})

    # -- running now: builds, review sessions and free slots, one row each, by machine (taskgraph.py)
    from . import taskgraph
    running = taskgraph.running_view(cfg, control.root, claims, recs, by_key, control.workers(),
                                     snapshot=lambda c: _snapshot(control, c), t=t,
                                     lead_minutes=float((getattr(cfg, "studio", None) or {}).get("lead_minutes") or 15))

    # -- feature progress
    # 2026-11-25: every parent ever filed was a row (hundreds, cancelled ones as "0 / 0 done", each auto-filed correction as
    # a feature). Now: a correction is never a row (its leaves count inside the card it corrects), a feature with open
    # work is shown, and finished or cancelled ones are a collapsed count.
    origins = forecast.correction_origins(issues, cards)
    corrected: dict[str, list] = {}
    for k, orig in origins.items():
        corrected.setdefault(orig, []).append(by_key[k])
    dead = lambda x: x.state in forecast.DEAD
    def counted(i) -> list:
        """leaves under i, plus the corrections of every card in that tree, minus cancelled and superseded ones"""
        lv, seen = [], set()
        for x in leaves_under(i):
            for y in [x, *corrected.get(x.key, [])]:
                if y.key not in seen:
                    seen.add(y.key)
                    lv.append(y)
        return [x for x in lv if not dead(x)]
    if root is not None:
        roots = [i for i in issues if i.number == root and (not repo or i.repo == repo)]
    else:
        roots = [i for i in issues if cards.get(i.key) and cards[i.key].parent is None and i.key not in origins
                 and (i.state == "planned" or cards[i.key].size == "epic")]
    features, features_done = [], []
    for r_issue in sorted(roots, key=lambda i: (i.repo, i.number)):
        children = []
        for ch in sorted(kids_by_key.get(r_issue.key, []), key=lambda i: i.number):
            if ch.key in origins:
                continue
            lv = counted(ch)
            if dead(ch) and not lv:
                continue
            children.append({"key": ch.key, "title": ch.title, "state": ch.state, "size": cards[ch.key].size if cards.get(ch.key) else "?",
                             "done": sum(x.finished for x in lv), "total": len(lv)})
        lv = counted(r_issue)
        row = {"key": r_issue.key, "title": r_issue.title, "state": r_issue.state,
               "done": sum(x.finished for x in lv), "total": len(lv), "children": children}
        is_open = not dead(r_issue) and not r_issue.closed and any(not x.finished for x in lv)
        (features if is_open or root is not None else features_done).append(row)
    features_done = [{k: v for k, v in f.items() if k != "children"} for f in reversed(features_done)]
    features_closed = {"count": len(features_done), "rows": features_done[:100]}

    # -- spend, last `days` days
    dates = [(t - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days - 1, -1, -1)]
    per_day = {d: control.spend(d) for d in dates}
    vendors = _vendor_order(cfg, {v for s in per_day.values() for v in s} | set(spend_today))
    spend = {"dates": dates, "vendors": vendors,
             "series": {v: [per_day[d].get(v, 0) for d in dates] for v in vendors}}

    # -- production, build & QA, assets
    slots_up = sum((w["agent_slots_total"] or 0) + sum(p["total"] for p in w.get("pools") or [])
                   for w in workers if w["status"] == "up")      # agent slots and each vendor's own pool (#102)
    capacity = slots_up or 1
    milestone_rows, mandate_needs, ready_builds, live_mandates = _with_mandates(
        _classify(cfg, _with_github(forecast.forecast(cfg, issues, results, capacity, github=gh_milestones), gh_milestones)),
        control.mandates(), issues, results, recs, control.handoffs(), control.feedback())
    needs["mandate"] = mandate_needs
    for row in milestone_rows:
        for w_ in (row.get("mandate") or {}).get("warnings") or []:
            needs["alerts"].append({"label": "Heads-up", "title": f"{row['name']}: {w_['detail']}",
                                    "why": "work continues as normal; at 100% Workcard starts no new card of this "
                                           "milestone until you raise the limit",
                                    "cmd": f'work mandate approve "{row["name"]}" --max-usd …'})
    needs["build"] = ready_builds
    from . import mandate as _mandate
    needs["corrections_waiting"] = [{"key": i.key, "title": i.title, "for": f"{i.repo}#{orig}"}
                                    for i, orig in _mandate.waiting_corrections(issues, cards)]
    # one rule (studio.review_needs) for what needs review, shared with the studio desk and `work status`: a mandate's
    # parts feed its candidate (you review the playable build); a card landing with its correction needs nothing
    review = studio.review_needs(cfg, issues, cards, recs, mandated=set(live_mandates))
    needs["review_count"] = len(review["need"])
    needs["waiting_on_correction"] = [{"key": k, "title": by_key[k].title, "correction": w["key"], "lands": w["lands"],
                                       "why": w["label"]} for k, w in sorted(review["waiting"].items()) if k in by_key]
    production = {
        "capacity": capacity,
        "milestones": milestone_rows,
        "burnup": _burnup(control.history(), skip=set(cfg.lanes or [])),      # a lane has no scope to burn up
        "critical_path": forecast.critical_path(issues),
        "costs": forecast.costs(issues, results, cfg),
    }
    build = _build_view(control.metric_series(), latest, by_key)
    assets = {"locks": sorted(control.locks(), key=lambda l: (l["repo"], l["pattern"])),
              "gallery": _gallery(results)}
    assets["empty"] = not assets["locks"] and not assets["gallery"]        # the page says so in one line

    lookup = lambda k: recs.get(k) or task_state.read(control.root, k)   # the records read once, not a locked read each
    behind = insights.cards_behind(issues, cards, recs)
    studio_state = studio_view(cfg, issues, cards, recs, results + lead_runs, claims, lookup,
                               usd_month, caps_usd, mandated=set(live_mandates), reported_usd=kpis["usd_reported"],
                               equivalent_month=kpis["usd_equivalent"], review=review, behind=behind)
    needs["director"] = len(studio_state["desk"]) if studio_state else 0
    if studio_state:
        needs["review_count"] = 0                  # the desk lists exactly what still needs you
    tasks = _tasks_view(issues, shown_cards, by_key, latest, claims, control, workers, live_mandates, recs, review["waits"])
    desk_keys = {d["key"] for d in studio_state["desk"] if d.get("key")} if studio_state else         {x["key"] for x in tasks if str(x.get("owner") or "").startswith("you")}
    ts_ = studio.teams(cfg)
    team_of = lambda i, c, rec: next((x.name for x in [ts_.get(rec.get("team") or "") or studio.team_for(cfg, i.labels, c)] if x), None)
    week = {v: sum(per_day[d].get(v, 0) for d in dates) for v in vendors}
    # 2026-11-25f: what the board adds beyond the plain state; every part reads what was loaded above, none calls GitHub
    extra = {
        "since": insights.since_events(insights.recent_events(control.root), by_key, shown_cards, recs, desk_keys, team_of, cfg.lanes or []),
        "health": {"main": insights.main_check(cfg, control.root), "machines": insights.machines(workers)},
        "scorecard": insights.scorecard(results, recs, cards, week),
        "plan_limits": insights.plan_limits(cfg, spend_today, per_day, month, t),
        "queue": insights.queue_estimate(issues, cards, results, slots_up),
        "traffic": insights.traffic(control.root),
        "followups": insights.followup_summary(control.root, by_key),
    }
    return {"generated_at": t.isoformat(timespec="seconds"), "repo": repo, "kpis": kpis, "workers": workers, "insights": extra,
            "needs_you": needs, "running": running, "features": features, "features_closed": features_closed, "spend": spend,
            "production": production, "build": build, "assets": assets, "studio": studio_state,
            "cloud": _cloud_view(cfg, control, claims, results, lead_runs, month, by_key, workers, cards, issues,
                                 frozenset(capped)),
            "tasks": tasks, "warnings": warnings}


def studio_view(cfg, issues, cards, recs, results, claims, lookup, usd_month, usd_cap, mandated=(),
                reported_usd=None, equivalent_month=None, review=None, behind=None) -> dict | None:
    """The studio at a glance: each team's work, its lead's decisions and its share of all reported cost,
    and the director's desk (what only you can sign off, with the rule that sent it there).

    Money is never mixed (money.py): `usd_month` is billed (API key, Managed Agents) and counts against caps;
    `equivalent_usd` is subscription usage at list price, not billed. A team's share is of both together (its share
    of the work's reported cost), labelled as such; its billed spend and plan usage are shown apart."""
    from . import studio
    ts = studio.teams(cfg)
    if not ts:
        return None
    if review is None:
        review = studio.review_needs(cfg, issues, cards, recs, mandated)
    waits, by_lead = review["waiting"], set(review["lead"])      # the same rule as needs_you and `work status`
    decide = lambda rec: studio.decision(cfg, rec, lookup, review["corrections"], review["dead"])
    month = now().strftime("%Y-%m")
    running = {c["key"] for c in claims if c.get("vendor") != "requeue"}
    rows = {tid: {"id": tid, "title": t.name, "mission": t.mission, "lead": t.lead, "accept": t.level,
                  "skills": t.skills, "lanes": t.lanes, "require_reviews": t.require_reviews, "owners": t.owners,
                  "counts": {k: 0 for k in ("running", "ready", "blocked", "with_lead", "with_director",
                                             "with_correction", "accepted_by_lead", "accepted_by_director", "merged")},
                  "usd_month": 0.0, "lead_queue": [], "recent": []} for tid, t in ts.items()}
    desk, unassigned, waiting = [], 0, []
    reruns = None
    for i in issues:
        card = cards.get(i.key)
        if card is None or i.closed and i.state not in ("merged", "done"):
            continue
        rec = recs.get(i.key) or {}
        team = ts.get(rec.get("team") or "") or studio.team_for(cfg, i.labels, card)
        st = rec.get("state") or i.state
        if st == "accepted" and rec.get("merge_failure"):
            reruns = reruns if reruns is not None else _reruns(issues, cards, recs)
            desk.append(_merge_row(i, rec, team, recs, reruns))
        last_triage = (rec.get("triage") or [{}])[-1]
        if st == "blocked" and last_triage.get("action") in ("split", "escalate") \
                and last_triage.get("generation") == rec.get("generation"):
            desk.append({"key": i.key, "title": i.title, "team": team.name if team else None, "risk": None,
                         "kind": "blocked", "why": f"blocked; the lead asks you to {'split it' if last_triage['action'] == 'split' else 'decide'}",
                         "reasons": [last_triage.get("note", "")[:600]], "sha": None, "lines": None, "files": None,
                         "pr": rec.get("pr"), "accept": f"work retry {i.key}"})
        if team is None:
            if st not in ("merged", "done", "cancelled", "superseded", None) and card.claimable:
                unassigned += 1
            if st == "verified":
                if i.key in waits:
                    waiting.append(_waiting_row(i, waits[i.key], None))
                else:
                    desk.append(_desk_row(i, rec, decide(rec), None))
            continue
        row, c = rows[team.id], rows[team.id]["counts"]
        if i.key in running or st == "claimed":
            c["running"] += 1
        elif st == "ready":
            c["ready"] += 1
        elif st == "blocked":
            c["blocked"] += 1
        elif st == "verified" and i.key in waits:     # lands with, or waits on, its correction: on no one's desk
            c["with_correction"] += 1
            waiting.append(_waiting_row(i, waits[i.key], team))
        elif st == "verified":
            d = decide(rec)
            if i.key in by_lead:
                c["with_lead"] += 1
                row["lead_queue"].append({"key": i.key, "title": i.title, "why": d["why"],
                                          "risk": (rec.get("risk") or {}).get("tier")})
            else:
                c["with_director"] += 1
                desk.append(_desk_row(i, rec, d, team))
        elif st in ("accepted", "merged"):
            by = (rec.get("accepted") or {}).get("by", "")
            c["accepted_by_lead" if by.startswith("lead:") else "accepted_by_director"] += 1
            if st == "merged":
                c["merged"] += 1
        if st in ("accepted", "merged", "verified", "blocked"):
            at = (rec.get("accepted") or {}).get("at") or (rec.get("verified") or {}).get("at") or ""
            by = (rec.get("accepted") or {}).get("by", "")
            row["recent"].append({"key": i.key, "title": i.title, "state": st, "at": at,
                                  "by": "lead" if by.startswith("lead:") else ("you" if by else "")})
    for r in results:
        tid = r.get("team")
        if tid in rows and str(r.get("finished_at", ""))[:7] == month and r.get("cost_usd"):
            billed = (r.get("billing") or money.billing(cfg, r.get("vendor"))) == money.API
            rows[tid]["usd_month" if billed else "equivalent_usd"] = \
                rows[tid].get("usd_month" if billed else "equivalent_usd", 0.0) + float(r["cost_usd"])
    for row in rows.values():
        row["usd_month"] = round(row.get("usd_month", 0.0), 2)
        row["equivalent_usd"] = round(row.get("equivalent_usd", 0.0), 2)
        row["reported_usd"] = round(row["usd_month"] + row["equivalent_usd"], 2)
    teams_usd = round(sum(row["usd_month"] for row in rows.values()), 2)
    teams_reported = round(sum(row["reported_usd"] for row in rows.values()), 2)
    total_usd = round(max(teams_reported, usd_month if reported_usd is None else reported_usd), 2)
    for row in rows.values():
        row["share"] = round(100 * row["reported_usd"] / total_usd) if total_usd else 0
        done = row["counts"]["accepted_by_lead"] + row["counts"]["accepted_by_director"]
        row["delivered"] = done
        row["usd_per_delivered"] = round(row["usd_month"] / done, 2) if done and row["usd_month"] else None
        row["equivalent_per_delivered"] = round(row["equivalent_usd"] / done, 2) if done and row["equivalent_usd"] else None
        row["recent"] = sorted(row["recent"], key=lambda x: x["at"], reverse=True)[:5]
    for key, orig in review.get("approve") or []:      # 2026-11-10b: a correction waiting for approval is on the desk
        i = next((x for x in issues if x.key == key), None)
        team = (ts.get(cards[key].team or "") or studio.team_for(cfg, i.labels, cards[key])) if i and cards.get(key) else None
        desk.append({"key": key, "title": i.title if i else key, "team": team.name if team else None, "risk": None,
                     "kind": "approve", "label": "Needs approval",
                     "why": f"correction for {orig} needs approval: no mandate covers it, so nothing runs it until you "
                            "approve it", "reasons": [], "sha": None, "lines": None, "files": None, "pr": None,
                     "accept": f"work approve {key}", "noActs": True})
    from . import people
    by_name, show = {t.name: t for t in ts.values()}, people.configured(cfg)
    for row in desk:       # 2026-11-27: who the row waits for (decision's waits_for; else the team's owners, else the director)
        if not row.get("waits_for"):
            team = by_name.get(row.get("team") or "")
            row["waits_for"] = list(team.owners) if team is not None and team.owners else people.directors(cfg)
        row["show_waits"] = show
    rank = {"high": 0, "medium": 1, "low": 2, None: 3}
    for row in desk:       # 2026-11-25f: how long it has waited for a person, and how many open cards wait behind it
        row["behind"] = (behind or {}).get(row["key"], 0)
        row["waiting_since"] = insights.waiting_since(recs.get(row["key"]) or {}, row.get("why") or "")             if row.get("kind") in (None, "blocked", "merge") else None
    desk.sort(key=lambda x: (x.get("kind") in ("merge", "blocked"), -x["behind"], x["waiting_since"] or "9", rank.get(x["risk"]), x["key"]))
    # plans waiting for the director: milestones with proposed tasks and no active approval
    # 2026-11-26: a collecting card (`Follow-ups: ...`) is never released by an approval, so it is not a plan the
    # director can start: shown as a tile with "Approve and start", the button did nothing. Its open notes are counted
    # in `notes_to_plan` instead, which the page shows as one quiet line with no button.
    from . import followups
    plans: dict[str, dict] = {}
    notes_to_plan = {"cards": 0, "notes": 0}
    yours: list[dict] = []                 # proposed work only a person can do (requires.agent: human): a list, no button
    for i in issues:
        c = cards.get(i.key)
        if c is not None and not i.closed and followups.is_collecting(i):
            if i.state == "proposed":
                notes_to_plan["cards"] += 1
                notes_to_plan["notes"] += (i.body or "").count("- [ ]")
            continue
        if c is not None and not i.closed and i.state == "proposed" and (c.requires.agent or "").lower() == "human":
            t = ts.get(c.team or "") or studio.team_for(cfg, i.labels, c)
            yours.append({"key": i.key, "title": i.title, "kind": human_kind(i.title, c),
                          "team": t.name if t else None, "goal": _clip_text(c.goal, 220), "waiting_since": i.created_at})
            continue                                              # approving it would hand a person's task to an agent
        if c is None or i.closed or not c.milestone or c.milestone in mandated:
            continue
        p = plans.setdefault(c.milestone, {"milestone": c.milestone, "tasks": 0, "teams": {}, "root": None})
        if i.title.startswith("Milestone: ") and i.title[len("Milestone: "):] == c.milestone:
            p["root"] = i.key
        if i.state == "proposed" and c.claimable:
            p["tasks"] += 1
            t = ts.get(c.team or "") or studio.team_for(cfg, i.labels, c)
            name = t.name if t else "no team"
            p["teams"][name] = p["teams"].get(name, 0) + 1
    st_ = studio.studio(cfg)
    return {"name": st_.get("name") or "Studio", "repos": len({i.repo for i in issues}) or 1,
            "plans": [p for p in plans.values() if p["tasks"]], "notes_to_plan": notes_to_plan, "yours": yours,
            "team_ids": [{"id": tid, "title": t.name, "lead": bool(t.lead)} for tid, t in ts.items()], "director": ", ".join(people.directors(cfg)),
            "people": people.configured(cfg), "coordinators": people.coordinators(cfg),
            "viewer": people.whoami(cfg) if people.configured(cfg) else None,
            "teams": list(rows.values()), "desk": desk, "unassigned": unassigned,
            "waiting_on_correction": sorted(waiting, key=lambda x: x["key"]),
            "pool": _pool(rows, usd_month, usd_cap, total_usd, teams_usd, teams_reported, equivalent_month)}


def _pool(rows: dict, usd_month: float, usd_cap, total_usd: float, teams_usd: float, teams_reported: float,
          equivalent_month: float | None) -> dict:
    """The studio's money: billed and plan usage each as max(the month's spend files, what teams account for), and
    the part no team accounts for split the same way (money.py: never mixed)."""
    teams_eq = round(sum(row["equivalent_usd"] for row in rows.values()), 2)
    billed = round(max(usd_month or 0.0, teams_usd), 2)
    equivalent = round(max(equivalent_month or 0.0, teams_eq), 2)
    return {"usd_month": usd_month, "usd_cap": usd_cap, "total_usd": total_usd, "teams_usd": teams_usd,
            "equivalent_usd": equivalent if equivalent_month is not None else teams_eq,
            "billed_total": billed,
            "unattributed_usd": round(max(total_usd - teams_reported, 0.0), 2),
            "billed_unattributed": round(max(billed - teams_usd, 0.0), 2),
            "equivalent_unattributed": round(max(equivalent - teams_eq, 0.0), 2) if equivalent_month is not None else 0.0}


def _reruns(issues: list, cards: dict, recs: dict) -> dict:
    """{key: live merge fix that brings it onto the new base}: a fix that was cancelled and filed again (#890's fix
    re-run as #905) is found by what it integrates, not by the old fix key the failure still names."""
    from .mergeq import FIX_MARK
    out = {}
    for i in issues:
        card = cards.get(i.key)
        if i.closed or card is None or not card.integrates or FIX_MARK not in (i.body or ""):
            continue                                   # only the queue's own merge fixes
        if (recs.get(i.key) or {}).get("state") in task_state.RELEASES_HOLDS:
            continue
        for n in card.integrates:
            out.setdefault(f"{i.repo}#{n}", i.key)
    return out


def _merge_row(i, rec, team, recs: dict | None = None, reruns: dict | None = None) -> dict:
    """An accepted card the merge queue has not landed yet. Most of these are on their way (a fix re-runs it on the
    new main, or it waits for a sibling to land) and say so in plain words; only one that needs a person is a
    problem ("Won't merge")."""
    f = rec["merge_failure"]
    fix = f.get("fix")
    recs, reruns = recs or {}, reruns or {}
    short = lambda k: "#" + str(k).rpartition("#")[2]
    fix_state = (recs.get(fix) or {}).get("state") if fix else None
    fix_live = bool(fix) and fix_state not in task_state.RELEASES_HOLDS
    rerun = reruns.get(i.key)
    if f.get("needs_person"):
        kind, why = "merge", f"needs you: it does not merge onto main ({f.get('detail')}); {f['needs_person']}"
    elif fix and f.get("waits_for") and fix_live:
        kind, why = "merging", f"waits for {short(fix)} to land on main, then merges on the new main by itself"
    elif fix and fix_live:
        kind, why = "merging", f"re-running on the new main as {short(fix)}" + (f" ({fix_state})" if fix_state else "")
    elif rerun:
        kind, why = "merging", (f"re-running on the new main as {short(rerun)}"
                                + (f" ({short(fix)} was {fix_state} and replaced)" if fix else ""))
    elif fix:
        kind, why = "merging", f"its fix {short(fix)} was {fix_state}; the merge queue files a new one on its next pass"
    else:
        kind, why = "merging", f"did not merge yet ({f.get('detail')}); it retries by itself when main moves"
    return {"key": i.key, "title": i.title, "team": team.name if team else None, "risk": None, "kind": kind,
            "reasons": [x for x in (f.get("detail"), f.get("output", "")[:300]) if x],
            "sha": (rec.get("accepted") or {}).get("sha"), "why": why, "lines": None, "files": None, "pr": rec.get("pr"), "accept": None}


def _waiting_row(i, wait, team) -> dict:
    """A verified card that lands with, or waits on, its correction: shown, never counted as needing review."""
    return {"key": i.key, "title": i.title, "team": team.name if team else None, "why": wait["label"],
            "correction": wait["key"], "lands": wait["lands"]}


def _desk_row(i, rec, d, team) -> dict:
    from . import state
    v = rec.get("verified") or {}
    rk = rec.get("risk") or {}
    defects = [state.defect_line(x) for x in state.open_defects(rec)]
    followups = [_followup_line(x) for x in state.current_followups(rec)]
    override = " --override-defect" if defects else ""
    same = [f"same-vendor review: {r.get('role')} by {r.get('by')}, and {r.get('built_by')} built this commit "
            "(no other vendor could review it)" for r in rec.get("reviews") or []
            if r.get("same_vendor") and r.get("sha") == v.get("sha")]
    return {"key": i.key, "title": i.title, "team": team.name if team else None, "risk": rk.get("tier"),
            "reasons": [f"OPEN DEFECT: {x}" for x in defects] + followups + same + (rk.get("reasons") or []), "why": d.get("why"),
            "sha": v.get("sha"), "lines": rk.get("lines"), "files": rk.get("files"), "pr": rec.get("pr"),
            "defects": defects, "label": "Open defect" if defects else None, "waits_for": list(d.get("waits_for") or []),
            "accept": f"work accept {i.key} --sha {v['sha']}{override}" if v.get("sha") else None}


def _followup_line(r: dict) -> str:
    """`visual review by director: passed with follow-up #812`: a pass that left a finding open, kept in view."""
    return f"{r.get('role')} review by {r.get('by')}: {task_state.verdict_text({**r, 'verdict': 'pass-with-followup'})}"


IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")


def _burnup(history: list[dict], skip=()) -> dict:
    """{milestone: {"dates": [...], "scope": [...], "done": [...]}} from daily snapshots."""
    out: dict[str, dict] = {}
    for h in history:
        for name, c in (h.get("milestones") or {}).items():
            if name in skip:
                continue
            row = out.setdefault(name, {"dates": [], "scope": [], "done": []})
            row["dates"].append(h["date"])
            row["scope"].append(c.get("scope", 0))
            row["done"].append(c.get("done", 0))
    return out


def _build_view(series: dict, latest: dict, by_key: dict, keep: int = 30) -> dict:
    """Per trend: recent points and, per metric, its latest budget; plus recent failed gates."""
    out = []
    for name, records in sorted(series.items()):
        recent = records[-keep:]
        if not recent:
            continue
        rules = {}
        for rec in recent:
            for c in rec.get("checks", []):
                rules[c["metric"]] = c["rule"]
        names = sorted({m for rec in recent for m in rec.get("values", {})})
        if names == ["exit_code"]:           # a job card's 0 or 1, one run each: not a trend (the failed gates list still shows it)
            continue
        out.append({"name": name, "ok": recent[-1].get("ok", True), "at": recent[-1].get("at"),
                    "runs": len(records), "rules": rules,
                    "metrics": {m: [{"at": r.get("at"), "run_id": r.get("run_id"), "value": r.get("values", {}).get(m),
                                     "ok": next((c["ok"] for c in r.get("checks", []) if c["metric"] == m), True)}
                                    for r in recent] for m in names}})
    failing = []
    for key, r in sorted(latest.items(), key=lambda kv: kv[1].get("finished_at") or "", reverse=True):
        bad = [c for c in r.get("metric_checks") or [] if not c.get("ok")]
        if bad:
            failing.append({"key": key, "title": by_key[key].title if key in by_key else "", "run_id": r.get("run_id"),
                            "checks": bad})
    return {"series": out, "failing": failing[:10]}


def _gallery(results: list[dict], limit: int = 24) -> list[dict]:
    """Images recorded as run artifacts, newest first. `ref` is a URL or a local path; the server
    serves local ones only from allowed folders and never sends the path itself."""
    out = []
    for r in sorted(results, key=lambda r: r.get("finished_at") or "", reverse=True):
        for ref in r.get("artifacts") or []:
            if str(ref).lower().endswith(IMAGE_EXT):
                out.append({"key": r.get("key"), "run_id": r.get("run_id"), "ref": str(ref),
                            "name": str(ref).replace("\\", "/").rsplit("/", 1)[-1], "ok": r.get("ok")})
    return out[:limit]


# -- server ----------------------------------------------------------------------------------------
class _Remote:
    """Network reads for one state build: the control repo's fetch and the GitHub listings. With a `timeout`, each
    runs on its own thread and the build waits at most that long: a read that has not answered keeps going in the
    background (its answer is kept for the next build) and this build uses the last good answer and says so. A hung
    fetch or `gh api` call makes the dashboard older, never frozen. Without a timeout (build_state called directly)
    each read runs inline, as before."""

    def __init__(self, timeout: float | None = 20.0, control_fresh_s: float = 0.0, milestones_fresh_s: float = 0.0):
        self.timeout = timeout
        self.control_fresh_s = control_fresh_s          # a fetch this recent is not repeated
        self.milestones_fresh_s = milestones_fresh_s    # GitHub milestones change rarely: reuse them this long
        self.lock = threading.Lock()
        self.last: dict[str, object] = {}
        self.errors: dict[str, str] = {}            # why a key has no (fresh) answer: the last failure or timeout, per key
        self.at: dict[str, float] = {}
        self.running: dict[str, tuple[threading.Thread, dict]] = {}

    def fresh(self, key: str) -> None:
        """`key` was just brought up to date some other way (an action's transaction fetched the control repo)."""
        with self.lock:
            self.at[key] = time.monotonic()

    def _store(self, key: str, value) -> None:
        with self.lock:
            self.last[key], self.at[key] = value, time.monotonic()
            self.errors.pop(key, None)

    def _run(self, key: str, fn, box: dict) -> None:
        try:
            box["value"] = fn()
            self._store(key, box["value"])
        except Exception as e:                          # reported by the build that waits for it
            box["error"] = e
        finally:
            with self.lock:
                if self.running.get(key, (None, None))[1] is box:
                    del self.running[key]

    def call(self, key: str, fn, default, max_age: float = 0.0, warnings: list | None = None, quiet: bool = False,
             strict: bool = False):
        with self.lock:
            if max_age and key in self.at and time.monotonic() - self.at[key] < max_age:
                return self.last.get(key, default)
            had = key in self.last
        note = (lambda msg: warnings.append(msg)) if warnings is not None and not quiet else (lambda msg: None)
        if self.timeout is None:
            try:
                value = fn()
            except Exception as e:
                self.errors[key] = f"{type(e).__name__}: {str(e)[:200]}"
                if strict:
                    raise
                note(f"{key}: {type(e).__name__}: {str(e)[:200]}")
                return self.last.get(key, default)
            self._store(key, value)
            return value
        with self.lock:
            job = self.running.get(key)
            if job is None:                             # one read per key at a time, however many builds wait
                box: dict = {}
                job = self.running[key] = (threading.Thread(target=self._run, args=(key, fn, box), daemon=True,
                                                            name=f"dashboard {key}"), box)
                job[0].start()
        thread, box = job
        thread.join(self.timeout)
        if thread.is_alive():
            self.errors[key] = f"no answer after {self.timeout:g}s"
            note(f"{key}: no answer after {self.timeout:g}s, showing the last one" if had
                 else f"{key}: no answer after {self.timeout:g}s")
            return self.last.get(key, default)
        if "error" in box:
            self.errors[key] = f"{type(box['error']).__name__}: {str(box['error'])[:200]}"
            if strict and not had:
                raise box["error"]
            note(f"{key}: {type(box['error']).__name__}: {str(box['error'])[:200]}")
            return self.last.get(key, default)
        return box.get("value", default)


class _Snapshots:
    """The state behind /api/state, stale-while-revalidate. One background thread builds it, every `interval` seconds
    while someone is looking, and a request gets the last snapshot at once with its age. A request never runs a build,
    so a slow one (a fetch, GitHub, a busy clone lock) cannot hold up the page or any other request, and two open tabs
    never build twice. A failed build keeps the last good snapshot and says why."""

    def __init__(self, build, interval: float = 30.0, idle_after: float | None = None):
        self.build, self.interval = build, interval
        self.idle_after = idle_after if idle_after is not None else max(120.0, 4 * interval)
        self.cond = threading.Condition()
        self.value: dict | None = None      # the last good state
        self.error: str | None = None       # why the last build failed (None when it worked)
        self.version = 0                    # one more for each finished build
        self.built_at: float | None = None  # monotonic: the last finished build
        self.good_at: float | None = None   # monotonic: the last good build
        self.last_build_s: float | None = None
        self.building_since: float | None = None
        self.asked = 0                      # a ticket per wish for a build that starts after it
        self.served = 0                     # the newest ticket a finished build covers
        self.must = 0                       # a request that waits, waits for at least this ticket (set by actions)
        self.seen = time.monotonic()        # the last request: nobody looking, no builds
        self.builds = 0
        self.thread: threading.Thread | None = None

    def _start(self) -> None:
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="dashboard state")
            self.thread.start()

    def refresh(self) -> int:
        """Ask for a build that starts after now; returns its ticket (for get)."""
        with self.cond:
            self.asked += 1
            self._start()
            self.cond.notify_all()
            return self.asked

    def invalidate(self) -> int:
        """Something just changed (an action): waiting requests get a snapshot built after now."""
        with self.cond:
            self.must = self.asked = self.asked + 1
            self._start()
            self.cond.notify_all()
            return self.asked

    def get(self, wait: float = 0.0, ticket: int | None = None) -> dict:
        """The latest snapshot, at once. With `wait`, wait up to that long when there is none yet, after
        invalidate(), or for `ticket`."""
        with self.cond:
            self.seen = time.monotonic()
            self._start()
            due = self.built_at is None or self.seen - self.built_at >= self.interval
            if due and self.asked == self.served and self.building_since is None:
                self.asked += 1
                self.cond.notify_all()
            if wait > 0:
                target = max(self.must, ticket or 0, self.asked if self.value is None and self.error is None else 0)
                deadline = time.monotonic() + wait
                while self.served < target and (left := deadline - time.monotonic()) > 0:
                    self.cond.wait(left)
            return self._payload()

    def meta(self) -> dict:
        with self.cond:
            return self._meta()

    def _meta(self) -> dict:
        t = time.monotonic()
        return {"version": self.version, "age_s": None if self.good_at is None else round(t - self.good_at, 1),
                "building": self.building_since is not None,
                "building_for_s": None if self.building_since is None else round(t - self.building_since, 1),
                "last_build_s": self.last_build_s, "interval_s": self.interval, "error": self.error}

    def _payload(self) -> dict:
        if self.value is None:
            return {"pending": True, "snapshot": self._meta()} if self.error is None \
                else {"error": self.error, "snapshot": self._meta()}
        out = {**self.value, "snapshot": self._meta()}
        if self.error:
            out["refresh_warning"] = self.error
        return out

    def _loop(self) -> None:
        while True:
            with self.cond:
                while True:
                    t = time.monotonic()
                    if self.asked > self.served:
                        break
                    idle = t - self.seen > self.idle_after
                    since = None if self.built_at is None else t - self.built_at
                    if not idle and (since is None or since >= self.interval):
                        self.asked += 1                 # on the interval, while someone is looking
                        break
                    self.cond.wait(None if idle else max(0.05, self.interval - since))
                ticket, self.building_since = self.asked, time.monotonic()
            started = time.monotonic()
            try:
                value, error = self.build(), None
            except Exception as e:
                value, error = None, f"{type(e).__name__}: {e}"
            with self.cond:
                self.builds += 1
                self.building_since, self.built_at = None, time.monotonic()
                self.last_build_s = round(self.built_at - started, 2)
                self.served, self.version = max(self.served, ticket), self.version + 1
                if error is None:
                    self.value, self.good_at, self.error = value, self.built_at, None
                else:
                    self.error = error
                self.cond.notify_all()


class _QuietServer(ThreadingHTTPServer):
    """A browser that disconnects mid-response (reload, closed tab) is normal, not an error worth a traceback."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _ascii(text: str) -> str:
    """Text for a constant-time comparison, which refuses anything but ASCII: other characters cannot match a token."""
    return text if text.isascii() else ""


_ALLOWED_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?$")


def allowed_hosts(values) -> frozenset[str]:
    """The `--allow-host` values, lower-cased. A value is a host name or address as a browser puts it in the Host header:
    `myhost` (the browser leaves the port out only for http 80 and https 443) or `myhost:8765`. It matches that exact
    header and nothing else: no port means no port, never "any port". An empty value, `*`, a wildcard, a space, a scheme
    or a path would let any site through or never match, so they raise ValueError with one line that says why."""
    out = set()
    for v in values or ():
        h = str(v).lower()
        if not _ALLOWED_HOST.match(h):
            raise ValueError(f"--allow-host {v!r} is not a host name: write it as the browser shows it, "
                             "e.g. myhost or myhost:8765 (no '*', spaces, 'http://' or path)")
        out.add(h)
    return frozenset(out)


def make_server(cfg, queue, control, port: int = 8765, repo: str | None = None, refresh: int = 30,
                root: int | None = None, read_only: bool = False, allow_hosts=()) -> ThreadingHTTPServer:
    import secrets
    extra_hosts = allowed_hosts(allow_hosts)      # read-only names besides this machine's own: see Handler._readable
    from . import actions
    names = secret_names(cfg.adapters)
    token = "" if read_only else secrets.token_urlsafe(24)    # only this page knows it: other sites cannot act
    # Who gets the page that carries the token: the browser that opened the link `work dashboard` printed. The key in
    # that link becomes a cookie, and the page with the buttons is served only to a request that has it.
    # 2026-12-13: the page, token included, went to anything that asked 127.0.0.1 for it, so every local process and
    # every other account on the machine could read the token and accept, cancel or approve as the person here.
    key = "" if read_only else secrets.token_urlsafe(24)
    jobs = actions.Jobs()

    images: dict[str, Path] = {}
    roots = [Path(p).resolve() for p in (cfg.artifacts.get("path"), cfg.home) if p]

    def link_for(ref: str) -> str | None:
        if ref.startswith("https://"):
            return ref
        path = Path(ref).resolve()
        if path.suffix.lower() in IMAGE_EXT and path.is_file() and any(path.is_relative_to(r) for r in roots):
            ident = hashlib.sha1(str(path).encode()).hexdigest()[:16]       # stable: no growth across refreshes
            images[ident] = path
            return f"/artifact/{ident}"
        return None

    def publish_gallery(state: dict) -> dict:
        """Swap local artifact paths for /artifact/<n> links (allowed folders and image types only);
        a path that is not served is dropped, never sent to the browser."""
        shown = []
        for item in state.get("assets", {}).get("gallery", []):
            src = link_for(item.pop("ref"))
            if src:
                shown.append({**item, "src": src})
        if "assets" in state:
            state["assets"]["gallery"] = shown
        for t in state.get("tasks", []):
            t["evidence"] = [{"name": e["name"], "image": e["image"], "src": link_for(e["ref"])} for e in t.get("evidence", [])]
        return state

    interval = max(5.0, float(refresh))
    remote = _Remote(timeout=NETWORK_TIMEOUT_S, control_fresh_s=min(10.0, interval / 2),
                     milestones_fresh_s=MILESTONES_FRESH_S)
    snapshots = _Snapshots(lambda: publish_gallery(build_state(cfg, queue, control, repo, root, remote=remote)),
                           interval=interval)
    encoded = {"version": -1, "body": b"{}"}         # the redacted JSON of the current snapshot, encoded once
    encoded_lock = threading.Lock()

    def state_body(query: dict) -> bytes:
        """/api/state[?wait=s][&fresh=1][&since=version]: the latest snapshot at once, with `snapshot` (version, age,
        whether a build runs and for how long). `since` = the version the page has: unchanged, only `snapshot` comes back.
        `wait` waits (up to that long) for a first snapshot, a `fresh=1` build, or one after an action; without it a
        request waits up to 30s for those, as a script expects real data, while the page passes wait=0."""
        try:
            wait = min(max(float(query.get("wait", 30)), 0.0), 60.0)
        except ValueError:
            wait = 0.0
        ticket = snapshots.refresh() if query.get("fresh") == "1" else None
        st = snapshots.get(wait, ticket)
        meta = redact(json.dumps(st["snapshot"]), names).encode("utf-8")
        if query.get("since") == str(st["snapshot"]["version"]) and "generated_at" in st:
            return b'{"unchanged": true, "snapshot": ' + meta + b"}"
        if "generated_at" not in st:                      # pending, or failed with no snapshot yet: small, not cached
            return redact(json.dumps(st), names).encode("utf-8")
        with encoded_lock:
            if encoded["version"] != st["snapshot"]["version"]:
                rest = {k: v for k, v in st.items() if k != "snapshot"}
                encoded.update(version=st["snapshot"]["version"], body=redact(json.dumps(rest), names).encode("utf-8"))
            body = encoded["body"]
        return b'{"snapshot": ' + meta + b", " + body[1:] if len(body) > 2 else b'{"snapshot": ' + meta + b"}"

    def task_body(query: dict) -> tuple[int, bytes]:
        """/api/task?key=owner/repo%23n: the task page's data, built on request from the local clone only (no network,
        ever). The issues are the ones the last state build listed, so the page shows the same board the dashboard
        does. Until the first build has finished the answer is 503 "building" and the page retries; once a build has
        finished the page is answered from what there is, and a repo whose listing failed (gh not logged in, network
        down) is named in `warnings` instead of leaving the page waiting."""
        from . import taskgraph
        key = str(query.get("key") or "")
        try:
            task_state.key_path(key)
        except ValueError:
            return 400, b'{"error": "key must be owner/repo#number"}'
        issues: list = []
        warns: list[str] = []
        built = snapshots.meta()["version"] > 0
        for r in ([cfg.repo(repo)] if repo else cfg.repos):
            cached = remote.last.get(f"issues {r.name}")
            if cached is None:
                if not built:
                    return 503, b'{"error": "building the first snapshot; try again in a moment", "pending": true}'
                warns.append(f"could not list issues for {r.name}: {remote.errors.get(f'issues {r.name}') or 'no listing yet'}")
                continue
            issues += cached
        # 2026-11-30 (#117): 90+ s per click on WIN. The task records, results and lead runs came from walking all of
        # runs/ (1,779 result.json files) and tasks/ on every request. The poll's build already holds them: use those
        # (as old as the snapshot) and, before any build has stored them, read only this card's own run folders.
        held = remote.last.get("runs")
        if held is not None:
            recs, results, lead_runs = held["recs"], held["results"], held["lead_runs"]
        else:
            recs = {key: task_state.read(control.root, key)} if task_state.path(control.root, key).exists() else {}
            results, lead_runs = control.results_for(key), control.lead_runs_for(key)
        d = taskgraph.task_detail(cfg, key, issues, recs, control.claims(), [w for w in control.workers() if w],
                                  control.locks(), results, lead_runs, control.team_paused(),
                                  control_root=control.root, mandates=control.mandates())
        if d is None:
            return 404, redact(json.dumps({"error": "unknown task: not in the last issue listing and no control record",
                                           "warnings": warns}), names).encode("utf-8")
        d["warnings"] = warns
        d["links"]["evidence"] = [{"name": n, "src": link_for(ref), "image": n.lower().endswith(IMAGE_EXT)}
                                  for n, ref in zip(d["links"]["evidence"], d["links"].pop("evidence_refs"))]
        return 200, redact(json.dumps(d), names).encode("utf-8")

    page = (TEMPLATE.read_text(encoding="utf-8").replace("__REFRESH_SECONDS__", str(int(refresh)))
            .replace("__ACTION_TOKEN__", token))
    page_view = page.replace(f'const ACTION_TOKEN = "{token}";', 'const ACTION_TOKEN = "";') if token else page
    # this machine's own address without the key: the same view-only page, and it says how to get the buttons
    page_locked = page_view.replace('" · read-only"', '" · read-only (for the buttons, open the link work dashboard printed)"')

    def act(body: dict) -> tuple[int, dict]:
        """One director action. Returns (http status, {ok, message[, job]})."""
        a = body.get("action")
        key = str(body.get("key") or "")
        try:
            if a == "accept":
                ok, msg = actions.accept(cfg, queue, control, key, str(body.get("sha") or ""),
                                         override_defect=body.get("override_defect") is True)
            elif a == "cancel":
                deps = body.get("deps") if body.get("deps") in ("drop", "keep") else None
                ok, msg = actions.cancel(cfg, queue, control, key, "cancelled from the dashboard", deps=deps)
            elif a == "retry":
                ok, msg = actions.retry(cfg, queue, control, key)
            elif a == "mark_done":
                ok, msg = actions.mark_done(cfg, queue, control, key, str(body.get("note") or ""))
            elif a == "approve_milestone":
                usd = body.get("max_usd")
                attempts = body.get("max_attempts")
                ok, msg = actions.approve_milestone(cfg, queue, control, str(body.get("milestone") or ""),
                                                    float(usd) if usd not in (None, "") else None,
                                                    int(attempts) if attempts not in (None, "") else None)
            elif a == "plan_milestone":
                target = str(body.get("repo") or (repo or (cfg.repos[0].name if cfg.repos else "")))
                name, goal = str(body.get("milestone") or "").strip(), str(body.get("goal") or "").strip()
                if not target or not name or len(goal) < 8:
                    return 400, {"ok": False, "message": "a milestone name and a goal are needed"}
                crit = [c.strip() for c in body.get("criteria") or [] if str(c).strip()]
                teams = [t for t in body.get("teams") or [] if t] or None
                jid = jobs.start(f"Planning {name}", lambda log: actions.plan_milestone(
                    cfg, queue, control, target, name, goal, crit, teams, log))
                return 202, {"ok": True, "message": f"the leads are planning {name!r}", "job": jid}
            else:
                return 400, {"ok": False, "message": f"unknown action {a!r}"}
        except Exception as e:
            return 500, {"ok": False, "message": f"{type(e).__name__}: {e}"}
        remote.fresh("control")                               # the action's transaction just synced the clone
        snapshots.invalidate()                                # the page's next load waits for a build after this
        return 200, {"ok": ok, "message": msg}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; "
                                                        "script-src 'unsafe-inline'; img-src 'self' data: https:")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass                                # the browser closed the tab or reloaded first: nothing to do

        def do_GET(self):
            path, _, qs = self.path.partition("?")
            # 2026-11-28: every read checks Host as the action endpoint does. Without it, a page on another site whose
            # name is re-pointed at 127.0.0.1 (DNS rebinding) could read the board, and the action token in the page,
            # from a browser on this machine. The JSON also refuses another site's Origin. No token is asked for: the
            # page is fetched before it has one.
            local = self._local(origin=path.startswith("/api/"))
            if not local and not self._readable(origin=path.startswith("/api/")):
                port = self.server.server_address[1]
                return self._send(403, json.dumps({"ok": False, "message": "not allowed: this dashboard answers only at "
                                                   f"http://127.0.0.1:{port}/ and http://localhost:{port}/"}).encode("utf-8"),
                                  "application/json")
            if path in ("/", "/task"):                       # /task?key=… is the same page; its script opens the task
                query = {k: v[-1] for k, v in parse_qs(qs).items()}
                if local and key and path == "/" and secrets.compare_digest(_ascii(query.get("key", "")), key):
                    return self._signed_in()                 # the link `work dashboard` printed: remember this browser
                # under an `--allow-host` name the page is the view-only one: its buttons could not work (POST stays local)
                shown = page_view if not local else page if (not key or self._has_key()) else page_locked
                self._send(200, shown.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/state":
                query = {k: v[-1] for k, v in parse_qs(qs).items()}
                self._send(200, state_body(query), "application/json")
            elif path == "/api/task":
                query = {k: v[-1] for k, v in parse_qs(qs).items()}
                code, body = task_body(query)
                self._send(code, body, "application/json")
            elif path == "/api/jobs":
                self._send(200, redact(json.dumps(jobs.list()), names).encode("utf-8"), "application/json")
            elif path.startswith("/artifact/") and path[len("/artifact/"):] in images:
                f = images[path[len("/artifact/"):]]
                ctype = {".png": "image/png", ".webp": "image/webp"}.get(f.suffix.lower(), "image/jpeg")
                self._send(200, f.read_bytes(), ctype)
            else:
                self._send(404, b"not found", "text/plain")

        def _read_only(self):
            self._send(405, b"read-only", "text/plain")

        def _has_key(self) -> bool:
            """Whether this request carries the cookie the printed link set (http.cookies reads the header)."""
            from http.cookies import CookieError, SimpleCookie
            try:
                jar = SimpleCookie(self.headers.get("Cookie", ""))
            except CookieError:
                return False
            got = jar.get(f"workcard_{self.server.server_address[1]}")
            return got is not None and secrets.compare_digest(_ascii(got.value), key)

        def _signed_in(self):
            """Answer the printed link: set the cookie and send the browser to the plain address, so the key is not
            left in the address bar, the history or a Referer."""
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", f"workcard_{self.server.server_address[1]}={key}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _local(self, origin: bool = True) -> bool:
            """Only this machine's own page may act or read: right Host (no DNS rebinding) and right Origin. With
            `origin` False the Origin is not looked at: for the page and its images, which a browser asks for without one."""
            here = {f"127.0.0.1:{self.server.server_address[1]}", f"localhost:{self.server.server_address[1]}"}
            if self.server.server_address[1] == 80:           # a browser leaves the default port out of Host
                here |= {"127.0.0.1", "localhost"}
            origin = self.headers.get("Origin", "") if origin else ""
            return self.headers.get("Host", "") in here and (not origin or origin.split("://", 1)[-1] in here)

        def _readable(self, origin: bool = True) -> bool:
            """A name given with `--allow-host`, for reading only: the Host header, and the Origin when there is one
            (the page served there fetches its JSON from itself), equal one of them, ignoring case."""
            origin = self.headers.get("Origin", "") if origin else ""
            return (self.headers.get("Host", "").lower() in extra_hosts
                    and (not origin or origin.split("://", 1)[-1].lower() in extra_hosts))

        def _body(self) -> bytes | None:
            """The request's body (at most 64 kB), or None when it cannot be read. It is read before any answer, a
            refusal included: answering first and closing with the body unread makes the system reset the connection,
            and the client then sees the reset instead of the 403 or 405 (2026-12-16: the first run on macOS)."""
            try:
                return self.rfile.read(max(0, min(int(self.headers.get("Content-Length") or 0), 64_000)))
            except (ValueError, OSError):
                return None

        def _not_allowed(self):
            self._body()
            self._read_only()

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            raw = self._body()
            if read_only or path != "/api/action":
                return self._read_only()
            if not self._local() or not secrets.compare_digest(_ascii(self.headers.get("X-Foreman-Token", "")), token):
                return self._send(403, b'{"ok": false, "message": "not allowed"}', "application/json")
            try:
                if raw is None:
                    raise ValueError("no readable body")
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._send(400, b'{"ok": false, "message": "bad request"}', "application/json")
            code, out = act(body if isinstance(body, dict) else {})
            self._send(code, redact(json.dumps(out), names).encode("utf-8"), "application/json")

        do_PUT = do_PATCH = do_DELETE = _not_allowed

        def log_message(self, *args):
            pass

    server = _QuietServer(("127.0.0.1", port), Handler)
    at = f"http://127.0.0.1:{server.server_address[1]}/"
    server.open_url = f"{at}?key={key}" if key else at       # what `work dashboard` prints and opens: the page with buttons
    server.snapshots = snapshots                             # for tests and `work dashboard` diagnostics
    snapshots.refresh()                                      # start the first build now, before the page asks
    return server

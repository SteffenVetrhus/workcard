"""Production view: milestone counts, burn-up history, forecasts, critical path and cost per feature.

Forecasts use only what Workcard records: the remaining leaf tasks of each milestone, how long
passing runs of each size actually took, and how many agent slots are currently up. A small
Monte Carlo over past durations gives a p50 and a p85 finish date.
"""
from __future__ import annotations

import math
import random
from datetime import date, timedelta

from .planner import _index
from .taskspec import DEFAULT_BUDGETS, CardError, parse_card
from .util import iso, now

PRIO_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
NO_MILESTONE = "(no milestone)"


def _card(issue):
    try:
        card = parse_card(issue.body)
    except CardError:
        return None
    if card.milestone is None and getattr(issue, "milestone", None):
        card.milestone = issue.milestone          # assigned on GitHub; the card line wins when both are set
    return card


def is_lane(cfg, name) -> bool:
    """A standing lane (team.toml `lanes = [...]`): a milestone name that holds ongoing work (upkeep, a waiting
    column), not a deliverable. It has open cards and counts, never a percentage, a forecast or a "finished" state."""
    return bool(name) and name in (getattr(cfg, "lanes", None) or [])


def cards_for(issues: list, corrections: bool = False) -> dict:
    """{issue key: card or None}. A card with no milestone takes its nearest ancestor's, so a milestone
    set on a feature on GitHub covers the tasks planned under it.

    `corrections`: a correction (`fixes:` / `corrects:`) with no milestone of its own also takes the milestone of
    the card it corrects, following a chain of corrections to the original (2026-11-25: an auto-filed "Fix the review
    defect on #N" sat under "(no milestone)"). Off by default: mandates and the worker pin cards by the milestone
    written on them, and this reading is for what the board counts and shows, never written to GitHub."""
    out = {i.key: _card(i) for i in issues}
    for i in issues:
        c, seen = out[i.key], set()
        while c is not None and c.milestone is None and c.parent and (i.repo, c.parent) not in seen:
            seen.add((i.repo, c.parent))
            up = out.get(f"{i.repo}#{c.parent}")
            if up is None:
                break
            if up.milestone:
                out[i.key].milestone = up.milestone
            c = up
    if corrections:
        for i in issues:
            c, seen = out[i.key], {i.key}
            while c is not None and c.milestone is None:
                target = c.fixes or c.corrects
                key = f"{i.repo}#{target}" if target else None
                if key is None or key in seen or out.get(key) is None:
                    break
                seen.add(key)
                c = out[key]
                if c.milestone:
                    out[i.key].milestone = c.milestone
    return out


def as_date(v) -> date | None:
    if v in (None, ""):
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def leaves(issues: list) -> list[tuple]:
    """(issue, card) for every runnable leaf: S/M with no children (children indexed per repo)."""
    by_repo: dict[str, list] = {}
    for i in issues:
        by_repo.setdefault(i.repo, []).append(i)
    out = []
    cards = cards_for(issues, corrections=True)       # a correction counts under the milestone of the card it corrects
    for group in by_repo.values():
        kids = _index(group)[1]
        for i in group:
            c = cards[i.key]
            if c and c.claimable and not kids.get(i.number):
                out.append((i, c))
    return out


def milestone_counts(issues: list) -> dict[str, dict]:
    """Scope and done per milestone. A superseded card's work is carried by its correction and a cancelled card's by
    nobody, so neither counts: "3 of 5 done" with two replaced cards read as unfinished work (owner, 2026-11-09)."""
    counts: dict[str, dict] = {}
    for i, c in leaves(issues):
        if i.state in ("superseded", "cancelled"):
            continue
        m = counts.setdefault(c.milestone or NO_MILESTONE, {"scope": 0, "done": 0})
        m["scope"] += 1
        m["done"] += int(i.finished)
    return counts


DEAD = ("cancelled", "superseded")


def dependents_weight(issues: list, live_only: bool = False) -> dict[str, int]:
    """Per issue key: how many unfinished tasks transitively wait on it (critical-path weight). `live_only`: a
    cancelled, superseded or closed task waits on nothing, so it adds no weight (the critical path; scheduling keeps
    the old count)."""
    direct: dict[str, set] = {}
    for i in issues:
        c = _card(i)
        if c and not i.finished and not (live_only and (i.state in DEAD or i.closed)):
            for d in c.all_dependencies:
                direct.setdefault(f"{i.repo}#{d}", set()).add(i.key)
    memo: dict[str, set] = {}

    def down(key: str, seen: frozenset) -> set:
        if key in memo:
            return memo[key]
        out = set()
        for k in direct.get(key, ()):
            if k not in seen:
                out |= {k} | down(k, seen | {k})
        memo[key] = out
        return out
    return {i.key: len(down(i.key, frozenset({i.key}))) for i in issues}


def order(ready: list, issues: list) -> list:
    """Scheduling order: priority, then how much waits on the task, then age (issue number)."""
    weight = dependents_weight(issues)

    def key(i):
        c = _card(i)
        return (PRIO_RANK[c.effective_priority] if c else 9, -weight.get(i.key, 0), i.repo, i.number)
    return sorted(ready, key=key)


def frozen(cfg, card, today: date | None = None) -> bool:
    """True when the card's milestone is past its freeze date and the card is not P0 or a hotfix."""
    m = cfg.milestone(card.milestone)
    freeze = as_date(m.get("freeze")) if m else None
    return bool(freeze and (today or now().date()) >= freeze and card.effective_priority != "P0" and not card.hotfix)


def durations(results: list[dict]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for r in results:
        minutes = (r.get("usage") or {}).get("minutes")
        if r.get("ok") and r.get("size") and minutes:
            out.setdefault(r["size"], []).append(float(minutes))
    return out


def forecast(cfg, issues: list, results: list[dict], capacity: int, today: date | None = None,
             sims: int = 500, seed: int | None = None, github: list[dict] | None = None) -> list[dict]:
    """`github`: the repos' GitHub milestones. team.toml entries win on due/freeze; GitHub fills the gaps."""
    today = today or now().date()
    declared = {m["name"]: m for m in cfg.milestones}
    known = {**{g["name"]: {"name": g["name"], "due": g.get("due")} for g in (github or []) if g.get("state") != "closed"},
             **{n: {**{"due": (next((g.get("due") for g in (github or []) if g["name"] == n), None))}, **m}
                for n, m in declared.items()}}
    rng = random.Random(seed)
    past = durations(results)
    per_day = max(1, capacity) * float((cfg.forecast or {}).get("hours_per_day", 8)) * 60
    remaining: dict[str, list[str]] = {}
    for i, c in leaves(issues):
        if not i.finished and i.state not in DEAD:      # a cancelled or superseded card is no remaining work (as in milestone_counts)
            remaining.setdefault(c.milestone or NO_MILESTONE, []).append(c.size)
    counts = milestone_counts(issues)
    out = []
    names = [m["name"] for m in cfg.milestones] + sorted((set(counts) | set(known)) - set(declared))
    for name in dict.fromkeys(names):
        ms = known.get(name) or {}
        sizes = remaining.get(name, [])
        due = as_date(ms.get("due"))
        row = {"name": name, "due": str(due) if due else None, "freeze": str(as_date(ms.get("freeze")) or "") or None,
               "scope": counts.get(name, {}).get("scope", 0), "done": counts.get(name, {}).get("done", 0),
               "remaining": len(sizes), "p50": None, "p85": None, "samples": sum(len(v) for v in past.values())}
        lane = is_lane(cfg, name)
        row["lane"] = lane
        if lane:                                         # open cards and counts only: no date, forecast or finished state
            row.update(status="lane", due=None, freeze=None, finished=False)
            out.append(row)
            continue
        if sizes:
            pools = {s: past.get(s) or [DEFAULT_BUDGETS[s]["minutes"] * 0.6] for s in set(sizes)}
            days = sorted(sum(rng.choice(pools[s]) for s in sizes) / per_day for _ in range(sims))
            p50, p85 = days[int(sims * 0.5)], days[min(sims - 1, int(sims * 0.85))]
            row["p50"] = str(today + timedelta(days=math.ceil(p50)))
            row["p85"] = str(today + timedelta(days=math.ceil(p85)))
        if not sizes:
            row["status"] = "done" if row["scope"] else "empty"
        elif not due:
            row["status"] = "no date"
        elif date.fromisoformat(row["p85"]) <= due:
            row["status"] = "on track"
        elif date.fromisoformat(row["p50"]) <= due:
            row["status"] = "at risk"
        else:
            row["status"] = "late"
        row["finished"] = row["status"] == "done"       # no open cards: finished, shown behind one collapsed line
        out.append(row)
    return out


def critical_path(issues: list, limit: int = 5) -> list[dict]:
    """Unfinished leaves that hold up the most other work."""
    weight = dependents_weight(issues, live_only=True)
    rows = []
    for i, c in leaves(issues):
        if not i.finished and i.state not in DEAD and not i.closed and weight.get(i.key, 0):
            rows.append({"key": i.key, "title": i.title, "state": i.state, "waiting": weight[i.key],
                         "priority": c.effective_priority, "milestone": c.milestone})
    return sorted(rows, key=lambda r: (-r["waiting"], PRIO_RANK[r["priority"]], r["key"]))[:limit]


def correction_origins(issues: list, cards: dict) -> dict[str, str]:
    """{correction key: the card it corrects, following a chain of corrections to the original}. Cards that
    correct nothing are not in it."""
    from .state import correction_targets
    keys = {i.key for i in issues}
    out = {}
    for i in issues:
        c, key, seen = cards.get(i.key), i.key, {i.key}
        while c is not None:
            nxt = next((t for t in correction_targets(key, c) if t in keys and t not in seen), None)
            if nxt is None:
                break
            seen.add(nxt)
            key, c = nxt, cards.get(nxt)
        if key != i.key:
            out[i.key] = key
    return out


FEATURE_DAYS = 30        # "Cost by feature" leads with what was spent this recently
FEATURE_TOP = 10


def costs(issues: list, results: list[dict], cfg=None, today=None) -> dict[str, list[dict]]:
    """Spend per top-level feature and per milestone, from recorded run results.

    A correction's cost belongs to the card it corrects (a chain of corrections is followed to the original), so
    "Correct #698 ..." is not a feature of its own; the original then rolls up to its top-level feature as before.
    `by_feature` is lifetime; `by_feature_recent` is the FEATURE_TOP most expensive over the last FEATURE_DAYS days
    (by finished_at), which is what the page leads with. Milestones use the same reading as the forecast."""
    from . import money
    by_key = {i.key: i for i in issues}
    cards = cards_for(issues, corrections=True)
    raw = {i.key: _card(i) for i in issues}
    origins = correction_origins(issues, raw)
    original = lambda key: origins.get(key, key)

    def root(key: str) -> str:
        key, seen = original(key), set()
        while key in by_key and key not in seen:
            seen.add(key)
            c = raw.get(key)
            if not c or c.parent is None:
                return key
            key = original(f"{by_key[key].repo}#{c.parent}")
        return key

    def aggregate(subset: list[dict]) -> tuple[dict, dict]:
        feat: dict[str, dict] = {}
        mile: dict[str, dict] = {}
        for r in subset:
            k = r.get("key")
            if not k:
                continue
            c = cards.get(k)
            for table, name in ((feat, root(k)), (mile, (c.milestone if c else None) or NO_MILESTONE)):
                row = table.setdefault(name, {"name": name, "usd": 0.0, "billed": 0.0, "equivalent": 0.0, "tokens": 0,
                                              "runs": 0, "passed": 0, "unreported": 0})
                usd = r.get("cost_usd")
                row["usd"] = round(row["usd"] + float(usd or 0), 4)
                if usd is None:
                    row["unreported"] += 1
                elif (r.get("billing") or (money.billing(cfg, r.get("vendor")) if cfg is not None else "api")) == "api":
                    row["billed"] = round(row["billed"] + float(usd), 4)
                else:
                    row["equivalent"] = round(row["equivalent"] + float(usd), 4)
                row["tokens"] += int((r.get("usage") or {}).get("tokens") or 0)
                row["runs"] += 1
                row["passed"] += int(bool(r.get("ok")))
        for name, row in feat.items():
            row["title"] = by_key[name].title if name in by_key else ""
        return feat, mile
    order_ = lambda rows: sorted(rows, key=lambda x: (-x["usd"], -x["tokens"], x["name"]))
    feat, mile = aggregate(results)
    since = iso((today or now()) - timedelta(days=FEATURE_DAYS))
    recent_feat, _ = aggregate([r for r in results if str(r.get("finished_at") or "") >= since])
    return {"by_feature": order_(feat.values()), "by_milestone": order_(mile.values()),
            "by_feature_recent": order_(recent_feat.values())[:FEATURE_TOP], "feature_days": FEATURE_DAYS}

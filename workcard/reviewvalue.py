"""What each review role catches, by risk tier: the numbers for deciding whether a review is worth its cost.

2026-12-11: a team's `require_reviews` roles and its lead each review every verified commit, whatever its risk tier
(unless `[reviews.<role>] min_tier` says otherwise), after the card's own checks have passed on that commit. A review
that never finds a defect the others miss only adds cost, so `work stats --reviews` counts, per role and tier, the
reviewed commits, the defects, and how many of those defects no other role found on the same commit. It changes
nothing; it is the measurement `min_tier` is set from."""
from __future__ import annotations

from . import state

TIERS = ("low", "medium", "high", "unknown")
LEAD_SESSION = "lead-review"
REVIEW_SESSION = "review-"


def _session_role(role: str | None) -> str | None:
    """The review role a session's cost record belongs to: `lead-review` is the lead, `review-<role>` that role;
    triage and director sessions are not reviews (None)."""
    role = str(role or "")
    if role == LEAD_SESSION:
        return "lead"
    if role.startswith(REVIEW_SESSION):
        return role[len(REVIEW_SESSION):] or None
    return None


def _tiers(tasks: list[dict], results: list[dict]) -> dict:
    """{(key, sha): tier} from each verified run's recorded risk, and the task's own risk for its verified commit."""
    out = {}
    for r in results:
        tier = (r.get("risk") or {}).get("tier")
        if r.get("key") and r.get("tested_sha") and tier:
            out[(r["key"], r["tested_sha"])] = tier
    for t in tasks:
        sha, tier = (t.get("verified") or {}).get("sha"), (t.get("risk") or {}).get("tier")
        if t.get("key") and sha and tier:
            out.setdefault((t["key"], sha), tier)
    return out


def _row() -> dict:
    return {"commits": 0, "defects": 0, "only": 0, "shared": 0, "alone": 0, "sessions": 0, "usd": 0.0, "tokens": 0}


def review_value(tasks: list[dict], results: list[dict], sessions: list[dict]) -> dict:
    """{(role, tier): {commits, defects, only, shared, alone, sessions, usd, tokens}}.

    One commit counts once per role, with that role's latest verdict on it. A defect is `only` when other roles judged
    the same commit and all passed it, `shared` when another role found a defect too, and `alone` when no other role
    judged that commit (it cannot tell whether the others would have caught it: an ordered review that waits for this
    one never runs after a defect). Cost comes from the review sessions' records; a session recorded before they
    carried the commit has no tier and is left out."""
    tiers = _tiers(tasks, results)
    out: dict = {}
    for t in tasks:
        latest: dict = {}
        for rv in t.get("reviews") or []:
            if isinstance(rv, dict) and rv.get("sha") and rv.get("role") and rv.get("verdict") in state.VERDICTS:
                latest.setdefault(rv["sha"], {})[rv["role"]] = rv["verdict"]
        for sha, verdicts in latest.items():
            tier = tiers.get((t.get("key"), sha), "unknown")
            for role, verdict in verdicts.items():
                row = out.setdefault((role, tier), _row())
                row["commits"] += 1
                if verdict != "defect":
                    continue
                row["defects"] += 1
                others = [v for r, v in verdicts.items() if r != role]
                row["alone" if not others else "shared" if "defect" in others else "only"] += 1
    for s in sessions:
        role = _session_role(s.get("role"))
        if role is None or not s.get("sha"):
            continue
        row = out.setdefault((role, tiers.get((s.get("key"), s["sha"]), "unknown")), _row())
        used = s.get("usage") or {}
        row["sessions"] += 1
        row["usd"] += float(s.get("cost_usd") or used.get("usd") or 0.0)
        row["tokens"] += int(used.get("tokens") or 0)
    return out


def lines(table: dict) -> list[str]:
    """The report `work stats --reviews` prints."""
    if not table:
        return ["no reviews recorded"]
    out = ["reviews by role and risk tier: one row per reviewed commit, the role's latest verdict on it",
           "  only = defects no other role found on that commit (the others passed it); shared = another role found one",
           "  too; alone = no other role judged that commit. Cost: review sessions that recorded their commit.",
           f"  {'role':<14} {'tier':<8} {'commits':>7} {'defects':>7} {'only':>5} {'shared':>6} {'alone':>5} "
           f"{'sessions':>8} {'cost':>9} {'tokens':>12}"]
    order = {t: i for i, t in enumerate(TIERS)}
    for (role, tier), r in sorted(table.items(), key=lambda kv: (kv[0][0] != "lead", kv[0][0], order.get(kv[0][1], 9))):
        out.append(f"  {role[:14]:<14} {tier:<8} {r['commits']:>7} {r['defects']:>7} {r['only']:>5} {r['shared']:>6} "
                   f"{r['alone']:>5} {r['sessions']:>8} {'$' + format(r['usd'], '.2f'):>9} {r['tokens']:>12,}")
    quiet = [f"{role} on {tier}-risk work ({r['commits']} commits, ${r['usd']:.2f})"
             for (role, tier), r in sorted(table.items()) if r["commits"] and not r["only"] and not r["alone"]]
    if quiet:
        out += ["", "found no defect that another review missed:", *(f"  {q}" for q in quiet),
                "  `[reviews.<role>] min_tier` leaves a role out below a tier (the lead's reach is its team's `accept`)."]
    return out


# -- a lead on trial ([teams.<id>] trial = true) ------------------------------------------------------------------------
OUTCOMES = (("accepted", "you accepted or merged"), ("corrected", "a correction followed"),
            ("defect", "a defect was found after the lead passed"), ("dropped", "cancelled, or built again"),
            ("waiting", "waits for you"))


def trial_value(tasks: list[dict]) -> dict:
    """{team: {tier: {outcome: [keys]}}}: each commit a lead on trial would have accepted, and what became of it."""
    corrected = {t.get("corrects") for t in tasks if t.get("corrects")}
    out: dict = {}
    for t in tasks:
        for e in t.get("trial") or []:
            sha = e.get("sha")
            if any(r.get("sha") == sha and r.get("verdict") == "defect" and str(r.get("at") or "") >= str(e.get("at") or "")
                   for r in t.get("reviews") or []):
                what = "defect"
            elif t.get("key") in corrected:
                what = "corrected"
            elif sha in ((t.get("accepted") or {}).get("sha"), (t.get("verified") or {}).get("sha")) \
                    and t.get("state") in ("accepted", "merged", "done"):          # merged on GitHub without an accept counts
                what = "accepted"
            elif t.get("state") == "verified" and (t.get("verified") or {}).get("sha") == sha:
                what = "waiting"
            else:
                what = "dropped"
            out.setdefault(e.get("team"), {}).setdefault(e.get("tier") or "unknown", {}).setdefault(what, []).append(t.get("key"))
    return out


def trial_lines(table: dict, on: dict[str, str]) -> list[str]:
    """The trial part of `work stats --reviews`. `on`: {team id: name} of the teams on trial now."""
    out: list[str] = []
    for tid, name in on.items():
        tiers = table.get(tid) or {}
        total = sum(len(keys) for got in tiers.values() for keys in got.values())
        out += ["", f"on trial: the {name} lead would have accepted {total} commit(s)" + (":" if total else " so far")]
        for tier in [t for t in TIERS if t in tiers]:
            for what, text in OUTCOMES:
                keys = tiers[tier].get(what) or []
                if keys:
                    out.append(f"  {tier:<8} {len(keys):>4}  {text}"
                               + (f": {', '.join(map(str, keys[:10]))}" if what != "accepted" else ""))
        if total:
            out.append(f"  let it accept on its own: work team set teams.{tid}.trial false")
    return out

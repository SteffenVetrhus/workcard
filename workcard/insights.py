"""What the board shows beyond the plain state (2026-11-25f): since you last looked, the health strip, the vendor scorecard,
plan limits, how long the desk's cards have waited and what is behind them, a queue estimate, the control repo's traffic
and the follow-up notes line.

Every function is pure over what `build_state` already loaded (the one exception, `traffic`, runs one cached `git log`).
Nothing here calls GitHub or reads a file per card: a number the records cannot give is left out, never approximated.
"""
from __future__ import annotations

import json
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import forecast, money, state
from .util import iso, now, parse_iso, read_json

WINDOW_DAYS = 7
MIN_RUNS = 3                     # past runs of a size needed before a finish time is shown for it
HEARTBEAT = re.compile(r"^\[[^\]]+\] heartbeat\b")


def _at(s) -> datetime | None:
    try:
        return parse_iso(s) if s else None
    except (TypeError, ValueError):
        return None


def _open(i) -> bool:
    return not (i.finished or i.closed or i.state in forecast.DEAD)


# -- 1. since you last looked -----------------------------------------------------------------------------------------
def recent_events(root: Path, days: int = WINDOW_DAYS) -> list[dict]:
    """The state changes of the last `days` days from events/<day>.jsonl (state.emit), oldest first."""
    folder = Path(root) / state.EVENTS
    if not folder.is_dir():
        return []
    first = (now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    for f in sorted(folder.glob("*.jsonl")):
        if f.stem < first:
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def since_events(events: list[dict], by_key: dict, cards: dict, recs: dict, desk_keys, team_of, lanes=(),
                 limit: int = 200) -> list[dict]:
    """Cards merged, cards that came to a person and cards that blocked, each with its time, for the page to filter by
    what this browser last saw. Only what is still true counts: a card that reached the desk and was accepted since is not
    "needs you" any more, and a blocked card that was retried is not "blocked". Latest event per card and kind."""
    keep, desk = {}, set(desk_keys)
    for ev in events:
        k, st = ev.get("key"), ev.get("state")
        i = by_key.get(k)
        if not i or not ev.get("at"):
            continue
        kind = ("merged" if st == "merged" else "blocked" if st == "blocked" and (recs.get(k) or {}).get("state", i.state) == "blocked"
                else "needs_you" if st == "verified" and k in desk else None)
        if kind is None:
            continue
        c = cards.get(k)
        ms = (c.milestone if c else None) or i.milestone
        keep[(k, kind)] = {"at": ev["at"], "kind": kind, "key": k, "title": i.title or ev.get("title") or k,
                           "team": team_of(i, c, recs.get(k) or {}), "milestone": ms, "lane": bool(ms) and ms in set(lanes)}
    return sorted(keep.values(), key=lambda e: e["at"], reverse=True)[:limit]


# -- 2. health strip ----------------------------------------------------------------------------------------------------
def _ver(v) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))) or (0,)


def main_check(cfg, root: Path) -> list[dict]:
    """Per repo, the last full check on its base branch (mergeq.MainCheck records it in main/<repo>.json): green or red,
    when, on which machine (a run from before the machine was recorded says nothing about it) and why it ran.
    A repo with a full check set up and no run yet says so; a repo with neither is left out."""
    from . import mergeq
    out = []
    configured = bool(mergeq.full_checks(cfg))
    for r in cfg.repos:
        rec = read_json(Path(root) / mergeq.main_path(r.name)) or {}
        run = rec.get("last_run")
        if not run:
            if configured:
                out.append({"repo": r.name, "ran": False})
            continue
        at = _at(run.get("at"))
        stale = bool(at and configured and (now() - at) > timedelta(hours=36))
        row = {"repo": r.name, "ran": True, "ok": bool(run.get("ok")), "at": run.get("at"), "sha": str(run.get("sha") or "")[:12],
               "why": run.get("why"), "stale": stale, "failed_count": run.get("failed_count"),
               "red_since": (rec.get("red") or {}).get("since"), "red_card": (rec.get("red") or {}).get("card")}
        if run.get("host"):
            row["host"] = run["host"]
        out.append(row)
    return out


def machines(workers: list[dict]) -> list[dict]:
    """One row per machine for the health strip, from the worker rows `build_state` already made."""
    live = [w for w in workers if w["status"] != "silent" and w.get("version")] or [w for w in workers if w.get("version")]
    newest = max(live, key=lambda w: (_ver(w["version"]), w.get("heartbeat") or ""), default=None)
    out = []
    for w in workers:
        row = {"host": w["host"], "status": w["status"], "version": w.get("version"), "commit": (w.get("commit") or "")[:7] or None,
               "caps": w.get("caps") or [], "vendors": w.get("vendors") or []}
        if w["status"] == "paused":
            row["reason"] = w.get("paused_reason") or ("the team is paused" if w.get("team_paused") else None)
        if w["status"] == "silent":
            row["silent_minutes"] = w.get("silent_minutes")
        if newest and w.get("version") and w is not newest:
            row["behind"] = (w["version"], w.get("commit")) != (newest["version"], newest.get("commit"))
            if row["behind"]:
                row["newest"] = newest["version"] + (f" ({newest['commit'][:7]})" if newest.get("commit") else "")
        out.append(row)
    return out


# -- 3. vendor scorecard ---------------------------------------------------------------------------------------------------
def scorecard(results: list[dict], recs: dict, cards: dict, spend: dict, days: int = WINDOW_DAYS) -> list[dict]:
    """Per vendor over `days`: cards built, first-review pass rate, corrections filed against its builds, median build
    minutes and tokens. A build is a run result that ended `verified`; the review of a build is found by its commit
    (a review names the sha it judged); a correction counts against the vendor that built what it corrects.
    `tokens` is None for a vendor with no recorded tokens. The first review round of a card is every review of the first
    commit that was reviewed: one defect in it and the card did not pass first time."""
    since = iso(now() - timedelta(days=days))
    by_sha = {}                                          # (key, sha) -> the run result that built that commit
    for r in results:
        if r.get("key") and r.get("tested_sha") and r.get("vendor"):
            by_sha[(r["key"], r["tested_sha"])] = r
    rows: dict[str, dict] = {}
    row = lambda v: rows.setdefault(v, {"vendor": v, "built": set(), "reviewed": 0, "passed": 0, "corrections": 0, "minutes": []})
    for r in results:
        if r.get("vendor") and r.get("ok") and r.get("state") == "verified" and str(r.get("finished_at") or "") >= since:
            row(r["vendor"])["built"].add(r["key"])
            m = (r.get("usage") or {}).get("minutes")
            if m:
                row(r["vendor"])["minutes"].append(float(m))
    for key, rec in recs.items():
        reviews = [x for x in rec.get("reviews") or [] if x.get("sha")]
        if not reviews:
            continue
        built = by_sha.get((key, reviews[0]["sha"]))
        if built and built.get("ok") and built.get("state") == "verified" and str(built.get("finished_at") or "") >= since:
            first = [x for x in reviews if x["sha"] == reviews[0]["sha"]]
            row(built["vendor"])["reviewed"] += 1
            row(built["vendor"])["passed"] += int(not any(x.get("verdict") == "defect" for x in first))
    # corrections: each filed since `since`, counted against whoever built the commit the review that asked for it judged
    seen = set()
    for key, rec in recs.items():
        for rv in rec.get("reviews") or []:
            corr = rv.get("correction")
            built = by_sha.get((key, rv.get("sha")))
            if corr and built and str(rv.get("at") or "") >= since and (key, corr) not in seen:
                seen.add((key, corr))
                row(built["vendor"])["corrections"] += 1
    for orig, corrs in state.corrections_of(recs.values(), cards).items():
        for corr in corrs:
            started = ((recs.get(corr) or {}).get("history") or [{}])[0].get("at")
            if (orig, corr) in seen or not started or str(started) < since:
                continue                                  # already counted through its review, or no time recorded for it
            built = max((r for k, r in by_sha.items() if k[0] == orig and r.get("state") == "verified"),
                        key=lambda r: r.get("finished_at") or "", default=None)
            if built:
                seen.add((orig, corr))
                row(built["vendor"])["corrections"] += 1
    out = []
    for v, r in sorted(rows.items()):
        mins = sorted(r["minutes"])
        mid = (mins[(len(mins) - 1) // 2] + mins[len(mins) // 2]) / 2 if mins else None
        out.append({"vendor": v, "built": len(r["built"]), "reviewed": r["reviewed"],
                    "first_pass_pct": round(100 * r["passed"] / r["reviewed"]) if r["reviewed"] else None,
                    "corrections": r["corrections"], "median_minutes": round(mid) if mid is not None else None,
                    "tokens": spend.get(v) or None})
    for v, tokens in spend.items():                       # tokens with no build in the window still show
        if v not in rows and tokens:
            out.append({"vendor": v, "built": 0, "reviewed": 0, "first_pass_pct": None, "corrections": 0,
                        "median_minutes": None, "tokens": tokens})
    return sorted(out, key=lambda x: (-x["built"], x["vendor"]))


# -- 4. plan limits ----------------------------------------------------------------------------------------------------------
def plan_limits(cfg, spend_today: dict, per_day: dict, month_usd: dict, today: datetime | None = None) -> list[dict]:
    """Per vendor: tokens today and this week (Monday on) next to the configured caps. No weekly limit is invented: a
    vendor with no cap has its usage and `cap` None. `usd` is the month so far (a plan's is a list-price equivalent)."""
    t = today or now()
    monday = (t - timedelta(days=t.weekday())).strftime("%Y-%m-%d")
    week = {}
    for d, per in per_day.items():
        if d >= monday:
            for v, n in per.items():
                week[v] = week.get(v, 0) + n
    names = sorted(set(spend_today) | set(week) | set(cfg.daily_tokens or {}) | set(cfg.monthly_usd or {}) | set(month_usd))
    out = []
    for v in names:
        daily, usd_cap = (cfg.daily_tokens or {}).get(v), (cfg.monthly_usd or {}).get(v)
        today_n, week_n, usd = spend_today.get(v, 0), week.get(v, 0), month_usd.get(v, 0.0)
        if not (today_n or week_n or usd or daily or usd_cap):
            continue
        row = {"vendor": v, "plan": money.billing(cfg, v) != money.API, "tokens_today": today_n, "tokens_week": week_n,
               "daily_cap": daily, "daily_pct": round(100 * today_n / daily) if daily else None,
               "usd_month": round(usd, 2), "usd_cap": usd_cap, "usd_pct": round(100 * usd / usd_cap) if usd_cap else None}
        out.append(row)
    return out


# -- 5. desk: age and what waits behind a card ------------------------------------------------------------------------------
def cards_behind(issues: list, cards: dict, recs: dict) -> dict[str, int]:
    """{key: how many open cards wait on it, directly or through a chain}: a card that lists it in `depends_on` or
    `after` (or `base_from`), and a correction filed against it (state.corrections_of), and what waits on those."""
    open_keys = {i.key for i in issues if _open(i)}
    behind: dict[str, set] = {}
    for i in issues:
        c = cards.get(i.key)
        if c is None or i.key not in open_keys:
            continue
        for n in c.all_dependencies:
            behind.setdefault(f"{i.repo}#{n}", set()).add(i.key)
    for orig, corrs in state.corrections_of(recs.values(), cards).items():
        for k in corrs:
            if k in open_keys:
                behind.setdefault(orig, set()).add(k)
    memo: dict[str, frozenset] = {}

    def down(key: str, seen: frozenset) -> frozenset:
        if key in memo:
            return memo[key]
        out = set()
        for k in behind.get(key, ()):
            if k not in seen:
                out |= {k} | down(k, seen | {k})
        memo[key] = frozenset(out)
        return memo[key]
    return {k: len(down(k, frozenset({k}))) for k in behind}


def waiting_since(rec: dict, why: str = "") -> str | None:
    """When a card became a person's call: when it entered the state it is in (the history of its record), and for a card a
    review sent back with a defect, when that review landed. None when the record does not say."""
    hist, st = rec.get("history") or [], rec.get("state")
    at = None
    for h in reversed(hist):
        if h.get("state") != st:
            break
        at = h.get("at") or at
    if st == "verified":
        sha = (rec.get("verified") or {}).get("sha")
        at = (rec.get("verified") or {}).get("at") or at
        if why.startswith("a review found a defect"):
            defects = [x.get("at") for x in rec.get("reviews") or [] if x.get("sha") == sha and x.get("verdict") == "defect" and x.get("at")]
            at = max([at, *defects], key=lambda s: str(s or "")) if defects else at
    triage = (rec.get("triage") or [{}])[-1]
    if st == "blocked" and triage.get("at") and triage.get("generation") == rec.get("generation"):
        at = triage["at"]
    return at


# -- 6. queue estimate --------------------------------------------------------------------------------------------------------
def queue_estimate(issues: list, cards: dict, results: list[dict], slots: int, at: datetime | None = None, sims: int = 400) -> dict | None:
    """A rough finish time for the released cards still to be built (ready and claimed), from how long past passing runs of
    each size took (forecast.durations) and the agent slots up now, as a range (the middle and the 85th percentile of a
    simulation). Cards already verified wait on a review, not on a build: counted apart (`verified`). `enough` is False when
    a size in the queue has under MIN_RUNS past runs. None when nothing is released."""
    leaves = [(i, cards[i.key]) for i in issues if cards.get(i.key) is not None and cards[i.key].claimable
              and not i.closed and i.state in ("ready", "claimed", "verified")]
    sizes = [c.size for i, c in leaves if i.state in ("ready", "claimed")]
    verified = sum(1 for i, _ in leaves if i.state == "verified")
    if not leaves:
        return None
    out = {"building": len(sizes), "verified": verified, "slots": slots, "enough": False}
    past = forecast.durations(results)
    if not sizes:
        out["enough"] = True
        return out
    if slots < 1 or any(len(past.get(s) or []) < MIN_RUNS for s in set(sizes)):
        return out
    rng = random.Random(len(sizes) * 1000 + sum(len(v) for v in past.values()))   # steady between refreshes
    totals = sorted(sum(rng.choice(past[s]) for s in sizes) / slots for _ in range(sims))
    lo, hi = totals[sims // 2], totals[min(sims - 1, int(sims * 0.85))]
    t = at or now()
    out.update(enough=True, from_minutes=round(lo), to_minutes=round(hi), finish_from=iso(t + timedelta(minutes=lo)),
               finish_to=iso(t + timedelta(minutes=hi)), runs=sum(len(past[s]) for s in set(sizes)))
    return out


# -- 7. control repo traffic ------------------------------------------------------------------------------------------------------
_TRAFFIC: dict[str, tuple[float, dict | None]] = {}
TRAFFIC_TTL_S = 300.0


def traffic(root: Path, days: int = WINDOW_DAYS, ttl: float = TRAFFIC_TTL_S) -> dict | None:
    """Commits to the control repo per day, heartbeat or other, from the local clone's `git log` (one call, kept for `ttl`
    seconds; the clone is the one `build_state` already refreshed, GitHub is never asked). None when it cannot be read."""
    key, t = str(root), time.monotonic()
    hit = _TRAFFIC.get(key)
    if hit and t - hit[0] < ttl:
        return hit[1]
    result = None
    try:
        from .util import run
        first = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        p = run(["git", "log", f"--since={first} 00:00", "--date=format-local:%Y-%m-%d", "--format=%ad\t%s"], cwd=root,
                check=False, timeout=15)
        if p.returncode == 0:
            dates = [(datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days - 1, -1, -1)]
            rows = {d: {"day": d, "heartbeat": 0, "other": 0} for d in dates}
            for line in p.stdout.splitlines():
                day, _, subject = line.partition("\t")
                if day in rows:
                    rows[day]["heartbeat" if HEARTBEAT.match(subject) else "other"] += 1
            result = {"days": list(rows.values()), "heartbeat": sum(r["heartbeat"] for r in rows.values()),
                      "other": sum(r["other"] for r in rows.values())}
    except Exception:
        result = None
    _TRAFFIC[key] = (t, result)
    return result


# -- 8. follow-up notes -----------------------------------------------------------------------------------------------------------------
def followup_summary(root: Path, by_key: dict) -> dict | None:
    """`{notes, cards, keys}`: the notes collected on Follow-ups cards that are still open (followups/<scope>.json holds
    each card's issue and notes). None when there are none."""
    notes, keys = 0, []
    for p in sorted((Path(root) / "followups").glob("*.json")):
        f = read_json(p) or {}
        key = f"{f.get('repo')}#{f.get('issue')}" if f.get("issue") else None
        if key in by_key and _open(by_key[key]) and f.get("notes"):
            notes += len(f["notes"])
            keys.append(key)
    return {"notes": notes, "cards": len(keys), "keys": keys} if keys else None

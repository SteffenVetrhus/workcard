"""One snapshot of a team's Workcard state as a small JSON document, read from a checkout of the control repository.

    python tools/status_snapshot.py <control repo dir> [--out snapshot.json] [--names HOST=Name,HOST=Name]

It needs nothing but the standard library and the control repository's files (workers/, tasks/, events/), so it runs
where `work` is not installed: a cloud routine takes one every hour and stores it for a status page that shows
snapshots, never a live view. It reads only; it never writes to the control repository.

What the control repository does not hold is left out, and the snapshot says so in `not_included`: cards that were
never started (proposed, and ready ones no machine has listed) exist only as GitHub issues.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

OPEN_STATES = ("claimed", "verified", "blocked", "accepted")
SILENT_AFTER_MIN = 30          # a worker whose heartbeat is older than this is shown as not reporting


def _when(text) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _short(text, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _num(key) -> int | None:
    m = re.search(r"#(\d+)$", str(key or ""))
    return int(m.group(1)) if m else None


def _minutes(at: datetime, then) -> int | None:
    t = _when(then)
    return None if t is None else max(0, int((at - t).total_seconds() // 60))


REASONS = ((r"^Waiting for #|^Waiting: |waits for #", "wait on other cards"), (r"^Pinned to ", "pinned to another machine"),
           (r"lacks: ", "need tools this machine lacks"), (r"card needs agent|No agent matching", "need another agent"),
           (r"overlap", "overlap running work"), (r"not approved|approval", "wait for approval"),
           (r"usage limit|over its limit", "agent over its usage limit"), (r"slots? .*busy|are busy", "slots busy"),
           (r"too busy|cpu|free ram|free disk", "machine too busy"))


def reason_kind(text: str) -> str:
    for rx, kind in REASONS:
        if re.search(rx, text or "", re.I):
            return kind
    return "other"


def _update_line(w: dict) -> str:
    """What the machine's automatic update is doing, as one line ("" when nothing)."""
    u = w.get("updating")
    if isinstance(u, dict):
        return _short(f"{u.get('phase') or 'updating'} for the update to {str(u.get('to') or '')[:7]} "
                      f"since {str(u.get('since') or '')[11:16]} UTC", 160)
    return _short(u or w.get("update_wait") or w.get("update_hold") or "", 160)


def machines(root: Path, at: datetime, names: dict, titles: dict) -> list[dict]:
    out = []
    for p in sorted((root / "workers").glob("*.json")):
        w = _json(p)
        if not isinstance(w, dict) or not w.get("host"):
            continue
        age = _minutes(at, w.get("heartbeat"))
        why = w.get("why") if isinstance(w.get("why"), dict) else {}
        kinds: dict[str, int] = {}
        for text in why.values():
            k = reason_kind(str(text))
            kinds[k] = kinds.get(k, 0) + 1
        users = {u.get("key"): u for u in w.get("slot_users") or [] if isinstance(u, dict)}
        running = [{"n": _num(k), "title": _short(titles.get(k, ""), 90), "kind": (users.get(k) or {}).get("kind") or "build",
                    "agent": (users.get(k) or {}).get("vendor") or ""} for k in w.get("running") or []]
        side = [{"n": _num(k), "title": _short(titles.get(k, ""), 90), "kind": u.get("kind") or "", "agent": u.get("vendor") or ""}
                for k, u in users.items() if k not in (w.get("running") or [])]
        load = w.get("load") if isinstance(w.get("load"), dict) else {}
        slots = w.get("slots") if isinstance(w.get("slots"), dict) else {}
        paused = bool(w.get("paused") or w.get("host_paused") or w.get("team_paused"))
        out.append({
            "host": w["host"], "name": names.get(w["host"].lower()) or w["host"],
            "up": age is not None and age <= SILENT_AFTER_MIN, "heartbeat_min": age,
            "version": str(w.get("version") or ""), "commit": str(w.get("commit") or "")[:7],
            "update_target": str(w.get("update_target") or "")[:7],
            "updating": _update_line(w),
            "update_failed": _short(w.get("update_failed") or "", 160),
            "paused": paused, "paused_reason": _short(w.get("paused_reason") or "", 120),
            "running": running + side, "agent_slots": int(slots.get("agent") or 0),
            "idle": _short(w.get("idle") or "", 200), "ready_not_started": len(why),
            "reasons": sorted(({"kind": k, "count": n} for k, n in kinds.items()), key=lambda r: -r["count"])[:4],
            "cpu": load.get("cpu_percent"), "ram_gb": load.get("free_ram_gb"), "disk_gb": load.get("free_disk_gb"),
            "unavailable": sorted((w.get("unavailable") or {}).keys())[:6] if isinstance(w.get("unavailable"), dict) else [],
            "notify_problem": _short(w.get("notify_problem") or "", 160),
        })
    return out


def _since(rec: dict):
    """When the card entered the state it is in: the last history entry that changed to it."""
    hist = [h for h in rec.get("history") or [] if isinstance(h, dict)]
    start = last = None
    for h in hist:
        if h.get("state") == rec.get("state") and (last is None or last.get("state") != rec.get("state")):
            start = h
        last = h
    return (start or last or {}).get("at")


def _review_line(rec: dict) -> str:
    sha = (rec.get("verified") or {}).get("sha")
    seen = {}
    for r in rec.get("reviews") or []:
        if isinstance(r, dict) and r.get("sha") == sha:
            seen[r.get("role")] = r
    parts = [f"{role}: {r.get('verdict')}" + (f" → #{_num(r['correction'])}" if r.get("correction") else "")
             for role, r in seen.items()]
    for role, d in (rec.get("review_dispatch") or {}).items():
        if isinstance(d, dict) and d.get("sha") == sha and role not in seen:
            parts.append(f"{role}: " + ("stopped" if d.get("stopped") else f"attempt {d.get('attempts') or 0}"))
    return "; ".join(parts)


def cards(recs: list[dict], at: datetime) -> dict:
    out = {s: [] for s in OPEN_STATES}
    for rec in recs:
        st = rec.get("state")
        if st not in out:
            continue
        said = next((e for e in reversed(rec.get("director") or []) if isinstance(e, dict)), None)
        tri = next((e for e in reversed(rec.get("triage") or []) if isinstance(e, dict)), None)
        row = {"n": _num(rec.get("key")), "title": _short(rec.get("title"), 110), "team": rec.get("team") or "",
               "host": rec.get("worker") or "", "generation": rec.get("generation"), "min": _minutes(at, _since(rec))}
        if st == "blocked":
            row["why"] = _short(rec.get("blocked_reason"), 220)
            row["lead"] = (tri or {}).get("action") if (tri or {}).get("generation") == rec.get("generation") else ""
            row["director"] = (said or {}).get("action") if (said or {}).get("generation") == rec.get("generation") else ""
            row["note"] = _short((said or tri or {}).get("note"), 260)
        if st == "verified":
            row["reviews"] = _short(_review_line(rec), 200)
            row["risk"] = (rec.get("risk") or {}).get("tier") or ""
            row["director"] = (said or {}).get("action") if (said or {}).get("generation") == rec.get("generation") else ""
        if st == "accepted":
            mf = rec.get("merge_failure")
            row["why"] = _short((mf.get("detail") or mf.get("why")) if isinstance(mf, dict) else "", 200)
        out[st].append(row)
    for rows in out.values():
        rows.sort(key=lambda r: -(r["min"] or 0))
    return out


def events(root: Path, at: datetime, hours: int = 24) -> list[dict]:
    rows, start = [], at - timedelta(hours=hours)
    for day in sorted({start.strftime("%Y-%m-%d"), (start + timedelta(days=1)).strftime("%Y-%m-%d"), at.strftime("%Y-%m-%d")}):
        try:
            lines = (root / "events" / f"{day}.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t = _when(e.get("at"))
            if t and start <= t <= at and e.get("state"):
                rows.append({"at": t, "n": _num(e.get("key")), "state": e["state"], "from": e.get("from") or "",
                             "title": _short(e.get("title"), 100)})
    rows.sort(key=lambda r: r["at"])
    return rows


def snapshot(root: Path, at: datetime | None = None, names: dict | None = None) -> dict:
    at = at or datetime.now(timezone.utc)
    recs = [r for r in (_json(p) for p in (root / "tasks").glob("*/*.json")) if isinstance(r, dict) and r.get("key")]
    titles = {r["key"]: r.get("title") or "" for r in recs}
    ms = machines(root, at, names or {}, titles)
    open_cards = cards(recs, at)
    ev = events(root, at)
    hour0 = at.replace(minute=0, second=0, microsecond=0)
    per_hour = []
    for back in range(23, -1, -1):
        lo = hour0 - timedelta(hours=back)
        hits = [e for e in ev if lo <= e["at"] < lo + timedelta(hours=1)]
        per_hour.append({"h": lo.strftime("%Y-%m-%dT%H"), "merged": sum(e["state"] == "merged" for e in hits),
                         "verified": sum(e["state"] == "verified" for e in hits),
                         "blocked": sum(e["state"] == "blocked" for e in hits)})
    midnight = at - timedelta(hours=24)
    ready = max((m["ready_not_started"] for m in ms if m["up"]), default=0)
    recent = [{"at": e["at"].isoformat(timespec="minutes"), "n": e["n"], "state": e["state"], "title": e["title"]}
              for e in ev if e["state"] in ("merged", "verified", "blocked", "accepted", "cancelled", "superseded")][-25:]
    return {
        "at": at.isoformat(timespec="seconds"), "hour": at.strftime("%Y-%m-%dT%H"), "schema": 1,
        "counts": {"building": len(open_cards["claimed"]), "in_review": len(open_cards["verified"]),
                   "blocked": len(open_cards["blocked"]), "merge_queue": len(open_cards["accepted"]),
                   "ready_not_started": ready,
                   "merged_24h": len({e["n"] for e in ev if e["state"] == "merged" and e["at"] >= midnight}),
                   "machines_up": sum(m["up"] for m in ms), "machines": len(ms),
                   "idle_machines": sum(1 for m in ms if m["up"] and not m["paused"] and not m["running"])},
        "machines": ms,
        "blocked": open_cards["blocked"][:30], "in_review": open_cards["verified"][:40],
        "building": open_cards["claimed"][:20], "merge_queue": open_cards["accepted"][:20],
        "recent": list(reversed(recent)), "per_hour": per_hour,
        "not_included": "Cards that were never started (proposed, and ready ones no machine lists) are GitHub issues "
                        "only and are not counted here.",
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("control", help="a checkout of the team's Workcard control repository")
    p.add_argument("--out", help="write the snapshot here instead of printing it")
    p.add_argument("--names", default="", help="friendlier machine names: HOST=Name,HOST=Name")
    a = p.parse_args(argv)
    root = Path(a.control)
    if not (root / "workers").is_dir() or not (root / "tasks").is_dir():
        print(f"{root} is not a Workcard control repository (no workers/ and tasks/)", file=sys.stderr)
        return 2
    names = {k.strip().lower(): v.strip() for k, _, v in (x.partition("=") for x in a.names.split(",")) if k.strip() and v.strip()}
    text = json.dumps(snapshot(root, names=names), ensure_ascii=False, indent=1)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"snapshot written: {a.out} ({len(text.encode('utf-8'))} bytes)")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

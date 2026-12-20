"""The dashboard's "Running now" rows and the task details page (`#task/<repo>/<n>`, `/api/task?key=`).

Pure builders over state Workcard already records: the control repo's task records, claims, worker heartbeats,
run snapshots (state.json, ledger.jsonl copied by heartbeats), results and lead runs, plus the cards on the issues.
Nothing new is tracked; the only inference is marked as such (a card claimed right after another released
overlapping paths probably waited for it: the worker's refusal is not recorded anywhere durable).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import state as task_state, why as why_mod
from .taskspec import CardError, parse_card
from .util import now, parse_iso, read_json, scopes_overlap

KEY_RE = re.compile(r"([\w.-]+/[\w.-]+#\d+)")
INFER_WINDOW_MIN = 90          # a card claimed this soon after another released overlapping paths probably waited on it
REVIEW_WINDOW_MIN = 40         # a dispatched review with no verdict yet counts as running this long
MAX_NODES = 40
HOLD_STATES = task_state.HOLDING


def _clip(text, n: int) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


def _card(issue):
    try:
        return parse_card(issue.body)
    except CardError:
        return None


def _num(key: str) -> int:
    return int(key.rpartition("#")[2])


def _repo(key: str) -> str:
    return key.rpartition("#")[0]


def _at(rec_or_none, *path) -> str | None:
    cur = rec_or_none or {}
    for p in path:
        cur = (cur or {}).get(p) if isinstance(cur, dict) else None
    return cur if isinstance(cur, str) else None


def _minutes(since: str | None, t) -> float | None:
    if not since:
        return None
    try:
        return round((t - parse_iso(since)).total_seconds() / 60, 1)
    except (TypeError, ValueError):
        return None


def task_url(key: str) -> str:
    """The dashboard's own link to a task page: #task/<owner>/<repo>/<n>."""
    return f"#task/{_repo(key)}/{_num(key)}"


def issue_url(key: str) -> str:
    return f"https://github.com/{_repo(key)}/issues/{_num(key)}"


# -- running now ------------------------------------------------------------------------------------
def _model(meta: dict, ledger_lines: list[dict], cfg, vendor: str | None) -> str | None:
    """The model a run uses: recorded by the adapter in the ledger when the vendor says it, else the adapter's config."""
    if meta.get("model"):
        return str(meta["model"])
    for ev in reversed(ledger_lines):
        if ev.get("kind") == "model" and ev.get("model"):
            return str(ev["model"])
    return configured_model(cfg, vendor)


def configured_model(cfg, vendor: str | None) -> str | None:
    """The model a vendor's adapter config names (`model`, or `--model` in its args); None when it leaves it to the CLI."""
    a = (getattr(cfg, "adapters", None) or {}).get(vendor or "") or {}
    if a.get("model"):
        return str(a["model"])
    args = [str(x) for x in (a.get("args") or [])]
    for i, x in enumerate(args):
        if x == "--model" and i + 1 < len(args):
            return args[i + 1]
        if x.startswith("--model="):
            return x.split("=", 1)[1]
    return None


def _ledger_tail(run_dir: Path, keep: int = 400) -> list[dict]:
    try:
        lines = (run_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines()[-keep:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def last_event(ledger_lines: list[dict]) -> dict | None:
    """The newest ledger event as a person reads it: {at, text, kind}. Usage updates are skipped in favour of the last
    thing the agent did, unless they are all there is."""
    def text(ev):
        k = ev.get("kind")
        if k == "tool":
            files = ev.get("files") or []
            return (ev.get("tool") or "tool") + (f" {files[0]}" if files else "") + (f" (+{len(files) - 1})" if len(files) > 1 else "")
        if k == "fm":
            return f"work {ev.get('tool') or ''}".strip()
        if k == "warn":
            return _clip(ev.get("msg"), 160)
        if k == "cloud_session":
            return "cloud session started"
        if k == "cloud_denied":
            return "cloud session: a tool call was denied"
        if k == "usage":
            return "usage update"
        if k == "model":
            return f"model {ev.get('model')}"
        return k or "event"
    for ev in reversed(ledger_lines):
        if ev.get("kind") != "usage":
            return {"at": ev.get("ts"), "text": text(ev), "kind": ev.get("kind")}
    if ledger_lines:
        ev = ledger_lines[-1]
        return {"at": ev.get("ts"), "text": text(ev), "kind": ev.get("kind")}
    return None


def _pct(used, cap):
    return round(100 * used / cap) if cap and used is not None else None


def running_view(cfg, root: Path, claims: list[dict], recs: dict, by_key: dict, workers: list[dict],
                 snapshot=None, t=None, lead_minutes: float = 15.0) -> list[dict]:
    """One row per run on every machine, sorted by machine: builds (claims), review sessions dispatched and not yet
    reported (`review_dispatch` without a matching verdict), and each live worker's free agent slots as empty rows.
    `snapshot(claim)` (the dashboard's meters) is merged into build rows when given, so older readers still work."""
    from .dashboard import session_url
    t = t or now()
    root = Path(root)
    rows: list[dict] = []
    for c in claims:
        if c.get("vendor") == "requeue" or c.get("expired"):
            continue
        key = c["key"]
        i, rec = by_key.get(key), recs.get(key) or {}
        d = root / "runs" / task_state.key_path(key) / c["run_id"]
        st = read_json(d / "state.json", {}) or {}
        meta = read_json(d / "card.json", {}) or {}
        budget = (meta.get("card") or {}).get("budget") or {}
        ledger = _ledger_tail(d)
        elapsed = _minutes(st.get("started_at") or c.get("claimed_at"), t)
        vendor = c.get("vendor")
        is_job = str(vendor or "").startswith("job:")
        session = next((ev.get("session") for ev in ledger if ev.get("kind") == "cloud_session"), None)
        row = {"kind": "job" if is_job else "build", "key": key, "number": _num(key), "repo": _repo(key),
               "title": i.title if i else (meta.get("title") or ""), "state": (i.state if i else None) or rec.get("state") or "claimed",
               "vendor": vendor, "model": _model(meta, ledger, cfg, vendor), "host": c.get("worker"),
               "generation": c.get("generation") or rec.get("generation"), "run_id": c["run_id"],
               "elapsed_min": elapsed, "budget_min": budget.get("minutes"), "elapsed_pct": _pct(elapsed, budget.get("minutes")),
               "tokens": st.get("tokens"), "tokens_budget": None if is_job else budget.get("tokens"),
               "tokens_pct": None if is_job else _pct(st.get("tokens"), budget.get("tokens")),
               "tool_calls": st.get("tool_calls"), "tool_calls_budget": None if is_job else budget.get("tool_calls"),
               "usd": st.get("usd"), "last": last_event(ledger), "session_url": session_url(session),
               "snapshot": bool(st), "url": task_url(key), "expires_at": c.get("expires_at")}
        if snapshot is not None:
            row.update({k: v for k, v in snapshot(c).items() if k == "meters"})
        rows.append(row)
    # review sessions: dispatched (take_review) and no verdict for that role on that commit yet
    roles_cfg = getattr(cfg, "reviews", None) or {}
    for key, rec in recs.items():
        if (rec or {}).get("state") != "verified":
            continue
        sha = _at(rec, "verified", "sha")
        done = {(r.get("role"), r.get("sha")) for r in rec.get("reviews") or []}
        for role, disp in (rec.get("review_dispatch") or {}).items():
            if not isinstance(disp, dict) or disp.get("sha") != sha or (role, sha) in done                     or ("open" in disp and not disp["open"]):       # an ended attempt is no running review (2026-11-25)
                continue
            age = _minutes(disp.get("at"), t)
            if age is None or age > REVIEW_WINDOW_MIN:
                continue
            i = by_key.get(key)
            vendor = (roles_cfg.get(role) or {}).get("vendor")
            if not vendor:
                try:
                    from . import studio
                    team = studio.teams(cfg).get(rec.get("team") or "")
                    vendor = team.lead if team else None
                except Exception:
                    vendor = None
            run_id = f"{_at(rec, 'verified', 'run_id') or rec.get('run_id')}-{role}"
            d = root / "runs" / task_state.key_path(key) / run_id
            st = read_json(d / "state.json", {}) or {}
            ledger = _ledger_tail(d)
            rows.append({"kind": "review", "role": role, "key": key, "number": _num(key), "repo": _repo(key),
                         "title": i.title if i else rec.get("title") or "", "state": "verified", "vendor": vendor,
                         "model": _model({}, ledger, cfg, vendor), "host": disp.get("by"), "generation": rec.get("generation"),
                         "run_id": run_id, "elapsed_min": age, "budget_min": lead_minutes, "elapsed_pct": _pct(age, lead_minutes),
                         "tokens": st.get("tokens"), "tokens_budget": None, "tokens_pct": None,
                         "tool_calls": st.get("tool_calls"), "tool_calls_budget": None, "usd": st.get("usd"),
                         "last": last_event(ledger), "session_url": None, "snapshot": bool(st), "url": task_url(key),
                         "sha": sha, "attempt": disp.get("attempts")})
    # free slots on live, unpaused workers
    from .config import silent_after_for, silent_after_seconds, silent_grace_seconds
    try:
        fallback, grace = silent_after_seconds(cfg), silent_grace_seconds(cfg)
    except Exception:                                          # a bare cfg: three heartbeats, as before
        fallback = 3 * float(getattr(cfg, "heartbeat_seconds", 60) or 60)
        grace = max(2 * float(getattr(cfg, "heartbeat_seconds", 60) or 60), 120.0)
    for w in workers:
        if not w or not w.get("heartbeat"):
            continue
        age = (t - parse_iso(w["heartbeat"])).total_seconds()
        if age > silent_after_for(w, fallback, grace) or w.get("paused") or w.get("team_paused"):
            continue
        users = why_mod.slot_users(w)                          # builds and the reviews that hold an agent slot
        for pool in ["agent", *why_mod.own_pools(w)]:          # and each vendor's own pool (#102), e.g. api
            try:
                total = int((w.get("slots") or {}).get(pool) or 0)
            except (TypeError, ValueError):
                total = 0
            used = sum(1 for r in rows if r["host"] == w.get("host") and r["kind"] == "build") if users is None                 else sum(1 for u in users if u.get("slot") == pool)
            free = min(8, max(0, total - used))
            rows.extend({"kind": "free", "host": w.get("host"), "key": None, "title": "", "state": None,
                         "vendor": None if pool == "agent" else ", ".join((w.get("pools") or {}).get(pool) or []) or None,
                         "slot": pool,
                         "model": None, "generation": None, "elapsed_min": None, "budget_min": None, "elapsed_pct": None,
                         "tokens": None, "tokens_budget": None, "tokens_pct": None, "tool_calls": None,
                         "tool_calls_budget": None, "last": None, "session_url": None, "url": None} for _ in range(free))
    order = {"build": 0, "job": 1, "review": 2, "free": 3}
    rows.sort(key=lambda r: ((r.get("host") or "~"), order.get(r["kind"], 9), r.get("key") or ""))
    return rows


# -- task details -----------------------------------------------------------------------------------
UP_RELS = (("depends_on", "depends on"), ("base_from", "starts from"), ("corrects", "corrects"), ("fixes", "fixes"),
           ("after", "after"), ("build_on", "builds on"), ("integrates", "integrates"))


def upstream(card, rec: dict | None, repo: str) -> list[tuple[str, str]]:
    """(key, relation) for everything this task is built from, from the card; from the record when the card is gone."""
    out, seen = [], set()
    if card is not None:
        for field, rel in UP_RELS:
            v = getattr(card, field, None)
            for n in (v if isinstance(v, list) else [v]):
                if n is not None and (f"{repo}#{n}", rel) not in seen:
                    seen.add((f"{repo}#{n}", rel))
                    out.append((f"{repo}#{n}", rel))
    rec = rec or {}
    for field, rel in (("corrects", "corrects"), ("fixes", "fixes")):
        k = rec.get(field)
        if k and not any(x == k for x, _ in out):
            out.append((k, rel))
    for k in rec.get("integrates") or []:
        if not any(x == k for x, _ in out):
            out.append((k, "integrates"))
    return out


def chain_end(key: str, recs: dict) -> str:
    """Follow a superseded task to the correction that carries its work now."""
    seen = set()
    while key not in seen:
        seen.add(key)
        nxt = (recs.get(key) or {}).get("superseded_by")
        if not nxt:
            return key
        key = nxt
    return key


def chain_keys(key: str, recs: dict) -> list[str]:
    """The correction chain from `key` onwards (superseded_by links), `key` first."""
    out = []
    while key and key not in out:
        out.append(key)
        key = (recs.get(key) or {}).get("superseded_by")
    return out


def _scope_of(card, rec: dict | None, claim: dict | None) -> list[str]:
    paths = []
    if card is not None:
        paths += list(card.scope.paths) + list(card.exclusive)
    if claim:
        paths += list(claim.get("scope") or []) + list(claim.get("exclusive") or [])
    paths += list(((rec or {}).get("holds") or {}).get("exclusive") or [])
    return [p for p in paths if p]


def _first(rec: dict, prefix: str) -> str | None:
    for h in rec.get("history") or []:
        if str(h.get("event") or "").startswith(prefix):
            return h.get("at")
    return None


def _released_at(rec: dict) -> str | None:
    for h in rec.get("history") or []:
        if h.get("state") in task_state.RELEASES_HOLDS:
            return h.get("at")
    return None


def state_hint(key: str, recs: dict, by_key: dict, claims_by: dict) -> str:
    """One plain clause about where a related task stands, e.g. "accepted, in the merge queue"."""
    rec = recs.get(key) or {}
    i = by_key.get(key)
    st = rec.get("state") or (i.state if i else None)
    n = f"#{_num(key)}"
    if st == "superseded":
        end = chain_end(key, recs)
        if end != key:
            return f"{n} is superseded; lands with #{_num(end)} ({state_hint(end, recs, by_key, claims_by).partition(' ')[2] or 'pending'})"
        return f"{n} is superseded"
    if st == "accepted":
        fail = rec.get("merge_failure") or {}
        if fail:
            return f"{n} accepted, but cannot land yet: {_clip(fail.get('detail'), 120)}"
        return f"{n} accepted, in the merge queue"
    if st in ("merged", "done"):
        return f"{n} landed" if st == "merged" else f"{n} done"
    if st == "verified":
        return f"{n} verified, waiting for acceptance"
    if st == "claimed":
        c = claims_by.get(key) or {}
        return f"{n} running on {c.get('worker') or rec.get('worker') or 'a worker'}"
    if st == "blocked":
        return f"{n} blocked: {_clip(rec.get('blocked_reason'), 120)}" if rec.get("blocked_reason") else f"{n} blocked"
    if st == "cancelled":
        return f"{n} cancelled"
    if st in (None, "ready"):
        return f"{n} not started" + (" (ready)" if (i and i.state == "ready") else "")
    return f"{n} {st}"


def build_graph(cfg, key: str, issues: list, recs: dict, claims: list[dict], workers: list[dict], t=None) -> dict:
    """{nodes: [{key, number, repo, title, state, kind, hint, url}], edges: [{from, to, rel, live, inferred}], hints: [str]}.

    kind: self | up (built from) | down (waits on it) | blocker (holds it up right now) | blocked (it holds up right now)
    | history (held it up, or it held them up, earlier). Colour is the node's state; the kind is where it sits."""
    t = t or now()
    by_key = {i.key: i for i in issues}
    cards = {i.key: _card(i) for i in issues}
    claims_by = {c["key"]: c for c in claims if not c.get("expired") and c.get("vendor") != "requeue"}
    repo = _repo(key)
    me_issue, me_card, me_rec = by_key.get(key), cards.get(key), recs.get(key) or {}
    me_state = me_rec.get("state") or (me_issue.state if me_issue else None)
    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    hints: list[str] = []

    def node(k: str, kind: str, hint: str = "") -> dict:
        if k in nodes:
            if nodes[k]["kind"] in ("history",) and kind not in ("history",):
                nodes[k]["kind"] = kind
            if hint and not nodes[k]["hint"]:
                nodes[k]["hint"] = hint
            return nodes[k]
        r, i = recs.get(k) or {}, by_key.get(k)
        nodes[k] = {"key": k, "number": _num(k), "repo": _repo(k), "title": _clip(i.title if i else r.get("title") or "", 80),
                    "state": r.get("state") or (i.state if i else None) or ("backlog" if i else "unknown"),
                    "kind": kind, "hint": hint, "url": task_url(k)}
        return nodes[k]

    def edge(a: str, b: str, rel: str, live: bool = False, inferred: bool = False) -> None:
        if not any(e["from"] == a and e["to"] == b and e["rel"] == rel for e in edges):
            edges.append({"from": a, "to": b, "rel": rel, "live": live, "inferred": inferred})

    node(key, "self")
    # upstream: what it is built from. A replaced (superseded) card is shown as the correction that carries its work
    # now, with a note of what it replaces: the owner reads where the work stands, not the chain it went through.
    for uk, rel in upstream(me_card, me_rec, repo):
        h = state_hint(uk, recs, by_key, claims_by)
        hints.append(f"{rel} {h}")
        end = chain_end(uk, recs) if (recs.get(uk) or {}).get("state") == "superseded" else uk
        if end != uk and key in chain_keys(uk, recs):
            end = uk                                       # the chain runs through this very card: show the card it corrects
        if end != uk:
            n = node(end, "up", f"{state_hint(end, recs, by_key, claims_by)} (replaces #{_num(uk)})")
            n.setdefault("replaces", []).append(_num(uk))
            edge(end, key, rel)
            continue
        node(uk, "up", h)
        edge(uk, key, rel)
    for uk in (me_rec.get("inputs") or {}):
        if uk not in nodes:
            node(uk, "up", state_hint(uk, recs, by_key, claims_by))
            edge(uk, key, "built on")
    # downstream: cards waiting on it, its correction, merge fixes
    for i in issues:
        if i.key == key or i.repo != repo:
            continue
        c = cards.get(i.key)
        for uk, rel in upstream(c, recs.get(i.key), i.repo):
            if uk == key:
                node(i.key, "down", f"#{i.number} {rel} this" + ("; it waits for this to land" if rel in ("depends on", "starts from") else ""))
                edge(key, i.key, rel)
    if me_rec.get("superseded_by"):
        sb = me_rec["superseded_by"]
        node(sb, "down", state_hint(sb, recs, by_key, claims_by))
        edge(key, sb, "superseded by")
        hints.append(f"this task is superseded; its work lands with {state_hint(sb, recs, by_key, claims_by)}")
    for k, r in recs.items():
        fail = (r or {}).get("merge_failure") or {}
        if fail.get("fix") == key:
            node(k, "down", f"#{_num(k)} cannot land until this merge fix does")
            edge(key, k, "merge fix for")
    fail = me_rec.get("merge_failure") or {}
    if fail.get("fix"):
        node(fail["fix"], "up", state_hint(fail["fix"], recs, by_key, claims_by))
        edge(fail["fix"], key, "waits for" if fail.get("waits_for") else "fix task")
        hints.append(f"cannot land: {_clip(fail.get('detail'), 160)}; {'waits for' if fail.get('waits_for') else 'fix task'} "
                     f"{state_hint(fail['fix'], recs, by_key, claims_by)}")
    # right now: who holds it up, and whom it holds up
    mine = _scope_of(me_card, me_rec, claims_by.get(key))
    lineage = task_state.ancestry(list(recs.values()), [k for k, _ in upstream(me_card, me_rec, repo)
                                                        if _ in ("corrects", "fixes", "integrates")]) | {key}
    if me_state in (None, "ready") and me_card is not None:
        for k, r in recs.items():
            if k in lineage or (r or {}).get("state") not in HOLD_STATES or task_state.code_repo(r) != (me_card.repo or repo):
                continue
            from . import studio
            reserved = studio.live_holds(cfg, r)             # the claim's own rule: a parked card reserves less
            held = reserved["exclusive"]
            groups = set(reserved["groups"]) & set(me_card.groups)
            if held and scopes_overlap(mine, held):
                node(k, "blocker", f"#{_num(k)} ({r.get('state')}) holds paths this card needs: {', '.join(held[:2])}")
                edge(k, key, "holds paths", live=True)
                hints.append(f"waiting on {state_hint(k, recs, by_key, claims_by)} (exclusive paths)")
            elif groups:
                node(k, "blocker", f"#{_num(k)} holds group {', '.join(sorted(groups))}")
                edge(k, key, "holds group", live=True)
                hints.append(f"waiting on {state_hint(k, recs, by_key, claims_by)} (group {', '.join(sorted(groups))})")
        for k, c in claims_by.items():
            if k in lineage or k in nodes and nodes[k]["kind"] == "blocker" or c.get("repo") != (me_card.repo or repo):
                continue
            if scopes_overlap(list(me_card.scope.paths), (c.get("scope") or []) + (c.get("exclusive") or [])):
                node(k, "blocker", f"#{_num(k)} running on {c.get('worker')} in the same paths")
                edge(k, key, "scope overlap", live=True)
                hints.append(f"waiting on #{_num(k)} running on {c.get('worker')} (scope overlap)")
        for host, reason in why_mod.worker_reasons(cfg, workers, key):
            for k in KEY_RE.findall(reason):
                if k != key and k not in nodes:
                    node(k, "blocker", f"{host}: {_clip(reason, 140)}")
                    edge(k, key, "worker skipped it", live=True)
    if me_state in HOLD_STATES:
        for i in issues:
            if i.key == key or i.key in lineage or i.repo != repo:
                continue
            r = recs.get(i.key) or {}
            if (r.get("state") or i.state) not in (None, "ready") or i.state not in ("ready", None) or i.closed:
                continue
            c = cards.get(i.key)
            if c is None:
                continue
            theirs = list(c.scope.paths) + list(c.exclusive)
            if mine and scopes_overlap(theirs, mine):
                node(i.key, "blocked", f"#{i.number} cannot start while this holds its paths")
                edge(key, i.key, "holds its paths", live=True)
        for w in workers:
            if not w or not why_mod._alive(cfg, w):
                continue
            for k, reason in (w.get("why") or {}).items():
                if k != key and key in KEY_RE.findall(str(reason)) and k not in nodes:
                    node(k, "blocked", f"{w.get('host')}: {_clip(reason, 140)}")
                    edge(key, k, "worker skipped it", live=True)
    # history: recorded, then inferred from timing
    for k, r in recs.items():
        if k == key or not r:
            continue
        for s in r.get("rebuilt_for") or []:
            if (s or {}).get("key") == key:
                node(k, "history", f"#{_num(k)} was rebuilt when this moved")
                edge(key, k, "forced a rebuild")
    for s in me_rec.get("rebuilt_for") or []:
        if (s or {}).get("key"):
            node(s["key"], "history", f"this was rebuilt when #{_num(s['key'])} moved")
            edge(s["key"], key, "moved under it")
    for rv in me_rec.get("reviews") or []:
        if rv.get("correction"):
            node(rv["correction"], "history" if rv["correction"] not in nodes else nodes[rv["correction"]]["kind"],
                 f"#{_num(rv['correction'])} corrects the {rv.get('role')} review's defect")
            edge(key, rv["correction"], "correction filed")
    released = _released_at(me_rec)
    my_first = _first(me_rec, "claimed")
    if mine:
        scope_of = {}
        for i in issues:
            r, c = recs.get(i.key) or {}, cards.get(i.key)
            if i.repo == repo and c is not None and r.get("history"):
                scope_of[i.key] = list(c.scope.paths) + list(c.exclusive) + list((r.get("holds") or {}).get("exclusive") or [])
        near = {k: s for k, s in scope_of.items() if k != key and scopes_overlap(s, mine)}

        def nearest_release_before(k: str, first: str) -> str | None:
            """Of every card whose paths overlap `k`'s, the one that released them last before `k` started: the
            likeliest thing it waited for. A correction claimed right after the card it corrects released is not
            attributed to some merge an hour earlier."""
            best, best_at = None, None
            for o, s in scope_of.items():
                if o == k or not scopes_overlap(s, scope_of[k]):
                    continue
                rel = _released_at(recs.get(o) or {})
                if rel and rel <= first and (best_at is None or rel > best_at):
                    best, best_at = o, rel
            return best

        for k in near:
            if k in nodes:
                continue
            r = recs.get(k) or {}
            their_first, their_released = _first(r, "claimed"), _released_at(r)
            if released and their_first and nearest_release_before(k, their_first) == key:
                gap = (parse_iso(their_first) - parse_iso(released)).total_seconds() / 60
                if 0 <= gap <= INFER_WINDOW_MIN:
                    node(k, "history", f"#{_num(k)} started {round(gap)} min after this released its paths (probably waited on it)")
                    edge(key, k, "probably held it up", inferred=True)
                    continue
            if their_released and my_first and key in scope_of and nearest_release_before(key, my_first) == k:
                gap = (parse_iso(my_first) - parse_iso(their_released)).total_seconds() / 60
                if 0 <= gap <= INFER_WINDOW_MIN:
                    node(k, "history", f"this started {round(gap)} min after #{_num(k)} released its paths (probably waited on it)")
                    edge(k, key, "probably held it up", inferred=True)
    plain = plain_lists(key, nodes, edges, recs, by_key, claims_by)
    if len(nodes) > MAX_NODES:                         # keep the picture readable: the self node and the nearest kinds first
        rank = {"self": 0, "blocker": 1, "up": 2, "down": 3, "blocked": 4, "history": 5}
        keep = {n["key"] for n in sorted(nodes.values(), key=lambda n: (rank.get(n["kind"], 9), n["number"]))[:MAX_NODES]}
        nodes = {k: v for k, v in nodes.items() if k in keep}
        edges = [e for e in edges if e["from"] in keep and e["to"] in keep]
    return {"nodes": list(nodes.values()), "edges": edges, "hints": hints, **plain}


def plain_state(key: str, recs: dict, by_key: dict, claims_by: dict) -> str:
    """Where a task stands, in the words a person uses (no state names): "running on WIN", "checks passed, waiting for
    review", "accepted, waiting to merge", "not started"..."""
    rec = recs.get(key) or {}
    i = by_key.get(key)
    st = rec.get("state") or (i.state if i else None)
    if st == "claimed":
        c = claims_by.get(key) or {}
        return f"running on {c.get('worker') or rec.get('worker') or 'a worker'}"
    if st == "verified":
        return "checks passed, waiting for review"
    if st == "accepted":
        fail = rec.get("merge_failure") or {}
        return f"accepted, but cannot merge yet: {_clip(fail.get('detail'), 100)}" if fail else "accepted, waiting to merge"
    if st == "merged":
        return "merged"
    if st == "done":
        return "done"
    if st == "blocked":
        return f"blocked: {_clip(rec.get('blocked_reason'), 120)}" if rec.get("blocked_reason") else "blocked"
    if st == "cancelled":
        return "cancelled"
    if st == "superseded":
        return f"replaced by #{_num(rec['superseded_by'])}" if rec.get("superseded_by") else "replaced"
    if st == "ready" or (st is None and i and i.state == "ready"):
        return "ready to start"
    if i and i.state == "proposed":
        return "proposed, not approved yet"
    return "not started"


def plain_lists(key: str, nodes: dict, edges: list[dict], recs: dict, by_key: dict, claims_by: dict) -> dict:
    """The top of the task page, in plain words: what it still waits on (unmet upstream, with a replaced card resolved
    to the correction that carries its work; and whatever holds it up right now) and what waits on it. History
    (rebuilds, inferred earlier blocks) is listed apart, for the collapsed section at the bottom.
    Each item: {key, number, title, state, text, url, live}."""
    def item(k: str, text: str, live: bool = False) -> dict:
        n = nodes.get(k) or {}
        r, i = recs.get(k) or {}, by_key.get(k)
        return {"key": k, "number": _num(k), "title": n.get("title") or _clip(i.title if i else r.get("title") or "", 80),
                "state": n.get("state") or r.get("state") or (i.state if i else None) or "unknown", "text": text,
                "url": task_url(k), "live": live}

    waits_on, waiting, history, seen = [], [], [], set()
    for e in edges:
        a, b, rel = e["from"], e["to"], e["rel"]
        if b == key and nodes.get(a, {}).get("kind") in ("up", "blocker"):
            if a in seen:
                continue
            seen.add(a)
            r = recs.get(a) or {}
            if r.get("state") in ("merged", "done") and nodes[a]["kind"] == "up":
                continue                                       # landed: nothing to wait for
            if nodes[a].get("replaces"):
                waits_on.append(item(a, f"{plain_state(a, recs, by_key, claims_by)} (replaces "
                                       f"{', '.join('#' + str(n) for n in nodes[a]['replaces'])}, which this {rel})"))
                continue
            if nodes[a]["kind"] == "blocker":
                how = {"scope overlap": "working in the same files", "holds paths": "holds files this card needs",
                       "holds group": "holds a group this card needs", "worker skipped it": "a worker skipped this card because of it"}.get(rel, rel)
                waits_on.append(item(a, f"{plain_state(a, recs, by_key, claims_by)}; {how}", live=True))
            else:
                waits_on.append(item(a, f"{plain_state(a, recs, by_key, claims_by)} (this {rel} it)"))
        elif a == key and nodes.get(b, {}).get("kind") in ("down", "blocked"):
            if b in seen:
                continue
            seen.add(b)
            if nodes[b]["kind"] == "blocked":
                waiting.append(item(b, f"{plain_state(b, recs, by_key, claims_by)}; cannot start while this holds its files", live=True))
            elif rel == "superseded by":
                waiting.append(item(b, f"{plain_state(b, recs, by_key, claims_by)}; it replaces this card"))
            else:
                waiting.append(item(b, f"{plain_state(b, recs, by_key, claims_by)}; it {rel} this"))
        elif nodes.get(a, {}).get("kind") == "history" or nodes.get(b, {}).get("kind") == "history":
            other = b if a == key else a
            if other in seen:
                continue
            seen.add(other)
            history.append(item(other, nodes[other].get("hint") or rel))
    return {"waits_on": waits_on, "waiting_on_it": waiting, "history": history}


def timeline(key: str, rec: dict, results: list[dict], lead_runs: list[dict]) -> list[dict]:
    """Every dated thing that happened to the task, oldest first: generations, verifier results, reviews, acceptance,
    merge, lead triages. {at, kind, text, state?, ok?, generation?}"""
    rec = rec or {}
    out = []
    for h in rec.get("history") or []:
        ev = str(h.get("event") or "")
        kind = "generation" if ev.startswith("claimed generation") else "state"
        out.append({"at": h.get("at"), "kind": kind, "text": ev or (h.get("state") or ""), "state": h.get("state")})
    for r in results:
        if r.get("key") != key or not r.get("finished_at"):
            continue
        stages = r.get("acceptance") or []
        bad = [a for a in stages if not a.get("ok")]
        text = (f"checks passed ({len(stages)})" if r.get("ok") and stages else "run passed" if r.get("ok")
                else f"{len(bad)} of {len(stages)} check(s) failed" if bad else "run failed")
        if r.get("preflight"):
            text = "pre-flight: the base was already red"
        out.append({"at": r["finished_at"], "kind": "run", "text": f"generation {r.get('generation') or '?'} on {r.get('host') or '?'} "
                    f"({r.get('vendor') or '?'}): {text}", "ok": bool(r.get("ok")), "generation": r.get("generation"),
                    "run_id": r.get("run_id"), "sha": (r.get("tested_sha") or "")[:12] or None})
    for rv in rec.get("reviews") or []:
        extra = f"; correction {rv['correction']}" if rv.get("correction") else f"; no correction: {_clip(rv['no_correction'], 80)}" if rv.get("no_correction") else ""
        out.append({"at": rv.get("at"), "kind": "review", "text": f"{rv.get('role')} review by {rv.get('by')}: {rv.get('verdict')}"
                    + (f" — {_clip(rv.get('note'), 160)}" if rv.get("note") else "") + extra, "ok": rv.get("verdict") == "pass",
                    "role": rv.get("role"), "verdict": rv.get("verdict"), "by": rv.get("by"), "sha": (rv.get("sha") or "")[:12] or None})
    for lr in lead_runs:
        if lr.get("key") == key and lr.get("finished_at"):
            out.append({"at": lr["finished_at"], "kind": "lead", "text": f"{(lr.get('role') or 'lead').replace('-', ' ')} session ({lr.get('vendor')})"
                        + (f", ${lr['cost_usd']:.2f}" if lr.get("cost_usd") else ""), "ok": True})
    acc = rec.get("accepted") or {}
    if acc.get("at"):
        out.append({"at": acc["at"], "kind": "accepted", "text": f"accepted {str(acc.get('sha') or '')[:12]} by {acc.get('by')}"
                    + (" (defects overridden)" if acc.get("overrode_defects") else ""), "ok": True, "sha": str(acc.get("sha") or "")[:12]})
    mg = rec.get("merged") or {}
    if mg.get("at"):
        out.append({"at": mg["at"], "kind": "merged", "text": f"merged into {mg.get('into') or 'the base'}" + (f" as {str(mg.get('sha'))[:12]}" if mg.get("sha") else ""), "ok": True})
    for f in rec.get("failures") or []:
        if f.get("at") and not any(e["kind"] == "run" and e.get("run_id") == f.get("run_id") for e in out):
            out.append({"at": f["at"], "kind": "run", "text": f"generation {f.get('generation')} on {f.get('host') or '?'} failed"
                        + (f": {_clip(f.get('reason'), 120)}" if f.get("reason") else ""), "ok": False, "generation": f.get("generation")})
    out = [e for e in out if e.get("at")]
    out.sort(key=lambda e: (str(e["at"]), {"generation": 0, "run": 1, "review": 2, "lead": 3, "state": 4, "accepted": 5, "merged": 6}.get(e["kind"], 9)))
    return out


def approved(root: Path | None, issue) -> bool | None:
    """Whether the approval pin in the local clone (`approved/<repo>/<n>.json`) matches the issue's current text;
    None when there is no clone to read or no issue to digest (the check is then skipped, as `work why` skips it)."""
    from . import approval
    if root is None or issue is None:
        return None
    pin = read_json(Path(root) / "approved" / f"{task_state.key_path(issue.key)}.json")
    return bool(pin) and pin.get("digest") == approval.digest(issue)


def mandate_limits(cfg, card, issues: list, results: list[dict], recs: dict, mandates: list[dict]) -> list[dict]:
    """The active mandate limits of the card's milestone (what stops its cards), as `work why` reads them."""
    from . import mandate
    if card is None or not card.milestone:
        return []
    m = mandate.active(list(mandates or [])).get(card.milestone)
    if not m:
        return []
    return mandate.status(m, issues, list(results), recs, getattr(cfg, "subscription", None))["limits"]


def task_detail(cfg, key: str, issues: list, recs: dict, claims: list[dict], workers: list[dict], locks: list[dict] = (),
                results: list[dict] = (), lead_runs: list[dict] = (), pause: dict | None = None, t=None,
                control_root: Path | None = None, mandates: list[dict] = ()) -> dict | None:
    """Everything the task page shows, or None when the key is unknown to both the queue and the control repo.
    `control_root` (the local clone) lets the approval pin be checked and `mandates` the milestone's limits, so the
    page's "next move" rests on the same facts as `work why`: a card that is not approved, or that a mandate limit
    holds, is never shown as "nothing blocks it"."""
    t = t or now()
    by_key = {i.key: i for i in issues}
    i, rec = by_key.get(key), recs.get(key)
    if i is None and not rec:
        return None
    rec = rec or {}
    card = _card(i) if i is not None else None
    live_claims = [c for c in claims if not c.get("expired")]
    claim = next((c for c in live_claims if c["key"] == key and c.get("vendor") != "requeue"), None)
    issue_state = i.state if i is not None else None
    queued = rec.get("state") in ("ready", None) and issue_state in ("ready", None)
    if i is None:                                              # a control record without its issue: say so, not "does not parse"
        findings = [(why_mod.WARN, "its issue is not in the last issue listing (closed, older than the listing keeps, in "
                                   "another repo, or the listing failed); what follows is the control record alone")]
        move = why_mod.next_move(cfg, key, rec.get("state"), object(), rec, findings, claim)
        if rec.get("state") in (None, "ready"):
            move = {"who": "unknown", "why": "its issue is not in the last issue listing, so nothing more can be said"}
    else:
        corrections, dead = None, ()
        if rec.get("state") == "verified":                     # as work why: a filed correction owns a verified card
            corrections = task_state.corrections_of(recs.values(), {x.key: _card(x) for x in issues})
            dead = {x.key for x in issues if getattr(x, "closed", False)}
        findings = why_mod.reasons(cfg, key, issue_state, card, rec, list(recs.values()), workers, live_claims, list(locks), pause,
                                   approved=approved(control_root, i) if queued else None,
                                   mandate_limits=mandate_limits(cfg, card, issues, results, recs, mandates) if queued else [],
                                   corrections=corrections, dead=dead)
        move = why_mod.next_move(cfg, key, issue_state, card, rec, findings, claim, list(recs.values()), corrections, dead)
    graph = build_graph(cfg, key, issues, recs, live_claims, workers, t)
    if move["who"] == "nobody yet" and graph["waits_on"]:    # the headline in plain words, not state names
        move = {"who": "nobody yet", "why": "it cannot start yet; it waits on " + "; ".join(
            f"#{w['number']} ({w['text']})" for w in graph["waits_on"][:4]) + (" and more" if len(graph["waits_on"]) > 4 else "")}
    gen = rec.get("generation") or 0
    code_repo = task_state.code_repo({**rec, "key": key})
    branch = _at(rec, "verified", "branch") or (task_state.branch(key, gen) if gen else None)
    latest = None
    for r in results:
        if r.get("key") == key and (latest is None or str(r.get("run_id", "")) > str(latest.get("run_id", ""))):
            latest = r
    risk = rec.get("risk") or {}
    from .dashboard import session_url
    session = None
    if latest is not None:
        d = Path(getattr(cfg, "control_dir", "") or ".") / "runs" / task_state.key_path(key) / str(latest.get("run_id"))
        session = next((ev.get("session") for ev in _ledger_tail(d) if ev.get("kind") == "cloud_session"), None)
    return {
        "key": key, "number": _num(key), "repo": key.rpartition("#")[0], "title": i.title if i else rec.get("title") or "",
        "state": rec.get("state") or issue_state or "backlog", "issue_state": issue_state, "closed": bool(i and i.closed),
        "is_card": card is not None, "generation": gen, "team": rec.get("team") or (card.team if card else None),
        "milestone": (card.milestone if card else None) or (i.milestone if i else None),
        "size": card.size if card else None, "priority": card.priority if card else None,
        "source": card.source if card else None,           # the plain issue an epic was planned from (sources.py)
        "goal": _clip(card.goal, 600) if card else None,
        "risk": {"tier": risk.get("tier"), "reasons": risk.get("reasons") or [], "lines": risk.get("lines"), "files": risk.get("files")},
        "decides": move, "findings": [{"icon": icon, "text": text} for icon, text in findings],
        "graph": graph, "hints": graph["hints"],
        "timeline": timeline(key, rec, list(results), list(lead_runs)),
        "links": {"issue": issue_url(key), "pr": rec.get("pr") or (latest or {}).get("pr"),
                  "branch": branch, "branch_url": f"https://github.com/{code_repo}/tree/{branch}" if branch else None,
                  "session": session_url(session), "evidence": [str(a).replace("\\", "/").rsplit("/", 1)[-1] for a in ((latest or {}).get("artifacts") or [])[:12]],
                  "evidence_refs": [str(a) for a in ((latest or {}).get("artifacts") or [])[:12]],
                  "run_id": (latest or {}).get("run_id"), "checkpoint": None},
        "verified": {"sha": _at(rec, "verified", "sha"), "at": _at(rec, "verified", "at")},
        "accepted": {"sha": _at(rec, "accepted", "sha"), "by": _at(rec, "accepted", "by"), "at": _at(rec, "accepted", "at")},
        "merged": {"sha": _at(rec, "merged", "sha"), "at": _at(rec, "merged", "at")},
        "claim": {"host": claim.get("worker"), "vendor": claim.get("vendor"), "run_id": claim.get("run_id"), "since": claim.get("claimed_at")} if claim else None,
        "generated_at": t.isoformat(timespec="seconds"),
    }

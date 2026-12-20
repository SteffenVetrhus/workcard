"""`work status` for people: the machines first, the board as counts, then where to look next (2026-11-27).

The owner's complaint: `work status` printed 101 lines, three of them each a screen wide (vendors, cpu, a dozen caps), then
~90 cards including merged and cancelled ones; he wanted "the actual status of the machines, not all the cards". Now:

- `work status`: one screen. Per machine: up or not, what it builds, and when a slot is free, why (the worker's own
  reasons from its heartbeat, counted by kind). Then the board as counts, the vendor limits and the spend.
- `work status -v`: the same with each machine's vendors, slots, load, caps and install details, the claims and the
  full spend lines.
- `work status --board`: the cards, grouped in the order a person acts on them (waiting for you, blocked, in review,
  merge queue, building, ready, proposed), one line each with the reason it is not moving; merged, done, cancelled
  and planned epics only with `--all`.
- `work status --full`: the classic listing (board.status_lines), byte for byte what it printed before; the MCP
  `foreman_status` tool still returns that one, so agents that read the board lose nothing.

`gather` reads the facts once; `machine_lines` and `board_lines` are pure (facts in, lines out) so tests can feed them.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import console as con
from . import questions
from .flow import WIP_RE, jobs_line

DONE_STATES = ("merged", "done", "cancelled", "superseded")
GROUPS = (("you", "WAITING FOR YOU"), ("blocked", "BLOCKED"), ("review", "IN REVIEW"), ("queue", "MERGE QUEUE"),
          ("building", "BUILDING"), ("ready", "READY"), ("proposed", "PROPOSED"))
HIDDEN_GROUPS = (("planned", "PLANNED EPICS"), ("merged", "MERGED"), ("done", "DONE"), ("cancelled", "CANCELLED"),
                 ("other", "OTHER"))


# -- facts ------------------------------------------------------------------------------------------------------------
def gather(cfg, queue, control, repo: str | None = None) -> dict:
    """Everything the status views show, read once. Anything that cannot be read is left empty and named in
    `errors`, so the view still prints what it has."""
    from . import board
    from .util import now
    f = {"errors": [], "workers": [], "claims": [], "spend": {}, "month": {}, "month_tokens": {}, "team_pause": None,
         "limits": {}, "issues": [], "recs": {}, "main": [], "merged_today": 0, "stalled": [], "failed_here": None,
         "repos": con.repo_names(cfg), "name": (getattr(cfg, "studio", None) or {}).get("name") or "Workcard",
         "names": machine_names(cfg), "at": now()}
    try:
        control.refresh()
        f["workers"] = [w for w in control.workers() if w]
        f["claims"] = control.claims()
        f["spend"] = control.spend()
        f["month"] = control.spend_usd_month()
        f["team_pause"] = control.team_paused()
    except Exception as e:
        f["errors"].append(f"control repo unavailable: {e}")
    for name, fn in (("month_tokens", lambda: control.spend_tokens_month()),
                     ("recs", lambda: {r["key"]: r for r in control.tasks() if r and r.get("key")})):
        try:
            f[name] = fn()
        except Exception:
            pass
    try:
        from . import limits
        f["limits"] = limits.active(control.root)
    except Exception:
        pass
    for r in ([cfg.repo(repo)] if repo else cfg.repos):
        try:
            f["issues"] += queue.list(r.name)
        except Exception as e:
            f["errors"].append(f"cannot list {r.name}: {e}")
    try:
        from . import insights
        f["main"] = insights.main_check(cfg, control.root)
    except Exception:
        pass
    f["merged_today"] = merged_today(control.root, f["at"])
    f["jobs"] = jobs_line(cfg, f["recs"].values())
    f["stalled"] = board.stalled_lines(cfg, control, f["issues"], f["workers"])
    f["failed_here"] = board._update_failed_here(cfg)
    f["rn"] = board.review_needs(cfg, control, f["issues"])
    f["unapproved"] = {i.key for i in f["issues"] if not i.closed and i.state == "ready" and not board._approved(control, i)}
    try:
        f["starving"] = {i.key: why for i, why in board.starving(cfg, control, f["issues"])}
    except Exception:
        f["starving"] = {}
    f["desk"] = desk(cfg, f)
    from .config import worker_silent
    f["silent"] = {w["host"] for w in f["workers"] if worker_silent(cfg, w)}
    f["full_spend"] = [board.spend_month_line(cfg, f["month"], f["month_tokens"])]
    from . import money
    f["billed"] = money.split(cfg, f["month"])
    f["usd_cap"] = sum(c for v, c in (cfg.monthly_usd or {}).items() if money.billing(cfg, v) == money.API) or None
    from .autoupdate import team_target
    f["target"] = team_target(f["workers"])
    return f


def machine_names(cfg) -> dict:
    """`[studio.machine_names]` in team.toml: a friendlier name per host, e.g. `WIN-U1BVM0EO8DP = "MSI"`."""
    names = ((getattr(cfg, "studio", None) or {}).get("machine_names")) or {}
    return {str(k).lower(): str(v) for k, v in names.items()} if isinstance(names, dict) else {}


def merged_today(root, at: datetime) -> int:
    """Cards that reached `merged` since local midnight, from the control repo's event log (events/<UTC day>.jsonl)."""
    from .state import EVENTS
    from pathlib import Path
    midnight = at.astimezone().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    seen = set()
    for day in {midnight.strftime("%Y-%m-%d"), at.astimezone(timezone.utc).strftime("%Y-%m-%d")}:
        p = Path(root) / EVENTS / f"{day}.jsonl"
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            when = con._parse(ev.get("at"))
            if ev.get("state") == "merged" and when and when >= midnight:
                seen.add(ev.get("key"))
    return len(seen)


def desk(cfg, f: dict) -> dict:
    """{key: reason} for what waits on a person: the same rules as the studio desk (a verified card a person must
    review, a blocked card its lead escalated, an accepted card the merge queue failed), plus ready cards that lost
    their approval, corrections waiting for `work approve` and cards a capped or frozen milestone starves."""
    rn, recs = f["rn"], f["recs"]
    out = {}
    by_key = {i.key: i for i in f["issues"]}
    from .mandate import capped
    for k in rn.get("need") or []:
        out[k] = ("its correction chain is at the cap: accept it, change what it is judged against, or cancel"
                  if capped(recs.get(k)) else "verified: review it and accept or send it back")
    for i in f["issues"]:
        rec = recs.get(i.key) or {}
        st = rec.get("state") or i.state
        if i.closed:
            continue
        last = (rec.get("triage") or [{}])[-1]
        if st == "blocked" and last.get("action") in ("split", "escalate") and last.get("generation") == rec.get("generation"):
            out[i.key] = "blocked; the lead asks you to " + ("split it" if last["action"] == "split" else "decide")
        asked = questions.open_question(rec) if st == "blocked" else None
        if asked:
            out[i.key] = (f"the agent asks: {' '.join(asked['question'].split())[:160]} "
                          f"(work answer {i.key.rpartition('#')[2]}" + (" --option N" if asked.get("options") else "") + ")")
        if st == "accepted" and rec.get("merge_failure"):
            mf = rec["merge_failure"]
            said = (mf.get("detail") or mf.get("why")) if isinstance(mf, dict) else None
            out[i.key] = "the merge queue could not merge it" + (f": {said}" if said else "")
    for k, orig in rn.get("approve") or []:
        out[k] = f"correction for #{orig.rpartition('#')[2]}: needs work approve"
    for k, why in invalid_cards(f["issues"]).items():      # issue 111: nothing can run it and nothing said so
        out[k] = f"invalid card: {why}"
    for k in f.get("unapproved") or ():
        out.setdefault(k, "ready but not approved (edited since approval?): needs work approve")
    for k, why in (f.get("starving") or {}).items():
        out.setdefault(k, f"will not start: {why}")
    return {k: v for k, v in out.items() if k in by_key}


def invalid_cards(issues: list) -> dict:
    """{key: why} for every open card that waits to run (proposed, ready) and whose text does not parse as a card.
    `work approve` skips it and no worker can read it, so it never moves until someone fixes the text (issue 111:
    fifteen cards with an unquoted `: ` in the goal stood for nine hours, counted as proposed like any other)."""
    from .taskspec import MARKER, CardError, parse_card
    out = {}
    for i in issues:
        if i.closed or i.state not in ("proposed", "ready") or MARKER not in (i.body or ""):
            continue
        try:
            parse_card(i.body)
        except CardError as e:
            out[i.key] = " ".join(str(e).split())[:300]
    return out


# -- the machines -----------------------------------------------------------------------------------------------------
_REASONS = (
    (re.compile(r"^Pinned to "), "pinned elsewhere"),
    (re.compile(r"lacks: "), "need tools"),
    (re.compile(r"card needs agent|No agent matching"), "need another agent"),
    # before `^Waiting: `, which every refused claim starts with (worker._try_start): a person's lock ends with
    # `work unlock`, not with another card. 2026-11-28: it was counted as "wait on cards".
    (re.compile(r"^Waiting: locked by "), "locked by a person"),
    (re.compile(r"^Waiting for #|^Waiting: |waits for #"), "wait on cards"),
    (re.compile(r"scope overlaps|overlaps .* running"), "overlap running work"),
    (re.compile(r"not approved|NOT approved|approval", re.I), "wait for approval"),
    (re.compile(r"usage limit|over its limit", re.I), "vendor limit"),
    (re.compile(r"budget|cap\b|at its cap", re.I), "budget"),
    (re.compile(r"\blocked|lock held", re.I), "locked"),      # the word: "blocked" is not a lock
    # resources.has_headroom's texts inside "too busy to start ...": a machine short of disk or memory is not busy
    # (2026-11-28: one idled 40 minutes on low disk and the line said nothing of it). Only a high CPU stays "too busy".
    (re.compile(r"too busy to start .*free disk", re.I), "low disk"),
    (re.compile(r"too busy to start .*free ram", re.I), "low memory"),
    (re.compile(r"too busy|cpu|free ram|free disk", re.I), "machine too busy"),
)


def reason_kind(text: str) -> str:
    """A worker's reason for not starting a card, as a short kind for counting ("pinned elsewhere")."""
    wip = WIP_RE.search(text or "")
    if wip:
        return wip.group(0).lower()               # names the job to finish
    for rx, kind in _REASONS:
        if rx.search(text or ""):
            return kind
    first = re.split(r"[.:;(]", str(text or "").strip(), maxsplit=1)[0].strip()
    return first[:40].lower() or "other"


def free_slot_reason(w: dict, ready: set[str]) -> str:
    """Why a machine with a free slot builds nothing: its heartbeat's per-card reasons for the cards that are ready now,
    counted by kind, most common first; else its own idle sentence."""
    why = {k: v for k, v in (w.get("why") or {}).items() if k in ready}
    if not ready:
        return "nothing is ready"
    if not why:
        idle = (w.get("idle") or "").strip()
        return f"why: {idle}" if idle else f"{len(ready)} ready card(s); no reason published yet"
    counts: dict[str, int] = {}
    for text in why.values():
        kind = reason_kind(text)
        counts[kind] = counts.get(kind, 0) + 1
    parts = ", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return f"{len(why)} ready, none fits ({parts})"


def _ver(v) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))) or (0,)


def newest_version(workers: list[dict], silent: set[str]) -> str | None:
    live = [w for w in workers if w.get("version") and w.get("host") not in silent] or [w for w in workers if w.get("version")]
    return max((w["version"] for w in live), key=_ver, default=None)


def machine_state(w: dict, f: dict) -> tuple[str, str, str]:
    """(symbol name, style, words) for one machine: down, update failed, updating, paused, building or idle."""
    at = f["at"]
    host = w.get("host")
    hb_age = con.age_of(w.get("heartbeat"), at)
    users = [u for u in (w.get("slot_users") or []) if isinstance(u, dict) and u.get("slot", "agent") == "agent"]
    if not users and w.get("slot_users") is None:
        users = [{"key": k, "kind": "build"} for k in w.get("running") or []]
    total = (w.get("slots") or {}).get("agent")
    used = f"{len(users)}/{total if total is not None else '?'}"
    if host in f["silent"]:
        return "down", "err", f"no heartbeat for {con.ago(hb_age)} (last heard {con.clock(w.get('heartbeat'), at)})"
    if w.get("update_failed"):
        return "warn", "err", f"{used}  UPDATE FAILED: {w['update_failed']}"
    u = w.get("updating")
    if isinstance(u, dict) and u.get("to"):
        since = con.clock(u.get("since"), at) if u.get("since") else "?"
        if u.get("phase") == "draining":
            return "warn", "warn", f"{used}  draining for the update to {str(u['to'])[:7]} since {since}; nothing new starts"
        return "warn", "warn", f"{used}  updating to {str(u['to'])[:7]} since {since}"
    if w.get("paused"):
        reason = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)?", lambda m: con.clock(m.group(0), at),
                        (w.get("paused_reason") or "").strip())
        return "paused", "warn", f"{used}  PAUSED" + (f": {reason}" if reason and reason != "paused" else "")
    if w.get("team_paused"):
        return "paused", "warn", f"{used}  team paused (work resume --all)"
    if users:
        kinds = {str(x.get("kind") or "build") for x in users}
        doing = "building" if kinds == {"build"} else ("reviewing" if all("review" in k for k in kinds) else "busy")
        return "up", "ok", f"{used} {doing}"
    if w.get("busy_no_claim"):
        return "up", "warn", f"{used} idle: too busy to start local work"
    return "up", "ok", f"{used} idle"


def machine_lines(f: dict, verbose: bool = False, w_: int | None = None) -> list[str]:
    """The MACHINES section: one heading line per machine, then what it builds, then why a slot is free."""
    at, repos = f["at"], f["repos"]
    titles = {i.key: i.title for i in f["issues"]}
    ready = {i.key for i in f["issues"] if not i.closed and i.state == "ready"}
    claims = {(c.get("key"), c.get("worker")): c for c in f["claims"]}
    newest = newest_version(f["workers"], f["silent"])
    heads, out = [], []
    workers = sorted(f["workers"], key=lambda w: (w.get("host") in f["silent"], str(w.get("host"))))
    for w in workers:
        symbol, style, words = machine_state(w, f)
        host = str(w.get("host"))
        name = f["names"].get(host.lower())
        label = f"{name} ({host})" if name else host
        ver = ""
        if w.get("version"):
            ver = f"workcard {w['version']}"
            if newest and _ver(w["version"]) < _ver(newest):
                ver += f" (behind: {newest} is out)"
        heads.append((w, symbol, style, label, words, ver))
    rows = [[con.paint(con.sym(s), st), con.paint(label, "bold"), con.paint(words, st) if st in ("err", "warn") else words,
             con.paint(ver, "warn" if "behind" in ver else "dim") if ver else ""] for _, s, st, label, words, ver in heads]
    lines = con.columns(rows, gap=2, indent=" ")
    for (w, *_), line in zip(heads, lines):
        out.append(con.fit(line, w_))
        host = w.get("host")
        if host in f["silent"]:
            if verbose:
                out += [con.fit("     " + x, w_) for x in _machine_details(w, f)]
            continue
        users = [u for u in (w.get("slot_users") or []) if isinstance(u, dict)]
        if not users and w.get("slot_users") is None:
            users = [{"key": k, "kind": "build", "slot": "agent"} for k in w.get("running") or []]
        sub = []
        for u in users:
            key = u.get("key") or "?"
            c = claims.get((key, host)) or {}
            age = con.age_of(c.get("claimed_at"), at)
            kind = str(u.get("kind") or "build")
            sub.append([con.paint(con.short_key(key, repos), "bold"), con.fit(titles.get(key) or "", 48),
                        str(u.get("vendor") or c.get("vendor") or ""),
                        "" if kind == "build" else kind, con.ago(age) if age is not None else ""])
        out += [con.fit(x, w_) for x in con.columns(sub, gap=2, indent="     ")]
        total = int((w.get("slots") or {}).get("agent") or 0)
        free = total - len([u for u in users if u.get("slot", "agent") == "agent"])
        idle_or_held = w.get("paused") or w.get("team_paused") or w.get("updating")
        if free > 0 and not idle_or_held:
            out.append(con.fit("     " + con.paint("free slot: ", "dim") + free_slot_reason(w, ready), w_))
        elif idle_or_held and (w.get("idle") or "").strip() and verbose:
            out.append(con.fit("     " + con.paint("why: ", "dim") + w["idle"].strip(), w_))
        if verbose:
            out += [con.fit("     " + x, w_) for x in _machine_details(w, f)]
    if not f["workers"]:
        out.append(" no worker has written a heartbeat yet (work worker install on each machine)")
    return out


def _machine_details(w: dict, f: dict) -> list[str]:
    from .autoupdate import status_flags
    from .why import slots_line
    ld = w.get("load") or {}
    caps = ",".join(w.get("caps") or [])
    out = [f"vendors {', '.join(w.get('vendors') or []) or 'none'}",
           f"slots {slots_line(w) or '-'}  ({', '.join(f'{k} {v}' for k, v in (w.get('slots') or {}).items())})",
           f"load cpu {ld.get('cpu_percent')}%, free ram {ld.get('free_ram_gb')} GB, free disk {ld.get('free_disk_gb')} GB",
           f"caps {caps or 'none'}"]
    inst = f"install fm {w.get('version') or '?'}" + (f" at {str(w['commit'])[:7]}" if w.get("commit") else "")
    if w.get("started"):
        inst += f", running since {con.clock(w['started'], f['at'])}"
    flags = status_flags(w, f.get("target"), f["at"])
    out.append(inst + (f"; {'; '.join(flags)}" if flags else "") + (f"; auto-update {w['update_auto']}" if w.get("update_auto") else ""))
    out.append(f"heartbeat {con.clock(w.get('heartbeat'), f['at'])} ({con.ago(con.age_of(w.get('heartbeat'), f['at']))} ago)")
    if w.get("unavailable"):
        out.append("unavailable " + "; ".join(f"{k}: {v}" for k, v in w["unavailable"].items()))
    if w.get("notify_problem"):
        out.append(f"notices {w['notify_problem']}")
    if (w.get("idle") or "").strip():
        out.append(f"idle {w['idle'].strip()}")
    return out


# -- counts, limits, spend ----------------------------------------------------------------------------------------------
def counts(f: dict) -> dict:
    you = set(f["desk"])
    n = {"building": 0, "review": 0, "ready": 0, "blocked": 0, "queue": 0, "proposed": 0}
    for i in f["issues"]:
        if i.closed or i.key in you:
            continue
        st = (f["recs"].get(i.key) or {}).get("state") if i.state in ("verified", "accepted", "claimed") else None
        st = st or i.state
        if st == "claimed":
            n["building"] += 1
        elif st in ("verified", "review"):
            n["review"] += 1
        elif st == "ready":
            n["ready"] += 1
        elif st == "blocked":
            n["blocked"] += 1
        elif st == "accepted":
            n["queue"] += 1
    n["you"] = len(you)
    n["merged_today"] = f["merged_today"]
    return n


def board_count_line(f: dict) -> str:
    n = counts(f)
    dot = con.sep()
    parts = [(n["building"], "building"), (n["review"], "in review"), (n["ready"], "ready"), (n["blocked"], "blocked"),
             (n["you"], "waiting for you"), (n["merged_today"], "merged today")]
    shown = [con.paint(f"{k} {label}", "warn" if label == "waiting for you" else ("err" if label == "blocked" else ""))
             if k and label in ("waiting for you", "blocked") else f"{k} {label}" for k, label in parts if k]
    jobs = [f["jobs"]] if f.get("jobs") else []
    return dot.join(jobs + shown) or "nothing open"


def held_lines(f: dict) -> list[str]:
    """What holds review up that only a person releases, named once under BOARD (issue 106, 2026-11-27: fourteen cards
    in review stood behind four unreleased corrections and each row only said NEEDS APPROVAL):
    `14 in review wait on 4 corrections nobody released: work approve #2276 #2277 ...` and
    `2 correction chains at the cap wait for a decision: work why #2126 #2219`."""
    from .mandate import capped
    rn, recs = f.get("rn") or {}, f.get("recs") or {}
    repos = sorted({i.repo for i in f.get("issues") or []})
    short = lambda keys: (" ".join(con.short_key(k, repos) for k in keys[:6])
                          + (f" (+{len(keys) - 6} more)" if len(keys) > 6 else ""))
    out = []
    pending = [k for k, _ in rn.get("approve") or []]
    if pending:
        n = sum(1 for w in (rn.get("waits") or {}).values() if w.get("key") in set(pending))
        m = len(pending)
        lead = f"{n} in review wait{'s' if n == 1 else ''} on " if n else ""
        out.append(f"{lead}{m} correction{'' if m == 1 else 's'} nobody released: work approve {short(pending)}")
    caps = [k for k in rn.get("need") or [] if capped(recs.get(k))]
    if caps:
        m = len(caps)
        out.append(f"{m} correction chain{'' if m == 1 else 's'} at the cap wait{'s' if m == 1 else ''} for a decision: "
                   f"work why {short(caps)}")
    return out


def limits_line(f: dict) -> str:
    """`codex ok, claude ok, antigravity over its limit until 14:00`; with many vendors and none held, `6 vendors ok`."""
    from . import limits
    vendors = sorted({v for w in f["workers"] if w.get("host") not in f["silent"] for v in w.get("vendors") or []}
                     | set(f["limits"]))
    if not vendors:
        return "no vendor is up"
    held = []
    for v in vendors:
        rec = f["limits"].get(v)
        if rec:
            until = limits.until_of(rec)
            held.append(con.paint(f"{v} over its limit until {con.clock(until, f['at']) if until else 'an unknown time'}",
                                  "warn"))
    free = [v for v in vendors if v not in f["limits"]]
    if len(free) > 3:
        ok = [f"{len(free)} {'other ' if held else ''}vendors ok"]
    else:
        ok = [f"{v} ok" for v in free]
    return con.sep().join(held + ok)


def _tokens(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1_000_000 else f"{n / 1e3:.0f}k" if n >= 1000 else str(n)


def spend_line(f: dict) -> str:
    dot = con.sep()
    billed = f["billed"]["billed"]
    text = f"today {_tokens(sum(f['spend'].values()))} tokens{dot}billed this month ${billed:.2f}"
    if f["usd_cap"]:
        text += f" of ${f['usd_cap']:,.0f}"
    if f["billed"]["equivalent"]:
        text += f"{dot}plan usage {con.sym('approx')}${f['billed']['equivalent']:.2f} (not billed)"
    return text


def main_word(f: dict) -> str:
    rows = f["main"]
    if not rows:
        return ""
    red = [r for r in rows if r.get("ran") and not r.get("ok")]
    if red:
        since = red[0].get("red_since") or red[0].get("at")
        card = red[0].get("red_card")
        return (con.paint("main: RED", "err") + (f" since {con.clock(since, f['at'])}" if since else "")
                + (f" ({con.short_key(card, f['repos'])})" if card else ""))
    if all(not r.get("ran") for r in rows):
        return "main: not checked yet"
    stale = any(r.get("stale") for r in rows)
    last = max((r.get("at") or "" for r in rows if r.get("ran")), default="")
    return con.paint("main: green", "ok") + (f" (checked {con.clock(last, f['at'])}{', stale' if stale else ''})" if last else "")


def header(f: dict) -> str:
    n = counts(f)
    parts = [con.paint(f["name"], "accent"), con.now_line(f["at"])]
    mw = main_word(f)
    if mw:
        parts.append(mw)
    parts.append(f"merge queue: {n['queue']}")
    return "   ".join(parts)


def alert_lines(f: dict) -> list[str]:
    out = [con.paint(f"({e})", "err") for e in f["errors"]]
    tp = f["team_pause"]
    if tp:
        out.append(con.paint(f"TEAM PAUSED by {tp.get('by')} since {con.clock(tp.get('at'), f['at'])}"
                             + (f": {tp['reason']}" if tp.get("reason") else "") + "  (work resume --all)", "err"))
    if f["failed_here"]:
        out.append(con.paint(f"UPDATE FAILED on this machine: {f['failed_here']}  (work update again)", "err"))
    out += [con.paint(x, "warn") for x in f["stalled"]]
    return out


def status_lines(f: dict, verbose: bool = False, w_: int | None = None,
                 worktrees: tuple[int, int] | None = None) -> list[str]:
    """The default `work status`, from gather()'s facts."""
    out = [con.fit(header(f), w_)]
    out += [con.fit(x, w_) for x in alert_lines(f)]
    out += ["", con.paint("MACHINES", "accent")]
    out += machine_lines(f, verbose, w_)
    out.append("")
    label = lambda s: con.paint(f"{s:<8}", "accent")
    out.append(con.fit(f"{label('BOARD')} {board_count_line(f)}", w_))
    out += [con.fit(f"{label('')} {con.paint(x, 'warn')}", w_) for x in held_lines(f)]
    out.append(con.fit(f"{label('LIMITS')} {limits_line(f)}", w_))
    out.append(con.fit(f"{label('SPEND')} {spend_line(f)}", w_))
    if verbose:
        from .board import review_line
        out += ["", con.paint("CLAIMS", "accent")]
        rows = [[con.short_key(c["key"], f["repos"]), c.get("worker", ""), c.get("vendor", ""),
                 "EXPIRED" if c.get("expired") else f"until {con.clock(c.get('expires_at'), f['at'])}"]
                for c in sorted(f["claims"], key=lambda c: c["key"])]
        out += [con.fit(x, w_) for x in con.columns(rows, indent="  ")] or ["  none"]
        out += ["", con.paint("SPEND", "accent"),
                "  today  " + ("  ".join(f"{v}: {n:,}" for v, n in sorted(f["spend"].items())) or "nothing yet")]
        out += ["  " + con.short_keys(x, f["repos"]) for x in f["full_spend"]]
        out.append("  " + con.short_keys(review_line(f["rn"]), f["repos"]))
        if worktrees is not None:
            n, size = worktrees
            out += ["", con.paint("WORKTREES", "accent"),
                    f"  {n} due to be collected, {size / 1e9:.1f} GB" if n else "  nothing due to be collected"]
    more = ["work status --board (the cards)", "work studio (what waits for you)", "work why <n>"] + ([] if verbose else ["work status -v"])
    out += ["", con.paint("More: " + con.sep().join(more), "dim")]
    return [con.fit(x, w_) for x in out]


# -- the board --------------------------------------------------------------------------------------------------------
def card_group(i, rec: dict, f: dict) -> str:
    if i.key in f["desk"]:
        return "you"
    st = (rec.get("state") if i.state in ("verified", "accepted", "claimed", "ready", "blocked") else None) or i.state
    if i.closed and st not in DONE_STATES:
        return "other" if st else "cancelled"
    return {"blocked": "blocked", "verified": "review", "review": "review", "accepted": "queue", "claimed": "building",
            "ready": "ready", "proposed": "proposed", "planned": "planned", "merged": "merged", "done": "done",
            "cancelled": "cancelled", "superseded": "cancelled"}.get(st or "", "other")


def card_reason(i, rec: dict, group: str, f: dict, workers_reason) -> str:
    rn = f["rn"]
    waits = rn.get("waits") or {}
    if group == "you":
        return f["desk"].get(i.key, "")
    if i.key in waits:
        return waits[i.key].get("label") or ""
    if group == "blocked":
        why = rec.get("blocked_reason") or ((rec.get("triage") or [{}])[-1].get("note")) or ""
        return str(why).strip().split("\n", 1)[0]
    if group == "review":
        if i.key in set(rn.get("lead") or []):
            return "with its team lead"
        if i.key in set(rn.get("mandate") or []):
            return "feeds a mandate's candidate"
        return "reviews running"
    if group == "queue":
        return "accepted; waits for the merge queue"
    if group == "building":
        c = next((c for c in f["claims"] if c.get("key") == i.key), None)
        if c:
            age = con.age_of(c.get("claimed_at"), f["at"])
            return f"on {c.get('worker')} with {c.get('vendor')}" + (f", {con.ago(age)}" if age is not None else "")
        return "claimed"
    if group == "ready":
        return workers_reason(i.key)
    if group in ("proposed", "planned"):
        said = "waits for work approve" if group == "proposed" else ""
        try:                                           # an epic planned from a plain issue names it (sources.py)
            from .taskspec import parse_card
            source = parse_card(i.body).source
        except Exception:
            source = None
        return "; ".join(x for x in (f"planned from {source}" if source else "", said) if x)
    return ""


def board_lines(cfg, f: dict, include_all: bool = False, w_: int | None = None) -> list[str]:
    """`work status --board`: the open cards grouped in the order a person acts on them."""
    from .taskspec import CardError, parse_card
    from .why import worker_reasons
    live = [w for w in f["workers"] if w.get("host") not in f["silent"]]

    def workers_reason(key: str) -> str:
        """The live workers' reasons for a ready card: one text when they agree, else each text with its machines."""
        by_text: dict[str, list[str]] = {}
        for host, text in worker_reasons(cfg, live, key):
            by_text.setdefault(text, []).append(f["names"].get(str(host).lower()) or str(host))
        if len(by_text) <= 1:
            return next(iter(by_text), "")
        return "; ".join(f"{', '.join(hosts)}: {text}" for text, hosts in sorted(by_text.items(), key=lambda kv: -len(kv[1])))
    groups: dict[str, list] = {}
    for i in f["issues"]:
        rec = f["recs"].get(i.key) or {}
        g = card_group(i, rec, f)
        invalid = None
        try:
            card = parse_card(i.body)
            size, plan = card.size, not card.claimable
        except CardError as e:
            size, plan, invalid = "?", False, f"INVALID CARD: {str(e)[:80]}; fix the issue body"
            if not i.closed:
                g = "you"
        reason = invalid or card_reason(i, rec, g, f, workers_reason) or ""
        if g == "proposed" and plan:
            reason = "too big to run: plan it first (work plan)"
        groups.setdefault(g, []).append((i, size, con.short_keys(reason, f["repos"])))
    order = GROUPS + (HIDDEN_GROUPS if include_all else ())
    out = [con.fit(header(f), w_), ""]
    hidden = 0
    for g, title in GROUPS + HIDDEN_GROUPS:
        if (g, title) not in order:
            hidden += len(groups.get(g, []))
    for g, title in order:
        rows = groups.get(g) or []
        if not rows:
            continue
        out.append(con.paint(f"{title} ({len(rows)})", "accent"))
        cells = [[con.paint(con.short_key(i.key, f["repos"]), "bold"), size, i.title[:56],
                  con.paint(reason, "dim") if reason else ""] for i, size, reason in rows]
        out += [con.fit(x, w_) for x in con.columns(cells, gap=2, indent="  ")]
        out.append("")
    if len(out) == 2:
        out += ["no open cards", ""]
    if hidden:
        out.append(con.paint(f"{hidden} merged, done, cancelled or planned card(s) hidden: work status --board --all", "dim"))
    more = ["work why <n> (one card)", "work studio (what waits for you)", "work status (the machines)"]
    out.append(con.paint("More: " + con.sep().join(more), "dim"))
    return [con.fit(x, w_) for x in out]

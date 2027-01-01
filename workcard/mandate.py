"""Milestone mandate: approve a milestone once, then let Workcard advance it inside agreed limits.

A mandate is a standing approval kept in the control repo (`mandates/<milestone>.json`), so the trust
anchor is write access to that repo, exactly like per-card approvals. It pins:

- the scope: the cards in the milestone at approval time, each by digest (an edited card needs
  approval again, as always);
- the acceptance criteria the owner will judge the result against;
- the execution policy, enforced by workers and never by the agent: attempts per card, spend for the
  milestone, which agents may run it, and whether stale results are rebuilt automatically.

Acceptance and merge stay separate decisions; a mandate never accepts or merges anything.
"""
from __future__ import annotations

import hashlib
import json
import re

from . import approval, forecast, state
from .util import iso, now

DEFAULT_POLICY = {"max_attempts": 3, "max_usd": None, "vendors": None, "auto_rebuild": True,
                  "max_corrections": 5, "reviews": []}
WARN_AT = 0.8                                  # a mandate's spend warns once at this share of its limit
RUNNABLE = ("proposed", "ready", "blocked")   # states a mandate pins at approval (a blocked card runs again on retry)


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "milestone"


def rel(name: str) -> str:
    return f"mandates/{slug(name)}.json"


def _digest(m: dict) -> str:
    body = {k: m[k] for k in ("milestone", "cards", "criteria", "policy")}
    if "handoff" in m:                                 # launch steps and known gaps are pinned like the rest
        body["handoff"] = m["handoff"]
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


ANY_VENDOR = "any"                             # `--vendors any` lifts a vendor list kept from the last approval


def policy_from(base: dict | None = None, **given) -> dict:
    """The policy: `base` (the milestone's previous approval, else the defaults) with every given option over it.
    2026-11-09: re-approving to add one setting reset every other (max-usd, attempts, reviews) to its default."""
    p = {**DEFAULT_POLICY, **(base or {})}
    p.update({k: v for k, v in given.items() if v is not None})
    if p["vendors"] is not None:
        p["vendors"] = None if ANY_VENDOR in p["vendors"] else sorted(set(p["vendors"]))
    p["reviews"] = list(dict.fromkeys(p["reviews"] or []))
    return p


def _vendor_matches(cfg, vendor: str, want: str) -> bool:
    if want in ("any", vendor):
        return True
    try:
        from .adapters import get_adapter
        return get_adapter(vendor, (getattr(cfg, "adapters", None) or {}).get(vendor)).family == want
    except Exception:
        return False


def vendor_block(cfg, card, m: dict | None) -> str:
    """Why the mandate's vendor list leaves this card no agent to run on, or "". 2026-11-09: a card for a newly added
    vendor (requires.agent: antigravity) sat ready under "only allows claude, codex" and nothing told the director."""
    allowed = ((m or {}).get("policy") or {}).get("vendors")
    if allowed is None or card is None or card.type != "agent":
        return ""
    want = card.requires.agent
    if want == "human" or any(_vendor_matches(cfg, v, want) for v in allowed):
        return ""
    return (f"the {m['milestone']!r} mandate only allows {', '.join(allowed) or 'no agents'}, and this card needs "
            f"{want!r}: work mandate add-vendor \"{m['milestone']}\" {want}")


def set_vendors(control, name: str, by: str, add: list[str] = (), remove: list[str] = ()) -> tuple[bool, str]:
    """Add or remove agents on an active mandate's vendor list, keeping everything else it pins. A list emptied by
    remove-vendor stays an empty list (nothing may run); `work mandate approve --vendors any` lifts it."""
    m = active(control.mandates()).get(name)
    if not m:
        return False, f"no active mandate for {name!r}"
    vendors = m["policy"].get("vendors")
    if vendors is None:
        if add and not remove:
            return True, f"the {name!r} mandate already allows any agent; nothing to add"
        return False, (f"the {name!r} mandate allows any agent; give it a list first with "
                       f"work mandate approve \"{name}\" --vendors a,b")
    new = sorted((set(vendors) | set(add)) - set(remove))
    if new == sorted(vendors):
        return True, f"{name!r} vendors unchanged: {', '.join(new) or 'none'}"
    m = {**m, "policy": {**m["policy"], "vendors": new}}
    m.setdefault("amended", [])
    m["amended"] = [*m["amended"], {"by": by, "at": iso(), "vendors": new}]
    m["digest"] = _digest(m)
    control.set_mandate(m)
    return True, f"{name!r} vendors: {', '.join(new) or 'none (nothing may run)'}"


# what `work mandate approve --clear <setting>` resets: policy keys go back to their default, the rest are emptied
CLEARABLE = ("max_attempts", "max_usd", "vendors", "auto_rebuild", "max_corrections", "reviews", "criteria",
             "launch", "walkthrough", "known_gaps", "handoff")


def clear_names(names) -> list[str]:
    """Normalise `--clear` names (max-usd, max_usd, known-gap, review...); raises ValueError on an unknown one."""
    alias = {"known_gap": "known_gaps", "review": "reviews", "require_review": "reviews", "criterion": "criteria",
             "no_auto_rebuild": "auto_rebuild"}
    out = []
    for n in names or []:
        k = n.strip().lower().replace("-", "_")
        k = alias.get(k, k)
        if k not in CLEARABLE:
            raise ValueError(f"cannot clear {n!r}: one of {', '.join(CLEARABLE)}")
        out.append(k)
    return list(dict.fromkeys(out))


def approve(queue, control, cfg, name: str, by: str, criteria: list[str] | None = None, launch: str | None = None,
            walkthrough: list[str] | None = None, known_gaps: list[str] | None = None,
            clear: list[str] | None = None, **policy) -> dict:
    """Pin the milestone's current scope and policy, release its proposed cards. Blocked cards are pinned too and
    stay blocked: their next run (mandate retry, `work retry`) uses the text approved here. Returns {mandate, released,
    unplanned, blocked, not_pinned}; not_pinned lists the open cards this approval did not cover because they are
    running or delivered. Raises ValueError when the milestone has no cards."""
    clear = clear_names(clear)                         # an unknown name fails before anything is pinned
    issues = []
    for r in cfg.repos:
        issues += queue.list(r.name)
    cards = forecast.cards_for(issues)
    members = [i for i in issues if cards.get(i.key) and cards[i.key].milestone == name and not i.closed]
    if not members:
        raise ValueError(f"no open Workcard cards in milestone {name!r}")
    pinned, released, unplanned, not_pinned = {}, [], [], []
    from .followups import is_collecting
    for i in members:
        c = cards[i.key]
        if i.state == "proposed" and (is_collecting(i) or DEPTH_MARK in (i.body or "")):
            continue       # a Follow-ups card or a held correction is released by a person on its own (planner.approve)
        if not c.claimable:
            if i.state == "proposed":
                unplanned.append(i.key)
            continue
        if i.state in RUNNABLE or i.state is None:
            pinned[i.key] = approval.digest(i)
        elif i.state in ("claimed", "verified", "review"):
            not_pinned.append(i.key)
    to_pin = [i for i in members if i.key in pinned]
    approval.record(control, to_pin, f"mandate:{name} by {by}")
    for i in to_pin:
        if i.state == "proposed":
            queue.set_state(i.repo, i.number, "ready")
            released.append(i.key)
    prev = active(control.mandates()).get(name) or {}     # what is not given now is kept from the last approval
    prev = {**prev, "policy": {k: v for k, v in (prev.get("policy") or {}).items() if k not in clear},
            "criteria": [] if "criteria" in clear else prev.get("criteria"),
            "handoff": {k: v for k, v in (prev.get("handoff") or {}).items()
                        if k not in clear and "handoff" not in clear}}
    ho = prev.get("handoff") or {}
    launch = launch if launch is not None else ho.get("launch")
    walkthrough = walkthrough if walkthrough is not None else ho.get("walkthrough")
    known_gaps = known_gaps if known_gaps is not None else ho.get("known_gaps")
    mandate = {"milestone": name, "by": by, "at": iso(), "cards": pinned,
               "criteria": [c.strip() for c in (criteria if criteria is not None else prev.get("criteria") or [])
                            if c.strip()],
               "policy": policy_from(prev.get("policy"), **policy), "revoked": False}
    if launch or walkthrough or known_gaps:
        mandate["handoff"] = {"launch": (launch or "").strip(), "walkthrough": [w.strip() for w in walkthrough or [] if w.strip()],
                              "known_gaps": [g.strip() for g in known_gaps or [] if g.strip()]}
    mandate["digest"] = _digest(mandate)
    control.set_mandate(mandate)
    kept = sorted(k for k, v in (prev.get("policy") or {}).items() if policy.get(k) is None and v != DEFAULT_POLICY.get(k))
    return {"mandate": mandate, "released": released, "unplanned": unplanned, "not_pinned": not_pinned,
            "blocked": [i.key for i in to_pin if i.state == "blocked"], "kept": kept, "cleared": clear}


def intact(m: dict) -> bool:
    """The record still matches the digest it was approved with."""
    return bool(m) and m.get("digest") == _digest(m)


def active(mandates: list[dict]) -> dict[str, dict]:
    return {m["milestone"]: m for m in mandates if not m.get("revoked") and intact(m)}


def status(m: dict, issues: list, results: list[dict], recs: dict[str, dict], subscription=None) -> dict:
    """Usage against the mandate's limits: spend so far, attempts per card, and what has been reached.
    `subscription(vendor)` says a vendor is billed by subscription: its usd is shown (`usd_meter`) but is not money
    spent, so it never stops the board (2026-11-08: the cap stopped a subscription-only board)."""
    cards = forecast.cards_for(issues)
    keys = {i.key for i in issues if cards.get(i.key) and cards[i.key].milestone == m["milestone"]}
    mine = [r for r in results if r.get("key") in keys]
    sub = subscription or (lambda v: False)
    usd = round(sum(float(r.get("cost_usd") or 0) for r in mine if not sub(r.get("vendor"))), 2)
    meter = round(sum(float(r.get("cost_usd") or 0) for r in mine), 2)
    cap, pol = m["policy"].get("max_usd"), m["policy"]
    attempts = {k: state.attempts(recs.get(k)) for k in keys}       # tooling-blocked runs do not count
    limits, warnings = [], []
    if cap is not None and usd >= cap:
        limits.append({"kind": "spend", "detail": f"spend ${usd:.2f} reached the ${cap:g} limit"})
    elif cap and usd >= WARN_AT * cap:
        warnings.append({"kind": "spend-80", "detail": f"spend ${usd:.2f} is {round(100 * usd / cap)}% of the ${cap:g} limit"})
    by_key = {i.key: i for i in issues}
    for k, n in sorted(attempts.items()):
        rec, i = recs.get(k) or {}, by_key.get(k)
        if n >= pol["max_attempts"] and i and not i.finished and rec.get("state") in ("blocked", "verified", "ready", None):
            if rec.get("state") == "verified" and not state.stale_inputs(rec, lambda x: recs.get(x) or {}):
                continue                                   # verified and current: nothing more to run
            limits.append({"kind": "attempts", "key": k,
                           "detail": f"{k} used its {pol['max_attempts']} attempts"})
    return {"usd_used": usd, "usd_meter": meter, "usd_cap": cap, "max_attempts": pol["max_attempts"],
            "attempts": attempts, "limits": limits, "warnings": warnings}


def milestone_issue(issues: list, milestone: str):
    """The issue that stands for a milestone on GitHub, where Workcard says it stopped: its candidate's integrator,
    else its top-level planned card or epic, else its oldest open top-level card. None if it has no open card."""
    cards = forecast.cards_for(issues)
    members = [i for i in issues if cards.get(i.key) and cards[i.key].milestone == milestone and not i.closed]
    keys = chain(issues, cards, milestone)
    if keys:
        return next(i for i in members if i.key == keys[0])
    tops = [i for i in members if cards[i.key].parent is None]
    planned = [i for i in tops if i.state == "planned" or cards[i.key].size == "epic"]
    pool = planned or tops or members
    return min(pool, key=lambda i: (i.repo, i.number)) if pool else None


def alert_text(m: dict, item: dict, capped: bool) -> str:
    name = m["milestone"]
    if capped:
        return (f"Workcard: the **{name}** mandate stopped here: {item['detail']}. No card of this milestone starts "
                f"until you decide: raise the limit (`work mandate approve \"{name}\" --max-usd ...` or `--max-attempts ...`) "
                f"or revoke it.")
    return (f"Workcard: the **{name}** mandate is close to its limit: {item['detail']}. Work continues; at 100% no "
            f"card of this milestone starts until you raise it (`work mandate approve \"{name}\" --max-usd ...`).")


def dead_keys(control) -> set[str]:
    """Tasks whose control state is finished (merged, done, cancelled, superseded). `work cancel` relabels an issue
    and leaves it open, so "the issue is open" is not "the task is live" (2026-11-08: a cancelled correction kept
    #707 from getting a new one for two hours)."""
    try:
        return {r["key"] for r in control.tasks() if r.get("state") in state.RELEASES_HOLDS}
    except Exception:
        return set()


def chain(issues: list, cards: dict, milestone: str, dead: set[str] | frozenset = frozenset()) -> list[str]:
    """The candidate lineage of a milestone: its integrator, then each correction built on the last. A cancelled
    or superseded link is not part of it."""
    members = [i for i in issues if cards.get(i.key) and cards[i.key].milestone == milestone and not i.closed
               and i.key not in dead]
    roots = sorted((i for i in members if cards[i.key].integrates), key=lambda i: (i.repo, i.number))
    if not roots:
        return []
    cur, out = roots[0], [roots[0].key]
    for _ in range(len(members)):
        nxt = sorted((i for i in members if i.repo == cur.repo and cards[i.key].fixes == cur.number),
                     key=lambda i: i.number)
        if not nxt:
            break
        cur = nxt[-1]
        out.append(cur.key)
    return out


def lineage_depth(cards: dict, key: str) -> int:
    """How many corrections `key` is built from: #9 fixes #8 fixes #7 gives 2 for #9."""
    repo = key.split("#")[0]
    depth, cur, seen = 0, cards.get(key), {key}
    while cur is not None and cur.fixes is not None:
        k = f"{repo}#{cur.fixes}"
        if k in seen:
            break
        seen.add(k)
        depth, cur = depth + 1, cards.get(k)
    return depth


# -- how deep an automatic correction chain may go (issue 70, 2026-11-27) -------------------------------------------
# A defect files a correction automatically, a defect on the correction files another, and so on: the live board had a
# chain five deep (#2091 fixes #2086 fixes #2080 fixes #2069 fixes #1797), each filed and started with nobody asked.
# `[cards] max_correction_depth` caps the chain. Depth is derived from the cards' `fixes:`/`corrects:` links, never
# from titles. A merge-queue fix ("Merge fix: ...", its `integrates:`) is walked through but not counted: it brings an
# accepted commit onto the base, it is not a review round, and its re-runs on a new base are generations of the same card.
#
# Issue 106, same day: the first cut (default 2) filed the deeper correction as fm:proposed and waited for
# `work approve`. Fourteen cards in review stood behind four such corrections while the owner was away, and nothing
# showed that those four were the reason. Now: corrections up to the cap are released like any other (default 4, one
# under `[defaults] max_corrections`), the review of a correction from round 3 on judges only its named findings
# (reviewbar.CORRECTION_NARROW), and AT the cap no further correction is filed at all: the chain goes to the
# director's desk (`work studio`, an `owner` notice) with the three ways on. `work correct` by a person still files one.
DEFAULT_CORRECTION_DEPTH = 4
DEPTH_MARK = "<!-- foreman:correction-depth -->"     # corrections the first cut filed fm:proposed still carry it
CAP = "CORRECTION CAP"


def max_correction_depth(cfg) -> int:
    """`[cards] max_correction_depth`, a whole number >= 0 (0: every automatic correction waits for a person). A bad
    value is refused by problems(); one that got past it counts as the default."""
    v = (getattr(cfg, "cards", None) or {}).get("max_correction_depth", DEFAULT_CORRECTION_DEPTH)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else DEFAULT_CORRECTION_DEPTH


def correction_chain(queue, key: str, issues: dict | None = None) -> list[tuple[str, str]]:
    """[(key, kind)] from the original card to `key`, kind "original", "correction" or "merge fix", by walking each
    card's `fixes:`/`corrects:` link (and a merge-queue fix's `integrates:`). `issues` ({key: issue}) is the listing;
    a card not in it (closed, say) is read from the queue."""
    from .mergeq import FIX_MARK
    from .queue import split_key
    from .taskspec import CardError, parse_card
    issues = issues or {}
    out, cur, seen = [], key, set()
    while cur and cur not in seen:
        seen.add(cur)
        repo, n = split_key(cur)
        issue = issues.get(cur)
        if issue is None:
            try:
                issue = queue.get(repo, n)
            except Exception:
                out.append((cur, "original"))
                break
        try:
            card = parse_card(issue.body)
        except CardError:
            out.append((cur, "original"))
            break
        up = card.fixes or card.corrects
        if up:
            out.append((cur, "correction"))
            cur = f"{repo}#{up}"
        elif FIX_MARK in (issue.body or "") and card.integrates:
            out.append((cur, "merge fix"))
            cur = f"{repo}#{card.integrates[0]}"
        else:
            out.append((cur, "original"))
            break
    return list(reversed(out))


def correction_depth(chain: list[tuple[str, str]]) -> int:
    return sum(1 for _, kind in chain if kind == "correction")


def depth_hold(cfg, queue, head_key: str, issues: list | None = None) -> list[tuple[str, str]] | None:
    """The chain (original first, the new correction NOT included) when a new correction of `head_key` would be
    deeper than `[cards] max_correction_depth` and must wait for a person; None when it may be released as today."""
    chain = correction_chain(queue, head_key, {i.key: i for i in issues or []})
    return chain if correction_depth(chain) + 1 > max_correction_depth(cfg) else None


def chain_steps(chain: list[tuple[str, str]]) -> str:
    return " → ".join(f"#{k.rsplit('#', 1)[1]}" + ("" if kind == "correction" else f" ({kind})") for k, kind in chain)


def cap_why(head_key: str, chain: list[tuple[str, str]], cfg, sha: str) -> str:
    """Why no correction of `head_key` was filed, and the three ways on. It is what the review records
    (`no_correction`), so the desk, `work why`, the issue comment and the notice all say the same thing. `sha` is the
    verified commit the defect stands on: `work accept` refuses without it (2026-11-28: the command printed here had none)."""
    root = chain[0][0] if chain else "?"
    n = head_key       # the full key: a bare number is refused when more than one code repo is configured
    return (f"{CAP}: {chain_steps(chain)} has had {correction_depth(chain)} correction(s) of {root} and the review "
            f"found a defect again ([cards] max_correction_depth = {max_correction_depth(cfg)}). No further correction "
            f"is filed; the director decides: accept the work as it is (work accept {n} --sha {sha} --override-defect), "
            f"change what it is judged against and go one more round (work correct {n} --note \"<what must hold>\"), "
            f"or cancel the chain (work cancel {n})")


def at_cap(why: str | None) -> bool:
    """True when a defect got no correction because its chain is at `[cards] max_correction_depth`."""
    return (why or "").startswith(CAP)


def capped(rec: dict | None, sha: str | None = None) -> str:
    """The cap note standing on a card's verified commit (a defect review whose chain is at the cap), or ""."""
    sha = sha or ((rec or {}).get("verified") or {}).get("sha")
    for r in reversed((rec or {}).get("reviews") or []):
        if r.get("sha") == sha and r.get("verdict") == "defect" and not r.get("correction") and at_cap(r.get("no_correction")):
            return r["no_correction"]
    return ""


def _latest(results: list[dict], key: str) -> dict:
    return max((r for r in results or [] if r.get("key") == key), key=lambda r: r.get("run_id", ""), default={})


def candidate(issues: list, recs: dict, milestone: str, policy: dict | None = None,
              results: list[dict] | None = None) -> dict | None:
    """The current candidate build of a milestone and what stands between it and the owner."""
    cards = forecast.cards_for(issues)
    keys = chain(issues, cards, milestone)
    if not keys:
        return None
    lookup = lambda k: recs.get(k) or {}
    head = keys[-1]
    rec = lookup(head)
    pin = state.pin(rec, lookup)
    sha = (pin or {}).get("sha")
    stale = state.stale_inputs(rec, lookup)
    latest: dict[str, dict] = {}
    reviews = []
    for r in rec.get("reviews") or []:
        r = {**r, "current": r.get("sha") == sha}
        reviews.append(r)
        if r["current"]:
            latest[r["role"]] = r
    open_defects = [r for r in latest.values() if r["verdict"] == "defect"]
    required = (policy or {}).get("reviews") or []
    missing = [role for role in required if not state.passed((latest.get(role) or {}).get("verdict"))]
    built = rec.get("state") in ("verified", "accepted", "merged") and bool(sha)
    head_n = int(head.rsplit("#", 1)[1])
    packages = []                                   # job cards that package this candidate (e.g. a game build)
    for i in issues:
        c = cards.get(i.key)
        if c and c.type == "job" and c.milestone == milestone and head_n in c.pinned_dependencies and not i.closed:
            jrec = lookup(i.key)
            built_on = ((jrec.get("inputs") or {}).get(head) or {}).get("sha")
            current = (jrec.get("state") in ("done", "verified", "accepted", "merged") and built_on == sha
                       and not state.stale_inputs(jrec, lookup))
            res = _latest(results, i.key)
            packages.append({"key": i.key, "state": jrec.get("state"), "current": current,
                             "artifacts": [str(a) for a in (res.get("artifacts") or [])][:10] if current else []})
    return {"root": keys[0], "head": head, "chain": keys, "state": rec.get("state"), "sha": sha, "stale": stale,
            "reviews": reviews, "open_defects": open_defects, "missing_reviews": missing, "packages": packages,
            "failures": (rec.get("failures") or [])[-3:], "inputs": rec.get("inputs") or {},
            "playable": built and not stale and not open_defects and not missing and all(p["current"] for p in packages)}


def handoff(m: dict, cand: dict, results: list[dict], recs: dict) -> dict:
    """Everything the owner needs to play this exact build: artifact, commit, how to launch it, what to
    click through, and the gaps (owner-declared, plus every failure and skipped check Workcard kept)."""
    ho = m.get("handoff") or {}
    head = _latest(results, cand["head"])
    artifacts = [a for p in cand["packages"] for a in p["artifacts"]] + [str(a) for a in head.get("artifacts") or []]
    gaps = list(ho.get("known_gaps") or [])
    for key in cand["chain"] + [p["key"] for p in cand["packages"]]:
        n = len((recs.get(key) or {}).get("failures") or [])
        if n:
            gaps.append(f"{key}: {n} failed attempt(s) before this build; the original failures are kept in its history")
    for st in head.get("stages") or []:
        if st.get("status") == "unrun":
            gaps.append(f"check not run: {st['cmd']}")
        elif st.get("skipped"):
            gaps.append(f"{st['skipped']} test(s) skipped by: {st['cmd']}")
    if not artifacts:
        gaps.append("No packaged build artifact is attached; launch from the exact commit.")
    return {"milestone": m["milestone"], "sha": cand["sha"], "head": cand["head"], "chain": cand["chain"],
            "at": now().isoformat(timespec="microseconds"),           # sub-second: handoffs are listed in this order
            "inputs": {k: (v or {}).get("sha") for k, v in cand["inputs"].items()}, "artifacts": artifacts[:10],
            "launch": ho.get("launch") or "", "walkthrough": list(ho.get("walkthrough") or []),
            "criteria": list(m.get("criteria") or []), "known_gaps": gaps,
            "reviews": [{**{k: r.get(k) for k in ("role", "verdict", "by")}, **({"followup": r["followup"]} if r.get("followup") else {})}
                        for r in cand["reviews"] if r["current"]],
            "branch": head.get("branch"), "pr": head.get("pr") or (recs.get(cand["head"]) or {}).get("pr")}


def correct(queue, control, cfg, m: dict, head_key: str, detail: str, source: str, evidence: str = "",
            defects: list[dict] | None = None, hold: bool = False) -> tuple[str | None, str]:
    """Create and dispatch a scoped correction of the candidate head, inside the mandate: a small card
    that builds on the head's verified commit, re-runs the same checks, and is approved by the mandate.
    `defects` ([{role, by, note}]) are every review's findings on that commit; each one goes into the card's
    `done_when` in full, which is what the next reviewers judge against. Returns (new key, "") or (None, why not)."""
    issues = []
    for r in cfg.repos:
        issues += queue.list(r.name)
    cards = forecast.cards_for(issues)
    dead = dead_keys(control)
    keys = chain(issues, cards, m["milestone"], dead)
    limit = m["policy"].get("max_corrections", 5)
    if keys and keys[-1] == head_key:
        if len(keys) - 1 >= limit:
            return None, f"the {limit}-correction limit for {m['milestone']} is reached"
    else:
        # Any other card under the mandate gets its own correction too (2026-11-07: verified UI cards with a defect sat
        # on the desk all night because only the candidate was corrected). Its limit counts the corrections it is
        # already built from, so one card cannot loop forever.
        if head_key in keys:
            newer = keys[keys.index(head_key) + 1] if keys.index(head_key) + 1 < len(keys) else "?"
            return None, f"{head_key} already has a newer correction in the {m['milestone']} candidate: {newer}"
        existing = open_correction(issues, cards, dead, head_key)
        if existing:                                   # name it (2026-11-09: "already has an open correction", which?)
            return None, f"{head_key} already has an open correction: {existing}"
        if lineage_depth(cards, head_key) >= limit:
            return None, f"the {limit}-correction limit for {head_key} is reached"
    st = status(m, issues, control.results(), {r["key"]: r for r in control.tasks()},
                getattr(cfg, "subscription", None))
    spent = next((l for l in st["limits"] if l["kind"] == "spend"), None)
    if spent:
        return None, spent["detail"]
    defects = defects or [{"role": source, "by": source, "note": detail}]
    held = depth_hold(cfg, queue, head_key, issues) if hold else None      # `hold`: an automatic (review) correction
    if held is not None:
        return None, cap_why(head_key, held, cfg, (control.task(head_key).get("verified") or {}).get("sha"))
    return file_correction(queue, control, head_key, defects, source, f"mandate:{m['milestone']}",
                           milestone=m["milestone"], evidence=evidence), ""


def file_correction(queue, control, head_key: str, defects: list[dict], source: str, approved_by: str | None,
                    milestone: str | None = None, evidence: str = "", accepted: bool = False) -> str:
    """File the correction card itself, approved by `approved_by` and released to ready. With `approved_by` None
    it is filed as fm:proposed and nothing runs it until a person approves it (`work approve`). A candidate (verified)
    is corrected with `fixes:` (it builds on the verified commit); an accepted task with `corrects:` (it starts from
    the accepted commit and takes over its holds). Returns the new key."""
    from .queue import split_key
    from .taskspec import CardError, parse_card, render_body
    repo, n = split_key(head_key)
    # 2026-12-13: the correction is a copy of the card it corrects (its checks, its job, its scope), and it was copied
    # from the issue as it read at that moment and then approved. An edit to a verified card that nobody approved
    # became an approved, ready card at the next review defect. It is copied from the approved text; when none is
    # known, from the issue, and then it waits for a person like any card nobody approved.
    try:
        head_card, _ = approval.approved_card(control, queue, head_key)
    except CardError:
        head_card, approved_by = parse_card(queue.get(repo, n).body), None
    goal = correction_goal(n, defects)
    update = {"goal": goal, "done_when": correction_done_when(defects, head_card.done_when),
              "fixes": None if accepted else n, "corrects": n if accepted else None,
              "integrates": [], "after": [], "build_on": None, "depends_on": [], "base": None, "base_from": None,
              "size": "S", "priority": "P1", "baseline": False}
    if milestone:
        update["milestone"] = milestone
    fix = head_card.model_copy(update=update)
    notes = f"Correction of {head_key} ({source}).\n\n{defect_text(defects)}" \
            + (f"\n\n{evidence.strip()}" if evidence.strip() else "")
    from .taskspec import findings_outside_scope
    for w in findings_outside_scope(fix):       # 2026-11-25: the scope is inherited, the findings may reach past it
        notes += f"\n\n**Scope warning:** {w}."
    body = render_body(fix, notes)
    number = queue.create(repo, goal[:80], body, ["fm:proposed"])
    if approved_by:
        try:
            approval.record_written(control, queue, repo, number, approved_by, body, goal[:80])
            queue.set_state(repo, number, "ready")
        except approval.TextChanged:
            pass                                       # edited as it was filed: it stays proposed, a person approves it
    return f"{repo}#{number}"


def approve_correction(queue, control, key: str, by: str) -> None:
    """Approve a correction that was filed as fm:proposed (no mandate covered it) and release it to ready."""
    from .queue import split_key
    repo, n = split_key(key)
    issue = queue.get(repo, n)
    approval.record(control, [issue], by)
    if issue.state == "proposed":
        queue.set_state(repo, n, "ready")


NEEDS_APPROVAL = "NOT APPROVED"


def needs_approval(why: str) -> bool:
    """True when a correction was filed but waits for a person's `work approve` (no mandate could approve it)."""
    return (why or "").startswith(NEEDS_APPROVAL)


def waiting_corrections(issues: list, cards: dict | None = None) -> list[tuple]:
    """(issue, original number) for every open correction still fm:proposed: filed where no mandate could approve it,
    so it waits for `work approve` and is counted nowhere else."""
    cards = cards if cards is not None else forecast.cards_for(issues)
    out = []
    for i in issues:
        c = cards.get(i.key)
        if not i.closed and i.state == "proposed" and c is not None and (c.fixes or c.corrects):
            out.append((i, c.fixes or c.corrects))
    return out


def default_milestone(cfg) -> str | None:
    """The team's default milestone (`[defaults] milestone = "..."` in team.toml), or None."""
    v = ((getattr(cfg, "defaults", None) or {}).get("milestone") or "")
    return str(v).strip() or None


def read_review_file(path: str) -> dict:
    """A reviewer's verdict file: verdict.json ({verdict, note | summary, defects: [{what, where, evidence}]}) or any
    text/markdown file (the whole text is one defect note). Returns {verdict, note, defects: [notes]}."""
    from pathlib import Path
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"verdict": "defect", "note": text.strip(), "defects": [text.strip()]}
    items = []
    for d in data.get("defects") or []:
        if isinstance(d, str):
            items.append(d.strip())
        elif isinstance(d, dict):
            line = (d.get("what") or d.get("note") or "").strip()
            if d.get("where"):
                line += f" (where: {d['where']})"
            if d.get("evidence"):
                line += f" (evidence: {d['evidence']})"
            items.append(line)
    note = (data.get("note") or data.get("summary") or "").strip()
    full = "\n".join([note, *[f"- {i}" for i in items]]).strip()
    return {"verdict": data.get("verdict") or "defect", "note": full, "defects": items or ([note] if note else []),
            **({"followup": data["followup"]} if data.get("followup") else {})}


def check_followup(queue, key: str, followup: str | None) -> str:
    """Why `followup` cannot carry the open finding of `key` (it is the card itself, or no such issue), or ""."""
    if not followup:
        return ""
    repo, _, n = key.rpartition("#")
    f_repo, _, f_n = followup.rpartition("#")
    f_repo = f_repo or repo
    if f_repo == repo and f_n == n:
        return f"the follow-up must be another card, not {key} itself"
    try:
        queue.get(f_repo, int(f_n))
    except Exception as e:
        return f"follow-up {f_repo}#{f_n} was not found ({type(e).__name__}: {str(e)[:200]})"
    return ""


def open_correction(issues: list, cards: dict, dead: set[str], head_key: str) -> str | None:
    """The live correction already filed for `head_key` (a `fixes:` card whose issue is open and whose task is not
    cancelled, superseded, merged or done), or None."""
    # closed, or not on the board at all (no `fm:` label): an issue anyone opened with `fixes: N` in its text is no
    # correction, and must not stand in for the one a review defect needs (2026-12-13)
    closed = {i.key for i in issues if i.closed or i.state is None}
    for k, c in cards.items():
        if c is not None and c.fixes is not None and f"{k.split('#')[0]}#{c.fixes}" == head_key \
                and k not in closed and k not in dead:
            return k
    return None


def _first_sentence(text: str, cap: int = 140) -> str:
    text = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    out = m.group(1) if m else text
    return out if len(out) <= cap else out[:cap].rsplit(" ", 1)[0] + "…"


def correction_goal(n: int, defects: list[dict]) -> str:
    """A short goal that names what the correction is for; the full findings live in done_when and the notes
    (2026-11-08: a goal cut at 300 characters lost the reviewer's detail mid-sentence)."""
    lead = _first_sentence(defects[0].get("note") or "")
    count = f"{len(defects)} review defects" if len(defects) > 1 else "the review defect"
    goal = f"Fix {count} on #{n}: {lead}" if lead else f"Fix {count} on #{n}"
    return goal if len(goal) >= 8 else goal + " issue"


def defect_text(defects: list[dict]) -> str:
    return "\n\n".join(f"**{d.get('role', 'review')}** ({d.get('by', '?')}):\n{(d.get('note') or '').strip()}"
                       for d in defects)


FINDINGS = "Every review defect below is resolved"      # a done_when that says so lists the findings the card was filed for


def correction_done_when(defects: list[dict], original: str) -> str:
    items = "\n".join(f"- [{d.get('role', 'review')}] {(d.get('note') or '').strip()}" for d in defects)
    return f"{FINDINGS}, and the original card still holds ({original.strip()}):\n{items}"


# -- the review round: every required review of one commit reports, then one correction carries all of them ----------
WAITING = "waiting for"


def required_roles(cfg, rec: dict) -> list[str]:
    """The review roles one verified commit needs before its round closes: the team's `require_reviews` for its risk
    tier (`[reviews.<role>] min_tier`), plus the lead when the lead may accept this risk tier."""
    from . import studio
    team = studio.teams(cfg).get(rec.get("team") or "")
    if not team:
        return []
    tier = (rec.get("risk") or {}).get("tier")
    roles = team.reviews_for(tier)
    if team.lead and tier and team.may_accept(tier, rec.get("risk") or {}) and "lead" not in roles:
        roles.append("lead")
    return roles


def void_corrections(control, rec: dict, sha: str) -> set[str]:
    """The corrections this commit's reviews name that no longer exist: cancelled or superseded (`work cancel`). One that
    merged, was accepted or is still running is not void. A void correction carries nothing (2026-11-28: it made
    settle() answer "decide on <key> itself" and file no new correction)."""
    out = set()
    for k in named_corrections(rec, sha):
        try:
            if control.task(k).get("state") in VOID_STATES:
                out.add(k)
        except Exception:
            pass
    return out


VOID_STATES = ("cancelled", "superseded")


def named_corrections(rec: dict, sha: str) -> set[str]:
    """Every correction a review of this commit names."""
    return {r["correction"] for r in rec.get("reviews") or [] if r.get("sha") == sha and r.get("correction")}


def void_among(rec: dict, sha: str, records: dict) -> set[str]:
    """void_corrections for a caller that already holds the task records ({key: record}) and reads nothing."""
    return {k for k in named_corrections(rec, sha) if (records.get(k) or {}).get("state") in VOID_STATES}


def review_round(cfg, rec: dict, sha: str, void: frozenset | set = frozenset()) -> dict:
    """{latest: {role: review}, missing: [roles], defects: [reviews], filed: key | None, opened: iso | None}.
    `filed` is the commit's correction; one named in `void` (void_corrections) is not."""
    reviews = [r for r in rec.get("reviews") or [] if r.get("sha") == sha]
    latest = {}
    for r in reviews:
        latest[r["role"]] = r
    missing = [role for role in required_roles(cfg, rec) if role not in latest]
    defects = [r for r in latest.values() if r.get("verdict") == "defect"]
    filed = next((r["correction"] for r in reviews if r.get("correction") and r["correction"] not in void), None)
    opened = (rec.get("verified") or {}).get("at") or (min(r.get("at", "") for r in reviews) if reviews else None)
    return {"latest": latest, "missing": missing, "defects": defects, "filed": filed, "opened": opened}


def role_cfg(cfg, role: str) -> dict:
    return dict((getattr(cfg, "reviews", None) or {}).get(role) or {})


def role_ready(cfg, role: str, latest: dict, needed: list[str] | None = None) -> bool:
    """A role whose `after` roles have all passed on this commit may run now (`[reviews.visual] after =
    ["mechanical"]`): an ordered review spends nothing on a commit an earlier role already failed. `needed`: the roles
    this commit needs (required_roles); an `after` role outside it never runs on this commit (its `min_tier` is above
    the commit's tier), so it does not hold this role back."""
    return all(state.passed((latest.get(r) or {}).get("verdict")) for r in role_cfg(cfg, role).get("after") or []
               if needed is None or r in needed)


def lead_waits_for(cfg, rec: dict, sha: str) -> list[str]:
    """Required roles marked `blocks_lead = true` that have not passed on `sha`: the lead does not review (or
    accept) before them. 2026-11-08: a mechanical pass let the lead accept #720 before the visual look."""
    from . import studio
    team = studio.teams(cfg).get(rec.get("team") or "")
    if not team:
        return []
    latest = review_round(cfg, rec, sha)["latest"]
    return [r for r in team.reviews_for((rec.get("risk") or {}).get("tier")) if role_cfg(cfg, r).get("blocks_lead")
            and not state.passed((latest.get(r) or {}).get("verdict"))]


def never_starts(cfg, rec: dict, sha: str) -> list[str]:
    """The missing roles of the round that can no longer start on `sha`: a role whose `after` names a role that found
    a defect (or one that itself can no longer start), and the lead behind such a `blocks_lead` role. When every
    missing role is one of these, nothing more will report and the round closes with what it has. 2026-11-28: such a
    round stood open for the whole `review_timeout_minutes` before its one correction was filed."""
    from . import studio
    rnd = review_round(cfg, rec, sha)
    team = studio.teams(cfg).get(rec.get("team") or "")
    out = {r for r, v in rnd["latest"].items() if v.get("verdict") == "defect"}       # grows with the roles behind them
    for _ in rnd["missing"]:
        for role in rnd["missing"]:
            gates = role_cfg(cfg, role).get("after") or [] if role != "lead" else \
                [r for r in (team.reviews_for((rec.get("risk") or {}).get("tier")) if team else [])
                 if role_cfg(cfg, r).get("blocks_lead")]
            if any(g in out for g in gates):
                out.add(role)
    return [r for r in rnd["missing"] if r in out]


def round_timeout_min(cfg) -> float:
    from . import studio
    return float(studio.studio(cfg).get("review_timeout_minutes") or 120)


def settle(queue, control, cfg, key: str, sha: str, force: bool = False) -> tuple[str | None, str]:
    """Close the review round of `key` at `sha` if it can close: every required role has a verdict (or `force`, the
    round's timeout, or no missing role can ever start: never_starts), and at least one is a defect. Then ONE
    correction is filed with every defect note. A commit that already has its correction gets no second one: a finding that no correction carries yet joins it while it
    has not started, and is reported as left out once it has (join_correction). Idempotent: a round that filed, with
    every finding carried, says so and stops.
    Returns (correction key, "" or what happened) or (None, why not / what it waits for)."""
    rec = control.task(key)
    void = void_corrections(control, rec, sha)
    rnd = review_round(cfg, rec, sha, void)
    if not rnd["defects"]:
        return None, "no defect on this commit"
    if void and not rnd["filed"] and all(d.get("correction") in void for d in rnd["defects"]):
        # every finding went into a correction that was cancelled, and nothing new came in: a person cancelled it on
        # purpose, so no pass or reconciler files another by itself. A new finding or `work correct` does.
        return None, (f"correction {', '.join(sorted(void))} for this commit was cancelled; nothing carries its findings "
                      f"now. Record a new finding or file one with work correct {key} --note \"<what must hold>\"")
    late = [d for d in rnd["defects"] if not d.get("correction") or d["correction"] in void] if rnd["filed"] else []
    if rnd["filed"] and not late:
        return rnd["filed"], ""
    held_before = capped(rec, sha)
    if not late and held_before and all(at_cap(d.get("no_correction")) for d in rnd["defects"]):
        return None, held_before                   # already on the director's desk: nothing new to record or say
    # A round whose every missing role waits for a role that found a defect never completes: it closes here, at once,
    # for every caller, not on the worker's next pass.
    if not late and rnd["missing"] and not force and len(never_starts(cfg, rec, sha)) < len(rnd["missing"]):
        # nothing is recorded on the review: waiting is the normal course, not a defect nobody will fix (the desk
        # flags `no_correction` loudly); work why and the round itself say what it waits for
        return None, f"{WAITING} the {', '.join(rnd['missing'])} review(s) before one correction is filed with every finding"
    defects = [{"role": d["role"], "by": d.get("by", "?"), "note": d.get("note") or f"defect found in the {d['role']} review"}
               for d in rnd["defects"]]
    issues = [i for r in cfg.repos for i in queue.list(r.name)]
    cards = forecast.cards_for(issues)
    card = cards.get(key)
    ms = card.milestone if card else None
    live = active(control.mandates())
    # The commit already has its correction: the one this round filed (a finding that arrived after it, 2026-11-28), or
    # a live one filed another way (owner feedback, a card written by hand). No second one is filed for the commit.
    existing = rnd["filed"] or open_correction(issues, cards, dead_keys(control), key)
    if existing:
        by = f"mandate:{ms}" if ms and ms in live else \
            auto_approver(cfg, queue, control, key, ms, ms or default_milestone(cfg), live)
        return join_correction(queue, control, key, sha, existing, late or rnd["defects"], by)
    elif not ms or ms not in live:
        # No mandate may approve it, but a fix nobody files sits on the desk forever (2026-11-09: "belongs to no
        # milestone" and nothing was filed). File it anyway, under the original's milestone (cards_for already
        # gave it its nearest ancestor's) or the team default, and leave it proposed until a person approves it.
        # A default milestone tags the correction only: its mandate never pinned the original, so it approves nothing.
        target = ms or default_milestone(cfg)
        limit = int((getattr(cfg, "defaults", None) or {}).get("max_corrections", DEFAULT_POLICY["max_corrections"]))
        if lineage_depth(cards, key) >= limit:                 # one card cannot loop forever without a mandate either
            why = (f"the {limit}-correction limit for {key} is reached ([defaults] max_corrections); "
                   f"file one yourself with work correct {key} --review <file>")
            for d in defects:
                control.note_correction(key, sha, d["role"], None, why)
            return None, why
        sources = ", ".join(f"{d['role']} review by {d['by']}" for d in defects)
        held = depth_hold(cfg, queue, key, issues)
        if held is not None:                                   # at the cap: nothing is filed, the director decides
            why = cap_why(key, held, cfg, sha)
            for d in defects:
                control.note_correction(key, sha, d["role"], None, why)
            return None, why
        orig_by = auto_approver(cfg, queue, control, key, ms, target, live)
        new = file_correction(queue, control, key, defects, sources, orig_by, milestone=target,
                              evidence=f"Reviewed commit: {sha}")
        reason = (f"no active mandate for milestone {ms!r}" if ms else
                  f"{key} belongs to no milestone" + (f" (filed under the default milestone {target!r})" if target else ""))
        if orig_by:
            why = (f"correction {new} was filed and approved automatically ({reason}): {key} itself was approved "
                   f"({orig_by.removeprefix(AUTO_APPROVER)}) and the correction keeps its team and milestone "
                   "([defaults] auto_approve_corrections = false asks you instead)")
        else:
            why = (f"{NEEDS_APPROVAL}: correction {new} was filed but nothing runs it until you approve it ({reason}); "
                   f"run work approve {new}")
    else:
        sources = ", ".join(f"{d['role']} review by {d['by']}" for d in defects)
        new, why = correct(queue, control, cfg, live[ms], key, defects[0]["note"], sources,
                           evidence=f"Reviewed commit: {sha}", defects=defects, hold=True)
    for d in defects:
        control.note_correction(key, sha, d["role"], new, why if needs_approval(why) else ("" if new else why))
    return new, why


def correct_as_person(queue, control, cfg, key: str, sha: str, who: str, force: bool, source: str) -> tuple[str | None, str, str]:
    """A person asked for a correction (`work correct`, "Request changes" on the PR) and their defect is recorded on
    `sha`: file it, and take the ask as the approval where nothing else approves it. The correction limits do not stop
    a person. Returns (correction, what happened, outcome): `approved` (by this person), `filed` (something else
    approved it), `waiting` (for other reviews), `left_out` (the commit's correction is running) or `new` (filed past a
    limit, or after a cancelled one)."""
    new, why = settle(queue, control, cfg, key, sha, force=force)
    if new and needs_approval(why):
        approve_correction(queue, control, new, f"owner:{who}")
        return new, why, "approved"
    if new:
        return new, why, "filed"
    if is_waiting(why):
        return None, why, "waiting"
    if left_out(why):                                       # never a second correction beside the one that is running
        return None, why, "left_out"
    rnd = review_round(cfg, control.task(key), sha)
    defects = [{"role": d["role"], "by": d.get("by", "?"), "note": d.get("note", "")} for d in rnd["defects"]]
    new = file_correction(queue, control, key, defects, f"{source} by {who}", f"owner:{who}", evidence=f"Reviewed commit: {sha}")
    for d in defects:
        control.note_correction(key, sha, d["role"], new)
    return new, why, "new"


# -- a finding on a commit that already has its correction (2026-11-28) ---------------------------------------------
# A defect recorded after the round had filed (a review that reported late, `work correct` on the same commit) made
# settle() answer "correction #N" and stop: the caller printed "correction #N filed", the finding was recorded on the
# original card only, and neither the builder of #N nor its reviewers ever saw it. A live correction filed another way
# got the findings as an issue comment, which no brief reads either.
JOINED = "added to the open correction"
LEFT_OUT = "NOT ADDED"


def joined(why: str) -> bool:
    """True when a finding was written into the correction already filed for its commit (no new card)."""
    return JOINED in (why or "")


def left_out(why: str) -> bool:
    """True when a finding could not join the commit's correction, which is being built or is past building."""
    return (why or "").startswith(LEFT_OUT)


def join_correction(queue, control, key: str, sha: str, existing: str, found: list[dict],
                    approved_by: str | None) -> tuple[str | None, str]:
    """`found`: defect reviews of `key` at `sha` that no correction carries, while `existing` is the correction of
    that commit.
    - `existing` is still proposed or ready and no worker has claimed it: each finding is written into its card
      (`done_when`, which its builder is given and its reviewers judge against, and the notes) and a comment says so.
      The new text is approved the way a correction filed now would be (`approved_by`: the mandate, else the original's
      approver, else None), and only when the text before it was approved; otherwise it waits for `work approve`, so
      nothing runs that a person had not released.
    - it is being built, or is past building: it is NOT changed (a run must not find its card edited under it). The
      review records why, and the answer names the command that files a further correction.
    Returns (existing, what happened) or (None, why it was not added)."""
    from .queue import split_key
    from .taskspec import body_notes, findings_outside_scope, parse_card, render_body
    repo, n = split_key(existing)
    defects = [{"role": d["role"], "by": d.get("by", "?"), "note": d.get("note") or f"defect found in the {d['role']} review"}
               for d in found]
    what = f"the {', '.join(d['role'] for d in defects)} finding" + ("s" if len(defects) > 1 else "")
    st = control.task(existing).get("state")
    try:
        issue = queue.get(repo, n)
        card = parse_card(issue.body)
        stands = "is closed" if issue.closed else "is being built" if st == "claimed" or control.active_claim(existing) else \
            f"is {st}" if st not in (None, "ready") else "" if issue.state in ("proposed", "ready") else f"is labelled {issue.state}"
    except Exception as e:
        stands = f"could not be read ({type(e).__name__})"
    if stands:
        nxt = (f"decide on {key} itself (work why {key})" if st in ("cancelled", "superseded") or stands == "is closed" else
               f"file a further correction with work correct {existing} --note \"<the finding>\"" if st in ("verified", "accepted") else
               f"once {existing} is verified, file a further correction with work correct {existing} --note \"<the finding>\"")
        why = (f"{LEFT_OUT} to correction {existing}: it was filed for this commit before {what} arrived and {stands}, "
               f"so it was not changed. The finding is recorded on {key} only; {nxt}")
        for d in found:
            if d.get("no_correction") != why[:1000]:
                control.note_correction(key, sha, d["role"], None, why)
        return None, why
    was_approved = approval.is_approved(control, issue)
    new = [d for d in defects if d["note"].strip() not in card.done_when]      # a finding the card already lists is not repeated
    if new:
        items = "\n".join(f"- [{d['role']}] {d['note'].strip()}" for d in new)
        fix = card.model_copy(update={"done_when": f"{card.done_when.rstrip()}\n{items}"})
        notes = (f"{body_notes(issue.body)}\n\nAdded {iso()[:10]}: review findings on the same commit ({sha[:12]}) that "
                 f"arrived after this card was filed. Resolve them too.\n\n{defect_text(new)}")
        for w in findings_outside_scope(fix):
            if w not in notes:
                notes += f"\n\n**Scope warning:** {w}."
        body = render_body(fix, notes)
        try:
            queue.edit_body(repo, n, body)
            if was_approved and approved_by:
                approval.record_written(control, queue, repo, n, approved_by, body)
        except approval.TextChanged:
            pass                                       # someone edited it meanwhile: their text stays, unapproved (said below)
        except Exception as e:
            try:
                queue.edit_body(repo, n, issue.body)           # an edited card nobody approved would wait unseen
            except Exception:
                pass
            return None, (f"{LEFT_OUT} to correction {existing}: its card could not be rewritten ({type(e).__name__}). "
                          f"The finding is recorded on {key} only; try again with work correct {key} --note \"<the finding>\"")
        try:
            queue.comment(repo, n, f"Workcard: more review findings on the commit this corrects ({key} at {sha[:12]}). "
                                   "They were added to this card's `done_when` and notes; resolve them too.\n\n"
                                   + defect_text(new))
        except Exception:
            pass
    why = f"{what} {'were' if len(defects) > 1 else 'was'} {JOINED} {existing}, which has not started"
    if not approval.is_approved(control, queue.get(repo, n)):
        why = (f"{NEEDS_APPROVAL}: {why}, and nothing runs it until you approve its text"
               + ("" if was_approved else " (it was not approved before this either)") + f"; run work approve {existing}")
    for d in found:
        control.note_correction(key, sha, d["role"], existing, why if needs_approval(why) else "added after it was filed")
    return existing, why


def director_correction(queue, control, cfg, key: str, note: str, by: str) -> tuple[str | None, str]:
    """The automatic director's `work director correct` (issue 112): file ONE correction of the verified commit of
    `key` whose bar is the director's own note, not the reviews' full findings (a lead defect that asked for more
    than the card said; a round that waits for a review that never comes). It is the `work correct --now` path with a
    narrower bar: approved by `by`, and under every limit an automatic correction is under, so it counts toward
    `[cards] max_correction_depth` and the correction limit. Returns (new key, "") or (None, why not)."""
    rec = control.task(key)
    sha = (rec.get("verified") or {}).get("sha")
    if rec.get("state") != "verified" or not sha:
        return None, f"{key} is {rec.get('state') or 'not started'}, not a verified card"
    rnd = review_round(cfg, rec, sha, void_corrections(control, rec, sha))
    if not rnd["defects"]:
        return None, "no review found a defect on the verified commit"
    if rnd["filed"]:
        return None, f"correction {rnd['filed']} was already filed for this commit"
    issues = [i for r in cfg.repos for i in queue.list(r.name)]
    cards = forecast.cards_for(issues)
    existing = open_correction(issues, cards, dead_keys(control), key)
    if existing:
        return None, f"{key} already has an open correction: {existing}"
    held = depth_hold(cfg, queue, key, issues)
    if held is not None:
        return None, cap_why(key, held, cfg, sha)
    card = cards.get(key)
    ms = card.milestone if card else None
    live = active(control.mandates())
    limit = (live[ms]["policy"].get("max_corrections", 5) if ms in live else
             int((getattr(cfg, "defaults", None) or {}).get("max_corrections", DEFAULT_POLICY["max_corrections"])))
    if lineage_depth(cards, key) >= limit:
        return None, f"the {limit}-correction limit for {key} is reached"
    found = [{"role": d["role"], "by": d.get("by", "?"), "note": d.get("note") or f"defect found in the {d['role']} review"}
             for d in rnd["defects"]]
    roles = ", ".join(d["role"] for d in found)
    new = file_correction(queue, control, key, [{"role": "director", "by": by, "note": note}],
                          f"narrowed by the automatic director from the {roles} review", by,
                          milestone=ms or default_milestone(cfg),
                          evidence=f"Reviewed commit: {sha}\n\nThe review findings the director narrowed (for context; "
                                   f"the bar is the director's note above):\n\n{defect_text(found)}")
    for d in rnd["defects"]:
        control.note_correction(key, sha, d["role"], new)
    return new, ""


AUTO_APPROVER = "auto:original-approved-by:"


def auto_approve_on(cfg) -> bool:
    """`[defaults] auto_approve_corrections` (default true): a correction no mandate covers is approved when its
    original was. 2026-11-10b: such corrections sat in fm:proposed waiting for `work approve` and nobody saw them."""
    v = (getattr(cfg, "defaults", None) or {}).get("auto_approve_corrections", True)
    return v if isinstance(v, bool) else str(v).strip().lower() not in ("false", "0", "no", "off")


def auto_approver(cfg, queue, control, key: str, ms: str | None, target: str | None, live: dict) -> str | None:
    """The approver to record on a correction of `key` that no mandate covers, or None when a person must approve it:
    the setting is off, the original's current text is not approved, or the correction would move into another
    milestone that has its own live mandate (other rules than the original was approved under). The correction is a
    copy of the original card (same team, scope and checks) that fixes its reviewed defects."""
    if not auto_approve_on(cfg):
        return None
    if target != ms and target in (live or {}):
        return None
    from .queue import split_key
    try:
        repo, n = split_key(key)
        by = approval.approved_by(control, queue.get(repo, n))
    except Exception:
        return None
    return f"{AUTO_APPROVER}{by}" if by else None


def route_defect(queue, control, cfg, key: str, sha: str, role: str, detail: str, source: str,
                 evidence: str = "") -> tuple[str | None, str]:
    """A defect review was recorded: settle the round. While other required reviews of the commit are still out,
    nothing is filed and the review says what it waits for; the last verdict (or the round's timeout) files one
    correction with every finding. Returns (correction key, "") or (None, why not)."""
    return settle(queue, control, cfg, key, sha)


def is_waiting(why: str) -> bool:
    """True when no correction exists yet only because the review round is still open (not a problem to flag)."""
    return (why or "").startswith(WAITING)


def block_reason(m: dict, st: dict, key: str, generation: int, tooling_streak: int = 0) -> str:
    """Why a card under this mandate must not start another run, or "". `generation` is the card's counted attempts
    (state.attempts: runs blocked for tooling are not counted)."""
    spent = next((l for l in st["limits"] if l["kind"] == "spend"), None)
    if spent:
        return f"Mandate limit: {spent['detail']}; your decision is needed."
    if tooling_streak >= state.MAX_TOOLING_STREAK:
        return (f"Mandate limit: {key} was blocked for tooling {tooling_streak} times in a row; fix the tooling, then "
                f"work retry (your decision is needed).")
    if generation >= m["policy"]["max_attempts"]:
        return f"Mandate limit: {key} used its {m['policy']['max_attempts']} attempts; your decision is needed."
    return ""

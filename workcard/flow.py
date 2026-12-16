"""Finish work before starting new work (Kanban), off unless team.toml asks for it.

    [flow]
    max_open_jobs = 12        # at most this many jobs open across all machines (0 or left out: no limit)
    one_pr_per_job = true     # one open pull request per job (default false)

A job is a root card plus all its corrections and merge fixes (`corrects`, `fixes`, and `integrates` of one card). It is
open from its first claim until its root merges or is cancelled. Cards of `type: job` (builds, renders, playtests) are
not counted: they open no pull request and end as soon as they ran.

At the limit a claim that would start a new job is refused, inside the claim transaction (control.claim), so machines
that claim at the same moment cannot pass it together. Cards of open jobs, P0 and hotfix cards, and cards an open job
waits for still run: a limit that held back what an open job needs would never let that job finish.

2026-12-03 (the-game): 32 open PRs for 15 jobs; one job had 7. Fixes waited behind new cards on the same files, main
moved on, and the fixes conflicted again.

Everything here is pure: records and parsed cards in, answers out. `Snapshot` is one machine's view of one pass.
"""
from __future__ import annotations

import re

from . import state
from .util import scopes_overlap

DEFAULTS = {"max_open_jobs": 0, "one_pr_per_job": False}
WIP_RE = re.compile(r"work-in-progress limit: finish \S+ first", re.I)
NOT_STARTED = ("proposed", "planned")       # sent back to planning (a split card): its children are the work now
NEAR = {"accepted": 0, "verified": 1, "claimed": 2}          # how close to merging; anything else is 3


def limit(cfg) -> int:
    """`[flow] max_open_jobs`, 0 when there is no limit (a value `problems` refuses counts as not set)."""
    raw = getattr(cfg, "flow", None)
    v = raw.get("max_open_jobs", 0) if isinstance(raw, dict) else 0
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def one_pr(cfg) -> bool:
    raw = getattr(cfg, "flow", None)
    return isinstance(raw, dict) and raw.get("one_pr_per_job") is True


def problems(raw) -> list[str]:
    """What is wrong with the [flow] table of a parsed team.toml ([] when fine)."""
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["[flow] must be a table"]
    out = []
    n = raw.get("max_open_jobs", 0)
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        out.append(f"[flow] max_open_jobs = {n!r} must be a whole number (0: no limit)")
    if not isinstance(raw.get("one_pr_per_job", False), bool):
        out.append("[flow] one_pr_per_job must be true or false")
    return out + [f"[flow] {k} is not a setting (use {', '.join(DEFAULTS)})" for k in raw if k not in DEFAULTS]


def parent_of(rec: dict | None, card=None, repo: str = "") -> str | None:
    """The card this one corrects or brings onto the base, from its record (written at claim) or else its card. An
    integrator of several cards is work of its own, so it has no parent here."""
    rec = rec or {}
    if rec.get("generation"):
        many = rec.get("integrates") or []
        return rec.get("corrects") or rec.get("fixes") or (many[0] if len(many) == 1 else None)
    if card is None:
        return None
    many = card.integrates or []
    n = card.corrects or card.fixes or (many[0] if len(many) == 1 else None)
    return f"{repo}#{n}" if n is not None else None


def closed(rec: dict | None, lookup) -> bool:
    """Merged, done, cancelled, or superseded by work that is (or by nothing). Superseded by live work is still open."""
    seen = set()
    while rec and rec.get("state") == "superseded" and rec.get("superseded_by") and rec.get("key") not in seen:
        seen.add(rec.get("key"))
        rec = lookup(rec["superseded_by"])
    return (rec or {}).get("state") in state.RELEASES_HOLDS


def root_of(key: str, lookup, parent) -> str:
    """The root card of `key`'s job. A finished ancestor ends the walk: what is left over stands on its own."""
    seen = {key}
    while True:
        up = parent(key)
        if not up or up in seen:
            return key
        rec = lookup(up) or {}
        if closed(rec, lookup) or rec.get("kind") == "job":
            return key
        seen.add(up)
        key = up


def open_jobs(records: list[dict]) -> dict[str, list[dict]]:
    """{root key: [its claimed, unfinished records]} for every open job, the one closest to merging first."""
    by_key = {r["key"]: r for r in records if r and r.get("key")}

    def parent(k):
        return parent_of(by_key.get(k))
    out: dict[str, list[dict]] = {}
    for r in by_key.values():
        if r.get("generation") and r.get("kind") != "job" and r.get("state") not in (*NOT_STARTED, *state.RELEASES_HOLDS):
            out.setdefault(root_of(r["key"], by_key.get, parent), []).append(r)
    return dict(sorted(out.items(), key=lambda kv: (nearness(kv[1]), number_key(kv[0]))))


def nearness(members: list[dict]) -> int:
    return min((NEAR.get(r.get("state"), 3) for r in members), default=3)


def number_key(key: str) -> tuple:
    repo, _, n = key.rpartition("#")
    return (repo, int(n) if n.isdigit() else 0)


def wip_text(cap: int, jobs: dict, cfg=None) -> str:
    """`work-in-progress limit: finish #x first (jobs 12/12)`: the job closest to merging is the one named."""
    first = next(iter(jobs), "")
    if len(getattr(cfg, "repos", None) or []) <= 1:
        first = "#" + first.rpartition("#")[2]
    return f"work-in-progress limit: finish {first} first (jobs {len(jobs)}/{cap})"


def jobs_line(cfg, records) -> str:
    """`jobs 3/12` for `work status`, "" without a limit."""
    cap = limit(cfg)
    return f"jobs {len(open_jobs(list(records)))}/{cap}" if cap else ""


def refusal(cfg, records: list[dict], key: str, parent_key: str | None, kind: str, exempt: bool, serves) -> str:
    """Why this claim may not start, or "". Run inside the claim transaction, on the latest records. `serves`: the
    roots of the jobs that wait for this card (that one of them is open is checked here)."""
    cap = limit(cfg)
    if not cap or kind == "job" or exempt:
        return ""
    jobs = open_jobs(records)
    if len(jobs) < cap:
        return ""
    by_key = {r["key"]: r for r in records if r and r.get("key")}

    def parent(k):
        return parent_key if k == key else parent_of(by_key.get(k))

    if root_of(key, by_key.get, parent) in jobs or any(k in jobs for k in serves or ()):
        return ""
    return wip_text(cap, jobs, cfg)


def clash(a: dict, b: dict) -> bool:
    """Whether two cards cannot run side by side (the claim's own rules): {kind, scope, exclusive, parallel_safe, groups}."""
    if set(a["groups"]) & set(b["groups"]):
        return True
    if a["kind"] == b["kind"] == "agent" and not (a["parallel_safe"] and b["parallel_safe"]):
        return True

    def writes(c):
        return c["scope"] + c["exclusive"] if c["kind"] == "agent" else c["exclusive"]
    return scopes_overlap(writes(a), writes(b))


class Snapshot:
    """The jobs as one machine sees them on one pass. `cards`: {key: parsed card or None} of the listed issues;
    `closed_keys`: issues closed on GitHub."""

    def __init__(self, cfg, records: list[dict], cards: dict, closed_keys=()):
        self.cfg, self.cap = cfg, limit(cfg)
        self.by_key = {r["key"]: r for r in records if r and r.get("key")}
        self.cards = cards
        self.closed_keys = set(closed_keys)
        self.jobs = open_jobs(records)
        self._serves: dict[str, list[str]] | None = None

    def _parent(self, key: str) -> str | None:
        return parent_of(self.by_key.get(key), self.cards.get(key), key.rpartition("#")[0])

    def job(self, key: str) -> str | None:
        """The open job this card belongs to, or None when claiming it would start a new one."""
        root = root_of(key, self.by_key.get, self._parent)
        return root if root in self.jobs else None

    def _needs(self, key: str, children: dict) -> list[str]:
        card, repo, rec = self.cards.get(key), key.rpartition("#")[0], self.by_key.get(key) or {}
        out = [f"{repo}#{n}" for n in card.all_dependencies] if card is not None else []
        out += [k for k in (rec.get("superseded_by"), (rec.get("merge_failure") or {}).get("fix")) if k]
        return out + children.get(key, [])      # a planned parent is met when its children are

    def serves(self, key: str) -> list[str]:
        """The roots of the open jobs that wait for `key`, directly or through other cards that did not start yet."""
        if self._serves is None:
            self._serves, children = {}, {}
            for k, c in self.cards.items():
                if c is not None and c.parent is not None:
                    children.setdefault(f"{k.rpartition('#')[0]}#{c.parent}", []).append(k)
            done = {k for k in {*self.cards, *self.by_key} if k in self.closed_keys
                    or closed(self.by_key.get(k), self.by_key.get)}
            jobs = {k: j for k in {*self.cards, *self.by_key} - done if (j := self.job(k))}
            for m in sorted(jobs, key=number_key):
                seen, todo = {m}, self._needs(m, children)
                while todo:
                    k = todo.pop()
                    # a correction may carry its root's work, so a superseded card is walked through, not skipped
                    if k in seen or k in done and (self.by_key.get(k) or {}).get("state") != "superseded":
                        continue
                    seen.add(k)
                    todo += self._needs(k, children)
                    if k not in jobs and jobs[m] not in self._serves.setdefault(k, []):
                        self._serves[k].append(jobs[m])
        return self._serves.get(key, [])

    @staticmethod
    def exempt(card) -> bool:
        return card.effective_priority == "P0" or bool(card.hotfix)

    def blocked(self, key: str, card) -> str:
        """Why the limit keeps this card from starting, or "" (control.claim decides again on the latest state)."""
        if not self.cap or len(self.jobs) < self.cap or card.type == "job" or self.exempt(card) or self.job(key) \
                or self.serves(key):
            return ""
        return wip_text(self.cap, self.jobs, self.cfg)

    def order(self, ready: list) -> list:
        """Cards of open jobs first (the job closest to merging first), then P0 and hotfix, then what an open job waits
        for, then new jobs. `ready` is in the usual order, which is kept inside each step."""
        def rank(i):
            root, card = self.job(i.key), self.cards.get(i.key)
            if root:
                return (0, nearness(self.jobs[root]))
            if card is None:
                return (4, 0)
            if self.exempt(card):
                return (1, 0)
            return (2, 0) if self.serves(i.key) else (3, 0)
        return sorted(ready, key=rank)

    def goes_first(self, key: str, card, mine: dict, fixes: list[tuple[str, str, dict]]) -> str:
        """The waiting card of an open job that `card` (a new job) must let start first, or "". `fixes`: (key, code
        repo, clash facts) of the cards of open jobs that could start now. P0, hotfix and needed cards do not wait."""
        if self.exempt(card) or self.job(key) or self.serves(key):
            return ""
        repo = card.repo or key.rpartition("#")[0]
        return next((k for k, r, theirs in fixes if (clash(mine, theirs) if r == repo else
                     bool(set(mine["groups"]) & set(theirs["groups"])))), "")      # groups are team-wide, paths are not


def pr_plan(records: list[dict]) -> tuple[list[tuple[dict, dict]], list[dict]]:
    """([(record whose PR another one replaces, the record that replaces it)], [records whose closed PR comes back]).
    Each open job keeps the PR of its last correction or merge fix: the longest chain, then the newest card. The state
    does not count, so a correction that runs again does not make the older PR flip open and closed."""
    by_key = {r["key"]: r for r in records if r and r.get("key")}

    def depth(key) -> int:
        n, seen = 0, set()
        while key and key not in seen:
            seen.add(key)
            key, n = parent_of(by_key.get(key)), n + 1
        return n
    close, reopen = [], []
    for members in open_jobs(records).values():
        per_repo: dict[str, list[dict]] = {}
        for r in members:
            if r.get("pr"):
                per_repo.setdefault(state.code_repo(r), []).append(r)
        for rows in per_repo.values():
            keep = max(rows, key=lambda r: (depth(r["key"]), number_key(r["key"])))
            if keep.get("pr_superseded"):
                reopen.append(keep)
            close += [(r, keep) for r in rows if r is not keep and not r.get("pr_superseded") and r["pr"] != keep["pr"]]
    return close, reopen

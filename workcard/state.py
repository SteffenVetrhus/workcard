"""Authoritative task state, kept in the control repo at tasks/<owner__repo>/<n>.json.

GitHub (labels, comments, PRs) is a projection of this state: it is written only after a state
change committed here, by the holder of the current generation or by a reconciler reading it.

Lifecycle of a code task:
    ready -> claimed (generation g) -> verified (checks passed on an exact commit)
          -> accepted (a named reviewer accepted that exact commit) -> merged (by git ancestry)
    and at any point: blocked, cancelled, superseded (replaced by a correction)
Jobs and planned parents end in `done`.

Holds: a task's exclusive paths and coordination groups stay reserved from claim until the task is
merged, done, cancelled or superseded, so nothing else can claim them in between, except while the task is
parked: blocked, or waiting for a person (`live_holds` says what a task reserves right now).
"""
from __future__ import annotations

from pathlib import Path

from .util import iso, read_json, write_json

CLAIMABLE = (None, "ready")                          # anything else needs work retry, a correction, ...
HOLDING = ("claimed", "verified", "accepted", "blocked")
FROZEN = ("accepted", "merged", "superseded", "cancelled", "done")   # cannot be claimed again
RELEASES_HOLDS = ("merged", "done", "cancelled", "superseded")
LANDABLE = (None, "ready", "claimed", "verified", "blocked", "accepted", "review")   # work land: a PR landed the work


# What a parked card still reserves (2026-11-26). A hold exists so that two cards do not change the same thing at the
# same time and meet in the merge; it is worth its price only while the holder is on its way to main. In two days the
# log showed 12 "group ... is held by ..." waits, most behind a card nobody was working on: #1695 was handed to the
# owner at 16:04 UTC and went on holding `content-generator` against every other content card.
#
#   claimed    holds everything: an agent is writing those files now.
#   verified   holds everything while its reviews run: its commit is a live candidate, minutes to an hour from
#              acceptance, and a group member started now would be built without it and meet it in the merge queue.
#              Once it waits for a person (`handed_to_person`: a review that used up its attempts and was not sent
#              again, or a risk only a person may sign off) the wait has no end, so its groups are free. Its exclusive
#              paths stay: they name files that do not merge (a scene, a bake), and a second change to them while the
#              first is still a candidate throws one of the two away. Only cards that touch those same paths wait.
#   accepted   holds everything: it is next in the merge queue, and the card after it should start from a base that
#              has it. The same rule as verified once its merge needs a person (`merge_failure.needs_person`).
#   blocked    holds nothing. A blocked run has no commit on its way to main, and its next run starts from the base
#              of that moment, exactly like a card that is `ready` (which never held anything). Whoever claims first
#              holds; the other waits its turn as any two ready cards do.
#
# Nothing here weakens a check: the claim still refuses overlapping running scopes, people's locks and budgets, and the
# merge queue still runs every check on the merged result, which is what catches two changes that do not fit together.
def handed_to_person(rec: dict | None, lead_may_accept: bool | None = None) -> str:
    """Why this verified or accepted task waits for a person with nothing else about to move it, or "".
    `lead_may_accept`: whether the task's team lead may accept its risk (None: no studio team owns it, or the risk
    was not measured; then that rule says nothing, and a team without a studio keeps its holds as before)."""
    rec = rec or {}
    s = rec.get("state")
    if s == "accepted":
        need = (rec.get("merge_failure") or {}).get("needs_person")
        return f"its merge needs a person ({need})" if need else ""
    if s != "verified":
        return ""
    sha = (rec.get("verified") or {}).get("sha")
    have = {r.get("role") for r in rec.get("reviews") or [] if r.get("sha") == sha}
    stopped = sorted(role for role, d in (rec.get("review_dispatch") or {}).items()
                     if isinstance(d, dict) and d.get("sha") == sha and d.get("stopped") and role not in have)
    if stopped:
        return f"the {', '.join(stopped)} review used up its attempts and was not sent again"
    if lead_may_accept is False:
        return "only a person may accept its risk"
    return ""


def live_holds(rec: dict | None, parked: str = "") -> dict:
    """{"exclusive": [...], "groups": [...]}: what this task reserves against other cards right now (the rules are in
    the comment above). `parked`: handed_to_person's answer for it."""
    rec = rec or {}
    held = rec.get("holds") or {}
    if rec.get("state") not in HOLDING or rec.get("state") == "blocked":
        return {"exclusive": [], "groups": []}
    return {"exclusive": list(held.get("exclusive") or []), "groups": [] if parked else list(held.get("groups") or [])}


def ancestry(records: list[dict], parents: list) -> set[str]:
    """Every task `parents` are built from, transitively, through `corrects`, `fixes` and `integrates` as recorded at
    claim time: the lineage a correction or merge fix may work through without waiting on its holds."""
    by_key = {r["key"]: r for r in records if r and r.get("key")}
    out, todo = set(), [p for p in parents if p]
    while todo:
        k = todo.pop()
        if k in out:
            continue
        out.add(k)
        r = by_key.get(k) or {}
        todo += [p for p in [r.get("corrects"), r.get("fixes"), *(r.get("integrates") or [])] if p]
    return out


def is_live(rec: dict | None) -> bool:
    """A task that can still deliver: not merged, done, cancelled or superseded."""
    return (rec or {}).get("state") not in RELEASES_HOLDS


def cancellable(rec: dict) -> tuple:
    """States a task can be cancelled from: anything that has not delivered, and an accepted task the merge queue could
    not merge (a later commit may already supersede it)."""
    base = (None, "ready", "claimed", "verified", "blocked")
    return base + ("accepted",) if (rec or {}).get("state") == "accepted" and (rec or {}).get("merge_failure") else base


def key_path(key: str) -> str:
    """owner/repo#n -> owner__repo/n. Anything else is refused: a bare "571" used to become "/571", which on
    Windows is a path at the drive root (C:/571.json.tmp), so `work cancel 571` failed with a permission error."""
    repo, _, num = str(key).rpartition("#")
    if not repo or "/" not in repo or not num.isdigit():
        raise ValueError(f"expected a task key owner/repo#number, got {key!r}")
    return f"{repo.replace('/', '__')}/{num}"


def path(root: Path, key: str) -> Path:
    return Path(root) / "tasks" / f"{key_path(key)}.json"


def read(root: Path, key: str) -> dict:
    rec = read_json(path(root, key)) or {}
    rec.setdefault("key", key)
    rec.setdefault("generation", 0)
    rec.setdefault("state", None)
    rec.setdefault("holds", {"exclusive": [], "groups": []})
    rec.setdefault("history", [])
    return rec


def write(root: Path, rec: dict, event: str | None = None) -> None:
    if event:
        rec["history"] = (rec.get("history") or [])[-49:] + [{"at": iso(), "event": event, "state": rec.get("state")}]
    if rec.get("state") in RELEASES_HOLDS:
        rec["holds"] = {"exclusive": [], "groups": []}
    before = (read_json(path(root, rec["key"])) or {}).get("state")
    write_json(path(root, rec["key"]), rec)
    if rec.get("state") != before:
        emit(root, {"key": rec["key"], "state": rec.get("state"), "from": before, "event": event or "",
                    "sha": ((rec.get("verified") or {}).get("sha") if rec.get("state") == "verified"
                            else (rec.get("accepted") or {}).get("sha") if rec.get("state") == "accepted"
                            else (rec.get("merged") or {}).get("sha")),
                    "title": rec.get("title") or ""})


EVENTS = "events"


def emit(root: Path, event: dict) -> None:
    """Append one state change to events/<day>.jsonl, in the same control-repo commit as the change itself, so
    `work events --follow` sees exactly what happened, in order, on every machine. Transactions re-run on a fresh
    tree, so two machines never conflict on the file."""
    import json
    day = iso()[:10]
    p = Path(root) / EVENTS / f"{day}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": iso(), **event}, sort_keys=True) + "\n")


def all_tasks(root: Path) -> list[dict]:
    return [r for f in sorted((Path(root) / "tasks").rglob("*.json")) if (r := read_json(f))]


def ref_path(key: str) -> str:
    """owner/repo#n -> owner/repo/n: issue numbers repeat across repos, so refs carry the repo."""
    repo, _, n = key.rpartition("#")
    return f"{repo}/{n}"


def branch(key: str, generation: int) -> str:
    """Each generation works on its own branch; a worker only ever pushes its own."""
    return f"fm/{ref_path(key)}/g{generation}"


def accepted_tag(key: str) -> str:
    return f"fm/accepted/{ref_path(key)}"


def code_repo(rec: dict) -> str:
    return rec.get("code_repo") or rec["key"].rpartition("#")[0]


def pin(rec: dict | None, lookup=None) -> dict | None:
    """The commit downstream work may build on: {sha, run_id}, or None while there is none (not yet
    verified, or being redone). Verified is enough: acceptance is a separate decision. A superseded
    task passes through to its correction."""
    if not rec:
        return None
    s = rec.get("state")
    if s == "superseded" and lookup and rec.get("superseded_by"):
        return pin(lookup(rec["superseded_by"]), lookup)
    if s in ("verified", "accepted", "merged"):
        sha = (rec.get("accepted") or rec.get("verified") or {}).get("sha")
        return {"sha": sha, "run_id": (rec.get("verified") or {}).get("run_id") or rec.get("run_id")} if sha else None
    if s == "done" and rec.get("kind") in ("job", "parent", "human"):
        return {"sha": None, "run_id": rec.get("run_id")}        # a job or parent leaves no commit to build on
    return None


# Building on accepted work (2026-11-26). With the merge queue on, a `depends_on` card waited until its dependency was
# merged, and every link of a chain cost a build, two reviews and the queue's rerun of the checks before the next link
# could even start: 14 of 17 ready cards sat in three such chains with six agent slots free. A dependency that is
# accepted is decided; only its turn in the queue is missing. The dependent now starts on the base branch plus the
# dependency's accepted commit. That commit is recorded in the dependent's `inputs` with `early: true`, and three rules
# keep it honest (worker._build_on_accepted, worker._rebuild_moved, mergeq.MergeQueue._early_wait):
#   - the dependent is never merged before the work it was built on has landed;
#   - a dependency that changed (a correction took its place) or will never land (cancelled) sends the dependent back
#     for a new generation by itself, at most `[merge] max_rebases` times;
#   - a dependency that does not merge cleanly onto the base gives the run back, and the card waits for the landing.
def accepted_pin(rec: dict | None, lookup=None) -> dict | None:
    """{key, sha, run_id} of the accepted commit that stands for this task (itself, or the correction that superseded
    it), or None while there is none: not accepted yet, cancelled, or its merge already failed (then its fix task
    brings it in, and a dependent waits for that)."""
    seen = set()
    while rec and rec.get("state") == "superseded" and lookup and rec.get("superseded_by") and rec.get("key") not in seen:
        seen.add(rec.get("key"))
        rec = lookup(rec["superseded_by"])
    if not rec or rec.get("state") not in ("accepted", "merged") or rec.get("merge_failure"):
        return None
    sha = (rec.get("accepted") or {}).get("sha")
    return {"key": rec.get("key"), "sha": sha, "run_id": (rec.get("verified") or {}).get("run_id") or rec.get("run_id")} \
        if sha else None


def early_inputs(rec: dict | None) -> dict:
    """The accepted, not yet merged dependencies this task's result was built on: {key: {sha, run_id, early}}."""
    return {k: v for k, v in ((rec or {}).get("inputs") or {}).items() if isinstance(v, dict) and v.get("early")}


def moved_early_inputs(rec: dict | None, lookup) -> list[dict]:
    """stale_inputs, for the early ones only: the accepted commit this result was built on is no longer what stands for
    that dependency (`now` is the commit that does, or None when the dependency will never land)."""
    early = early_inputs(rec)
    return [s for s in stale_inputs(rec, lookup) if s["key"] in early] if early else []


def stale_inputs(rec: dict | None, lookup) -> list[dict]:
    """Upstream pins this task's result was built on that have since moved. Only a task that has a
    result is judged; one still queued or running will take the current pins when it starts."""
    if not rec or rec.get("state") in (None, "ready", "claimed", "proposed", "planned"):
        return []
    out = []
    for key, built in (rec.get("inputs") or {}).items():
        now = pin(lookup(key), lookup)
        if now is None or now["sha"] != built.get("sha"):
            out.append({"key": key, "built_on": built.get("sha"), "now": now["sha"] if now else None})
    return out


def satisfied(rec: dict | None, lookup=None) -> bool:
    """A dependency is met by accepted or merged code; `done` counts only for jobs, planned
    parents and a person's own cards (a code task never ends `done`). A superseded task counts through its correction."""
    if not rec:
        return False
    s = rec.get("state")
    if s in ("accepted", "merged"):
        return True
    if s == "done":
        return rec.get("kind") in ("job", "parent", "human")
    if s == "superseded" and lookup and rec.get("superseded_by"):
        return satisfied(lookup(rec["superseded_by"]))
    return False


def landed(rec: dict | None, lookup=None) -> bool:
    """A dependency's work is on the base branch: merged (jobs and planned parents leave nothing to land, so done
    counts for them). Accepted is not enough while the merge queue still has it. A superseded task counts through
    its correction."""
    if not rec:
        return False
    s = rec.get("state")
    if s == "merged":
        return True
    if s == "done":
        return rec.get("kind") in ("job", "parent", "human")
    if s == "superseded" and lookup and rec.get("superseded_by"):
        return landed(lookup(rec["superseded_by"]), lookup)
    return False


# What a person's retry (work retry, the dashboard's Retry) clears: stale check failures that would let a mandate retry
# the card on its own, and the run of tooling blocks (the person fixed the tooling).
RETRY_RESET = {"failed_checks": None, "tooling_streak": 0, "base_red": None, "repeat_block": None}
MAX_TOOLING_STREAK = 3          # consecutive tooling blocks after which a card waits for a person
REPEAT_BLOCK_LIMIT = 2          # blocks in a row for the same cause, on the same card text, that stop the card


# Tooling blocks are retried by Workcard (2026-11-26). A `blocked: tooling` run says nothing about the card: the worker
# crashed on a GitHub error, the agent exited without a change, a tool was refused. Until then every one of them waited
# for a person's `work retry` (#1553 sat an hour for one failed `gh issue edit`), and no lead or director was asked.
# Now the reconciler sends the card back to ready `[defaults] tooling_retries` times in a row (default 2), each after
# `tooling_retry_minutes`; `tooling_streak` (counted in control.submit, reset by any run that is not a tooling block
# and by a person's retry) is the bound. Past it the block is triaged by the lead and the director like any other.
def tooling_retry_due(rec: dict | None, retries: int, wait_s: float, at=None) -> bool:
    """Whether this blocked card's tooling block is due for an automatic retry now. Never a pre-flight block (it
    waits for the base to move: worker._retry_base_red), never past `retries` blocks in a row."""
    from .util import now, parse_iso
    rec = rec or {}
    tooling = rec.get("tooling") or {}
    if rec.get("state") != "blocked" or not tooling or tooling.get("kind") == "preflight":
        return False
    if tooling_retries_spent(rec, retries):
        return False
    since = tooling.get("at") or next((h.get("at") for h in reversed(rec.get("history") or [])
                                       if h.get("state") == "blocked"), None)
    if not since:
        return True
    try:
        return ((at or now()) - parse_iso(since)).total_seconds() >= wait_s
    except (TypeError, ValueError):
        return True


def tooling_retries_spent(rec: dict | None, retries: int) -> bool:
    """A card blocked for tooling whose automatic retries are used up (or turned off): it is triaged like any block."""
    rec = rec or {}
    tooling = rec.get("tooling") or {}
    if rec.get("state") != "blocked" or not tooling or tooling.get("kind") == "preflight":
        return False
    return int(rec.get("tooling_streak") or 0) > int(retries)


# Identical retry loops (2026-11-10): the-game#1000 ran seven generations, each blocked for the same reason (its
# acceptance tests pinned old geometry outside the card's scope), because a mandate retry or a lead's "retry" sent it
# back every time. A card blocked twice in a row for the same cause on the same approved text is stopped: nothing
# re-dispatches it, the director's desk shows it as an escalation, and one comment names the cause. Editing the card
# (a new approved text, so a new digest) or `work retry` (RETRY_RESET) clears the stop.
def block_cause(kind: str, cmds: list | tuple = ()) -> str:
    """One blocked run's cause as a comparable signature: the reason class plus the failing commands, sorted."""
    cmds = sorted({str(c).strip() for c in cmds or [] if str(c).strip()})
    return kind + (": " + " | ".join(cmds) if cmds else "")


def track_repeat(rec: dict, new_state: str, failure: dict | None, generation: int, at: str | None = None) -> bool:
    """Update rec["repeat_block"] for a submitted run. A blocked run with a cause and a card digest counts toward the
    streak when both match the previous one (else it starts a new streak); a tooling block, a lost lease or any block
    without a cause neither counts nor breaks it (it says nothing about the card); any other outcome ends it.
    Returns True when this run is the one that stopped the card."""
    if new_state != "blocked":
        rec.pop("repeat_block", None)
        return False
    cause, card = (failure or {}).get("cause"), (failure or {}).get("card")
    if not cause or not card:
        return False
    prev = rec.get("repeat_block") or {}
    same = prev.get("cause") == cause and prev.get("card") == card
    count = int(prev.get("count") or 1) + 1 if same else 1
    gens = ((prev.get("generations") or []) if same else [])[-9:] + [generation]
    rb = {"cause": cause, "card": card, "count": count, "generations": gens, "at": at or iso()}
    stopped = prev.get("stopped") if same else None
    if stopped is None and count >= REPEAT_BLOCK_LIMIT:
        stopped = generation
    if stopped is not None:
        rb["stopped"] = stopped
    rec["repeat_block"] = rb
    return stopped == generation


def repeat_stop(rec: dict | None, digest: str | None = None) -> str:
    """Why this card must not be dispatched again, or "": it was stopped for a repeated block and its text (`digest`,
    the approval digest of the issue now; None = not known) is the text it was stopped on."""
    rb = (rec or {}).get("repeat_block") or {}
    if not rb.get("stopped") or (digest is not None and digest != rb.get("card")):
        return ""
    return (f"stopped: blocked {rb.get('count')} times in a row for the same cause ({rb.get('cause')}) on the same card "
            "text; edit the card and approve it again, or work retry (your decision is needed)")


def repeat_note(rec: dict) -> str:
    """The one comment a stopped card gets."""
    rb = rec.get("repeat_block") or {}
    gens = ", ".join(f"g{g}" for g in rb.get("generations") or [])
    return (f"Workcard: stopped. This card was blocked {rb.get('count')} times in a row ({gens}) for the same cause, "
            f"and its text has not changed since:\n\n`{rb.get('cause')}`\n\nAnother run would block the same way, so "
            "nothing dispatches it again (no mandate retry, no lead retry). It waits for the director: fix the card "
            "(a check outside its scope, a scope too narrow for its checks, a check that cannot pass) and approve the "
            "edit, or `work retry` it as it is.")


def attempts(rec: dict | None) -> int:
    """Runs that count toward a mandate's `max_attempts`: every generation except those blocked for tooling (a refused
    command, a crashed worker step), which say nothing about the card, and those that stopped on a question
    (questions.py), which failed at nothing."""
    rec = rec or {}
    gen = int(rec.get("generation") or 0)
    free = set(rec.get("tooling_generations") or []) | {q.get("generation") for q in rec.get("questions") or []
                                                         if isinstance(q, dict)}
    return max(0, gen - len([g for g in free if isinstance(g, int) and g <= gen]))


def resolve_sha(verified: str | None, given: str | None) -> str | None:
    """The verified commit when `given` is it or a unique prefix of it (at least 7 hex characters, as `git log --oneline`
    and Workcard's comments show it); otherwise `given` unchanged, so the caller refuses it with the usual message.
    Only the verified commit is a candidate, so a prefix can never pick a different commit."""
    g = (given or "").strip().lower()
    if verified and len(g) >= 7 and all(c in "0123456789abcdef" for c in g) and verified.lower().startswith(g):
        return verified
    return given


def open_defects(rec: dict | None) -> list[dict]:
    """Defect verdicts standing on the task's verified commit: each role's latest review of exactly that commit."""
    sha = ((rec or {}).get("verified") or {}).get("sha")
    latest = {}
    for r in (rec or {}).get("reviews") or []:
        if sha and r.get("sha") == sha:
            latest[r.get("role")] = r
    return [r for r in latest.values() if r.get("verdict") == "defect"]


# A dispatched review that ends with no verdict is sent again (worker._review_rounds), at most `[reviews] max_attempts`
# times per commit and role. The attempts live in the card's record, `review_dispatch[role]`:
#   {sha, attempts (the ones that count), at, by, home, boot, open, history: [{n, at, ended, by, why, counted}], stopped}
# 2026-11-25: three verified cards waited four hours for a person after an `work update` killed their reviews; the count
# lived only in the dispatch, so nothing could tell a killed review from a finished one, and nothing sent it again.
REVIEW_ENDINGS = {
    "no verdict": "ended with no verdict",
    "void": "was void (the reviewer changed the worktree or moved HEAD)",
    "timeout": "ran out of time",
    "error": "failed to run",
    "stale": "never reported (its worker went away; a stop cannot be told from a crash on another machine)",
    "interrupted": "was interrupted when the worker stopped or restarted (not counted)",
    "not run": "could not run on that machine (not counted)",
    "limit": "did not run: the vendor is over its usage limit (not counted)",
}
REVIEW_UNCOUNTED = ("interrupted", "not run", "limit")


def review_dispatch(rec: dict | None, role: str, sha: str | None = None) -> dict | None:
    """The dispatch record of `role` on the verified commit (or `sha`), or None when none was made for it."""
    sha = sha or ((rec or {}).get("verified") or {}).get("sha")
    d = ((rec or {}).get("review_dispatch") or {}).get(role)
    return d if isinstance(d, dict) and d.get("sha") == sha else None


def review_ending(h: dict) -> str:
    return f"{REVIEW_ENDINGS.get(h.get('why'), h.get('why') or 'ended')} at {when(h.get('ended'))}"            + (f" ({h['detail'][:120]})" if h.get("detail") else "")


def review_attempt_line(rec: dict | None, role: str, max_attempts: int, sha: str | None = None) -> str | None:
    """`independent review: attempt 2 of 3, the last one ended with no verdict at 13:15` while it is being sent again;
    what each attempt came to once the attempts are used up. None when no dispatch was made (a person's role, or not yet)."""
    d = review_dispatch(rec, role, sha)
    if not d:
        return None
    hist = d.get("history") or []
    n = int(d.get("attempts") or 0)
    if d.get("open"):
        return (f"{role} review: attempt {n} of {max_attempts} is running on {d.get('by') or '?'} since {when(d.get('started') or d.get('at'))}"
                + (f"; the one before it {review_ending(hist[-1])}" if hist else ""))
    if n >= max_attempts:
        counted = [h for h in hist if h.get("counted", True)]
        tries = "; ".join(f"{i}: {review_ending(h)}" for i, h in enumerate(counted[-max_attempts:], 1)) or "no record of why"
        return (f"{role} review: tried {n} times and stopped ({tries}). It waits for a person: record one with work review "
                f"{(rec or {}).get('key', '<key>')} --sha {str(d.get('sha'))[:12]} --role {role} ..., or send it again with "
                f"work review-again {(rec or {}).get('key', '<key>')} --role {role}")
    if hist:
        last = hist[-1]
        return f"{role} review: attempt {n + 1} of {max_attempts}, the last one {review_ending(last)}; it is sent again on the next pass"
    return None


def review_pending_lines(rec: dict | None, max_attempts: int, sha: str | None = None) -> list[str]:
    """review_attempt_line of every dispatched review of the verified commit that has no verdict yet."""
    sha = sha or ((rec or {}).get("verified") or {}).get("sha")
    have = {r.get("role") for r in (rec or {}).get("reviews") or [] if r.get("sha") == sha}
    return [l for role in ((rec or {}).get("review_dispatch") or {}) if role not in have
            for l in [review_attempt_line(rec, role, max_attempts, sha)] if l]


def review_gave_up(rec: dict | None, max_attempts: int, sha: str | None = None) -> dict:
    """{role: line} for the reviews of the verified commit whose attempts are used up and that have no verdict."""
    sha = sha or ((rec or {}).get("verified") or {}).get("sha")
    have = {r.get("role") for r in (rec or {}).get("reviews") or [] if r.get("sha") == sha}
    out = {}
    for role, d in ((rec or {}).get("review_dispatch") or {}).items():
        if isinstance(d, dict) and d.get("sha") == sha and not d.get("open") and role not in have                 and int(d.get("attempts") or 0) >= max_attempts:
            out[role] = review_attempt_line(rec, role, max_attempts, sha)
    return out


def defect_line(r: dict) -> str:
    """One defect as a person reads it, including what became of it."""
    text = f"{r.get('role')} review by {r.get('by')}: {r.get('note') or 'no note'}"
    if r.get("correction"):
        text += f" (correction {r['correction']}" + (f"; {r['correction_note']}" if r.get("correction_note") else "") + ")"
    elif r.get("no_correction"):
        text += f" (NO correction was filed: {r['no_correction']})"
    return text


# A verified card with a correction filed against it waits on that correction, not on a person: when the correction is
# accepted the merge queue lands it and the original resolves on its own (worker.resolve_corrected). 2026-11-09: such
# originals still showed as "verified, OPEN DEFECT" on every desk and count, so twelve cards read as "ready for review"
# while nothing needed the director. Every place that counts or lists what needs review asks `correction_wait`.
# Only an accepted correction hides the original: once the correction has MERGED, an original still open was not
# resolved (resolve_corrected failed or never ran), and that needs a person, so it is shown and counted.
RESOLVABLE = ("verified", "accepted", "blocked", "ready", None)   # what a landed correction resolves


def correction_targets(key: str, card=None, rec: dict | None = None) -> list[str]:
    """The tasks a correction corrects: its card's `fixes:` and `corrects:` (both, if a card sets both) and its
    record's `fixes` / `corrects` (recorded at claim)."""
    repo = key.rpartition("#")[0]
    out = []
    for n in (getattr(card, "fixes", None), getattr(card, "corrects", None)) if card is not None else ():
        if n is not None and f"{repo}#{n}" not in out:
            out.append(f"{repo}#{n}")
    for f in ("fixes", "corrects"):
        k = (rec or {}).get(f)
        if k and k not in out:
            out.append(k)
    return [k for k in out if k != key]


def corrections_of(records=(), cards: dict | None = None) -> dict[str, list[str]]:
    """{task key: [keys of corrections filed against it]}, from every source that names one: a card's `fixes:` /
    `corrects:` (known before the correction is claimed), a record's `fixes` / `corrects` (recorded at claim) and a
    defect review's `correction` (recorded when it was filed)."""
    out: dict[str, list[str]] = {}

    def add(orig, k):
        if orig and k and orig != k and k not in out.setdefault(orig, []):
            out[orig].append(k)
    for k, c in (cards or {}).items():
        for orig in correction_targets(k, c) if c is not None else ():
            add(orig, k)
    for r in records or ():
        if not r or not r.get("key"):
            continue
        for orig in correction_targets(r["key"], None, r):
            add(orig, r["key"])
        for rv in r.get("reviews") or []:
            add(r["key"], rv.get("correction"))
    return out


def correction_wait(key: str, corrections: dict[str, list[str]] | None, lookup, dead=(),
                    merge_queue: bool = True) -> dict | None:
    """What a task's filed correction means for it, following the chain (a correction of a correction):
    {"key", "state", "lands", "hides", "stuck", "label"} for the correction that decides it, or None when none counts.

    - an accepted correction: `lands` and `hides` (the merge queue lands it, and this task with it; no review);
    - one still worked or verified: `hides` (the task waits on it, not on a person);
    - one already merged while this task is still open: `stuck`, NOT hidden (resolving it failed or never ran;
      a person closes or resolves it).
    `merge_queue` words an accepted correction ("in merge queue" only when the queue is on). Cancelled corrections,
    and `dead` keys (closed issues), do not count."""
    if not corrections or not key:
        return None
    found, seen, parent = [], {key}, {}
    todo = [(k, key) for k in corrections.get(key) or []]
    while todo:
        k, up = todo.pop(0)
        if k in seen:
            continue
        seen.add(k)
        st = (lookup(k) or {}).get("state")
        if st == "cancelled" or (k in dead and st not in ("accepted", "merged")):
            continue
        found.append((k, st))
        parent[k] = up
        todo += [(c, k) for c in corrections.get(k) or []]
    settled = set()                            # corrections a merged correction already replaced: not in progress
    for k, st in found:
        if st == "merged":
            up = parent.get(k)
            while up and up != key and up not in settled:
                settled.add(up)
                up = parent.get(up)
    num = lambda k: k.rpartition("#")[2]
    accepted = [k for k, st in found if st == "accepted" and k not in settled]
    live = [(k, st) for k, st in found if st not in RELEASES_HOLDS and k not in settled]
    merged = [k for k, st in found if st == "merged"]
    if accepted:
        k = accepted[-1]
        how = "accepted, in merge queue" if merge_queue else "accepted, waiting to merge"
        return {"key": k, "state": "accepted", "lands": True, "hides": True, "stuck": False,
                "label": f"lands with #{num(k)} ({how})"}
    if live:
        k, st = live[-1]
        return {"key": k, "state": st, "lands": False, "hides": True, "stuck": False,
                "label": f"correction #{num(k)} in progress ({st or 'not started'})"}
    if merged:
        k = merged[-1]
        return {"key": k, "state": "merged", "lands": False, "hides": False, "stuck": True,
                "label": f"correction #{num(k)} merged but #{num(key)} still open: close/resolve it"}
    return None


def correction_waits(issues, cards, recs, merge_queue: bool = True) -> dict[str, dict]:
    """{key: correction_wait} for every open verified card a correction was filed against. Those with `hides` are
    left out of "needs review" everywhere (they land with or wait on their correction); `stuck` ones stay in it."""
    recs = recs or {}
    corrections = corrections_of(recs.values(), cards)
    dead = {i.key for i in issues if i.closed}
    lookup = lambda k: recs.get(k) or {}
    out = {}
    for i in issues:
        st = (recs.get(i.key) or {}).get("state") or i.state
        if i.closed or st not in ("verified", "review"):
            continue
        w = correction_wait(i.key, corrections, lookup, dead, merge_queue)
        if w:
            out[i.key] = w
    return out


# -- review verdicts ---------------------------------------------------------------------------------------------
# `pass-with-followup`: the work passes and is accepted with a finding still open, which a named follow-up card
# carries. 2026-11-09: the director accepted #741 with a supervisor's "changes required" outstanding by filing a
# follow-up card, and the record said a plain `pass`, so the audit trail lost the override.
PASS_WITH_FOLLOWUP = "pass-with-followup"
VERDICTS = ("pass", PASS_WITH_FOLLOWUP, "defect")


def passed(verdict: str | None) -> bool:
    """A verdict that counts as a pass (for acceptance, ordered reviews and a lead's decision)."""
    return verdict in ("pass", PASS_WITH_FOLLOWUP)


def parse_followup(value) -> str | None:
    """The follow-up card as `#N` (or `owner/repo#N` for another repo), from `812`, `#812` or `owner/repo#812`;
    None when it is not an issue reference."""
    import re
    m = re.fullmatch(r"\s*(?:([\w.-]+/[\w.-]+))?#?(\d+)\s*", str(value or ""))
    if not m or int(m.group(2)) <= 0:
        return None
    return f"{m.group(1) or ''}#{int(m.group(2))}"


def check_verdict(verdict: str | None, followup=None) -> tuple[str | None, str]:
    """(normalised follow-up or None, error or ""). A `pass-with-followup` must name its follow-up card."""
    if verdict not in VERDICTS:
        return None, f"verdict must be one of {', '.join(VERDICTS)}, not {verdict!r}"
    if verdict != PASS_WITH_FOLLOWUP:
        return None, ""
    f = parse_followup(followup)
    if not f:
        return None, ("a pass-with-followup verdict needs the follow-up card: --followup <issue#>"
                      + (f" ({followup!r} is not an issue number)" if followup else ""))
    return f, ""


def clean_followup_notes(notes) -> list[str]:
    """A reviewer's follow-up notes as they are stored: strings, trimmed, empty ones and repeats dropped, each cut at
    1000 characters, at most 20. A bare string is one note. 2026-11-25: a pass can carry them (`work verdict pass
    --followup-note "file:line: what and the corrected text"`); they never stop acceptance or the merge."""
    if isinstance(notes, str):
        notes = [notes]
    out = []
    for n in notes or []:
        t = str(n or "").strip()
        if t and t[:1000] not in out:
            out.append(t[:1000])
    return out[:20]


def verdict_text(r: dict | None) -> str:
    """A review's verdict as a person reads it: `pass`, `defect`, `passed with follow-up #N` (a person's override that
    names a card) or `pass (2 follow-up notes)` (a reviewer's own notes, collected on a card of their own)."""
    r = r or {}
    if r.get("verdict") == PASS_WITH_FOLLOWUP:
        return f"passed with follow-up {r.get('followup') or '(none named)'}"
    n = len(r.get("followup_notes") or []) if r.get("verdict") == "pass" else 0
    return str(r.get("verdict") or "") + (f" ({n} follow-up note{'s' if n != 1 else ''})" if n else "")


def pass_notes(rec: dict | None, sha: str | None = None) -> list[dict]:
    """[{role, by, sha, note, i}]: the follow-up notes of each role's latest review of `sha` (default: the accepted
    commit, else the verified one) when that review is a pass."""
    rec = rec or {}
    sha = sha or (rec.get("accepted") or {}).get("sha") or (rec.get("verified") or {}).get("sha")
    latest = {}
    for r in rec.get("reviews") or []:
        if sha and r.get("sha") == sha:
            latest[r.get("role")] = r
    return [{"role": r.get("role"), "by": r.get("by"), "sha": sha, "note": n, "i": i}
            for r in latest.values() if r.get("verdict") == "pass" for i, n in enumerate(r.get("followup_notes") or [])]


def current_followups(rec: dict | None) -> list[dict]:
    """Each role's latest review of the verified commit that passed with a follow-up."""
    sha = ((rec or {}).get("verified") or {}).get("sha")
    latest = {}
    for r in (rec or {}).get("reviews") or []:
        if sha and r.get("sha") == sha:
            latest[r.get("role")] = r
    return [r for r in latest.values() if r.get("verdict") == PASS_WITH_FOLLOWUP]


# -- acceptance ---------------------------------------------------------------------------------------------------
def when(at: str | None) -> str:
    """An ISO time as a person reads it on this machine: `10:42` today, else `2026-11-08 10:42`."""
    from datetime import datetime
    from .util import parse_iso
    try:
        t = parse_iso(at).astimezone()
    except Exception:
        return str(at or "an unknown time")
    return t.strftime("%H:%M") if t.date() == datetime.now().astimezone().date() else t.strftime("%Y-%m-%d %H:%M")


def already_accepted(rec: dict | None, sha: str | None = None) -> tuple[bool, str] | None:
    """The answer to accepting a card someone already accepted, or None when it is not accepted. (True, message) when
    `sha` is the accepted commit (or a 7+ character prefix of it): nothing to do, a success. (False, refusal) for any
    other commit: an accepted card does not take a second commit, and the refusal names the one accepted, by whom
    and when."""
    rec = rec or {}
    acc = rec.get("accepted") or {}
    if rec.get("state") not in ("accepted", "merged", "done") or not acc:
        return None
    done = acc.get("sha") or ""
    by = acc.get("by") or acc.get("login") or "someone"
    msg = f"{rec.get('key') or 'this card'} is already accepted by {by} at {when(acc.get('at'))} (sha {done[:7]})"
    if rec.get("state") != "accepted":
        msg += f"; it is {rec['state']} since"
    if not sha or not done or resolve_sha(done, sha) != done:
        return False, (f"refused: {msg}; {str(sha or '(no sha)')[:12]} is not that commit, so nothing changed "
                       "(a new commit needs a correction card)")
    return True, msg + "; nothing to do"

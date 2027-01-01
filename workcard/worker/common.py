"""Constants, the Running record, the worker's exceptions and small helpers every part of the worker uses.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import string
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import limits
from ..util import (ProcessScope, now,
                   parse_iso)


EXCLUDES = (".foreman/", ".claude/settings.local.json")
SKILL_MAX_CHARS = 24000
DIRECTOR_ROLE = "director"                  # the role name of an automatic director's session (its ledger, its run folder)
DIRECTOR_RULES = ".workcard/director.md"    # the repository's standing rules for the automatic director
OLD_DIRECTOR_RULES = ".foreman/director.md" # where they were before (issue 6): read when the new file is not there
LEAD_DIFF_CHARS = 150_000
REVIEW_BY = re.compile(r"\[([^\]\s]+)\] ")   # "[claude] it changed the worktree": the vendor of a review attempt that ended
SESSION_EXIT = "EXIT"                       # a review/triage/director session's exit code, next to its agent.log
# Review attempts: `[reviews] max_attempts` (default 3) and `retry_minutes` (default 5), config.review_max_attempts.
RECONCILE_EVERY_S = 300
MERGE_CHECK_S = 120
GC_EVERY_S = 120
ARTIFACT_EXPIRY_S = 6 * 3600   # `[artifacts] keep_days` is applied this often
CAPS_EVERY_S = 300
GIT_TIMEOUT_S = 900
HEARTBEAT_RETRY_S = 15
HEARTBEAT_TOLERANCE_S = 1.0
CLONE_TIMEOUT_S = 4 * 3600


@dataclass
class Running:
    key: str
    run_id: str
    vendor: str
    slot: str
    repo: str
    scope: list[str]
    parallel_safe: bool
    run_dir: Path | None = None
    proc: subprocess.Popen | None = None
    thread: threading.Thread | None = None
    started: float = field(default_factory=time.monotonic)
    lost: bool = False                  # lease taken over by someone else: stop, touch nothing
    final_state: str | None = None      # set once the issue's final label was written
    warm_slot: int | None = None        # index into the repo's warm worktree pool, if used
    generation: int = 0                 # this claim's generation of the task
    submitted: bool = False             # outcome sent to the control repo (authoritative or stale)
    extra: dict = field(default_factory=dict)   # control-repo files written at release (metric trends)
    agent_exit: dict | None = None      # {code, tail} when the agent process exited non-zero
    inputs: dict = field(default_factory=dict)   # upstream commits this run is built on: {key: {sha, run_id}}
    integration: str = ""               # note for the agent: what was merged and what it must merge itself
    unmerged: list = field(default_factory=list)  # [(key, sha)] pinned commits the worker could not merge cleanly
    procs: ProcessScope = field(default_factory=ProcessScope)   # every process of this run, whatever stage it is in
    library_prepared: bool = False      # the Unity Library cache was applied to this run's worktree
    unity_job_ok: bool = False          # this run's Unity job succeeded
    leftovers: str = ""                 # "crashed" / "stopped": kill what the run's processes left running
    integrated: list = field(default_factory=list)   # keys whose commits the worker merged (or tried to) into the run
    integrated_shas: list = field(default_factory=list)   # their exact commits: what came in is not this run's change
    start_sha: str = ""                 # the commit the agent started from: the base plus what was merged in cleanly
    card_digest: str = ""               # approval digest of the card text this run started on
    adapter: object = None              # the vendor CLI this run started with; kept when the settings change mid-run
    activity: str = "build"             # what holds the slot now: build, lead review, <role> review, lead triage
    review_slot: bool = False           # the review moved it from its agent slot to a `review` slot
    branch_head: str = ""               # the base branch's head, when the run's base is that plus accepted dependencies
    built_on: str = ""                  # note for the agent: the accepted work its worktree already contains
    card_env: dict = field(default_factory=dict)   # the card's context for the run's processes (names.CARD_ENV)


class NotFresh(RuntimeError):
    """A session's folder could not be made new and empty: something is in its place that cannot be removed."""


def _is_link(path: Path) -> bool:
    """A symbolic link, or on Windows a junction: either makes a path lead somewhere else."""
    return path.is_symlink() or bool(getattr(os.path, "isjunction", lambda p: False)(path))


NOTES_COMMENT_CHARS = 50_000     # GitHub refuses a comment over 65,536 characters; the rest is in the control repo


def agent_text(path: Path, limit: int | None = None) -> str:
    """The text of a file an agent wrote in its run folder, or "" when it is not there, not a regular file (a link
    is never followed: it could lead to any file this account can read) or unreadable. `limit` keeps the first
    characters and says how many were left out."""
    path = Path(path)
    try:
        if _is_link(path) or not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if limit is not None and len(text) > limit:
        text = text[:limit] + f"\n\n[workcard] {len(text) - limit} more characters are in the run's notes.md in the control repo"
    return text


def fresh_dir(path: Path) -> Path:
    """Make `path` a new, empty, real folder, whatever is there now, and return it; NotFresh when that cannot be done.
    The folder a review, triage or director session records its result in is made with this.

    2026-12-13: those folders are inside a worktree an agent wrote in before (`.foreman/lead-review`, ...), and they
    were cleared with `shutil.rmtree(..., ignore_errors=True)`. rmtree refuses a link to a folder and the error was
    ignored, so a builder could leave `.foreman/lead-review` pointing at a folder holding a `verdict.json` that says
    pass; when the lead's session then wrote nothing, that file was read as the lead's verdict and the team accepted
    the builder's own work. A link is removed as a link (never followed), a file or a folder is deleted, the folder
    above must be a real one, and the new folder is created, not adopted."""
    path = Path(path)
    if _is_link(path.parent):
        raise NotFresh(f"{path.parent} is a link, not a folder: no session records its result through it")
    if os.path.lexists(path):
        try:
            if _is_link(path) or not path.is_dir():
                path.unlink()
            else:
                shutil.rmtree(path)
        except OSError:
            for remove in (os.unlink, os.rmdir):      # a junction goes with rmdir; a link to a folder with unlink
                try:
                    remove(path)
                    break
                except OSError:
                    continue
    if os.path.lexists(path):
        raise NotFresh(f"{path} is in the way and could not be removed: no session records its result there")
    path.mkdir(parents=True)
    return path


class LeaseLost(Exception):
    pass


class PreflightFailed(Exception):
    """A check already fails on the base commit: the agent never starts (see Worker._preflight)."""

    def __init__(self, stage: dict, stages: list[dict], base_sha: str):
        super().__init__(f"preflight: `{stage['cmd']}` fails on the base commit {base_sha[:12]}")
        self.stage, self.stages, self.base_sha = stage, stages, base_sha


class SetupFailed(Exception):
    """The repository's setup steps failed in the fresh worktree: the agent never starts (see reposetup.py)."""

    def __init__(self, stage: dict):
        super().__init__(f"setup: `{stage['cmd']}` failed")
        self.stage = stage


class LandFirst(Exception):
    """An accepted dependency this run was to be built on cannot be merged into its worktree (it conflicts with the
    base branch, or it is no longer accepted): the run is given back and the card waits for the dependency to land."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


class SubmitFailed(Exception):
    pass


class VendorLimited(Exception):
    """The vendor refused the session for its usage limit (limits.detect): the run says nothing about the card."""

    def __init__(self, hit: dict):
        super().__init__(limits.line(hit))
        self.hit = hit


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def schedule_due(sch: dict, local) -> bool:
    """`at` "HH:MM" (this machine's local time) has passed today, and today is one of `days`:
    "daily" (default), "weekdays", "weekends" or a list like "mon,wed,fri"."""
    days = str(sch.get("days", "daily")).lower()
    today = DAYS[local.weekday()]
    allowed = (DAYS if days == "daily" else DAYS[:5] if days == "weekdays" else DAYS[5:] if days == "weekends"
               else tuple(d.strip()[:3] for d in days.split(",")))
    return today in allowed and local.strftime("%H:%M") >= str(sch.get("at", "00:00"))


# numbers that move on their own inside the reason texts: "cpu 91.5% > 90%", "free ram 1.2GB < 2GB", "$1.40 of $5.00",
# "12 min". A card or issue number (#12, owner/repo#12) and a word's own digits are kept: those are real changes.
_MOVING = re.compile(r"(?<![#\w/.])\$?\d+(?:\.\d+)?(?:\s?(?:%|GB|MB|KB|min|minutes|seconds|ms|s|h|k|m)\b)?")


def _calm(text) -> str:
    """A reason text with its moving figures masked, so a worker idling under load (or waiting on a budget) compares equal
    to itself while the reason is the same; a different reason still differs."""
    return _MOVING.sub("N", str(text))


def _heartbeat_state(info: dict) -> str:
    """The worker record without what changes on its own: what has to differ for an idle heartbeat to be worth a commit.
    Left out: the load numbers, the announced interval (it doubles by itself) and `why_at` (the time of the last pass
    over the ready cards; it moved every poll, so before 2026-11-25 no idle record ever compared equal and the
    suppression never fired)."""
    calm = {k: v for k, v in info.items() if k not in ("load", "why_at", "heartbeat_interval_s")}
    calm["idle"] = _calm(calm.get("idle", ""))
    calm["why"] = {k: _calm(v) for k, v in (calm.get("why") or {}).items()}
    calm["unavailable"] = {k: _calm(v) for k, v in (calm.get("unavailable") or {}).items()}
    calm["update_wait"] = _calm(calm.get("update_wait") or "")       # "lap1 (5 of 20 min)", "draining: 2 run(s)"
    return json.dumps(calm, sort_keys=True, default=str)


# What other machines act on at once, so a change in any of these is never held back by `heartbeat_change_seconds`
# (2026-11-25: 21 heartbeat commits in 13 minutes from one busy machine, ~3.5 a minute across three; the owner wants a
# busy machine at about one every four minutes, so display-only changes are coalesced and these are not):
#   paused, team_paused, paused_reason: stagger()'s "ahead" list skips paused machines, taskgraph skips them when it counts free slots;
#   updating, update_auto, update_target, update_hold, update_failed, update_failed_target: autoupdate.stagger() and
#     did_not_come_back() decide whose turn the update is from these; a stale "updating" or "update_failed" lets two machines
#     restart together or one start over a failed update (the same fields feed `work status` / `work doctor`);
#   version, commit: stagger() compares `commit` to the target to find who is on it and who is behind.
# Left to wait (display only, nothing schedules on them): running, slot_users (taskgraph shows free slots; claims are
# arbitrated by the claim files, never by a heartbeat), idle, why, why_at, unavailable, busy_no_claim, caps, slots, vendors.
# `started` never changes in a run; `heartbeat_interval_s` and `load` are already outside the comparison.
URGENT_FIELDS = ("paused", "team_paused", "paused_reason", "updating", "update_auto", "update_target", "update_hold",
                 "update_failed", "update_failed_target", "version", "commit")


def _urgent_state(info: dict) -> str:
    return json.dumps({k: info.get(k) for k in URGENT_FIELDS}, sort_keys=True, default=str)


def slugify(s: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:n] or "task"


def new_run_id(host: str) -> str:
    rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{slugify(host, 20)}-{rnd}"


# what the reconciler resolves after the fact when a correction merged: tasks waiting on a person (a ready one may be a
# deliberate `work retry`, so only the merge itself resolves that)
LATE_RESOLVE = ("verified", "accepted", "blocked")
                                          # and a final period around the command are ignored, and a backslash-escaped quote inside the
                                          # note stays in it (2026-11-08: Codex reviews of #690 and #711 "gave no verdict")


def _age_min(at: str | None) -> float:
    if not at:
        return 0.0
    try:
        return (now() - parse_iso(at)).total_seconds() / 60
    except Exception:
        return 0.0


def _int_setting(value, default: int) -> int:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else default
    except (TypeError, ValueError):
        return default

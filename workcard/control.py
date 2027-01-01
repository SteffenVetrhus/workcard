"""The control repo: shared machine state in git. Every write is an optimistic transaction:

    fetch -> reset to origin -> mutate files -> commit -> push
    push rejected (someone else won the race) -> start over

A non-fast-forward rejection is our compare-and-swap, so two laptops can never both
hold a lease for the same issue.
"""
from __future__ import annotations

import hashlib
import random
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from . import flow, state, studio
from .util import (LockBusy, file_lock, iso, now, parse_iso, queue_lock, read_json, run, scopes_overlap, slow_step,
                   today, write_json)

GIT_TIMEOUT_S = 120
LOCK_TIMEOUT_S = 60                # how long to wait for another process using this clone
RENEWAL_LOCK_TIMEOUT_S = 300       # lease renewal waits longer: giving up on it risks a running build
CLOCK_SKEW_S = 120
REQUEUE_MARKER_S = 120
PUBLISH_CLAIM_S = 600
# An index.lock this old, with no git process in the clone, is removed. 2026-11-26: it was 10 minutes, the length of a
# lease (`lease_ttl_seconds` = 600), so one killed git cost this machine every heartbeat, claim and submit until its
# running builds were lost too (24 Nov, 14:41-14:49 UTC). Workcard kills its own git after GIT_TIMEOUT_S (120 s), so a
# lock older than that with no git process alive has no owner.
STALE_INDEX_LOCK_MIN = 2
# Read-only commands and the worker's clone (2026-11-27, issue #71). `work status` and `work why` refreshed the clone the
# worker uses: a session polling `work status` every 30 s on a host short of memory added to a `git reset` that ran past
# 120 s, left index.lock, failed heartbeats for eight minutes and cost a card its lease. A read-only command now never
# waits for the clone's lock: it reads the clone as it is when anything on this machine (the worker's tick refreshes
# it every poll) brought it up to date within READ_FRESH_S; otherwise it refreshes only if the lock is free that very
# moment, and else reads the files as they are, saying how old they are (ControlRepo.read_refresh).
READ_FRESH_S = 120
# The commands whose refresh is a read (cli.main marks the process); `limits` and `studio` only in their listing forms.
READ_ONLY_COMMANDS = frozenset({"status", "why", "tree", "locks", "limits", "events", "stats", "doctor", "studio"})
# The MCP server's read-only tools (mcp_server marks their control repo). The dashboard's state build calls
# read_refresh itself; its buttons (accept, approve, ...) go through transactions, which refresh as before.
READ_ONLY_TOOLS = frozenset({"foreman_status", "foreman_why", "foreman_tree", "foreman_events", "foreman_task_result"})
_PROCESS = {"reads_only": False}


def read_only_command(a) -> bool:
    """Whether the parsed `work` command only reads the control repo (READ_ONLY_COMMANDS, in their listing-only forms)."""
    cmd = getattr(a, "cmd", None)
    if cmd not in READ_ONLY_COMMANDS:
        return False
    if cmd == "limits":
        return getattr(a, "action", None) in (None, "list") and not getattr(a, "vendor", None)
    if cmd == "studio":
        sub = getattr(a, "sub", None) or "show"
        return sub == "show" or (sub == "preset" and getattr(a, "file", None) in (None, "list", "show"))
    return True


def mark_read_only_process(on: bool = True) -> None:
    """Every ControlRepo made in this process from now on refreshes as a read (cli.main, for READ_ONLY_COMMANDS)."""
    _PROCESS["reads_only"] = bool(on)


PR_CLOSING_STATES = ("cancelled", "superseded")   # their open PR is closed by the reconciler
RUN_FILES = ("evidence.json", "ledger.jsonl", "state.json", "checkpoint.md", "result.json", "notes.md", "card.json")
RUN_FILE_MAX = 4 * 1024 * 1024      # bytes of one run file kept in the control repo (an agent writes some of them)


def _redact_run_text(cfg, text: str) -> str:
    """An agent's own text on its way into the control repo, with the values of the secret variables replaced."""
    try:
        from .adapters.base import redact, secret_names
        return redact(text, secret_names(getattr(cfg, "adapters", None)))
    except Exception:
        return text


def home_id(home) -> str:
    """A short, path-free name for one FOREMAN_HOME: tells two workers on one host apart in the claims."""
    return hashlib.sha1(str(Path(home).resolve()).lower().encode()).hexdigest()[:12]


def lock_id(repo: str, pattern: str) -> str:
    import hashlib
    return hashlib.sha1(f"{repo}:{pattern}".encode()).hexdigest()[:16]


key_path = state.key_path


def budget_reserved(records: list[dict], skip: set | frozenset = frozenset()) -> dict[str, float]:
    """{budget: amount reserved} by tasks that still hold (claimed through accepted, and blocked)."""
    out: dict[str, float] = {}
    for o in records:
        if o.get("key") in skip or o.get("state") not in state.HOLDING:
            continue
        for k, v in (o.get("reserves") or {}).items():
            out[k] = out.get(k, 0.0) + float(v or 0)
    return out


def budget_shortfall(records: list[dict], key: str, lineage: set, reserves: dict, budgets: dict) -> str:
    """Why `reserves` does not fit the team's [budgets] next to what other live tasks hold, or "". A task's lineage
    (the card it corrects or fixes) is not counted against it: a correction replaces that share, it does not add one.
    2026-11-08: the 150k triangle ceiling was a number in a doc, so parallel art cards each assumed all of it."""
    if not reserves or not budgets:
        return ""
    held = budget_reserved(records, skip=lineage | {key})
    for name, want in reserves.items():
        b = budgets.get(name)
        total = (b or {}).get("total") if isinstance(b, dict) else b
        if total is None:
            continue
        used = held.get(name, 0.0)
        if used + float(want) > float(total):
            unit = (b or {}).get("unit", name) if isinstance(b, dict) else name
            return (f"budget {name}: {used:,.0f} of {float(total):,.0f} {unit} reserved by live tasks; this card needs "
                    f"{float(want):,.0f}")
    return ""


class ControlRepo:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root: Path = cfg.control_dir
        self.branch = cfg.control_branch
        self.lock_file = cfg.home / "control.lock"
        self._queue = queue_lock(self.lock_file)
        self._fetching = threading.Lock()
        self._local = threading.local()
        # A person's command (`work accept`, `work cancel`, ...) sets these: `say(text)` hears every wait longer than a
        # moment (the clone's lock, a fetch, a push), the lock wait goes first once it has waited, and a fetch made
        # less than `fetch_reuse_s` ago is reused by the next transaction instead of fetched again (the push is the
        # compare-and-swap, and a rejected push always fetches afresh, so this never writes over newer state).
        self.say = None
        self.interactive = False
        self.fetch_reuse_s = 0.0
        self._fetched_at = None
        self._fetch_ok = False
        # A read-only command's refresh never waits for the clone's lock (read_refresh); `read_note` says how old
        # the data is when it could not refresh.
        self.reads_only = _PROCESS["reads_only"]
        self.read_note: str | None = None

    # -- git plumbing -------------------------------------------------------------------------
    def _git(self, *args, check=True, timeout=GIT_TIMEOUT_S):
        try:
            return run(["git", *args], cwd=self.root, check=check, timeout=timeout)
        except subprocess.TimeoutExpired:
            self._after_killed_git()
            raise

    def _after_killed_git(self) -> bool:
        """Our own git command ran into its timeout and was killed, which leaves `.git/index.lock` behind when it was
        writing the index. While this thread holds the clone's lock no other Workcard process uses git in the clone, so
        the lock file is the dead command's: remove it now instead of waiting for it to age (clear_stale_index_lock).
        A git that still runs in the clone (a person's, by hand) keeps it; a fetch never takes the index lock and is
        not counted. Outside the clone's lock (the fetch) nothing is removed.
        2026-11-24: `git reset --hard` timed out with 0.8 GB of free memory; the lock it left failed 47 heartbeats and
        16 ticks in eight minutes, and #1247's finished run was thrown away."""
        if not getattr(self._local, "holding", 0):
            return False
        lock = self.root / ".git" / "index.lock"
        for _ in range(6):                           # the killed process may take a moment to leave the process table
            if not lock.exists():
                return False
            if not git_running_in(self.root, index_only=True):
                try:
                    lock.unlink()
                except OSError:
                    return False
                self.removed_locks = getattr(self, "removed_locks", 0) + 1
                return True
            time.sleep(0.5)
        return False

    def ensure(self) -> None:
        if (self.root / ".git").exists():
            return
        if self.root.exists() and any(self.root.iterdir()):
            # A plain folder here (a half-finished setup, a hand-made team.toml) would make every worker on this
            # machine read settings nobody else sees and commit heartbeats nowhere. Never adopt it silently.
            raise RuntimeError(f"{self.root} exists but is not a git clone of the control repo; "
                               f"move it away (e.g. rename it to control.broken) and run `work setup` again")
        if not self.cfg.control_url:
            raise RuntimeError("no control repo configured: set [control] url in worker.toml")
        self.root.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "-q", self.cfg.control_url, str(self.root)], timeout=GIT_TIMEOUT_S * 5)
        self._git("config", "user.name", f"foreman@{self.cfg.host}")
        self._git("config", "user.email", f"foreman@{self.cfg.host}.local")
        if self._git("rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
            self._git("checkout", "-q", "-B", self.branch)
            (self.root / "README.md").write_text(
                "# foreman-control\n\nMachine state for foreman. Written by `work` workers; "
                "do not edit by hand while workers are running.\n", encoding="utf-8")
            for d in ("claims", "workers", "runs", "spend", "approved", "locks"):
                (self.root / d).mkdir(exist_ok=True)
                (self.root / d / ".keep").write_text("", encoding="utf-8")
            self._git("add", "-A")
            self._git("commit", "-q", "-m", "init foreman-control")
            self._git("push", "-q", "origin", f"HEAD:{self.branch}", check=False)

    @property
    def _dirty_marker(self) -> Path:
        # Set while a transaction may have touched the tree; shared by every process using this clone.
        return self.root / ".git" / "fm-dirty"

    @contextmanager
    def _locked(self):
        """Exclusive use of the clone. One transaction costs many git processes and two network calls, so under
        heavy load a worker's own threads (ticks, runs, the merge queue, heartbeats) easily spend longer than any
        sensible timeout waiting for each other. They queue in this process, with lease renewal first, and only
        the wait for other processes on this machine (`work`, the dashboard) can time out.
        A read-only command's reads never wait for it (_read_lock); its transactions, if any, lock as always."""
        if self.reads_only and not getattr(self._local, "writing", 0) and not getattr(self._local, "holding", 0):
            with self._read_lock():
                yield
            return
        renewing = getattr(self._local, "renewing", False)
        timeout = RENEWAL_LOCK_TIMEOUT_S if renewing else LOCK_TIMEOUT_S
        with self._queue.hold(0 if renewing else 1):
            try:
                lock = file_lock(self.lock_file, timeout=timeout, on_wait=self._say_waiting if self.say else None,
                                 priority=self.interactive)
                lock.__enter__()
            except LockBusy as e:
                raise ControlBusy(e, timeout) from None
            self._local.holding = getattr(self._local, "holding", 0) + 1
            try:
                self.clear_stale_index_lock()
                yield
            finally:
                self._local.holding -= 1
                lock.__exit__(None, None, None)

    @contextmanager
    def _read_lock(self):
        """A read-only command reads the clone's files under its lock when the lock is free this very moment, and
        otherwise without it: never waiting for the worker (#71). A file the worker is rewriting at that moment reads as
        missing (read_json), for this one look; nothing is written either way."""
        try:
            lock = file_lock(self.lock_file, timeout=0, notice_after=float("inf"))
            lock.__enter__()
        except LockBusy:
            lock = None
        try:
            yield
        finally:
            if lock is not None:
                lock.__exit__(None, None, None)

    def _say_waiting(self, pid, waited: float) -> None:
        from .util import describe_pid
        who = describe_pid(pid)
        if waited < 5:
            self.say(f"waiting for the control repo, held by {who}...")
        else:
            self.say(f"still waiting for the control repo ({waited:.0f} s of {LOCK_TIMEOUT_S} s), held by {who}...")

    def clear_stale_index_lock(self) -> bool:
        """A git process that died mid-command leaves `.git/index.lock`, and every later git call in the clone fails
        (it froze a worker for 25 minutes). Holding the clone's lock, no Workcard process here is using git in it, so a
        lock older than `[defaults] stale_lock_minutes` (default 2, well under a lease) that no running git process could
        own is removed. A lock our own killed git left is removed at once (_after_killed_git)."""
        lock = self.root / ".git" / "index.lock"
        try:
            age = time.time() - lock.stat().st_mtime
        except OSError:
            return False
        limit = float((getattr(self.cfg, "defaults", None) or {}).get("stale_lock_minutes", STALE_INDEX_LOCK_MIN)) * 60
        if age < limit or git_running_in(self.root, index_only=True):
            return False
        try:
            lock.unlink()
        except OSError:
            return False
        self.removed_locks = getattr(self, "removed_locks", 0) + 1
        return True

    def _fetch(self) -> None:
        """Fetch outside the lock (a slow network must not hold up the clone). Git locks each ref it updates, so
        this is safe beside a reset, and a transaction that used a slightly old view is rejected at push. Threads
        arriving during a fetch wait for it and use its result."""
        if self._fetching.acquire(blocking=False):
            try:
                with slow_step(self.say, "fetching the control repo..."):
                    self._fetch_ok = self._git("fetch", "-q", "origin", check=False).returncode == 0
                self._fetched_at = time.monotonic()
            finally:
                self._fetching.release()
        else:
            with self._fetching:
                pass

    def _reset(self, strict: bool = False) -> None:
        """Make the clone match origin (call _fetch first). Each git call costs a process start (slow on Windows),
        so the hard reset only happens when origin moved or a transaction may have left changes.

        `strict` (a transaction, which is about to commit everything in the clone): also when files lie in it that no
        transaction wrote. 2026-12-13: with origin unmoved those were left where they were, and the transaction's
        `git add -A` pushed them under its own message: a half-saved team.toml reached every machine in a commit
        named "heartbeat", and so did a file dropped into approved/. They now go the way of every hand edit: an edit
        to a tracked file is kept as a commit of its own and replayed (left out, and named by `work doctor`, when
        team.toml would not parse); a file git does not know is removed."""
        revs = self._git("rev-parse", "-q", "HEAD", f"origin/{self.branch}", check=False)
        heads = revs.stdout.split()
        if revs.returncode != 0 or len(heads) != 2:
            return                                   # remote branch not created yet
        if heads[0] == heads[1] and not self._dirty_marker.exists() and not (
                strict and self._git("status", "--porcelain", check=False).stdout.strip()):
            self._stamp_refreshed()
            return
        hand = self._hand_commits(own_edits=self._dirty_marker.exists())
        self._git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}", check=False)
        self._git("reset", "-q", "--hard", f"origin/{self.branch}")
        self._git("clean", "-qfd")
        self._dirty_marker.unlink(missing_ok=True)
        if hand:
            self._replay(hand)
        self._stamp_refreshed()

    # -- reads that never wait for the worker (issue #71) ---------------------------------------
    @property
    def _refreshed_file(self) -> Path:
        return self.root / ".git" / "fm-refreshed"

    def _stamp_refreshed(self) -> None:
        """The clone matches origin as of a fetch that worked: its mtime is what read-only commands judge by."""
        if not self._fetch_ok:
            return
        try:
            self._refreshed_file.touch()
        except OSError:
            pass

    def refreshed_age(self) -> float | None:
        """Seconds since anything on this machine last brought the clone up to date with origin; None if unknown."""
        try:
            return max(0.0, time.time() - self._refreshed_file.stat().st_mtime)
        except OSError:
            return None

    def read_refresh(self, fresh_s: float = READ_FRESH_S) -> float | None:
        """A read-only command's refresh; returns the age in seconds of the data it leaves in the clone (None: unknown).
        It never waits for the clone's lock and never runs git while anything else holds it: the clone is read as it is
        when it was refreshed less than `fresh_s` ago (the worker's tick does that every poll), else refreshed only if
        the lock is free at once, else read as it is, with `read_note` (said, or printed to stderr) giving its age.
        A git command of ours that is killed for its timeout has its index.lock removed (we hold the lock)."""
        if type(self).refresh is not ControlRepo.refresh:   # a stand-in (the tests' local control) refreshes its own way
            self.refresh()
            return 0.0
        self.read_note = None
        self.ensure()
        age = self.refreshed_age()
        if age is not None and age < fresh_s:
            return age
        try:
            lock = file_lock(self.lock_file, timeout=0, notice_after=float("inf"))
            lock.__enter__()
        except LockBusy as e:
            self._stale_read(age, f"the clone is in use by {e.who}")
            return age
        self._local.holding = getattr(self._local, "holding", 0) + 1
        try:
            self.clear_stale_index_lock()
            self._fetch()
            self._reset()
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError, RuntimeError) as e:
            self._stale_read(age, f"refreshing it failed: {type(e).__name__}: {str(e)[:200]}")
            return age
        finally:
            self._local.holding -= 1
            lock.__exit__(None, None, None)
        if not self._fetch_ok:
            self._stale_read(age, "the fetch from origin failed")
            return age
        return 0.0

    def _stale_read(self, age: float | None, why: str) -> None:
        when = "never refreshed on this machine" if age is None else (
            f"from {age:.0f} s ago" if age < 120 else f"from {age / 60:.0f} min ago")
        self.read_note = f"control data {when} ({why}); not refreshed"
        if self.say:
            self.say(self.read_note)
        else:
            import sys
            print(f"foreman: {self.read_note}", file=sys.stderr)

    # -- hand edits ---------------------------------------------------------------------------
    # 2026-11-09: the director committed a team.toml change in the worker's clone, the push was rejected (a heartbeat had
    # moved origin) and the next transaction's hard reset threw the commit away without a word. Every edit made in this
    # clone by anything other than a transaction (its commits say "[<host>] ...") is now kept: saved under
    # refs/foreman/rescued/, replayed on top of origin and pushed with the next transaction. One that no longer applies
    # stays saved and `work doctor` names it.
    def _hand_commits(self, own_edits: bool) -> list[str]:
        """Commits (oldest first) in this clone that origin lacks and no transaction made. Edits to tracked files that
        are not committed are committed first, unless a transaction may have made them (`own_edits`: the dirty marker
        is set). Untracked files (editor droppings such as .swp or .bak) are never kept. One `git status` answers both
        questions in the common case; the log only runs when the clone is ahead of origin."""
        st = self._git("status", "--porcelain", "-b", "--untracked-files=no", check=False)
        lines = st.stdout.splitlines()
        ahead = bool(lines) and "[ahead" in lines[0]
        if not own_edits and any(line.strip() for line in lines[1:]):
            self._git("commit", "-q", "-a", "-m", "hand edit kept by Workcard (uncommitted in the control clone)",
                      check=False)
            ahead = True
        if not ahead:
            return []
        log = self._git("log", "--reverse", "--format=%H%x09%s", f"origin/{self.branch}..HEAD", check=False)
        if log.returncode != 0:
            return []
        mine = f"[{self.cfg.host}] "
        hand = [line.split("\t", 1)[0] for line in log.stdout.splitlines()
                if line.strip() and not line.split("\t", 1)[-1].startswith(mine)]
        if hand:
            self._git("update-ref", f"refs/foreman/rescued/{hand[-1][:12]}", "HEAD", check=False)
        return hand

    def _replay(self, hand: list[str]) -> None:
        """Put hand commits back on top of origin. One that conflicts, or that would leave team.toml unreadable (a
        half-finished save), is recorded and left out."""
        import tomllib
        for sha in hand:
            why = ""
            if self._git("cherry-pick", "--allow-empty", "--keep-redundant-commits", sha, check=False).returncode == 0:
                team = self.root / "team.toml"
                try:
                    if team.exists():
                        tomllib.loads(team.read_text(encoding="utf-8"))
                    self.replayed = getattr(self, "replayed", 0) + 1
                    continue
                except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
                    why = f"team.toml would not parse: {e}"
                    self._git("reset", "-q", "--hard", "HEAD~1", check=False)
            else:
                why = "conflicts with origin"
                if self._git("cherry-pick", "--abort", check=False).returncode != 0:
                    self._git("reset", "-q", "--hard", f"origin/{self.branch}", check=False)   # never stay mid-pick
            subject = self._git("log", "-1", "--format=%s", sha, check=False).stdout.strip()
            failed = read_json(self._rescue_file, []) or []
            if not any(f.get("sha") == sha for f in failed):
                failed.append({"sha": sha, "subject": subject, "why": why, "at": iso()})
                write_json(self._rescue_file, failed)

    @property
    def _rescue_file(self) -> Path:
        return self.root / ".git" / "fm-rescued.json"

    def unreplayed_edits(self) -> list[dict]:
        """Hand edits kept under refs/foreman/rescued/ that conflicted with origin: [{sha, subject, at}]."""
        return read_json(self._rescue_file, []) or []

    def file_on_origin(self, relpath: str) -> str | None:
        """The file as origin has it now (fetches first), to prove a write landed."""
        self._git("fetch", "-q", "origin", check=False)
        out = self._git("show", f"origin/{self.branch}:{relpath}", check=False)
        return out.stdout if out.returncode == 0 else None

    def refresh(self) -> None:
        if self.reads_only:
            self.read_refresh()
            return
        self.ensure()
        self._fetch()
        with self._locked():
            self._reset()

    def transact(self, mutate, message: str, attempts: int = 12):
        """Run mutate(root) against the latest state and push. Returns mutate's result.
        If mutate returns False, nothing is pushed."""
        self._local.writing = getattr(self._local, "writing", 0) + 1     # locks as always, read-only process or not
        try:
            return self._transact(mutate, message, attempts)
        finally:
            self._local.writing -= 1

    def _transact(self, mutate, message: str, attempts: int):
        self.ensure()
        for attempt in range(attempts):
            fresh = (attempt == 0 and self.fetch_reuse_s > 0 and self._fetched_at is not None
                     and time.monotonic() - self._fetched_at < self.fetch_reuse_s)
            if not fresh:                            # a retry after a rejected push always fetches
                self._fetch()
            with self._locked():
                self._reset(strict=True)             # nothing in the clone but origin's state and kept hand edits
                self._dirty_marker.touch()
                result = mutate(self.root)
                if result is False:
                    return False                     # marker stays: mutate may have written files
                if self._git("status", "--porcelain", check=False).stdout.strip() == "":
                    self._dirty_marker.unlink(missing_ok=True)
                    return result
                self._git("add", "-A")
                self._git("commit", "-q", "-m", f"[{self.cfg.host}] {message}")
                with slow_step(self.say, "pushing to the control repo..."):
                    pushed = self._git("push", "-q", "origin", f"HEAD:{self.branch}", check=False).returncode == 0
                if pushed:
                    self._dirty_marker.unlink(missing_ok=True)
                    return result
            time.sleep(random.uniform(0.2, 1.0) * (attempt + 1))
        raise RuntimeError(f"control repo push kept failing: {message}")

    # -- leases -------------------------------------------------------------------------------
    def _claim_file(self, root: Path, key: str) -> Path:
        return root / "claims" / f"{key_path(key)}.json"

    def claim(self, key: str, run_id: str, vendor: str, scope: list[str] | None = None,
              exclusive: list[str] | None = None, parallel_safe: bool = True, kind: str = "agent",
              groups: list[str] | None = None, shared_groups: tuple = (), corrects: str | None = None,
              code_repo: str | None = None, fixes: str | None = None, integrates: list[str] | None = None,
              reserves: dict | None = None, budgets: dict | None = None, builds_on: list[str] | None = None,
              wip_exempt: bool = False, serves: list[str] | None = None) -> int:
        """Claim a task and start a new generation. Returns the generation (> 0), or 0 when refused,
        with `last_refusal` saying why. Only a task that is ready (or never started) can be claimed.
        In the same transaction it checks people's locks, other tasks' holds and running scopes in
        the same code repo, and coordination groups across all repos (a parked task reserves less: state.live_holds). A correction (`corrects`, an
        accepted task) may work on that task's paths and groups; it supersedes the task only when
        the correction itself is accepted, so a failed correction leaves nothing stuck. `builds_on`: accepted
        dependencies whose commit this run starts from (state.accepted_pin); like the task a correction fixes, they do
        not hold their paths and groups against the card that is built on top of them. `wip_exempt` (P0, hotfix) and
        `serves` (open jobs that wait for this card): what may start at `[flow] max_open_jobs` (flow.refusal)."""
        repo = code_repo or key.rpartition("#")[0]
        scope, exclusive, groups = list(scope or []), list(exclusive or []), list(groups or [])
        self.last_refusal = ""

        def refuse(why):
            self.last_refusal = why
            return False

        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            if cur and cur["run_id"] != run_id and not lease_expired(cur):
                return refuse("already claimed")             # held by another run (any host, any process)
            rec = state.read(root, key)
            abandoned = rec["state"] == "claimed" and (cur is None or lease_expired(cur))   # its lease ran out
            if rec["state"] not in state.CLAIMABLE and not abandoned:
                return refuse(f"task is {rec['state']}")
            target = state.read(root, corrects) if corrects else None
            if target is not None and target["state"] != "accepted":
                return refuse(f"{corrects} is {target['state'] or 'not started'}; only an accepted task can be corrected")
            others = state.all_tasks(root)
            lineage = state.ancestry(others, [corrects, fixes, *(integrates or []), *(builds_on or [])]) | {key}
            short = budget_shortfall(others, key, lineage, reserves or {}, budgets or {})
            if short:
                return refuse(short)
            up = corrects or fixes or ((integrates or [None])[0] if len(integrates or []) == 1 else None)
            wip = flow.refusal(self.cfg, others, key, up, kind, wip_exempt, serves)
            if wip:                                  # decided here, so machines claiming at once cannot pass it together
                return refuse(wip)
            if corrects and any(o.get("corrects") == corrects and o["key"] != key and o.get("state") in state.HOLDING
                                for o in others):
                return refuse(f"another correction of {corrects} is already in progress")
            # What this task may write. Agents write within their scope; jobs (builds, playtests,
            # renders) only read the project and write artifacts, unless they declare paths as
            # exclusive (e.g. a lightmap bake declares its scene).
            mine = scope + exclusive if kind == "agent" else exclusive
            for lock in self._active_locks(root):
                if lock.get("repo") == repo and scopes_overlap(mine, [lock["pattern"]]):
                    return refuse(f"locked by {lock['owner']}: {lock['pattern']}")
            exclusive_groups = [g for g in groups if g not in shared_groups]
            for other in others:
                # a card never waits on the paths of the card it fixes (2026-11-08: #705 fixed #684, which held the kit's
                # texture folder while its merge waited for #705, so neither could move)
                # 2026-11-08: ...and never on its lineage: a merge fix integrates a correction that fixes a card, and
                # both still hold until the merge fix lands, so a direct-parent exemption left it waiting on itself
                if other["key"] in lineage or other.get("state") not in state.HOLDING:
                    continue
                # 2026-11-26: a parked card reserves less (state.live_holds): a blocked one nothing, one that waits for a
                # person its exclusive paths only. #1695 was handed to the owner and still froze `content-generator`.
                held = studio.live_holds(self.cfg, other)
                busy = sorted(set(exclusive_groups) & set(held.get("groups", [])))     # groups are team-wide
                if busy:
                    return refuse(f"group {', '.join(busy)} is held by {other['key']} ({other['state']})")
                if state.code_repo(other) != repo:
                    continue
                if exclusive and scopes_overlap(exclusive, held.get("exclusive", [])) or \
                        held.get("exclusive") and scopes_overlap(mine, held["exclusive"]):
                    return refuse(f"exclusive paths held by {other['key']} ({other['state']})")
            for other in self._active_claims(root):
                if other["key"] in lineage or other.get("repo") != repo or other.get("vendor") == "requeue":
                    continue
                theirs_excl, theirs_scope = other.get("exclusive", []), other.get("scope", [])
                if exclusive and scopes_overlap(exclusive, theirs_scope + theirs_excl):
                    return refuse(f"exclusive paths overlap {other['key']}")
                if kind == "agent" and other.get("kind", "agent") == "agent" and (
                        not parallel_safe or not other.get("parallel_safe", True) or scopes_overlap(scope, theirs_scope)):
                    return refuse(f"scope overlaps {other['key']} running on {other['worker']}")
            generation = int(rec["generation"]) + 1
            write_json(p, {"key": key, "repo": repo, "worker": self.cfg.host, "home": home_id(self.cfg.home),
                           "run_id": run_id, "vendor": vendor,
                           "generation": generation, "kind": kind, "scope": scope, "exclusive": exclusive,
                           "groups": groups, "parallel_safe": parallel_safe, "claimed_at": iso(),
                           "expires_at": self._expiry(), "previous": cur["run_id"] if cur else None})
            rec.pop("blocked_reason", None)
            rec.update(state="claimed", generation=generation, run_id=run_id, worker=self.cfg.host, kind=kind,
                       code_repo=repo, corrects=corrects, fixes=fixes, integrates=list(integrates or []),
                       reserves={k: float(v) for k, v in (reserves or {}).items()},
                       holds={"exclusive": sorted(set(exclusive)), "groups": sorted(set(groups))})
            state.write(root, rec, f"claimed generation {generation} by {self.cfg.host}")
            return generation
        return int(self.transact(mutate, f"claim {key}") or 0)

    def record_base(self, key: str, run_id: str, generation: int, base_sha: str, card_digest: str | None = None) -> bool:
        """Record the exact base commit right after the claim (only while this run is current), and which version of
        the card text it runs: `card_digests` lists each approved text a run was started on, in order (v1, v2, ...)."""
        def mutate(root):
            cur = read_json(self._claim_file(root, key))
            rec = state.read(root, key)
            if not cur or cur["run_id"] != run_id or rec["generation"] != generation:
                return False
            rec["base"] = base_sha
            if card_digest:
                seen = list(rec.get("card_digests") or [])
                if card_digest not in seen:
                    seen.append(card_digest)
                rec["card_digests"] = seen[-20:]
            state.write(root, rec)
            return True
        return bool(self.transact(mutate, f"base {key} g{generation}"))

    def owns(self, key: str, run_id: str, generation: int | None = None) -> bool:
        """Fresh check that this run still holds the lease (and generation) before any GitHub write."""
        self.refresh()
        with self._locked():
            cur = read_json(self._claim_file(self.root, key))
        return bool(cur) and cur["run_id"] == run_id and (generation is None or cur.get("generation") == generation)

    def mark_published(self, key: str, generation: int, pr: str | None) -> None:
        """Record this generation's PR and drop the publish claim. A PR of an earlier generation that this
        one replaces is queued for closing (`prs_to_close`), so retries and rebuilds leave no stale PRs."""
        def mutate(root):
            rec = state.read(root, key)
            if rec["generation"] != generation:
                return False
            old = rec.get("pr")
            if old and pr and old != pr and old not in (rec.get("prs_to_close") or []):
                rec["prs_to_close"] = (rec.get("prs_to_close") or []) + [old]
            rec.update(published=True, pr=pr, pr_closed=False)
            rec.pop("pr_superseded", None)
            rec.pop("publishing", None)
            state.write(root, rec)
        self.transact(mutate, f"published {key}")

    def claim_publish(self, key: str, generation: int, ttl_s: float = PUBLISH_CLAIM_S) -> bool:
        """Take the right to open this generation's PR. Exactly one machine wins: the verifying worker gets
        it in its submit transaction; a reconciler elsewhere only once that claim has expired (its worker
        died or GitHub failed), so two machines never open two PRs for the same head."""
        def mutate(root):
            rec = state.read(root, key)
            if rec["state"] != "verified" or rec["generation"] != generation or rec.get("published") is not False:
                return False
            if publish_claim_held(rec, by_other_than=self.cfg.host):
                return False
            rec["publishing"] = publish_claim(self.cfg.host, generation, ttl_s)
            state.write(root, rec)
            return True
        return bool(self.transact(mutate, f"publishing {key} g{generation}"))

    def mark_pr_superseded(self, key: str, url: str, by: str | None) -> bool:
        """Take the right to close (`by`: the PR that replaces it) or reopen (None) a card's PR under `[flow]
        one_pr_per_job`. True on the one machine that made the change."""
        def mutate(root):
            rec = state.read(root, key)
            if rec.get("pr") != url or bool(rec.get("pr_superseded")) == bool(by):
                return False
            if by:
                rec["pr_superseded"] = by
            else:
                rec.pop("pr_superseded", None)
            state.write(root, rec, f"PR {url} replaced by {by}" if by else f"PR {url} stands for its job")
            return True
        return bool(self.transact(mutate, f"one PR per job {key}"))

    def mark_pr_closed(self, key: str, url: str) -> None:
        """A PR Workcard closed (cancelled, superseded, or replaced by a newer generation's PR)."""
        def mutate(root):
            rec = state.read(root, key)
            pending = [u for u in rec.get("prs_to_close") or [] if u != url]
            changed = pending != (rec.get("prs_to_close") or [])
            if pending:
                rec["prs_to_close"] = pending
            else:
                rec.pop("prs_to_close", None)
            if rec.get("pr") == url and rec["state"] in PR_CLOSING_STATES and not rec.get("pr_closed"):
                rec["pr_closed"] = True
                changed = True
            if not changed:
                return False
            state.write(root, rec, f"closed PR {url}")
        self.transact(mutate, f"pr closed {key}")

    def submit(self, key: str, run_id: str, generation: int, run_dir: Path | None, new_state: str,
               fields: dict | None = None, spend: tuple | None = None, extra: dict | None = None) -> bool:
        """Record a run's outcome. Authoritative only if this run still holds the claim for this
        generation; then the task state changes and the lease is released in the same push.
        Otherwise the run is kept under runs/<key>/<run_id>/ marked stale, and nothing changes."""
        outcome = {}

        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            rec = state.read(root, key)
            if run_dir:
                self._copy_run(root, key, run_id, run_dir)
            self._add_spend(root, spend)
            current = bool(cur) and cur["run_id"] == run_id and cur.get("generation") == generation \
                and rec["generation"] == generation
            expired = current and lease_expired(cur)
            if not current or expired:
                write_json(root / "runs" / key_path(key) / run_id / "stale.json",
                           {"generation": generation, "current_generation": rec["generation"],
                            "current_state": rec["state"], "at": iso(),
                            "reason": "lease expired before submission" if expired else "lease no longer held"})
                outcome["authoritative"] = False
                return "stale"
            for rel, data in (extra or {}).items():
                write_json(root / rel, data)
            changes = dict(fields or {})
            failure = changes.pop("failure", None)         # history: every failure is kept, none overwritten
            flaky = changes.get("flaky")                   # stays on the task record (work why) and counts in the ledger
            if flaky:
                record_flakes(root, changes.get("code_repo") or key.rpartition("#")[0], flaky, key, generation)
            changes.setdefault("tooling", None)
            changes.setdefault("base_red", None)
            if changes["tooling"]:                         # this attempt does not count toward max_attempts
                changes["tooling"] = {**changes["tooling"], "at": changes["tooling"].get("at") or iso()}   # the retry wait starts here
                rec["tooling_generations"] = sorted(set(rec.get("tooling_generations") or []) | {generation})
                if (changes["tooling"] or {}).get("kind") != "preflight":   # a red base waits for the base, not a person
                    rec["tooling_streak"] = int(rec.get("tooling_streak") or 0) + 1   # ... but a run of them stops
            else:
                rec["tooling_streak"] = 0
            rec.update(state=new_state, run_id=run_id, **changes)
            if failure:
                rec["failures"] = (rec.get("failures") or [])[-19:] + [failure]
            if state.track_repeat(rec, new_state, failure if not changes.get("tooling") else None, generation):
                # stopped for a repeated block: the director's desk shows it as an escalation (like a lead's), and
                # neither a mandate nor a lead retries it (state.repeat_stop)
                rb = rec["repeat_block"]
                rec["triage"] = (rec.get("triage") or [])[-9:] + [{
                    "action": "escalate", "by": "foreman", "generation": generation, "at": iso(),
                    "note": f"blocked {rb['count']} times in a row for the same cause on the same card text: "
                            f"{rb['cause']}. Fix the card (or its scope) and approve the edit, or work retry."}]
            state.write(root, rec, f"generation {generation} submitted: {new_state}")
            p.unlink()
            outcome["authoritative"] = True
            return "ok"
        self.transact(mutate, f"submit {key} g{generation}")
        return bool(outcome.get("authoritative"))

    def accept(self, key: str, sha: str, by: str, overrode: list | None = None,
               out: dict | None = None) -> tuple[bool, str]:
        """Accept exactly the verified commit (full SHA, or a prefix of at least 7 characters of it). If the task is a
        correction, the task it corrects becomes superseded in the same transaction and its holds move to this one.
        A task someone already accepted (a team lead, between your refresh and this transaction) is not an error:
        the answer says who and when, nothing is written, and `out["already"]` is set so the caller does nothing else."""
        result = {"msg": ""}
        out = {} if out is None else out

        def mutate(root):
            rec = state.read(root, key)
            verified = (rec.get("verified") or {}).get("sha")
            sha_ = state.resolve_sha(verified, sha)
            already = state.already_accepted(rec, sha)
            if already:                              # the same sha: success; another sha: refused
                result["msg"] = already[1]
                out["already"] = already[0]
                return False
            if rec["state"] != "verified":
                result["msg"] = f"{key} is {rec['state'] or 'not started'}, not verified"
                return False
            if not verified or sha_ != verified:
                result["msg"] = (f"refused: {key} was verified at {verified}; give that exact full SHA (or a prefix of "
                                 f"at least 7 characters of it), not {sha}")
                return False
            followups = [{k: r.get(k) for k in ("role", "by", "followup")} for r in state.current_followups(rec)]
            rec.update(state="accepted", accepted={"sha": verified, "by": by, "at": iso(),
                                                   **({"overrode_defects": overrode} if overrode else {}),
                                                   **({"followups": followups} if followups else {})})
            target = state.read(root, rec["corrects"]) if rec.get("corrects") else None
            if target is not None and target["state"] == "accepted":
                th, mine = target.get("holds") or {}, rec.get("holds") or {}
                rec["holds"] = {k: sorted(set(mine.get(k, [])) | set(th.get(k, []))) for k in ("exclusive", "groups")}
                target.update(state="superseded", superseded_by=key)
                state.write(root, target, f"superseded by {key}")
            state.write(root, rec, f"accepted {verified[:12]} by {by}")
            result["msg"] = f"accepted {key} at {verified}"
        ok = self.transact(mutate, f"accept {key}") is not False
        return ok or bool(out.get("already")), result["msg"]

    def set_task_state(self, key: str, new_state: str, expect: tuple | None = None, **fields) -> bool:
        """Administrative state change (cancel, merged, done, ready). With `expect`, only from those states."""
        def mutate(root):
            rec = state.read(root, key)
            if expect is not None and rec["state"] not in expect:
                return False
            rec.update(state=new_state, **fields)
            state.write(root, rec, f"set {new_state}")
            if new_state in ("cancelled",):
                self._claim_file(root, key).unlink(missing_ok=True)
            return True
        return bool(self.transact(mutate, f"{new_state} {key}"))

    def cancel(self, key: str, reason: str = "") -> tuple[bool, str]:
        """Cancel a task that has not delivered: not started, ready, claimed, verified or blocked, or accepted but
        unmergeable (the merge queue recorded a failure: e.g. a later commit already superseded it). Its holds are
        released and it never satisfies a dependency."""
        out = {"state": None}

        def mutate(root):
            rec = state.read(root, key)
            out["state"] = rec["state"]
            if rec["state"] not in state.cancellable(rec):
                return False
            rec.update(state="cancelled", reason=reason, cancelled={"at": iso(), "reason": reason, "was": rec["state"]})
            state.write(root, rec, "cancelled")
            self._claim_file(root, key).unlink(missing_ok=True)
            return True
        ok = bool(self.transact(mutate, f"cancelled {key}"))
        if ok:
            return True, "cancelled (it never satisfies a dependency; its holds are released)"
        why = ("an accepted task can be cancelled only once the merge queue failed to merge it" if out["state"] == "accepted"
               else "delivered work cannot be cancelled")
        return False, f"not cancelled: {key} is {out['state']} ({why})"

    def land(self, key: str, merged: dict) -> tuple[bool, str]:
        """Mark a task merged because a reviewed pull request landed its work on the base branch (`work land`): from any
        state that has not delivered (a card held for an external session never ran here). It then satisfies its
        dependents like any merged task, and a worker still holding it loses the claim (its result is kept as stale)."""
        out = {"state": None}

        def mutate(root):
            rec = state.read(root, key)
            out["state"] = rec["state"]
            if rec["state"] not in state.LANDABLE:
                return False
            rec.update(state="merged", merged=merged, merge_failure=None, landed_by_pr=merged.get("pr"))
            state.write(root, rec, f"landed by {merged.get('pr')}")
            self._claim_file(root, key).unlink(missing_ok=True)
            return True
        if self.transact(mutate, f"landed {key}"):
            return True, "merged"
        return False, f"not landed: {key} is {out['state']} (only work that has not delivered yet can be landed by a PR)"

    def task(self, key: str) -> dict:
        with self._locked():
            return state.read(self.root, key)

    def task_run(self, key: str) -> tuple[dict, dict | None, dict, dict]:
        """Read the task and its current generation's evidence from one local snapshot."""
        with self._locked():
            task = state.read(self.root, key)
            claim = read_json(self._claim_file(self.root, key))
            if claim:
                claim["expired"] = lease_expired(claim)
            if not task.get("run_id"):
                return task, claim, {}, {}
            run_dir = self.root / "runs" / key_path(key) / task["run_id"]
            if (run_dir / "stale.json").exists():
                return task, claim, {}, {}
            return (task, claim, read_json(run_dir / "result.json") or {},
                    read_json(run_dir / "evidence.json") or {})

    def tasks(self) -> list[dict]:
        with self._locked():
            return state.all_tasks(self.root)

    # -- milestone mandates (standing approvals; see mandate.py) --------------------------------
    def mandates(self) -> list[dict]:
        with self._locked():
            return [m for f in sorted((self.root / "mandates").glob("*.json")) if (m := read_json(f))]

    def set_mandate(self, mandate: dict) -> None:
        from . import mandate as mandate_mod
        self.transact(lambda root: write_json(root / mandate_mod.rel(mandate["milestone"]), mandate),
                      f"mandate {mandate['milestone']}")

    def revoke_mandate(self, name: str, by: str) -> bool:
        from . import mandate as mandate_mod

        def mutate(root):
            path = root / mandate_mod.rel(name)
            m = read_json(path)
            if not m or m.get("revoked"):
                return False
            m.update(revoked=True, revoked_by=by, revoked_at=iso())
            write_json(path, m)
        return self.transact(mutate, f"revoke mandate {name}") is not False

    def add_review(self, key: str, sha: str, by: str, role: str, verdict: str, note: str = "",
                   followup=None, extra: dict | None = None, followup_notes: list | None = None) -> tuple[bool, str]:
        """Record a specialist review of one exact verified commit. Reviews of another commit are refused. A
        `pass-with-followup` verdict counts as a pass and must name its follow-up card (`followup`), which the record
        keeps so the audit trail shows the override. `extra` adds fields to the record (a dispatched review run by
        the vendor that built the commit: same_vendor, built_by). `followup_notes` are a pass's own notes (not the
        person's `followup` card): kept on the review and collected when the card is accepted (collect_followups)."""
        out = {"msg": ""}
        notes = state.clean_followup_notes(followup_notes) if verdict == "pass" else []
        followup, err = state.check_verdict(verdict, followup)
        if err:
            return False, f"refused: {err}"

        def mutate(root):
            rec = state.read(root, key)
            verified = (rec.get("verified") or {}).get("sha")
            if rec["state"] != "verified" or state.resolve_sha(verified, sha) != verified:
                out["msg"] = (f"refused: {key} is {rec['state'] or 'not started'}, verified at {verified}; "
                              f"a review applies to that exact commit, not {sha}")
                return False
            on_github = (extra or {}).get("github_review")
            if on_github and any(r.get("github_review") == on_github for r in rec.get("reviews") or []):
                out["msg"] = f"review {on_github} of {key} is already recorded"     # by another machine's pass
                return False
            review = {"role": role, "verdict": verdict, "by": by, "sha": verified, "note": note[:8000], "at": iso(),
                      **(extra or {}), **({"followup": followup} if followup else {}),
                      **({"followup_notes": notes} if notes else {})}
            rec["reviews"] = (rec.get("reviews") or []) + [review]
            state.write(root, rec, f"review {role}: {state.verdict_text(review)}")
            out["msg"] = f"recorded {role} review ({state.verdict_text(review)}) of {key} at {sha[:12]}"
        ok = self.transact(mutate, f"review {key}") is not False
        return ok, out["msg"]

    def take_review(self, key: str, sha: str, role: str, attempts: int, backoff_s: float, boot: str | None = None) -> bool:
        """Claim one dispatch of a missing required review of `sha` (compare-and-swap, so one machine runs it).
        False once `attempts` counted dispatches were made for this commit, while a dispatch is still open (running
        somewhere: settle_review closes one whose worker went away), or the last ended less than `backoff_s` ago.
        The record keeps who runs it and which worker start (`boot`), so a restart can tell its own killed review."""
        def mutate(root):
            rec = state.read(root, key)
            if rec["state"] != "verified" or (rec.get("verified") or {}).get("sha") != sha:
                return False
            d = (rec.get("review_dispatch") or {}).get(role) or {}
            if d.get("sha") != sha:
                d = {"sha": sha, "attempts": 0}
            if d["attempts"] >= attempts or d.get("open"):
                return False
            if d.get("at") and (now() - parse_iso(d["at"])).total_seconds() < backoff_s:
                return False
            d.update(attempts=d["attempts"] + 1, at=iso(), started=iso(), by=self.cfg.host, home=str(self.cfg.home), boot=boot,
                     open=True)
            d.pop("stopped", None)
            rec["review_dispatch"] = {**(rec.get("review_dispatch") or {}), role: d}
            state.write(root, rec, f"dispatch {role} review")
            return True
        return bool(self.transact(mutate, f"review dispatch {key}"))

    def review_ended(self, key: str, sha: str, role: str, why: str, counted: bool = True, detail: str = "",
                     only_if=None) -> dict | None:
        """The dispatched review of `role` ended without a verdict (`why`: state.REVIEW_ENDINGS), or with one (`recorded`).
        Closes the open dispatch and appends it to its history. An ending that does not count (a stop, a restart, a
        machine that could not run it) gives the attempt back and clears the wait, so the next pass sends it again;
        a counted one starts the retry wait now. `only_if(d)` may refuse (another worker's record). Returns the record
        after the change, or None when there was no open dispatch of this commit (nothing was changed)."""
        out = {}

        def mutate(root):
            rec = state.read(root, key)
            d = dict((rec.get("review_dispatch") or {}).get(role) or {})
            if rec["state"] != "verified" or d.get("sha") != sha or not d.get("open") or (only_if and not only_if(d)):
                return False
            counted_ = counted and why not in state.REVIEW_UNCOUNTED
            d["open"] = False
            if why != "recorded":                                        # a verdict is no ending to remember: the attempt worked
                d["history"] = (d.get("history") or [])[-9:] + [
                    {"n": d.get("attempts"), "at": d.get("started") or d.get("at"), "ended": iso(), "by": d.get("by"),
                     "ran_on": self.cfg.host, "why": why, "counted": counted_, **({"detail": detail[:300]} if detail else {})}]
                if counted_:
                    d["at"] = iso()                                      # the wait before the next attempt starts here
                else:
                    d["attempts"] = max(0, int(d.get("attempts") or 0) - 1)   # given back: it was not the reviewer's fault
                    d["at"] = None
            rec["review_dispatch"] = {**(rec.get("review_dispatch") or {}), role: d}
            state.write(root, rec, f"{role} review ended: {why}")
            out.update(d)
            return True
        if self.transact(mutate, f"review ended {key}") is False or not out:
            return None
        return out

    def stop_review(self, key: str, sha: str, role: str) -> bool:
        """Mark that the attempts of `role` are used up and a person was told. True once, to the worker that marks it."""
        def mutate(root):
            rec = state.read(root, key)
            d = dict((rec.get("review_dispatch") or {}).get(role) or {})
            if d.get("sha") != sha or d.get("stopped") or d.get("open"):
                return False
            d["stopped"] = {"at": iso(), "by": self.cfg.host}
            rec["review_dispatch"] = {**(rec.get("review_dispatch") or {}), role: d}
            state.write(root, rec, f"{role} review: attempts used up")
            return True
        return bool(self.transact(mutate, f"review stopped {key}"))

    def review_again(self, key: str, role: str | None, by: str, why: str = "sent again by a person") -> list[str]:
        """A person sends a review again (`work review-again`): the roles with no verdict on the verified commit (or just
        `role`) start with no attempts used and no wait; a running one is left alone. Returns the roles re-armed."""
        out = []

        def mutate(root):
            rec = state.read(root, key)
            sha = (rec.get("verified") or {}).get("sha")
            if rec["state"] != "verified" or not sha:
                return False
            have = {r.get("role") for r in rec.get("reviews") or [] if r.get("sha") == sha}
            disp = dict(rec.get("review_dispatch") or {})
            for r, d in list(disp.items()):
                if (role and r != role) or r in have or not isinstance(d, dict) or d.get("sha") != sha or d.get("open"):
                    continue
                d = dict(d)
                d["history"] = (d.get("history") or [])[-9:] + [{"n": d.get("attempts"), "ended": iso(), "by": by, "why": why,
                                                                  "counted": False}]
                d.update(attempts=0, at=None)
                d.pop("stopped", None)
                disp[r] = d
                out.append(r)
            if not out:
                return False
            rec["review_dispatch"] = disp
            state.write(root, rec, f"review sent again by {by}: {', '.join(out)}")
            return True
        self.transact(mutate, f"review again {key}")
        return out

    # -- follow-up notes of passing reviews, collected on one card per parent ---------------------------------------
    FOLLOWUP_CREATE_TTL_S = 600

    @staticmethod
    def _followup_file(root: Path, scope: str) -> Path:
        import re
        return root / "followups" / (re.sub(r"[^A-Za-z0-9._-]+", "_", scope).strip("_")[:120] + ".json")

    def collect_followups(self, key: str, sha: str, scope: str, repo: str, title: str, notes: list[dict]) -> dict:
        """Hand a card's follow-up notes (state.pass_notes of its accepted commit) to the collecting card of `scope`,
        once. One transaction records them in `followups/<scope>.json` (the authority for the card's body, so two
        cards finishing at once cannot overwrite each other's notes: the body is rendered from this file) and marks the
        source record, so a retry or a second worker adds nothing. Returns {"added", "issue"}."""
        out = {"added": 0, "issue": None}

        def mutate(root):
            rec = state.read(root, key)
            if (rec.get("followups_collected") or {}).get("sha") == sha:
                f = read_json(self._followup_file(root, scope)) or {}
                out["issue"] = f.get("issue")
                return False
            f = read_json(self._followup_file(root, scope)) or {"scope": scope, "repo": repo, "title": title, "issue": None, "notes": []}
            have = {n["id"] for n in f["notes"]}
            for n in notes:
                nid = f"{key}@{sha[:12]}:{n['role']}:{n['i']}"
                if nid not in have:
                    f["notes"].append({"id": nid, "from": key, "sha": sha, "role": n["role"], "by": n.get("by"),
                                       "note": n["note"], "at": iso()})
                    out["added"] += 1
            out["issue"] = f.get("issue")
            write_json(self._followup_file(root, scope), f)
            rec["followups_collected"] = {"sha": sha, "at": iso(), "by": self.cfg.host, "scope": scope, "count": len(notes)}
            state.write(root, rec)
        self.transact(mutate, f"follow-up notes of {key}")
        return out

    def followups(self, scope: str) -> dict:
        with self._locked():
            return read_json(self._followup_file(self.root, scope)) or {}

    def followup_scopes(self, repo: str | None = None) -> list[str]:
        with self._locked():
            return [f["scope"] for p in sorted((self.root / "followups").glob("*.json")) if (f := read_json(p))
                    and f.get("scope") and (repo is None or f.get("repo") == repo)]

    def followup_claim(self, scope: str) -> bool:
        """True for the one worker that may now create the collecting issue of `scope` (a claim that expires after
        FOLLOWUP_CREATE_TTL_S, so a worker that died while creating it does not strand the notes)."""
        def mutate(root):
            f = read_json(self._followup_file(root, scope))
            claim = (f or {}).get("creating") or {}
            if not f or f.get("issue") or (claim and (now() - parse_iso(claim["at"])).total_seconds() <= self.FOLLOWUP_CREATE_TTL_S):
                return False
            f["creating"] = {"by": self.cfg.host, "at": iso()}
            write_json(self._followup_file(root, scope), f)
            return True
        return bool(self.transact(mutate, f"follow-up card claim {scope}"))

    def followup_issue(self, scope: str, number: int | None, projected: int | None = None) -> None:
        """Record the collecting issue's number once it exists (None: creating it failed, free the claim) and how many
        notes its body shows."""
        def mutate(root):
            f = read_json(self._followup_file(root, scope))
            if not f:
                return False
            if number:
                f["issue"] = number
                f.pop("creating", None)
            elif projected is None:
                f.pop("creating", None)
            if projected is not None:
                f["projected"] = projected
            write_json(self._followup_file(root, scope), f)
        self.transact(mutate, f"follow-up card of {scope}")

    def note_correction(self, key: str, sha: str, role: str, correction: str | None = None, why: str = "") -> None:
        """Record what became of a defect review of this commit: the correction filed, or why there is none."""
        def mutate(root):
            rec = state.read(root, key)
            found = [r for r in rec.get("reviews") or [] if r.get("sha") == sha and r.get("role") == role]
            if not found:
                return False
            if correction:
                found[-1]["correction"] = correction
                if why:                                  # filed, but waiting for a person's work approve
                    found[-1]["correction_note"] = why[:1000]
            else:
                found[-1]["no_correction"] = why[:1000]
            state.write(root, rec)
        self.transact(mutate, f"defect routing {key}")

    # -- playable-build handoffs and owner feedback ---------------------------------------------
    def handoffs(self) -> list[dict]:
        """Oldest first. (Files are named by commit, so the order comes from each record's timestamp.)"""
        with self._locked():
            found = [h for f in (self.root / "handoffs").rglob("*.json") if (h := read_json(f))]
        return sorted(found, key=lambda h: (h.get("at", ""), h.get("sha", "")))

    def write_handoff(self, h: dict) -> bool:
        """One record per exact commit; True only for the writer that created it."""
        from . import mandate as mandate_mod
        return self.write_once(f"handoffs/{mandate_mod.slug(h['milestone'])}/{h['sha']}.json", h)

    def add_feedback(self, milestone: str, entry: dict) -> None:
        from . import mandate as mandate_mod
        stamp = now().strftime("%Y%m%dT%H%M%S%f")      # sub-second, so entries sort in the order they were made
        self.transact(lambda root: write_json(root / "feedback" / mandate_mod.slug(milestone) / f"{stamp}-{entry['id']}.json", entry),
                      f"feedback {milestone}")

    def feedback(self, milestone: str | None = None) -> list[dict]:                 # oldest first (files are time-stamped)
        from . import mandate as mandate_mod
        base = self.root / "feedback"
        d = base / mandate_mod.slug(milestone) if milestone else base
        with self._locked():
            return [e for f in sorted(d.rglob("*.json")) if (e := read_json(f))]

    def rebuild_stale(self, key: str, by: str, counted: bool = False) -> bool:
        """Send a verified task (or a finished job, e.g. a build) whose upstream pins moved back to ready; a
        new generation rebuilds it on the current ones. Refuses anything else (accepted work is changed
        by a correction, not a rebuild). `counted`: a rebuild Workcard started by itself (`auto_rebuilds`, its bound)."""
        def mutate(root):
            rec = state.read(root, key)
            if rec["state"] != "verified" and not (rec["state"] == "done" and rec.get("kind") == "job"):
                return False
            stale = state.stale_inputs(rec, lambda k: state.read(root, k))
            if not stale:
                return False
            rec.update(state="ready", rebuilt_for=stale, rebuilt_by=by)
            if counted:
                rec["auto_rebuilds"] = int(rec.get("auto_rebuilds") or 0) + 1
            state.write(root, rec, f"rebuild: {', '.join(s['key'] for s in stale)} moved")
            self._claim_file(root, key).unlink(missing_ok=True)
        return self.transact(mutate, f"rebuild {key}") is not False

    def _active_claims(self, root: Path) -> list[dict]:
        out = []
        for f in (root / "claims").rglob("*.json"):
            c = read_json(f)
            if c and not lease_expired(c):
                out.append(c)
        return out

    # -- locks held by people (e.g. a scene open in your editor) ---------------------------------
    def _active_locks(self, root: Path) -> list[dict]:
        out = []
        for f in (root / "locks").glob("*.json"):
            lk = read_json(f)
            if lk and parse_iso(lk["expires_at"]) > now():
                out.append(lk)
        return out

    def lock(self, repo: str, pattern: str, owner: str, reason: str = "", ttl_s: float = 4 * 3600) -> tuple[bool, str]:
        """Lock a path or glob for a person. Fails if it crosses another person's lock or a running
        task's scope; returns (ok, message)."""
        result = {"msg": ""}

        def mutate(root):
            for lk in self._active_locks(root):
                if lk["repo"] == repo and lk["owner"] != owner and scopes_overlap([pattern], [lk["pattern"]]):
                    result["msg"] = f"already locked by {lk['owner']}: {lk['pattern']}"
                    return False
            for c in self._active_claims(root):
                if c.get("repo") == repo and scopes_overlap([pattern], c.get("scope", []) + c.get("exclusive", [])):
                    result["msg"] = f"{c['key']} is working there right now (on {c['worker']}); try again when it finishes"
                    return False
            write_json(root / "locks" / f"{lock_id(repo, pattern)}.json",
                       {"repo": repo, "pattern": pattern, "owner": owner, "reason": reason,
                        "created_at": iso(), "expires_at": iso(now() + timedelta(seconds=ttl_s))})
            result["msg"] = f"locked {pattern} until {iso(now() + timedelta(seconds=ttl_s))}"
        ok = self.transact(mutate, f"lock {repo}:{pattern}") is not False
        return ok, result["msg"]

    def unlock(self, repo: str, pattern: str | None, owner: str) -> list[str]:
        """Remove this owner's lock on pattern (or all of their locks when pattern is None)."""
        removed: list[str] = []

        def mutate(root):
            removed.clear()
            for f in (root / "locks").glob("*.json"):
                lk = read_json(f)
                if lk and lk["repo"] == repo and lk["owner"] == owner and pattern in (None, lk["pattern"]):
                    f.unlink()
                    removed.append(lk["pattern"])
            return removed or False
        self.transact(mutate, f"unlock {repo}")
        return removed

    def locks(self) -> list[dict]:
        with self._locked():
            return self._active_locks(self.root)

    def _expiry(self) -> str:
        return iso(now() + timedelta(seconds=self.cfg.lease_ttl_seconds))

    def heartbeat(self, runs: dict[str, tuple[str, Path | None]], info: dict) -> set[str]:
        """Extend our leases ({key: (run_id, run_dir)}), publish our worker record and snapshot
        running ledgers. Returns the keys whose lease is no longer ours (lost: stop that run). A cancelled task
        is lost to the run still working on it; those keys are also kept in `self.cancelled_runs`, so the worker
        can say why it stopped."""
        cancelled: set[str] = set()

        def mutate(root):
            lost = set()
            cancelled.clear()                    # transact may replay this
            for key, (run_id, run_dir) in runs.items():
                p = self._claim_file(root, key)
                cur = read_json(p)
                rec = state.read(root, key)
                if rec.get("state") == "cancelled":
                    # `work cancel` removed the claim and left our run id on the record, which read as "our own
                    # submit" below. 2026-11-24: two cancelled cards kept their agents running for two hours on
                    # another machine, and its heartbeat kept listing them as running.
                    lost.add(key)
                    cancelled.add(key)
                    continue
                if not cur and rec.get("released_run") == run_id:
                    # `work release` removed the claim and put the card back to ready; the record still names our run id,
                    # which the next test took for a submit of our own, so the run was never stopped and kept working.
                    lost.add(key)
                    continue
                if not cur and rec.get("run_id") == run_id:
                    # Our own submit removed the claim; the run is finishing (reviews, comments), not lost.
                    # 2026-11-08: a heartbeat in that window marked #638 and #645 lost, so their reviews never ran.
                    continue
                if not cur or cur["run_id"] != run_id or lease_expired(cur):
                    lost.add(key)
                    continue
                cur["expires_at"] = self._expiry()
                write_json(p, cur)
                if run_dir:
                    try:
                        self._copy_run(root, key, run_id, run_dir)
                    except OSError:              # a file busy on Windows costs this snapshot, never the lease
                        pass
            write_json(root / "workers" / f"{self.cfg.host}.json", {**info, "heartbeat": iso()})
            return lost
        self._local.renewing = True
        try:
            lost = self.transact(mutate, "heartbeat") or set()
            self.cancelled_runs = cancelled & lost
            return lost
        finally:
            self._local.renewing = False

    def take_expired(self, key: str, run_id: str, marker: str) -> bool:
        """Atomically replace an expired lease with a short-lived requeue marker. Exactly one
        worker wins, so exactly one relabels the issue; if it dies, the marker expires too."""
        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            if not cur or cur["run_id"] != run_id or not lease_expired(cur):
                return False
            write_json(p, {**cur, "worker": self.cfg.host, "run_id": marker, "vendor": "requeue",
                           "expires_at": iso(now() + timedelta(seconds=REQUEUE_MARKER_S))})
            rec = state.read(root, key)
            if rec["state"] == "claimed" and rec.get("run_id") == run_id:
                rec["state"] = "ready"                    # generation stays: the next claim gets the next one
                state.write(root, rec, f"lease of {run_id} expired; requeued")
            return True
        return bool(self.transact(mutate, f"requeue {key}"))

    def orphaned_here(self, c: dict) -> bool:
        """A run claim this worker's home took in an earlier process (the caller holds the worker lock and runs
        nothing yet). Requeue markers and claims of another host or another home on this host are not ours."""
        return bool(c) and c.get("worker") == self.cfg.host and c.get("vendor") != "requeue"             and c.get("home", home_id(self.cfg.home)) == home_id(self.cfg.home)

    def take_orphaned(self, key: str, run_id: str, marker: str) -> bool:
        """Like take_expired, for a lease left live by an earlier process of this worker (killed for an update):
        it would block its scope until expiry although nothing renews it any more."""
        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            if not cur or cur["run_id"] != run_id or not self.orphaned_here(cur):
                return False
            write_json(p, {**cur, "worker": self.cfg.host, "run_id": marker, "vendor": "requeue",
                           "expires_at": iso(now() + timedelta(seconds=REQUEUE_MARKER_S))})
            rec = state.read(root, key)
            if rec["state"] == "claimed" and rec.get("run_id") == run_id:
                rec["state"] = "ready"                    # generation stays: the next claim gets the next one
                state.write(root, rec, f"worker {self.cfg.host} restarted; requeued {run_id}")
            return True
        return bool(self.transact(mutate, f"requeue orphan {key}"))

    def drop_claim(self, key: str, run_id: str) -> None:
        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            if not cur or cur["run_id"] != run_id:
                return False
            p.unlink()
        self.transact(mutate, f"drop {key}")

    def release(self, key: str, run_id: str, run_dir: Path | None, spend: tuple | None,
                extra: dict | None = None) -> None:
        """spend = (vendor, tokens) or (vendor, tokens, usd); summed per host per day.
        extra = {relative path: json} written in the same transaction (e.g. metrics trends)."""
        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            if cur and cur["run_id"] == run_id:
                p.unlink()
            if run_dir:
                self._copy_run(root, key, run_id, run_dir)
            self._add_spend(root, spend)
            for rel, data in (extra or {}).items():
                write_json(root / rel, data)
        self.transact(mutate, f"release {key}")

    def metric_series(self) -> dict[str, list[dict]]:
        """{series: [records oldest..newest]} from metrics/<series>/<run_id>.json."""
        out = {}
        for d in sorted((self.root / "metrics").glob("*")):
            if d.is_dir():
                out[d.name] = [r for f in sorted(d.glob("*.json")) if (r := read_json(f))]
        return out

    def add_spend(self, spend: tuple | None) -> None:
        """Record spend without touching leases (e.g. a run that lost its lease still cost money)."""
        if spend:
            self.transact(lambda root: self._add_spend(root, spend), "spend")

    def _add_spend(self, root: Path, spend: tuple | None) -> None:
        if spend and (spend[1] or (len(spend) > 2 and spend[2])):
            vendor, tokens, usd = spend[0], int(spend[1] or 0), float(spend[2] if len(spend) > 2 else 0)
            sp = root / "spend" / today() / f"{self.cfg.host}.json"
            data = read_json(sp, {}) or {}
            cur_v = _spend_entry(data.get(vendor))
            data[vendor] = {"tokens": cur_v["tokens"] + tokens, "usd": round(cur_v["usd"] + usd, 4)}
            write_json(sp, data)

    # -- named leases (e.g. one merge queue per repo across all machines) ---------------------------------
    def take_lease(self, name: str, ttl_s: float) -> bool:
        def mutate(root):
            p = root / "leases" / f"{name}.json"
            cur = read_json(p)
            if cur and cur.get("host") != self.cfg.host and parse_iso(cur["expires_at"]) > now():
                return False
            write_json(p, {"host": self.cfg.host, "since": iso(), "expires_at": iso(now() + timedelta(seconds=ttl_s))})
            return True
        return bool(self.transact(mutate, f"lease {name}"))

    def renew_lease(self, name: str, ttl_s: float) -> bool:
        def mutate(root):
            p = root / "leases" / f"{name}.json"
            cur = read_json(p)
            if not cur or cur.get("host") != self.cfg.host:
                return False
            cur["expires_at"] = iso(now() + timedelta(seconds=ttl_s))
            write_json(p, cur)
            return True
        return bool(self.transact(mutate, f"renew lease {name}"))

    def drop_lease(self, name: str) -> None:
        def mutate(root):
            p = root / "leases" / f"{name}.json"
            cur = read_json(p)
            if not cur or cur.get("host") != self.cfg.host:
                return False
            p.unlink()
        self.transact(mutate, f"drop lease {name}")

    def write_once(self, relpath: str, data) -> bool:
        """Create a file only if nobody has yet (one writer wins across machines)."""
        def mutate(root):
            path = root / relpath
            if path.exists():
                return False
            write_json(path, data)
            return True
        return bool(self.transact(mutate, f"write {relpath}"))

    # -- team-wide pause (work pause --all): every worker reads it after each refresh ---------------------
    TEAM_PAUSE = "paused.json"

    def team_pause(self, by: str, reason: str = "") -> None:
        self.transact(lambda root: write_json(root / self.TEAM_PAUSE, {"by": by, "at": iso(), "reason": reason}),
                      f"team pause by {by}")

    def team_resume(self, by: str) -> bool:
        def mutate(root):
            p = root / self.TEAM_PAUSE
            if not p.exists():
                return False
            p.unlink()
            return True
        return bool(self.transact(mutate, f"team resume by {by}"))

    def team_paused(self) -> dict | None:
        """{by, at, reason} while the team is paused, from this clone's last refresh (no network)."""
        return read_json(self.root / self.TEAM_PAUSE) or None

    # -- vendor usage limits (limits.py): one account per vendor, so one record for every machine ---------------
    def record_limit(self, vendor: str, until, message: str = "") -> dict:
        """Write `limits/<vendor>.json`: {vendor, until, message, seen_at, by_host}. A live record that already names a
        later time is kept (a second session's refusal with no time in it must not shorten the wait). Returns the
        record that holds afterwards."""
        from . import limits
        out = {}

        def mutate(root):
            p = limits.path(root, vendor)
            cur = read_json(p)
            new = limits.record(vendor, until, message, self.cfg.host)
            if limits.live(cur) and limits.until_of(cur) >= limits.until_of(new):
                out.update(cur)
                return False
            write_json(p, new)
            out.update(new)
            return True
        self.transact(mutate, f"limit {vendor}")
        return out

    def clear_limit(self, vendor: str) -> bool:
        """Delete a vendor's limit record (`work limits clear`, or a worker dropping one that has passed)."""
        from . import limits

        def mutate(root):
            p = limits.path(root, vendor)
            if not p.exists():
                return False
            p.unlink()
            return True
        return bool(self.transact(mutate, f"limit cleared {vendor}"))

    def drop_passed_limits(self) -> list[str]:
        """Remove the records whose `until` has passed (they are ignored either way). Returns the vendors dropped."""
        from . import limits
        gone = []

        def mutate(root):
            gone.clear()
            for r in limits.read_all(root):
                if not limits.live(r):
                    limits.path(root, r["vendor"]).unlink(missing_ok=True)
                    gone.append(r["vendor"])
            return bool(gone)
        self.transact(mutate, "limits passed")
        return gone

    def limits(self) -> dict[str, dict]:
        """{vendor: record} for the limits that hold now, from this clone's last refresh (no network)."""
        from . import limits
        return limits.active(self.root)

    def release_unattempted(self, key: str, run_id: str, generation: int, run_dir: Path | None, spend: tuple | None,
                            rewind: bool, why: str) -> bool:
        """Give a claimed task back as if this run had not happened: the vendor refused the session (its usage limit),
        so the card was never worked on. The lease goes, the task is `ready` again, nothing is `blocked` and no failure
        is recorded. With `rewind` the generation is handed back too (the caller removed the run's worktree, so the
        next claim can use the number again); without it the generation stays used but is listed in
        `tooling_generations`, so it does not count toward `max_attempts`. False when this run no longer holds the task."""
        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            rec = state.read(root, key)
            if run_dir:
                self._copy_run(root, key, run_id, run_dir)
            self._add_spend(root, spend)
            if not cur or cur["run_id"] != run_id or rec["generation"] != generation or rec["state"] != "claimed":
                return "stale"
            p.unlink()
            rec["state"] = "ready"
            if rewind:
                rec["generation"] = generation - 1
            else:
                rec["tooling_generations"] = sorted(set(rec.get("tooling_generations") or []) | {generation})
            state.write(root, rec, f"run {run_id} given back, not counted: {why}"[:300])
            return "ok"
        return self.transact(mutate, f"give back {key}") == "ok"

    def history(self, days: int = 90) -> list[dict]:
        files = sorted((self.root / "history").glob("*.json"))[-days:]
        return [h for f in files if (h := read_json(f))]

    def force_release(self, key: str) -> None:
        """Drop a stuck lease; a task still `claimed` by that run goes back to ready in the same push."""
        def mutate(root):
            p = self._claim_file(root, key)
            cur = read_json(p)
            p.unlink(missing_ok=True)
            rec = state.read(root, key)
            if rec["state"] == "claimed" and (not cur or rec.get("run_id") == cur.get("run_id")):
                rec["state"] = "ready"
                rec["released_run"] = rec.get("run_id")      # the heartbeat must not read this as the run's own submit
                state.write(root, rec, "lease force-released")
        self.transact(mutate, f"force-release {key}")

    def _copy_run(self, root: Path, key: str, run_id: str, run_dir: Path) -> None:
        """Copy the run's files into the control repo. The run folder is inside the worktree, where the agent writes:
        only a regular file is copied, never what a link points at; a file over RUN_FILE_MAX is cut to its end (text)
        or left out (JSON); the agent's own text (checkpoint.md, notes.md) is redacted like everything that leaves.
        2026-12-13: shutil.copyfile followed links, so an agent with no network could link checkpoint.md to the gh
        login file and have the worker push it into the control repo's history on the next heartbeat."""
        dest = root / "runs" / key_path(key) / run_id
        dest.mkdir(parents=True, exist_ok=True)
        for name in RUN_FILES:
            src = Path(run_dir) / name
            try:
                if src.is_symlink() or not src.is_file():
                    continue
                size = src.stat().st_size
                if name.endswith(".md"):
                    text = src.read_bytes()[-RUN_FILE_MAX:].decode("utf-8", errors="replace")
                    # as bytes: written as text, Windows turned the file's own \r\n into \r\r\n
                    (dest / name).write_bytes(_redact_run_text(self.cfg, text).encode("utf-8"))
                elif size <= RUN_FILE_MAX:
                    shutil.copyfile(src, dest / name)
                elif name.endswith(".jsonl"):
                    data = src.read_bytes()[-RUN_FILE_MAX:]
                    (dest / name).write_bytes(data[data.find(b"\n") + 1:])      # from the first whole line
            except OSError:
                continue                            # one unreadable file must not stop the heartbeat or the submit

    # -- reads (call refresh() first for fresh data) ------------------------------------------
    def claims(self) -> list[dict]:
        with self._locked():
            return self._claims_unlocked()

    def _claims_unlocked(self) -> list[dict]:
        out = []
        for p in (self.root / "claims").rglob("*.json"):
            c = read_json(p)
            if c:
                c["expired"] = lease_expired(c)
                out.append(c)
        return out

    def lease(self, key: str) -> dict | None:
        """The lease record for key, expired or not (local clone; refresh() first)."""
        with self._locked():
            return read_json(self._claim_file(self.root, key))

    def active_claim(self, key: str) -> dict | None:
        with self._locked():
            c = read_json(self._claim_file(self.root, key))
        return c if c and not lease_expired(c) else None

    def workers(self) -> list[dict]:
        return [read_json(p) for p in sorted((self.root / "workers").glob("*.json"))]

    def start_update(self, updating: dict, allowed) -> bool:
        """Record "updating since <time> to <commit>" in this worker's record, if `allowed(worker records)` still says
        (True, why) on the latest state: two workers that both saw nobody updating cannot both go, because the second
        push is rejected and its retry reads the first one's record. Returns False, with nothing written, when not."""
        def mutate(root):
            records = [w for w in (read_json(p) for p in sorted((root / "workers").glob("*.json"))) if w]
            if not allowed(records)[0]:
                return False
            path = root / "workers" / f"{self.cfg.host}.json"
            rec = read_json(path) or {"host": self.cfg.host, "heartbeat": iso()}
            write_json(path, {**rec, "updating": dict(updating)})
            return True
        return bool(self.transact(mutate, f"updating to {str(updating.get('to'))[:7]}"))

    def _spend_files(self, pattern: str):
        for d in sorted((self.root / "spend").glob(pattern)):
            if d.is_dir():
                yield from d.glob("*.json")

    def spend(self, day: str | None = None) -> dict[str, int]:
        """Tokens per vendor for one day, summed across all machines."""
        total: dict[str, int] = {}
        for p in self._spend_files(day or today()):
            for vendor, v in (read_json(p, {}) or {}).items():
                total[vendor] = total.get(vendor, 0) + _spend_entry(v)["tokens"]
        return total

    def spend_usd_month(self, month: str | None = None) -> dict[str, float]:
        """Dollars per vendor month-to-date (YYYY-MM), summed across all machines."""
        total: dict[str, float] = {}
        for p in self._spend_files(f"{month or today()[:7]}-*"):
            for vendor, v in (read_json(p, {}) or {}).items():
                total[vendor] = round(total.get(vendor, 0.0) + _spend_entry(v)["usd"], 4)
        return total

    def spend_usd_reported(self, vendor: str) -> bool:
        """Whether any spend record, of any day and any machine, holds dollars for this vendor: the evidence that its
        runs report a cost, for a vendor that may or may not (a generic stream-json CLI). Newest day first."""
        for d in sorted((self.root / "spend").glob("*"), reverse=True):
            if d.is_dir() and any(_spend_entry((read_json(p, {}) or {}).get(vendor))["usd"] > 0 for p in d.glob("*.json")):
                return True
        return False

    def spend_tokens_month(self, month: str | None = None) -> dict[str, int]:
        """Tokens per vendor month-to-date (YYYY-MM), summed across all machines: the only measure of plan usage for a
        vendor that reports no cost (Codex on a ChatGPT plan)."""
        total: dict[str, int] = {}
        for p in self._spend_files(f"{month or today()[:7]}-*"):
            for vendor, v in (read_json(p, {}) or {}).items():
                total[vendor] = total.get(vendor, 0) + _spend_entry(v)["tokens"]
        return total

    def lead_runs(self) -> list[dict]:
        """Team leads' reviews and triages (cost per team); kept apart from task results on purpose."""
        return [r for p in (self.root / "runs").rglob("lead.json") if (r := read_json(p))]

    def results(self) -> list[dict]:
        return [r for p in (self.root / "runs").rglob("result.json") if (r := read_json(p))]

    def results_for(self, key: str) -> list[dict]:
        """One card's results: only `runs/<key>/` is read, not the whole history."""
        return [r for p in (self.root / "runs" / key_path(key)).rglob("result.json") if (r := read_json(p))]

    def lead_runs_for(self, key: str) -> list[dict]:
        return [r for p in (self.root / "runs" / key_path(key)).rglob("lead.json") if (r := read_json(p))]

    def flakes(self, repo: str | None = None) -> dict[str, dict]:
        """{repo: ledger} from flakes/<repo>.json (one repo when given). See record_flakes."""
        with self._locked():
            return read_flakes(self.root, repo)

    def add_flakes(self, repo: str, flaky: list[dict], key: str, generation: int | None = None, via: str | None = None) -> None:
        """Count flaky tests outside a run submission (the merge queue's checks on the merged result)."""
        if flaky:
            self.transact(lambda root: record_flakes(root, repo, flaky, key, generation, via), f"flakes {key}")

    def latest_checkpoint(self, key: str) -> str:
        d = self.root / "runs" / key_path(key)
        with self._locked():                   # another thread may be resetting the clone
            cps = sorted(d.glob("*/checkpoint.md"), key=lambda p: p.parent.name)  # run ids sort by time
            try:
                return cps[-1].read_text(encoding="utf-8") if cps else ""
            except OSError:
                return ""


class ControlBusy(TimeoutError):
    """The control repo's clone stayed locked past the timeout. Nothing was read or written."""

    def __init__(self, busy: LockBusy, timeout: float):
        self.who = busy.who
        super().__init__(f"the control repo stayed busy for {timeout:.0f} s, held by {busy.who}; nothing was changed. "
                         "Try again in a minute (a worker holds it only while it writes its state).")


# -- flake ledger -----------------------------------------------------------------------------------------------
# flakes/<owner>__<repo>.json: {"repo", "tests": {test id: {count, first_seen, last_seen, cards: [...], checks: [...]}}}.
# A test is a flake when a check failed naming it and passed on the rerun (verify.with_rerun). The director reads the
# top of it in `work status` and `work doctor` and files a fix card; a test that keeps flaking costs every run a rerun.
FLAKE_CARDS_KEPT = 20


def flakes_path(root: Path, repo: str) -> Path:
    return Path(root) / "flakes" / f"{repo.replace('/', '__')}.json"


def record_flakes(root: Path, repo: str, flaky: list[dict], key: str, generation: int | None = None,
                  via: str | None = None) -> dict:
    """Count each test of `flaky` ([{cmd, tests, ...}], see worker.flaky_checks) once for this run in the repo's
    ledger and write it. The card entry is `key g<generation>` or `key <via>` (e.g. `merge`). Returns the ledger."""
    path = flakes_path(root, repo)
    ledger = read_json(path) or {"repo": repo, "tests": {}}
    tests = ledger.setdefault("tests", {})
    at = iso()
    for check in flaky or []:
        for name in dict.fromkeys(check.get("tests") or []):
            rec = tests.setdefault(name, {"count": 0, "first_seen": at, "last_seen": at, "cards": [], "checks": []})
            rec["count"] = int(rec.get("count") or 0) + 1
            rec["last_seen"] = at
            card = key + (f" g{generation}" if generation else "") + (f" {via}" if via else "")
            rec["cards"] = ([c for c in rec.get("cards") or [] if c != card] + [card])[-FLAKE_CARDS_KEPT:]
            if check.get("cmd") and check["cmd"] not in (rec.get("checks") or []):
                rec["checks"] = [*(rec.get("checks") or []), check["cmd"]][-5:]
    ledger["updated_at"] = at
    write_json(path, ledger)
    return ledger


def read_flakes(root: Path, repo: str | None = None) -> dict[str, dict]:
    folder = Path(root) / "flakes"
    if repo:
        led = read_json(flakes_path(root, repo))
        return {repo: led} if led else {}
    out = {}
    for f in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        led = read_json(f)
        if led:
            out[led.get("repo") or f.stem.replace("__", "/")] = led
    return out


def top_flakes(ledgers: dict[str, dict], limit: int = 5, min_count: int = 1) -> list[dict]:
    """The flakiest tests across repos: [{repo, test, count, last_seen, cards}], most often first, then most recent."""
    rows = [{"repo": repo, "test": name, "count": int(t.get("count") or 0), "last_seen": t.get("last_seen") or "",
             "cards": list(t.get("cards") or []), "checks": list(t.get("checks") or [])}
            for repo, led in (ledgers or {}).items() for name, t in (led.get("tests") or {}).items()]
    rows = [r for r in rows if r["count"] >= min_count]
    rows.sort(key=lambda r: (-r["count"], r["last_seen"] or ""))
    return rows[:limit]


NO_INDEX_LOCK = ("fetch", "ls-remote", "remote-https", "remote-http", "credential", "index-pack", "rev-list")


def git_running_in(folder: Path, index_only: bool = False) -> bool:
    """Whether a git process runs with its working directory in `folder` (True when that cannot be told).
    `index_only`: only a git that could hold `index.lock` counts. A fetch and its helpers run outside the clone's lock
    beside every transaction (ControlRepo._fetch) and never write the index; counting them kept a dead lock alive."""
    try:
        import psutil
    except ImportError:
        return True
    target = str(Path(folder).resolve()).lower()
    for p in psutil.process_iter(["name"]):
        try:
            name = (p.info["name"] or "").lower()
            if not name.startswith("git"):
                continue
            if str(Path(p.cwd()).resolve()).lower().startswith(target):
                if index_only and (name.startswith("git-remote") or any(
                        a in NO_INDEX_LOCK or a.startswith("git-remote") for a in p.cmdline()[1:4])):
                    continue
                return True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (psutil.AccessDenied, OSError):
            return True                               # a git we cannot inspect might be the owner
    return False


def lease_expired(claim: dict) -> bool:
    """Expired only after a clock-skew margin: laptop clocks drift, especially after sleep."""
    return parse_iso(claim["expires_at"]) + timedelta(seconds=CLOCK_SKEW_S) <= now()


def _spend_entry(v) -> dict:
    """Spend files hold {"tokens", "usd"} per vendor; early versions held a bare token count."""
    if isinstance(v, dict):
        return {"tokens": int(v.get("tokens", 0)), "usd": float(v.get("usd", 0.0))}
    return {"tokens": int(v or 0), "usd": 0.0}


def publish_claim(host: str, generation: int, ttl_s: float = PUBLISH_CLAIM_S) -> dict:
    return {"host": host, "generation": generation, "until": iso(now() + timedelta(seconds=ttl_s))}


def publish_claim_held(rec: dict, by_other_than: str | None = None) -> bool:
    """An unexpired publish claim for the task's current generation (optionally: held by another host)."""
    c = rec.get("publishing") or {}
    if not c or c.get("generation") != rec.get("generation"):
        return False
    if by_other_than is not None and c.get("host") == by_other_than:
        return False
    return parse_iso(c["until"]) > now()

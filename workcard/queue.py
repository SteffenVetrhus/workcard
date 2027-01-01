"""Task queue backends. GitHub Issues in production; a plain directory for offline use and tests.

Workflow state is a single `fm:*` label on each issue:
    proposed -> ready -> claimed -> review -> done   (or blocked at any point)
    proposed -> planned -> done                      (a parent split into children; done when they are)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from .util import file_lock, iso, read_json, run, write_json

# Labels mirror the authoritative state in the control repo (workcard/state.py); "review" is the
# pre-v1 name of "verified" and is still recognised on old issues.
STATES = ("proposed", "planned", "ready", "claimed", "verified", "accepted", "merged", "done", "blocked",
          "cancelled", "superseded", "review")
LABEL_COLORS = {"proposed": "c5def5", "planned": "bfd4f2", "ready": "0e8a16", "claimed": "fbca04",
                "verified": "1d76db", "accepted": "0052cc", "merged": "5319e7", "done": "5319e7",
                "blocked": "d93f0b", "cancelled": "cccccc", "superseded": "cccccc"}
# Labels next to the state's, which `set_state` leaves alone. `question`: a blocked card that waits for a person's
# answer (questions.py), so the people it waits for can filter on it.
FLAGS = {"question": "d876e3"}


@dataclass
class Issue:
    repo: str
    number: int
    title: str
    body: str
    labels: list[str] = field(default_factory=list)
    closed: bool = False
    milestone: str | None = None        # the GitHub milestone this issue is assigned to, by title
    created_at: str | None = None       # when the issue was opened (ISO time): how long a card has waited for a person
    author: str | None = None           # the GitHub login that opened it, where a single-issue read gave one (queue.get)

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def state(self) -> str | None:
        for l in self.labels:
            if l.startswith("fm:") and l[3:] in STATES:
                return l[3:]
        return None

    @property
    def finished(self) -> bool:
        """Work that counts as delivered (as projected from control state). A closed or cancelled
        issue is not: dependency checks use the control repo, never this label alone."""
        return self.state in ("accepted", "merged", "done")


def split_key(key: str) -> tuple[str, int]:
    repo, _, num = key.rpartition("#")
    return repo, int(num)


def normalize_key(text: str, repos: list[str]) -> str:
    """A task as a person types it -> owner/repo#n. `571` and `#571` mean that issue in the only configured repo;
    with several repos the repo must be named. Raises ValueError with what to type instead."""
    import re
    s = str(text).strip()
    m = re.fullmatch(r"#?(\d+)", s)
    if m:
        if len(repos) == 1:
            return f"{repos[0]}#{int(m.group(1))}"
        raise ValueError(f"{s!r} is ambiguous: name the repo, e.g. {(repos or ['owner/repo'])[0]}#{m.group(1)} "
                         f"(configured: {', '.join(repos) or 'none'})")
    m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", s)
    if not m:
        raise ValueError(f"expected owner/repo#number (or just the number when one repo is configured), got {s!r}")
    return f"{m.group(1)}#{int(m.group(2))}"


class Queue:
    def milestones(self, repo: str) -> list[dict]: return []
    def list(self, repo: str, state: str | None = None) -> list[Issue]: ...
    def get(self, repo: str, number: int) -> Issue: ...
    def create(self, repo: str, title: str, body: str, labels: list[str]) -> int: ...
    def set_state(self, repo: str, number: int, state: str) -> None: ...
    def comment(self, repo: str, number: int, body: str) -> None: ...
    def open_pr(self, repo: str, head: str, base: str, title: str, body: str, draft: bool = True) -> str: ...
    def pr_approvals(self, repo: str, head: str) -> list[dict]: return []
    def pr_change_requests(self, repo: str, head: str) -> list[dict]:
        """Reviews of the PR from `head` that ask for changes, oldest first: [{id, login, commit, body, pr}]."""
        return []
    def pr_review_comments(self, repo: str, pr: int, review: int) -> list[dict]:
        """The line comments of one review: [{path, line, body}]."""
        return []
    def pr_merge(self, repo: str, head: str) -> dict: return {}
    def close_pr(self, repo: str, url: str, comment: str) -> None: ...
    def reopen_pr(self, repo: str, url: str, comment: str) -> None: ...
    def merge_pr(self, repo: str, head: str, sha: str) -> None: ...
    def ensure_labels(self, repo: str) -> None: ...
    def edit_body(self, repo: str, number: int, body: str) -> None: ...
    def set_flag(self, repo: str, number: int, flag: str, on: bool) -> None: """Add or remove `fm:<flag>` (FLAGS), a label next to the state's."""
    def comments_detail(self, repo: str, number: int) -> list[dict]:
        """An issue's comments, oldest first: [{author, association, body, at}]. `association` is GitHub's
        author_association (OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...)."""
        return []
    def close_issue(self, repo: str, number: int) -> None: ...
    def pr_info(self, repo: str, number: int) -> dict: return {}


class QueueError(RuntimeError):
    pass


# gh pages through GraphQL itself; the cap only guards against a runaway listing. A repo past it gets a
# warning instead of silently losing its oldest issues (the old cap was 500, counting closed ones).
LIST_LIMIT = 20000

# What `gh` prints when the failure is GitHub's or the network's and the same call succeeds a moment later: `_gh` tries
# again instead of raising. 2026-11-26: GitHub's "Something went wrong while executing your query" (11 in two days) was
# not listed, so one hiccup in `gh issue edit` right after a claim crashed the run and blocked #1553 until a person
# retried it an hour later. Kept to texts a real refusal (not found, no permission, validation) never carries.
# A rate limit is not retried from this list: it is waited out (RATE_LIMITED, `_wait_out_limit`).
TRANSIENT = ("rate limit", "timeout", "timed out", "connection", "502", "503", "504", "eof",
             "something went wrong", "internal server error", "http 500", "bad gateway", "service unavailable",
             "gateway time", "was submitted too quickly", "could not resolve host", "temporary failure",
             "tls handshake", "network is unreachable", "no such host", "try again later", "please try again")

# GitHub's rate limits (2026-11-27, issue #100). One account serves every machine, reviewer and session: 5,000 GraphQL
# points an hour and, separately, 5,000 REST requests an hour. The GraphQL budget ran out on 7 Nov and again on 27 Nov
# 06:00-07:46 UTC, and six runs ended `blocked: tooling` on "GraphQL: API rate limit already exceeded" after two short
# retries. Now:
#   - issue reads and writes go through REST (`gh api repos/.../issues/N`, its labels and comments), never GraphQL; a
#     re-read is a conditional request (ETag), which costs nothing when the issue did not change. Only pull-request
#     writes and `work land`'s PR record still use `gh pr` (GraphQL), a few calls per card;
#   - the PR polls (approvals every tick, merges every two minutes) are conditional REST reads too;
#   - a rate-limit refusal is waited out until GitHub's reset (read from `gh api rate_limit`, which is free), with
#     one line saying until when, and the call then continues: it never raises in the middle of a run;
#   - with less than LOW_BUDGET_FRACTION of a budget left, the board and the PR polls are read at most every
#     LOW_BUDGET_POLL_S, and the machine says so once.
RATE_LIMITED = ("rate limit", "http 429", "abuse detection")
RATE_WAIT_MAX_S = 75 * 60      # the longest one call waits for GitHub's limit (the window is an hour) before it raises
RATE_WAIT_PAD_S = 5            # past the reset time GitHub names, for clock skew
SECONDARY_WAIT_S = 60          # a refusal while the budget is not spent (GitHub's secondary limit): try again after this
RATE_CHECK_S = 300             # how often a machine asks GitHub what is left of its budgets (free)
LOW_BUDGET_FRACTION = 0.1      # below this share of a budget left, polling slows down
LOW_BUDGET_POLL_S = 120        # ... to at most once per this many seconds per listing or PR poll
ETAG_CACHE_MAX = 2000          # conditional reads remembered per process


SINCE_OVERLAP_S = 300        # incremental listings re-read the last few minutes
FULL_REFRESH_S = 6 * 3600     # the cached issue list is rebuilt from scratch this often (deleted, transferred issues)

_ANNOUNCED: set = set()       # notices this process has already printed (a wait, a low budget)
_ANNOUNCE_MU = threading.Lock()


def _minus(stamp: str, seconds: float) -> str:
    from datetime import datetime, timedelta
    try:
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00")) - timedelta(seconds=seconds)
    except ValueError:
        return stamp
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_clock(epoch: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M UTC")


def rate_limited(text: str) -> bool:
    low = (text or "").lower()
    return any(t in low for t in RATE_LIMITED)


def _http_status(out: str) -> int | None:
    m = re.match(r"\s*HTTP/\S+\s+(\d{3})", out or "")
    return int(m.group(1)) if m else None


def _parse_http(out: str) -> tuple[int, dict, str]:
    """(status, headers in lower case, body) of `gh api -i` output. Output without a status line (an old gh, a test's
    stand-in) is a 200 whose body is all of it."""
    status = _http_status(out)
    if status is None:
        return 200, {}, out or ""
    head, sep, body = out.replace("\r\n", "\n").partition("\n\n")
    headers = {}
    for line in head.split("\n")[1:]:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return status, headers, body if sep else ""


def _write_shared(path: Path, data) -> None:
    """write_json for a file several processes on this machine write (the worker, `work status`, the dashboard, the MCP
    server, an agent's `work`): each writes its own temporary file, and Windows' refusal to replace a file another process
    is reading is waited out briefly. A fixed temporary name let two writers collide, and the listing fell back to a
    full GraphQL `gh issue list`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


CACHE_LOCK_S = 10.0          # how long a listing waits for another process's cache write before it skips its own


def _newer(a: dict, b: dict) -> bool:
    """Row `a` may replace row `b`: a later `updated_at`, or the same one unless `b` came from a single-issue read and `a`
    did not. A row without `updated_at` (written before issue 123) is older than any row with one."""
    ua, ub = a.get("updated_at") or "", b.get("updated_at") or ""
    if ua != ub:
        return ua > ub
    return a.get("src") == "get" or b.get("src") != "get"


def _merge_cache(disk: dict, mine: dict) -> dict:
    """`mine` saved over `disk` without losing what another process wrote since `mine` was loaded: each row keeps the
    newer of the two (`_newer`), and the newer `since` keeps its etag. A cache without rows on disk takes `mine` whole."""
    if not isinstance(disk.get("rows"), dict):
        return {**mine, "rows": dict(mine.get("rows") or {})}
    rows = dict(disk["rows"])
    for k, r in (mine.get("rows") or {}).items():
        if k not in rows or _newer(r, rows[k]):
            rows[k] = r
    out = {**disk, **{k: v for k, v in mine.items() if k != "rows"}, "rows": rows}
    if (disk.get("since") or "") > (mine.get("since") or ""):
        out["since"], out["etag"] = disk.get("since"), disk.get("etag")
    for k in ("full_at", "checked_at"):
        out[k] = max(float(disk.get(k) or 0), float(mine.get(k) or 0)) or None
    return out


CHANGES_WORD = "/changes"             # a "Comment" review that starts with it asks for changes (pr_change_requests)
REVIEWS_REUSE_S = 30.0


class GitHubQueue(Queue):
    """Thin wrapper over the `gh` CLI, so auth is whatever `gh auth login` set up.
    Every call is checked: a failed label change must never pass silently.

    The issue list comes from REST, cached: each listing is a conditional request (ETag) on the most recently updated
    issue, which costs no rate limit when nothing changed, and otherwise fetches only the issues updated since the last
    listing. Two workers and a director polling `work status` every minute exhausted the 5,000-an-hour GraphQL limit with
    full listings. With a `cache_dir` (the Workcard home's, from make_queue) the cache is on disk and shared by every
    process on the machine; without one it is kept in memory, so no caller lists the board through GraphQL any more
    (only when REST fails and nothing was ever listed). Single issues are read and written through REST as well; see
    RATE_LIMITED above for the rate limits."""

    attempts = 3

    def __init__(self, cache_dir: Path | str | None = None, fresh_s: float = 0, notice=None):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.fresh_s = fresh_s          # a cached listing younger than this is used without asking GitHub (work status)
        self.notice = notice            # where a wait or a low budget is said (the worker's log); else stderr
        self._mem: dict[str, dict] = {}                       # the cache without a cache_dir
        self._etags: dict[str, tuple[str, str, float]] = {}   # conditional reads: path -> (etag, body, when)
        self._mu = threading.Lock()
        self._reviews_read: dict[tuple, tuple] = {}            # (repo, head) -> (when, PR, its reviews): see _pr_reviews
        self._probe_top: dict[str, str] = {}                  # repo -> updated_at of the newest issue the probe saw
        self._healed: dict[str, tuple] = {}                   # issue key -> the last single read compared with its row

    # -- calling gh ---------------------------------------------------------------------------
    def _say(self, msg: str) -> None:
        if self.notice is not None:
            try:
                self.notice(msg)
                return
            except Exception:
                pass
        print(f"foreman: {msg}", file=sys.stderr)

    def _announce(self, tag: str, msg: str) -> bool:
        """Say `msg` once per machine (once per process without a cache dir): the first process to create the notice
        file says it. A burst of calls, threads or processes waiting for the same reset gives one line."""
        with _ANNOUNCE_MU:
            if tag in _ANNOUNCED:
                return False
            _ANNOUNCED.add(tag)
        if self.cache_dir is not None:
            safe = re.sub(r"[^\w.-]", "_", tag)
            marker = self.cache_dir / f"notice-{safe}"
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                for old in self.cache_dir.glob("notice-*"):
                    try:
                        if time.time() - old.stat().st_mtime > 86400:
                            old.unlink()
                    except OSError:
                        pass
                os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                return False
            except OSError:
                pass                                   # no notice file: say it rather than stay silent
        self._say(msg)
        return True

    def _run_gh(self, args, input: str | None = None, ok=None, what: str | None = None):
        """Run `gh`; a transient failure is tried again (`attempts`), a rate limit is waited out. Raises QueueError."""
        ok = ok or (lambda p: p.returncode == 0)
        attempt, waited = 0, 0.0
        while True:
            p = run(["gh", *args], input=input, check=False, timeout=120)
            if ok(p):
                return p
            err = (p.stderr or p.stdout or "").strip()
            if rate_limited(err):
                slept = self._wait_out_limit(args, waited)
                if slept is not None:
                    waited += slept
                    continue
            elif attempt + 1 < self.attempts and any(t in err.lower() for t in TRANSIENT):
                time.sleep(2 ** attempt * 2)
                attempt += 1
                continue
            raise QueueError(f"gh {what or ' '.join(args[:2])} failed: {err[-500:]}")

    def _gh(self, *args: str, input: str | None = None) -> str:
        return self._run_gh(list(args), input=input).stdout

    @staticmethod
    def _resource(args) -> str:
        """Which budget a gh call spends: `gh api <path>` is REST ("core"), every other gh command is GraphQL."""
        return "core" if args and args[0] == "api" and "graphql" not in args else "graphql"

    def _rate_limit(self) -> dict:
        """{resource: {limit, remaining, reset}} from `gh api rate_limit`, which costs nothing; {} when unknown."""
        try:
            p = run(["gh", "api", "rate_limit"], check=False, timeout=30)
            res = json.loads(p.stdout or "{}").get("resources") if p.returncode == 0 else None
        except (ValueError, OSError, AttributeError, subprocess.TimeoutExpired):
            res = None
        out = {}
        for name in ("core", "graphql"):
            r = (res or {}).get(name) if isinstance(res, dict) else None
            if isinstance(r, dict):
                try:
                    out[name] = {k: int(r[k]) for k in ("limit", "remaining", "reset")}
                except (KeyError, TypeError, ValueError):
                    pass
        return out

    def _wait_out_limit(self, args, waited: float) -> float | None:
        """GitHub refused for its rate limit: sleep until the budget's reset (or SECONDARY_WAIT_S when the budget is
        not spent: a secondary limit) and return how long; None once the call would wait past RATE_WAIT_MAX_S. The
        worker's heartbeat runs on its own thread and goes on renewing the leases meanwhile."""
        resource = self._resource(args)
        r = self._rate_limit().get(resource) or {}
        now_s = time.time()
        reset = float(r["reset"]) if r.get("remaining", 1) <= 0 and r.get("reset") else None
        wait = reset - now_s + RATE_WAIT_PAD_S if reset and reset > now_s else SECONDARY_WAIT_S
        wait = max(1.0, wait)
        if waited + wait > RATE_WAIT_MAX_S:
            return None
        until = now_s + wait
        label = "GraphQL" if resource == "graphql" else "REST"
        self._announce(f"wait-{resource}-{int(until // 60)}",
                       f"GitHub's {label} rate limit is used up; waiting until {_utc_clock(until)} "
                       f"({wait / 60:.0f} min) and then continuing (gh {' '.join(str(a) for a in args[:2])})")
        if r:
            self._save("rate-limit.json", {"checked_at": now_s, "resources": {**(self._load("rate-limit.json").get(
                "resources") or {}), resource: r}})
        time.sleep(wait)
        return wait

    def _api(self, method: str, path: str, body=None, etag: str | None = None) -> tuple[int, dict, str]:
        """One REST call through `gh api -i`: (status, headers, body). A 304 (with `etag`) is an answer, not an error."""
        args = ["api", "-i", "-X", method]
        if etag:
            args += ["-H", f"If-None-Match: {etag}"]
        args.append(path)
        if body is not None:
            args += ["--input", "-"]
        p = self._run_gh(args, input=None if body is None else json.dumps(body),
                         ok=lambda p: p.returncode == 0 or (etag is not None and _http_status(p.stdout) == 304),
                         what=f"api {method} {path}")
        return _parse_http(p.stdout)

    def _get_json(self, path: str, poll: bool = False):
        """GET `path` as JSON, conditionally: an unchanged answer (304) costs no rate limit. `poll`: a read repeated
        every tick (PR approvals and merges), which a low budget slows to once per LOW_BUDGET_POLL_S."""
        with self._mu:
            cached = self._etags.get(path)
        if poll and cached:
            slow = self._slow_s()
            if slow and time.time() - cached[2] < slow:
                return json.loads(cached[1] or "null")
        status, headers, text = self._api("GET", path, etag=(cached[0] or None) if cached else None)
        if status == 304 and cached:
            with self._mu:
                self._etags[path] = (cached[0], cached[1], time.time())
            return json.loads(cached[1] or "null")
        if headers.get("etag") or poll:                # a poll's answer is kept for the low-budget pace even untagged
            with self._mu:
                if len(self._etags) >= ETAG_CACHE_MAX:
                    self._etags.pop(next(iter(self._etags)))
                self._etags[path] = (headers.get("etag") or "", text, time.time())
        return json.loads(text or "null")

    def _forget(self, path: str) -> None:
        with self._mu:
            self._etags.pop(path, None)

    # -- the shared cache ---------------------------------------------------------------------
    def _load(self, name: str) -> dict:
        if self.cache_dir is None:
            with self._mu:
                return dict(self._mem.get(name) or {})
        try:
            return read_json(self.cache_dir / name) or {}
        except (OSError, UnicodeDecodeError):
            return {}

    def _save(self, name: str, data: dict) -> None:
        if self.cache_dir is None:
            with self._mu:
                self._mem[name] = data
            return
        try:
            _write_shared(self.cache_dir / name, data)
        except OSError as e:                           # the listing is still good; the next one rebuilds the cache
            print(f"foreman: could not write {name} in {self.cache_dir}: {e}", file=sys.stderr)

    def _budget(self) -> dict:
        """What is left of the budgets, asked at most every RATE_CHECK_S per machine (shared through the cache)."""
        st = self._load("rate-limit.json")
        if time.time() - float(st.get("checked_at") or 0) < RATE_CHECK_S:
            return st
        st = {"checked_at": time.time(), "resources": self._rate_limit()}
        self._save("rate-limit.json", st)
        return st

    def _slow_s(self) -> float:
        """LOW_BUDGET_POLL_S while a budget is below LOW_BUDGET_FRACTION (said once per machine and reset), else 0."""
        now_s = time.time()
        for name, r in sorted((self._budget().get("resources") or {}).items()):
            try:
                limit, left, reset = int(r["limit"]), int(r["remaining"]), float(r["reset"])
            except (KeyError, TypeError, ValueError):
                continue
            if limit > 0 and left < limit * LOW_BUDGET_FRACTION and reset > now_s:
                label = "GraphQL" if name == "graphql" else "REST"
                self._announce(f"low-{name}-{int(reset)}",
                               f"GitHub's {label} budget is low ({left} of {limit} left until {_utc_clock(reset)}); "
                               f"this machine reads the board and its PRs at most every {LOW_BUDGET_POLL_S} s until then")
                return float(LOW_BUDGET_POLL_S)
        return 0.0

    # -- reads --------------------------------------------------------------------------------
    def _issue(self, repo: str, d: dict) -> Issue:
        return Issue(repo=repo, number=d["number"], title=d["title"], body=d.get("body") or "",
                     labels=[l["name"] for l in d.get("labels", [])],
                     closed=d.get("state", "OPEN").upper() == "CLOSED",
                     milestone=(d.get("milestone") or {}).get("title") or None, created_at=d.get("created_at") or d.get("createdAt"),
                     author=(d.get("user") or d.get("author") or {}).get("login") or None)

    def milestones(self, repo):
        """The repo's GitHub milestones: [{name, due, state, open, closed, url, description}]."""
        rows = json.loads(self._gh("api", f"repos/{repo}/milestones?state=all&per_page=100") or "[]")
        return [{"name": m["title"], "due": (m.get("due_on") or "")[:10] or None, "state": m.get("state", "open"),
                 "open": m.get("open_issues", 0), "closed": m.get("closed_issues", 0), "url": m.get("html_url"),
                 "description": (m.get("description") or "")[:300]} for m in rows]

    def list(self, repo, state=None):
        try:
            rows = self._cached_rows(repo)
        except (QueueError, ValueError, OSError) as e:
            stale = self._load(self._cache_name(repo))
            if stale.get("rows") is None:
                print(f"foreman: cached listing of {repo} failed ({str(e)[:200]}); listing through GraphQL", file=sys.stderr)
                return self._list_graphql(repo, state)
            age = time.time() - float(stale.get("checked_at") or 0)
            print(f"foreman: listing {repo} failed ({str(e)[:200]}); using the listing from {age / 60:.0f} min ago",
                  file=sys.stderr)
            rows = list(stale["rows"].values())
        issues = sorted((self._issue(repo, d) for d in rows), key=lambda i: -i.number)
        return [i for i in issues if i.state == state and not i.closed] if state else issues

    def _cache_name(self, repo: str) -> str:
        return f"issues-{repo.replace('/', '__')}.json"

    def _cache_path(self, repo: str) -> Path:
        return (self.cache_dir or Path(".")) / self._cache_name(repo)

    def _probe(self, repo: str, etag: str | None) -> tuple[bool, str | None]:
        """(changed, etag) of the most recently updated issue: a 304 answer is free under GitHub's rate limit."""
        args = ["api", "-i", *(["-H", f"If-None-Match: {etag}"] if etag else []),
                f"repos/{repo}/issues?state=all&sort=updated&direction=desc&per_page=1"]
        p = self._run_gh(args, ok=lambda p: p.returncode == 0 or " 304" in (p.stdout or "").split("\n", 1)[0],
                         what="api issues")
        if " 304" in (p.stdout or "").split("\n", 1)[0]:
            return False, etag
        found = re.search(r"^etag:\s*(.+?)\s*$", p.stdout or "", re.I | re.M)
        try:                                       # the newest change GitHub reports, to check the listing reaches it
            first = json.loads(re.split(r"\r?\n\r?\n", p.stdout or "", maxsplit=1)[-1] or "[]")
            top = str(first[0].get("updated_at") or "") if isinstance(first, list) and first else ""
        except (ValueError, AttributeError, TypeError):
            top = ""
        with self._mu:
            self._probe_top[repo] = top
        return True, found.group(1) if found else None

    def _cached_rows(self, repo: str) -> list[dict]:
        name = self._cache_name(repo)
        cache = self._load(name)
        if cache.get("rows") is not None:
            age = time.time() - float(cache.get("checked_at") or 0)
            if self.fresh_s and age < self.fresh_s:
                return list(cache["rows"].values())        # this machine's worker listed it moments ago
            slow = self._slow_s()
            if slow and age < slow:
                return list(cache["rows"].values())        # a low budget: the board is read less often
        full = "rows" not in cache or time.time() - float(cache.get("full_at") or 0) > FULL_REFRESH_S
        changed, etag = self._probe(repo, None if full else cache.get("etag"))
        if not changed:
            return list(self._save_cache(name, {**cache, "checked_at": time.time()})["rows"].values())
        url = f"repos/{repo}/issues?state=all&sort=updated&direction=desc&per_page=100"
        if not full and cache.get("since"):
            url += f"&since={_minus(cache['since'], SINCE_OVERLAP_S)}"   # clock skew and same-second updates
        out = self._gh("api", "--paginate", "--jq", ".[]", url)
        rows = {} if full else dict(cache.get("rows") or {})
        since = None if full else cache.get("since")
        for line in out.splitlines():
            if not line.strip():
                continue
            d = json.loads(line)
            since = max(since or "", d.get("updated_at") or "") or since
            if "pull_request" in d:
                continue
            row, k = self._row(d), str(d["number"])
            if k not in rows or _newer(row, rows[k]):
                rows[k] = row
        with self._mu:
            top = self._probe_top.pop(repo, "")
        if top and (since or "") < top:
            # Issue 123: the listing came back older than the change the probe saw (the list endpoint lags). Keeping the
            # probe's etag would answer 304 from now on and the change would never be listed; probe afresh next pass.
            etag = None
        saved = self._save_cache(name, {"etag": etag, "since": since, "full_at": time.time() if full else cache.get("full_at"),
                                        "checked_at": time.time(), "rows": rows})
        return list(saved["rows"].values())

    def _save_cache(self, name: str, mine: dict) -> dict:
        """Save a listing cache merged with what is on disk now, under a lock, and return the merged cache. Issue 123
        (2026-12-02): every process on the machine (the worker, `work status`, the dashboard, the MCP server) loaded the
        cache, read GitHub and wrote its whole dict back, so a writer that loaded earlier put stale rows back over a newer
        file; six cards kept a pre-edit body after the listing had returned the new one. Rows merge by `updated_at`."""
        if self.cache_dir is None:
            with self._mu:
                merged = _merge_cache(self._mem.get(name) or {}, mine)
                self._mem[name] = merged
            return merged
        try:
            with file_lock(self.cache_dir / f"{name}.lock", timeout=CACHE_LOCK_S):
                merged = _merge_cache(self._load(name), mine)
                self._save(name, merged)
            return merged
        except (OSError, TimeoutError) as e:                # LockBusy is a TimeoutError: never write unmerged
            print(f"foreman: could not update {name} in {self.cache_dir}: {e}", file=sys.stderr)
            return mine

    @staticmethod
    def _row(d: dict) -> dict:
        """The cached listing's row of one REST issue."""
        return {"number": d["number"], "title": d.get("title") or "", "body": d.get("body") or "",
                "labels": [{"name": l["name"]} for l in d.get("labels") or []],
                "state": (d.get("state") or "open").upper(),
                "milestone": {"title": (d.get("milestone") or {}).get("title")},
                "updated_at": d.get("updated_at") or ""}

    @classmethod
    def _read_row(cls, d: dict) -> dict:
        """The row of a single-issue read: on the same `updated_at` it wins over a listed row (the list endpoint can
        lag an edit; the single-issue endpoint is authoritative)."""
        return {**cls._row(d), "src": "get"}

    def _heal_row(self, repo: str, d: dict) -> None:
        """Write a single-issue read back into the cached listing when its row differs or is missing. Issue 123 (2026-12-02): after a
        `gh issue edit` the incremental listing returned the pre-edit body, `since` moved past the edit, and the row kept
        the old body for over an hour, so workers hashed stale text and refused a re-approved card. The single-issue
        endpoint is authoritative; a row the listing wrote later than this read (a newer `updated_at`) is kept."""
        seen = (d.get("updated_at"), hash((d.get("title"), d.get("body"), str(d.get("labels")), d.get("state"))))
        with self._mu:                                     # an unchanged read is not compared again (the cache file is big)
            if self._healed.get(f"{repo}#{d['number']}") == seen:
                return
        name = self._cache_name(repo)
        cache = self._load(name)
        rows = cache.get("rows")
        if not isinstance(rows, dict):
            return
        with self._mu:
            self._healed[f"{repo}#{d['number']}"] = seen
        old = rows.get(str(d["number"]))
        new = self._read_row(d)
        if old is None:                                    # not listed yet (filed after a lagging listing): add it
            self._save_cache(name, {"rows": {str(d["number"]): new}})
            return
        if all(old.get(k) == new[k] for k in ("title", "body", "labels", "state", "milestone")) or not _newer(new, old):
            return
        self._save_cache(name, {"rows": {str(d["number"]): new}})

    def _list_graphql(self, repo, state=None):
        args = ["issue", "list", "-R", repo, "--state", "all" if state is None else "open",
                "--limit", str(LIST_LIMIT), "--json", "number,title,body,labels,state,milestone,createdAt"]
        if state:
            args += ["--label", f"fm:{state}"]
        rows = json.loads(self._gh(*args) or "[]")
        if len(rows) >= LIST_LIMIT:
            # gh returns the newest first: anything older is silently missing (ready cards, parents, deps)
            print(f"foreman: warning: {repo} has {LIST_LIMIT}+ issues; older ones are not seen "
                  f"(raise workcard.queue.LIST_LIMIT)", file=sys.stderr)
        return [self._issue(repo, d) for d in rows]

    def get(self, repo, number):
        """One issue through REST, conditionally (an unchanged issue costs nothing)."""
        d = self._get_json(f"repos/{repo}/issues/{int(number)}")
        if not isinstance(d, dict) or "number" not in d:
            raise QueueError(f"gh api GET repos/{repo}/issues/{number} failed: no issue in the answer")
        try:
            self._heal_row(repo, d)
        except (OSError, ValueError, KeyError, TypeError) as e:     # the read itself is good
            print(f"foreman: could not refresh the cached row of {repo}#{number}: {e}", file=sys.stderr)
        return self._issue(repo, d)

    # -- issue writes (REST) ------------------------------------------------------------------
    def create(self, repo, title, body, labels):
        _, _, text = self._api("POST", f"repos/{repo}/issues", {"title": title, "body": body, "labels": list(labels)})
        return int(json.loads(text)["number"])

    def set_state(self, repo, number, state):
        current = self.get(repo, number).labels
        want = f"fm:{state}"
        stale = [l for l in current if l.startswith("fm:") and l[3:] in STATES and l != want]
        if want in current and not stale:
            return
        path = f"repos/{repo}/issues/{int(number)}"
        try:
            if want not in current:
                try:
                    self._api("POST", f"{path}/labels", {"labels": [want]})
                except QueueError as e:
                    if "not found" not in str(e).lower():
                        raise
                    self.ensure_labels(repo)          # label deleted or repo added later: create, retry once
                    self._api("POST", f"{path}/labels", {"labels": [want]})
            for l in stale:                           # only remove labels the issue actually has
                try:
                    self._api("DELETE", f"{path}/labels/{quote(l, safe='')}")
                except QueueError as e:
                    # "HTTP 404", not "404": the message names the request, so for issue #404 or #1404 a bare
                    # "404" matched every failure and all of them were swallowed (2026-12-13)
                    if "http 404" not in str(e).lower() and "does not exist" not in str(e).lower():
                        raise                         # already gone (another machine) is what we wanted
        finally:
            self._forget(path)

    def comment(self, repo, number, body):
        self._api("POST", f"repos/{repo}/issues/{int(number)}/comments", {"body": body})

    def edit_body(self, repo, number, body):
        path = f"repos/{repo}/issues/{int(number)}"
        try:
            self._api("PATCH", path, {"body": body})
        finally:
            self._forget(path)

    def comments_detail(self, repo, number):
        out, page = [], 1
        while page <= 10:                              # 1,000 comments: more than any planner should read
            rows = json.loads(self._gh("api", f"repos/{repo}/issues/{int(number)}/comments?per_page=100&page={page}") or "[]")
            out += [{"author": (c.get("user") or {}).get("login"), "association": c.get("author_association"),
                     "body": c.get("body") or "", "at": c.get("created_at")} for c in rows if isinstance(c, dict)]
            if len(rows) < 100:
                break
            page += 1
        return out

    def close_issue(self, repo, number):
        path = f"repos/{repo}/issues/{int(number)}"
        try:
            self._api("PATCH", path, {"state": "closed", "state_reason": "completed"})   # closing twice is no error
        finally:
            self._forget(path)

    # -- pull requests ------------------------------------------------------------------------
    def _pr_for_head(self, repo: str, head: str) -> dict | None:
        """The PR from branch `head` (an open one first, else the newest), from a conditional REST read."""
        owner = repo.split("/", 1)[0]
        rows = self._get_json(f"repos/{repo}/pulls?state=all&per_page=20&head={quote(f'{owner}:{head}', safe='')}",
                              poll=True) or []
        rows = [r for r in rows if isinstance(r, dict) and (r.get("head") or {}).get("ref") in (head, None)]
        return next((r for r in rows if r.get("state") == "open"), rows[0] if rows else None)

    def _pr_reviews(self, repo: str, head: str, reuse: bool = False) -> tuple[dict, list[dict]]:
        """(the PR from `head`, its reviews oldest first), ({}, []) when there is none or it cannot be read. A pass asks
        for the change requests and then for the approvals: with `reuse` the second takes what the first just read."""
        if reuse:
            with self._mu:
                at, pr, reviews = self._reviews_read.pop((repo, head), (0.0, {}, []))
            if at and time.monotonic() - at < REVIEWS_REUSE_S:
                return pr, reviews
        try:
            pr = self._pr_for_head(repo, head) or {}
            reviews = (self._get_json(f"repos/{repo}/pulls/{int(pr['number'])}/reviews?per_page=100", poll=True) or []) \
                if pr else []
        except (QueueError, ValueError, KeyError, TypeError):
            return {}, []
        reviews = [r for r in reviews if isinstance(r, dict)]
        if not reuse:
            with self._mu:
                self._reviews_read[(repo, head)] = (time.monotonic(), pr, reviews)
        return pr, reviews

    def pr_change_requests(self, repo, head):
        """A review with the verdict "Request changes", or a "Comment" review whose text starts with `/changes`: GitHub
        does not let anyone request changes on a PR they opened, and the worker opens PRs as the person logged in to
        `gh`. A person's later approval takes their earlier requests back."""
        pr, reviews = self._pr_reviews(repo, head)
        out: list[dict] = []
        for r in reviews:
            login, body = (r.get("user") or {}).get("login"), str(r.get("body") or "").strip()
            if not login:
                continue
            rest = body[len(CHANGES_WORD):]
            asked = r.get("state") == "COMMENTED" and body.startswith(CHANGES_WORD) and rest[:1] in ("", " ", "\t", "\r", "\n", ":")
            if r.get("state") == "APPROVED":
                out = [x for x in out if x["login"] != login]
            elif r.get("state") == "CHANGES_REQUESTED" or asked:
                out.append({"id": r.get("id"), "login": login, "commit": r.get("commit_id"), "pr": int(pr["number"]),
                            "body": rest.lstrip(": \t\r\n") if asked else body})
        return out

    def pr_review_comments(self, repo, pr, review):
        rows = self._get_json(f"repos/{repo}/pulls/{int(pr)}/reviews/{int(review)}/comments?per_page=100") or []
        return [{"path": r.get("path"), "line": r.get("line") or r.get("original_line"), "body": str(r.get("body") or "").strip()}
                for r in rows if isinstance(r, dict)]

    def pr_approvals(self, repo, head):
        """[{login, commit}] for APPROVED reviews on the PR from `head` (latest review per person)."""
        pr, reviews = self._pr_reviews(repo, head, reuse=True)
        if not pr:
            return []
        latest = {}
        for r in reviews:
            login = (r.get("user") or {}).get("login")
            if login:
                latest[login] = r
        headsha = (pr.get("head") or {}).get("sha")
        return [{"login": k, "commit": r.get("commit_id"), "head": headsha}
                for k, r in latest.items() if r.get("state") == "APPROVED"]

    def pr_merge(self, repo, head):
        """{"merged": bool, "head": <head commit when merged>} from GitHub's own merge record."""
        try:
            pr = self._pr_for_head(repo, head)
        except (QueueError, ValueError, KeyError, TypeError):
            return {}
        if not pr:
            return {}
        return {"merged": bool(pr.get("merged_at")), "head": (pr.get("head") or {}).get("sha")}

    def open_pr(self, repo, head, base, title, body, draft=True):
        try:
            return self._gh("pr", "create", "-R", repo, "--head", head, "--base", base, *(["--draft"] if draft else []),
                            "--title", title, "--body-file", "-", input=body).strip()
        except QueueError as e:
            if "already exists" not in str(e).lower():
                raise
            self._gh("pr", "edit", head, "-R", repo, "--body-file", "-", input=body)   # re-run: update it
            return json.loads(self._gh("pr", "view", head, "-R", repo, "--json", "url"))["url"]

    def merge_pr(self, repo, head, sha):
        """Merge the PR from `head` only while its head is exactly `sha` (a merge commit keeps it in ancestry)."""
        try:                                  # Workcard opens draft PRs; GitHub refuses to merge a draft
            self._gh("pr", "ready", head, "-R", repo)
        except QueueError as e:
            if "already" not in str(e).lower():
                raise
        self._gh("pr", "merge", head, "-R", repo, "--merge", "--match-head-commit", sha)

    def pr_info(self, repo, number):
        """{number, url, state, merged, base, merge_sha, head, title, body, commits: [messages]} of PR `number`, from
        GitHub's own record ({} if none)."""
        try:
            d = json.loads(self._gh("pr", "view", str(number), "-R", repo, "--json",
                                    "number,url,state,baseRefName,headRefName,mergeCommit,title,body,commits"))
        except (QueueError, ValueError):
            return {}
        return {"number": d.get("number"), "url": d.get("url"), "state": d.get("state"),
                "merged": d.get("state") == "MERGED", "base": d.get("baseRefName"), "head": d.get("headRefName"),
                "merge_sha": (d.get("mergeCommit") or {}).get("oid"), "title": d.get("title") or "",
                "body": d.get("body") or "",
                "commits": [f"{c.get('messageHeadline') or ''}\n{c.get('messageBody') or ''}" for c in d.get("commits") or []]}

    def close_pr(self, repo, url, comment):
        try:
            self._gh("pr", "close", url, "-R", repo, "--comment", comment)
        except QueueError as e:
            if not any(t in str(e).lower() for t in ("already closed", "already merged", "was merged")):
                raise

    def reopen_pr(self, repo, url, comment):
        try:
            self._gh("pr", "reopen", url, "-R", repo, "--comment", comment)
        except QueueError as e:
            if not any(t in str(e).lower() for t in ("already open", "already merged", "was merged")):
                raise

    def ensure_labels(self, repo):
        for s, color in {**LABEL_COLORS, **FLAGS}.items():
            self._gh("label", "create", f"fm:{s}", "-R", repo, "--color", color, "--force")

    def set_flag(self, repo, number, flag, on):
        label = f"fm:{flag}"
        if (label in self.get(repo, number).labels) == bool(on):
            return
        path = f"repos/{repo}/issues/{int(number)}"
        try:
            if on:
                try:
                    self._api("POST", f"{path}/labels", {"labels": [label]})
                except QueueError as e:
                    if "not found" not in str(e).lower():
                        raise
                    self._gh("label", "create", label, "-R", repo, "--color", FLAGS.get(flag, "cccccc"), "--force")
                    self._api("POST", f"{path}/labels", {"labels": [label]})
            else:
                try:
                    self._api("DELETE", f"{path}/labels/{quote(label, safe='')}")
                except QueueError as e:
                    if "http 404" not in str(e).lower() and "does not exist" not in str(e).lower():
                        raise
        finally:
            self._forget(path)


class FileQueue(Queue):
    """Issues as JSON files: <root>/<owner>__<repo>/<n>.json. Same semantics as GitHub."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _dir(self, repo: str) -> Path:
        return self.root / repo.replace("/", "__")

    def _numbers(self, repo: str) -> list[int]:
        return sorted(int(p.stem) for p in self._dir(repo).glob("*.json") if p.stem.isdigit())

    def _load(self, repo: str, path: Path) -> Issue:
        d = read_json(path)
        return Issue(repo=repo, **d)

    def _save(self, issue: Issue) -> None:
        d = {k: v for k, v in issue.__dict__.items() if k != "repo"}
        write_json(self._dir(issue.repo) / f"{issue.number}.json", d)

    def list(self, repo, state=None):
        issues = [self._load(repo, self._dir(repo) / f"{n}.json") for n in self._numbers(repo)]
        if state:
            issues = [i for i in issues if i.state == state and not i.closed]
        return issues

    def get(self, repo, number):
        return self._load(repo, self._dir(repo) / f"{number}.json")

    def create(self, repo, title, body, labels):
        d = self._dir(repo)
        with file_lock(d / ".lock"):
            n = max(self._numbers(repo), default=0) + 1
            self._save(Issue(repo, n, title, body, list(labels), created_at=iso()))
        return n

    def set_state(self, repo, number, state):
        with file_lock(self._dir(repo) / ".lock"):
            i = self.get(repo, number)
            i.labels = [l for l in i.labels if not (l.startswith("fm:") and l[3:] in STATES)]
            i.labels.append(f"fm:{state}")
            self._save(i)

    def comment(self, repo, number, body, author: str | None = None, association: str | None = None):
        """`author` and `association`: a comment by a named person, as GitHub would record it (the offline queue has
        no accounts; a comment without them is Workcard's own)."""
        with file_lock(self._dir(repo) / ".lock"):
            p = self._dir(repo) / f"{number}.comments.json"
            entry = {"body": body, "author": author, "association": association, "at": iso()} if author else body
            write_json(p, (read_json(p, []) or []) + [entry])

    def comments(self, repo, number) -> list[str]:
        return [c["body"] if isinstance(c, dict) else c
                for c in read_json(self._dir(repo) / f"{number}.comments.json", []) or []]

    def comments_detail(self, repo, number):
        return [c if isinstance(c, dict) else {"author": None, "association": "OWNER", "body": c, "at": None}
                for c in read_json(self._dir(repo) / f"{number}.comments.json", []) or []]

    def set_flag(self, repo, number, flag, on):
        with file_lock(self._dir(repo) / ".lock"):
            i = self.get(repo, number)
            i.labels = [l for l in i.labels if l != f"fm:{flag}"] + ([f"fm:{flag}"] if on else [])
            self._save(i)

    def edit_body(self, repo, number, body):
        with file_lock(self._dir(repo) / ".lock"):
            i = self.get(repo, number)
            i.body = body
            self._save(i)

    def close_issue(self, repo, number):
        with file_lock(self._dir(repo) / ".lock"):
            i = self.get(repo, number)
            i.closed = True
            self._save(i)

    def pr_info(self, repo, number):
        prs = read_json(self._dir(repo) / "prs.json", []) or []
        if not 0 < int(number) <= len(prs):
            return {}
        pr = prs[int(number) - 1]
        merged = bool(pr.get("merged_head"))
        return {"number": int(number), "url": f"file-pr://{repo}/{number}", "merged": merged,
                "state": "MERGED" if merged else "CLOSED" if pr.get("closed") else "OPEN", "base": pr.get("base"),
                "head": pr.get("head"), "merge_sha": pr.get("merge_sha") or pr.get("merged_head"),
                "title": pr.get("title") or "", "body": pr.get("body") or "", "commits": list(pr.get("commits") or [])}

    def open_pr(self, repo, head, base, title, body, draft=True):
        with file_lock(self._dir(repo) / ".lock"):
            p = self._dir(repo) / "prs.json"
            prs = read_json(p, []) or []
            for i, pr in enumerate(prs):                   # like GitHub: one PR per head; update it
                if pr["head"] == head:
                    pr.update(title=title, body=body)
                    write_json(p, prs)
                    return f"file-pr://{repo}/{i + 1}"
            prs.append({"head": head, "base": base, "title": title, "body": body, "draft": draft})
            write_json(p, prs)
        return f"file-pr://{repo}/{len(prs)}"

    def close_pr(self, repo, url, comment):
        with file_lock(self._dir(repo) / ".lock"):
            p = self._dir(repo) / "prs.json"
            prs = read_json(p, []) or []
            n = int(url.rstrip("/").rsplit("/", 1)[-1])
            if 0 < n <= len(prs) and not prs[n - 1].get("closed"):
                prs[n - 1].update(closed=True, close_comment=comment)
                write_json(p, prs)

    def reopen_pr(self, repo, url, comment):
        with file_lock(self._dir(repo) / ".lock"):
            p = self._dir(repo) / "prs.json"
            prs = read_json(p, []) or []
            n = int(url.rstrip("/").rsplit("/", 1)[-1])
            if 0 < n <= len(prs) and prs[n - 1].pop("closed", None):
                write_json(p, prs)

    def merge_pr(self, repo, head, sha):
        with file_lock(self._dir(repo) / ".lock"):
            p = self._dir(repo) / "prs.json"
            prs = read_json(p, []) or []
            for pr in prs:
                if pr["head"] == head:
                    pr["merged_head"] = sha
                    write_json(p, prs)
                    return
        raise QueueError(f"no PR from {head}")

    def pr_merge(self, repo, head):
        for pr in read_json(self._dir(repo) / "prs.json", []) or []:
            if pr["head"] == head and pr.get("merged_head"):
                return {"merged": True, "head": pr["merged_head"]}
        return {}

    def ensure_labels(self, repo):
        self._dir(repo).mkdir(parents=True, exist_ok=True)


def make_queue(cfg, fresh_s: float = 0) -> Queue:
    """`fresh_s`: for read-only views (work status, the dashboard), a listing this machine made that recently is reused."""
    if cfg.queue_backend == "file":
        return FileQueue(cfg.queue_path or cfg.home / "queue")
    return GitHubQueue(cache_dir=cfg.home / "cache", fresh_s=fresh_s)

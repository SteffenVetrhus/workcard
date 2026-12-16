"""2026-11-27, issue #100: GitHub's rate limit ran out and a rate-limit error crashed runs.

One GitHub account serves every machine, reviewer and session: 5,000 GraphQL points an hour and, separately, 5,000 REST
requests. The GraphQL budget ran out on 7 Nov and again on 27 Nov 06:00-07:46 UTC; six runs ended `blocked: tooling` on
"QueueError: gh issue edit/view failed: GraphQL: API rate limit already exceeded" (`_gh` tried a rate limit twice, 2 s
and 4 s apart, then raised), and each needed a person's retry. The board listing already came from a cached REST
listing for callers with a cache dir; every `gh issue view/edit/comment` and every `gh pr view` poll (PR approvals each
tick, merges every two minutes) still spent GraphQL points. Now issue reads and writes and the PR polls are REST, and
conditional; a rate limit is waited out until GitHub's reset and the call continues; a low budget slows polling down
and is said once per machine.

No test here talks to GitHub: `gh` is a stand-in (FakeGitHub) that answers the REST calls Workcard makes."""
import json
import subprocess
import sys
import time

import pytest

from workcard import approval
from workcard import queue as queue_mod
from workcard.control import ControlRepo
from workcard.queue import GitHubQueue, QueueError
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker

REPO = "acme/app"
RATE_ERR = "GraphQL: API rate limit already exceeded for user ID 1."
REST_RATE_ERR = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"


def http(body, status="200 OK", etag=None):
    head = f"HTTP/2.0 {status}\r\n" + (f"Etag: {etag}\r\n" if etag else "")
    return head + "\r\n" + (body if isinstance(body, str) else json.dumps(body))


class FakeGitHub:
    """Issues, labels, comments and PRs as GitHub's REST API answers them through `gh api -i`, plus `gh pr create`.
    `fail(args) -> stderr or None` injects refusals; `remaining`/`reset` is what `gh api rate_limit` says."""

    def __init__(self, fail=None, graphql_left=5000, core_left=5000, reset=None):
        self.issues: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self.calls: list[list[str]] = []
        self.fail = fail
        self.version = 1
        self.left = {"graphql": graphql_left, "core": core_left}
        self.reset = reset or int(time.time()) + 1800
        self.prs: list[dict] = []

    def add(self, title, body, labels):
        n = max(self.issues, default=0) + 1
        self.issues[n] = {"number": n, "title": title, "body": body, "state": "open", "milestone": None,
                          "labels": [{"name": l} for l in labels], "updated_at": "2026-11-27T06:00:00Z"}
        return n

    def _touch(self, n):
        self.version += 1
        self.issues[n]["updated_at"] = f"2026-11-27T06:{self.version % 60:02d}:00Z"

    def __call__(self, cmd, input=None, check=False, timeout=None, **kw):
        args = list(cmd[1:])
        self.calls.append(args)
        if args == ["api", "rate_limit"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"resources": {
                k: {"limit": 5000, "remaining": v, "reset": self.reset, "used": 5000 - v}
                for k, v in self.left.items()}}), "")
        err = self.fail(args) if self.fail else None
        if err:
            return subprocess.CompletedProcess(cmd, 1, "", err)
        if args[:2] == ["label", "create"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if args[:1] == ["pr"]:
            if args[1] == "create":
                self.prs.append({"head": args[args.index("--head") + 1]})
                return subprocess.CompletedProcess(cmd, 0, f"https://github.com/{REPO}/pull/{len(self.prs)}\n", "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        if args[:2] == ["api", "--paginate"]:
            out = "\n".join(json.dumps(i) for i in sorted(self.issues.values(), key=lambda i: i["updated_at"],
                                                          reverse=True))
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if args[:2] == ["api", "-i"] and "-X" not in args:                  # the listing's probe
            etag = f'W/"v{self.version}"'
            if f"If-None-Match: {etag}" in args:
                return subprocess.CompletedProcess(cmd, 1, http("", "304 Not Modified"), "gh: HTTP 304")
            return subprocess.CompletedProcess(cmd, 0, http([], etag=etag), "")
        if args[:3] == ["api", "-i", "-X"]:
            method = args[3]
            path = next(a for a in args[4:] if a.startswith("repos/"))
            body = json.loads(input) if input else {}
            return subprocess.CompletedProcess(cmd, 0, self._rest(method, path, body, args), "")
        return subprocess.CompletedProcess(cmd, 1, "", f"FakeGitHub: unexpected gh {args[:3]}")

    def _rest(self, method, path, body, args):
        parts = path.split("?")[0].split("/")[3:]                         # after repos/<owner>/<repo>
        if parts[0] == "pulls":
            return http([])
        if parts == ["issues"] and method == "POST":
            n = self.add(body["title"], body["body"], body.get("labels") or [])
            return http(self.issues[n])
        n = int(parts[1])
        issue = self.issues[n]
        if len(parts) == 2 and method == "GET":
            etag = f'W/"i{n}-{issue["updated_at"]}-{len(issue["labels"])}"'
            if f"If-None-Match: {etag}" in args:
                return http("", "304 Not Modified")
            return http(issue, etag=etag)
        if len(parts) == 2 and method == "PATCH":
            issue.update({k: v for k, v in body.items() if k in ("body", "state", "title")})
            self._touch(n)
            return http(issue)
        if parts[2] == "labels" and method == "POST":
            have = {l["name"] for l in issue["labels"]}
            issue["labels"] += [{"name": l} for l in body["labels"] if l not in have]
            self._touch(n)
            return http(issue["labels"])
        if parts[2] == "labels" and method == "DELETE":
            from urllib.parse import unquote
            name = unquote(parts[3])
            issue["labels"] = [l for l in issue["labels"] if l["name"] != name]
            self._touch(n)
            return http([])
        if parts[2] == "comments" and method == "POST":
            self.comments.setdefault(n, []).append(body["body"])
            self._touch(n)
            return http({"id": 1})
        raise AssertionError(f"FakeGitHub: unexpected {method} {path}")

    def state(self, n):
        return next((l["name"][3:] for l in self.issues[n]["labels"] if l["name"].startswith("fm:")), None)


@pytest.fixture(autouse=True)
def _fresh_notices(monkeypatch):
    monkeypatch.setattr(queue_mod, "_ANNOUNCED", set())


@pytest.fixture
def no_sleep(monkeypatch):
    from tests.conftest import record_sleeps
    return record_sleeps(monkeypatch)


# -- 1. a rate limit is waited out until GitHub's reset, and the call goes on ----------------------------------------
def test_a_rate_limit_is_waited_out_until_the_reset_and_the_call_continues(monkeypatch, no_sleep, tmp_path):
    reset = int(time.time()) + 600
    refusals = {"n": 0}

    def fail(args):
        if args[:3] == ["api", "-i", "-X"] and args[-3:] == ["repos/acme/app/issues/1/comments", "--input", "-"]:
            refusals["n"] += 1
            return REST_RATE_ERR if refusals["n"] <= 2 else None
    gh = FakeGitHub(fail=fail, core_left=0, reset=reset)
    gh.add("t", "", ["fm:ready"])
    monkeypatch.setattr(queue_mod, "run", gh)
    said = []
    q = GitHubQueue(cache_dir=tmp_path, notice=said.append)
    q.comment(REPO, 1, "Workcard: claimed by lap1")                # no QueueError: it waited twice, then went on
    assert gh.comments[1] == ["Workcard: claimed by lap1"] and refusals["n"] == 3
    waits = [s for s in no_sleep if s > 30]
    assert len(waits) == 2 and all(abs(w - (reset - time.time() + queue_mod.RATE_WAIT_PAD_S)) < 5 for w in waits)
    assert len(said) == 1 and "REST rate limit is used up; waiting until" in said[0] and " UTC (10 min)" in said[0]
    # the old behaviour: two quick retries (2 s, 4 s), then the error that blocked six runs
    assert not [s for s in no_sleep if s in (2, 4)]


def test_a_rate_limit_that_outlasts_the_bound_still_raises(monkeypatch, no_sleep):
    gh = FakeGitHub(fail=lambda a: RATE_ERR if a[:2] == ["pr", "create"] else None, graphql_left=0,
                    reset=int(time.time()) + 4 * 3600)                # a reset further off than RATE_WAIT_MAX_S
    monkeypatch.setattr(queue_mod, "run", gh)
    with pytest.raises(QueueError, match="rate limit"):
        GitHubQueue().open_pr(REPO, "fm/x", "main", "t", "b")
    assert no_sleep == []


def test_a_secondary_limit_waits_a_minute(monkeypatch, no_sleep):
    seen = {"n": 0}

    def fail(a):
        if a[:2] == ["pr", "create"]:
            seen["n"] += 1
            return "You have exceeded a secondary rate limit" if seen["n"] == 1 else None
    monkeypatch.setattr(queue_mod, "run", FakeGitHub(fail=fail))      # budgets not spent: GitHub's secondary limit
    assert GitHubQueue().open_pr(REPO, "fm/x", "main", "t", "b").endswith("/pull/1")
    assert no_sleep == [queue_mod.SECONDARY_WAIT_S]


# -- 2. the whole run: rate-limited twice, the card is not blocked ----------------------------------------------------
# Not marked slow (real git, about 15 s): it is the one test of the whole path, so the default suite runs it.
def test_a_run_rate_limited_twice_finishes_and_is_not_blocked(env, monkeypatch, no_sleep, tmp_path):
    """The 27 Nov runs: the claim's label change met the spent GraphQL budget and the run ended `blocked: tooling`.
    Here the claim's label change (and its comment) are refused twice for the rate limit; the run goes on to verified."""
    refused = {"labels": 0, "comments": 0}

    def fail(args):
        if args[:3] != ["api", "-i", "-X"] or args[3] != "POST":
            return None
        for kind in ("labels", "comments"):
            if args[4].endswith(f"/{kind}") and refused[kind] < 2:
                refused[kind] += 1
                return REST_RATE_ERR
    gh = FakeGitHub(fail=fail, core_left=0, reset=int(time.time()) + 300)
    monkeypatch.setattr(queue_mod, "run", gh)
    n = gh.add("quest giver", render_body(TaskCard(goal="write giver.txt", acceptance=["true"],
                                                   scope={"paths": ["giver.txt"]})), ["fm:ready"])
    log = []
    cfg = env["make_cfg"]("lap1")
    w = Worker(cfg, queue=GitHubQueue(cache_dir=tmp_path / "cache"), log=log.append)
    approval.record(w.control, w.queue.list(REPO, "ready"), "test")
    w.serve(once=True)
    rec = ControlRepo(env["make_cfg"]("observer"))
    rec.refresh()
    task = rec.task(f"{REPO}#{n}")
    assert refused == {"labels": 2, "comments": 2}
    assert task["state"] == "verified" and not task.get("tooling"), task
    assert gh.state(n) == "verified"
    assert any("claimed by" in c for c in gh.comments[n])
    assert sum("rate limit is used up; waiting until" in line for line in log) == 1   # said once, in worker.log
    assert not any("blocked" in line for line in log)


# -- 3. no caller lists the board through GraphQL, with or without a cache dir ----------------------------------------
@pytest.mark.parametrize("cached", [False, True])
def test_no_caller_lists_the_board_through_graphql(monkeypatch, tmp_path, cached):
    gh = FakeGitHub()
    for t in ("one", "two"):
        gh.add(t, "", ["fm:ready"])
    monkeypatch.setattr(queue_mod, "run", gh)
    q = GitHubQueue(cache_dir=tmp_path if cached else None)          # GitHubQueue() was a full `gh issue list` per call
    assert [i.number for i in q.list(REPO)] == [2, 1]
    before = len(gh.calls)
    assert [i.number for i in q.list(REPO, "ready")] == [2, 1]
    second = [c for c in gh.calls[before:] if c != ["api", "rate_limit"]]
    assert len(second) == 1 and any(a.startswith("If-None-Match") for a in second[0])   # one probe, answered 304: free
    assert q.get(REPO, 1).title == "one"
    q.get(REPO, 1)                                                     # again: a conditional request, 304
    q.set_state(REPO, 1, "claimed")
    q.comment(REPO, 1, "hi")
    q.edit_body(REPO, 1, "new body")
    assert q.get(REPO, 1).state == "claimed" and q.get(REPO, 1).body == "new body"
    assert not [c for c in gh.calls if c[:1] in (["issue"], ["pr"])]   # nothing spent GraphQL
    gets = [c for c in gh.calls if c[:4] == ["api", "-i", "-X", "GET"] and c[-1] == f"repos/{REPO}/issues/1"]
    assert any(a.startswith("If-None-Match") for c in gets[1:2] for a in c)


def test_a_failed_rest_listing_reuses_the_last_one_instead_of_graphql(monkeypatch, tmp_path):
    gh = FakeGitHub()
    gh.add("one", "", ["fm:ready"])
    monkeypatch.setattr(queue_mod, "run", gh)
    q = GitHubQueue(cache_dir=tmp_path)
    assert len(q.list(REPO)) == 1
    gh.fail = lambda a: "HTTP 404: Not Found" if a[:2] == ["api", "-i"] and "-X" not in a else None
    assert len(GitHubQueue(cache_dir=tmp_path).list(REPO)) == 1
    assert not [c for c in gh.calls if c[:2] == ["issue", "list"]]


def test_the_shared_cache_survives_writers_racing(tmp_path):
    """Two processes writing the listing at once shared one temporary file name; the loser's os.replace failed and its
    listing fell back to a full GraphQL `gh issue list`. Each writer has its own temporary file now."""
    import threading
    target = tmp_path / "issues-acme__app.json"
    errors = []

    def write(i):
        try:
            for k in range(30):
                queue_mod._write_shared(target, {"writer": i, "k": k, "rows": {str(n): n for n in range(200)}})
        except OSError as e:
            errors.append(e)
    ts = [threading.Thread(target=write, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == [] and json.loads(target.read_text(encoding="utf-8"))["k"] == 29
    assert not list(tmp_path.glob("*.tmp"))


# -- 4. a low budget slows polling down, said once per machine --------------------------------------------------------
def test_a_low_budget_slows_polling_and_is_said_once_per_machine(monkeypatch, tmp_path, capsys):
    gh = FakeGitHub(graphql_left=120)                                  # 2.4 % of 5,000 left
    gh.add("one", "", ["fm:ready"])
    monkeypatch.setattr(queue_mod, "run", gh)
    said = []
    worker_q = GitHubQueue(cache_dir=tmp_path, notice=said.append)
    worker_q.list(REPO)                                                # the first listing
    gh.version += 1                                                    # the board changed since
    probes = lambda: [c for c in gh.calls if c[:2] == ["api", "-i"] and "-X" not in c]
    n = len(probes())
    for _ in range(5):                                                 # five polls within LOW_BUDGET_POLL_S
        worker_q.list(REPO)
        worker_q.pr_approvals(REPO, "fm/acme/app/1/g1")
    assert len(probes()) == n                                          # served from the listing it has
    pulls = [c for c in gh.calls if "-X" in c and "/pulls?" in c[-1]]
    assert len(pulls) == 1                                             # the PR poll asked GitHub once
    monkeypatch.setattr(queue_mod, "_ANNOUNCED", set())                # another process on this machine (work status)
    GitHubQueue(cache_dir=tmp_path).list(REPO)
    assert len(said) == 1 and "GraphQL budget is low (120 of 5000 left" in said[0]
    assert "budget is low" not in capsys.readouterr().err
    assert sum(c == ["api", "rate_limit"] for c in gh.calls) == 1      # asked once per RATE_CHECK_S, shared
    # once the budget is back, polling is as before
    gh.left["graphql"] = 4000
    monkeypatch.setattr(queue_mod.time, "time", lambda t=time.time() + queue_mod.RATE_CHECK_S + 1: t)
    worker_q.list(REPO)
    assert len(probes()) == n + 1


def test_the_worker_says_githubs_waits_in_its_own_log(env):
    log = []
    w = Worker(env["make_cfg"]("lap1"), queue=GitHubQueue(), log=log.append)
    w.queue.notice("GitHub's GraphQL rate limit is used up; waiting until 07:46 UTC")
    assert log and log[0].endswith("waiting until 07:46 UTC") and "[lap1]" in log[0]
    assert sys.modules["workcard.queue"].RATE_WAIT_MAX_S >= 3600     # a whole window: the wait never ends in a raise

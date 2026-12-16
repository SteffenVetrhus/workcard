"""2026-11-26 audit, the flow findings: where a card stopped for a person, or a machine stood idle, with nobody at
the desk for a weekend.

1. A transient failure is retried by Workcard (finding 2).
2. The control clone cannot lock itself out, and a finished run is not thrown away (finding 9).
3. A parked card does not hold a group against unrelated cards (finding 7).
4. A dependent card starts on its dependency's accepted commit (finding 6).
5. The dispatch loop does not stand still while a review runs (finding 5).
6. `[merge] on_red = "fix_card"`: a red main files a fix card and the board keeps building (finding 8)."""
import subprocess
import sys
import threading
import time
from datetime import timedelta

import pytest

from workcard import approval, config, mergeq, state, studio
from workcard import queue as queue_mod
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue, GitHubQueue, QueueError
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.util import iso, now, read_json, write_json
from workcard.worker import Running, Worker
from tests.test_studio_assets import LocalControl

REPO = "acme/app"


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg(REPO)],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def card(q, title, state_="ready", **fields):
    fields.setdefault("goal", f"write the {title} for the quest log")
    fields.setdefault("acceptance", ["true"])
    n = q.create(REPO, title, render_body(TaskCard(**fields)), [f"fm:{state_}"])
    return q.get(REPO, n)


def set_task(ctl, n, st, **extra):
    rec = state.read(ctl.root, f"{REPO}#{n}")
    rec.update(state=st, generation=extra.pop("generation", 1), **extra)
    state.write(ctl.root, rec, f"set {st}")
    return rec


def ago(seconds):
    return iso(now() - timedelta(seconds=seconds))


# -- 1. transient failures ---------------------------------------------------------------------------------------------
def test_githubs_something_went_wrong_is_tried_again_and_a_real_refusal_is_not(monkeypatch):
    calls = []
    answers = [(1, "", "GraphQL: Something went wrong while executing your query on 2026-11-25T15:55:01Z. Please include "
                       "`C0DE:1234` when reporting this issue."), (0, "ok\n", "")]

    def fake_run(cmd, **kw):
        calls.append(cmd)
        rc, out, err = answers[min(len(calls) - 1, len(answers) - 1)]
        return subprocess.CompletedProcess(cmd, rc, out, err)
    monkeypatch.setattr(queue_mod, "run", fake_run)
    monkeypatch.setattr(queue_mod.time, "sleep", lambda s: None)
    assert GitHubQueue()._gh("issue", "edit", "1553") == "ok\n" and len(calls) == 2
    calls.clear()
    answers[:] = [(1, "", "GraphQL: Could not resolve to an Issue with the number of 99999. (repository.issue)")]
    with pytest.raises(QueueError):
        GitHubQueue()._gh("issue", "edit", "99999")
    assert len(calls) == 1                                    # not found is an answer, not a hiccup
    for text in ("HTTP 502: Bad Gateway", "Post \"https://api.github.com/graphql\": net/http: TLS handshake timeout",
                 "was submitted too quickly", "dial tcp: lookup api.github.com: no such host"):
        assert any(t in text.lower() for t in queue_mod.TRANSIENT), text
    for text in ("HTTP 404: Not Found", "HTTP 403: Resource not accessible by integration", "label 'fm:x' not found"):
        assert not any(t in text.lower() for t in queue_mod.TRANSIENT), text


def test_a_tooling_block_is_retried_by_itself_after_a_wait_and_only_so_often(world):
    cfg, q, ctl, w = world
    crash = {"kind": "crash", "refusals": [], "reason": "QueueError: gh issue edit failed"}
    fresh, rested, spent, base = (card(q, t, state_="blocked") for t in ("fresh", "rested", "spent", "base"))
    set_task(ctl, 1, "blocked", tooling={**crash, "at": iso()}, tooling_streak=1, blocked_reason="blocked: tooling: x")
    set_task(ctl, 2, "blocked", tooling={**crash, "at": ago(400)}, tooling_streak=2, blocked_reason="blocked: tooling: x",
             failed_checks=None)
    set_task(ctl, 3, "blocked", tooling={**crash, "at": ago(4000)}, tooling_streak=3, blocked_reason="blocked: tooling: x")
    set_task(ctl, 4, "blocked", tooling={"kind": "preflight", "reason": "red base", "at": ago(4000)}, tooling_streak=0)
    w._retry_tooling(REPO, q.list(REPO))
    assert [ctl.task(f"{REPO}#{n}")["state"] for n in (1, 2, 3, 4)] == ["blocked", "ready", "blocked", "blocked"]
    assert [q.get(REPO, n).state for n in (1, 2, 3, 4)] == ["blocked", "ready", "blocked", "blocked"]
    rec = ctl.task(f"{REPO}#2")
    assert rec["tooling"] is None and rec["tooling_streak"] == 2 and "blocked_reason" not in rec   # the streak is the bound
    assert rec["retried_by"] == "foreman:tooling" and rec["tooling_retry"]["n"] == 2
    assert any("automatic retry 2 of 2" in c for c in q.comments(REPO, 2))
    assert not q.comments(REPO, 1) and not q.comments(REPO, 3)
    # the third block in a row is past the retries: it is the lead's and the director's, not retried again
    assert state.tooling_retries_spent(ctl.task(f"{REPO}#3"), config.tooling_retries(cfg))
    assert not state.tooling_retries_spent(ctl.task(f"{REPO}#1"), config.tooling_retries(cfg))
    w._retry_tooling(REPO, q.list(REPO))                      # a second pass changes nothing
    assert len(q.comments(REPO, 2)) == 1
    cfg.defaults = {"tooling_retries": 0}                     # turned off: nothing is retried, everything is triaged
    set_task(ctl, 1, "blocked", tooling={**crash, "at": ago(4000)}, tooling_streak=1)
    w._retry_tooling(REPO, q.list(REPO))
    assert ctl.task(f"{REPO}#1")["state"] == "blocked" and state.tooling_retries_spent(ctl.task(f"{REPO}#1"), 0)
    cfg.defaults = {"tooling_retries": "many", "tooling_retry_minutes": "soon"}
    assert config.tooling_retries(cfg) == 2 and config.tooling_retry_seconds(cfg) == 300.0


def test_submit_stamps_a_tooling_block_and_counts_the_run_of_them(world):
    cfg, q, ctl, w = world
    key = f"{REPO}#1"
    for n in (1, 2):
        gen = ctl.claim(key, f"run{n}", "fake")
        assert gen == n
        assert ctl.submit(key, f"run{n}", gen, None, "blocked", {"tooling": {"kind": "agent-exit", "reason": "x", "refusals": []}})
        rec = ctl.task(key)
        assert rec["tooling_streak"] == n and rec["tooling"]["at"]
        assert not state.tooling_retry_due(rec, 2, 300) and state.tooling_retry_due(rec, 2, 0)
        set_task(ctl, 1, "ready", generation=n)
    gen = ctl.claim(key, "run3", "fake")
    assert ctl.submit(key, "run3", gen, None, "blocked", {"failed_checks": ["true"]})
    rec = ctl.task(key)
    assert rec["tooling_streak"] == 0 and not state.tooling_retry_due(rec, 2, 0)   # a card's own failure is never retried here


@pytest.mark.slow
def test_a_github_error_at_claim_time_does_not_end_the_run(env):
    from tests.test_studio_teams import file_task, run_once

    class Hiccup(FileQueue):
        failed = 0

        def set_state(self, repo, number, st):
            if st == "claimed" and not self.failed:
                self.failed += 1
                raise QueueError("gh issue edit failed: GraphQL: Something went wrong while executing your query")
            return super().set_state(repo, number, st)
    q, logs = Hiccup(env["qdir"]), []
    w = Worker(env["make_cfg"]("lap1"), queue=q, log=logs.append)
    file_task(q, "quests/lantern.txt")
    run_once(w)
    assert q.failed == 1 and any("could not publish the claim" in m for m in logs)
    assert w.control.task("acme/app#1")["state"] == "verified" and q.get(REPO, 1).state == "verified", logs


@pytest.mark.slow
def test_a_crashed_run_is_retried_by_foreman_and_only_then_triaged_by_the_lead(env):
    from tests.test_studio_teams import file_task, run_once, triage_worker
    w, logs = triage_worker(env, "retry"), []
    w._log = logs.append
    w.cfg.defaults = {**w.cfg.defaults, "tooling_retries": 1, "tooling_retry_minutes": 0}
    file_task(w.queue, "quests/lantern.txt")

    def boom(*a, **k):
        raise QueueError("gh issue comment failed: GraphQL: Something went wrong while executing your query")
    w._run_agent = boom
    run_once(w)                                               # the crash: blocked for tooling, nobody triages it yet
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and rec["tooling"]["kind"] == "crash" and rec["tooling_streak"] == 1
    assert not rec.get("triage")
    run_once(w)                                               # the next pass sends it again, with nobody asked
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "ready" and rec["retried_by"] == "foreman:tooling" and w.queue.get(REPO, 1).state == "ready"
    run_once(w)                                               # it crashes again: the retries are spent, the lead triages
    rec = w.control.task("acme/app#1")
    assert rec["tooling_streak"] == 2 and [t["action"] for t in rec.get("triage") or []] == ["retry"], logs[-12:]
    assert rec["triage"][0]["by"] == "lead:quests" and rec["state"] == "ready"
    run_once(w)                                               # nothing retries it for tooling a second time by itself
    assert len([c for c in w.queue.comments(REPO, 1) if "automatic retry" in c]) == 1


# -- 2. the control clone cannot lock itself out -----------------------------------------------------------------------
def test_the_lock_a_killed_git_leaves_is_removed_at_once_and_an_old_one_within_two_minutes(world, monkeypatch):
    import os
    from workcard import control as control_mod
    cfg, q, ctl, w = world
    lock = ctl.root / ".git" / "index.lock"
    lock.parent.mkdir(parents=True)
    monkeypatch.setattr(control_mod, "git_running_in", lambda folder, index_only=False: False)

    def killed(cmd, **kw):                                    # what util.run raises once it has killed a command
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(control_mod, "run", killed)
    lock.write_text("")
    with pytest.raises(subprocess.TimeoutExpired):
        ctl._git("fetch", "-q", "origin")                     # outside the clone's lock: not ours to judge
    assert lock.exists()
    with ctl._locked():
        with pytest.raises(subprocess.TimeoutExpired):
            ctl._git("reset", "-q", "--hard", "origin/main")  # 2026-11-24: the command that left the lock
        assert not lock.exists() and ctl.removed_locks == 1
    # a git that still runs in the clone keeps its lock
    monkeypatch.setattr(control_mod, "git_running_in", lambda folder, index_only=False: True)
    monkeypatch.setattr(control_mod.time, "sleep", lambda s: None)
    lock.write_text("")
    with ctl._locked():
        with pytest.raises(subprocess.TimeoutExpired):
            ctl._git("status")
    assert lock.exists()
    # a lock left by a worker that was killed outright: gone well before a lease (600 s) runs out
    monkeypatch.setattr(control_mod, "git_running_in", lambda folder, index_only=False: False)
    assert control_mod.STALE_INDEX_LOCK_MIN * 60 <= cfg.lease_ttl_seconds / 4
    os.utime(lock, (time.time() - 60, time.time() - 60))
    assert ctl.clear_stale_index_lock() is False and lock.exists()            # a minute old: a git may just have started
    os.utime(lock, (time.time() - 150, time.time() - 150))
    assert ctl.clear_stale_index_lock() is True and not lock.exists()


def test_a_fetch_beside_the_transaction_does_not_keep_a_dead_index_lock(tmp_path, monkeypatch):
    import psutil
    from workcard import control as control_mod

    class P:
        def __init__(self, name, cmdline):
            self.info, self._cmd = {"name": name}, cmdline

        def cwd(self):
            return str(tmp_path)

        def cmdline(self):
            return self._cmd
    procs = [P("git.exe", ["git", "fetch", "-q", "origin"]), P("git-remote-https.exe", ["git-remote-https", "origin", "u"])]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: procs)
    assert control_mod.git_running_in(tmp_path) is True
    assert control_mod.git_running_in(tmp_path, index_only=True) is False
    procs.append(P("git.exe", ["git", "commit", "-q", "-m", "x"]))
    assert control_mod.git_running_in(tmp_path, index_only=True) is True


def test_submit_keeps_a_finished_run_and_tries_until_the_lease_is_nearly_over(world, monkeypatch):
    from tests.conftest import record_sleeps
    cfg, q, ctl, w = world
    issue = card(q, "journal")
    calls, logs = [], []
    w._log = logs.append
    slept = record_sleeps(monkeypatch)
    fail = {"n": 9}

    def submit(key, run_id, generation, run_dir, new_state, fields, spend, extra=None):
        calls.append(new_state)
        if len(calls) <= fail["n"]:
            raise RuntimeError("fatal: Unable to create '.git/index.lock': File exists.")
        return True
    monkeypatch.setattr(ctl, "submit", submit)
    r = Running(issue.key, "run1", "fake", "agent", REPO, [], True)
    assert w._submit(issue, r, None, "verified", {}) is True and r.submitted          # the tenth try lands it
    assert len(calls) == 10 and slept == [5, 10, 15, 20, 25, 30, 30, 30, 30]
    assert any("the finished run is kept" in m for m in logs)
    # a control repo that never answers: it gives up before the lease (600 s) ends, never sooner than three tries
    calls.clear(), slept.clear()
    fail["n"] = 10 ** 6
    r = Running(issue.key, "run2", "fake", "agent", REPO, [], True)
    assert w._submit(issue, r, None, "verified", {}) is None and not r.submitted
    assert 480 <= sum(slept) <= cfg.lease_ttl_seconds - 60 and len(calls) > 15
    calls.clear(), slept.clear()
    r = Running(issue.key, "run3", "fake", "agent", REPO, [], True)
    r.lost = True                                             # the heartbeat said the lease is gone: three tries, as before
    assert w._submit(issue, r, None, "blocked", {}) is None and len(calls) == 3


# -- 3. a parked card does not hold its group ---------------------------------------------------------------------------
def hold(ctl, n, st, **extra):
    extra.setdefault("holds", {"exclusive": ["Assets/Scenes/Marsh.unity"], "groups": ["content-generator"]})
    return set_task(ctl, n, st, **extra)


def claims(ctl, n, **kw):
    """Whether card `n` may be claimed now (and gives the claim back, so the next question starts clean)."""
    key = f"{REPO}#{n}"
    gen = ctl.claim(key, f"r{n}-{time.monotonic_ns()}", "fake", **kw)
    if gen:
        ctl.force_release(key)
    return bool(gen)


def test_a_blocked_card_holds_nothing_and_one_handed_to_the_owner_frees_its_group(world):
    cfg, q, ctl, w = world
    cfg.teams = {"content": {"paths": ["content/**"], "lead": "fake", "accept": "medium"}}
    sha = "a" * 40
    group, scene = {"groups": ["content-generator"]}, {"scope": ["Assets/Scenes/**"]}
    # blocked: no commit is on its way to main, so it reserves nothing (#1695, handed to the owner at 16:04 UTC)
    hold(ctl, 1, "blocked", director=[{"action": "owner", "note": "memory.md is in no team's paths", "generation": 1}])
    assert claims(ctl, 2, **group) and claims(ctl, 3, **scene)
    assert state.live_holds(ctl.task(f"{REPO}#1")) == {"exclusive": [], "groups": []}
    # claimed, and verified with its reviews running: the commit is a live candidate, everything stays reserved
    hold(ctl, 1, "claimed")
    assert not claims(ctl, 2, **group) and "content-generator is held by acme/app#1 (claimed)" in ctl.last_refusal
    verified = {"verified": {"sha": sha}, "team": "content", "risk": {"tier": "low"}}
    hold(ctl, 1, "verified", **verified, review_dispatch={"independent": {"sha": sha, "attempts": 2, "open": True}})
    assert not claims(ctl, 2, **group) and not claims(ctl, 3, **scene)
    # ... until its review has used up its attempts and nothing sends it again: the wait has no end, the group is free.
    # Its exclusive paths stay: a second change to a file that does not merge would throw one of the two away.
    stopped = {"independent": {"sha": sha, "attempts": 3, "open": False, "stopped": {"at": iso(), "by": "lap1"}}}
    hold(ctl, 1, "verified", **verified, review_dispatch=stopped)
    assert claims(ctl, 2, **group)
    assert not claims(ctl, 3, **scene) and "exclusive paths held by acme/app#1 (verified)" in ctl.last_refusal
    assert "review used up its attempts" in studio.handed_to_person(cfg, ctl.task(f"{REPO}#1"))
    # sent again (the director's review-again, or a person's): it is a candidate once more and holds again
    assert ctl.review_again(f"{REPO}#1", "independent", "director-agent:fake") == ["independent"]
    assert not claims(ctl, 2, **group)
    # a stop that belongs to an older commit, or a role that has since given its verdict, parks nothing
    hold(ctl, 1, "verified", **verified, review_dispatch={"independent": {**stopped["independent"], "sha": "b" * 40}})
    assert not claims(ctl, 2, **group)
    hold(ctl, 1, "verified", **verified, review_dispatch=stopped,
         reviews=[{"role": "independent", "sha": sha, "verdict": "pass"}])
    assert not claims(ctl, 2, **group)
    # a risk only a person may sign off waits for that person from the first minute
    hold(ctl, 1, "verified", verified={"sha": sha}, team="content", risk={"tier": "high"}, review_dispatch={}, reviews=[])
    assert claims(ctl, 2, **group) and not claims(ctl, 3, **scene)
    assert studio.handed_to_person(cfg, ctl.task(f"{REPO}#1")) == "only a person may accept its risk"
    # without a studio team nothing changes: verified holds until it is merged, as before
    hold(ctl, 1, "verified", verified={"sha": sha}, team=None, risk={"tier": "high"})
    assert not claims(ctl, 2, **group)


def test_an_accepted_card_holds_until_it_lands_unless_its_merge_needs_a_person(world):
    cfg, q, ctl, w = world
    group, scene = {"groups": ["content-generator"]}, {"scope": ["Assets/Scenes/**"]}
    hold(ctl, 1, "accepted", accepted={"sha": "a" * 40, "by": "lead:content"})
    assert not claims(ctl, 2, **group) and not claims(ctl, 3, **scene)       # next in the queue: start from a base that has it
    hold(ctl, 1, "accepted", accepted={"sha": "a" * 40, "by": "lead:content"},
         merge_failure={"kind": "checks", "detail": "x", "fix": f"{REPO}#9"})
    assert not claims(ctl, 2, **group)                                       # its fix task is on the way: still moving
    hold(ctl, 1, "accepted", accepted={"sha": "a" * 40, "by": "lead:content"},
         merge_failure={"kind": "conflict", "detail": "x", "needs_person": "rebased 3 times and still does not merge"})
    assert claims(ctl, 2, **group) and not claims(ctl, 3, **scene)
    hold(ctl, 1, "merged")
    assert claims(ctl, 3, **scene)


def test_fm_why_names_the_same_holds_the_claim_enforces(world):
    from workcard import why
    cfg, q, ctl, w = world
    waiting = parse_card(card(q, "generator pass", groups=["content-generator"], scope={"paths": ["content/**"]}).body)
    for st, said in (("blocked", False), ("claimed", True)):
        other = hold(ctl, 2, st)
        found = why.reasons(cfg, f"{REPO}#1", "ready", waiting, ctl.task(f"{REPO}#1"), [other], [], [])
        assert any("group content-generator is held by acme/app#2" in text for _, text in found) is said, (st, found)


# -- 4. a dependent card starts on its dependency's accepted commit ----------------------------------------------------
A, B, C = f"{REPO}#1", f"{REPO}#2", f"{REPO}#3"
SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40


def accepted(ctl, n, sha, **extra):
    return set_task(ctl, n, "accepted", accepted={"sha": sha, "by": "lead:engine", "at": iso()},
                    verified={"sha": sha, "run_id": f"run{n}"}, **extra)


def test_a_dependent_is_released_once_its_dependency_is_accepted_not_only_once_it_is_merged(world):
    cfg, q, ctl, w = world
    cfg.merge = {"queue": True}
    card(q, "wire events")
    after = card(q, "quest log", depends_on=[1])
    c = parse_card(after.body)
    set_task(ctl, 1, "verified", verified={"sha": SHA_A})
    assert w._waiting_for(after, c) == "Waiting for #1 to be accepted or merged."       # verified is not decided yet
    accepted(ctl, 1, SHA_A)
    assert w._waiting_for(after, c) == ""
    assert w._early_deps(after, c) == [(A, {"key": A, "sha": SHA_A, "run_id": "run1"})]
    # ... and it still waits for the landing where building on it would not be safe, or the team turned it off
    accepted(ctl, 1, SHA_A, merge_failure={"kind": "conflict", "detail": "conflict in quests.json", "fix": f"{REPO}#9"})
    assert "to land on main" in w._waiting_for(after, c) and "merge failed: conflict in quests.json" in w._waiting_for(after, c)
    accepted(ctl, 1, SHA_A, merge_failure=None)
    set_task(ctl, 2, None, generation=0, land_first={"why": "it does not merge cleanly"})
    assert "to land on main" in w._waiting_for(after, c) and w._early_deps(after, c) == []
    set_task(ctl, 2, None, generation=0, land_first=None)
    cfg.merge = {"queue": True, "start_on_accepted": False}
    assert "to land on main" in w._waiting_for(after, c)
    cfg.merge = {"queue": True}
    # a card that names its own start (`base_from`) never took the branch head and is not touched
    pinned = card(q, "pinned start", depends_on=[1], base_from=1)
    assert w._early_deps(pinned, parse_card(pinned.body)) == []
    # a dependency a correction superseded stands for its correction's accepted commit
    set_task(ctl, 1, "superseded", superseded_by=f"{REPO}#4")
    accepted(ctl, 4, SHA_C)
    assert w._early_deps(after, c) == [(A, {"key": f"{REPO}#4", "sha": SHA_C, "run_id": "run4"})]
    set_task(ctl, 4, "merged", accepted={"sha": SHA_C})
    assert w._early_deps(after, c) == [] and w._waiting_for(after, c) == ""               # landed: the branch head has it
    assert mergeq.merge_problems({"start_on_accepted": "yes"}) == ["[merge] start_on_accepted must be true or false"]
    assert mergeq.merge_problems({"start_on_accepted": False}) == []


def test_the_accepted_dependency_does_not_hold_its_group_against_the_card_built_on_it(world):
    cfg, q, ctl, w = world
    accepted(ctl, 1, SHA_A, holds={"exclusive": ["Assets/Scenes/Marsh.unity"], "groups": ["realm-migrations"]})
    want = {"scope": ["Assets/Scenes/**"], "groups": ["realm-migrations"]}
    assert not claims(ctl, 2, **want) and "held by acme/app#1 (accepted)" in ctl.last_refusal
    assert claims(ctl, 2, **want, builds_on=[A])              # it starts from that very commit: nothing to collide with
    assert not claims(ctl, 3, **want)                         # an unrelated card still waits for the merge


def test_the_queue_never_merges_a_card_ahead_of_the_accepted_work_it_was_built_on(world):
    cfg, q, ctl, w = world
    cfg.merge = {"queue": True, "max_rebases": 1}
    card(q, "wire events"), card(q, "quest log", depends_on=[1])
    mq = mergeq.MergeQueue(w)
    early = {A: {"sha": SHA_A, "run_id": "run1", "early": True}}
    accepted(ctl, 1, SHA_A)
    accepted(ctl, 2, SHA_B, inputs=early)
    assert [r["key"] for r in mq.pending(REPO)] == [A]
    assert [r["key"] for r in mq.candidates(REPO, "head")] == [A]      # its commit contains #1: #1's own checks come first
    accepted(ctl, 1, SHA_A, merge_failure={"kind": "checks", "detail": "x", "base": "head"})
    assert mq.candidates(REPO, "head") == []                           # #1 failed on the merged result: #2 must not carry it in
    set_task(ctl, 1, "merged", accepted={"sha": SHA_A})
    assert [r["key"] for r in mq.candidates(REPO, "head")] == [B]      # landed: now it merges
    # the dependency will never land as built (cancelled): the dependent is built again, with nobody asked
    accepted(ctl, 1, SHA_A, merge_failure={"kind": "conflict", "detail": "x"})
    assert ctl.cancel(A, "main already holds a newer version")[0]
    assert mq.candidates(REPO, "head") == []
    rec = ctl.task(B)
    assert rec["state"] == "ready" and rec["accepted"] is None and rec["auto_rebuilds"] == 1
    assert rec["rebuilt_by"] == "merge-queue" and rec["rebuilt_for"][0]["now"] is None
    assert q.get(REPO, 2).state == "ready" and any("runs again on what stands now" in c for c in q.comments(REPO, 2))
    # ... a bounded number of times: after that it says so and waits, it is not rebuilt for ever
    accepted(ctl, 2, SHA_B, inputs=early, auto_rebuilds=1)
    assert mq.candidates(REPO, "head") == []
    rec = ctl.task(B)
    assert rec["state"] == "accepted" and "rebuilt 1 times" in rec["merge_failure"]["needs_person"]
    mq.candidates(REPO, "head")
    assert len([c for c in q.comments(REPO, 2) if "waits for a person" in c]) == 1


def test_a_verified_dependent_is_rebuilt_by_itself_when_a_correction_replaces_what_it_was_built_on(world):
    cfg, q, ctl, w = world
    cfg.merge = {"queue": True, "max_rebases": 2}
    card(q, "wire events", state_="accepted")
    dependent = card(q, "quest log", state_="verified", depends_on=[1])
    early = {A: {"sha": SHA_A, "run_id": "run1", "early": True}}
    accepted(ctl, 1, SHA_A)
    set_task(ctl, 2, "verified", verified={"sha": SHA_B}, inputs=early)
    w._rebuild_moved(q.list(REPO))
    assert ctl.task(B)["state"] == "verified"                          # nothing moved: nothing happens
    set_task(ctl, 1, "superseded", superseded_by=C)                    # a correction of #1 was accepted in its place
    accepted(ctl, 3, SHA_C)
    w._rebuild_moved(q.list(REPO))
    rec = ctl.task(B)
    assert rec["state"] == "ready" and rec["auto_rebuilds"] == 1 and rec["rebuilt_by"] == "foreman:dependency-moved"
    assert rec["rebuilt_for"] == [{"key": A, "built_on": SHA_A, "now": SHA_C}]
    assert q.get(REPO, 2).state == "ready"
    assert w._early_deps(q.get(REPO, 2), parse_card(dependent.body))[0][1]["sha"] == SHA_C   # the next run builds on that
    # an ordinary pinned upstream (`after`, `build_on`) is not this rule's: it stays as it was, a mandate's or a person's
    q.set_state(REPO, 2, "verified")
    set_task(ctl, 2, "verified", verified={"sha": SHA_B}, inputs={A: {"sha": SHA_A, "run_id": "run1"}}, auto_rebuilds=0)
    w._rebuild_moved(q.list(REPO))
    assert ctl.task(B)["state"] == "verified"
    set_task(ctl, 2, "verified", verified={"sha": SHA_B}, inputs=early, auto_rebuilds=2)
    w._rebuild_moved(q.list(REPO))
    assert ctl.task(B)["state"] == "verified"                          # the bound: `max_rebases`


def chain(q, check_b="true"):
    a = q.create(REPO, "a", render_body(TaskCard(goal="write quests/a.txt", acceptance=["true"], publish="push",
                                                 scope={"paths": ["quests/**"]})), ["fm:ready"])
    b = q.create(REPO, "b", render_body(TaskCard(goal="write quests/b.txt", acceptance=[check_b], publish="push",
                                                 scope={"paths": ["quests/**"]}, depends_on=[a])), ["fm:ready"])
    return a, b


@pytest.mark.slow
def test_a_dependent_runs_on_main_plus_the_accepted_commit_and_only_its_own_change_is_judged(env):
    from tests.conftest import git
    from tests.test_studio_teams import PY, run_once
    q, logs = FileQueue(env["qdir"]), []
    w = Worker(env["make_cfg"]("lap1"), queue=q, log=logs.append)
    w.cfg.merge = {"queue": True, "accepted_by": []}          # the queue is on, and merges nothing in this test
    both = "import os,sys; sys.exit(not (os.path.exists('quests/a.txt') and os.path.exists('quests/b.txt')))"
    a, b = chain(q, f'"{PY}" -c "{both}"')
    run_once(w)
    ra = w.control.task(A)
    assert ra["state"] == "verified" and w.control.task(B)["state"] in (None, "ready"), logs
    assert w.control.accept(A, ra["verified"]["sha"], "me")[0]
    q.set_state(REPO, a, "accepted")
    run_once(w)
    rb = w.control.task(B)
    assert rb["state"] == "verified", (rb.get("blocked_reason"), logs[-6:])
    assert rb["inputs"] == {A: {"sha": ra["verified"]["sha"], "run_id": ra["verified"]["run_id"], "early": True}}
    code = w._repo_dir(REPO)
    main = git("rev-parse", "origin/main", cwd=code).stdout.strip()
    base, tested = rb["verified"]["base"], rb["verified"]["sha"]
    assert base != main
    assert git("rev-list", "--parents", "-n", "1", base, cwd=code).stdout.split()[1:] == [main, ra["verified"]["sha"]]
    assert git("diff", "--name-only", f"{base}..{tested}", cwd=code).stdout.split() == ["quests/b.txt"]   # what a reviewer reads
    assert any("built on acme/app#1" in m for m in logs)
    assert mergeq.MergeQueue(w)._early_wait({**rb, "state": "accepted"}) == (A, [])       # it waits for #1 to land


@pytest.mark.slow
def test_a_dependency_that_does_not_merge_onto_main_gives_the_run_back_and_the_card_waits_for_the_landing(env):
    from tests.conftest import git
    from tests.test_studio_teams import run_once
    q, logs = FileQueue(env["qdir"]), []
    w = Worker(env["make_cfg"]("lap1"), queue=q, log=logs.append)
    w.cfg.merge = {"queue": True, "accepted_by": []}
    a, b = chain(q)
    run_once(w)
    ra = w.control.task(A)
    assert w.control.accept(A, ra["verified"]["sha"], "me")[0]
    q.set_state(REPO, a, "accepted")
    seed = env.tmp / "direct-push"                            # main moves under it: the same file, written differently
    git("clone", "-q", env["code"], str(seed))
    (seed / "quests").mkdir()
    (seed / "quests" / "a.txt").write_text("someone else's a\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "direct push", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    run_once(w)
    rb = w.control.task(B)
    assert rb["state"] == "ready" and "does not merge cleanly" in rb["land_first"]["why"], logs[-6:]
    assert not rb.get("failures") and state.attempts(rb) == 0                  # not a run, not a block, not counted
    assert q.get(REPO, b).state == "ready" and any("starts once the dependency has landed" in c for c in q.comments(REPO, b))
    issue = q.get(REPO, b)
    assert "to land on main" in w._waiting_for(issue, parse_card(issue.body))
    run_once(w)                                               # no second attempt on any pass
    assert w.control.task(B)["generation"] == rb["generation"] == 1
    assert len([c for c in q.comments(REPO, b) if "starts once the dependency has landed" in c]) == 1


# -- 5. the dispatch loop does not stand still while a review runs -----------------------------------------------------
from tests.test_review_redispatch import env as review_world  # noqa: E402,F401  (a verified card whose review is due)


def second_card(rw):
    """A second verified card with the same review due, next to the fixture's."""
    from tests.test_gap_fixes import add, approved_as_it_ran, set_rec
    add(rw.q, title="another card", state_="verified", team="art")
    key = f"{REPO}#2"
    approved_as_it_ran(rw.ctl, key)
    set_rec(rw.ctl, key, state="verified", generation=1, team="art", risk={"tier": "low"},
            verified={"sha": rw.sha, "branch": "b2", "run_id": "r2", "at": "2026-11-25T10:00:00+00:00"})
    write_json(rw.ctl.root / "runs" / state.key_path(key) / "r2" / "result.json",
               {"tested_sha": rw.sha, "base_sha": rw.base, "run_id": "r2", "stages": [], "risk": {"tier": "low", "reasons": []}})
    return key


def slow_sessions(rw):
    """Every review session waits for `release` before it writes its pass; `started` counts the ones running."""
    import json
    release, started = threading.Event(), []

    def session(adapter, issue, card_, team, wt_, run_dir, prompt, role, run_id, sha_, vendor=None):
        run_dir.mkdir(parents=True, exist_ok=True)
        started.append(issue.key)
        assert release.wait(30)
        (run_dir / "verdict.json").write_text(json.dumps({"verdict": "pass", "note": "looked"}), encoding="utf-8")
        return {}
    rw.w._lead_session = session
    return release, started


def wait_for(condition, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not condition():
        time.sleep(0.02)
    return condition()


def test_a_backfilled_review_runs_beside_the_pass_and_the_pass_returns_at_once(review_world):
    rw = review_world
    w, key = rw.w, f"{REPO}#1"
    release, started = slow_sessions(rw)
    assert w._background_reviews is False                     # a single pass (the tests, --once) still finishes its review
    w._background_reviews = True                              # what serve() sets for the running worker
    t0 = time.monotonic()
    rw.passes()
    assert time.monotonic() - t0 < 10 and wait_for(lambda: started == [key])   # the pass is back while the session runs
    assert list(w._side_alive()) == [key] and rw.disp()["open"] is True
    assert w._hb_busy({}) is True                             # held work: the heartbeat keeps its active rhythm
    rw.passes(n=3)                                            # later passes: claiming goes on, nothing dispatches it twice
    assert started == [key] and rw.disp()["attempts"] == 1
    assert rw.ctl.task(key).get("reviews", []) == []
    release.set()
    assert wait_for(lambda: not w._side_alive())
    (r,) = rw.ctl.task(key)["reviews"]
    assert (r["role"], r["verdict"]) == ("independent", "pass") and rw.disp()["open"] is False
    w.drain()                                                 # nothing left to wait for


def test_reviews_run_one_at_a_time_unless_the_machine_has_review_slots(review_world):
    rw = review_world
    w, one, two = rw.w, f"{REPO}#1", second_card(rw)
    release, started = slow_sessions(rw)
    w._background_reviews = True
    assert "review" not in w.cfg.slots and w._side_room()
    rw.passes(n=2)
    assert wait_for(lambda: len(started) == 1) and len(w._side_alive()) == 1 and not w._side_room()
    waiting = two if started == [one] else one
    assert "review_dispatch" not in rw.ctl.task(waiting)      # the second is not even claimed: another machine may take it
    w.cfg.slots["review"] = 2                                 # `[slots] review = 2`
    rw.passes()
    assert wait_for(lambda: sorted(started) == [one, two]) and len(w._side_alive()) == 2 and not w._side_room()
    with w.mu:
        assert sorted(u["key"] for u in w._slot_users_locked()) == [one, two]
    release.set()
    done = threading.Thread(target=w.drain)                   # a stop waits for the reviews, as it waits for builds
    done.start()
    done.join(30)
    assert not done.is_alive() and not w._side_alive()
    assert all(rw.ctl.task(k)["reviews"][0]["verdict"] == "pass" for k in (one, two))


def test_no_lead_dispatch_is_claimed_for_a_card_this_machine_cannot_review(review_world):
    rw = review_world
    key = f"{REPO}#1"
    rw.cfg.teams = {"art": {"require_reviews": [], "lead": "fake", "accept": "low"}}
    result = rw.ctl.root / "runs" / state.key_path(key) / "r1" / "result.json"
    kept = result.read_text(encoding="utf-8")
    result.unlink()                                           # the run's result is not readable here
    rw.passes(n=2)
    assert "review_dispatch" not in rw.ctl.task(key) and rw.seen["sessions"] == []   # (it sat open for 45 minutes, counted)
    result.write_text(kept, encoding="utf-8")
    rw.script("pass")
    rw.passes()
    assert [(r["role"], r["verdict"]) for r in rw.ctl.task(key)["reviews"]] == [("lead", "pass")]


# -- 6. a red main files a fix card and the board keeps building -------------------------------------------------------
SUITE = "dotnet test server"
RED_OUTPUT = """\\
  Passed Northwind.Sim.Tests.AuraTests.Applies [3 ms]
  Failed Northwind.Sim.Tests.AuraTests.Stacks_Decay [1 s]
  Error Message:
   Assert.Equal() Failure
  Failed Northwind.Realm.Tests.MailTests.Sends [< 1 ms]
Failed!  - Failed:     2, Passed:  1, Skipped:     0, Total:  3, Duration: 1 s
"""
AURA, MAIL = "server/tests/Northwind.Sim.Tests/AuraTests.cs", "server/tests/Northwind.Realm.Tests/MailTests.cs"


def red_main(w, sha="a", tail=RED_OUTPUT, cmd=SUITE):
    bad = {"cmd": cmd, "status": "failed", "failures": None, "tail": tail}
    return mergeq.MainCheck(mergeq.MergeQueue(w))._record(REPO, "main", sha * 40, [bad], bad, "nightly", None)


def merge_clone(cfg, files):
    """The merge queue's clone as the full check leaves it: the base branch checked out, its files tracked."""
    clone = cfg.home / "merge" / REPO.replace("/", "__")
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(clone)], check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=clone, check=True, capture_output=True)
    return clone


def test_fix_card_files_the_main_red_card_ready_scoped_to_the_failing_tests_and_holds_nothing(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_card"}
    merge_clone(cfg, {AURA: "namespace Northwind.Sim.Tests;\\npublic sealed class AuraTests\\n{\\n}\\n",
                      MAIL: "public class MailTests : IClassFixture<Db> { }\\n",
                      "server/src/Sim/Aura.cs": "public class Aura { }  // mentions AuraTests in a comment only\\n",
                      "server/tests/Other/OtherTests.cs": "public class OtherTests { }\\n"})
    work = card(q, "journal", scope={"paths": ["client/journal/**"]})              # 1: ordinary ready work
    approval.record(ctl, [work], "me")
    # main has been red for weeks: every card merged since the last green run is most of the repository
    for n in range(10, 10 + mergeq.FIX_CARD_SUSPECT_MERGES + 1):
        q.create(REPO, f"merged {n}", render_body(TaskCard(goal="x of the old days", acceptance=["true"],
                                                           scope={"paths": [f"area{n}/**"]})), ["fm:merged"])
    merged = [i for i in q.list(REPO) if i.title.startswith("merged")]
    write_json(ctl.root / mergeq.main_path(REPO), {"merges_since": [{"key": i.key, "title": i.title} for i in merged]})
    line = red_main(w)
    issue = next(i for i in q.list(REPO) if i.title.startswith("Main red"))
    assert "RED" in line and issue.key in line
    assert issue.state == "ready" and approval.is_approved(ctl, issue)            # approved and ready, with nobody asked
    assert read_json(ctl.root / "approved" / "acme__app" / f"{issue.number}.json")["by"] == approval.MERGE_QUEUE_APPROVER + REPO
    c = parse_card(issue.body)
    assert c.priority == "P0" and [a.cmd for a in c.acceptance] == [
        f'{SUITE} --filter "FullyQualifiedName~Northwind.Sim.Tests.AuraTests"',
        f'{SUITE} --filter "FullyQualifiedName~Northwind.Realm.Tests.MailTests"']   # never the whole suite
    assert c.scope.paths == [AURA, MAIL]                                          # the failing tests' files, not ten cards' areas
    assert 'on_red = "fix_card"' in issue.body and "Nothing waits for this card" in issue.body
    assert "workers start nothing else" not in issue.body
    # no hold: not on the record, not for a claim, not for a merge
    assert "hold" not in read_json(ctl.root / mergeq.main_path(REPO))["red"]
    assert mergeq.red_hold(cfg, ctl, REPO) is None
    index = {i.number: i for i in q.list(REPO)}
    assert w._red_hold(work, parse_card(work.body), index) is None
    set_task(ctl, 1, "accepted", accepted={"sha": "f" * 40, "by": "lead:engine"})
    assert [r["key"] for r in mergeq.MergeQueue(w).pending(REPO)] == [f"{REPO}#1"]
    # a second red run comments on the open card instead of filing another
    red_main(w, "b")
    assert len([i for i in q.list(REPO) if i.title.startswith("Main red")]) == 1
    assert any("still red" in text for text in q.comments(REPO, issue.number))


def test_fix_card_adds_the_recent_merges_scopes_and_falls_back_when_no_test_can_be_placed(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_card"}
    recent = q.create(REPO, "aura rework", render_body(TaskCard(goal="rework the aura stacking rules", acceptance=["true"],
                                                                scope={"paths": ["server/src/Sim/**"]})), ["fm:merged"])
    approval.record(ctl, [q.get(REPO, recent)], "owner")      # it merged, so it ran, so it was approved: its scope is read there
    write_json(ctl.root / mergeq.main_path(REPO), {"merges_since": [{"key": f"{REPO}#{recent}", "title": "aura rework"}]})
    red_main(w)                                               # no clone to look in: the merged cards' scope, as before
    first = next(i for i in q.list(REPO) if i.title.startswith("Main red"))
    assert first.state == "ready" and parse_card(first.body).scope.paths == ["server/src/Sim/**"]
    assert ctl.cancel(first.key, "replaced")[0]
    merge_clone(cfg, {AURA: "public class AuraTests { }\\n", MAIL: "public class MailTests { }\\n",
                      "tests/test_mail.py": "def test_sends(): pass\\n"})
    red_main(w, "b")                                          # one merge since the last green run: the likely cause joins
    second = [i for i in q.list(REPO) if i.title.startswith("Main red")][-1]
    assert second.key != first.key and parse_card(second.body).scope.paths == [AURA, MAIL, "server/src/Sim/**"]
    assert "what the cards merged since the last green run touched" in second.body
    # pytest ids name their file; a class nothing declares places nothing
    clone = cfg.home / "merge" / "acme__app"
    assert mergeq.failing_test_files(clone, ["tests/test_mail.py::TestSend", "tests/test_gone.py", "Ns.Tests.NoSuchTests"]) == [
        "tests/test_mail.py"]
    assert mergeq.failing_test_files(None, ["tests/test_mail.py"]) == [] and mergeq.failing_test_files(clone / "nowhere", ["x.py"]) == []


def test_fix_card_still_skips_a_red_that_is_the_machines_own(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_card"}
    said = []
    w.notify_main_red = lambda repo, key, base, why: said.append(why)
    docker = RED_OUTPUT + "Cannot connect to the Docker daemon at npipe:////./pipe/docker_engine. Is it running?\\n"
    red_main(w, tail=docker)
    issue = next(i for i in q.list(REPO) if i.title.startswith("Main red"))
    assert issue.state == "proposed" and not (ctl.root / "approved" / "acme__app" / f"{issue.number}.json").exists()
    assert [a.cmd for a in parse_card(issue.body).acceptance] == [SUITE]
    assert '`[merge] on_red = "fix_card"` did not release it' in issue.body and "Docker" in issue.body
    assert said and "Docker" in said[0]                       # the person hears why nothing will fix it


def test_on_red_fix_card_is_a_setting_and_a_misspelling_is_named(world):
    cfg = world[0]
    assert studio.problems({"merge": {"on_red": "fix_card"}}) == []
    assert all(studio.problems({"merge": {"on_red": v}}) == [] for v in mergeq.ON_RED)
    (said,) = studio.problems({"merge": {"on_red": "fixcard"}})
    assert "on_red" in said and "'fix_card'" in said
    cfg.merge = {"on_red": "fix_card"}
    assert mergeq.fix_card(cfg) and not mergeq.fix_first(cfg)


# -- 2026-12-13: the merge lease is kept while a merge runs -----------------------------------------------------------
def _queue_with(renew):
    from types import SimpleNamespace
    control = SimpleNamespace(renew_lease=renew)
    worker = SimpleNamespace(cfg=Config(home="x"), control=control, queue=None, log=lambda m: None)
    return mergeq.MergeQueue(worker)


def test_the_merge_lease_is_renewed_on_its_own_thread_while_the_block_runs():
    """The lease lasts 30 minutes and was renewed only between merges, while one card's checks may run for two
    hours: a second machine took it mid-merge, and both filed fix cards for the same failure."""
    calls = []
    mq = _queue_with(lambda name, ttl: calls.append((name, ttl)) or True)
    with mq.holding("merge/acme__app", every=0.01) as lost:
        deadline = time.monotonic() + 10
        while len(calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(calls) >= 3 and not lost.is_set()
    seen = len(calls)
    time.sleep(0.05)
    assert len(calls) == seen and calls[0] == ("merge/acme__app", mergeq.LEASE_S)       # it stops with the block
    assert mergeq.LEASE_RENEW_S < mergeq.LEASE_S / 2


def test_a_lease_another_machine_took_is_noticed_and_a_control_repo_hiccup_is_not_the_end():
    answers = [RuntimeError("the control repo is away"), True, False]

    def renew(name, ttl):
        a = answers.pop(0) if answers else False
        if isinstance(a, Exception):
            raise a
        return a
    mq = _queue_with(renew)
    with mq.holding("merge/acme__app", every=0.01) as lost:
        assert lost.wait(10)                               # the third renewal says it is no longer ours
    assert mq._lease_lost is lost and not answers

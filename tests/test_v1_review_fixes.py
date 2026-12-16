"""Regression tests for the independent review of v1 (one test per finding or decision)."""
import json
import sys
import time

import pytest

from workcard import accept, state, verify
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard
from tests.test_v1_states import K, ctl, verify_task  # noqa: F401  (fixture)

PY = sys.executable.replace("\\", "/")


def worker_for(ctl, **cfg):
    from tests.test_safety import offline_worker
    w, q = offline_worker(ctl.cfg.home.parent, reviewers=["lead"], **cfg)
    w.control = ctl
    w.cfg.repos = [RepoCfg("acme/game")]
    return w, q


# #2: a label can no longer restart a verified or blocked task
def test_only_ready_tasks_can_be_claimed(ctl):
    verify_task(ctl, K, 1, "r1")
    assert ctl.claim(K, "r2", "claude") == 0 and "verified" in ctl.last_refusal
    ctl.set_task_state(K, "blocked")
    assert ctl.claim(K, "r2", "claude") == 0 and "blocked" in ctl.last_refusal
    assert ctl.set_task_state(K, "ready", expect=("blocked",))          # work retry
    assert ctl.claim(K, "r2", "claude") == 2


def test_orphaned_claimed_label_projects_control_state(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "t", "x", ["fm:claimed"])
    verify_task(ctl, K, 1, "r1")                                       # verified; its claim is gone
    w.reconcile_claimed(force=True)
    assert q.get("acme/game", 1).state == "verified"                   # not "ready" any more
    assert not any("Requeued" in c for c in q.comments("acme/game", 1))


# #7: work release resets the record and frees its groups
def test_force_release_resets_state_and_holds(ctl):
    assert ctl.claim(K, "z1", "claude", groups=["g3"]) == 1
    ctl.force_release(K)
    assert ctl.task(K)["state"] == "ready"
    assert ctl.claim("acme/game#4", "q", "claude", scope=["q/**"], groups=["g3"]) == 1


# #3 + tag before acceptance
def test_acceptance_needs_the_tag_and_an_authenticated_identity(ctl, monkeypatch):
    q = FileQueue(ctl.cfg.queue_path)
    q.create("acme/game", "t", "x", ["fm:verified"])
    verify_task(ctl, K, 1, "r1")
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: "remote rejected (protected)")
    ok, msg = accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "lead")
    assert not ok and "could not create tag" in msg and ctl.task(K)["state"] == "verified"
    monkeypatch.setattr("workcard.accept.shutil.which", lambda name: None)
    with pytest.raises(accept.IdentityError):
        accept.identity(Config(home=ctl.cfg.home, queue_backend="github"))


# #6 decision: done counts only for jobs and parents; superseded follows its correction
def test_done_satisfies_only_jobs_and_parents():
    assert not state.satisfied({"key": K, "state": "done", "kind": "agent"})
    assert state.satisfied({"key": K, "state": "done", "kind": "job"})
    assert state.satisfied({"key": K, "state": "done", "kind": "parent"})
    look = {"acme/game#5": {"key": "acme/game#5", "state": "verified"}}.get
    old = {"key": K, "state": "superseded", "superseded_by": "acme/game#5"}
    assert not state.satisfied(old, look)
    look = {"acme/game#5": {"key": "acme/game#5", "state": "merged"}}.get
    assert state.satisfied(old, look)


# #5 decision: a squash/rebase merge counts when GitHub merged the PR at the accepted head
def test_squash_merge_is_detected_from_the_merge_record(ctl, monkeypatch):
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    w, q = worker_for(ctl)
    q.create("acme/game", "t", "x", ["fm:accepted"])
    verify_task(ctl, K, 1, "r1", sha="f" * 40)
    ctl.accept(K, "f" * 40, "lead")
    branch = state.branch(K, 1)
    q.open_pr("acme/game", branch, "main", "t", "b")
    prs_file = q._dir("acme/game") / "prs.json"
    prs = json.loads(prs_file.read_text())
    prs[0]["merged_head"] = "0" * 40                                    # merged, but not the accepted commit
    prs_file.write_text(json.dumps(prs))
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert ctl.task(K)["state"] == "accepted"
    prs[0]["merged_head"] = "f" * 40
    prs_file.write_text(json.dumps(prs))
    w._last_merge_check.clear()
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert ctl.task(K)["state"] == "merged" and q.get("acme/game", 1).state == "merged"


# #11: a PR that could not be opened is opened later from control state
def test_unpublished_pr_is_retried_by_the_reconciler(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    assert ctl.claim(K, "r1", "claude") == 1
    ctl.submit(K, "r1", 1, None, "verified", {"verified": {"sha": "c" * 40, "branch": state.branch(K, 1), "generation": 1},
                                             "publish": "draft_pr", "published": False, "title": "Boss loot"})
    w.reconcile_states("acme/game", q.list("acme/game"))
    (pr,) = json.loads((q._dir("acme/game") / "prs.json").read_text())
    assert pr["head"] == state.branch(K, 1) and pr["draft"] and "Closes #1" in pr["body"]
    assert ctl.task(K)["published"] is True
    w.reconcile_states("acme/game", q.list("acme/game"))                 # no duplicate
    assert len(json.loads((q._dir("acme/game") / "prs.json").read_text())) == 1


# #8a: declared reports don't invalidate evidence; anything else still does
def test_declared_report_paths_are_not_changes(tmp_path):
    import subprocess
    from workcard.util import run
    git = lambda cwd, *a, check=True: run(["git", *a], cwd=cwd, check=check)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("1")
    for cmd in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"]):
        subprocess.run(["git", *cmd], cwd=tmp_path, check=True)
    sha = git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "junit.xml").write_text("<testsuite/>")
    assert verify.worktree_state(git, tmp_path, sha, ignore=["reports/junit.xml"]) == (True, "")
    (tmp_path / "stray.txt").write_text("x")
    assert not verify.worktree_state(git, tmp_path, sha, ignore=["reports/junit.xml"])[0]


# #14: base must be an exact commit
def test_base_must_be_a_full_sha():
    with pytest.raises(Exception, match="40-character"):
        TaskCard(goal="start from main please", acceptance=["x"], base="main")
    assert TaskCard(goal="start from an exact commit", acceptance=["x"], base="A" * 40).base == "a" * 40


# #10: a worker that cannot heartbeat for a whole lease stops its runs
def test_unreachable_control_repo_stops_runs_after_a_lease(ctl):
    from workcard.worker import Running
    w, _ = worker_for(ctl, lease_ttl_seconds=60)
    r = Running(K, "r1", "fake", "agent", "acme/game", ["**"], True)
    w.running[K] = r

    def down(*a, **k):
        raise RuntimeError("network unreachable")
    w.control.heartbeat = down
    w._last_hb_ok = time.monotonic() - 30
    w.heartbeat()
    assert not r.lost                                               # within the lease: keep going
    w._last_hb_ok = time.monotonic() - 120
    w.heartbeat()
    assert r.lost


# #16: unmeasured files are unknown; a cap that cannot be enforced is not ignored
def test_unmeasured_files_and_unenforceable_caps(tmp_path, ctl):
    from workcard.ledger import Ledger
    led = Ledger.create(tmp_path / "run", {"budget": {"files": 5}}, {"key": K}, measures=set())
    assert led.summary()["used"]["files"] is None
    w, _ = worker_for(ctl, daily_tokens={"fake": 1000})
    card = TaskCard(goal="any agent task here", acceptance=["x"])
    assert w.match(card, {}, {}) is None                            # generic vendor can't report tokens

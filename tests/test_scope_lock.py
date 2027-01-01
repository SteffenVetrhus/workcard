"""A file the card's own `scope.forbid` names is locked: a run that changes it is blocked, whatever its checks say.

`scope.forbid` was a warning to the agent only. A card that named its tests there so that the builder could not edit
them verified all the same when the builder did, with the test it had loosened as its proof."""
import subprocess
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from workcard import approval
from workcard.ledger import Ledger
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker, churn_paths
from workcard.worker.runs import _block_cause, locked_path, locked_reason, scope_mismatch
from tests.conftest import git
from tests.test_safety import offline_worker


def card(forbid=("tests/**",), paths=("**",), **kw):
    return TaskCard(goal="the cart keeps the address", acceptance=["true"],
                    scope={"paths": list(paths), "forbid": list(forbid)}, **kw)


def commit(repo, msg="c"):
    git("add", "-A", cwd=repo)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    (r / "tests").mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=r)
    (r / "app.py").write_text("one\ntwo\nthree\nfour\nfive\n")
    (r / "tests" / "test_app.py").write_text("a\nb\nc\nd\ne\nf\ng\n")
    commit(r, "base")
    return r


def head(repo):
    return git("rev-parse", "HEAD", cwd=repo).stdout.strip()


def locked(tmp_path, repo, base, c=None, **run):
    w, _ = offline_worker(tmp_path)
    r = NS(**{"start_sha": base, "unmerged": [], **run})
    return w._locked_changes(c or card(), repo, r, base)


# -- what counts as a change -------------------------------------------------------------------------------------------
def test_an_edit_a_new_file_a_deletion_and_a_move_all_count(tmp_path, repo):
    base = head(repo)
    (repo / "app.py").write_text("changed\n")
    commit(repo)
    assert locked(tmp_path, repo, base) == []                                     # only code changed
    (repo / "tests" / "test_app.py").write_text("loosened\n")
    (repo / "tests" / "test_ålesund.py").write_text("new\n")                      # git quotes this name unless asked not to
    commit(repo)
    assert locked(tmp_path, repo, base) == ["tests/test_app.py", "tests/test_ålesund.py"]


def test_moving_a_locked_test_out_of_the_way_counts(tmp_path, repo):
    base = head(repo)
    git("mv", "tests/test_app.py", "old_test_app.py", cwd=repo)                    # a plain name-only diff shows the new name only
    commit(repo)
    assert locked(tmp_path, repo, base) == ["tests/test_app.py"]


def test_allow_binary_and_derived_files_are_exempt(tmp_path, repo):
    base = head(repo)
    (repo / "tests" / "golden.png").write_bytes(b"\x89PNG")
    (repo / "tests" / "gen.json").write_text("{}")
    commit(repo)
    w, _ = offline_worker(tmp_path)
    w.cfg.defaults = {**w.cfg.defaults, "derived": ["tests/gen.json"]}
    assert w._locked_changes(card(allow_binary=["tests/golden.png"]), repo, NS(start_sha=base, unmerged=[]), base) == []
    assert w._locked_changes(card(forbid=[]), repo, NS(start_sha=base, unmerged=[]), base) == []


# -- work merged in from other cards -----------------------------------------------------------------------------------
def branch_with(repo, name, text, from_="main"):
    git("checkout", "-q", "-b", name, from_, cwd=repo)
    (repo / "tests" / "test_app.py").write_text(text)
    sha = commit(repo, name)
    git("checkout", "-q", "main", cwd=repo)
    return sha


def merge(repo, sha, ok=True):
    p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "--no-edit", sha],
                       cwd=repo, capture_output=True)
    assert (p.returncode == 0) is ok


def test_what_workcard_merged_in_before_the_agent_started_is_not_this_runs_change(tmp_path, repo):
    base = head(repo)
    a = branch_with(repo, "a", "A\nb\nc\nd\ne\nf\ng\n")
    b = branch_with(repo, "b", "a\nb\nc\nd\ne\nf\nG\n")
    merge(repo, a)
    merge(repo, b)                                       # the merged test differs from both: still nobody's edit here
    start = head(repo)
    (repo / "app.py").write_text("wired\n")
    commit(repo)
    assert locked(tmp_path, repo, base, start_sha=start) == []
    (repo / "tests" / "test_app.py").write_text("loosened\n")
    commit(repo)
    assert locked(tmp_path, repo, base, start_sha=start) == ["tests/test_app.py"]


def test_a_commit_the_agent_has_to_merge_may_bring_or_conflict_in_a_locked_file(tmp_path, repo):
    (repo / "tests" / "test_other.py").write_text("o\n")
    base = commit(repo)
    git("checkout", "-q", "-b", "up", cwd=repo)
    (repo / "tests" / "test_app.py").write_text("UP\nb\nc\nd\ne\nf\ng\n")
    (repo / "tests" / "test_new.py").write_text("new upstream\n")
    up = commit(repo, "up")
    git("checkout", "-q", "main", cwd=repo)
    (repo / "tests" / "test_app.py").write_text("MAIN\nb\nc\nd\ne\nf\ng\n")
    start = commit(repo, "main moved")
    merge(repo, up, ok=False)
    (repo / "tests" / "test_app.py").write_text("UP and MAIN\nb\nc\nd\ne\nf\ng\n")
    commit(repo, "resolved")
    left = [("acme/app#1", up)]
    assert locked(tmp_path, repo, base, start_sha=start, unmerged=left) == []
    (repo / "tests" / "test_new.py").write_text("loosened\n")                      # as upstream left it, or not at all
    (repo / "tests" / "test_other.py").write_text("loosened\n")
    commit(repo)
    assert locked(tmp_path, repo, base, start_sha=start, unmerged=left) == ["tests/test_new.py", "tests/test_other.py"]


# -- churn: a locked file nobody edited ----------------------------------------------------------------------------------
def test_a_locked_file_a_tool_rewrote_is_reverted_though_the_scope_covers_it():
    changed = [("M", "src/a.py"), ("M", "tests/test_app.py"), ("M", "tests/test_mine.py")]
    lock = lambda p: locked_path(card(), p)
    assert churn_paths(changed, ["**"], [], ["tests/test_mine.py"], locked=lock) == [("M", "tests/test_app.py")]
    assert churn_paths(changed, ["**"], [], []) == []                              # without a lock: as before


def test_a_run_whose_only_changes_were_locked_files_says_so():
    assert "scope.forbid locks" in scope_mismatch(card(), ["tests/test_app.py"])
    assert "matched none of" in scope_mismatch(card(paths=["src/**"]), ["docs/a.md"])


# -- what people and the next attempt read ---------------------------------------------------------------------------------
def test_the_block_has_its_own_cause_after_failing_checks():
    assert _block_cause(False, [], [], [], True, ["tests/a.py"]) == "forbidden: tests/a.py"
    assert _block_cause(False, [{"cmd": "pytest"}], [], [], True, ["tests/a.py"]) == "checks: pytest"
    assert locked_reason([]) == "" and "tests/a.py" in locked_reason(["tests/a.py"])
    assert "and 2 more" in locked_reason([f"tests/{i}.py" for i in range(8)])


def test_the_agent_is_told_that_the_run_will_be_blocked(tmp_path):
    led = Ledger.create(tmp_path / ".foreman", {"goal": "x" * 10, "budget": {}, "scope": {"paths": ["src/**"], "forbid": ["tests/**"]}},
                        {"key": "acme/app#1", "run_id": "r"})
    st = led.state()
    assert "is blocked" in led._scope_msgs(st, "tests/test_app.py")[0]
    assert "is outside the task scope" in led._scope_msgs(st, "docs/a.md")[0]


# -- end to end (real git) -------------------------------------------------------------------------------------------------
def run_card(env, goal, forbid):
    cfg = env["make_cfg"]("lap1")
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    c = TaskCard(goal=goal, scope={"paths": ["**"], "forbid": forbid}, publish="push",
                 acceptance=[f'"{sys.executable.replace(chr(92), "/")}" -c "pass"'])
    n = w.queue.create("acme/app", goal, render_body(c), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    key = f"acme/app#{n}"
    return w, n, w.control.task(key), w.control.task_run(key)[2]


@pytest.mark.slow
def test_a_run_that_changes_a_locked_file_is_blocked_though_its_checks_pass(env):
    w, n, rec, result = run_card(env, "write tests/test_cart.py", ["tests/**"])
    assert rec["state"] == "blocked", rec
    assert all(st["status"] == "passed" for st in result["stages"]) and result["locked_violations"] == ["tests/test_cart.py"]
    assert "scope.forbid locks: tests/test_cart.py" in rec["blocked_reason"] and not rec["failed_checks"]
    assert rec["failures"][-1]["cause"] == "forbidden: tests/test_cart.py"
    assert any("locks (`scope.forbid`)" in c["body"] and "- `tests/test_cart.py`" in c["body"]
               for c in w.queue.comments_detail("acme/app", n))
    assert "scope.forbid locks" in w._retry_context(w.queue.get("acme/app", n))    # the next attempt is told


@pytest.mark.slow
def test_a_run_that_leaves_the_locked_files_alone_verifies(env):
    _, _, rec, result = run_card(env, "write src/cart.py", ["tests/**"])
    assert rec["state"] == "verified" and result["locked_violations"] == []

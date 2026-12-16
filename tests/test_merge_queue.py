"""The merge queue: accepted work lands on the base branch one task at a time, checked on the merged result."""
import sys
import threading
from pathlib import Path

import pytest

from workcard import approval, mergeq
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.worker import Worker
from tests.conftest import git

pytestmark = pytest.mark.slow
PY = sys.executable.replace("\\", "/")
K = "acme/app#1"


def check(expr):
    return f'"{PY}" -c "import os,sys; sys.exit(0 if ({expr}) else 1)"'


def worker(env, host="lap1", **merge):
    c = env["make_cfg"](host)
    c.merge = {"queue": True, **merge}
    return Worker(c, queue=FileQueue(env["qdir"]), log=lambda m: None)


def verify_and_accept(env, w, path="quests/a.txt", acceptance=None, by="me"):
    card = TaskCard(goal=f"write {path}", acceptance=acceptance or [check(f"os.path.exists('{path}')")],
                    scope={"paths": [path.split("/")[0] + "/**"]}, publish="push")
    w.queue.create("acme/app", f"write {path}", render_body(card), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    key = f"acme/app#{len(w.queue.list('acme/app'))}"
    rec = w.control.task(key)
    assert rec["state"] == "verified", rec
    ok, msg = w.control.accept(key, rec["verified"]["sha"], by)
    assert ok, msg
    return key, rec["verified"]["sha"]


def push_to_main(env, files: dict, name="other"):
    d = env.tmp / f"dev-{name}"
    if not d.exists():
        git("clone", "-q", env["code"], str(d))
    git("pull", "-q", "origin", "main", cwd=d)
    for p, text in files.items():
        (d / p).parent.mkdir(parents=True, exist_ok=True)
        (d / p).write_text(text)
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=d)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"main: {name}", cwd=d)
    git("push", "-q", "origin", "HEAD:main", cwd=d)


def main_has(env, sha) -> bool:
    d = env.tmp / "look"
    if not d.exists():
        git("clone", "-q", env["code"], str(d))
    git("fetch", "-q", "origin", cwd=d)
    import subprocess
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, "origin/main"], cwd=d).returncode == 0


def test_an_accepted_task_is_merged_after_its_checks_pass_on_the_merged_result(env):
    w = worker(env)
    key, sha = verify_and_accept(env, w)
    push_to_main(env, {"docs/notes.md": "unrelated\n"})                 # main moved: a real merge, not a fast-forward
    out = mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged" and rec["merged"]["tested"] and rec["merged"]["via"] == "direct", out
    assert main_has(env, sha)
    assert any("merged into `main`" in c for c in w.queue.comments("acme/app", 1))
    assert w.queue.get("acme/app", 1).state == "merged"
    assert mergeq.MergeQueue(w).run("acme/app") == []                   # nothing left


def test_a_conflict_files_one_approved_fix_task_and_waits_for_the_base_to_move(env):
    w = worker(env)
    key, sha = verify_and_accept(env, w)
    push_to_main(env, {"quests/a.txt": "main wrote this first\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "accepted" and rec["merge_failure"]["kind"] == "conflict" and "quests/a.txt" in rec["merge_failure"]["detail"]
    assert not main_has(env, sha)
    fix_key = rec["merge_failure"]["fix"]
    fix = w.queue.get("acme/app", int(fix_key.rpartition("#")[2]))
    card = parse_card(fix.body)
    assert fix.state == "ready" and card.integrates == [1] and card.priority == "P1"
    assert approval.is_approved(w.control, fix)
    comments = len(w.queue.comments("acme/app", 1))
    assert mergeq.MergeQueue(w).run("acme/app") == [] and len(w.queue.comments("acme/app", 1)) == comments   # same base: no retry
    push_to_main(env, {"docs/x.md": "moved\n"})
    assert mergeq.MergeQueue(w).run("acme/app") == []                   # base moved, but its fix task is open: wait
    assert len(w.queue.comments("acme/app", 1)) == comments
    w.control.set_task_state(fix_key, "cancelled")                      # the fix was dropped: try again on the next move
    push_to_main(env, {"docs/y.md": "moved again\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    # 2026-11-08 (#707): the cancelled fix used to stay recorded, so the original looped on it for two hours
    new_fix = rec["merge_failure"]["fix"]
    assert new_fix != fix_key and w.control.task(new_fix).get("state") != "cancelled"
    assert len([i for i in w.queue.list("acme/app") if i.title.startswith("Merge fix")]) == 2


MANIFEST = check("1") .replace("sys.exit(0 if (1) else 1)",
                               "open('manifest.json','w').write(chr(10).join(sorted(os.listdir('quests')))+chr(10))")


def derived_worker(env):
    w = worker(env)
    w.cfg.defaults = {**(w.cfg.defaults or {}), "derived": ["manifest.json"],
                      "generate": [{"cmd": MANIFEST, "when": ["quests/**"]}]}
    return w


def test_a_conflict_only_in_a_generated_file_is_regenerated_not_filed(env):
    """2026-11-08: one manifest.json conflict became four merge-fix cards. The queue rebuilds derived files itself."""
    w = derived_worker(env)
    key, sha = verify_and_accept(env, w, acceptance=[check("os.path.exists('quests/a.txt')")])
    push_to_main(env, {"quests/b.txt": "from main\n", "manifest.json": "b.txt\n"})
    out = mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged", (out, rec.get("merge_failure"))
    assert not [i for i in w.queue.list("acme/app") if i.title.startswith("Merge fix")]
    d = env.tmp / "look"
    git("clone", "-q", env["code"], str(d))
    assert (d / "manifest.json").read_text() == "a.txt\nb.txt\n"          # rebuilt from both sides, not one side


def test_a_real_conflict_next_to_a_generated_one_still_files_a_fix(env):
    w = derived_worker(env)
    key, sha = verify_and_accept(env, w, acceptance=[check("os.path.exists('quests/a.txt')")])
    push_to_main(env, {"quests/a.txt": "main wrote this\n", "manifest.json": "a.txt\nzzz\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["merge_failure"]["kind"] == "conflict" and rec["merge_failure"]["fix"]


def test_two_tasks_conflicting_on_the_same_files_share_one_fix(env):
    build = worker(env, queue=False)                                    # both accepted before the queue runs
    k1, _ = verify_and_accept(env, build, path="quests/a.txt")
    k2, _ = verify_and_accept(env, build, path="quests/a.txt")
    push_to_main(env, {"quests/a.txt": "main wrote this first\n"})
    w = worker(env)
    mergeq.MergeQueue(w).run("acme/app")
    r1, r2 = w.control.task(k1), w.control.task(k2)
    fixes = [i for i in w.queue.list("acme/app") if i.title.startswith("Merge fix")]
    assert len(fixes) == 1, [i.title for i in fixes]
    waiting = r2 if r2["merge_failure"].get("waits_for") else r1
    assert waiting["merge_failure"]["waits_for"] == fixes[0].key


def test_checks_that_fail_only_on_the_merged_result_stop_the_merge(env):
    w = worker(env)
    key, sha = verify_and_accept(env, w, acceptance=[check("os.path.exists('quests/a.txt') and not os.path.exists('quests/retired.flag')")])
    push_to_main(env, {"quests/retired.flag": "the quest chain was retired on main\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "accepted" and rec["merge_failure"]["kind"] == "checks" and not main_has(env, sha)


def test_a_protected_base_branch_is_merged_through_the_pr_at_the_accepted_head(env):
    hook = Path(env["code"]) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nwhile read old new ref; do\n  if [ \"$ref\" = refs/heads/main ]; then\n"
                    "    echo 'GH006: Protected branch update failed for refs/heads/main.' >&2; exit 1\n  fi\ndone\nexit 0\n")
    hook.chmod(0o755)
    w = worker(env)
    key, sha = verify_and_accept(env, w)
    out = mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged" and rec["merged"]["via"] == "pr", out
    (pr,) = [p for p in __import__("json").loads((w.queue._dir("acme/app") / "prs.json").read_text())]
    assert pr["merged_head"] == sha


def test_only_the_configured_acceptances_are_merged(env):
    w = worker(env, accepted_by=["director"])
    key, sha = verify_and_accept(env, w, by="lead:quests")
    assert mergeq.MergeQueue(w).run("acme/app") == [] and w.control.task(key)["state"] == "accepted"


def test_one_merge_queue_per_repo_across_machines(env):
    w1, w2 = worker(env, "lap1"), worker(env, "lap2")
    w1.control.ensure()
    w2.control.ensure()
    w1.control.set_task_state(K, "accepted", accepted={"sha": "a" * 40, "by": "me", "at": "t"}, code_repo="acme/app")
    assert w1.control.take_lease("merge/acme__app", 600)
    w2.control.refresh()
    assert mergeq.MergeQueue(w2).pending("acme/app")                    # there is work, so lap2 asks for the lease...
    assert mergeq.MergeQueue(w2).run("acme/app") == []                  # ... and lap1 holds it
    w1.control.drop_lease("merge/acme__app")
    assert w2.control.take_lease("merge/acme__app", 600)


# -- Unity-heavy checks: not rebuilt on the merged result when they passed on the accepted commit ---------------
def counted(log, expr="True"):
    """A check that notes each run in `log` (outside the repo, so the worktree stays unchanged)."""
    log = str(log).replace("\\", "/")
    return f'"{PY}" -c "import os,sys; open(\'{log}\',\'a\').write(\'x\'); sys.exit(0 if ({expr}) else 1)"'


def runs(log) -> int:
    return len(log.read_text()) if log.exists() else 0


def heavy_and_cheap(env, cheap_expr="os.path.exists('quests/a.txt')"):
    heavy, cheap = env.tmp / "heavy.log", env.tmp / "cheap.log"
    return heavy, cheap, [{"cmd": counted(heavy), "unity": True}, counted(cheap, cheap_expr)]


def test_a_heavy_check_that_passed_on_the_candidate_is_skipped_on_merge_and_reported_as_skipped(env):
    w = worker(env)
    assert mergeq.settings(w.cfg)["heavy_checks"] == "candidate"            # the default
    heavy, cheap, acceptance = heavy_and_cheap(env)
    key, sha = verify_and_accept(env, w, acceptance=acceptance)
    assert (runs(heavy), runs(cheap)) == (1, 1)
    push_to_main(env, {"docs/notes.md": "unrelated\n"})
    out = mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged" and rec["merged"]["tested"], out
    assert (runs(heavy), runs(cheap)) == (1, 2)                            # the cheap check still ran on the merge
    statuses = [c["status"] for c in rec["merged"]["checks"]]
    assert statuses == [f"skipped (passed on candidate {sha[:12]})", "passed"]
    comment = [c for c in w.queue.comments("acme/app", 1) if "merged into `main`" in c][-1]
    assert f"skipped (passed on candidate {sha[:12]})" in comment


def test_under_always_the_heavy_check_runs_on_the_merge_too(env):
    w = worker(env, heavy_checks="always")
    heavy, cheap, acceptance = heavy_and_cheap(env)
    key, _ = verify_and_accept(env, w, acceptance=acceptance)
    push_to_main(env, {"docs/notes.md": "unrelated\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged" and (runs(heavy), runs(cheap)) == (2, 2)
    assert [c["status"] for c in rec["merged"]["checks"]] == ["passed", "passed"]


def test_a_failing_cheap_check_still_stops_the_merge_with_the_heavy_one_skipped(env):
    w = worker(env, fix_tasks=False)
    heavy, cheap, acceptance = heavy_and_cheap(env, "not os.path.exists('quests/retired.flag')")
    key, sha = verify_and_accept(env, w, acceptance=acceptance)
    push_to_main(env, {"quests/retired.flag": "retired on main\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "accepted" and rec["merge_failure"]["kind"] == "checks" and not main_has(env, sha)
    assert (runs(heavy), runs(cheap)) == (1, 2)
    assert [c["status"] for c in rec["merge_failure"]["checks"]] == [f"skipped (passed on candidate {sha[:12]})", "failed"]


def test_a_retry_after_a_cheap_check_failed_does_not_rebuild_the_heavy_one(env, monkeypatch):
    w = worker(env, fix_tasks=False)
    flag = "quests/retired.flag"
    heavy, cheap, acceptance = heavy_and_cheap(env, f"not os.path.exists('{flag}') or open('{flag}').read().strip() == 'ok'")
    key, sha = verify_and_accept(env, w, acceptance=acceptance)
    monkeypatch.setattr(mergeq, "read_json", lambda p: {})                # no candidate evidence: it must run once
    push_to_main(env, {flag: "no\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["merge_failure"]["kind"] == "checks" and (runs(heavy), runs(cheap)) == (2, 2)
    assert rec["merge_failure"]["heavy_passed"] == [acceptance[0]["cmd"]]
    push_to_main(env, {flag: "ok\n"})                                       # the base moved: the queue retries
    out = mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged", out
    assert (runs(heavy), runs(cheap)) == (2, 3)                            # only the cheap check ran again
    assert rec["merged"]["checks"][0]["status"].startswith("skipped (passed on an earlier merge attempt onto ")


def test_a_heavy_check_that_failed_on_the_merge_runs_again_on_the_retry(env, monkeypatch):
    w = worker(env, fix_tasks=False)
    flag = "quests/retired.flag"
    heavy = env.tmp / "heavy.log"
    acceptance = [{"cmd": counted(heavy, f"not os.path.exists('{flag}') or open('{flag}').read().strip() == 'ok'"),
                   "unity": True}]
    key, sha = verify_and_accept(env, w, acceptance=acceptance)
    monkeypatch.setattr(mergeq, "read_json", lambda p: {})                # no candidate evidence
    push_to_main(env, {flag: "no\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["merge_failure"]["kind"] == "checks" and rec["merge_failure"]["heavy_passed"] == [] and runs(heavy) == 2
    push_to_main(env, {flag: "ok\n"})
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged" and runs(heavy) == 3                   # the failing stage was this one: rerun
    assert rec["merged"]["checks"] == [{"cmd": acceptance[0]["cmd"], "status": "passed"}]


def test_a_dry_run_on_accept_shows_the_conflict_before_anything_is_merged(env):
    build = worker(env, queue=False)
    key, sha = verify_and_accept(env, build)
    push_to_main(env, {"quests/a.txt": "main wrote this first\n"})
    mq = mergeq.MergeQueue(worker(env))
    p = mq.dry_run("acme/app", sha)
    assert p["status"] == "conflict" and p["files"] == ["quests/a.txt"]
    assert not main_has(env, sha) and build.control.task(key)["state"] == "accepted"   # nothing changed
    key2, sha2 = verify_and_accept(env, build, path="lore/b.txt")
    assert mq.dry_run("acme/app", sha2)["status"] == "clean"

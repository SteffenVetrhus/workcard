"""v1 P1: stale-worker fencing. Written first, against the target design (tech lead's spec).

Worker A claims (generation 1) and runs. A loses connectivity: its heartbeats stop while its agent
keeps editing. The lease expires and worker B claims (generation 2) in a fresh worktree. A then
reconnects and tries to submit and publish."""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from workcard.control import ControlRepo, key_path
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.conftest import FAKE_AGENT, git
from tests.test_worker import approve_ready, exists_check

pytestmark = pytest.mark.slow


def agent(*args):
    return {"fake": {"kind": "generic", "command": sys.executable, "args": [FAKE_AGENT, *args]}}


def wait_for(path: Path, seconds=300):
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.2)


def remote_heads(env) -> dict:
    out = git("ls-remote", "--heads", env["code"]).stdout.split("\n")
    return {line.split("\t")[1]: line.split("\t")[0] for line in out if "\t" in line}


def test_stale_worker_cannot_overwrite_its_replacement(env):
    q = FileQueue(env["qdir"])
    n = q.create("acme/app", "zone data", render_body(TaskCard(
        goal="write zone/data.txt", acceptance=[exists_check("zone/data.txt")], scope={"paths": ["zone/**"]})),
        ["fm:ready"])
    key = f"acme/app#{n}"
    started, release = env["tmp"] / "A-started", env["tmp"] / "release-A"

    # A: claims with a lease that is already past expiry and never heartbeats (it is offline)
    logs_a: list[str] = []
    a = Worker(env["make_cfg"]("lapA", adapters=agent("--started", str(started), "--hold", str(release), "--tag", "A"),
                               lease_ttl_seconds=-600, heartbeat_seconds=3600), queue=q, log=logs_a.append)
    approve_ready(a)
    ta = threading.Thread(target=a.serve, kwargs={"once": True})
    ta.start()
    try:
        wait_for(started)
        a_worktree = Path(started.read_text())

        # B: requeues the expired lease, claims generation 2 in a fresh worktree, runs and submits
        b = Worker(env["make_cfg"]("lapB", adapters=agent("--tag", "B")), queue=q, log=lambda m: None)
        b.serve(once=True)
        after_b = {"state": q.get("acme/app", n).state, "comments": q.comments("acme/app", n),
                   "prs": (env["qdir"] / "acme__app" / "prs.json").read_text(), "heads": remote_heads(env)}
        assert after_b["state"] == "verified"
        assert "refs/heads/fm/acme/app/1/g2" in after_b["heads"]
    finally:
        # A reconnects: its agent finishes and it tries to submit and publish (always release it,
        # or a failed assertion above would leave the test waiting on A's thread)
        release.write_text("go")
        ta.join(timeout=600)
    assert not ta.is_alive()

    # only B's result is authoritative
    ctl = ControlRepo(env["make_cfg"]("observer"))
    ctl.refresh()
    task = json.loads((ctl.root / "tasks" / f"{key_path(key)}.json").read_text())
    assert task["generation"] == 2 and task["state"] == "verified"
    b_run = task["run_id"]
    assert b_run.split("-")[1] == "lapb"

    # A's submit was rejected and kept, marked stale; A was told and stopped
    runs = ctl.root / "runs" / key_path(key)
    stale = [d for d in runs.iterdir() if d.name != b_run]
    assert len(stale) == 1 and (stale[0] / "stale.json").exists() and (stale[0] / "result.json").exists()
    assert json.loads((stale[0] / "stale.json").read_text())["generation"] == 1
    assert any("lost" in m for m in logs_a)

    # only B changed labels, comments or the PR
    assert q.get("acme/app", n).state == after_b["state"]
    assert q.comments("acme/app", n) == after_b["comments"]
    assert (env["qdir"] / "acme__app" / "prs.json").read_text() == after_b["prs"]
    (pr,) = json.loads(after_b["prs"])
    assert pr["head"] == "fm/acme/app/1/g2" and pr["draft"] is True

    # nothing deleted; B's branch untouched by A (A only ever pushes its own generation's branch)
    heads = remote_heads(env)
    assert heads["refs/heads/fm/acme/app/1/g2"] == after_b["heads"]["refs/heads/fm/acme/app/1/g2"]
    assert "refs/heads/fm/acme/app/1/g1" in heads
    assert a_worktree.exists()
    b_worktrees = list((env["tmp"] / "lapB" / "worktrees" / "acme__app").glob("1-g2"))
    assert len(b_worktrees) == 1 and b_worktrees[0].exists()

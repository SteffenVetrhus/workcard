"""End to end: simulated laptops share a control repo, a code repo and a queue."""
import json
import sys
import threading

import pytest

from workcard import approval
from workcard.control import ControlRepo
from workcard.planner import approve, plan
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.conftest import git

pytestmark = pytest.mark.slow

PY = sys.executable.replace("\\", "/")


def exists_check(path):
    return f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"'


def add_task(q, title, state="ready", **card):
    card.setdefault("acceptance", [exists_check(card["goal"].split("write ")[-1])])
    return q.create("acme/app", title, render_body(TaskCard(**card)), [f"fm:{state}"])


def delivered(env, q, n):
    """What a merged PR amounts to in v1: the control repo records the task as merged."""
    ControlRepo(env["make_cfg"]("reviewer")).set_task_state(f"acme/app#{n}", "merged")
    q.set_state("acme/app", n, "merged")


def approve_ready(worker):
    """Tests file issues straight as fm:ready; pin them the way `work approve` would."""
    for repo in worker.cfg.repos:
        approval.record(worker.control, worker.queue.list(repo.name, "ready"), "test")


def run_workers(*workers):
    approve_ready(workers[0])
    ts = [threading.Thread(target=w.serve, kwargs={"once": True}) for w in workers]
    for t in ts:
        t.start()
    for t in ts:
        t.join()


def test_two_laptops_split_work_without_duplicates(env):
    q = FileQueue(env["qdir"])
    for i in range(4):
        add_task(q, f"task {i}", goal=f"write area{i}/out.txt", scope={"paths": [f"area{i}/**"]})
    w1 = Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None)
    w2 = Worker(env["make_cfg"]("lap2"), queue=q, log=lambda m: None)
    run_workers(w1, w2)

    issues = q.list("acme/app")
    assert [i.state for i in issues] == ["verified"] * 4, \
        {i.number: q.comments("acme/app", i.number) for i in issues if i.state != "verified"}
    for i in issues:
        claims = [c for c in q.comments("acme/app", i.number) if "claimed by" in c]
        assert len(claims) == 1, f"#{i.number} claimed {len(claims)} times"
        assert any("found something out of scope" in c for c in q.comments("acme/app", i.number))
    prs = json.loads((env["qdir"] / "acme__app" / "prs.json").read_text())
    assert sorted(p["head"] for p in prs) == [f"fm/acme/app/{n}/g1" for n in range(1, 5)]
    assert all(p["draft"] for p in prs)                        # draft PRs by default; merging stays human
    assert all("Closes #" in p["body"] for p in prs)
    heads = git("ls-remote", "--heads", env["code"]).stdout
    assert heads.count("refs/heads/fm/") == 4

    ctl = ControlRepo(env["make_cfg"]("observer"))
    ctl.refresh()
    results = ctl.results()
    assert len(results) == 4 and all(r["ok"] for r in results)
    assert {r["host"] for r in results} <= {"lap1", "lap2"}
    assert ctl.claims() == []
    assert len([w for w in ctl.workers() if w]) == 2


def test_dependencies_and_failure_path(env):
    q = FileQueue(env["qdir"])
    first = add_task(q, "first", goal="write a.txt", scope={"paths": ["a.txt"]})
    add_task(q, "second", goal="write b.txt", depends_on=[first], scope={"paths": ["b.txt"]})
    add_task(q, "broken", goal="write c.txt", acceptance=[exists_check("never.txt")], scope={"paths": ["c.txt"]})
    w = Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None)
    run_workers(w)
    states = {i.title: i.state for i in q.list("acme/app")}
    assert states == {"first": "verified", "second": "ready", "broken": "blocked"}
    assert any("Failing output" in c for c in q.comments("acme/app", 3))

    q.set_state("acme/app", first, "done")      # a label alone unblocks nothing in v1
    run_workers(w)
    assert q.get("acme/app", 2).state == "ready"
    delivered(env, q, first)                     # PR merged: recorded in the control repo
    run_workers(w)
    assert q.get("acme/app", 2).state == "verified"


def test_backstop_stops_runaway_agent(env):
    q = FileQueue(env["qdir"])
    add_task(q, "runaway", goal="sleep 30 then write z.txt", budget={"minutes": 0.02})
    w = Worker(env["make_cfg"]("lap1", backstop_factor=1.0, backstop_grace_seconds=1), queue=q, log=lambda m: None)
    run_workers(w)
    assert q.get("acme/app", 1).state == "blocked"
    assert any("backstop" in c.lower() for c in q.comments("acme/app", 1))


def test_job_routed_only_to_capable_machine(env, tmp_path):
    q = FileQueue(env["qdir"])
    q.create("acme/app", "render", render_body(TaskCard(
        type="job", goal="render frame 1 of the intro shot", requires={"caps": ["blender"]},
        job={"runner": "shell", "args": {"cmd": f'"{PY}" -c "open(\'.foreman/artifacts/f1.png\',\'w\').write(\'x\')"'}})),
        ["fm:ready"])
    plain = Worker(env["make_cfg"]("laptop"), queue=q, log=lambda m: None)
    run_workers(plain)
    assert q.get("acme/app", 1).state == "ready"

    store = tmp_path / "nas"
    gpu_box = Worker(env["make_cfg"]("renderbox", caps=["blender-4.2", "gpu"],
                                     artifacts={"store": "lan", "path": str(store)}), queue=q, log=lambda m: None)
    run_workers(gpu_box)
    assert q.get("acme/app", 1).state == "done"
    assert list(store.rglob("f1.png"))
    assert any("f1.png" in c for c in q.comments("acme/app", 1))


def test_daily_cap_stops_claiming(env):
    q = FileQueue(env["qdir"])
    add_task(q, "one", goal="write a.txt")
    cfg = env["make_cfg"]("lap1", daily_tokens={"fake": 100})
    ctl = ControlRepo(cfg)
    ctl.claim("acme/app#99", "r0", "fake")
    run_dir = env["tmp"] / "rd"
    run_dir.mkdir()
    ctl.release("acme/app#99", "r0", run_dir, ("fake", 150))
    run_workers(Worker(cfg, queue=q, log=lambda m: None))
    assert q.get("acme/app", 1).state == "ready"


def test_expired_lease_is_requeued(env):
    q = FileQueue(env["qdir"])
    n = add_task(q, "orphan", goal="write o.txt")
    q.set_state("acme/app", n, "claimed")
    dead = ControlRepo(env["make_cfg"]("deadlaptop", lease_ttl_seconds=-600))   # past the skew margin
    dead.claim(f"acme/app#{n}", "r-dead", "fake")
    run_workers(Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None))
    assert any("lease expired" in c for c in q.comments("acme/app", n))
    run_workers(Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None))
    assert q.get("acme/app", n).state == "verified"


def test_plan_and_approve(env, tmp_path):
    q = FileQueue(env["qdir"])
    epic = q.create("acme/app", "big feature", render_body(TaskCard(goal="build the whole inventory system", size="epic")),
                    ["fm:ready"])
    breakdown = [
        {"title": "model", "goal": "write inv/model.txt", "size": "S", "acceptance": [exists_check("inv/model.txt")],
         "scope": {"paths": ["inv/model*"]}},
        {"title": "ui", "goal": "write inv/ui.txt", "size": "M", "acceptance": [exists_check("inv/ui.txt")],
         "scope": {"paths": ["inv/ui*"]}, "depends_on_local": [0]},
    ]
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(breakdown))
    cfg = env["make_cfg"]("lap1")
    created = [n.number for n in plan(cfg, q, ControlRepo(cfg), "acme/app", epic, from_file=str(f))]
    assert [q.get("acme/app", n).state for n in created] == ["proposed", "proposed"]
    assert q.get("acme/app", epic).state == "planned"
    assert "depends_on:\n- 2" in q.get("acme/app", created[1]).body

    run_workers(Worker(cfg, queue=q, log=lambda m: None))
    assert q.get("acme/app", created[0]).state == "proposed"     # nothing runs before approval
    assert approve(q, "acme/app", epic, ControlRepo(cfg), "test") == (created, [])
    run_workers(Worker(cfg, queue=q, log=lambda m: None))
    assert q.get("acme/app", created[0]).state == "verified"

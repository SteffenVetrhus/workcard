"""Breaking down any task of any size into a tree, approving it and rolling it up."""
import sys
import threading
from pathlib import Path

import pytest

from workcard.control import ControlRepo
from workcard.planner import approve, calibrate, file_plan, plan, rollup, tree_lines
from workcard.queue import FileQueue
from workcard.taskspec import CardError, TaskCard, parse_card, render_body
from workcard.worker import Worker

FAKE_PLANNER = str(Path(__file__).with_name("fake_planner.py"))
PY = sys.executable.replace("\\", "/")


def check(path):
    return f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"'


def leaf(title, path, size="S", **kw):
    return {"title": title, "goal": f"write {path}", "size": size, "scope": {"paths": [path]},
            "acceptance": [check(path)], **kw}


def parent(q, size="epic", **kw):
    return q.create("acme/app", "zone", render_body(TaskCard(goal="ship the Ashen Marsh zone", size=size, **kw)),
                    ["fm:proposed"])


def test_nested_tree_in_one_submission(env):
    q = FileQueue(env["qdir"])
    epic = parent(q)
    nodes = file_plan(q, "acme/app", epic, [
        leaf("validators", "validators.txt"),
        {"title": "quests", "goal": "all twelve quests for the zone", "size": "L", "depends_on_local": [0],
         "children": [leaf("quest 1", "q1.txt"), leaf("quest 2", "q2.txt", "M")]},
        {"title": "boss", "goal": "world boss encounter", "size": "L"},
    ])
    v, quests, boss = nodes
    assert q.get("acme/app", epic).state == "planned"
    assert q.get("acme/app", quests.number).state == "planned"
    assert boss.needs_plan and q.get("acme/app", boss.number).state == "proposed"
    q1 = parse_card(q.get("acme/app", quests.children[0].number).body)
    assert q1.parent == quests.number and q1.depends_on == [v.number]     # inherits parent's dependency
    lines = tree_lines(q, "acme/app", epic)
    assert len(lines) == 6 and lines[3].startswith("    #4")

    released, unplanned = approve(q, "acme/app", epic)
    assert sorted(released) == sorted([v.number, *(c.number for c in quests.children)])
    assert unplanned == [boss.number]


@pytest.mark.parametrize("parent_size,child_size,ok", [
    ("epic", "L", True), ("epic", "epic", False), ("L", "M", True), ("L", "L", False),
    ("M", "M", True), ("M", "S", True), ("S", "S", True), ("S", "M", False)])
def test_any_size_can_be_split_but_children_shrink(env, parent_size, child_size, ok):
    q = FileQueue(env["qdir"])
    extra = {"acceptance": ["true"]} if parent_size in ("S", "M") else {}
    n = parent(q, parent_size, **extra)
    child = leaf("c", "c.txt", child_size) if child_size in ("S", "M") else \
        {"title": "c", "goal": "a smaller but still large piece", "size": child_size}
    if ok:
        file_plan(q, "acme/app", n, [child])
    else:
        with pytest.raises(CardError, match="not smaller"):
            file_plan(q, "acme/app", n, [child])
        assert len(q.list("acme/app")) == 1       # nothing filed on a bad plan


def test_invalid_tree_files_nothing(env):
    q = FileQueue(env["qdir"])
    n = parent(q)
    with pytest.raises(CardError) as e:
        file_plan(q, "acme/app", n, [leaf("ok", "a.txt"), {"title": "bad", "goal": "x", "size": "S"},
                                     leaf("dep", "b.txt", depends_on_local=[5])])
    assert "1 (bad)" in str(e.value) and "earlier siblings" in str(e.value)
    assert len(q.list("acme/app")) == 1


def test_cannot_plan_twice(env):
    q = FileQueue(env["qdir"])
    n = parent(q)
    file_plan(q, "acme/app", n, [leaf("a", "a.txt")])
    with pytest.raises(CardError, match="already planned"):
        file_plan(q, "acme/app", n, [leaf("b", "b.txt")])


@pytest.mark.slow
def test_recursive_headless_plan_then_run_and_roll_up(env):
    q = FileQueue(env["qdir"])
    epic = parent(q)
    cfg = env["make_cfg"]("lap1", vendors=["fake"],
                          adapters={**env["make_cfg"]("x").adapters,
                                    "planner": {"kind": "generic", "command": sys.executable, "args": [FAKE_PLANNER]}})
    ctl = ControlRepo(cfg)
    nodes = plan(cfg, q, ctl, "acme/app", epic, vendor="planner", recursive=True)
    a, b = nodes
    assert [len(a.children), len(b.children)] == [2, 2]
    released, unplanned = approve(q, "acme/app", epic, ctl, "test")
    assert len(released) == 4 and unplanned == []

    w = Worker(cfg, queue=q, log=lambda m: None)
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start(); t.join()
    assert [q.get("acme/app", c.number).state for c in a.children] == ["verified", "verified"]
    assert [q.get("acme/app", c.number).state for c in b.children] == ["ready", "ready"]   # wait for A

    for c in a.children:                       # PRs merged
        ctl.set_task_state(c.key if hasattr(c, "key") else f"acme/app#{c.number}", "merged")
        q.set_state("acme/app", c.number, "merged")
    assert rollup(q, "acme/app") == [a.number]
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start(); t.join()
    assert [q.get("acme/app", c.number).state for c in b.children] == ["verified", "verified"]
    for c in b.children:
        ctl.set_task_state(c.key if hasattr(c, "key") else f"acme/app#{c.number}", "merged")
        q.set_state("acme/app", c.number, "merged")
    assert rollup(q, "acme/app") == [b.number, epic]


def test_calibration_needs_samples():
    runs = [{"size": "S", "ok": True, "type": "agent",
             "usage": {"minutes": m, "tool_calls": 10 * m, "tokens": 1000 * m, "files": 2}} for m in range(1, 7)]
    c = calibrate(runs)
    assert c["S"]["source"] == "calibrated" and c["S"]["samples"] == 6
    assert c["M"]["source"] == "default"


# -- 2026-12-13: parents that form a cycle ----------------------------------------------------------------------------
def test_a_card_that_names_itself_or_its_child_as_parent_does_not_hang_the_tree(tmp_path):
    """`work approve` never returned for a card whose `parent` was itself, and `work tree` ended in a RecursionError."""
    from workcard.planner import descendants
    q = FileQueue(tmp_path / "q")
    body = lambda **card: render_body(TaskCard(goal="build the quest log", acceptance=["true"], **card))
    q.create("acme/app", "names itself", body(parent=1), ["fm:proposed"])
    q.create("acme/app", "a", body(parent=3), ["fm:proposed"])
    q.create("acme/app", "b", body(parent=2), ["fm:proposed"])
    issues = q.list("acme/app")
    assert descendants(issues, 1) == []
    assert [i.number for i in descendants(issues, 2)] == [3]
    assert len(tree_lines(q, "acme/app", 1)) == 1 and len(tree_lines(q, "acme/app", 2)) == 2
    released, _ = approve(q, "acme/app", 1)
    assert released == [1]

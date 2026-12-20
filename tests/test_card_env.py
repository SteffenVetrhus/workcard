"""The card's context in the environment of the processes that work for it (issue 3).

A check, a generate step, a job and the build session are told which card, branch and commit they work on
(WORKCARD_CARD, WORKCARD_BRANCH, ..., names.CARD_ENV). Not every name exists everywhere: a generate step runs before
the commit, the pre-flight runs on the base, and the merge queue has no run at all."""
import json
import sys
import threading

import pytest

from workcard import approval, mergeq, names, runtools
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Running, Worker
from tests.test_safety import offline_worker

PY = sys.executable.replace("\\", "/")
RUN_ONLY = ("BRANCH", "GENERATION", "RUN_ID", "BASE_SHA", "RUN_DIR")
# appends this process's WORKCARD_ and FOREMAN_ variables to the file named on its command line, one JSON line a run
DUMP = ("import json, os, sys\n"
        "seen = {k: v for k, v in os.environ.items() if k.startswith(('WORKCARD_', 'FOREMAN_'))}\n"
        "open(sys.argv[1], 'a').write(json.dumps(seen) + '\\n')\n")


# -- the names ---------------------------------------------------------------------------------------------------------
def test_card_env_sets_both_names_and_removes_what_it_was_not_given():
    machine = {"PATH": "/bin", "WORKCARD_BRANCH": "from-the-shell", "FOREMAN_RUN_DIR": "/somewhere/else",
               "workcard_tested_sha": "stale", "WORKCARD_HOME": "/home"}
    env = names.card_env(machine, {"CARD": "acme/app#7", "NUMBER": 7, "REPO": "acme/app", "TESTED_SHA": None})
    assert env["WORKCARD_CARD"] == env["FOREMAN_CARD"] == "acme/app#7"
    assert env["WORKCARD_NUMBER"] == "7" and env["WORKCARD_REPO"] == "acme/app"
    # a variable of the same name on the machine never stands in for one the card did not set
    assert not any(k.upper().endswith(("_BRANCH", "_RUN_DIR", "_TESTED_SHA")) for k in env)
    assert env["PATH"] == "/bin" and env["WORKCARD_HOME"] == "/home"          # everything else is left alone
    assert machine["WORKCARD_BRANCH"] == "from-the-shell"                     # the caller's dict is not changed


def test_a_machine_variable_cannot_override_the_cards_context(tmp_path, monkeypatch):
    w, _ = offline_worker(tmp_path)
    r = Running("acme/app#7", "r1", "fake", "agent", "acme/app", [], False)
    r.card_env = {"CARD": "acme/app#7", "NUMBER": 7, "REPO": "acme/app", "BRANCH": "fm/acme/app/7/g1",
                  "GENERATION": 1, "RUN_ID": "r1", "BASE_SHA": "b" * 40, "RUN_DIR": tmp_path / "wt" / ".foreman"}
    monkeypatch.setenv("WORKCARD_BRANCH", "main")
    monkeypatch.setenv("FOREMAN_TESTED_SHA", "f" * 40)
    env = w.scrubbed_env(r)
    assert env["WORKCARD_BRANCH"] == env["FOREMAN_BRANCH"] == "fm/acme/app/7/g1"
    assert env["WORKCARD_RUN_DIR"] == str(tmp_path / "wt" / ".foreman")
    assert "WORKCARD_TESTED_SHA" not in env and "FOREMAN_TESTED_SHA" not in env      # no commit yet: absent, not empty
    assert w.scrubbed_env(r, "a" * 40)["WORKCARD_TESTED_SHA"] == "a" * 40
    bare = w.scrubbed_env()                                                          # no run: nothing of a card
    assert not any(k in bare for name in names.CARD_ENV for k in names.env_keys(name))


def test_the_build_session_gets_the_same_names(tmp_path):
    from workcard.adapters import get_adapter
    from workcard.adapters.base import RunContext
    w, _ = offline_worker(tmp_path)
    r = Running("acme/app#7", "r1", "fake", "agent", "acme/app", [], False)
    r.card_env = {"CARD": "acme/app#7", "NUMBER": 7, "REPO": "acme/app", "BRANCH": "fm/acme/app/7/g1",
                  "GENERATION": 1, "RUN_ID": "r1", "BASE_SHA": "b" * 40, "RUN_DIR": tmp_path / "old"}
    run_dir = tmp_path / "wt" / ".foreman"
    ctx = RunContext("acme/app#7", tmp_path / "wt", run_dir, "prompt", None, run_dir / "agent.log",
                     env=w._session_card_env(r))
    env = get_adapter("fake", w.cfg.adapters["fake"]).env(ctx)
    for name in ("CARD", "NUMBER", "REPO", "BRANCH", "GENERATION", "RUN_ID", "BASE_SHA"):
        assert env["WORKCARD_" + name] == env["FOREMAN_" + name] == str(r.card_env[name])
    assert env["WORKCARD_RUN_DIR"] == str(run_dir)             # the adapter's own: the folder the session runs in
    assert "WORKCARD_TESTED_SHA" not in env


def test_a_check_with_the_run_folder_is_still_inside_a_run(tmp_path, monkeypatch):
    """A check runs code the agent wrote. Knowing its run folder must never make it look like a person."""
    run_dir = tmp_path / "wt" / ".foreman"
    run_dir.mkdir(parents=True)
    (run_dir / "card.json").write_text("{}")
    for k, v in names.card_env({}, {"RUN_DIR": run_dir, "RUN_ID": "r1"}).items():
        monkeypatch.setenv(k, v)
    found, marker = runtools.run_context(tmp_path)
    assert found == run_dir and marker == "WORKCARD_RUN_DIR"


# -- end to end (real git) -------------------------------------------------------------------------------------------
def dump(env, name) -> str:
    script = env.tmp / "dump_env.py"
    if not script.exists():
        script.write_text(DUMP)
    return f'"{PY}" "{script.as_posix()}" "{(env.tmp / name).as_posix()}"'


def seen(env, name) -> list[dict]:
    return [json.loads(line) for line in (env.tmp / name).read_text().splitlines()]


def serve_once(w):
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()


@pytest.mark.slow
def test_checks_generate_steps_and_the_preflight_see_the_card(env):
    cfg = env["make_cfg"]("lap1")
    cfg.defaults = {**cfg.defaults, "preflight": True}
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    card = TaskCard(goal="write src/quest.txt", scope={"paths": ["src/**"]}, publish="push",
                    acceptance=[dump(env, "check.jsonl")], generate=[dump(env, "generate.jsonl")])
    w.queue.create("acme/app", "quest", render_body(card), ["fm:ready"])
    serve_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", rec
    result = w.control.task_run("acme/app#1")[2]
    pre_gen, gen = seen(env, "generate.jsonl")
    pre, final = seen(env, "check.jsonl")
    for e in (pre_gen, gen, pre, final):
        assert e["WORKCARD_CARD"] == e["FOREMAN_CARD"] == "acme/app#1" and e["WORKCARD_NUMBER"] == "1"
        assert e["WORKCARD_REPO"] == "acme/app" and e["WORKCARD_BRANCH"] == rec["branch"] == result["branch"]
        assert e["WORKCARD_GENERATION"] == "1" and e["WORKCARD_RUN_ID"] == result["run_id"]
        assert e["WORKCARD_BASE_SHA"] == result["base_sha"]
        assert e["WORKCARD_RUN_DIR"].replace("\\", "/").endswith("/.foreman")
    assert final["WORKCARD_TESTED_SHA"] == result["tested_sha"] != result["base_sha"]
    assert pre["WORKCARD_TESTED_SHA"] == pre_gen["WORKCARD_TESTED_SHA"] == result["base_sha"]   # the pre-flight checks the base
    assert "WORKCARD_TESTED_SHA" not in gen and "FOREMAN_TESTED_SHA" not in gen           # before the commit exists


@pytest.mark.slow
def test_the_merge_queue_names_the_card_and_the_merged_commit_and_nothing_of_a_run(env):
    cfg = env["make_cfg"]("lap1")
    cfg.merge = {"queue": True}
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    card = TaskCard(goal="write quests/a.txt", scope={"paths": ["quests/**"]}, publish="push",
                    acceptance=[dump(env, "check.jsonl")], generate=[dump(env, "generate.jsonl")])
    w.queue.create("acme/app", "quest", render_body(card), ["fm:ready"])
    serve_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", rec
    ok, msg = w.control.accept("acme/app#1", rec["verified"]["sha"], "me")
    assert ok, msg
    before = len(seen(env, "check.jsonl"))
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "merged", rec
    merged = seen(env, "check.jsonl")[before:]
    assert len(merged) == 1
    e, g = merged[0], seen(env, "generate.jsonl")[-1]
    for got in (e, g):
        assert got["WORKCARD_CARD"] == "acme/app#1" and got["WORKCARD_NUMBER"] == "1" and got["WORKCARD_REPO"] == "acme/app"
        assert not any(k in got for name in RUN_ONLY for k in names.env_keys(name))       # absent, not empty
    assert len(e["WORKCARD_TESTED_SHA"]) == 40 and e["FOREMAN_TESTED_SHA"] == e["WORKCARD_TESTED_SHA"]
    assert "WORKCARD_TESTED_SHA" not in g                                                # generate: before the commit

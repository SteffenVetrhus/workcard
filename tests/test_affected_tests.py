"""Affected-test selection: an opted-in card runs only the tests its changes reach; the merge queue stays full."""
import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from workcard import affected, approval, doctor, mergeq, why
from workcard.config import Config
from workcard.taskspec import Acceptance, TaskCard, parse_card, render_body

TESTS = {
    "full_on": ["server/src/Northwind.Contracts/**", "**/*.csproj", "Directory.Build.props"],
    "ignore": ["docs/**", "**/*.md"],
    "select": [
        {"name": "sim", "paths": ["server/src/Northwind.Sim/**", "server/tests/Northwind.Sim.Tests/**"],
         "dotnet_filter": "FullyQualifiedName~Northwind.Sim"},
        {"name": "realm", "paths": ["server/src/Northwind.Realm/**"], "dotnet_filter": "FullyQualifiedName~Northwind.Realm"},
        {"name": "tools", "paths": ["tools/**"], "pytest": ["tools/tests"]},
    ],
}


def cfg(tests=None, queue=True, tmp=Path(".")):
    return Config(home=tmp, tests=TESTS if tests is None else tests, merge={"queue": queue})


def card(**kw):
    return TaskCard(goal="change the combat sim", acceptance=["dotnet test server"], narrow_checks=True, **kw)


def checks(*cmds):
    return [Acceptance(cmd=c) for c in cmds]


def one(decisions):
    assert len(decisions) == 1, decisions
    return decisions[0]


# -- the decision ------------------------------------------------------------------------------------------------
def test_a_sim_only_change_narrows_dotnet_test_to_the_sim_filter(tmp_path):
    d = one(affected.plan(cfg(), card(), checks("dotnet test server"), ["server/src/Northwind.Sim/Combat.cs"], tmp_path))
    assert d["narrowed"] and d["ran"] == 'dotnet test server --filter "FullyQualifiedName~Northwind.Sim"'
    assert d["selected"] == ["FullyQualifiedName~Northwind.Sim"]
    assert affected.describe(d) == ("narrowed `dotnet test server` to FullyQualifiedName~Northwind.Sim "
                                    "(changed: server/src/Northwind.Sim/Combat.cs); the full suite runs in the merge queue")


def test_two_areas_or_their_filters_and_docs_need_no_selection(tmp_path):
    d = one(affected.plan(cfg(), card(), checks("dotnet test server -c Release"),
                          ["server/src/Northwind.Sim/A.cs", "server/src/Northwind.Realm/B.cs", "docs/notes.md"], tmp_path))
    assert d["ran"] == ('dotnet test server -c Release --filter '
                        '"(FullyQualifiedName~Northwind.Sim)|(FullyQualifiedName~Northwind.Realm)"')


@pytest.mark.parametrize("changed, why_", [
    (["server/src/Northwind.Contracts/Ids.cs", "server/src/Northwind.Sim/A.cs"], "full_on"),
    (["server/src/Northwind.Sim/Northwind.Sim.csproj"], "full_on"),
    (["Directory.Build.props"], "full_on"),
    (["Server.csproj"], "full_on"),                                      # **/ also matches at the root
    (["server/src/Northwind.Sim/A.cs", "server/src/Northwind.Persistence/Db.cs"], "matches no"),
    (["tools/build.py"], "has no dotnet_filter"),                        # a pytest-only entry never narrows dotnet
    (["docs/a.md"], "no changed path selects"),
    ([], "no changed path selects"),
    (None, "could not list"),
])
def test_any_doubt_runs_the_command_as_written(tmp_path, changed, why_):
    d = one(affected.plan(cfg(), card(), checks("dotnet test server"), changed, tmp_path))
    assert not d["narrowed"] and d["ran"] == "dotnet test server" and why_ in d["reason"], d


def test_cards_that_did_not_opt_in_are_untouched_and_the_team_default_applies(tmp_path):
    plain = TaskCard(goal="change the combat sim", acceptance=["dotnet test server"])
    assert affected.plan(cfg(), plain, checks("dotnet test server"), ["server/src/Northwind.Sim/A.cs"], tmp_path) == []
    on = cfg({**TESTS, "narrow": True})
    assert one(affected.plan(on, plain, checks("dotnet test server"), ["server/src/Northwind.Sim/A.cs"], tmp_path))["narrowed"]
    off = TaskCard(goal="change the combat sim", acceptance=["dotnet test server"], narrow_checks=False)
    assert affected.plan(on, off, checks("dotnet test server"), ["server/src/Northwind.Sim/A.cs"], tmp_path) == []
    assert parse_card(render_body(card())).narrow_checks is True


def test_no_merge_queue_baseline_integration_or_bad_config_means_full(tmp_path):
    ch = ["server/src/Northwind.Sim/A.cs"]
    assert "merge queue is off" in one(affected.plan(cfg(queue=False), card(), checks("dotnet test server"), ch, tmp_path))["reason"]
    assert not one(affected.plan(cfg(), card(baseline=True), checks("dotnet test server"), ch, tmp_path))["narrowed"]
    assert not one(affected.plan(cfg(), card(), checks("dotnet test server"), ch, tmp_path, integrating=True))["narrowed"]
    bad = {**TESTS, "full_on": "server/**"}                              # a string, not a list: never half-read
    assert "errors" in one(affected.plan(cfg(bad), card(), checks("dotnet test server"), ch, tmp_path))["reason"]


@pytest.mark.parametrize("cmd", ['dotnet test server --filter "Category=Fast"', "dotnet test server -- RunConfiguration.X=1",
                                 "dotnet test server && echo hi", "dotnet test server > out.txt"])
def test_commands_with_their_own_filter_or_shell_operators_stay_full(tmp_path, cmd):
    d = one(affected.plan(cfg(), card(), checks(cmd), ["server/src/Northwind.Sim/A.cs"], tmp_path))
    assert not d["narrowed"] and d["ran"] == cmd


def test_pytest_paths_are_replaced_by_the_selection_inside_them(tmp_path):
    (tmp_path / "tools" / "tests").mkdir(parents=True)
    (tmp_path / "server").mkdir()
    ch = ["tools/gen.py"]
    d = one(affected.plan(cfg(), card(), checks("python -m pytest tools -q -n 2"), ch, tmp_path))
    assert d["ran"] == "python -m pytest -q -n 2 tools/tests"
    d = one(affected.plan(cfg(), card(), checks("uv run pytest -x"), ch, tmp_path))
    assert d["ran"] == "uv run pytest -x tools/tests"
    d = one(affected.plan(cfg(), card(), checks("pytest server"), ch, tmp_path))      # selection outside its paths
    assert not d["narrowed"] and "inside" in d["reason"]
    d = one(affected.plan(cfg(), card(), checks("pytest tools/tests"), ch, tmp_path))
    assert not d["narrowed"] and "already" in d["reason"]
    d = one(affected.plan(cfg(), card(), checks("pytest tools --timeout 60"), ch, tmp_path))  # a known value option
    assert d["ran"] == "pytest --timeout 60 tools/tests"
    d = one(affected.plan(cfg(), card(), checks("pytest tools --my-plugin-opt 60"), ch, tmp_path))  # unreadable argument
    assert not d["narrowed"] and "cannot tell" in d["reason"]


def test_each_command_kind_is_judged_on_its_own(tmp_path):
    (tmp_path / "tools" / "tests").mkdir(parents=True)
    ds = affected.plan(cfg(), card(), checks("dotnet test server", "pytest tools", "node --test"),
                       ["tools/gen.py"], tmp_path)
    assert [(d["cmd"], d["narrowed"]) for d in ds] == [("dotnet test server", False), ("pytest tools", True)]
    ran = affected.apply(checks("dotnet test server", "pytest tools", "node --test"), ds)
    assert [a.cmd for a in ran] == ["dotnet test server", "pytest tools/tests", "node --test"]


# -- validation (work doctor) ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("entry, words", [
    ({"paths": ["server/**"], "dotnet_filter": 'FullyQualifiedName~X" & calc.exe & "'}, "not a plain filter"),
    ({"paths": ["server/**"], "dotnet_filter": "FullyQualifiedName~%PATH%"}, "not a plain filter"),
    ({"paths": ["server/**"], "dotnet_filter": "Name~$(whoami)"}, "not a plain filter"),
    ({"paths": ["server/**"], "dotnet_filter": "(A|B"}, "not a plain filter"),
    ({"paths": ["tools/**"], "pytest": ["../outside"]}, "relative test paths"),
    ({"paths": ["tools/**"], "pytest": ["--co"]}, "relative test paths"),
    ({"paths": ["tools/**"], "pytest": "tools/tests"}, "relative test paths"),
    ({"paths": ["tools/**"]}, "selects nothing"),
    ({"dotnet_filter": "X"}, "needs paths"),
    ({"paths": ["tools/**"], "pytest": ["t"], "dotnet": "x"}, "unknown key"),
])
def test_bad_entries_are_named_by_fm_doctor(entry, words):
    raw = {"select": [entry]}
    assert any(words in p for p in affected.problems(raw)), affected.problems(raw)
    found = doctor.tests_checks(SimpleNamespace(tests=raw))
    assert found and found[0].status == doctor.WARN and words in found[0].detail
    assert affected.problems(TESTS) == [] and doctor.tests_checks(SimpleNamespace(tests=TESTS))[0].status == doctor.OK
    assert affected.problems({"narow": True}) and doctor.tests_checks(SimpleNamespace(tests={})) == []


def test_tests_table_loads_from_team_toml_and_reloads(tmp_path, monkeypatch):
    from workcard import config
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "team.toml").write_text(
        '[tests]\nnarrow = true\nfull_on = ["**/*.csproj"]\n[[tests.select]]\npaths = ["tools/**"]\npytest = ["tools/tests"]\n')
    c = config.load(tmp_path / "worker.toml")
    assert c.tests["narrow"] is True and c.tests["select"][0]["pytest"] == ["tools/tests"]
    assert "tests" in config.RELOADABLE


# -- the merge queue never trusts a narrowed pass -----------------------------------------------------------------
def test_merge_queue_does_not_skip_a_heavy_check_that_passed_only_narrowed(tmp_path):
    import workcard.state as st
    root = tmp_path / "control"
    run = root / "runs" / st.key_path("acme/app#1") / "r1"
    run.mkdir(parents=True)
    (run / "result.json").write_text(json.dumps({"tested_sha": "a" * 40, "evidence_valid": True, "stages": [
        {"cmd": "dotnet test server", "status": "passed", "narrowed": {"ran": 'dotnet test server --filter "X"'}},
        {"cmd": "unity build", "status": "passed"}]}))
    q = mergeq.MergeQueue.__new__(mergeq.MergeQueue)
    q.cfg, q.control = SimpleNamespace(merge={"queue": True}), SimpleNamespace(root=root)
    rec = {"key": "acme/app#1", "accepted": {"sha": "a" * 40}, "verified": {"sha": "a" * 40, "run_id": "r1"}}
    trusted = q._trusted_heavy(rec)
    assert "unity build" in trusted and "dotnet test server" not in trusted


# -- work why -------------------------------------------------------------------------------------------------------
def test_fm_why_says_what_was_selected_and_why():
    rec = {"state": "verified", "narrowed": [
        {"cmd": "dotnet test server", "ran": "x", "narrowed": True, "selected": ["FullyQualifiedName~Northwind.Sim"],
         "changed": ["server/src/Northwind.Sim/Combat.cs"], "reason": "r"},
        {"cmd": "pytest tools", "ran": "pytest tools", "narrowed": False, "selected": [], "changed": [],
         "reason": "tools/x.py has no pytest selection"}]}
    lines = why.selection_lines(rec)
    assert lines == ["  · narrowed `dotnet test server` to FullyQualifiedName~Northwind.Sim "
                     "(changed: server/src/Northwind.Sim/Combat.cs); the full suite runs in the merge queue",
                     "  · ran `pytest tools` in full: tools/x.py has no pytest selection"]
    assert why.selection_lines({"state": "ready", "narrowed": rec["narrowed"]}) == []


# -- end to end: a worker run narrows, the merge queue runs it in full --------------------------------------------
FAKE_DOTNET = '''import json, os, sys
with open(os.environ["FAKE_DOTNET_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
print("Passed!  - Failed:     0, Passed:     3, Skipped:     0, Total:     3")
'''


@pytest.mark.slow
def test_a_worker_run_narrows_and_the_merge_queue_runs_the_card_command_in_full(env, tmp_path, monkeypatch):
    from workcard.queue import FileQueue
    from workcard.worker import Worker
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake_dotnet.py").write_text(FAKE_DOTNET)
    if os.name == "nt":
        (bin_dir / "dotnet.cmd").write_text(f'@"{sys.executable}" "%~dp0fake_dotnet.py" %*\r\n')
    else:
        (bin_dir / "dotnet").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/fake_dotnet.py" "$@"\n')
        (bin_dir / "dotnet").chmod(0o755)
    log = tmp_path / "dotnet.log"
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_DOTNET_LOG", str(log))
    c = env["make_cfg"]("lap1")
    c.merge, c.tests = {"queue": True}, TESTS
    w = Worker(c, queue=FileQueue(env["qdir"]), log=lambda m: None)
    path = "server/src/Northwind.Sim/Combat.cs"
    body = render_body(TaskCard(goal=f"write {path}", acceptance=["dotnet test server"], scope={"paths": ["server/**"]},
                                publish="push", narrow_checks=True))
    w.queue.create("acme/app", f"write {path}", body, ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=180)
    w.control.refresh()
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", rec
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls == [["test", "server", "--filter", "FullyQualifiedName~Northwind.Sim"]]
    assert rec["narrowed"][0]["narrowed"] and rec["narrowed"][0]["changed"] == [path]
    res = json.loads(next((c.control_dir / "runs").rglob("result.json")).read_text())
    stage = res["stages"][0]
    assert stage["cmd"] == "dotnet test server" and "--filter" in stage["narrowed"]["ran"]
    ev = json.loads(next((c.home).rglob("evidence.json")).read_text())
    assert ev["stages"][0]["narrowed"]["selected"] == ["FullyQualifiedName~Northwind.Sim"]
    comments = "\n".join(w.queue.comments("acme/app", 1))
    assert "narrowed `dotnet test server` to FullyQualifiedName~Northwind.Sim (changed: " + path in comments
    ok, msg = w.control.accept("acme/app#1", rec["verified"]["sha"], "me")
    assert ok, msg
    mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task("acme/app#1")["state"] == "merged"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls[1:] == [["test", "server"]]                          # the queue ran the card's command as written

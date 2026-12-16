"""Two speed fixes measured on the Northwind board (2026-11-10): 89 of 300 runs blocked (15.4 h), mostly cards
re-dispatched generation after generation for the same block (#1000 ran seven), and 28 runs of the unfiltered
`dotnet test server` (4.5 h) on old cards.

1. A card blocked twice in a row for the same cause on the same card text is stopped: no mandate or lead retries it,
   the director's desk shows it, one comment names the cause; an edit (new approved text) or `work retry` clears it.
   Filing-time lint warns when a check runs a test file the card's scope cannot change.
2. team.toml `[cards] forbid_acceptance` refuses unfiltered full suites at filing (work task new / lint, MCP validate and
   create, plans, recipes); the merge queue's Main red cards and team.toml schedules are exempt."""
import argparse
import sys

import pytest

from workcard import actions, approval, cli, mandate, mcp_server, planner, state, studio
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import (CardError, TaskCard, cards_problems, check_targets, forbidden_acceptance, lint,
                              render_body, scope_conflicts)
from workcard.worker import Running, Worker, _block_cause
from tests.test_studio_assets import LocalControl

K = "acme/app#1"


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def _claim(ctl, key, gen):
    rec = state.read(ctl.root, key)
    rec.update(state="claimed", generation=gen, run_id=f"r{gen}")
    state.write(ctl.root, rec)
    (ctl.root / "claims" / "acme__app").mkdir(parents=True, exist_ok=True)
    (ctl.root / "claims" / "acme__app" / f"{key.split('#')[1]}.json").write_text(
        '{"key": "%s", "run_id": "r%d", "generation": %d, "worker": "lap1", "expires_at": "2999-01-01T00:00:00+00:00"}'
        % (key, gen, gen))


def _block(ctl, gen, cause, card="d1", key=K, **fields):
    _claim(ctl, key, gen)
    failure = {"generation": gen, "cause": cause, "card": card}
    assert ctl.submit(key, f"r{gen}", gen, None, "blocked",
                      {"blocked_reason": "checks failed", "failed_checks": ["dotnet test server --filter X"],
                       "failure": failure, **fields})
    return ctl.task(key)


GEOMETRY = state.block_cause("checks", ["dotnet test server --filter FullyQualifiedName~EmberfallGeometryTests"])


# -- 1. identical retry loops ------------------------------------------------------------------------------------------
def test_the_cause_names_the_reason_class_and_the_failing_commands():
    assert _block_cause(True, [], [], [], True) == "no-changes"
    assert _block_cause(False, [{"cmd": "b"}, {"cmd": "a"}], [], [], True) == "checks: a | b"     # order does not matter
    assert _block_cause(False, [], ["Assets/x.prefab"], [], True) == "binary: Assets/x.prefab"
    assert _block_cause(False, [], [], [{"metric": "frame_ms"}], True) == "metrics: frame_ms"
    assert _block_cause(False, [], [], [], False) == "evidence"


def test_two_identical_blocks_stop_the_card_and_escalate_it_once(world):
    cfg, q, ctl, w = world
    rec = _block(ctl, 1, GEOMETRY)
    assert rec["repeat_block"]["count"] == 1 and not rec["repeat_block"].get("stopped")
    assert not state.repeat_stop(rec, "d1")
    rec = _block(ctl, 2, GEOMETRY)
    assert rec["repeat_block"]["stopped"] == 2 and rec["repeat_block"]["generations"] == [1, 2]
    assert "2 times in a row" in state.repeat_stop(rec, "d1") and GEOMETRY in state.repeat_stop(rec, "d1")
    esc = rec["triage"][-1]
    assert esc["action"] == "escalate" and esc["by"] == "foreman" and esc["generation"] == 2 and GEOMETRY in esc["note"]
    rec = _block(ctl, 3, GEOMETRY)                              # dispatched anyway: still stopped, no second escalation
    assert rec["repeat_block"]["stopped"] == 2 and len(rec["triage"]) == 1


def test_a_different_cause_or_an_edited_card_starts_a_new_streak(world):
    cfg, q, ctl, w = world
    _block(ctl, 1, GEOMETRY)
    rec = _block(ctl, 2, "no-changes")
    assert rec["repeat_block"]["count"] == 1 and not state.repeat_stop(rec)
    rec = _block(ctl, 3, "no-changes", card="d2")                # the card text changed in between
    assert rec["repeat_block"]["count"] == 1 and not state.repeat_stop(rec)
    rec = _block(ctl, 4, "no-changes", card="d2")
    assert state.repeat_stop(rec, "d2") and not state.repeat_stop(rec, "d3")   # an edit since the stop lifts it


def test_tooling_blocks_neither_count_nor_break_the_streak_and_a_pass_ends_it(world):
    cfg, q, ctl, w = world
    _block(ctl, 1, GEOMETRY)
    rec = _block(ctl, 2, GEOMETRY, tooling={"kind": "permission", "reason": "refused", "refusals": []})
    assert rec["repeat_block"]["count"] == 1
    rec = _block(ctl, 3, GEOMETRY)
    assert rec["repeat_block"]["stopped"] == 3 and rec["repeat_block"]["generations"] == [1, 3]
    _claim(ctl, K, 4)
    assert ctl.submit(K, "r4", 4, None, "verified", {})
    assert "repeat_block" not in ctl.task(K)


def test_a_stopped_card_is_not_retried_by_a_mandate_until_edited_or_retried(world):
    cfg, q, ctl, w = world
    card = TaskCard(goal="move the Emberfall gate", acceptance=["dotnet test server --filter EmberfallGeometryTests"],
                    milestone="M")
    q.create("acme/app", "gate", render_body(card), ["fm:proposed"])
    mandate.approve(q, ctl, cfg, "M", "owner@lap1", max_attempts=9)
    digest = approval.digest(q.get("acme/app", 1))
    _block(ctl, 1, GEOMETRY, card=digest)
    _block(ctl, 2, GEOMETRY, card=digest)
    q.set_state("acme/app", 1, "blocked")
    w._load_mandates()
    m, st = w._mandates["M"]
    w._retry_failed_checks("M", m, st, q.list("acme/app"))
    assert ctl.task(K)["state"] == "blocked"                    # 9 attempts allowed, but the same block would repeat
    # the director edits the card (and the mandate pins the new text): the mandate may retry it again
    i = q.get("acme/app", 1)
    i.body += "\nScope now includes the geometry tests."
    q._save(i)
    approval.record(ctl, [q.get("acme/app", 1)], "owner@lap1")
    w._retry_failed_checks("M", m, st, q.list("acme/app"))
    assert ctl.task(K)["state"] == "ready"


def test_fm_retry_clears_the_stop(world):
    cfg, q, ctl, w = world
    q.create("acme/app", "gate", render_body(TaskCard(goal="move the Emberfall gate", acceptance=["true"])),
             ["fm:blocked"])
    _block(ctl, 1, "no-changes")
    _block(ctl, 2, "no-changes")
    assert state.repeat_stop(ctl.task(K))
    assert actions.retry(cfg, q, ctl, K)[0]
    rec = ctl.task(K)
    assert rec["state"] == "ready" and not state.repeat_stop(rec)


def test_the_stopping_run_comments_once_and_skips_the_lead(world):
    cfg, q, ctl, w = world
    q.create("acme/app", "gate", render_body(TaskCard(goal="move the Emberfall gate", acceptance=["true"])),
             ["fm:blocked"])
    issue = q.get("acme/app", 1)
    r = Running(K, "r1", "fake", "agent", "acme/app", ["**"], True)
    r.generation = 1
    _block(ctl, 1, GEOMETRY)
    assert not w._say_stopped(issue, r) and q.comments("acme/app", 1) == []
    r.generation = 2
    _block(ctl, 2, GEOMETRY)
    assert w._say_stopped(issue, r)
    said = q.comments("acme/app", 1)
    assert len(said) == 1 and "stopped" in said[0] and GEOMETRY in said[0] and "work retry" in said[0]


def test_a_stopped_card_waits_for_you_on_the_dashboard_and_in_fm_why():
    from workcard import dashboard
    from types import SimpleNamespace
    rec = {"state": "blocked", "failed_checks": ["x"], "repeat_block": {"stopped": 2, "count": 2, "cause": "no-changes",
                                                                          "card": "d"}}
    i = SimpleNamespace(state="blocked")
    assert dashboard._owner(i, object(), rec, [], None, {"auto": True}) == "you"
    assert dashboard._owner(i, object(), {**rec, "repeat_block": None}, [], None, {"auto": True}) == "Workcard (retrying)"


# -- 1b. checks that target a file the card may not change -----------------------------------------------------------
def test_check_targets_finds_test_files_and_filtered_names():
    files, names = check_targets("cd tools && node --test lib/geometry.mjs")
    assert files == ["tools/lib/geometry.mjs"]
    files, names = check_targets('dotnet test server --filter "FullyQualifiedName~EmberfallGeometryTests"')
    assert files == [] and "EmberfallGeometryTests" in names
    assert check_targets("python -m pytest tests/test_zone.py::test_gate -q")[0] == ["tests/test_zone.py"]
    assert check_targets("pwsh build.ps1 journey")[0] == []                      # a script, not a test file
    assert check_targets("test -f tests/test_zone.py")[0] == []                  # checks it exists, runs nothing


def test_lint_warns_when_a_check_runs_a_test_outside_the_scope_or_forbidden():
    out = TaskCard(goal="move the Emberfall gate", acceptance=["node --test tools/zone/geometry.test.mjs"],
                   scope={"paths": ["server/Sim/Zones/**"]})
    assert any("outside scope.paths" in w and "tools/zone/geometry.test.mjs" in w for w in lint(out))
    forbidden = TaskCard(goal="move the Emberfall gate", acceptance=["python -m pytest tests/test_geometry.py"],
                         scope={"paths": ["**"], "forbid": ["tests/test_geometry.py"]})
    assert any("scope.forbid forbids" in w for w in scope_conflicts(forbidden))
    by_name = TaskCard(goal="move the Emberfall gate",
                       acceptance=["dotnet test server --filter FullyQualifiedName~EmberfallGeometryTests"],
                       scope={"paths": ["server/Sim/**"], "forbid": ["server/Tests/Zones/EmberfallGeometryTests.cs"]})
    assert any("EmberfallGeometryTests" in w and "forbid" in w for w in scope_conflicts(by_name))
    inside = TaskCard(goal="move the Emberfall gate", acceptance=["node --test tools/zone/geometry.test.mjs"],
                      scope={"paths": ["tools/zone/**"]})
    assert scope_conflicts(inside) == []


# -- 2. no unfiltered full suites in cards ---------------------------------------------------------------------------
def rules(*r):
    return Config(home=None, cards={"forbid_acceptance": list(r)})


def test_an_unfiltered_full_suite_is_refused_and_a_filtered_one_is_not():
    cfg = rules("dotnet test server")
    bad = TaskCard(goal="move the Emberfall gate", acceptance=["dotnet test server"])
    errs = forbidden_acceptance(bad, cfg)
    assert len(errs) == 1 and "--filter" in errs[0] and "full_check" in errs[0]
    for ok in ("dotnet test server --filter FullyQualifiedName~Emberfall", "dotnet test server --filter=Category=Fast",
               "dotnet test server/Northwind.Sim.Tests", "dotnet build server"):
        assert forbidden_acceptance(TaskCard(goal="move the Emberfall gate", acceptance=[ok]), cfg) == [], ok
    for no in ("cd repo && dotnet test server --no-build", "dotnet test ./server/", "dotnet  test  server"):
        assert forbidden_acceptance(TaskCard(goal="move the Emberfall gate", acceptance=[no]), cfg), no
    assert forbidden_acceptance(bad, Config(home=None)) == []                      # no rule, no refusal


def test_os_commands_targets_and_table_rules_are_checked():
    cfg = rules({"cmd": "pytest", "unless": ["-k", "--lf"]})
    cfg.defaults = {"targets": {"windows": "pytest {target}", "posix": "pytest -k {target}"}}
    assert forbidden_acceptance(TaskCard(goal="run the zone tests", acceptance=[{"os": {"linux": "pytest -q"}}]), cfg)
    assert forbidden_acceptance(TaskCard(goal="run the zone tests", acceptance=["pytest -k zone"]), cfg) == []
    assert forbidden_acceptance(TaskCard(goal="run the zone tests", acceptance=[{"target": "zone"}]), cfg)  # windows


def test_a_misspelt_cards_table_is_refused_like_other_team_settings():
    assert cards_problems({"forbid_acceptence": ["dotnet test server"]})
    assert cards_problems({"forbid_acceptance": "dotnet test server"})
    assert cards_problems({"forbid_acceptance": [{"cmd": "x", "unles": []}]})
    assert cards_problems({"forbid_acceptance": ["dotnet test server", {"cmd": "pytest", "unless": ["-k"]}]}) == []
    assert any("[cards]" in p for p in studio.problems({"cards": {"forbid": []}}))


def test_plans_and_recipes_refuse_it_but_schedules_do_not(world):
    cfg, q, ctl, w = world
    cfg.cards = {"forbid_acceptance": ["dotnet test server"]}
    leaf = {"title": "gate", "goal": "move the Emberfall gate", "size": "S", "acceptance": ["dotnet test server"]}
    with pytest.raises(CardError, match="full suite"):
        planner.validate_tree([leaf], TaskCard(goal="the Emberfall pass", size="L"), cfg=cfg)
    assert planner.validate_tree([leaf], TaskCard(goal="the Emberfall pass", size="L"))       # no settings given
    from workcard import recipes
    r = {"nightly": recipes.Recipe("nightly", "", {}, {"card": {"title": "Nightly", "goal": "nightly full suite run",
                                                                "acceptance": ["dotnet test server"]}}, "test")}
    with pytest.raises(CardError, match="full suite"):
        recipes.file(cfg, q, ctl, "acme/app", r, "nightly", {})
    n, _ = recipes.file(cfg, q, ctl, "acme/app", r, "nightly", {}, scheduled=True)
    assert q.get("acme/app", n)


def _home(tmp_path, monkeypatch, team=""):
    home = tmp_path / "fm-home"
    (home / "control").mkdir(parents=True)
    (home / "worker.toml").write_text('host = "lap1"\n', encoding="utf-8")
    (home / "control" / "team.toml").write_text(team, encoding="utf-8")
    monkeypatch.setenv("FOREMAN_HOME", str(home))


def test_fm_task_lint_and_mcp_validate_refuse_it(tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch, '[cards]\nforbid_acceptance = ["dotnet test server"]\n')
    f = tmp_path / "card.md"
    f.write_text(render_body(TaskCard(goal="move the Emberfall gate", acceptance=["dotnet test server"])), encoding="utf-8")
    with pytest.raises(SystemExit, match="INVALID.*--filter"):
        cli.main(["task", "lint", "--file", str(f)])
    f.write_text(render_body(TaskCard(goal="move the Emberfall gate", acceptance=["dotnet test server --filter Gate"])),
                 encoding="utf-8")
    cli.main(["task", "lint", "--file", str(f)])
    assert "OK:" in capsys.readouterr().out
    with pytest.raises(mcp_server.ToolError, match="full suite"):
        mcp_server.call("foreman_validate_card", {"card": {"goal": "move the Emberfall gate",
                                                           "acceptance": ["dotnet test server"]}})
    out = mcp_server.call("foreman_validate_card", {"card": {"goal": "move the Emberfall gate",
                                                             "acceptance": ["node --test tools/geometry.test.mjs"],
                                                             "scope": {"paths": ["server/**"]}}})
    assert "goal:" in out and "outside scope.paths" in out                        # lint warnings come back too


def test_a_main_red_card_the_merge_queue_pinned_is_exempt_but_its_proposal_and_a_persons_are_not(world, monkeypatch, capsys):
    from workcard import mergeq
    cfg, q, ctl, w = world
    cfg.cards = {"forbid_acceptance": ["dotnet test server"]}
    monkeypatch.setattr(cli, "_ctx", lambda *a, **k: (cfg, q, ctl))
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    key = mc._file("acme/app", "main", "a" * 40, {"cmd": "dotnet test server", "status": "failed", "tail": "boom"}, [])
    # 2026-11-24: the queue files a proposal and pins nothing, so the whole-suite check is refused until it is split
    with pytest.raises(SystemExit, match="INVALID"):
        cli.cmd_task_lint(argparse.Namespace(file=None, target=key, fix=False))
    capsys.readouterr()
    approval.record(ctl, [q.get(*key.split("#")[:1], int(key.split("#")[1]))], f"{approval.MERGE_QUEUE_APPROVER}acme/app")
    cli.cmd_task_lint(argparse.Namespace(file=None, target=key, fix=False))      # a card pinned before that stays exempt
    assert "OK:" in capsys.readouterr().out
    n = q.create("acme/app", "by hand", render_body(TaskCard(goal="make main green again", acceptance=["dotnet test server"])),
                 ["fm:proposed"])
    approval.record(ctl, [q.get("acme/app", n)], "owner@lap1")
    with pytest.raises(SystemExit, match="INVALID"):
        cli.cmd_task_lint(argparse.Namespace(file=None, target=f"acme/app#{n}", fix=False))

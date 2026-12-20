"""Seven fixes from the Northwind board, 2026-11-10 (afternoon):

1. Comma-joined values (`--paths a,b,c`, `--caps a,b`) are split into entries everywhere a card is filed; filing refuses
   a card that still has one.
2. A correction waiting for `work approve` is named on work status' REVIEW line and the director's desk, and is approved
   automatically when its original was ([defaults] auto_approve_corrections = false turns that off).
3. A scope that matches nothing in the repo (and could not be new) is refused at filing; a run whose every change was
   reverted as out of scope blocks with that reason instead of "no changes".
4. `work cancel` of a card others depend on names them and needs --drop-deps or --keep (foreman_cancel: deps).
5. `work land <card> --pr <n>` marks a card merged because a reviewed, merged PR landed its work.
6. Filing warns when a card's scope overlaps many ready/claimed cards ([cards] overlap_warn).
7. `[merge] path_checks` run a check on the merged result when a card touches those paths, and refuse a failing merge."""
import argparse
import subprocess

import pytest

from workcard import actions, approval, cli, mandate, mcp_server, mergeq, planner, recipes, state, studio
from workcard.board import review_line, status_lines
from workcard.taskspec import (TaskCard, cards_problems, comma_problems, filing_errors, filing_warnings, overlap_warnings,
                              parse_card, render_body, repo_files, split_commas, split_joined, unmatched_scope)
from workcard.worker import scope_mismatch
from tests.test_gap_fixes import K, SHA, add, set_rec, verified_with_review, world  # noqa: F401  (fixture)

GOAL = "move the Emberfall gate"


# -- 1. comma-joined values ---------------------------------------------------------------------------------------------
def test_comma_joined_values_are_split_into_entries():
    assert split_commas(["a,b", " c ", "d, ,e"]) == ["a", "b", "c", "d", "e"]
    assert split_commas("x, y") == ["x", "y"] and split_commas(None) == []
    raw = {"goal": GOAL, "acceptance": ["true"], "scope": {"paths": ["server/a/**,server/b/**"], "forbid": "x,y"},
           "requires": {"caps": ["unity,blender"]}, "depends_on": ["12,#13"], "exclusive": ["Assets/A.unity,Assets/B.unity"]}
    card = TaskCard.model_validate(split_joined(raw))
    assert card.scope.paths == ["server/a/**", "server/b/**"] and card.scope.forbid == ["x", "y"]
    assert card.requires.caps == ["unity", "blender"] and card.depends_on == [12, 13]
    assert card.exclusive == ["Assets/A.unity", "Assets/B.unity"]
    assert raw["scope"]["paths"] == ["server/a/**,server/b/**"]          # the caller's dict is not changed
    assert comma_problems(card) == []


def test_filing_refuses_a_card_that_still_has_a_comma_joined_value():
    card = TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["a/**,b/**"]}, requires={"caps": ["unity,gpu"]})
    errs = comma_problems(card)
    assert len(errs) == 2 and "scope.paths entry `a/**,b/**` contains a comma" in errs[0] and "`a/**` `b/**`" in errs[0]
    assert "requires.caps entry `unity,gpu`" in errs[1] and "no worker ever claims" in errs[1]
    assert filing_errors(card) == errs
    assert comma_problems(TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["a/**", "b/**"]})) == []


def test_fm_task_new_splits_paths_caps_and_depends(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_task_new(argparse.Namespace(
        repo="acme/app", title="t", goal=GOAL, accept=["true"], size="S", paths=["server/a/**,server/b/**", "docs/x.md"],
        forbid=["x,y"], minutes=None, tool_calls=None, tokens=None, files=None, agent="any", caps=["unity,blender"],
        depends=["4,5"], serial=False, type="agent", runner=None, arg=None, state="proposed", notes=None))
    card = parse_card(q.get("acme/app", 1).body)
    assert card.scope.paths == ["server/a/**", "server/b/**", "docs/x.md"] and card.scope.forbid == ["x", "y"]
    assert card.requires.caps == ["unity", "blender"] and card.depends_on == [4, 5]


def test_the_cli_parser_takes_comma_joined_depends(world, monkeypatch):
    cfg, q, ctl, _ = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.main(["task", "new", "acme/app", "--title", "t", "--goal", GOAL, "--accept", "true", "--state", "proposed",
              "--paths", "a/**,b/**", "--depends", "7,8", "--caps", "x,y"])
    card = parse_card(q.get("acme/app", 1).body)
    assert card.scope.paths == ["a/**", "b/**"] and card.depends_on == [7, 8] and card.requires.caps == ["x", "y"]


def test_mcp_validate_and_create_split_and_lint_refuses_a_hand_written_comma(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    from workcard import config
    monkeypatch.setattr(config, "load", lambda: cfg)
    joined = {"goal": GOAL, "acceptance": ["true"], "scope": {"paths": ["a/**,b/**"]}}
    out = mcp_server.call("foreman_validate_card", {"card": joined})
    assert "- a/**\n" in out and "- b/**" in out and "a/**,b/**" not in out
    created = mcp_server.call("foreman_create_task", {"title": "t", "card": joined})
    assert "acme/app#1" in created and parse_card(q.get("acme/app", 1).body).scope.paths == ["a/**", "b/**"]
    # a card written by hand with the comma inside one entry: work task lint refuses it
    q.create("acme/app", "hand", render_body(TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["a/**,b/**"]})),
             ["fm:proposed"])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.cmd_task_lint(argparse.Namespace(target="acme/app#2", file=None, fix=False))
    assert "INVALID: scope.paths entry `a/**,b/**` contains a comma" in str(e.value)


def test_plans_and_recipes_split_comma_joined_values(world):
    cfg, q, ctl, _ = world
    leaf = {"title": "x", "goal": GOAL, "size": "S", "acceptance": ["true"], "scope": {"paths": "a/**, b/**"},
            "requires": {"caps": "unity,gpu"}}
    nodes = planner.validate_tree([leaf], TaskCard(goal="the Emberfall pass", size="L"), cfg=cfg)
    assert nodes[0].card.scope.paths == ["a/**", "b/**"] and nodes[0].card.requires.caps == ["unity", "gpu"]
    r = recipes.Recipe(name="joined", description="", params={}, body={"card": {
        "title": "joined", "goal": GOAL, "acceptance": ["true"], "scope": {"paths": ["a/**,b/**"]}}}, source="test")
    n, _ = recipes.file(cfg, q, ctl, "acme/app", {"joined": r}, "joined", {})
    assert parse_card(q.get("acme/app", n).body).scope.paths == ["a/**", "b/**"]


# -- 2. corrections waiting for approval --------------------------------------------------------------------------------
def test_a_correction_of_an_approved_card_is_approved_automatically(world):
    cfg, q, ctl, _ = world
    n = add(q, state_="verified")
    approval.record(ctl, [q.get("acme/app", n)], "owner@lap1")
    verified_with_review(ctl)
    new, why = mandate.settle(q, ctl, cfg, K, SHA)
    fix = q.get("acme/app", 2)
    assert new == "acme/app#2" and not mandate.needs_approval(why) and "approved automatically" in why
    assert fix.state == "ready" and approval.approved_by(ctl, fix) == f"{mandate.AUTO_APPROVER}owner@lap1"
    assert "auto_approve_corrections = false" in why


def test_auto_approval_can_be_turned_off_and_needs_the_original_approved(world):
    cfg, q, ctl, _ = world
    cfg.defaults = {**(cfg.defaults or {}), "auto_approve_corrections": False}
    n = add(q, state_="verified")
    approval.record(ctl, [q.get("acme/app", n)], "owner@lap1")
    verified_with_review(ctl)
    new, why = mandate.settle(q, ctl, cfg, K, SHA)
    assert mandate.needs_approval(why) and q.get("acme/app", 2).state == "proposed"
    cfg.defaults["auto_approve_corrections"] = True                  # on, but the original's text changed since
    i = q.get("acme/app", n)
    i.body = i.body.replace("build the quest log", "build the quest log, edited")
    q._save(i)
    assert mandate.auto_approver(cfg, q, ctl, K, None, None, {}) is None
    approval.record(ctl, [q.get("acme/app", n)], "owner@lap1")
    assert mandate.auto_approver(cfg, q, ctl, K, None, None, {}) == f"{mandate.AUTO_APPROVER}owner@lap1"
    assert mandate.auto_approver(cfg, q, ctl, K, None, "Hold", {"Hold": {}}) is None   # into another mandate's rules


def test_a_waiting_correction_is_on_the_review_line_and_the_desk(world):
    cfg, q, ctl, _ = world
    add(q, state_="verified", team="quests")
    verified_with_review(ctl)
    new, why = mandate.settle(q, ctl, cfg, K, SHA)                     # the original was never approved: waits
    assert mandate.needs_approval(why)
    cards = {i.key: parse_card(i.body) for i in q.list("acme/app")}
    recs = {r["key"]: r for r in ctl.tasks()}
    rn = studio.review_needs(cfg, q.list("acme/app"), cards, recs)
    assert rn["approve"] == [("acme/app#2", "acme/app#1")]
    line = review_line(rn)
    assert "1 correction(s) NEED APPROVAL (work approve acme/app#2)" in line
    lines = status_lines(cfg, q, ctl)
    assert any(l.startswith("REVIEW") and "NEED APPROVAL" in l for l in lines)
    cfg.teams = {"quests": {"title": "Quests", "lanes": ["quests"]}}
    from workcard import dashboard
    sv = dashboard.studio_view(cfg, q.list("acme/app"), cards, recs, [], [], lambda k: recs.get(k) or {}, 0.0, None)
    row = next(d for d in sv["desk"] if d["key"] == "acme/app#2")
    assert row["kind"] == "approve" and row["label"] == "Needs approval" and row["accept"] == "work approve acme/app#2"


# -- 3. scope that matches nothing --------------------------------------------------------------------------------------
FILES = ["server/content/zones/emberfall/geometry.json", "server/src/Sim/Gate.cs", "tools/unity-logic-tests/A.cs",
         "README.md"]


def test_a_scope_that_matches_nothing_and_could_not_be_new_is_refused():
    def errs(*paths):
        return unmatched_scope(TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": list(paths)}), FILES, "acme/app")
    assert errs("server/src/**", "server/content/zones/emberfall/geometry.json", "README.md") == []
    assert errs("server/src/Sim/NewGate.cs", "server/new-folder/**", "NEWFILE.md", "**", "**/*.cs") == []  # may be new
    bad = errs("srever/src/**")
    assert len(bad) == 1 and "`srever/src/**` matches no file or folder in acme/app" in bad[0] and "`srever/`" in bad[0]
    assert "did you mean `server/src/**`?" in bad[0] and "fix the path" in bad[0]       # 2026-11-28: the folder it meant
    bad = errs("server/src/**,tools/**")
    assert len(bad) == 1 and "contains a comma" in bad[0]
    assert unmatched_scope(TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["x/**"]}), [], "r") == []


def test_a_mistyped_top_folder_is_refused_and_a_new_one_is_a_warning():
    """2026-11-28 (finding #38): "not even its top folder exists" refused every card that creates a top-level folder.
    Only a near miss of an existing folder is refused now, with the folder it probably meant."""
    files = [*FILES, "Assets/Game/Data/Quests/Lantern.asset"]

    def card(*paths):
        return TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": list(paths)})

    def errs(*paths):
        return unmatched_scope(card(*paths), files, "acme/app")
    for typo, meant in (("sever/src/**", "server/src/**"), ("servers/content/zones/x.json", "server/content/zones/x.json"),
                        ("assets/Game/Data/**", "Assets/Game/Data/**"), ("tool/unity-logic-tests/**", "tools/unity-logic-tests/**")):
        (bad,) = errs(typo)
        assert f"scope.paths entry `{typo}` matches no file or folder in acme/app" in bad, bad
        assert f"did you mean `{meant}`?" in bad and "revert every change" in bad, bad
        assert filing_warnings(card(typo), files=files) == []                # refused: nothing more to warn about
    # a folder that is new: accepted, and said
    assert errs("Packages/com.acme.kit/**", "client/src/**", "docs/handoff/notes.md") == []
    warned = filing_warnings(card("Packages/com.acme.kit/**", "Packages/manifest.json", "client/src/**", "server/src/**"),
                             repo="acme/app", files=files)
    assert len(warned) == 2                                                  # one per new folder, not per entry
    assert warned[0].startswith("the card creates a new top-level folder `Packages/` in acme/app (scope.paths "
                                "`Packages/com.acme.kit/**`, `Packages/manifest.json`)")
    assert "`client/`" in warned[1] and "If the path is mistyped, fix it" in warned[1]
    # one folder deep was never refused (`sever/**` could be a new folder): still accepted, and the warning names the
    # folder it is close to
    assert errs("sever/**") == []
    (near,) = filing_warnings(card("sever/**"), repo="acme/app", files=files)
    assert "new top-level folder `sever/`" in near and "and `server/` exists" in near
    assert filing_warnings(card("server/src/New.cs", "NEWFILE.md", "**", "**/*.cs"), files=files) == []   # nothing new
    (comma,) = errs("Packages/a/**,Packages/b/**")                           # the comma case stays a refusal
    assert "contains a comma" in comma
    assert filing_warnings(card("Packages/x/**"), files=[]) == []            # no tree to look in: nothing is said


def clone_of(cfg, files):
    """This machine's clone of acme/app (<home>/repos/acme__app) with `files` committed on main."""
    clone = cfg.home / "repos" / "acme__app"
    clone.mkdir(parents=True)
    for f in files:
        (clone / f).parent.mkdir(parents=True, exist_ok=True)
        (clone / f).write_text("x")
    run = lambda *a: subprocess.run(["git", *a], cwd=clone, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    from workcard import taskspec
    taskspec._TREES.clear()
    return clone


def test_a_builtin_recipe_is_filed_in_a_repository_without_an_assets_folder(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    clone_of(cfg, FILES)                                                     # server/, tools/, README.md: no Assets/
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.chdir(cfg.home)                                              # not inside a checkout with its own recipes
    cli.cmd_recipe(argparse.Namespace(sub="new", name="quest", repo="acme/app",
                                      params=["--name", "The Drowned Lantern", "--zone", "Ashen Marsh"]))
    out = capsys.readouterr().out
    assert "filed acme/app#1 (proposed)" in out
    assert "creates a new top-level folder `Assets/` in acme/app" in out     # said under each child that does
    kids = [parse_card(i.body) for i in q.list("acme/app") if i.number != 1]
    assert len(kids) == 3 and any(p.startswith("Assets/Game/Data/Quests/") for k in kids for p in k.scope.paths)


def test_fm_task_new_and_lint_warn_about_a_new_top_level_folder(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    clone_of(cfg, FILES)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    body = render_body(TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["Assets/Game/Gate/**"]}))
    n = q.create("acme/app", "the gate", body, ["fm:proposed"])
    cli.cmd_task_lint(argparse.Namespace(target=f"acme/app#{n}", file=None, fix=False))
    out = capsys.readouterr().out
    assert "OK: agent size S" in out and "warning: the card creates a new top-level folder `Assets/` in acme/app" in out
    cli.main(["task", "new", "acme/app", "--title", "t", "--goal", GOAL, "--accept", "true", "--state", "proposed",
              "--paths", "Assets/Game/Gate/**"])
    out = capsys.readouterr().out
    assert "created acme/app#2" in out and "warning: the card creates a new top-level folder `Assets/`" in out
    with pytest.raises(SystemExit) as e:
        cli.main(["task", "new", "acme/app", "--title", "t", "--goal", GOAL, "--accept", "true", "--state", "proposed",
                  "--paths", "sever/src/**"])
    assert str(e.value).startswith("refused: scope.paths entry `sever/src/**`") and "did you mean `server/src/**`?" in str(e.value)
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    made = mcp_server.call("foreman_create_task", {"title": "t", "card": parse_card(body).model_dump()})
    assert "created acme/app#3" in made and "new top-level folder `Assets/`" in made
    bad = TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["sever/src/**"]})
    with pytest.raises(mcp_server.ToolError, match=r"did you mean `server/src/\*\*`"):
        mcp_server.call("foreman_create_task", {"title": "t", "card": bad.model_dump()})


def test_filing_reads_the_tree_from_this_machines_clone(world, monkeypatch):
    cfg, q, ctl, _ = world
    clone = cfg.home / "repos" / "acme__app"
    clone.mkdir(parents=True)
    for f in FILES:
        (clone / f).parent.mkdir(parents=True, exist_ok=True)
        (clone / f).write_text("x")
    run = lambda *a: subprocess.run(["git", *a], cwd=clone, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    from workcard import taskspec
    taskspec._TREES.clear()
    assert sorted(repo_files(cfg, "acme/app")) == sorted(FILES)
    card = TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["srever/src/**"]})
    assert any("matches no file or folder" in e for e in filing_errors(card, cfg, "acme/app"))
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(mcp_server.ToolError) as e:
        mcp_server.call("foreman_create_task", {"title": "t", "card": card.model_dump()})
    assert "matches no file or folder" in str(e.value) and q.list("acme/app") == []
    assert filing_errors(card, cfg, None) == []                         # no repo: nothing to look in


def test_a_run_whose_every_change_was_reverted_says_the_scope_matched_nothing():
    card = TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["a/**,b/**"]})
    why = scope_mismatch(card, ["a/x.cs", "b/y.cs"])
    assert why.startswith("the card's scope matched none of the 2 file(s) the agent changed: `a/**,b/**`")
    assert "a/x.cs, b/y.cs" in why and "work retry" in why
    assert scope_mismatch(card, []) == ""
    assert state.block_cause("scope") == "scope"


# -- 4. cancelling a card others depend on ------------------------------------------------------------------------------
def test_cancel_names_the_dependents_and_needs_a_choice(world):
    cfg, q, ctl, _ = world
    add(q, "upstream")
    dep = add(q, "dependent", depends_on=[1])
    approval.record(ctl, [q.get("acme/app", dep)], "owner")
    add(q, "unrelated")
    ok, msg = actions.cancel(cfg, q, ctl, K)
    assert not ok and "1 open card(s) depend on acme/app#1" in msg and "acme/app#2 dependent" in msg
    assert "--drop-deps" in msg and "--keep" in msg and ctl.task(K)["state"] is None
    ok, msg = actions.cancel(cfg, q, ctl, K, "superseded", deps="drop")
    assert ok and ctl.task(K)["state"] == "cancelled" and "re-approved acme/app#2" in msg
    i = q.get("acme/app", dep)
    assert parse_card(i.body).depends_on == [] and approval.is_approved(ctl, i)
    assert any("#1 was cancelled" in c for c in q.comments("acme/app", dep))


def test_cancel_keep_leaves_the_dependents_and_the_cli_takes_the_flags(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, "upstream")
    dep = add(q, "dependent", after=[1])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.main(["cancel", K])
    assert e.value.code == 1 and "depend on acme/app#1" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.main(["cancel", K, "--keep"])
    assert e.value.code == 0 and "kept: acme/app#2" in capsys.readouterr().out
    assert parse_card(q.get("acme/app", dep).body).after == [1]
    add(q, "lonely")                                                   # no dependents: no flag needed
    with pytest.raises(SystemExit) as e:
        cli.main(["cancel", "acme/app#3"])
    assert e.value.code == 0


def test_foreman_cancel_over_mcp(world, monkeypatch):
    cfg, q, ctl, _ = world
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    add(q, "upstream")
    add(q, "dependent", depends_on=[1])
    with pytest.raises(mcp_server.ToolError) as e:
        mcp_server.call("foreman_cancel", {"number": 1})
    assert "depend on acme/app#1" in str(e.value)
    assert "removed acme/app#1" in mcp_server.call("foreman_cancel", {"number": 1, "deps": "drop"})
    assert "foreman_cancel" in {t[0] for t in mcp_server.TOOLS} and "foreman_land" in {t[0] for t in mcp_server.TOOLS}


# -- 5. landed by a pull request ----------------------------------------------------------------------------------------
def _pr(q, merged=True, base="main", title="Land #1: the gate", head="feature", **extra):
    from workcard.util import write_json
    write_json(q._dir("acme/app") / "prs.json", [{"head": head, "base": base, "title": title, "body": "",
                                                    **({"merged_head": "b" * 40} if merged else {}), **extra}])


def test_fm_land_marks_the_card_merged_and_satisfies_its_dependents(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, "held for an external session")
    _pr(q)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.main(["land", K, "--pr", "https://github.com/acme/app/pull/1", "--note", "landed by the boat session"])
    assert e.value.code == 0 and "landed acme/app#1" in capsys.readouterr().out
    rec = ctl.task(K)
    assert rec["state"] == "merged" and rec["merged"]["via"] == "pr" and rec["merged"]["sha"] == "b" * 40
    assert state.satisfied(rec) and state.landed(rec)
    i = q.get("acme/app", 1)
    assert i.state == "merged" and i.closed
    said = q.comments("acme/app", 1)
    assert any("landed by file-pr://acme/app/1" in c and "landed by the boat session" in c for c in said)


def test_fm_land_refuses_an_unmerged_pr_a_pr_into_another_branch_and_delivered_work(world):
    cfg, q, ctl, _ = world
    add(q)
    _pr(q, merged=False)
    ok, msg = actions.land(cfg, q, ctl, K, "1")
    assert not ok and "not merged" in msg and ctl.task(K)["state"] is None
    _pr(q, base="release")
    ok, msg = actions.land(cfg, q, ctl, K, "#1")
    assert not ok and "`release`, not the base branch `main`" in msg
    ok, msg = actions.land(cfg, q, ctl, K, "7")
    assert not ok and "no pull request #7" in msg
    _pr(q)
    set_rec(ctl, K, state="cancelled")
    ok, msg = actions.land(cfg, q, ctl, K, "1")
    assert not ok and "is cancelled" in msg


def test_fm_land_drops_a_running_claim(world):
    cfg, q, ctl, _ = world
    add(q)
    _pr(q)
    set_rec(ctl, K, state="claimed", generation=2, run_id="r2")
    claim = ctl.root / "claims" / "acme__app" / "1.json"
    claim.parent.mkdir(parents=True, exist_ok=True)
    claim.write_text('{"key": "acme/app#1", "run_id": "r2", "generation": 2, "worker": "lap1", '
                     '"expires_at": "2999-01-01T00:00:00+00:00"}')
    ok, _ = actions.land(cfg, q, ctl, K, "1")
    assert ok and not claim.exists() and ctl.task(K)["state"] == "merged"


# -- 6. wide scopes -----------------------------------------------------------------------------------------------------
def test_filing_warns_when_the_scope_overlaps_many_ready_or_claimed_cards(world):
    cfg, q, ctl, _ = world
    for n in range(3):
        add(q, f"test card {n}", scope={"paths": [f"tools/unity-logic-tests/Feature{n}Tests.cs"]})
    add(q, "proposed", state_="proposed", scope={"paths": ["tools/unity-logic-tests/Other.cs"]})   # not counted
    add(q, "elsewhere", scope={"paths": ["server/**"]})
    wide = TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["tools/unity-logic-tests/**"]})
    w = overlap_warnings(wide, q.list("acme/app"), cfg)
    assert len(w) == 1 and "overlaps 3 ready/claimed cards" in w[0]
    assert "#1 (tools/unity-logic-tests/** ~ tools/unity-logic-tests/Feature0Tests.cs)" in w[0] and "#5" not in w[0]
    narrow = TaskCard(goal=GOAL, acceptance=["true"], scope={"paths": ["tools/unity-logic-tests/Mine.cs"]})
    assert overlap_warnings(narrow, q.list("acme/app"), cfg) == []
    cfg.cards = {"overlap_warn": 4}
    assert overlap_warnings(wide, q.list("acme/app"), cfg) == []
    cfg.cards = {"overlap_warn": 0}
    assert overlap_warnings(wide, q.list("acme/app"), cfg) == []
    assert cards_problems({"overlap_warn": -1}) and cards_problems({"overlap_warn": "3"}) and not cards_problems({"overlap_warn": 3})


def test_fm_task_new_and_mcp_create_print_the_overlap_warning(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    for n in range(3):
        add(q, f"test card {n}", scope={"paths": [f"tools/unity-logic-tests/Feature{n}Tests.cs"]})
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.main(["task", "new", "acme/app", "--title", "t", "--goal", GOAL, "--accept", "true", "--state", "proposed",
              "--paths", "tools/unity-logic-tests/**"])
    out = capsys.readouterr().out
    assert "warning: scope overlaps 3 ready/claimed cards" in out and "#4" not in out.split("overlaps", 1)[1]
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    text = mcp_server.call("foreman_create_task", {"title": "t", "card": {
        "goal": GOAL, "acceptance": ["true"], "scope": {"paths": ["tools/unity-logic-tests/**"]}}})
    assert "scope overlaps 3 ready/claimed cards" in text


# -- 7. path-triggered merge checks -------------------------------------------------------------------------------------
def test_path_checks_settings_are_read_and_checked():
    from workcard.config import Config
    cfg = Config(home=None, merge={"path_checks": [
        {"paths": ["server/content/**", "docs/art/raw/glass-steps-level/**"], "cmd": "build.ps1 content-check"},
        {"paths": "x/**", "os": {"windows": "a.cmd", "posix": "./a.sh"}}, {"cmd": "no paths"}]})
    got = mergeq.path_checks(cfg)
    assert [g for g, _ in got] == [["server/content/**", "docs/art/raw/glass-steps-level/**"], ["x/**"]]
    assert got[0][1].cmd == "build.ps1 content-check" and got[0][1].timeout_s == 3600
    errs = mergeq.path_check_problems(cfg.merge["path_checks"])
    assert errs == ["[merge] path_checks #3 needs `paths`: a list of globs"]
    assert mergeq.path_check_problems([{"paths": ["a/**"], "cmd": "x", "comand": "y"}])
    assert mergeq.path_check_problems([{"paths": ["a/**"]}])           # no command
    assert studio.problems({"merge": {"path_checks": [{"cmd": "x"}]}})


@pytest.mark.slow
def test_the_merge_queue_runs_a_path_check_on_the_merged_result_and_refuses_a_failure(env):
    from tests.test_merge_queue import check, main_has, verify_and_accept, worker
    w = worker(env)
    key, sha = verify_and_accept(env, w, path="server/content/geometry.json")
    w.cfg.merge = {**w.cfg.merge, "path_checks": [{"paths": ["docs/**"], "cmd": check("0")},       # not touched
                                                  {"paths": ["server/content/**"], "cmd": check("0")}]}
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "accepted" and rec["merge_failure"]["kind"] == "checks", rec.get("merge_failure")
    assert "[merge] path_checks: the card changes server/content/geometry.json" in rec["merge_failure"]["detail"]
    assert not main_has(env, sha)
    w.cfg.merge["path_checks"] = [{"paths": ["server/content/**"], "cmd": check("os.path.exists('server/content/geometry.json')")}]
    w.control.set_task_state(key, "accepted", merge_failure=None)
    mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task(key)["state"] == "merged" and main_has(env, sha)


# -- review of #64: work land must not accept an unrelated PR; path checks always run -------------------------------------
def test_fm_land_refuses_a_pr_that_does_not_name_the_card_unless_forced(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q)
    _pr(q, title="Unrelated cleanup")
    ok, msg = actions.land(cfg, q, ctl, K, "1")
    assert not ok and "does not name acme/app#1" in msg and "--force-unrelated" in msg and ctl.task(K)["state"] is None
    for named in ({"title": "Fixes acme/app#1"}, {"head": "claude/card-1"}, {"commits": ["gate\n\nCloses #1"]}):
        assert actions.pr_names_card({"title": "", "head": "x", **named}, K), named
    assert not actions.pr_names_card({"title": "see #12 and acme/app#10", "head": "fm/11", "commits": []}, K)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.main(["land", K, "--pr", "1", "--force-unrelated"])
    assert e.value.code == 0 and ctl.task(K)["state"] == "merged"
    assert any("--force-unrelated" in c for c in q.comments("acme/app", 1))


def test_fm_land_refuses_a_pr_in_another_repo_and_an_unknown_base(world, monkeypatch):
    cfg, q, ctl, _ = world
    add(q)
    from workcard.util import write_json
    write_json(q._dir("evil/other") / "prs.json", [{"head": "x", "base": "main", "title": "acme/app#1",
                                                      "merged_head": "c" * 40}])
    ok, msg = actions.land(cfg, q, ctl, K, "https://github.com/evil/other/pull/1")
    assert not ok and "the PR is in evil/other, but the card's code repo is acme/app" in msg
    _pr(q, base=None)
    ok, msg = actions.land(cfg, q, ctl, K, "1")
    assert not ok and "base branch of" in msg and "is unknown" in msg and ctl.task(K)["state"] is None
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    _pr(q, title="nothing to see")
    with pytest.raises(mcp_server.ToolError):
        mcp_server.call("foreman_land", {"number": 1, "pr": "1"})
    assert "merged" in mcp_server.call("foreman_land", {"number": 1, "pr": "1", "force_unrelated": True})


def test_a_path_check_runs_even_when_the_same_heavy_check_was_skipped_as_passed_on_candidate(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workcard import verify
    from workcard.config import Config
    from workcard.taskspec import Acceptance
    heavy = "unity-build content"
    cfg = Config(home=tmp_path, merge={"path_checks": [{"paths": ["server/content/**"], "cmd": heavy}]})
    w = SimpleNamespace(cfg=cfg, control=SimpleNamespace(root=tmp_path), queue=None, log=lambda m: None,
                        platform="windows", redact=lambda t: t, rerun_failed=False,
                        _resolve=lambda items: ([Acceptance(cmd=a.resolve("windows"), timeout_s=a.timeout_s) for a in items], []),
                        generate_steps=lambda card, paths: [], scrubbed_env=lambda: {}, _check_gate=lambda scope: None,
                        resolve_checks=lambda card, changed=None: ([Acceptance(cmd=heavy, unity=True)], []))
    mq = mergeq.MergeQueue(w)
    monkeypatch.setattr(mq, "_git", lambda *a, **k: SimpleNamespace(stdout="server/content/geometry.json\n" if "diff" in a else "",
                                                                   returncode=0))
    ran = []

    def run_stages(items, *a, **k):
        ran.extend(i.cmd for i in items)
        return [{"cmd": i.cmd, "status": "failed", "tail": "", "exit_code": 1} for i in items]
    monkeypatch.setattr(verify, "run_stages", run_stages)
    monkeypatch.setattr(verify, "read_baseline", lambda *a: None)
    card = TaskCard(goal=GOAL, acceptance=[heavy], scope={"paths": ["server/content/**"]})
    stages = mq._check(tmp_path, card, "acme/app", trusted={heavy: "skipped (passed on candidate abc)"})
    assert ran == [heavy]                                              # the heavy check itself was skipped
    assert stages[0]["status"] == "skipped" and stages[-1].get("path_check") == ["server/content/**"]
    assert stages[-1]["status"] == "failed"                            # so the merge is refused

"""The director sessions of 2026-11-08/09: corrections that were never filed, starving cards nobody was told about,
an open correction with no name, and approvals an edit dropped without a word."""
import argparse

import pytest

from workcard import accept, actions, approval, cli, mandate, planner
from workcard.board import status_lines
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.util import write_json
from tests.test_board_stalls import corrections
from tests.test_gap_fixes import K, SHA, add, edit_body, set_rec, verified_with_review, world  # noqa: F401  (fixture)


def lead_team():
    return type("T", (), {"name": "Quests", "id": "quests"})


# -- 1. a correction is filed even when no mandate covers the card --------------------------------------------------
def test_a_defect_with_no_milestone_files_a_correction_that_waits_for_approval(world):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    new, why = mandate.route_defect(q, ctl, cfg, K, SHA, "lead", "the door", "lead:x")
    assert new == "acme/app#2" and mandate.needs_approval(why)
    assert f"work approve {new}" in why and "no milestone" in why
    fix = q.get("acme/app", 2)
    assert fix.state == "proposed" and not approval.is_approved(ctl, fix)      # a mandate-free card never auto-runs
    assert parse_card(fix.body).fixes == 1 and "the door never opens" in parse_card(fix.body).done_when
    rec = ctl.task(K)["reviews"][-1]
    assert rec["correction"] == new and "NOT APPROVED" in rec["correction_note"] and "no_correction" not in rec
    again, _ = mandate.settle(q, ctl, cfg, K, SHA)
    assert again == new and len(corrections(q)) == 1                            # idempotent: one card per round
    released, _ = planner.approve(q, "acme/app", 2, ctl, "owner")
    assert released == [2] and approval.is_approved(ctl, q.get("acme/app", 2))


def test_a_correction_inherits_the_ancestor_milestone(world):
    cfg, q, ctl, _ = world
    epic = add(q, "epic", state_="planned", size="epic", milestone="Hold")
    add(q, "child", state_="verified", parent=epic)
    key = "acme/app#2"
    verified_with_review(ctl, key=key)
    new, why = mandate.settle(q, ctl, cfg, key, SHA)
    assert new and mandate.needs_approval(why) and "no active mandate for milestone 'Hold'" in why
    assert parse_card(q.get("acme/app", 3).body).milestone == "Hold"


def test_a_correction_takes_the_team_default_milestone_but_not_its_approval(world):
    cfg, q, ctl, _ = world
    cfg.defaults = {**cfg.defaults, "milestone": "Hold"}
    add(q, "under the mandate", state_="ready", milestone="Hold")
    mandate.approve(q, ctl, cfg, "Hold", "owner")                       # an active mandate for the default
    add(q, "no milestone", state_="verified")
    verified_with_review(ctl, key="acme/app#2")
    new, why = mandate.settle(q, ctl, cfg, "acme/app#2", SHA)
    assert new == "acme/app#3" and mandate.needs_approval(why) and "default milestone 'Hold'" in why
    fix = q.get("acme/app", 3)
    assert parse_card(fix.body).milestone == "Hold" and fix.state == "proposed"   # the mandate never pinned #2


def test_a_card_under_an_active_mandate_is_still_corrected_and_approved_at_once(world):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner")
    verified_with_review(ctl)
    new, why = mandate.settle(q, ctl, cfg, K, SHA)
    assert new and not why and q.get("acme/app", 2).state == "ready" and approval.is_approved(ctl, q.get("acme/app", 2))


def test_fm_review_says_the_correction_needs_approval(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    set_rec(ctl, K, state="verified", generation=1, verified={"sha": SHA, "branch": "b"})
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    cli.cmd_review(argparse.Namespace(key=K, sha=SHA, role="director", verdict="defect", note="wrong door"))
    out = capsys.readouterr().out
    assert "NO CORRECTION WAS FILED" not in out
    assert "NOT APPROVED" in out and "work approve acme/app#2" in out


def test_fm_correct_approves_the_correction_it_files(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    set_rec(ctl, K, state="verified", generation=1, verified={"sha": SHA, "branch": "b"})
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    cli.cmd_correct(argparse.Namespace(key=K, review=None, note="wrong door", role="director", now=True))
    assert "approved by you" in capsys.readouterr().out
    fix = q.get("acme/app", 2)
    assert fix.state == "ready" and approval.is_approved(ctl, fix)


def test_the_worker_says_on_the_issue_that_the_correction_needs_approval(world):
    cfg, q, ctl, w = world
    n = add(q, state_="verified")
    i = q.get("acme/app", n)
    verified_with_review(ctl)
    w._lead_defect(i, parse_card(i.body), lead_team(), "the door never opens", SHA)
    said = q.comments("acme/app", n)
    assert any("NOT APPROVED" in c and "work approve acme/app#2" in c for c in said)
    assert not any("no correction task was filed" in c for c in said)


# -- 2. starving cards are named ------------------------------------------------------------------------------------
def capped(cfg, q, ctl):
    add(q, "stairs", state_="ready", milestone="Glass Steps")
    mandate.approve(q, ctl, cfg, "Glass Steps", "owner", max_usd=10)
    write_json(ctl.root / "runs/acme__app/1/r1/result.json", {"key": "acme/app#1", "run_id": "r1", "cost_usd": 12.0})


def test_fm_status_lists_a_card_that_a_capped_milestone_starves(world):
    cfg, q, ctl, _ = world
    capped(cfg, q, ctl)
    lines = status_lines(cfg, q, ctl)
    assert lines.index("NEEDS YOU") < lines.index("WORKERS")
    row = next(l for l in lines if "STARVING" in l)
    assert "acme/app#1" in row and "Glass Steps" in row and "$12.00 reached the $10 limit" in row


def test_fm_status_lists_a_card_that_a_frozen_milestone_starves(world):
    cfg, q, ctl, _ = world
    cfg.milestones = [{"name": "Frozen", "freeze": "2000-01-01"}]
    n = add(q, state_="ready", milestone="Frozen")
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    assert any("STARVING" in l and "frozen" in l for l in status_lines(cfg, q, ctl))


def test_fm_task_lint_warns_on_no_milestone(tmp_path, capsys):
    f = tmp_path / "card.md"
    f.write_text(render_body(TaskCard(goal="wire the loot window", acceptance=["dotnet test"])), encoding="utf-8")
    cli.main(["task", "lint", "--file", str(f)])
    assert "warning: no milestone" in capsys.readouterr().out
    f.write_text(render_body(TaskCard(goal="wire the loot window", acceptance=["dotnet test"], milestone="Hold")),
                 encoding="utf-8")
    cli.main(["task", "lint", "--file", str(f)])
    assert "no milestone" not in capsys.readouterr().out


def test_fm_task_lint_warns_on_a_capped_milestone(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    capped(cfg, q, ctl)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_task_lint(argparse.Namespace(file=None, target=K, fix=False))
    out = capsys.readouterr().out
    assert "CAPPED" in out and "starves" in out and "Glass Steps" in out


def test_fm_task_lint_finds_the_milestone_of_an_ancestor(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    epic = add(q, "epic", state_="planned", size="epic", milestone="Hold")
    add(q, "child", state_="ready", parent=epic)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_task_lint(argparse.Namespace(file=None, target="acme/app#2", fix=False))
    assert "no milestone" not in capsys.readouterr().out


# -- 3. the open correction is named --------------------------------------------------------------------------------
def test_an_open_correction_is_named(world):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner")
    verified_with_review(ctl)
    m = mandate.active(ctl.mandates())["Select"]
    first, _ = mandate.correct(q, ctl, cfg, m, K, "first", "lead")
    again, why = mandate.correct(q, ctl, cfg, m, K, "second", "lead")
    assert again is None and why == f"{K} already has an open correction: {first}"


def test_more_findings_say_which_open_correction_took_them(world):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner")
    m = mandate.active(ctl.mandates())["Select"]
    verified_with_review(ctl)
    first, _ = mandate.correct(q, ctl, cfg, m, K, "first", "lead")
    new, why = mandate.settle(q, ctl, cfg, K, SHA)
    assert new == first and first in why


# -- 4. an edit that drops the approval is said out loud ---------------------------------------------------------------
def test_fm_retry_says_the_card_is_not_approved(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    n = add(q, state_="blocked")
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    set_rec(ctl, K, state="blocked", generation=1)
    edit_body(q, n)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit):
        cli.cmd_lifecycle(argparse.Namespace(cmd="retry", key=K, reason=None))
    out = capsys.readouterr().out
    # 2026-11-27: with one repo the command names the bare number (console.short_keys; a pasted #1 is a shell comment)
    assert "back to ready" in out and "NOT APPROVED: the card changed since approval" in out and f"work approve {n}" in out


def test_fm_retry_of_an_approved_card_says_nothing_more(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    n = add(q, state_="blocked")
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    set_rec(ctl, K, state="blocked", generation=1)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit):
        cli.cmd_lifecycle(argparse.Namespace(cmd="retry", key=K, reason=None))
    assert "NOT APPROVED" not in capsys.readouterr().out


def test_the_dashboard_retry_says_it_too(world):
    cfg, q, ctl, _ = world
    add(q, state_="blocked")
    set_rec(ctl, K, state="blocked", generation=1)
    ok, msg = actions.retry(cfg, q, ctl, K)
    assert ok and "NOT APPROVED" in msg and f"work approve {K}" in msg


def test_fm_status_puts_not_approved_ready_cards_at_the_top(world):
    cfg, q, ctl, _ = world
    n = add(q, state_="ready")
    lines = status_lines(cfg, q, ctl)
    row = next(l for l in lines if "needs work approve" in l)
    assert lines.index(row) < lines.index("WORKERS") and K in row
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    assert "NEEDS YOU" not in status_lines(cfg, q, ctl)


def test_fm_approve_says_when_the_card_stays_not_approved(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    n = add(q, state_="review")
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    edit_body(q, n)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=K))
    out = capsys.readouterr().out
    assert "NOT APPROVED: the card changed since approval" in out


# -- 5. an edited epic child is re-approved by its own number --------------------------------------------------------
def test_fm_approve_of_an_edited_epic_child_reapproves_it(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    epic = add(q, "epic", state_="planned", size="epic", milestone="Hold")
    child = add(q, "child", state_="ready", parent=epic, milestone="Hold")
    mandate.approve(q, ctl, cfg, "Hold", "owner")
    edit_body(q, child)
    assert not approval.is_approved(ctl, q.get("acme/app", child))
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=f"acme/app#{child}", yes=True))
    out = capsys.readouterr().out
    assert f"re-approved after an edit: #{child}" in out and "NOT APPROVED" not in out
    assert approval.is_approved(ctl, q.get("acme/app", child))


# -- 2026-12-13: an issue anyone opened is no correction --------------------------------------------------------------
def test_an_issue_off_the_board_that_says_fixes_is_no_correction(world):
    """Any open issue whose text parsed with `fixes: N` held card N's merge for good and stood in for the correction a
    review defect needs. Only a card on the board (one with an `fm:` label) counts; opening an issue gives no label."""
    from workcard import forecast, mergeq
    from workcard.taskspec import TaskCard, render_body
    cfg, q, ctl, w = world
    add(q, state_="accepted")
    q.create("acme/app", "drive-by", render_body(TaskCard(goal="hold that merge", acceptance=["true"], fixes=1)), [])
    issues = q.list("acme/app")
    assert mergeq.MergeQueue(w).open_corrections("acme/app") == {}
    assert mandate.open_correction(issues, forecast.cards_for(issues), set(), K) is None
    add(q, "the real correction", state_="proposed", fixes=1)
    issues = q.list("acme/app")
    assert mergeq.MergeQueue(w).open_corrections("acme/app") == {K: ["acme/app#3"]}
    assert mandate.open_correction(issues, forecast.cards_for(issues), set(), K) == "acme/app#3"

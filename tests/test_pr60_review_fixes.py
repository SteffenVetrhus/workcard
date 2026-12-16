"""PR #60 review: a proposed correction is counted where the director looks, a kept mandate setting can be cleared,
and a card with no mandate still has a correction limit."""
import pytest

from workcard import cli, mandate
from workcard.board import status_lines
from workcard.taskspec import TaskCard, render_body
from tests.test_gap_fixes import K, SHA, add, set_rec, verified_with_review, world  # noqa: F401  (fixture)
from tests.test_mandate_vendors import approve_args


# -- 1. a correction waiting for work approve is listed --------------------------------------------------------------
def test_fm_status_lists_a_proposed_correction(world):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    new, _ = mandate.settle(q, ctl, cfg, K, SHA)
    lines = status_lines(cfg, q, ctl)
    row = next(l for l in lines if "waits for work approve" in l)
    assert lines.index(row) < lines.index("WORKERS")
    assert f"correction #2 for #1 waits for work approve {new}" in row


def test_the_dashboard_counts_a_proposed_correction(world):
    from workcard.dashboard import build_state
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified_with_review(ctl)
    new, _ = mandate.settle(q, ctl, cfg, K, SHA)
    waiting = build_state(cfg, q, ctl)["needs_you"]["corrections_waiting"]
    assert waiting == [{"key": new, "title": q.get("acme/app", 2).title, "for": K}]


# -- 2. work mandate approve --clear ------------------------------------------------------------------------------------
def test_fm_mandate_approve_clear_resets_kept_settings(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner", criteria=["mail keeps focus"], max_usd=40, max_attempts=7,
                    auto_rebuild=False, reviews=["visual"], vendors=["claude"], launch="run.bat", known_gaps=["no audio"])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_mandate(approve_args(clear=["max-usd", "auto-rebuild", "criteria", "reviews", "known-gaps"]))
    out = capsys.readouterr().out
    assert "cleared: max_usd, auto_rebuild, criteria, reviews, known_gaps" in out
    m = mandate.active(ctl.mandates())["Select"]
    p = m["policy"]
    assert p["max_usd"] is None and p["auto_rebuild"] is True and p["reviews"] == [] and m["criteria"] == []
    assert p["max_attempts"] == 7 and p["vendors"] == ["claude"]                  # not cleared: kept
    assert m["handoff"]["launch"] == "run.bat" and m["handoff"]["known_gaps"] == []
    out = mandate.approve(q, ctl, cfg, "Select", "owner", clear=["handoff", "vendors"])
    assert "handoff" not in out["mandate"] and out["mandate"]["policy"]["vendors"] is None


def test_clear_rejects_an_unknown_setting_before_pinning(world):
    cfg, q, ctl, _ = world
    add(q, state_="proposed", milestone="Select")
    with pytest.raises(ValueError, match="cannot clear"):
        mandate.approve(q, ctl, cfg, "Select", "owner", clear=["colour"])
    assert q.get("acme/app", 1).state == "proposed" and not ctl.mandates()


# -- 3. the no-mandate path has a correction limit ---------------------------------------------------------------------
def test_a_correction_without_a_mandate_stops_at_the_limit(world):
    cfg, q, ctl, _ = world
    cfg.defaults = {**cfg.defaults, "max_corrections": 1}
    add(q, state_="verified")                                                  # #1
    q.create("acme/app", "fix", render_body(TaskCard(goal="fix the door on #1", acceptance=["true"], fixes=1)),
             ["fm:verified"])                                                  # #2 corrects #1: depth 1
    key = "acme/app#2"
    verified_with_review(ctl, key=key)
    new, why = mandate.settle(q, ctl, cfg, key, SHA)
    assert new is None and "1-correction limit" in why and "work correct" in why
    assert len(q.list("acme/app")) == 2                                         # nothing filed
    assert "limit" in ctl.task(key)["reviews"][-1]["no_correction"]

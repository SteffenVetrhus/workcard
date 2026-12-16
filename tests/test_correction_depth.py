"""2026-11-27 (issues 70 and 106): cap automatic correction chains per original card, and say so where it shows.

A review defect files a correction automatically; a defect on the correction files another, and so on. The live board
showed a chain five deep (#2091 fixes #2086 fixes #2080 fixes #2069 fixes #1797), each filed and started with no
person asked, burning hours. Issue 70: one rule, `[cards] max_correction_depth`. Depth comes from the cards'
`fixes:`/`corrects:` links, not titles. A merge-queue fix is walked through but not counted (it is not a review round).

Issue 70's first cut (default 2) filed the deeper correction as fm:proposed and waited for `work approve`. The same
evening fourteen cards in review stood behind four such corrections with the owner away. Issue 106 changed what
happens at the cap and before it:

- corrections up to the cap (default 4) are released like the first one, with no approve step;
- from the third correction of one original on, the reviewers judge only the named findings (reviewbar);
- at the cap NO correction is filed: the review records why, the card is on the director's desk with the chain and the
  three ways on, the owner gets one notice, and `work status` names it under BOARD;
- a person's `work correct` still files the next one (their command is the approval).
"""
import argparse

import pytest

from workcard import approval, board, cli, mandate, planner, reviewbar, statusview, studio, taskspec
from workcard.mergeq import FIX_MARK
from workcard.notify import Notifier
from workcard.taskspec import TaskCard, parse_card, render_body
from tests.test_gap_fixes import SHA, set_rec, verified_with_review, world  # noqa: F401  (fixture)

REPO = "acme/app"
CHECK = ["python tools/check_quests.py"]


def card(q, title, state_="accepted", notes="", **kw):
    kw.setdefault("goal", "build the quest log")
    kw.setdefault("acceptance", CHECK)
    return q.create(REPO, title, render_body(TaskCard(**kw), notes), [f"fm:{state_}"])


def chain(q, ctl, corrections: int, **kw) -> str:
    """An original card and `corrections` corrections, each `corrects:` the one before; the head's text approved."""
    n = card(q, "The quest log", **kw)
    for _ in range(corrections):
        n = card(q, f"Fix the review defect on #{n}", corrects=n, **kw)
    head = q.get(REPO, n)
    approval.record(ctl, [head], "sam@lap1")
    return head.key


def defect_on(world, key):
    cfg, q, ctl, _ = world
    q.set_state(REPO, int(key.split("#")[1]), "verified")
    verified_with_review(ctl, key=key, note="the door never opens")
    return mandate.settle(q, ctl, cfg, key, SHA)


def filed(q, key):
    return q.get(REPO, int(key.split("#")[1]))


def open_cards(q):
    return [i for i in q.list(REPO) if not i.closed]


# -- up to the cap: released with no approve step; at the cap: nothing is filed -----------------------------------------
@pytest.mark.parametrize("before", [0, 1, 2, 3])
def test_corrections_up_to_the_cap_are_released_with_no_approve_step(world, before):
    cfg, q, ctl, _ = world
    head = chain(q, ctl, before)
    new, why = defect_on(world, head)
    fix = filed(q, new)
    assert parse_card(fix.body).fixes == int(head.split("#")[1])
    assert fix.state == "ready" and approval.is_approved(ctl, fix) and not mandate.needs_approval(why)
    assert mandate.DEPTH_MARK not in fix.body and not mandate.at_cap(why)


@pytest.mark.parametrize("before", [4, 6])
def test_at_the_cap_no_correction_is_filed_and_the_review_records_why(world, before):
    cfg, q, ctl, _ = world
    head = chain(q, ctl, before)
    count = len(open_cards(q))
    new, why = defect_on(world, head)
    assert new is None and mandate.at_cap(why) and not mandate.needs_approval(why) and not mandate.is_waiting(why)
    assert len(open_cards(q)) == count                                      # nothing was filed, proposed or otherwise
    steps = mandate.correction_chain(q, head)
    shown = " → ".join(f"#{k.rsplit('#', 1)[1]}" + (" (original)" if kind == "original" else "") for k, kind in steps)
    n = head
    assert shown in why and f"{before} correction(s)" in why and "max_correction_depth = 4" in why
    assert f"work accept {n} --sha {SHA} --override-defect" in why and f"work correct {n} --note" in why and f"work cancel {n}" in why
    rec = ctl.task(head)
    assert rec["reviews"][-1]["no_correction"] == why and not rec["reviews"][-1].get("correction")
    assert mandate.capped(rec) == why
    assert mandate.settle(q, ctl, cfg, head, SHA) == (None, why)            # asked again: the same answer, still no card
    assert len(open_cards(q)) == count


def test_a_setting_of_zero_files_no_correction_at_all(world):
    cfg, q, ctl, _ = world
    cfg.cards = {"max_correction_depth": 0}
    new, why = defect_on(world, chain(q, ctl, 0))
    assert new is None and mandate.at_cap(why) and "max_correction_depth = 0" in why


def test_a_lower_setting_caps_sooner_and_a_higher_one_later(world):
    cfg, q, ctl, _ = world
    cfg.cards = {"max_correction_depth": 2}
    assert defect_on(world, chain(q, ctl, 2))[0] is None
    cfg.cards = {"max_correction_depth": 6}
    new, _ = defect_on(world, chain(q, ctl, 5))
    assert filed(q, new).state == "ready"


def test_depth_follows_the_links_not_the_titles(world):
    cfg, q, ctl, _ = world
    cfg.cards = {"max_correction_depth": 1}
    n = card(q, "Fix the review defect on #99: Fix the review defect on #98")       # an original with a scary title
    head = q.get(REPO, n)
    approval.record(ctl, [head], "sam@lap1")
    new, _ = defect_on(world, head.key)
    assert filed(q, new).state == "ready"
    assert mandate.correction_depth(mandate.correction_chain(q, head.key)) == 0


def test_a_merge_fix_is_walked_through_but_not_counted(world):
    cfg, q, ctl, _ = world
    cfg.cards = {"max_correction_depth": 2}
    orig = card(q, "The quest log")
    fix1 = card(q, "Fix the review defect on #1", corrects=orig)
    mfix = card(q, "Merge fix: Fix the review defect on #1", notes=f"{FIX_MARK} {REPO}#{fix1} (accepted `abc`).",
                integrates=[fix1])
    head = q.get(REPO, card(q, "Fix the review defect on #3", corrects=mfix))
    approval.record(ctl, [head], "sam@lap1")
    steps = mandate.correction_chain(q, head.key)
    assert [k for k, _ in steps] == [f"{REPO}#{x}" for x in (orig, fix1, mfix, head.number)]
    assert [kind for _, kind in steps] == ["original", "correction", "merge fix", "correction"]
    assert mandate.correction_depth(steps) == 2
    new, why = defect_on(world, head.key)                                   # two counted: it is at the cap of 2
    assert new is None and "(merge fix)" in why


def test_under_a_mandate_the_cap_holds_too(world):
    cfg, q, ctl, _ = world
    head = chain(q, ctl, 4, milestone="Alpha")
    mandate.approve(q, ctl, cfg, "Alpha", "sam")
    count = len(open_cards(q))
    new, why = defect_on(world, head)
    assert new is None and mandate.at_cap(why) and len(open_cards(q)) == count
    assert mandate.capped(ctl.task(head)) == why


# -- where a person sees it ---------------------------------------------------------------------------------------------
def test_the_capped_card_is_on_the_directors_desk_with_the_chain(world):
    cfg, q, ctl, _ = world
    head = chain(q, ctl, 4, team="quests")
    cfg.teams = {"quests": {"name": "Quests", "lead": "fake", "accept": "medium", "paths": ["**"]}}
    _, why = defect_on(world, head)
    set_rec(ctl, head, team="quests", risk={"tier": "low", "reasons": []})
    d = studio.decision(cfg, ctl.task(head), ctl.task)
    assert d["owner"] == "director" and d.get("cap") is True and d["why"].startswith(why)
    rn = board.review_needs(cfg, ctl, q.list(REPO))
    assert head in rn["need"] and head not in rn["lead"]


def test_the_owner_hears_about_it_once_per_commit(world):
    cfg, q, ctl, _ = world
    head = chain(q, ctl, 4)
    assert not [e for e in Notifier(cfg, ctl).events(q.list(REPO), [], {}, {}) if "correction-cap" in e[1]]
    _, why = defect_on(world, head)
    events = [e for e in Notifier(cfg, ctl).events(q.list(REPO), [], {}, {}) if "correction-cap" in e[1]]
    assert len(events) == 1 and events[0][0] == "owner" and events[0][1] == f"owner:{head}:correction-cap:{SHA}"
    assert "Needs the director" in events[0][2] and "--override-defect" in events[0][2]


def facts(world):
    cfg, q, ctl, _ = world
    issues = q.list(REPO)
    return {"issues": issues, "recs": {r["key"]: r for r in ctl.tasks() if r and r.get("key")},
            "rn": board.review_needs(cfg, ctl, issues)}


def test_fm_status_names_the_chains_at_the_cap(world):
    cfg, q, ctl, _ = world
    assert statusview.held_lines(facts(world)) == []
    head = chain(q, ctl, 4)
    defect_on(world, head)
    f = facts(world)
    assert statusview.held_lines(f) == [f"1 correction chain at the cap waits for a decision: work why #{head.split('#')[1]}"]
    assert "at the cap" in statusview.desk(cfg, f)[head]


def test_fm_status_says_how_many_reviews_wait_on_unreleased_corrections(world):
    """A correction nobody may approve automatically is still filed fm:proposed. One line says what stands behind it."""
    cfg, q, ctl, _ = world
    cfg.defaults = {**(cfg.defaults or {}), "auto_approve_corrections": False}
    head = chain(q, ctl, 1)
    new, why = defect_on(world, head)
    assert filed(q, new).state == "proposed" and mandate.needs_approval(why)
    lines = statusview.held_lines(facts(world))
    assert lines == [f"1 in review waits on 1 correction nobody released: work approve #{new.split('#')[1]}"]
    planner.approve(q, REPO, int(new.split("#")[1]), ctl, "sam", person=True)
    assert statusview.held_lines(facts(world)) == []


# -- a person continues past the cap --------------------------------------------------------------------------------------
def test_fm_correct_by_a_person_files_the_next_round_past_the_cap(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    head = chain(q, ctl, 4)
    defect_on(world, head)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setenv("FOREMAN_USER", "sam")
    before = {i.key for i in q.list(REPO)}
    cli.cmd_correct(argparse.Namespace(key=head, review=None, note="only the door must open; drop the lamp finding",
                                       role="review", now=True))
    new = [i for i in q.list(REPO) if i.key not in before]
    assert len(new) == 1 and new[0].state == "ready" and approval.approved_by(ctl, new[0]) == "owner:sam"
    assert parse_card(new[0].body).fixes == int(head.split("#")[1])
    assert "approved by you" in capsys.readouterr().out
    assert mandate.capped(ctl.task(head)) == ""                             # it is no longer waiting for a decision


# -- the review narrows from round 3 --------------------------------------------------------------------------------------
def info(depth):
    return {"depth": depth, "root": f"{REPO}#1", "targets": [], "findings": "- [lead] the door never opens"}


@pytest.mark.parametrize("depth,narrow", [(1, False), (2, False), (3, True), (5, True)])
def test_from_round_three_the_reviewer_is_told_named_findings_only(depth, narrow):
    text = reviewbar.correction_section(info(depth))
    assert "the door never opens" in text and f"correction {depth} of {REPO}#1" in text
    assert ("named findings only" in text) is narrow
    assert ("Give `defect` only when" in text) is narrow
    assert ("FOLLOW-UP:" in text) is narrow
    assert ("unless it is a crash, data loss or a\nsecurity fault" in text) is (not narrow)


def test_both_review_briefs_carry_the_narrow_rule_for_a_round_three_correction(world):
    from workcard import worker as worker_mod
    cfg, q, ctl, _ = world
    n = card(q, "Fix the review defect on #3")
    issue = q.get(REPO, n)
    c = parse_card(issue.body)
    team = next(iter(studio.teams(argparse.Namespace(
        teams={"quests": {"name": "Quests", "lead": "fake", "accept": "medium", "paths": ["**"]}}, studio={})).values()))
    result = {"tested_sha": SHA, "base_sha": "b" * 40, "stages": [], "risk": {}}
    for depth, narrow in ((2, False), (3, True)):
        lead = worker_mod.lead_prompt(cfg, team, issue, c, result, "diff", "", correction=info(depth))
        ind = worker_mod.review_prompt(cfg, "independent", "fake", team, issue, c, result, "diff", "", correction=info(depth))
        assert ("named findings only" in lead) is narrow and ("named findings only" in ind) is narrow


# -- the setting ------------------------------------------------------------------------------------------------------------
def test_the_default_is_one_under_the_correction_limit():
    assert mandate.DEFAULT_CORRECTION_DEPTH == 4 == mandate.DEFAULT_POLICY["max_corrections"] - 1
    assert mandate.max_correction_depth(argparse.Namespace(cards={})) == 4


@pytest.mark.parametrize("value", [-1, "2", True, 1.5])
def test_a_bad_value_is_refused(value):
    bad = taskspec.cards_problems({"max_correction_depth": value})
    assert len(bad) == 1 and "max_correction_depth" in bad[0]
    assert any("max_correction_depth" in b for b in studio.problems({"cards": {"max_correction_depth": value}}))


@pytest.mark.parametrize("value", [0, 2, 7])
def test_a_good_value_is_accepted(value):
    assert taskspec.cards_problems({"max_correction_depth": value}) == []


# -- corrections the first cut filed fm:proposed are still on live boards -------------------------------------------------
def test_a_correction_held_by_the_first_cut_is_still_released_only_by_its_own_approval(world):
    cfg, q, ctl, _ = world
    parent = card(q, "an epic", state_="planned", size="L", acceptance=[])
    n = card(q, "Fix the review defect on #2", state_="proposed", notes=f"{mandate.DEPTH_MARK}\n**Correction chain**",
             parent=parent)
    left = []
    assert n not in planner.approve(q, REPO, parent, ctl, "sam", skipped=left, person=True)[0]
    assert any(num == n and "max_correction_depth" in why for num, why in left)
    events = [e for e in Notifier(cfg, ctl).events(q.list(REPO), [], {}, {}) if e[0] == "owner"]
    assert [e[1] for e in events] == [f"owner:{REPO}#{n}:correction-depth"]
    assert planner.approve(q, REPO, n, ctl, "sam", person=True)[0] == [n]

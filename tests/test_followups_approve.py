"""2026-11-27 (issue 85): `work approve` never released a Follow-ups card, even for a person.

Notes of passing reviews are collected on a `Follow-ups: <scope>` card whose body says: set its scope and acceptance,
then approve it like any other. But `planner.approve` skipped every body with the marker, so a person's
`work approve <n>` printed "released to fm:ready: nothing" and the card stayed proposed; five real cards stuck that way.

Now: a person approving the card itself releases it once its scope is not the whole repository and it has a real check
(otherwise the reason is printed); a parent's approval, a milestone mandate and Workcard still leave it alone. Once it
is released its approved text never changes: later notes for the same scope start a NEW collecting card. `work approve`
says why each card was not released. And the second finding: a correction whose finding lives outside its inherited
scope is fixed by the team lead's existing `amend --add-scope` (lead_amends) inside the team's paths, without a
person; outside the team or on a high_risk path it escalates. The triage brief now names those files.
"""
import argparse

import pytest

from workcard import approval, cli, followups, mandate, planner
from workcard.taskspec import Acceptance, parse_card, render_body
from tests.test_gap_fixes import SHA, add, set_rec, world  # noqa: F401  (fixture)
from tests.test_review_followups import NOTES, accepted_with_notes, collecting, parent_and_children

REPO = "acme/app"


def sweep(ctl, q, w):
    followups.sweep(w, REPO, {r["key"]: r for r in ctl.tasks()}, {i.key: i for i in q.list(REPO)})


def one_card(world):
    cfg, q, ctl, w = world
    p, a, b = parent_and_children(q)
    accepted_with_notes(ctl, f"{REPO}#{a}")
    sweep(ctl, q, w)
    [c] = collecting(q)
    return p, a, b, c


def planned(q, c, paths=("docs/handoff/x.md", "server/a.cs"), checks=("python tools/check_docs.py docs/handoff/x.md",)):
    """What a person does to the card before approving it: set its scope and checks (the notes stay)."""
    card = parse_card(c.body)
    card = card.model_copy(update={"scope": card.scope.model_copy(update={"paths": list(paths)}),
                                   "acceptance": [Acceptance(cmd=x) for x in checks]})
    head, _, notes = c.body.partition(followups.MARK)
    q.edit_body(REPO, c.number, render_body(card, followups.MARK + notes))
    return q.get(REPO, c.number)


# -- 1. a person releases the card itself ------------------------------------------------------------------------
def test_a_person_releases_a_planned_followups_card_by_its_own_number(world):
    cfg, q, ctl, w = world
    p, a, b, c = one_card(world)
    c = planned(q, c)
    left = []
    released, _ = planner.approve(q, REPO, c.number, ctl, "sam", skipped=left, person=True)
    assert released == [c.number] and left == []
    now = q.get(REPO, c.number)
    assert now.state == "ready" and approval.approved_by(ctl, now) == "sam"


def test_the_card_as_filed_is_refused_with_the_reason(world):
    cfg, q, ctl, w = world
    p, a, b, c = one_card(world)
    left = []
    released, _ = planner.approve(q, REPO, c.number, ctl, "sam", skipped=left, person=True)
    assert released == [] and q.get(REPO, c.number).state == "proposed"
    [(num, why)] = left
    assert num == c.number and "whole repository" in why
    c = planned(q, c, checks=("git diff --check",))                       # scope set, check still the placeholder
    left = []
    assert planner.approve(q, REPO, c.number, ctl, "sam", skipped=left, person=True)[0] == []
    assert "no real acceptance check" in left[0][1]
    c = planned(q, c, paths=("**",))                                      # checks set, scope still everything
    left = []
    assert planner.approve(q, REPO, c.number, ctl, "sam", skipped=left, person=True)[0] == []
    assert "whole repository" in left[0][1]


def test_forbid_acceptance_applies_to_the_persons_checks(world):
    cfg, q, ctl, w = world
    cfg.cards = {"forbid_acceptance": ["dotnet test server"]}
    p, a, b, c = one_card(world)
    c = planned(q, c, checks=("dotnet test server",))
    left = []
    assert planner.approve(q, REPO, c.number, ctl, "sam", skipped=left, person=True, cfg=cfg)[0] == []
    assert "not released" in left[0][1] and "dotnet test server" in left[0][1]


def test_tree_wide_and_automatic_approval_still_leave_it_alone(world):
    cfg, q, ctl, w = world
    p, a, b, c = one_card(world)
    c = planned(q, c)
    left = []
    released, _ = planner.approve(q, REPO, p, ctl, "sam", skipped=left, person=True)      # its parent's approval
    assert c.number not in released and q.get(REPO, c.number).state == "proposed"
    assert (c.number, planner.FOLLOWUPS_BY_NUMBER.format(key=c.key)) in left
    assert planner.approve(q, REPO, c.number, ctl, "recipe")[0] == []     # not a person (recipes, demos)
    assert q.get(REPO, c.number).state == "proposed"


def test_a_milestone_mandate_leaves_it_alone(world):
    cfg, q, ctl, w = world
    m = add(q, "in a milestone", state_="accepted", milestone="Alpha")
    other = add(q, "a proposed card", state_="proposed", milestone="Alpha")
    accepted_with_notes(ctl, f"{REPO}#{m}")
    sweep(ctl, q, w)
    [c] = collecting(q)
    planned(q, c)
    out = mandate.approve(q, ctl, cfg, "Alpha", "sam")
    assert f"{REPO}#{other}" in out["released"] and c.key not in out["released"]
    assert q.get(REPO, c.number).state == "proposed"


# -- 2. once released, new notes go to a new card ----------------------------------------------------------------
def test_notes_after_the_release_start_a_new_card_and_the_approved_text_never_changes(world):
    cfg, q, ctl, w = world
    p, a, b, c = one_card(world)
    c = planned(q, c)
    planner.approve(q, REPO, c.number, ctl, "sam", person=True)
    approved_body = q.get(REPO, c.number).body
    accepted_with_notes(ctl, f"{REPO}#{b}", notes=["other.md:1: typo"], sha="b" * 40)
    sweep(ctl, q, w)
    old = q.get(REPO, c.number)
    assert old.body == approved_body and approval.approved_by(ctl, old) == "sam"      # not voided
    new = [i for i in collecting(q) if i.number != c.number]
    assert len(new) == 1 and new[0].state == "proposed" and new[0].title == c.title
    assert "other.md:1: typo" in new[0].body and NOTES[0] not in new[0].body
    f = ctl.followups(f"parent|{REPO}#{p}")
    assert f["issue"] == new[0].number and [n["note"] for n in f["notes"]] == ["other.md:1: typo"]
    assert f["released"][0]["issue"] == c.number and len(f["released"][0]["notes"]) == 2
    sweep(ctl, q, w)                                                       # idempotent
    assert len(collecting(q)) == 2


def test_an_approved_card_whose_label_still_says_proposed_is_not_edited(world):
    """The approval is pinned before the label moves: a sweep in between must not void it."""
    cfg, q, ctl, w = world
    p, a, b, c = one_card(world)
    c = planned(q, c)
    approval.record(ctl, [c], "sam")
    accepted_with_notes(ctl, f"{REPO}#{b}", notes=["other.md:1: typo"], sha="b" * 40)
    sweep(ctl, q, w)
    assert q.get(REPO, c.number).body == c.body and approval.is_approved(ctl, q.get(REPO, c.number))
    assert len(collecting(q)) == 2


def test_a_proposed_card_still_takes_new_notes(world):
    cfg, q, ctl, w = world
    p, a, b, c = one_card(world)
    accepted_with_notes(ctl, f"{REPO}#{b}", notes=["other.md:1: typo"], sha="b" * 40)
    sweep(ctl, q, w)
    [c2] = collecting(q)
    assert c2.number == c.number and "other.md:1: typo" in c2.body


# -- 3. work approve says why it released nothing ------------------------------------------------------------------
@pytest.fixture
def cli_world(world, monkeypatch):
    cfg, q, ctl, w = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(cli, "_vendor_warnings", lambda *a: [])
    return world


def test_fm_approve_names_the_reason_for_each_card(cli_world, capsys):
    cfg, q, ctl, w = cli_world
    p, a, b, c = one_card(cli_world)
    cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{c.number}"))
    out = capsys.readouterr().out
    assert "released to fm:ready: nothing" in out and f"#{c.number}: not released: its scope.paths" in out
    ready = add(q, "already out", state_="ready")
    approval.record(ctl, [q.get(REPO, ready)], "sam")                  # released and approved: nothing to re-pin
    cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{ready}"))
    assert f"#{ready}: already fm:ready" in capsys.readouterr().out
    planned(q, c)
    cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{c.number}"))
    assert f"released to fm:ready: #{c.number}" in capsys.readouterr().out


def test_a_parents_approval_says_the_followups_card_needs_its_own(cli_world, capsys):
    cfg, q, ctl, w = cli_world
    p, a, b, c = one_card(cli_world)
    cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{p}"))
    out = capsys.readouterr().out
    assert "released to fm:ready: nothing" in out and f"#{c.number}: a Follow-ups card is released only" in out
    assert out.count(f"  #{a}: ") == 1                                    # said once (here by the re-pin pass)


def test_a_card_that_does_not_parse_says_so(cli_world, capsys):
    cfg, q, ctl, w = cli_world
    n = q.create(REPO, "broken", "```yaml\nfoo: [\n```", ["fm:proposed"])
    with pytest.raises(SystemExit) as stop:                                # 2026-11-28 (issue 111): it ends as an error
        cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{n}"))
    assert f"#{n}: NOT RELEASED, the card does not parse" in capsys.readouterr().out
    assert f"were NOT released because their text does not parse: #{n}" in str(stop.value)


def test_the_mcp_tool_releases_it_too(world, monkeypatch):
    cfg, q, ctl, w = world
    from workcard import mcp_server
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    p, a, b, c = one_card(world)
    text = mcp_server.call("foreman_approve", {"repo": REPO, "number": c.number})
    assert "released to fm:ready: nothing" in text and "whole repository" in text
    planned(q, c)
    text = mcp_server.call("foreman_approve", {"repo": REPO, "number": c.number})
    assert f"released to fm:ready: #{c.number}" in text

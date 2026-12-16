"""2026-11-27 (issue 85, second finding): a correction inherits its original's scope, so a finding in a file outside
it ended the run "no changes" or red and escalated to a person.

Finding: `lead_amends` (2026-11-26) already covers it. A correction is an ordinary approved card of the original's
team, its blocked run goes to the team lead's triage, and `work triage amend --add-scope <file>` adds a file inside the
team's own paths, re-pins the card as approved by the lead and requeues it without a person; a file outside the team,
on a `high_risk` list or forbidden by the card escalates. These tests prove that for a CORRECTION card (filed by
mandate.file_correction, `corrects:`/`fixes:` kept through the amendment). The one gap: the triage brief showed the
lead the scope but not that the review's findings name files past it, so the lead had to guess the file. The brief
now carries the scope warning (taskspec.findings_outside_scope) with the amend command.
"""
from workcard import approval, mandate, state
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.worker import triage_prompt
from tests.test_lead_amend import amend_decision, triage, world  # noqa: F401  (fixture)

REPO = "acme/app"


def blocked_correction(world, finding_file: str):
    """An accepted Quests card, a lead's defect naming `finding_file`, the correction filed and approved
    automatically (as settle does), then its run blocked with no changes."""
    c = TaskCard(goal="add the Drowned Lantern quest", team="quests", acceptance=["python tools/check_quests.py"],
                 scope={"paths": ["quests/lantern.json"], "forbid": ["quests/frozen/**"]})
    n = world.q.create(REPO, "The Drowned Lantern", render_body(c), ["fm:accepted"])
    orig = world.q.get(REPO, n)
    approval.record(world.ctl, [orig], "sam@lap1")
    key = mandate.file_correction(world.q, world.ctl, orig.key,
                                  [{"role": "lead", "by": "lead:quests", "note": f"{finding_file} still lists the old id"}],
                                  "lead review", "auto:original-approved-by:sam@lap1", accepted=True)
    fix = world.q.get(REPO, int(key.split("#")[1]))
    assert parse_card(fix.body).corrects == n and parse_card(fix.body).scope.paths == ["quests/lantern.json"]
    assert approval.is_approved(world.ctl, fix)
    rec = state.read(world.ctl.root, key)
    rec.update(state="blocked", generation=1, blocked_reason="no changes: nothing to review")
    state.write(world.ctl.root, rec)
    world.q.set_state(REPO, fix.number, "blocked")
    return world.q.get(REPO, fix.number)


def test_the_lead_adds_a_file_inside_its_team_to_a_correction_and_it_reruns(world):
    fix = blocked_correction(world, "quests/index.json")
    entry = triage(world, fix, amend_decision(scope=["quests/index.json"], note="AMEND-NOTE: the id list lives there"))
    assert entry["action"] == "amend"
    now = world.q.get(REPO, fix.number)
    card = parse_card(now.body)
    assert card.scope.paths == ["quests/lantern.json", "quests/index.json"]
    assert card.corrects is not None and card.goal == parse_card(fix.body).goal        # still the same correction
    assert approval.approved_by(world.ctl, now) == "lead:quests"
    rec = world.ctl.task(fix.key)
    assert rec["state"] == "ready" and now.state == "ready" and rec["lead_amends"] == 1


def test_a_file_outside_the_team_escalates(world):
    fix = blocked_correction(world, "server/Quests.cs")
    entry = triage(world, fix, amend_decision(scope=["server/Quests.cs"]))
    assert entry["action"] == "escalate" and "outside" in entry["note"]
    assert world.ctl.task(fix.key)["state"] == "blocked" and world.q.get(REPO, fix.number).body == fix.body


def test_a_high_risk_file_inside_the_team_escalates(world):
    fix = blocked_correction(world, "quests/secret/keys.json")
    entry = triage(world, fix, amend_decision(scope=["quests/secret/keys.json"]))
    assert entry["action"] == "escalate" and "high_risk" in entry["note"]
    assert world.ctl.task(fix.key)["state"] == "blocked"


def test_the_triage_brief_names_the_files_the_findings_reach_past_the_scope(world):
    fix = blocked_correction(world, "quests/index.json")
    triage(world, fix, {"action": "escalate", "note": "x"})
    brief = (world.wt / ".foreman" / "lead-triage" / "brief.txt").read_text(encoding="utf-8")
    assert "Scope warning: the findings name `quests/index.json`" in brief and "--add-scope" in brief.split("## Why")[0]


def test_a_card_that_is_not_a_correction_gets_no_scope_warning(world):
    from types import SimpleNamespace as NS
    from workcard import studio
    team = studio.teams(world.cfg)["quests"]
    card = TaskCard(goal="edit quests/index.json too", team="quests", acceptance=["true"], scope={"paths": ["quests/a.json"]})
    issue = NS(key="acme/app#9", title="t")
    text = triage_prompt(world.cfg, team, issue, card, {"generation": 1, "stages": []}, {}, "", "", "", 1)
    assert "Scope warning" not in text

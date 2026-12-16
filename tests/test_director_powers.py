"""2026-11-28 (issues 111 and 112): the automatic director decides more, and a card that does not parse is said.

On the night of 27 to 28 November two machines stood idle for 3 to 14 hours. Three cards needed a decision the
automatic director had no command for, so each ended as "needs the owner", with nobody there:

- a verified card whose lead found a defect wider than the card, while its independent review never ended
  (the-game #2159): it needed one narrow correction;
- a blocked card whose lead asked to release the prerequisite filed for it (#2465, prerequisite #2466);
- a blocked card whose work another card had to do instead (#2291, replaced by #2470).

`work director` gains `correct`, `approve <key>` and `supersede <key> --by <key>`; a card left on the desk while a
machine stands idle gets a fresh turn (the idle alarm); and the brief says `owner` is only for the owner-only list.
Separately, fifteen proposed cards whose YAML did not parse stood for nine hours counted as ordinary proposed cards
(issue 111): `work approve` now ends with an error naming them, and each shows on the desk as an invalid card.
"""
import argparse
from datetime import timedelta

import pytest

from workcard import approval, cli, director, state, statusview
from workcard.taskspec import TaskCard, body_notes, parse_card, render_body
from workcard.util import iso, now
from workcard.worker import director_prompt
from tests.test_auto_director import (K, NOTES, OLD, OWNER_NOTE, SHA, assert_fell_through, comments,
                                                 director_sessions, escalate, file_blocked, file_review_stopped,
                                                 make_world)

REPO = "acme/app"
BOSS = "director-agent:boss"
WIDE = ("WIDE-FINDING: both validators must require a confirmation step, and quests/other.json and the generator "
        "need the same rule.")
NARROW = "NARROW-FINDING: quests/lantern.json must reject a forget choice on an ordinary menu."
HIGH = {"tier": "high", "director_only": False, "reasons": ["900 changed lines"]}


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def add(world, title, state_="proposed", approved=False, notes="", raw=None, **card_kw):
    """One more card on the board: (issue). `raw`: the issue body as written by hand."""
    card_kw.setdefault("acceptance", [OLD])
    card_kw.setdefault("scope", {"paths": ["quests/lantern.json"]})
    card_kw.setdefault("team", "quests")
    body = raw if raw is not None else render_body(TaskCard(goal=title, **card_kw), notes)
    n = world.q.create(REPO, title, body, [f"fm:{state_}"])
    issue = world.q.get(REPO, n)
    if approved:
        approval.record(world.ctl, [issue], "sam@lap1")
    return issue


def says(world, issue, start):
    return [c for c in comments(world, issue) if c.startswith(start)]


# == 1. correct: one narrow correction of a verified commit ===========================================================
def lead_defect(world, issue, note=WIDE):
    rec = state.read(world.ctl.root, issue.key)
    rec["reviews"] = [{"sha": SHA, "role": "lead", "by": "lead:quests", "verdict": "defect", "note": note, "at": iso()}]
    state.write(world.ctl.root, rec)


def test_a_verified_card_with_a_defect_gets_a_turn_even_when_only_a_person_may_accept_it(world):
    """#2159: risk high, so its lead may not accept it; before, that alone kept the automatic director away."""
    issue = file_review_stopped(world, risk=HIGH)
    lead_defect(world, issue)
    world.boss = {"action": "correct", "note": NARROW}
    world.w._review_gave_up(issue, SHA, "independent")
    (s,) = director_sessions(world)
    assert "## Review defects on the verified commit" in s.prompt and "WIDE-FINDING" in s.prompt
    rec = world.ctl.task(K)
    new = rec["director"][-1]["correction"]
    assert rec["director"][-1] == {**rec["director"][-1], "action": "correct", "note": NARROW, "sha": SHA, "by": BOSS}
    assert rec["state"] == "verified" and rec["reviews"][-1]["correction"] == new      # the round is settled
    fix = world.q.get(REPO, int(new.rpartition("#")[2]))
    card = parse_card(fix.body)
    assert card.fixes == issue.number and fix.state == "ready"
    assert approval.approved_by(world.ctl, fix) == BOSS
    assert "NARROW-FINDING" in card.done_when and "WIDE-FINDING" not in card.done_when   # the bar is the director's note
    assert "WIDE-FINDING" in body_notes(fix.body) and "narrowed by the automatic director" in body_notes(fix.body)
    (said,) = says(world, issue, "🧭")
    assert said.startswith("🧭 **Director (automatic)**: **narrow correction filed**") and new in said


def test_the_review_of_a_narrow_correction_judges_the_directors_ruling_and_not_the_finding_it_set_aside(world):
    """2026-11-28: the brief of the correction's review still carried the lead's wide finding (reviewbar added the
    newest defect review of the corrected card that was not in done_when), so the ruling did not survive the review."""
    issue = file_review_stopped(world, risk=HIGH)
    lead_defect(world, issue)
    world.boss = {"action": "correct", "note": NARROW}
    world.w._review_gave_up(issue, SHA, "independent")
    new = world.ctl.task(K)["director"][-1]["correction"]
    fix = world.q.get(REPO, int(new.rpartition("#")[2]))
    corr = world.w._correction_info(fix, parse_card(fix.body))
    assert corr["targets"] == [K] and "NARROW-FINDING" in corr["findings"]
    assert "WIDE-FINDING" not in corr["findings"] and "Review finding on" not in corr["findings"]


def test_without_a_defect_a_person_only_card_still_gets_no_turn(world):
    issue = file_review_stopped(world, risk=HIGH)
    world.boss = {"action": "correct", "note": NARROW}
    world.w._review_gave_up(issue, SHA, "independent")
    assert not director_sessions(world)


def test_correct_needs_a_defect_on_the_commit(world):
    issue = file_review_stopped(world)
    world.boss = {"action": "correct", "note": NARROW}
    world.w._review_gave_up(issue, SHA, "independent")
    assert_fell_through(world, issue, "no review found a defect on the verified commit", state_="verified")
    assert len(world.q.list(REPO)) == 1


def test_correct_is_for_a_verified_card(world):
    issue = file_blocked(world)
    escalate(world, issue, boss={"action": "correct", "note": NARROW})
    assert_fell_through(world, issue, "correct is for a verified card with a review defect; this one is blocked")


def test_correct_counts_toward_the_correction_depth_cap(world):
    world.cfg.cards["max_correction_depth"] = 0
    issue = file_review_stopped(world)
    lead_defect(world, issue)
    world.boss = {"action": "correct", "note": NARROW}
    world.w._review_gave_up(issue, SHA, "independent")
    assert_fell_through(world, issue, "max_correction_depth", state_="verified")
    assert len(world.q.list(REPO)) == 1 and "correction" not in world.ctl.task(K)["reviews"][-1]


def test_correct_files_only_one(world):
    issue = file_review_stopped(world)
    lead_defect(world, issue)
    world.boss = {"action": "correct", "note": NARROW}
    world.w._review_gave_up(issue, SHA, "independent")
    assert len(world.q.list(REPO)) == 2
    rec = state.read(world.ctl.root, K)
    rec["review_dispatch"]["independent"].update(attempts=3, at=iso())
    rec["review_dispatch"]["independent"].pop("stopped", None)
    state.write(world.ctl.root, rec)
    world.w._review_gave_up(issue, SHA, "independent")
    assert len(world.q.list(REPO)) == 2
    assert "was already filed for this commit" in world.ctl.task(K)["director"][-1]["note"]


# == 2. approve: release the prerequisite filed for a blocked card =====================================================
ASK = {"action": "escalate", "note": "LEAD-NOTE: approve and dispatch the prerequisite #2, then run this again."}
APPROVE = {"action": "approve", "target": "#2", "note": "DIRECTOR-NOTE: #2 fixes the render inputs this card needs."}


def test_the_director_releases_a_prerequisite_and_the_card_waits_for_it(world):
    """#2465 and #2466: the lead asked for exactly this, and it took a person seven hours to say yes."""
    issue = file_blocked(world)
    pre = add(world, "Fix the render inputs")
    escalate(world, issue, boss=APPROVE, lead=ASK)
    (s,) = director_sessions(world)
    tied = s.prompt.split("## Cards tied to this one")[1].split("## The failing")[0]
    assert "- #2 (fm:proposed, team quests, milestone none): Fix the render inputs" in tied
    now_pre = world.q.get(REPO, pre.number)
    assert now_pre.state == "ready" and approval.approved_by(world.ctl, now_pre) == BOSS
    assert says(world, pre, "🧭 **Director (automatic)**: released for #1")
    rec = world.ctl.task(K)
    assert rec["state"] == "ready" and rec["guidance"] == APPROVE["note"]
    assert rec["director"][-1] == {**rec["director"][-1], "action": "approve", "released": pre.key,
                                   "changes": [f"released {pre.key}", "depends_on + #2"]}
    live = world.q.get(REPO, issue.number)
    assert live.state == "ready" and parse_card(live.body).depends_on == [2]
    assert approval.approved_by(world.ctl, live) == BOSS and approval.is_approved(world.ctl, live)
    assert NOTES in body_notes(live.body) and "Waits for #2, which the automatic director released" in body_notes(live.body)
    (said,) = says(world, issue, "🧭")
    assert "**prerequisite released**" in said and "this card runs again once it has merged" in said


def test_a_prerequisite_that_names_the_card_is_tied_to_it_too(world):
    issue = file_blocked(world)
    pre = add(world, "Fix the render inputs", notes="Prerequisite of #1.")
    escalate(world, issue, boss=APPROVE)                                      # the lead's note names no card
    assert world.q.get(REPO, pre.number).state == "ready" and world.ctl.task(K)["state"] == "ready"


@pytest.mark.parametrize("kw, why", [
    (dict(team="engine", scope={"paths": ["server/x.cs"]}), "#2 belongs to team engine, not quests"),
    (dict(scope={"paths": ["quests/secret/key.json"]}), "#2 touches a person-only (`high_risk`) path: quests/secret/key.json"),
    (dict(milestone="Next"), "#2 is in milestone Next, not none"),
    (dict(acceptance=["dotnet test server"]), "#2 is not a valid card"),
    (dict(size="L"), "#2 is size L: it must be planned into S/M cards first"),
    (dict(state_="ready", approved=True), "#2 is fm:ready, not a proposed card"),
    (dict(raw="<!-- fm:task -->\n```yaml\ngoal: render the tier: both pieces\n```\n"), "#2 is not a valid card (invalid YAML"),
])
def test_what_the_director_may_not_release(world, kw, why):
    issue = file_blocked(world)
    pre = add(world, "Fix the render inputs", **kw)
    escalate(world, issue, boss=APPROVE, lead=ASK)
    assert_fell_through(world, issue, why)
    now_pre = world.q.get(REPO, pre.number)
    assert now_pre.state == pre.state and approval.approved_by(world.ctl, now_pre) in (None, "sam@lap1")


def test_a_card_nothing_ties_to_this_one_is_not_released(world):
    issue = file_blocked(world)
    pre = add(world, "Some other proposed card")
    escalate(world, issue, boss=APPROVE)
    assert_fell_through(world, issue, "nothing ties #2 to #1")
    assert world.q.get(REPO, pre.number).state == "proposed"


def test_a_card_filed_before_the_blocked_one_is_not_released(world):
    old = add(world, "An old proposed card that names #2")
    c = TaskCard(goal="the blocked card", team="quests", acceptance=[OLD], scope={"paths": ["quests/lantern.json"]})
    n = world.q.create(REPO, "blocked", render_body(c, NOTES), ["fm:blocked"])
    issue = world.q.get(REPO, n)
    approval.record(world.ctl, [issue], "sam@lap1")
    rec = state.read(world.ctl.root, issue.key)
    rec.update(state="blocked", generation=1, blocked_reason="checks failed")
    state.write(world.ctl.root, rec)
    escalate(world, issue, boss={**APPROVE, "target": "#1"})
    assert "#1 was filed before #2" in world.ctl.task(issue.key)["director"][-1]["note"]
    assert world.q.get(REPO, old.number).state == "proposed"


def test_approve_is_for_a_blocked_card(world):
    issue = file_review_stopped(world)
    lead_defect(world, issue)
    add(world, "Fix the render inputs", notes="Prerequisite of #1.")
    world.boss = APPROVE
    world.w._review_gave_up(issue, SHA, "independent")
    assert_fell_through(world, issue, "approve is for a blocked card; this one is verified", state_="verified")


# == 3. supersede: retire a blocked card for the card that replaces it ================================================
SUPERSEDE = {"action": "supersede", "target": "#1", "by": "#3", "note": "DIRECTOR-NOTE: #3 carries the engine fix."}


def test_the_director_retires_a_card_and_its_dependents_wait_for_the_replacement(world):
    """#2291 and #2470: the content card could not fix an engine defect; an engine card replaced it."""
    issue = file_blocked(world)
    waits = add(world, "Quest content that needs the fix", state_="ready", approved=True, depends_on=[1])
    other = add(world, "Engine: carry BindKind (supersedes #1)", state_="ready", approved=True, team="engine",
                scope={"paths": ["server/journal.cs"]})
    escalate(world, issue, boss=SUPERSEDE)
    rec = world.ctl.task(K)
    assert rec["state"] == "superseded" and rec["superseded_by"] == other.key
    assert rec["director"][-1] == {**rec["director"][-1], "action": "supersede", "superseded_by": other.key}
    gone = world.q.get(REPO, issue.number)
    assert gone.closed and gone.state == "superseded"
    moved = world.q.get(REPO, waits.number)
    assert parse_card(moved.body).depends_on == [3] and approval.is_approved(world.ctl, moved) and moved.state == "ready"
    assert any("#1 was superseded by #3" in c and "now waits for #3" in c for c in comments(world, waits))
    (said,) = says(world, issue, "🧭")
    assert "**superseded**" in said and f"{other.key} replaces this card" in said
    assert world.q.get(REPO, other.number).state == "ready"                   # the replacement is left as it was


def test_a_replacement_that_is_still_proposed_is_released_under_the_same_rules(world):
    issue = file_blocked(world)
    add(world, "A card in between that has nothing to do with it")
    other = add(world, "Do it another way (supersedes #1)")
    escalate(world, issue, boss=SUPERSEDE)
    now_other = world.q.get(REPO, other.number)
    assert now_other.state == "ready" and approval.approved_by(world.ctl, now_other) == BOSS
    assert world.ctl.task(K)["state"] == "superseded"


@pytest.mark.parametrize("kw, boss, why", [
    (dict(team="engine", scope={"paths": ["server/x.cs"]}), SUPERSEDE, "#3 belongs to team engine, not quests"),
    (dict(title="A card that names nothing", state_="ready", approved=True), SUPERSEDE, "nothing ties #3 to #1"),
    (dict(state_="cancelled"), SUPERSEDE, "#3 is cancelled: it replaces nothing"),
    (dict(state_="ready", approved=True), {**SUPERSEDE, "target": "#2"}, "it may only supersede the card on its desk (#1)"),
    (dict(state_="ready", approved=True), {**SUPERSEDE, "by": "#1"}, "#1 is the card on the desk itself"),
    (dict(state_="ready", approved=True), {**SUPERSEDE, "by": "#9"}, "there is no card #9"),
])
def test_what_the_director_may_not_supersede_with(world, kw, boss, why):
    issue = file_blocked(world)
    waits = add(world, "Quest content that needs the fix", state_="ready", approved=True, depends_on=[1])
    kw = {"title": "Do it another way (supersedes #1)", **kw}
    add(world, kw.pop("title"), **kw)
    escalate(world, issue, boss=boss)
    assert_fell_through(world, issue, why)
    assert parse_card(world.q.get(REPO, waits.number).body).depends_on == [1]


# == 4. the idle alarm ================================================================================================
def aged(world, key=K, minutes=120):
    """The card landed on the desk `minutes` ago."""
    rec = state.read(world.ctl.root, key)
    then = iso(now() - timedelta(minutes=minutes))
    for e in (rec.get("triage") or []) + (rec.get("director") or []):
        e["at"] = then
    state.write(world.ctl.root, rec)


def handed_to_owner(tmp_path, **studio_kw):
    """A blocked card the automatic director handed to the owner with its only turn."""
    world = make_world(tmp_path, director_turns=1, **studio_kw)
    issue = file_blocked(world)
    escalate(world, issue, boss={"action": "owner", "note": OWNER_NOTE})
    assert world.ctl.task(K)["director_turns"] == 1 and len(director_sessions(world)) == 1
    return world, issue


def alarm(world, started=0):
    world.w._idle_alarm(world.q.list(REPO), started, once=True)


def test_a_card_left_on_the_desk_while_the_machine_is_idle_gets_a_fresh_turn(tmp_path):
    world, issue = handed_to_owner(tmp_path)
    pre = add(world, "The prerequisite, filed after the director gave up", notes="Prerequisite of #1.")
    world.boss = APPROVE
    alarm(world)
    assert len(director_sessions(world)) == 1                 # it landed a moment ago: not yet
    aged(world)
    alarm(world)
    s = director_sessions(world)[-1]
    assert len(director_sessions(world)) == 2 and "Idle alarm: this card has waited on the director's desk since" in s.prompt
    assert "- #2 (fm:proposed, team quests, milestone none)" in s.prompt
    rec = world.ctl.task(K)
    assert rec["state"] == "ready" and rec["director"][-1]["action"] == "approve" and rec["director"][-1]["alarm"] is True
    assert rec["director_turns"] == 1 and rec["director_alarm_at"]            # outside the turn limit
    assert world.q.get(REPO, pre.number).state == "ready"


def test_an_alarm_turn_that_changes_nothing_is_quiet_and_comes_once_an_hour(tmp_path):
    world, issue = handed_to_owner(tmp_path)
    aged(world)
    before, entries = comments(world, issue), world.ctl.task(K)["director"]
    world.boss = {"action": "owner", "note": "still the owner's"}
    alarm(world)
    assert len(director_sessions(world)) == 2
    rec = world.ctl.task(K)
    assert comments(world, issue) == before and rec["director"] == entries     # no second "needs the owner", no new notice
    assert director.owner_entry(rec)["note"] == OWNER_NOTE and rec["state"] == "blocked"
    alarm(world)
    assert len(director_sessions(world)) == 2                 # within the hour: no further turn
    rec["director_alarm_at"] = iso(now() - timedelta(minutes=61))
    state.write(world.ctl.root, rec)
    world.boss = {"action": "retry", "note": ""}              # no decision at all
    alarm(world)
    assert len(director_sessions(world)) == 3 and comments(world, issue) == before


def test_no_alarm_while_work_starts_the_machine_is_full_or_it_is_off(tmp_path):
    world, issue = handed_to_owner(tmp_path)
    aged(world)
    world.boss = {"action": "retry", "note": "again"}
    alarm(world, started=1)
    world.w.running = {f"k{i}": object() for i in range(world.cfg.slots["agent"])}
    alarm(world)
    world.w.running = {}
    world.cfg.studio["idle_alarm_minutes"] = 0
    alarm(world)
    assert len(director_sessions(world)) == 1 and world.ctl.task(K)["state"] == "blocked"
    world.cfg.studio["idle_alarm_minutes"] = 180              # two hours on the desk is not three
    alarm(world)
    assert len(director_sessions(world)) == 1
    world.cfg.studio["idle_alarm_minutes"] = 30
    alarm(world)
    assert len(director_sessions(world)) == 2 and world.ctl.task(K)["state"] == "ready"


def test_a_card_that_left_the_desk_gets_no_alarm(tmp_path):
    world, issue = handed_to_owner(tmp_path)
    aged(world)
    rec = state.read(world.ctl.root, K)
    rec.update(state="blocked", generation=2)                 # a person retried it and it blocked again, untriaged
    state.write(world.ctl.root, rec)
    alarm(world)
    assert len(director_sessions(world)) == 1 and director.desk_trigger(rec, 3) is None


def test_the_alarm_also_reaches_a_verified_card_whose_review_gave_up(tmp_path):
    world = make_world(tmp_path)
    issue = file_review_stopped(world, risk=HIGH)
    lead_defect(world, issue)
    world.boss = {"action": "owner", "note": OWNER_NOTE}
    world.w._review_gave_up(issue, SHA, "independent")
    aged(world)
    world.boss = {"action": "correct", "note": NARROW}
    alarm(world)
    assert world.ctl.task(K)["director"][-1]["action"] == "correct" and len(world.q.list(REPO)) == 2


def test_the_alarm_notice_is_one_stalled_event_per_hour_and_set_of_cards():
    at = now().replace(minute=5)
    kind, id1, text = director.alarm_event("lap1", ["acme/app#7", "acme/app#3"], 30, at)
    assert kind == "stalled" and "`lap1` has a free slot" in text and "over 30 min: #7, #3" in text
    assert director.alarm_event("lap1", ["acme/app#3", "acme/app#7"], 30, at.replace(minute=50))[1] == id1
    assert director.alarm_event("lap1", ["acme/app#3"], 30, at)[1] != id1
    assert director.alarm_event("lap1", ["acme/app#7", "acme/app#3"], 30, at + timedelta(hours=1))[1] != id1


# == 5. the brief: `owner` is only for the owner-only list ============================================================
def brief(world, **studio_kw):
    world.cfg.studio.update(studio_kw)
    issue = file_blocked(world)
    rec = world.ctl.task(issue.key)
    card = parse_card(issue.body)
    return director_prompt(world.cfg, world.w.team_of(issue, card), issue, card, {"generation": 1, "stages": []}, rec, "",
                           {"kind": "escalate", "entry": ASK}, ["lap1"], related=["- #2 (fm:proposed): x"])


def test_the_brief_names_the_owner_only_list_and_the_new_commands(world):
    text = brief(world, owner_only=["new lore names", "auth", "balance", "the store"])
    assert "`owner` is only for\nnew lore names; auth; balance; the store. Everything else you decide yourself" in text
    assert "When in doubt, `owner`" not in text and "or you are not sure" not in text
    for cmd in ('work director correct --note "', 'work director approve <key> --note "',
                'work director supersede #1 --by <key> --note "'):
        assert cmd in text
    assert "- #2 (fm:proposed): x" in text.split("## Cards tied to this one")[1]


def test_without_the_setting_the_list_is_the_person_only_work(world):
    text = brief(world)
    assert "a person-only (`high_risk`) path; accepting, merging or cancelling work" in text


# == 6. the command as an agent types or prints it ====================================================================
def test_the_new_decisions_are_read_and_refused_like_the_others():
    read = director.read
    assert read({"action": "correct", "note": "n"}) == ({"action": "correct", "note": "n"}, "")
    assert read({"action": "approve", "note": "n", "target": "acme/app#12"})[0]["target"] == "acme/app#12"
    assert read({"action": "approve", "note": "n"})[1].startswith("approve needs the card to release")
    assert read({"action": "supersede", "note": "n", "target": "1"})[1] == "supersede needs --by <the card that replaces it>"
    assert read({"action": "supersede", "note": "n", "by": "#3"})[0] == {"action": "supersede", "note": "n", "by": "#3"}
    assert "belongs to `work director approve` and `work director supersede` only" in read({"action": "retry", "note": "n", "target": "2"})[1]
    assert "--by belongs to `work director supersede` only" in read({"action": "approve", "note": "n", "target": "2", "by": "3"})[1]
    for gone in ("accept", "merge", "cancel"):
        assert read({"action": gone, "note": "n"})[0] is None


def test_a_printed_command_is_read_with_its_card(tmp_path):
    parse = director.parse_command
    assert parse('Done.\nfm director approve #2466 --note "release it"') == {"action": "approve", "note": "release it", "target": "#2466"}
    assert parse('work director supersede acme/app#1 --by #7 --note "replaced"') == {
        "action": "supersede", "note": "replaced", "target": "acme/app#1", "by": "#7"}
    assert parse('work director correct --note "one finding"') == {"action": "correct", "note": "one finding"}
    assert parse('work director retry #5 --note "x"') is None and parse('work director approve soon --note "x"') is None
    p = cli.build_parser() if hasattr(cli, "build_parser") else None
    if p is not None:
        a = p.parse_args(["director", "supersede", "#1", "--by", "#3", "--note", "n"])
        assert (a.action, a.key, a.by) == ("supersede", "#1", "#3")


# == 7. issue 111: a card that does not parse ==========================================================================
BROKEN = "<!-- fm:task -->\n```yaml\ntype: agent\ngoal: Zone carries the placement for its tier: gather nodes\nacceptance:\n- cmd: " + OLD + "\n```\n"


def facts(world):
    issues = world.q.list(REPO)
    return {"issues": issues, "recs": {r["key"]: r for r in world.ctl.tasks()}, "rn": {}, "unapproved": set(), "starving": {}}


def test_a_proposed_card_that_does_not_parse_is_on_the_desk_as_an_invalid_card(world):
    good = add(world, "a good proposed card")
    bad = add(world, "Zone gather nodes", raw=BROKEN)
    ready = add(world, "labelled ready by hand", raw=BROKEN, state_="ready")
    done = add(world, "merged long ago", raw=BROKEN, state_="merged")
    desk = statusview.desk(world.cfg, facts(world))
    assert set(desk) == {bad.key, ready.key} and good.key not in desk and done.key not in desk
    assert desk[bad.key].startswith("invalid card: invalid YAML") and "line 2" in desk[bad.key]
    assert "quote the value" in desk[bad.key]


def test_fm_approve_ends_with_an_error_that_names_the_cards_and_the_line(world, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_ctx", lambda: (world.cfg, world.q, world.ctl))
    monkeypatch.setattr(cli, "_vendor_warnings", lambda *a: [])
    monkeypatch.setattr(cli, "_guard_release_tree", lambda *a: None)
    parent = add(world, "the epic", size="epic", state_="planned")
    good = add(world, "a good child", parent=parent.number)
    bad = add(world, "a broken child", raw=BROKEN.replace("type: agent", f"type: agent\nparent: {parent.number}"))
    with pytest.raises(SystemExit) as stop:
        cli.cmd_approve(argparse.Namespace(target=parent.key))
    out = capsys.readouterr().out
    assert f"released to fm:ready: #{good.number}" in out                     # the good ones are still released
    assert f"#{bad.number}: NOT RELEASED, the card does not parse: invalid YAML" in out and "line 3" in out
    assert f"1 card(s) were NOT released because their text does not parse: #{bad.number}" in str(stop.value)
    assert world.q.get(REPO, bad.number).state == "proposed" and world.q.get(REPO, good.number).state == "ready"


# -- 2026-12-13: who filed the card the director releases ------------------------------------------------------------
def test_the_director_releases_only_a_card_one_of_the_teams_people_filed():
    """Nothing looked at who filed the card. Its link to the desk card, its team and its milestone are its own text,
    and `fm:proposed` is a label: anyone who may open and label an issue could write a card the director agent then
    released, and a worker ran its checks."""
    from workcard.config import Config
    from workcard.queue import Issue
    cfg = Config(home="x", reviewers=["mira"], studio={"director": "alice", "coordinators": ["carol"]},
                 teams={"quests": {"title": "Quests", "paths": ["quests/**"], "owners": ["erin"]}})
    filers = director.trusted_filers(cfg, "Worker-Bot")
    assert filers == {"mira", "alice", "carol", "erin", "worker-bot"}
    desk = Issue("acme/app", 1, "the blocked card", render_body(TaskCard(goal="build the quest log", acceptance=["true"])),
                 ["fm:blocked"])
    body = render_body(TaskCard(goal="fix the render inputs", acceptance=["true"], scope={"paths": ["quests/a.json"]}),
                       "Filed for #1.")
    card = lambda author: Issue("acme/app", 2, "the prerequisite", body, ["fm:proposed"], author=author)
    problem = lambda author, f=filers: director.release_problem(cfg, desk, "quests", None, card(author), None, filers=f)
    assert problem("Erin") == "" and problem("worker-bot") == ""
    said = problem("mallory")
    assert "opened by mallory" in said and "a person approves it" in said
    assert "an account GitHub did not name" in problem(None)
    assert problem(None, None) == ""                      # the offline file queue has no authors: the other rules decide


def test_a_single_issue_read_names_its_author():
    from workcard.queue import GitHubQueue
    i = GitHubQueue()._issue("o/r", {"number": 7, "title": "t", "body": "b", "labels": [], "state": "open",
                                     "user": {"login": "mallory"}})
    assert i.author == "mallory"
    assert GitHubQueue()._issue("o/r", {"number": 7, "title": "t", "labels": []}).author is None

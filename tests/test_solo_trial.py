"""The solo preset, and a lead on trial: `trial = true` records what the lead would accept and accepts nothing."""
import argparse
import tomllib

import pytest

from workcard import cli, presets, studio
from workcard.config import Config
from workcard.reviewvalue import trial_lines, trial_value
from workcard.taskspec import TaskCard
from tests.test_gap_fixes import K, SHA, add, set_rec, world  # noqa: F401  (fixture)

TEAM_TOML = '# mine\nprefer = ["claude", "claude-api", "codex"]\nreviewers = ["me"]\n\n[adapters.claude-api]\nkind = "claude"\n'
LOW = {"tier": "low", "reasons": ["small"], "director": [], "director_only": []}


def solo(vendors=("claude", "codex"), adapters=None):
    return presets.for_vendors(presets.load("solo"), list(vendors), adapters)


# -- the preset -----------------------------------------------------------------------------------------------------------
def test_it_gives_a_team_toml_without_teams_one_team_on_trial():
    text = presets.overlay(TEAM_TOML, solo())
    data = tomllib.loads(text)
    assert text.startswith("# mine\n") and studio.problems(data) == []
    assert data["teams"] == {"solo": {"title": "Solo", "paths": ["**"], "lead": "codex", "accept": "low", "trial": True,
                                      "require_reviews": ["independent"]}}
    assert data["reviews"] == {"independent": {"vendor": "codex", "min_tier": "medium"}}
    assert presets.overlay(text, solo()) == text                                   # again: nothing changes


def test_applying_it_again_does_not_bring_a_finished_trial_back():
    text = presets.overlay(TEAM_TOML, solo()).replace("trial = true", "trial = false")
    assert presets.overlay(text, solo()) == text


@pytest.mark.parametrize("other", ["kanban-team", "game-studio"])
def test_another_preset_can_follow_it(other):
    text = presets.overlay(presets.overlay(TEAM_TOML, solo()), presets.load(other))
    assert studio.problems(tomllib.loads(text)) == []


def test_your_own_reviewer_settings_stay():
    data = tomllib.loads(presets.overlay(TEAM_TOML + '\n[reviews.independent]\nvendor = "gemini"\n', solo()))
    assert data["reviews"] == {"independent": {"vendor": "gemini"}}


def test_it_refuses_a_studio_that_has_teams_and_says_what_to_do():
    with pytest.raises(ValueError, match="yours has engine.*work team set teams.engine.trial true"):
        presets.overlay('[teams.engine]\nlead = "claude"\naccept = "low"\n', solo())


@pytest.mark.parametrize("vendors,adapters,want", [
    (["claude", "codex"], None, "codex"), (["codex", "claude"], None, "claude"), (["claude"], None, "claude"), ([], None, "claude"),
    (["claude", "claude-api", "codex"], {"claude-api": {"kind": "claude"}}, "codex"),         # the same agent, billed elsewhere
    (["claude", "web"], {"web": {"kind": "cloud"}}, "claude")])
def test_the_reviewer_is_another_kind_of_local_agent_when_there_is_one(vendors, adapters, want):
    p = solo(vendors, adapters)
    assert p["new_team"]["lead"] == p["reviews_defaults"]["independent"]["vendor"] == want


def test_the_command_shows_and_saves_it(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    cfg.prefer = ["claude"]
    cfg.team_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.team_path.write_text('prefer = ["claude"]\n')
    saved = {}
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(cli, "save_team_file", lambda c, base, text, msg, merge=None: saved.update(text=merge(base)))
    cli.cmd_studio(argparse.Namespace(sub="apply", file=None, name=None, preset="solo", yes=True))
    out = capsys.readouterr().out
    assert '[teams.solo] trial: (not set) -> true' in out and '[reviews.independent] vendor: (not set) -> "claude"' in out
    assert "claude both builds and reviews" in out and "still needed" not in out and "only [studio] changes" not in out
    assert "trial = true" in saved["text"]


# -- the setting -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("team,said", [({"trial": "yes", "lead": "claude", "accept": "low"}, "must be true or false"),
                                       ({"trial": True, "lead": "claude"}, "needs a `lead` and an `accept`"),
                                       ({"trial": True, "accept": "low"}, "needs a `lead` and an `accept`")])
def test_a_trial_that_shows_nothing_is_refused(team, said):
    assert any(said in p for p in studio.problems({"teams": {"a": team}}))


def test_the_team_that_owns_everything_gets_a_card_for_everything(tmp_path):
    card = TaskCard(goal="tidy the whole repository", acceptance=["true"])
    assert card.scope.paths == ["**"]
    own = lambda *paths: Config(home=tmp_path, teams={"a": {"paths": list(paths)}})
    assert studio.team_for(own("**"), [], card).id == "a" and studio.team_for(own("src/**"), [], card) is None


# -- the decision -----------------------------------------------------------------------------------------------------------
@pytest.fixture
def verified(world, monkeypatch):
    cfg, q, ctl, w = world
    cfg.teams = {"solo": {"title": "Solo", "paths": ["**"], "lead": "fake", "accept": "low", "trial": True}}
    add(q, state_="verified")
    set_rec(ctl, K, state="verified", generation=1, team="solo", risk=LOW, verified={"sha": SHA, "branch": "b", "run_id": "r"},
            reviews=[{"role": "lead", "verdict": "pass", "by": "lead:solo", "sha": SHA, "at": "2026-01-01T00:00:00Z"}])
    w.said = []
    monkeypatch.setattr(w, "_comment", lambda repo, n, body: w.said.append(body))
    monkeypatch.setattr("workcard.accept.tag_accepted", lambda *a, **k: None)
    return cfg, q, ctl, w


def test_a_lead_on_trial_accepts_nothing_and_says_it_once(verified):
    cfg, q, ctl, w = verified
    for _ in range(3):
        w._studio_accept("acme/app")
    rec = ctl.task(K)
    assert rec["state"] == "verified" and [t["sha"] for t in rec["trial"]] == [SHA] and rec["trial"][0]["tier"] == "low"
    assert len(w.said) == 1 and "would have accepted" in w.said[0] and "Nothing is accepted" in w.said[0]
    d = studio.decision(cfg, rec, ctl.task)
    assert d["owner"] == "director" and "on trial" in d["why"] and not d.get("accept") and d["waits_for"] == ["me"]
    assert "on trial" in studio.handed_to_person(cfg, rec)                          # it reserves no group while it waits


def test_it_says_nothing_about_what_the_lead_would_not_accept(verified):
    cfg, q, ctl, w = verified
    set_rec(ctl, K, risk={**LOW, "tier": "medium"})
    w._studio_accept("acme/app")
    set_rec(ctl, K, risk=LOW, reviews=[{"role": "lead", "verdict": "defect", "by": "lead:solo", "sha": SHA, "note": "x"}])
    w._studio_accept("acme/app")
    assert not ctl.task(K).get("trial") and w.said == []


def test_ending_the_trial_lets_the_lead_accept(verified):
    cfg, q, ctl, w = verified
    w._studio_accept("acme/app")
    cfg.teams["solo"]["trial"] = False
    w._studio_accept("acme/app")
    assert ctl.task(K)["state"] == "accepted" and ctl.task(K)["accepted"]["by"] == "lead:solo"


def test_the_run_report_says_it_is_a_trial(verified):
    cfg, q, ctl, w = verified
    result = {"state": "verified", "run_id": "r", "generation": 1, "host": "lap", "vendor": "fake", "size": "S", "tested_sha": SHA,
              "base_sha": SHA, "agent_summary": "", "stages": [], "usage": {}, "budget": {}, "risk": LOW, "team": "solo",
              "code_repo": "acme/app", "changed": True, "evidence_valid": True, "artifacts": [], "backstop": None}
    text = w._report(q.get("acme/app", 1), TaskCard(goal="build the quest log", acceptance=["true"]), result, False)
    assert "(on trial); you decide" in text and "may accept it" not in text


# -- the comparison -------------------------------------------------------------------------------------------------------
def task(n, state="merged", accepted=True, at="2026-01-02", **kw):
    sha = f"{n:040d}"
    return {"key": f"acme/app#{n}", "state": state, "trial": [{"sha": sha, "team": "solo", "tier": "low", "at": "2026-01-02"}],
            "verified": {"sha": sha}, **({"accepted": {"sha": sha}} if accepted else {}), **kw}


def test_the_comparison_names_every_disagreement():
    defect = {"role": "github-me", "verdict": "defect", "sha": f"{3:040d}", "at": "2026-01-03"}
    earlier = {"role": "x", "verdict": "defect", "sha": f"{1:040d}", "at": "2026-01-01"}
    tasks = [task(1, reviews=[earlier]), task(2), {"key": "acme/app#9", "state": "ready", "corrects": "acme/app#2"},
             task(3, "verified", False, reviews=[defect]), task(4, "cancelled", False), task(5, "verified", False), task(6, "merged", False)]
    got = trial_value(tasks)["solo"]["low"]
    assert got == {"accepted": ["acme/app#1", "acme/app#6"], "corrected": ["acme/app#2"], "defect": ["acme/app#3"], "dropped": ["acme/app#4"],
                   "waiting": ["acme/app#5"]}
    text = "\n".join(trial_lines(trial_value(tasks), {"solo": "Solo"}))
    assert "would have accepted 6 commit(s)" in text and "acme/app#3" in text and "acme/app#1" not in text
    assert "work team set teams.solo.trial false" in text
    assert trial_lines(trial_value(tasks), {}) == []                               # no team on trial: no section
    assert "0 commit(s) so far" in "\n".join(trial_lines({}, {"solo": "Solo"}))

"""2026-11-09: leads could accept at most medium and risk.py hard-coded 800/200/10 and "outside the team's paths = high",
so art cards (generated Python, evidence images) and cross-folder fixes all landed on the director. A misspelt
`accept` silently meant "none". Thresholds are settable per team now, `accept = "high"` is an opt-in that still
leaves high-risk paths and checks that prove nothing with the director, and bad values are refused loudly."""
from pathlib import Path

import pytest

from workcard import risk, studio
from workcard.config import Config
from workcard.taskspec import TaskCard

TEAMS = {"art": {"title": "Art", "lanes": ["art"], "paths": ["art/**"], "lead": "lead", "accept": "high", "require_reviews": ["independent"],
                 "risk": {"high_lines": 3000, "medium_lines": 600, "medium_files": 40, "outside_paths": "medium"}},
         "quests": {"title": "Quests", "lanes": ["content"], "paths": ["quests/**"], "lead": "lead", "accept": "medium"}}


def cfg(teams=TEAMS, st=None):
    return Config(home=Path("/tmp/x"), teams=teams, studio=st if st is not None else {"high_risk": ["contracts/**"]})


def ch(path, a=10, d=0, status="M", binary=False):
    return {"path": path, "status": status, "added": a, "deleted": d, "binary": binary}


def card(**kw):
    kw.setdefault("goal", "kit pieces")
    kw.setdefault("acceptance", ["python -I -m unittest tools.kit"])
    return TaskCard(**kw)


def assess(c, team_id, changed, checks=("python -I -m unittest tools.kit",)):
    team = studio.teams(c)[team_id]
    return risk.assess(changed, list(checks), [], card(), team, studio.studio(c).get("high_risk"),
                       limits=studio.risk_limits(c, team))


def test_team_thresholds_replace_the_hard_coded_ones():
    c = cfg()
    art = assess(c, "art", [ch("art/gen.py", 1500)])
    assert art["tier"] == "medium" and "1500 changed lines (over 600)" in art["reasons"][0]
    quests = assess(c, "quests", [ch("quests/gen.py", 1500)])
    assert quests["tier"] == "high" and "over 800" in quests["reasons"][0]
    assert assess(c, "art", [ch(f"art/e{i}.py", 1) for i in range(30)])["tier"] == "low"


def test_studio_wide_thresholds_and_team_override():
    c = cfg(st={"risk": {"high_lines": 100}})
    assert "over 100" in assess(c, "quests", [ch("quests/a.py", 150)])["reasons"][0]
    assert assess(c, "art", [ch("art/a.py", 150)])["tier"] == "low"           # the team's 600/3000 win


def test_outside_paths_can_be_medium():
    c = cfg()
    out = assess(c, "art", [ch("art/a.py"), ch("docs/art/evidence/notes.md")])
    assert out["tier"] == "medium" and any("outside the team's area" in r for r in out["reasons"])
    assert assess(c, "quests", [ch("quests/a.py"), ch("docs/x.md")])["tier"] == "high"


def test_accept_high_takes_high_risk_but_never_high_risk_paths_or_weak_checks():
    c = cfg()
    art = studio.teams(c)["art"]
    big = assess(c, "art", [ch("art/gen.py", 5000)])
    assert big["tier"] == "high" and big["director"] == []
    assert art.may_accept("high", big)
    contract = assess(c, "art", [ch("contracts/Protocol.cs", 5)])
    assert contract["tier"] == "high" and contract["director"]
    assert not art.may_accept("high", contract)
    weak = assess(c, "art", [ch("art/a.py")], checks=("git diff --check",))
    assert weak["tier"] == "high" and not art.may_accept("high", weak)
    assert not art.may_accept("high", {"tier": "high"})                       # measured before this release
    assert not art.may_accept("high")
    assert not studio.teams(c)["quests"].may_accept("high", big)


def test_decision_names_why_a_high_card_stays_with_the_director():
    c = cfg()
    rec = {"team": "art", "risk": assess(c, "art", [ch("contracts/Protocol.cs", 5)]), "verified": {"sha": "abc"},
           "reviews": [{"sha": "abc", "role": "lead", "verdict": "pass"}]}
    d = studio.decision(c, rec, lambda k: None)
    assert d["owner"] == "director" and d["why"].startswith("only a person may sign this off, whatever the team's level: touches high-risk paths")
    rec["risk"] = assess(c, "art", [ch("art/gen.py", 5000)])
    rec["reviews"].append({"sha": "abc", "role": "independent", "verdict": "pass"})
    assert studio.decision(c, rec, lambda k: None).get("accept") is True


@pytest.mark.parametrize("data, word", [
    ({"teams": {"x": {"accept": "medum"}}}, "accept = 'medum' is not a level"),
    ({"teams": {"x": {"risk": {"high_line": 3}}}}, "high_line is not a setting"),
    ({"teams": {"x": {"risk": {"high_lines": "lots"}}}}, "must be a whole number"),
    ({"teams": {"x": {"risk": {"outside_paths": "never"}}}}, "outside_paths must be low, medium or high"),
    ({"studio": {"risk": {"medium_files": -1}}}, "[studio.risk].medium_files"),
])
def test_bad_settings_are_named(data, word):
    assert any(word in p for p in studio.problems(data))


def test_good_settings_have_no_problems():
    assert studio.problems({"studio": {"risk": {"high_lines": 900}}, "teams": TEAMS}) == []


def test_fm_team_edit_refuses_a_misspelt_accept(tmp_path, monkeypatch):
    from workcard import cli

    class Ctl:
        def refresh(self):
            pass

        def transact(self, *a, **k):
            raise AssertionError("must not save")

    team = tmp_path / "team.toml"
    team.write_text("", encoding="utf-8")
    bad = tmp_path / "new.toml"
    bad.write_text('[teams.art]\nlead = "claude"\naccept = "Medium "\n', encoding="utf-8")
    monkeypatch.setattr(cli, "_ctx", lambda: (type("C", (), {"team_path": team})(), None, Ctl()))
    with pytest.raises(SystemExit, match="is not a level"):
        cli.cmd_team(type("A", (), {"sub": "edit", "file": str(bad)})())


def test_accept_high_never_covers_surprise_binaries_but_does_cover_mass_deletes():
    c = cfg()
    art = studio.teams(c)["art"]
    blob = assess(c, "art", [ch("art/mesh.fbx", binary=True)])
    assert blob["tier"] == "high" and not art.may_accept("high", blob)
    gone = assess(c, "art", [ch(f"art/old{i}.py", status="D") for i in range(6)])
    assert gone["tier"] == "high" and not gone["director_only"] and art.may_accept("high", gone)   # 2026-11-25: size, not trust

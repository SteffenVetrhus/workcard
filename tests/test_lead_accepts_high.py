"""2026-11-25: the owner cannot hand-hold every high-risk card. A team with `accept = "high"` and a second reader in
`require_reviews` lets its lead accept the size and placement reasons for high risk (outside the team's paths, over
the line limit, mass deletes). A high_risk path, checks that prove nothing and surprise binaries are always a person's."""
from pathlib import Path

from workcard import risk, studio
from workcard.config import Config
from workcard.taskspec import TaskCard

BASE = {"title": "Eng", "lanes": ["eng"], "paths": ["eng/**"], "lead": "lead"}


def cfg(accept="high", reviews=("independent",)):
    t = dict(BASE, accept=accept, require_reviews=list(reviews))
    return Config(home=Path("/tmp/x"), teams={"eng": t}, studio={"high_risk": ["contracts/**"]})


def ch(path, a=10, d=0, status="M", binary=False):
    return {"path": path, "status": status, "added": a, "deleted": d, "binary": binary}


def measured(c, changed, checks=("pytest",)):
    team = studio.teams(c)["eng"]
    return risk.assess(changed, list(checks), [], TaskCard(goal="kit pieces for the engine", acceptance=["pytest"]), team,
                       studio.studio(c).get("high_risk"), limits=studio.risk_limits(c, team))


def decide(c, changed, reviews=("lead", "independent"), failed=(), checks=("pytest",)):
    rec = {"team": "eng", "risk": measured(c, changed, checks), "verified": {"sha": "abc"},
           "reviews": [{"sha": "abc", "role": r, "verdict": "defect" if r in failed else "pass"} for r in reviews]}
    return studio.decision(c, rec, lambda k: None), rec["risk"]


OUTSIDE = [ch("other/x.py")]


def test_outside_paths_is_accepted_by_a_high_lead_when_both_reviews_passed():
    d, rk = decide(cfg(), OUTSIDE)
    assert rk["tier"] == "high" and rk["director_only"] is False and d.get("accept") is True and d["owner"] == "lead"


def test_outside_paths_waits_for_the_independent_review_and_a_failed_one_blocks():
    d, _ = decide(cfg(), OUTSIDE, reviews=("lead",))
    assert not d.get("accept") and d["owner"] == "lead" and "independent" in d["why"]
    d, _ = decide(cfg(), OUTSIDE, failed=("independent",))
    assert not d.get("accept") and d["owner"] == "director" and "defect" in d["why"]
    d, _ = decide(cfg(), OUTSIDE, reviews=("independent",))
    assert not d.get("accept") and "lead's review" in d["why"]


def test_director_only_reasons_go_to_the_director_under_high():
    c = cfg()
    cases = {"high_risk path": ([ch("eng/a.py"), ch("contracts/P.cs")], ("pytest",), "touches high-risk paths"),
             "no checks": ([ch("eng/a.py")], (), "no checks"),
             "weak checks": ([ch("eng/a.py")], ("git diff --check",), "cannot fail"),
             "surprise binary": ([ch("eng/m.fbx", binary=True)], ("pytest",), "binary")}
    for name, (changed, checks, word) in cases.items():
        d, rk = decide(c, changed, checks=checks)
        assert rk["director_only"] is True and rk["director"], name
        assert d["owner"] == "director" and not d.get("accept") and "only a person may sign this off" in d["why"] \
            and word in d["why"], (name, d)


def test_over_800_lines_is_the_leads_under_high_and_the_directors_under_medium():
    big = [ch("eng/gen.py", 900)]
    d, rk = decide(cfg("high"), big)
    assert rk["tier"] == "high" and not rk["director_only"] and d.get("accept") is True
    d, _ = decide(cfg("medium"), big)
    assert d["owner"] == "director" and "above what" in d["why"]


def test_mass_deletes_are_the_leads_under_high():
    d, rk = decide(cfg(), [ch(f"eng/o{i}.py", 0, 5, "D") for i in range(6)])
    assert rk["tier"] == "high" and not rk["director_only"] and d.get("accept") is True


def test_high_without_require_reviews_is_a_config_problem_and_acts_as_medium():
    c = cfg("high", reviews=())
    team = studio.teams(c)["eng"]
    assert team.level == "medium" and cfg().teams["eng"]["accept"] == "high"
    assert any("needs at least one entry in require_reviews" in p
               for p in studio.problems({"teams": {"eng": dict(BASE, accept="high")}}))
    assert studio.problems({"teams": {"eng": dict(BASE, accept="high", require_reviews=["independent"])}}) == []
    assert studio.problems({"teams": {"eng": dict(BASE, accept="medium")}}) == []
    d, rk = decide(c, OUTSIDE, reviews=("lead",))
    assert rk["tier"] == "high" and d["owner"] == "director" and "second reader" in d["why"]
    low, _ = decide(c, [ch("eng/a.py")], reviews=("lead",))
    assert low.get("accept") is True                                      # medium and below behave as before


def test_medium_low_and_none_are_unchanged():
    med = [ch("eng/a.py", 300)]
    assert decide(cfg("medium", ()), med, reviews=("lead",))[0].get("accept") is True
    assert decide(cfg("low", ()), med, reviews=("lead",))[0]["owner"] == "director"
    assert decide(cfg("none", ()), [ch("eng/a.py")], reviews=("lead",))[0]["owner"] == "director"
    d, _ = decide(cfg("medium", ()), OUTSIDE, reviews=("lead",))
    assert d["owner"] == "director"


def test_records_measured_before_director_only_existed_keep_their_meaning():
    team = studio.teams(cfg())["eng"]
    assert team.may_accept("high", {"tier": "high", "director": []})
    assert not team.may_accept("high", {"tier": "high", "director": ["touches high-risk paths: x"]})
    assert not team.may_accept("high", {"tier": "high"})

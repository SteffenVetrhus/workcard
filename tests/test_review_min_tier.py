"""2026-12-11: `[reviews.<role>] min_tier` leaves a required review out below a risk tier."""
from pathlib import Path

from workcard import mandate, risk, studio
from workcard.config import Config
from workcard.taskspec import TaskCard

BASE = {"title": "Eng", "lanes": ["eng"], "paths": ["eng/**"], "lead": "lead", "accept": "high",
        "require_reviews": ["independent", "visual"]}


def cfg(**roles):
    return Config(home=Path("/tmp/x"), teams={"eng": dict(BASE)}, reviews=roles)


def ch(path, a=10, binary=False):
    return {"path": path, "status": "M", "added": a, "deleted": 0, "binary": binary}


def measured(c, changed, allow_binary=()):
    team = studio.teams(c)["eng"]
    card = TaskCard(goal="kit pieces for the engine", acceptance=["pytest"], allow_binary=list(allow_binary))
    return risk.assess(changed, ["pytest"], [], card, team, [], limits=studio.risk_limits(c, team))


def rec_for(c, changed, reviews, allow_binary=()):
    return {"team": "eng", "risk": measured(c, changed, allow_binary), "verified": {"sha": "abc"},
            "reviews": [{"sha": "abc", "role": r, "verdict": "pass"} for r in reviews]}


LOW = [ch("eng/a.py")]
OUTSIDE = [ch("other/x.py")]                                   # outside the team's paths: high, the lead's under "high"


def test_a_role_is_left_out_below_its_min_tier():
    team = studio.teams(cfg(independent={"min_tier": "Medium"}))["eng"]
    assert team.reviews_for("low") == ["visual"]
    assert team.reviews_for("medium") == team.reviews_for("high") == ["independent", "visual"]
    assert team.reviews_for(None) == ["independent", "visual"]                 # an unknown tier needs every role
    assert studio.teams(cfg())["eng"].reviews_for("low") == ["independent", "visual"]   # unset: every tier


def test_a_low_risk_commit_is_accepted_without_the_skipped_review():
    c = cfg(independent={"min_tier": "medium"})
    rec = rec_for(c, LOW, ("lead", "visual"))
    assert rec["risk"]["tier"] == "low"
    assert mandate.required_roles(c, rec) == ["visual", "lead"]
    d = studio.decision(c, rec, lambda k: None)
    assert d.get("accept") is True and d["owner"] == "lead"


def test_a_high_risk_commit_still_waits_for_it():
    c = cfg(independent={"min_tier": "medium"})
    rec = rec_for(c, OUTSIDE, ("lead", "visual"))
    assert rec["risk"]["tier"] == "high" and "independent" in mandate.required_roles(c, rec)
    d = studio.decision(c, rec, lambda k: None)
    assert not d.get("accept") and "independent" in d["why"]


def test_an_ordered_role_does_not_wait_for_a_role_its_tier_skips():
    c = cfg(independent={"min_tier": "high"}, visual={"after": ["independent"], "blocks_lead": True})
    rec = rec_for(c, LOW, ())
    needed = mandate.required_roles(c, rec)
    assert needed == ["visual", "lead"]
    assert mandate.role_ready(c, "visual", {}, needed)
    assert not mandate.role_ready(c, "visual", {})                             # without `needed`: as before
    assert mandate.lead_waits_for(c, rec, "abc") == ["visual"]                 # visual still blocks the lead


def test_allowed_binaries_stay_high_when_no_review_covers_medium():
    art = [ch("eng/m.fbx", binary=True)]
    rk = measured(cfg(), art, ["eng/*.fbx"])
    assert rk["tier"] == "medium"                                             # reviewed at medium: the expected output
    rk = measured(cfg(independent={"min_tier": "high"}, visual={"min_tier": "high"}), art, ["eng/*.fbx"])
    assert rk["tier"] == "high" and rk["director_only"]                       # nothing would review them at medium
    rk = measured(cfg(independent={"min_tier": "high"}), art, ["eng/*.fbx"])
    assert rk["tier"] == "medium"                                             # visual still reviews medium work


def test_a_bad_min_tier_is_reported():
    out = studio.review_role_problems({"reviews": {"max_attempts": 3, "independent": {"min_tier": "medum"},
                                                   "lead": {"min_tier": "high"}, "visual": {"min_tier": "high"}}})
    assert len(out) == 2
    assert "[reviews.independent] min_tier = 'medum' is not a risk tier (use low, medium, high)" in out
    assert any(p.startswith("[reviews.lead] min_tier") for p in out)
    assert studio.teams(cfg(lead={"min_tier": "high"}))["eng"].reviews_for("low") == ["independent", "visual"]

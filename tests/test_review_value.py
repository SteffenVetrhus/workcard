"""2026-12-11: `work stats --reviews` counts what each review role catches per risk tier, and what it costs."""
from __future__ import annotations

from workcard.reviewvalue import lines, review_value

A, B, C = "a" * 40, "b" * 40, "c" * 40


def _rv(role, verdict, sha):
    return {"role": role, "verdict": verdict, "sha": sha, "by": f"{role}:claude"}


def _tasks():
    return [
        {"key": "acme/app#1", "reviews": [_rv("independent", "pass", A), _rv("lead", "pass", A)]},
        # the lead alone catches it on #2; the independent review passed the same commit
        {"key": "acme/app#2", "reviews": [_rv("independent", "pass", B), _rv("lead", "defect", B)]},
        # both find a defect on #3's first commit; a later review of the same role replaces its earlier verdict
        {"key": "acme/app#3", "reviews": [_rv("independent", "pass", C), _rv("independent", "defect", C),
                                           _rv("lead", "defect", C), _rv("lead", "review-again", C)],
         "verified": {"sha": C}, "risk": {"tier": "medium"}},
        # an ordered lead never runs after the independent defect: nothing to compare with
        {"key": "acme/app#4", "reviews": [_rv("independent", "defect", A)]},
    ]


def _results():
    return [{"key": "acme/app#1", "tested_sha": A, "risk": {"tier": "low"}},
            {"key": "acme/app#2", "tested_sha": B, "risk": {"tier": "low"}},
            {"key": "acme/app#4", "tested_sha": A, "risk": {"tier": "high"}}]


def test_defects_are_split_by_whether_another_role_found_them():
    t = review_value(_tasks(), _results(), [])
    assert t[("lead", "low")] == {**t[("lead", "low")], "commits": 2, "defects": 1, "only": 1, "shared": 0, "alone": 0}
    assert t[("independent", "low")]["commits"] == 2 and t[("independent", "low")]["defects"] == 0
    # the task's own risk gives #3's tier; its review-again is not a verdict, so the lead's defect stands
    assert t[("independent", "medium")]["shared"] == 1 and t[("lead", "medium")]["shared"] == 1
    assert t[("independent", "high")]["alone"] == 1


def test_review_sessions_add_their_cost_to_their_role_and_tier():
    sessions = [
        {"key": "acme/app#1", "role": "review-independent", "sha": A, "cost_usd": 0.5, "usage": {"tokens": 1000}},
        {"key": "acme/app#2", "role": "review-independent", "sha": B, "cost_usd": 0.25, "usage": {"tokens": 500}},
        {"key": "acme/app#2", "role": "lead-review", "sha": B, "usage": {"usd": 0.4, "tokens": 800}},
        {"key": "acme/app#2", "role": "lead-triage", "sha": B, "cost_usd": 9.0},             # not a review
        {"key": "acme/app#1", "role": "review-independent", "cost_usd": 9.0},               # no commit recorded
    ]
    t = review_value(_tasks(), _results(), sessions)
    assert (t[("independent", "low")]["sessions"], t[("independent", "low")]["usd"], t[("independent", "low")]["tokens"]) \
        == (2, 0.75, 1500)
    assert t[("lead", "low")]["usd"] == 0.4 and t[("lead", "low")]["sessions"] == 1


def test_the_report_names_the_role_that_found_nothing_the_others_missed():
    out = "\n".join(lines(review_value(_tasks(), _results(), [])))
    quiet = out.split("found no defect that another review missed:")[1]
    assert "independent on low-risk work (2 commits" in quiet
    assert "lead on low" not in quiet                         # it caught #2 alone
    assert "independent on high" not in quiet                 # an `alone` defect cannot be judged either way
    assert out.splitlines()[4].split()[0] == "lead"           # the lead's rows come first
    assert lines({}) == ["no reviews recorded"]

"""The first proof from the milestone-mandate request, on two real workers with real git (slow: run with --slow)."""
import pytest

from workcard.demo_milestone import INTEGRATOR, MILESTONE, PACKAGE, SCREEN_A, SCREEN_B, run_milestone_demo


@pytest.mark.slow
def test_one_approval_two_laptops_a_failed_check_a_stale_build_and_a_playable_build_to_review():
    e = run_milestone_demo(say=lambda m: None)

    # one approval released the whole slice
    assert sorted(e["released"]) == [SCREEN_A, SCREEN_B, INTEGRATOR, PACKAGE]

    # two workers produced independent changes
    assert e["screens_verified"] == ["verified", "verified"]
    assert set(e["hosts"].values()) == {"laptop-1", "laptop-2"} and e["hosts"][SCREEN_A] != e["hosts"][SCREEN_B]

    # the integrator started by itself from the exact commits of both
    assert e["pinned_exactly"] and set(e["integrator_inputs"]) == {SCREEN_A, SCREEN_B}

    # a failed check was kept, corrected and the checks re-run
    assert len(e["failures"]) == 1 and e["failures"][0]["generation"] == 1
    assert "Mail steals focus" in e["failures"][0]["failing"][0]["tail"]
    assert e["retried_by"] == f"mandate:{MILESTONE}" and e["integrator_generations"] >= 2

    # the first build was handed over with its artifact, commit, launch steps and click-through
    first = e["first_handoff"]
    assert first["artifacts"] and first["artifacts"][0].endswith("northwind-demo-build.txt")
    assert first["launch"] and first["walkthrough"][0] == "Sign in"
    assert any("failed attempt" in g for g in first["known_gaps"])               # the original failure is not hidden
    assert "Playable build ready" in e["alert"] and first["sha"] in e["alert"]

    # changing an upstream revision made the old build and its evidence stale
    assert e["stale"]["upstream"] == [SCREEN_A] and e["stale"]["playable"] is False
    assert e["stale"]["handoff_current"] is False and e["stale"]["integrator_checks_gate"] == "stale"
    assert e["stale"]["integrator_next"].startswith("Stale")

    # it was rebuilt on the new revision, and that build is the current one
    second = e["second_handoff"]
    assert second["sha"] != first["sha"] and second["at"] > first["at"]
    assert e["rebuilt_on"] != e["integrator_inputs"][SCREEN_A] and e["handoff_current"]

    # the first thing left to review is the playable build: no stray cards, blockers or limits
    assert e["needs_you"] == {"build": [{"milestone": MILESTONE, "sha": second["sha"]}], "review_count": 0,
                              "blocked": 0, "mandate_limits": 0}
    assert e["owner_of_head"] == "you (playthrough)"

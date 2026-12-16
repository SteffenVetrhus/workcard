"""One issue's text cannot stop a worker.

2026-12-13 (security review): anyone who can open an issue writes a card block. One nested a few thousand levels deep
raised RecursionError, which is no CardError, so every worker's tick ended at it and nothing was claimed or merged.
"""
import pytest

from workcard import forecast
from workcard.queue import Issue
from workcard.taskspec import MARKER, CardError, TaskCard, parse_card, render_body


def nested(depth: int) -> str:
    return f"{MARKER}\n```yaml\ngoal: " + "[" * depth + "]" * depth + "\n```\n"


@pytest.mark.parametrize("raw", ["[" * 5000 + "]" * 5000, "{a: " * 5000 + "1" + "}" * 5000])
def test_a_deeply_nested_card_is_an_invalid_card(raw):
    with pytest.raises(CardError) as e:
        parse_card(f"{MARKER}\n```yaml\ngoal: {raw}\n```\n")
    assert "nested too deeply" in str(e.value)


def test_one_hostile_issue_does_not_stop_the_ordering_of_the_others():
    good = render_body(TaskCard(goal="write area/out.txt", acceptance=["test -f area/out.txt"]))
    issues = [Issue("acme/app", 1, "good", good, ["fm:ready"]), Issue("acme/app", 2, "hostile", nested(5000))]
    assert [i.number for i in forecast.order([issues[0]], issues)] == [1]
    assert forecast.cards_for(issues)["acme/app#2"] is None

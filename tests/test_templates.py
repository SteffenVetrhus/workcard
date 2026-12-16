from pathlib import Path

from workcard.protocol import PROTOCOL
from workcard.taskspec import parse_card

T = Path(__file__).parents[1] / "workcard" / "templates"


def test_agents_md_matches_protocol():
    assert (T / "AGENTS.md").read_text(encoding="utf-8").startswith(PROTOCOL)


def test_issue_template_card_is_valid():
    card = parse_card((T / "github" / "task.md").read_text(encoding="utf-8"))
    assert card.claimable and card.acceptance

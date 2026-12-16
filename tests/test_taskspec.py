import pytest

from workcard.taskspec import CardError, TaskCard, body_notes, parse_card, parse_tokens, render_body


def test_roundtrip_and_notes():
    card = TaskCard(goal="Add login rate limiting", acceptance=["pytest tests/test_rl.py"],
                    scope={"paths": ["src/auth/**"]}, budget={"tokens": "300k"})
    body = render_body(card, "Context: see incident 42")
    back = parse_card(body)
    assert back.budget.tokens == 300_000
    assert back.scope.paths == ["src/auth/**"]
    assert back.acceptance[0].cmd == "pytest tests/test_rl.py"
    assert body_notes(body) == "Context: see incident 42"


def test_agent_task_needs_acceptance():
    with pytest.raises(CardError, match="acceptance"):
        parse_card("<!-- fm:task -->\n```yaml\ngoal: do a useful thing\n```")


def test_epic_without_acceptance_is_valid_but_not_claimable():
    card = parse_card("```yaml\ngoal: rebuild the whole renderer\nsize: epic\n```")
    assert not card.claimable


def test_job_requires_runner():
    with pytest.raises(CardError, match="job"):
        parse_card("```yaml\ntype: job\ngoal: render the trailer shot\n```")


def test_vague_goal_rejected():
    with pytest.raises(CardError, match="goal"):
        parse_card("```yaml\ngoal: fix\nacceptance: [x]\n```")


@pytest.mark.parametrize("v,n", [("400k", 400_000), ("1.5M", 1_500_000), (1200, 1200)])
def test_parse_tokens(v, n):
    assert parse_tokens(v) == n


def test_jobs_must_name_one_exact_command_and_checks_no_placeholders():
    import pytest
    from workcard.taskspec import Acceptance, TaskCard
    ok = TaskCard(type="job", goal="bake the marsh lightmaps", job={"runner": "shell", "args": {"cmd": "make bake"}})
    assert ok.job.args["cmd"] == "make bake"
    # what a lead actually planned (the-game #205 and #207): invented args, no command
    for args in ({"script": "tools/run-player.ps1", "build": "tools/build.ps1", "serial": True},
                 {"commands": ["build.ps1 verify"], "cwd": "server for dotnet test"}, {"cmd": "  "}):
        with pytest.raises(ValueError):
            TaskCard(type="job", goal="build and launch the player", job={"runner": "shell", "args": args})
    with pytest.raises(ValueError, match="needs file"):
        TaskCard(type="job", goal="render the marsh turntable", job={"runner": "blender", "args": {}})
    with pytest.raises(ValueError, match="method"):
        TaskCard(type="job", goal="build the windows player", job={"runner": "unity", "args": {"mode": "build"}})
    TaskCard(type="job", goal="run a plugin runner job", job={"runner": "houdini", "args": {"anything": 1}})
    for bad in ("Test-Path unity/Logs/EmberfallPackaged/<sha>/run-manifest.txt",
                "dotnet test --filter <progression|journal|safe-position>"):
        with pytest.raises(ValueError, match="placeholder"):
            Acceptance(cmd=bad)
    Acceptance(cmd="dotnet test 2>&1 > log.txt")                  # redirections are not placeholders


# -- 2026-12-13: where the card block ends, and which globs match -----------------------------------------------------
@pytest.mark.parametrize("done_when", ["see\n```\ncode\n```\nend of it", "```\nstarts with one", "one ``` in a line"])
def test_three_backticks_in_a_card_value_do_not_end_the_card(done_when):
    """A reviewer's note with a code sample went into a correction's `done_when` and cut the card off at the first
    ``` : the correction was filed, approved and never parsed. A check ending in ``` dropped `scope` the same way."""
    card = TaskCard(goal="write docs/a.md", acceptance=["test -f a", "pytest tests/b.py ```"],
                    scope={"paths": ["docs/**"], "forbid": ["docs/private/**"]}, done_when=done_when, fixes=7)
    body = render_body(card, "Notes.\n\n```\nlog output\n```\nmore")
    back = parse_card(body)
    assert back == card and back.scope.paths == ["docs/**"] and back.fixes == 7
    assert body_notes(body) == "Notes.\n\n```\nlog output\n```\nmore"


def test_an_indented_card_block_ends_at_its_own_indentation():
    body = "- a list item\n\n   ```yaml\n   goal: write docs/a.md\n   acceptance: [\"true\"]\n   ```\n   after it\n"
    assert parse_card(body).goal == "write docs/a.md" and body_notes(body) == "after it"


@pytest.mark.parametrize("path, pattern, matches", [
    ("Migrations/001.sql", "**/Migrations/**", True),          # `**/` is also no folder at all
    ("db/Migrations/001.sql", "**/Migrations/**", True),
    ("Other/001.sql", "**/Migrations/**", False),
    ("logo.png", "**/*.png", True),
    ("a/b", "a/**/b", True), ("a/x/y/b", "a/**/b", True), ("ab", "a/**/b", False),
    ("src/a.py", "docs/**", False), ("docs/a.md", "docs/**", True), ("docs", "docs/**", True),
])
def test_a_double_star_folder_also_matches_no_folder(path, pattern, matches):
    from workcard.util import match_any
    assert match_any(path, [pattern]) is matches


def test_a_high_risk_glob_covers_the_folder_at_the_top_of_the_repository():
    """2026-12-13: `high_risk = ["**/Migrations/**"]` did not cover `Migrations/001.sql`, so a lead could add it."""
    from workcard import amend
    from workcard.studio import Team
    team = Team(id="engine", title="Engine", paths=["**"], high_risk=["**/Migrations/**"])
    card = TaskCard(goal="write the importer", acceptance=["true"], scope={"paths": ["src/**"]})
    assert "high_risk" in amend.scope_problem("Migrations/001.sql", card, team, [])
    assert amend.scope_problem("tools/import.cs", card, team, []) == ""

"""2026-11-27 (issue 72): two ergonomics.

1. Adding `requires.host` to an approved card voided its approval ("the card changed since approval"), although a
   pin changes where a card runs, not what it does. `work pin KEY --host NAME` (and `--clear`) keeps the pin in the
   card's task record in the control repo, outside the approved text; the worker's matching reads it in place of
   `requires.host`, `work why` shows it, and under the people rules it is a RELEASE.
2. `work team edit` only opens an editor, so scripts pointed EDITOR at a wrapper. `work team set SECTION.KEY VALUE` and
   `work team get SECTION.KEY` change or read one key with the same validation, people rule and confirmed save, keeping
   the hand-written comments and layout of team.toml; anything that cannot be placed safely is refused.
"""
import argparse
import tomllib

import pytest

from workcard import approval, cli, people, pins, presets, why
from tests.test_gap_fixes import add, world  # noqa: F401  (fixture)

REPO = "acme/app"


def approved_ready(world, **card):
    cfg, q, ctl, w = world
    n = add(q, "quest giver", state_="ready", acceptance=["true"], scope={"paths": ["quests/**"]}, **card)
    approval.record(ctl, [q.get(REPO, n)], "sam")
    return q.get(REPO, n)


@pytest.fixture
def claims(world, monkeypatch):
    cfg, q, ctl, w = world
    calls = []
    monkeypatch.setattr(ctl, "claim", lambda key, *a, **k: calls.append(key) or None)
    w._why_now = {}
    return calls


@pytest.fixture
def cli_world(world, monkeypatch):
    cfg, q, ctl, w = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    return world


# -- 1. work pin ---------------------------------------------------------------------------------------------------
def test_a_pin_keeps_the_approval_and_the_text(cli_world, capsys):
    cfg, q, ctl, w = cli_world
    issue = approved_ready(cli_world)
    cli.cmd_pin(argparse.Namespace(key=issue.key, host=["win-box"], clear=False))
    assert "pinned to win-box" in capsys.readouterr().out
    now = q.get(REPO, issue.number)
    assert now.body == issue.body and approval.is_approved(ctl, now)
    assert approval.not_approved_note(ctl, q, issue.key) == ""
    rec = ctl.task(issue.key)
    assert rec["pin"]["host"] == ["win-box"] and rec["pin"]["by"] and "pinned to win-box" in rec["history"][-1]["event"]


def test_the_worker_matches_on_the_pin(world, claims):
    cfg, q, ctl, w = world
    issue = approved_ready(world)
    pins.set_pin(ctl, issue.key, ["other-box"], "sam")
    assert not w._try_start(q.get(REPO, issue.number), ({}, {}))
    assert claims == [] and "Pinned to other-box" in w._why_now[issue.key]
    pins.set_pin(ctl, issue.key, ["LAP*"], "sam")                       # a glob, any case, like requires.host
    w._try_start(q.get(REPO, issue.number), ({}, {}))
    assert claims == [issue.key]


def test_the_pin_replaces_the_cards_own_requires_host_and_clear_restores_it(world, claims):
    cfg, q, ctl, w = world
    issue = approved_ready(world, requires={"host": ["other-box"]})
    assert not w._try_start(q.get(REPO, issue.number), ({}, {})) and claims == []
    pins.set_pin(ctl, issue.key, ["lap1"], "sam")
    w._try_start(q.get(REPO, issue.number), ({}, {}))
    assert claims == [issue.key]
    out = pins.set_pin(ctl, issue.key, [], "sam")
    assert out == {"before": ["lap1"], "after": []} and "pin" not in ctl.task(issue.key)
    claims.clear()
    assert not w._try_start(q.get(REPO, issue.number), ({}, {})) and claims == []


def test_fm_pin_clear_and_its_usage(cli_world, capsys):
    cfg, q, ctl, w = cli_world
    issue = approved_ready(cli_world)
    for bad in (dict(host=[], clear=False), dict(host=["a"], clear=True), dict(host=["bad host!"], clear=False)):
        with pytest.raises(SystemExit):
            cli.cmd_pin(argparse.Namespace(key=issue.key, **bad))
    cli.cmd_pin(argparse.Namespace(key=issue.key, host=["a", "b"], clear=False))
    cli.cmd_pin(argparse.Namespace(key=issue.key, host=["a", "b"], clear=False))
    assert "nothing changed" in capsys.readouterr().out
    cli.cmd_pin(argparse.Namespace(key=issue.key, host=[], clear=True))
    assert "unpinned (was a, b)" in capsys.readouterr().out and "pin" not in ctl.task(issue.key)


def test_fm_why_shows_the_pin(world):
    cfg, q, ctl, w = world
    issue = approved_ready(world, requires={"host": ["old-box"]})
    pins.set_pin(ctl, issue.key, ["win-box"], "sam")
    text = "\n".join(why.explain(cfg, q, ctl, issue.key))
    assert "pinned to win-box by sam" in text and "not part of the approved text" in text
    assert "overrides the card's requires.host old-box" in text
    pins.set_pin(ctl, issue.key, [], "sam")
    assert "pinned to" not in "\n".join(why.explain(cfg, q, ctl, issue.key))


def test_pinning_follows_the_release_rule(cli_world, monkeypatch):
    cfg, q, ctl, w = cli_world
    cfg.teams = {"engine": {"title": "Engine", "paths": ["quests/**"], "owners": ["dave"]}}
    cfg.studio = {"director": "alice", "coordinators": ["carol"]}
    issue = approved_ready(cli_world, team="engine")
    monkeypatch.setenv(people.ENV, "mallory")
    with pytest.raises(SystemExit, match="refused"):
        cli.cmd_pin(argparse.Namespace(key=issue.key, host=["win-box"], clear=False))
    assert "pin" not in ctl.task(issue.key)
    for who in ("carol", "dave", "alice"):                                   # coordinator, team owner, director
        monkeypatch.setenv(people.ENV, who)
        cli.cmd_pin(argparse.Namespace(key=issue.key, host=[f"{who}-box"], clear=False))
        assert ctl.task(issue.key)["pin"]["host"] == [f"{who}-box"]


def test_the_parser_has_fm_pin():
    a = cli.build_parser().parse_args(["pin", "acme/app#3", "--host", "a", "--host", "b"])
    assert a.fn is cli.cmd_pin and a.host == ["a", "b"] and not a.clear


# -- 2. work team set / get ------------------------------------------------------------------------------------------
TEAM = """\
# Northwind team settings: hand-commented, keep the comments
reviewers = ["sam"]

[studio]
name = "Northwind"          # shown on the dashboard
lead_amends = 1             # one amendment per card
high_risk = [
  "contracts/**",           # the wire format
]

# -- teams ----------------------------------------------------------
[teams.engine]
title = "Engine"
paths = ["server/**"]
accept = "low"   # the lead accepts low-risk work

[cards]
forbid_acceptance = ["dotnet test server"]
"""


def test_set_replaces_a_value_and_keeps_its_comment_and_every_other_line():
    out = presets.set_value(TEAM, "teams.engine.accept", '"medium"')
    assert 'accept = "medium"   # the lead accepts low-risk work' in out
    assert [l for l in out.splitlines() if "accept =" not in l] == [l for l in TEAM.splitlines() if "accept =" not in l]
    assert tomllib.loads(out)["teams"]["engine"]["accept"] == "medium"


@pytest.mark.parametrize("text,want", [("2", 2), ("true", True), ('["a", "b"]', ["a", "b"]), ("'lit'", "lit"),
                                       ("{ minutes = 5 }", {"minutes": 5})])
def test_value_is_parsed_as_toml(text, want):
    out = presets.set_value(TEAM, "studio.lead_amends", text)
    assert tomllib.loads(out)["studio"]["lead_amends"] == want
    assert f"lead_amends = {text}             # one amendment per card" in out


def test_a_new_key_goes_under_its_section_and_a_new_section_at_the_end():
    out = presets.set_value(TEAM, "cards.max_correction_depth", "3")
    lines = out.splitlines()
    assert lines[lines.index('forbid_acceptance = ["dotnet test server"]') + 1] == "max_correction_depth = 3"
    out = presets.set_value(TEAM, "studio.lead_retries", "2")              # after the multi-line array, not inside it
    assert tomllib.loads(out)["studio"]["lead_retries"] == 2 and tomllib.loads(out)["studio"]["high_risk"] == ["contracts/**"]
    assert "# -- teams" in out and out.index("lead_retries") < out.index("# -- teams")
    out = presets.set_value(TEAM, "merge.on_red", '"fix_first"')
    assert out.endswith('[merge]\non_red = "fix_first"\n') and tomllib.loads(out)["merge"] == {"on_red": "fix_first"}
    out = presets.set_value(TEAM, "teams.quests.title", '"Quests"')
    assert tomllib.loads(out)["teams"]["quests"] == {"title": "Quests"}


@pytest.mark.parametrize("path,value,why", [
    ("studio", "1", "studio is a table"),                                  # 2026-11-28: one name is a top-level key
    ('studio."odd key"', "1", "SECTION.KEY"),
    ("", "1", "SECTION.KEY"),
    ("studio.lead_amends", "propose", "needs its quotes"),
    ("studio.lead_amends", "1 2", "not a TOML value"),
    ("studio.high_risk", '["x"]', "comments inside"),                      # a commented multi-line array
    ("reviewers.x", "1", "without its own"),                               # reviewers is not a table
])
def test_what_cannot_be_placed_safely_is_refused(path, value, why):
    with pytest.raises(ValueError, match=why):
        presets.set_value(TEAM, path, value)


# 2026-11-28: `work team set prefer '["codex", "claude"]'` was refused as "not SECTION.KEY"
def test_set_takes_a_top_level_key_and_writes_a_new_one_above_the_first_table():
    out = presets.set_value(TEAM, "prefer", '["codex", "claude"]')
    lines = out.splitlines()
    assert lines[lines.index('reviewers = ["sam"]') + 1] == 'prefer = ["codex", "claude"]'     # not inside a table
    assert tomllib.loads(out) == {**tomllib.loads(TEAM), "prefer": ["codex", "claude"]}
    assert [l for l in lines if not l.startswith("prefer")] == TEAM.splitlines()
    out = presets.set_value(TEAM, "reviewers", '["sam", "alice"]')                             # an existing one, in place
    assert out == TEAM.replace('reviewers = ["sam"]', 'reviewers = ["sam", "alice"]')
    for key, text, want in (("fallback_to_subscription", "false", False), ("heartbeat_seconds", "90", 90),
                            ("backstop_factor", "2.5", 2.5), ("lanes", '["Upkeep"]', ["Upkeep"])):
        assert tomllib.loads(presets.set_value(TEAM, key, text))[key] == want


def test_a_top_level_key_in_a_file_without_one_goes_above_the_first_header_and_its_comment():
    text = "# team settings\n\n# who leads\n[studio]\nname = \"Studio\"\n"
    out = presets.set_value(text, "prefer", '["codex"]')
    assert out == "# team settings\n\nprefer = [\"codex\"]\n\n# who leads\n[studio]\nname = \"Studio\"\n"
    assert presets.set_value("", "prefer", '["codex"]') == 'prefer = ["codex"]\n'
    assert presets.set_value("[[repos]]\nname = \"acme/app\"\n", "prefer", '["codex"]').startswith('prefer = ["codex"]\n\n[[repos]]')
    assert presets.set_value('reviewers = ["alice"]\n', "prefer", '["codex"]') == 'reviewers = ["alice"]\nprefer = ["codex"]\n'


@pytest.mark.parametrize("key", ["studio", "teams", "cards", "repos", "merge"])
def test_a_top_level_name_that_is_a_table_is_refused(key):
    text = TEAM + '\n[[repos]]\nname = "acme/app"\n\n[merge.path_checks]\n"server/**" = "dotnet test"\n'
    with pytest.raises(ValueError, match=f"{key} is a table in team.toml"):
        presets.set_value(text, key, "1")


def test_a_table_written_inline_is_refused():
    text = 'teams = { engine = { title = "Engine" } }\n'
    with pytest.raises(ValueError, match="without its own"):
        presets.set_value(text, "teams.engine.accept", '"low"')


def test_get_reads_a_value():
    data = tomllib.loads(TEAM)
    assert presets.render_value(presets.get_value(data, "teams.engine.paths")) == '["server/**"]'
    assert presets.render_value(presets.get_value(data, "studio.lead_amends")) == "1"
    with pytest.raises(KeyError):
        presets.get_value(data, "studio.nope")
    assert presets.render_value(presets.get_value(data, "reviewers")) == '["sam"]'             # a top-level key
    with pytest.raises(KeyError):
        presets.get_value(data, "prefer")


@pytest.fixture
def team_file(cli_world):
    cfg, q, ctl, w = cli_world
    cfg.team_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.team_path.write_text(TEAM, encoding="utf-8")
    return cli_world


def test_fm_team_set_validates_saves_and_confirms(team_file, capsys):
    cfg, q, ctl, w = team_file
    cli.cmd_team_set(argparse.Namespace(key="cards.max_correction_depth", value="3"))
    assert "saved and confirmed on the control repo" in capsys.readouterr().out
    text = cfg.team_path.read_text(encoding="utf-8")
    assert "# Northwind team settings: hand-commented" in text and tomllib.loads(text)["cards"]["max_correction_depth"] == 3
    with pytest.raises(SystemExit, match="max_correction_depth must be a whole number"):    # studio.problems
        cli.cmd_team_set(argparse.Namespace(key="cards.max_correction_depth", value="-1"))
    with pytest.raises(SystemExit, match="unknown key"):
        cli.cmd_team_set(argparse.Namespace(key="cards.max_corection_depth", value="1"))
    assert cfg.team_path.read_text(encoding="utf-8") == text                # nothing saved
    cli.cmd_team_set(argparse.Namespace(key="cards.max_correction_depth", value="3"))
    assert "nothing to save" in capsys.readouterr().out
    cli.cmd_team_get(argparse.Namespace(key="cards.max_correction_depth"))
    assert capsys.readouterr().out.strip() == "3"
    with pytest.raises(SystemExit, match="not set"):
        cli.cmd_team_get(argparse.Namespace(key="cards.overlap_warn"))


def test_fm_team_set_and_get_take_a_top_level_key(team_file, capsys):
    cfg, q, ctl, w = team_file
    with pytest.raises(SystemExit, match="prefer is not set"):
        cli.cmd_team_get(argparse.Namespace(key="prefer"))
    cli.cmd_team_set(argparse.Namespace(key="prefer", value='["codex", "claude"]'))
    assert 'prefer = ["codex", "claude"] saved and confirmed on the control repo' in capsys.readouterr().out
    text = cfg.team_path.read_text(encoding="utf-8")
    assert tomllib.loads(text) == {**tomllib.loads(TEAM), "prefer": ["codex", "claude"]}
    assert text.index("prefer =") < text.index("[studio]")
    cli.cmd_team_get(argparse.Namespace(key="prefer"))
    assert capsys.readouterr().out.strip() == '["codex", "claude"]'
    cli.cmd_team_set(argparse.Namespace(key="prefer", value='["codex", "claude"]'))
    assert "prefer is already" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="lanes = 'Upkeep' must be a list"):                     # studio.problems
        cli.cmd_team_set(argparse.Namespace(key="lanes", value='"Upkeep"'))
    cli.cmd_team_set(argparse.Namespace(key="heartbeat_seconds", value="90"))                    # read at start
    assert "except heartbeat_seconds: those are read at start" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="not saved: studio is a table in team.toml"):
        cli.cmd_team_set(argparse.Namespace(key="studio", value="1"))
    with pytest.raises(SystemExit, match="host cannot be set in team.toml"):                     # a machine's key
        cli.cmd_team_set(argparse.Namespace(key="host", value='"WIN-1"'))


def test_fm_team_set_is_the_directors(team_file, monkeypatch):
    cfg, q, ctl, w = team_file
    cfg.teams = {"engine": {"title": "Engine", "paths": ["server/**"], "owners": ["dave"]}}
    cfg.studio = {"director": "alice"}
    monkeypatch.setenv(people.ENV, "dave")
    with pytest.raises(SystemExit, match="refused"):
        cli.cmd_team_set(argparse.Namespace(key="studio.lead_amends", value="2"))
    monkeypatch.setenv(people.ENV, "alice")
    cli.cmd_team_set(argparse.Namespace(key="studio.lead_amends", value="2"))
    assert tomllib.loads(cfg.team_path.read_text(encoding="utf-8"))["studio"]["lead_amends"] == 2
    monkeypatch.setenv(people.ENV, "dave")
    with pytest.raises(SystemExit, match="refused"):                                 # a top-level key is a setting too
        cli.cmd_team_set(argparse.Namespace(key="prefer", value='["codex"]'))


def test_the_parser_has_team_set_and_get():
    a = cli.build_parser().parse_args(["team", "set", "studio.mode", '"propose"'])
    assert a.fn is cli.cmd_team_set and a.key == "studio.mode" and a.value == '"propose"'
    assert cli.build_parser().parse_args(["team", "get", "studio.mode"]).fn is cli.cmd_team_get
    a = cli.build_parser().parse_args(["team", "set", "prefer", '["codex", "claude"]'])
    assert a.fn is cli.cmd_team_set and a.key == "prefer" and a.value == '["codex", "claude"]'


def test_team_set_and_get_end_in_one_line_when_team_toml_does_not_parse(team_file, capsys):
    """2026-11-28: both ended in a TOMLDecodeError traceback."""
    cfg, q, ctl, w = team_file
    broken = 'reviewers = ["sam"\n[studio]\nlead_amends = 1\n'
    cfg.team_path.write_text(broken, encoding="utf-8")
    for call in (lambda: cli.cmd_team_set(argparse.Namespace(key="studio.lead_amends", value="2")),
                 lambda: cli.cmd_team_get(argparse.Namespace(key="studio.lead_amends"))):
        with pytest.raises(SystemExit) as e:
            call()
        msg = str(e.value)
        assert e.value.code == msg and "\n" not in msg                              # one line, exit status 1
        assert str(cfg.team_path) in msg and "not valid TOML" in msg and "line" in msg and "work team edit" in msg
    assert cfg.team_path.read_text(encoding="utf-8") == broken

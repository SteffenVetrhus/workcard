"""2026-11-27: people and presets.

Workcard was set up for one owner whose agent leads accept work on their own ("game studio"). The owner wants a second
way of running it, for a team of people: a coordinator (the Scrum Master level) who keeps the board moving, and team
owners who accept their own team's work by hand. Decision: a PRESET over the same settings and the same code, never a
second mode. Three things were missing and both setups use them: named people per team (`owners`), a coordinator level
(`[studio] coordinators`), and notices addressed to a person (`[notify] discord_users`).

These tests prove: with no people configured nothing changes (the live board runs that way); with people, who may
accept, release and change settings; that the studio's reasons and notices name the right people; that the two presets
parse, pass validation and lay over existing settings without touching ids, paths or owners; and that malformed people
settings are refused.
"""
import argparse
import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from workcard import actions, cli, notify, people, presets, state, studio
from workcard.config import Config, RepoCfg
from workcard.notify import Notifier
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from tests.test_studio_assets import LocalControl

REPO = "o/game"
ENGINE, QUESTS, LOOSE = f"{REPO}#1", f"{REPO}#2", f"{REPO}#3"
DAVE_ID = "111111111111111111"

TEAMS_WITH_PEOPLE = {
    "engine": {"title": "Engine", "paths": ["server/**"], "lead": "claude", "accept": "none", "owners": ["dave"]},
    "quests": {"title": "Quests", "paths": ["quests/**"], "lead": "claude", "accept": "none", "owners": ["erin"]},
}
STUDIO_WITH_PEOPLE = {"name": "Kanban", "director": "alice", "coordinators": ["carol"]}


def make(tmp_path, monkeypatch, teams, studio_cfg, reviewers=(), **kw):
    cfg = Config(home=tmp_path / "home", host="lap1", repos=[RepoCfg(REPO)], queue_backend="file",
                 queue_path=str(tmp_path / "q"), reviewers=list(reviewers), teams=teams, studio=studio_cfg, **kw)
    for d in ("claims", "locks", "tasks", "runs"):
        (cfg.control_dir / d).mkdir(parents=True)
    monkeypatch.setattr("workcard.accept.tag_accepted", lambda *a, **k: None)
    q, ctl = FileQueue(cfg.queue_path), LocalControl(cfg)
    mk = lambda title, team, path, label: q.create(REPO, title, render_body(TaskCard(
        goal=f"build {title}", acceptance=["x"], scope={"paths": [path]}, team=team)), [label])
    mk("engine card", "engine", "server/a.cs", "fm:verified")       # 1
    mk("quests card", "quests", "quests/a.json", "fm:verified")     # 2
    mk("no team card", None, "misc/a.txt", "fm:verified")           # 3
    for key in (ENGINE, QUESTS, LOOSE):
        assert ctl.claim(key, "r1", "claude") == 1
        ctl.submit(key, "r1", 1, None, "verified", {"verified": {"sha": "a" * 40, "branch": state.branch(key, 1)}})
    monkeypatch.setattr(cli, "_ctx", lambda interactive=True: (cfg, q, ctl))
    return cfg, q, ctl


@pytest.fixture
def team_of_people(tmp_path, monkeypatch):
    return make(tmp_path, monkeypatch, json.loads(json.dumps(TEAMS_WITH_PEOPLE)), dict(STUDIO_WITH_PEOPLE))


def as_user(monkeypatch, login):
    monkeypatch.setenv("FOREMAN_USER", login)


def block(ctl, key):
    ctl.set_task_state(key, "blocked")


# -- no people: exactly as before -------------------------------------------------------------------------------------
def test_without_people_every_command_behaves_as_before(tmp_path, monkeypatch):
    teams = {tid: {k: v for k, v in t.items() if k != "owners"} for tid, t in TEAMS_WITH_PEOPLE.items()}
    cfg, q, ctl = make(tmp_path, monkeypatch, teams, {"name": "Solo", "director": "alice"}, reviewers=["zed"])
    as_user(monkeypatch, "zed")                       # named nowhere but reviewers: today anyone at a machine
    assert not people.configured(cfg)
    for action in (people.ACCEPT, people.RELEASE, people.SETTINGS):
        assert people.refusal(cfg, action, None, "zed") is None
    assert actions.accept(cfg, q, ctl, ENGINE, "a" * 40)[0] is True             # a listed reviewer accepts any team
    block(ctl, QUESTS)
    assert actions.retry(cfg, q, ctl, QUESTS)[0] is True
    assert actions.cancel(cfg, q, ctl, LOOSE)[0] is True
    cli._guard_settings(cfg)                          # no exit
    d = studio.decision(cfg, ctl.task(f"{REPO}#1") | {"team": "engine", "risk": {"tier": "low"}}, ctl.task)
    assert d["owner"] == "director" and "owners" not in d["why"] and d["waits_for"] == ["alice"]


# -- accept -------------------------------------------------------------------------------------------------------
def test_an_owner_accepts_their_own_teams_card_and_is_refused_on_another(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    as_user(monkeypatch, "dave")
    ok, msg = actions.accept(cfg, q, ctl, QUESTS, "a" * 40)
    assert not ok and msg.startswith("refused:") and "erin" in msg and "Quests" in msg and "you are dave" in msg
    assert ctl.task(QUESTS)["state"] == "verified"
    ok, msg = actions.accept(cfg, q, ctl, ENGINE, "a" * 40)
    assert ok, msg
    assert ctl.task(ENGINE)["state"] == "accepted" and ctl.task(ENGINE)["accepted"]["by"] == "dave"


def test_a_coordinator_releases_any_card_and_is_refused_on_accept(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    as_user(monkeypatch, "carol")
    ok, msg = actions.accept(cfg, q, ctl, ENGINE, "a" * 40)
    assert not ok and "refused" in msg and "dave" in msg and "alice" in msg and "coordinator" not in msg
    block(ctl, QUESTS)
    assert actions.retry(cfg, q, ctl, QUESTS)[0] is True
    assert actions.cancel(cfg, q, ctl, ENGINE)[0] is True
    assert actions.cancel(cfg, q, ctl, LOOSE)[0] is True                # a card with no team: director or coordinator


def test_a_card_with_no_team_is_accepted_only_by_the_director(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    as_user(monkeypatch, "dave")
    ok, msg = actions.cancel(cfg, q, ctl, LOOSE)
    assert not ok and "belongs to no team" in msg
    as_user(monkeypatch, "alice")
    assert actions.accept(cfg, q, ctl, LOOSE, "a" * 40)[0] is True


def test_a_refusal_at_the_command_line_says_who_may_and_exits_non_zero(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    as_user(monkeypatch, "erin")
    block(ctl, ENGINE)
    with pytest.raises(SystemExit) as e:
        cli.cmd_lifecycle(argparse.Namespace(cmd="retry", key=ENGINE))
    assert "refused" in str(e.value.code) and "dave" in str(e.value.code)
    assert ctl.task(ENGINE)["state"] == "blocked"
    monkeypatch.delenv("FOREMAN_USER")                # nobody known at this machine: refused, with how to fix it
    with pytest.raises(SystemExit) as e:
        cli.cmd_lifecycle(argparse.Namespace(cmd="retry", key=ENGINE))
    assert "WORKCARD_USER" in str(e.value.code)               # the message names the new variable (the old one still works)


def test_approve_releases_only_cards_the_person_may_release(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    n = q.create(REPO, "proposed quest", render_body(TaskCard(goal="write a quest", acceptance=["x"],
                                                              scope={"paths": ["quests/b.json"]}, team="quests")),
                 ["fm:proposed"])
    as_user(monkeypatch, "dave")
    with pytest.raises(SystemExit) as e:
        cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{n}"))
    assert "erin" in str(e.value.code) and q.get(REPO, n).state == "proposed"
    as_user(monkeypatch, "erin")
    cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{n}"))
    assert q.get(REPO, n).state == "ready"


# -- settings -----------------------------------------------------------------------------------------------------
def test_only_the_director_changes_the_settings(team_of_people, monkeypatch, tmp_path):
    cfg, q, ctl = team_of_people
    text = 'reviewers = []\n\n[studio]\ndirector = "alice"\ncoordinators = ["carol"]\n'
    edit = tmp_path / "edit.toml"
    edit.write_text(text, encoding="utf-8")
    for who in ("carol", "dave"):
        as_user(monkeypatch, who)
        with pytest.raises(SystemExit) as e:
            cli.cmd_team(argparse.Namespace(sub="edit", file=str(edit)))
        assert "director (alice)" in str(e.value.code)
        with pytest.raises(SystemExit) as e:
            cli.cmd_studio(argparse.Namespace(sub="apply", file=None, name=None, preset="kanban-team", yes=True))
        assert "director (alice)" in str(e.value.code)
    assert not cfg.team_path.exists()
    as_user(monkeypatch, "alice")
    cli.cmd_team(argparse.Namespace(sub="edit", file=str(edit)))
    assert cfg.team_path.read_text(encoding="utf-8") == text


# -- desk and reasons ---------------------------------------------------------------------------------------------
def test_decision_names_the_teams_owners_where_it_used_to_say_director(team_of_people):
    cfg, q, ctl = team_of_people
    rec = {**ctl.task(ENGINE), "team": "engine", "risk": {"tier": "low"}}
    d = studio.decision(cfg, rec, ctl.task)
    assert d["owner"] == "director"                      # the meaning of `owner` is unchanged
    assert d["waits_for"] == ["dave"] and "dave" in d["why"] and "Engine" in d["why"]
    loose = studio.decision(cfg, {**ctl.task(LOOSE), "risk": {"tier": "low"}}, ctl.task)
    assert loose["why"] == "no team owns it" and loose["waits_for"] == ["alice"]


def test_fm_studio_shows_what_waits_for_the_person_running_it(team_of_people, monkeypatch, capsys):
    cfg, q, ctl = team_of_people
    for key, team in ((ENGINE, "engine"), (QUESTS, "quests")):
        ctl.set_task_state(key, "verified", team=team, risk={"tier": "low", "reasons": []})
    as_user(monkeypatch, "dave")
    cli.cmd_studio(argparse.Namespace(sub="show", file=None, name=None, preset=None, yes=False))
    out = capsys.readouterr().out
    mine = out.split("WAITING FOR YOU")[1].split("WAITING FOR OTHERS")[0]
    others = out.split("WAITING FOR OTHERS")[1]
    short = lambda k: "#" + k.rpartition("#")[2]          # 2026-11-27: one repo, so work studio prints #1, not o/game#1
    assert "You are dave" in out and short(ENGINE) in mine and short(QUESTS) not in mine
    assert short(QUESTS) in others and "waits for erin" in others


# -- notices ------------------------------------------------------------------------------------------------------
@pytest.fixture
def hook(monkeypatch):
    posts = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("FOREMAN_TEST_DISCORD", f"http://127.0.0.1:{server.server_address[1]}/api/webhooks/1/x")
    yield posts
    server.shutdown()


def test_a_notice_for_a_waiting_card_mentions_the_teams_owner_and_only_mapped_ids_ping(tmp_path, monkeypatch, hook):
    cfg, q, ctl = make(tmp_path, monkeypatch, json.loads(json.dumps(TEAMS_WITH_PEOPLE)), dict(STUDIO_WITH_PEOPLE),
                       notify={"discord_webhook_env": "FOREMAN_TEST_DISCORD", "events": ["review"],
                               "discord_users": {"dave": DAVE_ID, "alice": "222222222222222222"}})
    for key, team in ((ENGINE, "engine"), (QUESTS, "quests")):
        ctl.set_task_state(key, "verified", team=team, risk={"tier": "low"}, published=True, pr=f"https://pr/{key[-1]}")
    sent = Notifier(cfg, ctl).scan(q.list(REPO), [], {}, {})
    engine = next(t for t in sent if ENGINE in t)
    quests = next(t for t in sent if QUESTS in t)
    assert f"<@{DAVE_ID}>" in engine and "<@222222222222222222>" not in engine
    assert "<@" not in quests                              # erin has no Discord id: nobody is pinged by mistake
    body = next(p for p in hook if ENGINE in p["content"])
    assert body["allowed_mentions"] == {"parse": [], "users": [DAVE_ID]}
    n = Notifier(cfg, ctl)
    n.post("a title someone wrote: <@999999999999999999> " + f"<@{DAVE_ID}>")
    assert hook[-1]["allowed_mentions"]["users"] == [DAVE_ID]       # an id from an issue title never pings
    no_map = Config(home=tmp_path / "h2", teams=cfg.teams, studio=cfg.studio)
    assert notify.mention(no_map, ctl.task(ENGINE), ctl.task) == ""  # without the mapping, the text is as before


# -- presets ------------------------------------------------------------------------------------------------------
GAME_TOML = '''reviewers = ["alice"]
prefer = ["claude"]

[studio]
name = "Game"
director = "alice"
director_agent = "codex"     # keep this comment
director_turns = 2
lead_amends = 1

[teams.engine]
title = "Engine"
mission = "the server"
paths = [
  "server/**",
  "tools/**",
]
lead = "codex"
accept = "high"
require_reviews = ["independent"]
owners = ["dave"]

[teams.engine.risk]
high_lines = 900

[teams.art]
title = "Art"
paths = ["art/**"]
lead = "claude"
accept = "medium"

[merge]
queue = true
'''


@pytest.mark.parametrize("name", ["game-studio", "kanban-team"])
def test_each_preset_parses_and_passes_validation(name):
    assert name in presets.available()
    p = presets.load(name)
    assert presets.summary(p)
    merged = presets.overlay(GAME_TOML, p)
    assert studio.problems(tomllib.loads(merged)) == []
    assert studio.problems({k: v for k, v in p.items() if k == "studio"}) == []


def test_kanban_team_turns_agent_accepting_off_and_keeps_paths_and_owners(team_of_people, monkeypatch, capsys):
    cfg, q, ctl = team_of_people
    cfg.team_path.write_text(GAME_TOML, encoding="utf-8")
    as_user(monkeypatch, "alice")
    cli.cmd_studio(argparse.Namespace(sub="apply", file=None, name=None, preset="kanban-team", yes=True))
    out = capsys.readouterr().out
    text = cfg.team_path.read_text(encoding="utf-8")
    after, before = tomllib.loads(text), tomllib.loads(GAME_TOML)
    assert all(t["accept"] == "none" for t in after["teams"].values())
    for tid in ("engine", "art"):
        assert after["teams"][tid]["paths"] == before["teams"][tid]["paths"]
        assert after["teams"][tid]["title"] == before["teams"][tid]["title"]
    assert after["teams"]["engine"]["owners"] == ["dave"] and "owners" not in after["teams"]["art"]
    assert after["teams"]["engine"]["risk"] == {"high_lines": 900}
    assert "director_agent" not in after["studio"] and after["studio"]["lead_amends"] == 0
    assert after["merge"] == before["merge"] and after["prefer"] == ["claude"]
    assert '[teams.engine] accept: "high" -> "none"' in out
    assert "still needed" in out and "art" in out.split("still needed")[1] and "engine" not in out.split("still needed")[1]
    ts = studio.teams(Config(home=cfg.home, teams=after["teams"], studio=after["studio"]))
    assert not any(t.may_accept("low", {}) for t in ts.values())      # no agent lead accepts anything any more


def test_game_studio_turns_lead_accepting_back_on_and_keeps_a_director_agent():
    kanban = presets.overlay(GAME_TOML, presets.load("kanban-team"))
    back = tomllib.loads(presets.overlay(kanban, presets.load("game-studio")))
    assert all(t["accept"] == "medium" for t in back["teams"].values())
    same = tomllib.loads(presets.overlay(GAME_TOML, presets.load("game-studio")))
    assert same["teams"]["engine"]["accept"] == "high" and same["teams"]["art"]["accept"] == "medium"   # never lowered
    assert back["studio"]["director_agent"] == "claude" and back["studio"]["lead_amends"] == 1
    kept = tomllib.loads(presets.overlay(GAME_TOML, presets.load("game-studio")))
    assert kept["studio"]["director_agent"] == "codex"                 # an existing one is never replaced
    assert kept["teams"]["engine"]["lead"] == "codex"


def test_preset_files_ship_with_the_package():
    import pathlib
    root = pathlib.Path(presets.__file__).parent
    data = tomllib.loads((root.parent / "pyproject.toml").read_text(encoding="utf-8"))
    assert "presets/*.toml" in data["tool"]["setuptools"]["package-data"]["workcard"]
    assert {p.stem for p in (root / "presets").glob("*.toml")} == {"game-studio", "kanban-team", "solo"}


# -- validation and identity --------------------------------------------------------------------------------------
@pytest.mark.parametrize("data, words", [
    ({"teams": {"a": {"owners": "dave"}}}, "[teams.a] owners"),
    ({"teams": {"a": {"owners": ["dave", "bad login!"]}}}, "not a GitHub login"),
    ({"teams": {"a": {"owners": ["dave", "Dave"]}}}, "twice"),
    ({"studio": {"coordinators": "carol"}}, "[studio] coordinators"),
    ({"studio": {"coordinators": [3]}}, "not a GitHub login"),
    ({"studio": {"director": ["alice", ""]}}, "[studio] director"),
    ({"notify": {"discord_users": {"dave": "https://discord.com/api/webhooks/1/x"}}}, "looks like an address"),
    ({"notify": {"discord_users": {"dave": "12"}}}, "not a Discord user id"),
    ({"notify": {"discord_users": ["dave"]}}, "discord_users"),
])
def test_problems_rejects_malformed_people(data, words):
    found = studio.problems(data)
    assert any(words in p for p in found), found


def test_good_people_pass_and_odd_ones_are_warned_about():
    good = {"studio": {"director": ["alice", "bob"], "coordinators": ["carol"]},
            "teams": {"a": {"owners": ["dave"], "accept": "none"}, "b": {"accept": "none"}},
            "notify": {"discord_users": {"dave": DAVE_ID}}}
    assert studio.problems(good) == []
    assert any("[teams.b]" in w for w in studio.people_warnings(good))
    no_director = {"teams": {"b": {"accept": "none"}, "a": {"owners": ["dave"]}}}
    assert any("nobody may accept its cards" in w for w in studio.people_warnings(no_director))
    assert studio.people_warnings({"teams": {"b": {"accept": "none"}}}) == []       # no people: nothing to say


def test_whoami_takes_foreman_user_then_github_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(people, "_gh_login", lambda: calls.append(1) or "frank")
    cfg = Config(home=tmp_path / "h", queue_backend="github")
    as_user(monkeypatch, "gina")
    assert people.whoami(cfg) == "gina" and not calls
    monkeypatch.delenv("FOREMAN_USER")
    assert people.whoami(cfg) == "frank" and people.whoami(cfg) == "frank" and len(calls) == 1
    people._memo.clear()
    assert people.whoami(cfg) == "frank" and len(calls) == 1             # remembered on disk for this machine
    assert people.whoami(Config(home=tmp_path / "f", queue_backend="file")) is None
    from workcard.approval import approver, signer
    assert signer(cfg) == "frank" and signer(Config(home=tmp_path / "f", queue_backend="file")) == approver(
        Config(home=tmp_path / "f", queue_backend="file"))


def test_fm_whoami_prints_role_and_teams(team_of_people, monkeypatch, capsys):
    cfg, q, ctl = team_of_people
    monkeypatch.setattr("workcard.config.load", lambda: cfg)
    as_user(monkeypatch, "dave")
    cli.cmd_whoami(argparse.Namespace())
    out = capsys.readouterr().out
    assert "dave" in out and "owner of Engine" in out and "accept cards of Engine" in out
    as_user(monkeypatch, "carol")
    cli.cmd_whoami(argparse.Namespace())
    out = capsys.readouterr().out
    assert "coordinator" in out and "accepting is not yours" in out


# -- 2026-12-13: the commands the people rules did not reach -----------------------------------------------------
def refused(fn, *names) -> str:
    """The refusal `fn` ends with; it names every one of `names`."""
    with pytest.raises(SystemExit) as e:
        fn()
    said = str(e.value.code)
    assert said.startswith("refused") and all(n in said for n in names), said
    return said


def test_filing_a_correction_follows_the_rule_for_approving_the_card(team_of_people, monkeypatch):
    """`work correct` files a card and approves it; it asked nobody. Erin owns Quests, not Engine."""
    cfg, q, ctl = team_of_people
    correct = lambda key: cli.cmd_correct(argparse.Namespace(key=key, review=None, note="the door never opens.",
                                                             role="review", now=True))
    as_user(monkeypatch, "erin")
    refused(lambda: correct(ENGINE), "dave")
    assert [i.title for i in q.list(REPO)] == ["engine card", "quests card", "no team card"]      # nothing was filed
    correct(QUESTS)
    assert len(q.list(REPO)) == 4


def test_a_review_verdict_is_recorded_by_a_reviewer(team_of_people, monkeypatch):
    """A passing required review lets a lead accept, and anyone with a login could record one."""
    cfg, q, ctl = team_of_people
    review = lambda: cli.cmd_review(argparse.Namespace(key=ENGINE, sha="a" * 40, role="visual", verdict="pass",
                                                       note="looks right", followup=None))
    as_user(monkeypatch, "mallory")
    refused(review, "alice", "dave")
    assert not ctl.task(ENGINE).get("reviews")
    as_user(monkeypatch, "carol")                          # a coordinator keeps the board moving; accepting is not hers
    refused(review, "carol")
    as_user(monkeypatch, "dave")
    review()
    assert [(r["role"], r["verdict"], r["by"]) for r in ctl.task(ENGINE)["reviews"]] == [("visual", "pass", "dave")]


def test_a_standing_rule_is_a_setting_and_pausing_the_team_is_the_coordinators(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    rule = lambda sub, text=None: cli.cmd_rule(argparse.Namespace(sub=sub, text=text, paths=None, team=None, quiet=True))
    pause = lambda cmd: cli.cmd_pause(argparse.Namespace(cmd=cmd, all=True, host=None, reason="lunch"))
    as_user(monkeypatch, "dave")
    refused(lambda: rule("add", "no foot stripe on the boots"), "alice")
    rule("list")                                           # reading them is anyone's
    refused(lambda: pause("pause"), "alice", "carol")
    assert not ctl.team_paused()
    as_user(monkeypatch, "carol")
    pause("pause")
    assert ctl.team_paused()
    pause("resume")
    refused(lambda: rule("add", "no foot stripe on the boots"), "alice")       # a coordinator does not change settings
    as_user(monkeypatch, "alice")
    rule("add", "no foot stripe on the boots")


def test_feedback_and_clearing_a_suspect_machine_are_the_directors_or_a_coordinators(team_of_people, monkeypatch):
    cfg, q, ctl = team_of_people
    as_user(monkeypatch, "dave")
    refused(lambda: cli.cmd_feedback(argparse.Namespace(milestone="Select", text="Mail steals focus")), "alice", "carol")
    refused(lambda: cli._clear_suspect("lap2:unity"), "alice", "carol")
    as_user(monkeypatch, "carol")
    cli._clear_suspect("lap2:unity")                        # allowed: it says the machine was not suspect


def test_a_recipe_filed_with_approve_is_released_only_by_someone_who_may(team_of_people, monkeypatch, capsys):
    cfg, q, ctl = team_of_people
    recipe = lambda: cli.cmd_recipe(argparse.Namespace(sub="new", repo=REPO, name="nightly-build",
                                                       params=["--approve"]))
    as_user(monkeypatch, "mallory")
    recipe()
    out = capsys.readouterr().out
    filed = q.list(REPO)[-1]
    assert "(proposed)" in out and "not approved:" in out and filed.state == "proposed"
    as_user(monkeypatch, "alice")
    recipe()
    assert "and approved it" in capsys.readouterr().out and q.list(REPO)[-1].state == "ready"

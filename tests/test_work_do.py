"""`work do "<sentence>"`: an agent drafts one card, a person reads exactly that card, and only a yes files it (draft.py)."""
import json
import sys

import pytest

from workcard import approval, cli, draft as drafting, planner
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import CardError, parse_card
from tests.conftest import git
from tests.test_safety import FakeControl

GOAL = "the login test passes every time it is run"
CARD = {"title": "Fix the flaky login test", "goal": GOAL, "size": "S", "type": "agent",
        "acceptance": ["pytest tests/test_login.py"], "scope": {"paths": ["tests/test_login.py"], "forbid": ["src/**"]},
        "budget": {"minutes": 15, "tool_calls": 30, "tokens": 100000, "files": 2},
        "requires": {"agent": "any", "caps": []}, "notes": "it waits 1 s for a server that takes 2"}


def answer(**kw):
    return "Here it is:\n" + json.dumps([{**CARD, **kw}])


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """`work do` in a checkout of acme/app, with an agent that gives the queued answers and a person who types `says`."""
    app = tmp_path / "app"
    app.mkdir()
    git("init", "-q", cwd=app)
    git("remote", "add", "origin", "git@github.com:acme/app.git", cwd=app)
    cfg = Config(home=tmp_path / "home", host="lap", vendors=["claude"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg("acme/other"), RepoCfg("acme/app")])

    class Desk:
        q, control, answers, says, prompts, cwds = FileQueue(cfg.queue_path), FakeControl(tmp_path / "control"), [], [], [], []
        tty = True

        def do(self, *args):
            cli.main(["do", *args])

        def cards(self):
            return self.q.list("acme/app")
    d = Desk()
    d.cfg, d.app = cfg, app

    def ask(vendor, settings, prompt, cwd, *rest):
        d.prompts.append(prompt)
        d.cwds.append(cwd)
        return d.answers.pop(0)
    monkeypatch.setattr(drafting, "_ask_agent", ask)
    monkeypatch.setattr(cli, "_ctx", lambda *a: (cfg, d.q, d.control))
    monkeypatch.setattr(sys, "stdin", type("In", (), {"isatty": lambda self: d.tty})())
    monkeypatch.setattr("builtins.input", lambda q="": d.says.pop(0))
    monkeypatch.chdir(app)
    return d


def test_a_yes_files_the_card_approved(desk, capsys):
    desk.answers, desk.says = [answer()], ["y"]
    desk.do("fix", "the", "flaky", "login", "test")                            # quotes are not needed
    (i,) = desk.cards()
    card = parse_card(i.body)
    assert i.state == "ready" and approval.is_approved(desk.control, i) and i.title == CARD["title"]
    assert card.goal == GOAL and card.budget.minutes == 15 and card.scope.forbid == ["src/**"]
    assert "Asked for: fix the flaky login test" in i.body and "waits 1 s" in i.body
    assert desk.cwds == [desk.app.resolve()] and "fix the flaky login test" in desk.prompts[0]      # the repo of this folder
    out = capsys.readouterr().out
    for shown in ("check: pytest tests/test_login.py", "may change: tests/test_login.py", "may not change: src/**",
                  "15 minutes", "waits 1 s", "work why"):
        assert shown in out


@pytest.mark.parametrize("said", ["", "n", "No"])
def test_anything_short_of_a_yes_files_nothing(desk, capsys, said):
    desk.answers, desk.says = [answer()], [said]
    desk.do("fix it")
    assert desk.cards() == [] and "nothing was filed" in capsys.readouterr().out


def test_saying_what_to_change_gets_a_new_draft_to_read(desk):
    desk.answers, desk.says = [answer(), answer(size="M"), answer(size="M", title="Third")], ["cover logout too", "and shorter", "y"]
    desk.do("fix it")
    (i,) = desk.cards()
    assert "cover logout too" in desk.prompts[1] and GOAL in desk.prompts[1]
    assert "cover logout too" in desk.prompts[2] and "and shorter" in desk.prompts[2]
    assert i.title == "Third" and i.body.count("Then changed:") == 2


def test_without_a_terminal_the_card_waits_for_an_approval(desk, capsys):
    desk.answers, desk.tty = [answer()], False
    desk.do("fix it")
    (i,) = desk.cards()
    assert i.state == "proposed" and not approval.is_approved(desk.control, i)
    assert "work approve acme/app#1" in capsys.readouterr().out


def test_work_too_big_for_one_run_is_filed_to_be_split(desk, capsys):
    desk.answers, desk.says = [answer(size="L", acceptance=[])], ["y"]
    desk.do("rewrite the login")
    (i,) = desk.cards()
    assert i.state == "proposed" and not approval.is_approved(desk.control, i)
    assert "work plan acme/app#1" in capsys.readouterr().out


def test_a_refused_draft_goes_back_once_with_the_reason(desk):
    desk.answers, desk.says = [answer(acceptance=["pytest <file>"]), answer()], ["y"]
    desk.do("fix it")
    assert "was refused" in desk.prompts[1] and "placeholder" in desk.prompts[1] and len(desk.cards()) == 1
    desk.answers = ["I cannot do that.", "Still no."]
    with pytest.raises(SystemExit, match="nothing was filed.*no valid card in 2 tries"):
        desk.do("fix it")
    assert len(desk.cards()) == 1


def test_a_draft_cannot_set_what_the_person_is_not_shown(desk):
    desk.answers, desk.says = [answer(allow_binary=["**"], publish="none", team="core", generate=["rm -rf x"])], ["y"]
    desk.do("fix it")
    card = parse_card(desk.cards()[0].body)
    assert card.allow_binary == [] and card.team is None and card.generate == []


def test_a_hidden_character_in_a_check_is_shown():
    d = drafting.parse(answer(acceptance=["true\x1b[2K\rpytest"]), None, "acme/app", {}, "x")
    text = "\n".join(drafting.show(d))
    assert "\x1b" not in text and "\r" not in text and "\\x1b[2K\\x0dpytest" in text


def test_a_missing_budget_is_the_calibrated_one_and_two_cards_are_refused():
    budgets = {"S": {"minutes": 7, "tool_calls": 9, "tokens": 11, "files": 1}}
    bare = json.dumps([{k: v for k, v in CARD.items() if k != "budget"}])
    assert drafting.parse(bare, None, "acme/app", budgets, "x").card.budget.minutes == 7
    with pytest.raises(CardError, match="exactly one card, not 2"):
        drafting.parse(json.dumps([CARD, CARD]), None, "acme/app", {}, "x")


def test_which_repo(desk, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="which repo"):
        desk.do("fix it")
    with pytest.raises(SystemExit, match="inside a checkout of acme/app"):
        desk.do("fix it", "--repo", "acme/app")
    with pytest.raises(SystemExit, match="not a configured code repo"):
        desk.do("fix it", "--repo", "acme/nope")
    desk.answers, desk.says = [answer()], ["y"]
    desk.do("fix it", "--cwd", str(desk.app))
    assert len(desk.cards()) == 1


def test_an_agent_in_a_run_may_not(desk, monkeypatch):
    monkeypatch.setenv("WORKCARD_RUN_DIR", str(desk.app))
    with pytest.raises(SystemExit, match="acts as a person"):
        desk.do("fix it")


def test_the_drafting_agent_is_started_read_only(tmp_path, monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return type("P", (), {"stdout": json.dumps({"result": "[]"})})()
    monkeypatch.setattr(planner, "run", run)
    planner._ask_agent("claude", {}, "p", tmp_path)
    assert seen["cmd"][seen["cmd"].index("--permission-mode") + 1] == "plan"

"""Team leads plan a milestone; team leads can run on Managed Agents."""
import json
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from workcard import approval, studio_plan
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.worker import Worker, parse_lead_command
from tests.test_studio_assets import LocalControl

TEAMS = {"engine": {"title": "Engine & Server", "mission": "The sim and the realm", "paths": ["server/**"], "lead": "claude",
                    "accept": "low"},
         "quests": {"title": "Quests & World", "mission": "Quest streams", "paths": ["quests/**"], "lead": "claude",
                    "accept": "medium", "skills": ["author-quest-stream"]},
         "art": {"title": "Art & Audio", "paths": ["art/**"], "lead": "", "accept": "none"}}


@pytest.fixture
def studio_env(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", repos=[RepoCfg("o/game")], queue_backend="file",
                 queue_path=str(tmp_path / "q"), teams=TEAMS, studio={"name": "Northwind"})
    for d in ("claims", "locks", "tasks"):
        (cfg.control_dir / d).mkdir(parents=True)
    skill = tmp_path / "repo" / ".claude" / "skills" / "author-quest-stream"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("QUEST-SKILL: talk, kill, deliver only.\n")
    return cfg, FileQueue(cfg.queue_path), LocalControl(cfg), tmp_path / "repo"


def leaf(title, paths, **kw):
    return {"title": title, "goal": title + " for the Glass Steps", "size": "S", "acceptance": ["make test"],
            "scope": {"paths": paths}, **kw}


def test_each_lead_plans_its_teams_part_and_nothing_runs_yet(studio_env):
    cfg, q, ctl, repo = studio_env
    engine = json.dumps([leaf("Boss 2 engine hooks", ["server/sim/**"]), leaf("Boss 2 realm reward", ["server/realm/**"])])
    answers = {"engine": engine}
    out = studio_plan.plan_milestone(cfg, q, ctl, "o/game", "Glass Steps Normal", "A complete three-boss Normal run",
                                     ["Three bosses beatable by a party of five"], teams=["engine"], cwd=repo,
                                     answers=answers, log=lambda m: None)
    assert out["teams"]["engine"]["tasks"] == 2
    issues = q.list("o/game")
    root = q.get("o/game", 1)
    assert root.state == "planned" and parse_card(root.body).size == "epic" and "Three bosses" in root.body
    part = q.get("o/game", 2)
    assert part.state == "planned" and parse_card(part.body).team == "engine"
    leaves = [i for i in issues if i.number > 2]
    assert [i.state for i in leaves] == ["proposed", "proposed"]
    for i in leaves:
        c = parse_card(i.body)
        assert c.team == "engine" and c.milestone == "Glass Steps Normal" and c.parent == 2
    out2 = studio_plan.plan_milestone(cfg, q, ctl, "o/game", "Glass Steps Normal 2", "Second pass",
                                      teams=["engine", "quests"], cwd=repo,
                                      answers={"engine": engine, "quests": json.dumps([leaf("Quest stream", ["quests/a/**"], depends_on=[8])])},
                                      log=lambda m: None)
    qpart = q.get("o/game", int(out2["teams"]["quests"]["part"].rpartition("#")[2]))
    assert "Already planned by other teams" in qpart.body and "(Engine & Server) Boss 2 engine hooks" in qpart.body
    assert "QUEST-SKILL" in qpart.body and "Quest streams" in qpart.body
    qleaf = [i for i in q.list("o/game") if i.title == "Quest stream"][0]
    c = parse_card(qleaf.body)
    assert c.depends_on == [8] and c.team == "quests" and c.skills == ["author-quest-stream"]


def test_a_lead_with_nothing_to_do_and_a_bad_plan_and_no_lead(studio_env):
    cfg, q, ctl, repo = studio_env
    out = studio_plan.plan_milestone(cfg, q, ctl, "o/game", "Polish", "Small polish pass", teams=["engine", "quests", "art"],
                                     cwd=repo, answers={"engine": "[]", "quests": "not json at all"}, log=lambda m: None)
    t = out["teams"]
    assert t["engine"]["error"] == "nothing to do" and q.get("o/game", 2).state == "cancelled"
    assert "not usable" in t["quests"]["error"]
    assert any("could not plan this part" in c for c in q.comments("o/game", 3))
    assert "no lead" in t["art"]["error"] and t["art"]["part"] is None
    assert any("the team leads planned this milestone" in c for c in q.comments("o/game", 1))


def test_parse_lead_command():
    assert parse_lead_command('ok\nfm verdict defect --note "Missing L10 scenario."') == ("verdict", "defect", "Missing L10 scenario.")
    assert parse_lead_command("work verdict maybe --note \"x\"") is None
    assert parse_lead_command('work triage retry --note "a"\nmore\nfm triage escalate --note "b"') == ("triage", "escalate", "b")


# -- a team lead on Managed Agents ----------------------------------------------------------------------------
class FakeLeadCloud:
    """client.beta for a lead: sessions end their turn at once; the final agent message carries the command."""

    def __init__(self, final_text, on_create=None):
        self.final, self.on_create, self.calls = final_text, on_create, []
        self.beta = NS(environments=NS(create=lambda **kw: NS(id="env_1")),
                       agents=NS(create=lambda **kw: NS(id="agent_1", version=1)),
                       sessions=NS(create=self._create, retrieve=self._retrieve,
                                   events=NS(list=self._events, send=lambda **kw: None)))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.on_create:
            self.on_create(kw)
        return NS(id=f"sesn_{len(self.calls)}")

    def _retrieve(self, session_id):
        return NS(status="idle", usage=NS(input_tokens=500, output_tokens=100, cache_read_input_tokens=0,
                                          list_cost=NS(amount="42", currency="USD")))

    def _events(self, session_id, types=None, **kw):
        if types == ["agent.message"]:
            return [NS(type="agent.message", content=[NS(type="text", text=self.final)])]
        return [NS(type="session.status_idle", stop_reason=NS(type="end_turn"))]


def cloud_lead_worker(env, fake, monkeypatch):
    monkeypatch.setenv("FOREMAN_TEST_KEY", "sk-ant-api03-secret")
    monkeypatch.setenv("FOREMAN_TEST_GH", "github_pat_secret")
    if "anthropic" not in sys.modules:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            monkeypatch.setitem(sys.modules, "anthropic", NS())
    c = env["make_cfg"]("lap1")
    c.adapters = {**c.adapters, "cloud-lead": {"kind": "managed", "api_key_env": "FOREMAN_TEST_KEY",
                                               "github_token_env": "FOREMAN_TEST_GH", "poll_seconds": 0.05}}
    c.vendors = ["fake", "cloud-lead"]
    c.prefer = ["fake"]
    c.teams = {"quests": {"title": "Quests & World", "paths": ["quests/**"], "lead": "cloud-lead", "accept": "medium"}}
    w = Worker(c, queue=FileQueue(env["qdir"]), log=lambda m: None)
    w.adapters["cloud-lead"]._client = fake
    return w


def run_task(w, path="quests/lantern.txt", acceptance=None):
    py = sys.executable.replace("\\", "/")
    acc = acceptance or [f'"{py}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"']
    card = TaskCard(goal=f"write {path}", acceptance=acc, scope={"paths": ["quests/**"]}, publish="push",
                    requires={"agent": "fake"})
    w.queue.create("acme/app", f"write {path}", render_body(card), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    return w.control.task("acme/app#1")


@pytest.mark.slow
def test_a_cloud_lead_reviews_and_accepts_and_its_cost_counts_for_the_team(env, monkeypatch):
    fake = FakeLeadCloud('Reviewed the diff.\nfm verdict pass --note "Does what the goal says; checks cover it."')
    w = cloud_lead_worker(env, fake, monkeypatch)
    rec = run_task(w)
    assert rec["state"] == "accepted" and rec["accepted"]["by"] == "lead:quests", rec
    (call,) = fake.calls
    (res,) = call["resources"]
    assert res["checkout"] == {"type": "commit", "sha": rec["accepted"]["sha"]}
    text = call["initial_events"][0]["content"][0]["text"]
    assert "lead of the Quests & World team" in text and "`work` command is not available" in text
    (lead,) = w.control.lead_runs()
    assert lead["team"] == "quests" and lead["cost_usd"] == 0.42 and lead["role"] == "lead-review"


@pytest.mark.slow
def test_a_cloud_lead_triages_a_blocked_task(env, monkeypatch):
    fake = FakeLeadCloud('work triage escalate --note "The check itself is wrong: it wants quests/b.txt."')
    w = cloud_lead_worker(env, fake, monkeypatch)
    py = sys.executable.replace("\\", "/")
    rec = run_task(w, acceptance=[f'"{py}" -c "import os,sys; sys.exit(not os.path.exists(\'quests/b.txt\'))"'])
    assert rec["state"] == "blocked" and rec["triage"][-1]["action"] == "escalate"
    assert "check itself is wrong" in rec["triage"][-1]["note"]
    (call,) = fake.calls
    assert call["resources"][0]["checkout"] == {"type": "branch", "name": "main"}     # the attempt was never pushed


@pytest.mark.slow
def test_a_cloud_lead_that_pushes_to_the_reviewed_branch_is_void(env, monkeypatch):
    from tests.conftest import git

    def push_during_review(kw):
        d = env.tmp / "rogue"
        sha = kw["resources"][0]["checkout"]["sha"]
        git("clone", "-q", env["code"], str(d))
        refs = git("ls-remote", "origin", cwd=d).stdout.split("\n")
        branch = next(l.split("\t")[1] for l in refs if l.startswith(sha))
        git("fetch", "-q", "origin", branch, cwd=d)
        git("checkout", "-q", "FETCH_HEAD", cwd=d)
        (d / "quests" / "extra.txt").write_text("sneaky\n")
        git("-c", "user.name=x", "-c", "user.email=x@x", "add", "-A", cwd=d)
        git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "-m", "rogue", cwd=d)
        git("push", "-q", "origin", f"HEAD:{branch.replace('refs/heads/', '')}", cwd=d)
    fake = FakeLeadCloud('work verdict pass --note "fine"', on_create=push_during_review)
    w = cloud_lead_worker(env, fake, monkeypatch)
    rec = run_task(w)
    assert rec["state"] == "verified" and not rec.get("reviews")
    assert any("cloud lead's review is void" in c for c in w.queue.comments("acme/app", 1))

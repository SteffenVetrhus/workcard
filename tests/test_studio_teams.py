"""The studio: teams with leads that accept low/medium-risk work on their own; the rest goes to the director."""
import os
import sys
import threading
from pathlib import Path

import pytest

from workcard import approval, config, risk, state, studio
from workcard.config import Config
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker

PY = sys.executable.replace("\\", "/")
FAKE_LEAD = str(Path(__file__).with_name("fake_lead.py"))
TEAMS = {"quests": {"title": "Quests & World", "lanes": ["content"], "paths": ["quests/**", "dialogue/**"],
                    "skills": ["author-quest-stream"], "lead": "lead", "accept": "medium"},
         "classes": {"title": "Classes & Combat", "lanes": ["content"], "paths": ["classes/**"], "lead": "lead",
                     "accept": "low"},
         "engine": {"title": "Engine & Server", "lanes": ["server"], "paths": ["server/**"], "accept": "none"}}


def cfg(**kw):
    return Config(home=Path("/tmp/x"), teams=kw.pop("teams", TEAMS), studio=kw.pop("studio", {"high_risk": ["contracts/**"]}), **kw)


def card(**kw):
    kw.setdefault("goal", "add the Drowned Lantern quest")
    kw.setdefault("acceptance", ["pytest -q tests/quests"])
    return TaskCard(**kw)


def ch(path, a=10, d=0, status="M", binary=False):
    return {"path": path, "status": status, "added": a, "deleted": d, "binary": binary}


# -- teams ---------------------------------------------------------------------------------------------
def test_tasks_find_their_team_by_card_lane_or_scope():
    c = cfg()
    assert studio.team_for(c, [], card(team="engine")).id == "engine"
    assert studio.team_for(c, ["lane:server"], card()).id == "engine"
    # two teams share the content lane: the scope decides
    assert studio.team_for(c, ["lane:content"], card(scope={"paths": ["quests/lantern/**"]})).id == "quests"
    assert studio.team_for(c, ["lane:content"], card(scope={"paths": ["classes/duelist.mjs"]})).id == "classes"
    assert studio.team_for(c, [], card(scope={"paths": ["classes/**"]})).id == "classes"
    assert studio.team_for(c, [], card(scope={"paths": ["**"]})) is None
    assert studio.team_for(Config(home=Path("/tmp/x")), ["lane:server"], card()) is None


def test_what_a_lead_may_accept():
    ts = studio.teams(cfg())
    assert ts["quests"].may_accept("low") and ts["quests"].may_accept("medium") and not ts["quests"].may_accept("high")
    assert ts["classes"].may_accept("low") and not ts["classes"].may_accept("medium")
    assert not ts["engine"].may_accept("low")                                   # no lead, accept none
    assert studio.teams(cfg(teams={"x": {"accept": "everything", "lead": "c"}}))["x"].accept == "none"


# -- risk -------------------------------------------------------------------------------------------------
def test_risk_tiers_and_their_reasons():
    team = studio.teams(cfg())["quests"]
    low = risk.assess([ch("quests/lantern.mjs", 40)], ["pytest -q"], [], card(), team, ["contracts/**"])
    assert low["tier"] == "low" and low["lines"] == 40
    med = risk.assess([ch("quests/a.mjs", 150), ch("quests/b.mjs", 100)], ["pytest -q"], [], card(), team)
    assert med["tier"] == "medium" and "250 changed lines" in med["reasons"][0]
    assert risk.assess([ch("quests/a.mjs")], ["pytest"], [{"status": "no_new_failures"}], card(), team)["tier"] == "medium"
    assert risk.assess([ch("quests/a.mjs")], ["pytest", "git diff --check"], [], card(), team)["tier"] == "medium"
    for changed, checks, why in (
            ([ch("contracts/Protocol.cs")], ["dotnet test"], "high-risk paths"),
            ([ch("classes/duelist.mjs")], ["pytest"], "outside the team's area"),
            ([ch("quests/map.png", binary=True)], ["pytest"], "binary"),
            ([ch("quests/a.mjs")], ["git diff --check HEAD^ HEAD"], "cannot fail"),
            ([ch("quests/a.mjs")], [], "no checks"),
            ([ch("quests/a.mjs", 900)], ["pytest"], "900 changed lines"),
            ([ch(f"quests/{i}.mjs", 1, 1, "D") for i in range(6)], ["pytest"], "deletes 6 files")):
        r = risk.assess(changed, checks, [], card(), team, ["contracts/**"])
        assert r["tier"] == "high" and any(why in x for x in r["reasons"]), (why, r)
    # generated outputs follow their sources: a regenerated aggregate does not count as outside the area
    gen = risk.assess([ch("quests/a.mjs", 20), ch("server/content/quests.json", 5000)], ["pytest"], [], card(), team,
                      derived=["server/content/*.json"])
    assert gen["tier"] == "low"


# -- end to end ------------------------------------------------------------------------------------------------
def studio_worker(env, lead_mode="pass", teams=None):
    c = env["make_cfg"]("lap1")
    c.adapters = {**c.adapters, "lead": {"kind": "generic", "command": sys.executable, "args": [FAKE_LEAD]}}
    c.vendors = ["fake", "lead"]
    c.prefer = ["fake"]
    c.teams = teams or {"quests": {"title": "Quests & World", "paths": ["quests/**"], "lead": "lead",
                                   "accept": "medium", "skills": ["author-quest-stream"]}}
    c.studio = {"name": "Northwind", "high_risk": ["contracts/**"]}
    os.environ["FAKE_LEAD"] = lead_mode
    w = Worker(c, queue=FileQueue(env["qdir"]), log=lambda m: None)
    return w


def run_once(w):
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    assert not t.is_alive()


def file_task(q, path, acceptance=None, **kw):
    acc = acceptance or [f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"']
    c = TaskCard(goal=f"write {path}", acceptance=acc, scope={"paths": [path.split("/")[0] + "/**"]},
                 publish="push", requires={"agent": "fake"}, **kw)
    return q.create("acme/app", f"write {path}", render_body(c), ["fm:ready"])


@pytest.mark.slow
def test_a_lead_accepts_low_risk_work_in_its_teams_name(env):
    w = studio_worker(env, "pass")
    file_task(w.queue, "quests/lantern.txt")
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "accepted" and rec["accepted"]["by"] == "lead:quests", rec
    assert rec["risk"]["tier"] == "low" and rec["team"] == "quests"
    (review,) = rec["reviews"]
    assert review["role"] == "lead" and review["verdict"] == "pass" and review["sha"] == rec["accepted"]["sha"]
    comments = w.queue.comments("acme/app", 1)
    assert any("Quests & World lead review" in c and "pass" in c for c in comments)
    assert any("in the name of the **Quests & World** team" in c for c in comments)
    assert w.queue.get("acme/app", 1).state == "accepted"
    brief = next((Path(w.cfg.home) / "worktrees").rglob("lead-review/brief.txt")).read_text()
    assert "lead of the Quests & World team at Northwind" in brief and "```diff" in brief and "quests/lantern.txt" in brief


@pytest.mark.slow
def test_high_risk_work_goes_to_the_director_without_a_lead_review(env):
    w = studio_worker(env, "pass")
    file_task(w.queue, "quests/weak.txt", acceptance=["echo ok"])
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified" and rec["risk"]["tier"] == "high" and not rec.get("reviews")
    d = w.studio_decision(rec)
    assert d["owner"] == "director" and "high risk is above" in d["why"]
    assert any("needs the director's sign-off" in c for c in w.queue.comments("acme/app", 1))


@pytest.mark.slow
def test_a_lead_defect_keeps_it_for_the_director_with_the_reason(env):
    w = studio_worker(env, "defect")
    file_task(w.queue, "quests/lantern.txt")
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified" and rec["reviews"][0]["verdict"] == "defect"
    d = w.studio_decision(rec)
    assert d["owner"] == "director" and "no dialogue line" in d["why"]


@pytest.mark.slow
def test_a_review_that_edits_the_worktree_is_void(env):
    w = studio_worker(env, "edit")
    file_task(w.queue, "quests/lantern.txt")
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified" and not rec.get("reviews")
    # a void review is an attempt that ends and is sent again (max_attempts, 2026-11-25): the card's record says so, and a
    # comment is only made when the attempts are used up or no dispatch was open
    line = state.review_attempt_line(rec, "lead", config.review_max_attempts(w.cfg))
    assert line and "attempt 2 of 3" in line and "was void (the reviewer changed the worktree or moved HEAD)" in line, line


@pytest.mark.slow
def test_skills_are_inlined_into_the_agents_brief(env):
    from tests.conftest import git
    seed = env.tmp / "skills-seed"
    git("clone", "-q", env["code"], str(seed))
    (seed / ".claude" / "skills" / "author-quest-stream").mkdir(parents=True)
    (seed / ".claude" / "skills" / "author-quest-stream" / "SKILL.md").write_text("---\nname: author-quest-stream\n---\nQUEST-SKILL-BODY\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "skill", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    w = studio_worker(env, "pass")
    file_task(w.queue, "quests/lantern.txt", skills=["author-quest-stream", "missing-skill"])
    run_once(w)
    task_md = next((Path(w.cfg.home) / "worktrees").rglob(".foreman/TASK.md")).read_text()
    assert "QUEST-SKILL-BODY" in task_md and "Skills for this task (Quests & World team)" in task_md
    assert "not in the repo: missing-skill" in task_md


# -- applying team definitions, the dashboard and the digest ---------------------------------------------------
def test_studio_apply_replaces_only_the_studio_tables(tmp_path, capsys):
    from workcard.cli import _studio_apply
    from tests.test_studio_assets import LocalControl
    c = Config(home=tmp_path / "home", host="lap1")
    (c.control_dir).mkdir(parents=True)
    c.team_path.write_text('reviewers = ["me"]\n\n[teams.old]\ntitle = "Old"\n\n[[milestones]]\nname = "Slice"\n'
                           '\n[studio]\nname = "Before"\n\n[defaults]\npublish = "push"\n')
    ctl = LocalControl(c)
    proposal = tmp_path / "studio.toml"
    proposal.write_text('[studio]\nname = "Northwind"\n\n[teams.quests]\ntitle = "Quests & World"\nlead = "claude"\naccept = "medium"\n')
    _studio_apply(c, ctl, str(proposal), yes=True)
    import tomllib
    data = tomllib.loads(c.team_path.read_text())
    assert data["studio"]["name"] == "Northwind" and list(data["teams"]) == ["quests"]
    assert data["reviewers"] == ["me"] and data["milestones"][0]["name"] == "Slice" and data["defaults"]["publish"] == "push"
    assert "[removed]" in capsys.readouterr().out
    bad = tmp_path / "bad.toml"
    bad.write_text('[teams.x]\naccept = "everything"\n')
    with pytest.raises(SystemExit, match="is not a level"):
        _studio_apply(c, ctl, str(bad), yes=True)
    bad.write_text('reviewers = ["mallory"]\n[teams.x]\naccept = "low"\n')
    with pytest.raises(SystemExit, match="only hold"):
        _studio_apply(c, ctl, str(bad), yes=True)


def test_dashboard_desk_and_teams(tmp_path):
    from workcard.dashboard import studio_view
    from workcard.queue import Issue
    c = cfg()
    recs, issues, cards = {}, [], {}
    def add(n, st, team, **rec):
        k = f"o/r#{n}"
        issues.append(Issue("o/r", n, f"task {n}", "", [f"fm:{st}"]))
        cards[k] = card(team=team)
        recs[k] = {"key": k, "state": st, "team": team, **rec}
    v = {"sha": "a" * 40}
    add(1, "verified", "quests", verified=v, risk={"tier": "low", "reasons": ["ok"]})                       # with the lead
    add(2, "verified", "quests", verified=v, risk={"tier": "high", "reasons": ["binary"]})                  # yours
    add(3, "accepted", "quests", accepted={"by": "lead:quests", "at": "2026-11-05"})
    add(4, "accepted", "classes", accepted={"by": "me", "at": "2026-11-05"})
    add(5, "blocked", "engine")
    add(6, "verified", "engine", verified=v, risk={"tier": "low", "reasons": ["ok"]})                       # engine: no lead
    view = studio_view(c, issues, cards, recs, [{"key": "o/r#3", "team": "quests", "cost_usd": 2.5,
                                                 "finished_at": __import__("workcard.util").util.iso()}],
                       [], lambda k: recs.get(k, {}), 10.0, 190)
    teams = {t["id"]: t for t in view["teams"]}
    assert teams["quests"]["counts"]["with_lead"] == 1 and teams["quests"]["counts"]["with_director"] == 1
    assert teams["quests"]["counts"]["accepted_by_lead"] == 1 and teams["classes"]["counts"]["accepted_by_director"] == 1
    assert teams["quests"]["usd_month"] == 2.5 and teams["quests"]["share"] == 25
    assert [d["key"] for d in view["desk"]] == ["o/r#2", "o/r#6"]          # high risk first
    assert "no accepting lead" in view["desk"][1]["why"]
    assert view["desk"][0]["accept"] == f"work accept o/r#2 --sha {'a' * 40}"


def test_a_task_the_merge_queue_cannot_land_is_on_the_desk(tmp_path):
    from workcard.dashboard import studio_view
    from workcard.queue import Issue
    c = cfg()
    issues = [Issue("o/r", 1, "quest", "", ["fm:accepted"])]
    recs = {"o/r#1": {"key": "o/r#1", "state": "accepted", "team": "quests", "accepted": {"sha": "b" * 40, "by": "me"},
                      "merge_failure": {"kind": "conflict", "detail": "conflicts with main in: quests/a.txt", "fix": "o/r#7"}}}
    view = studio_view(c, issues, {"o/r#1": card(team="quests")}, recs, [], [], recs.get, 0, None)
    (row,) = view["desk"]
    assert row["kind"] == "merging" and row["why"] == "re-running on the new main as #7"   # on its way, not a problem
    assert "conflicts with main in: quests/a.txt" in row["reasons"]


# -- the lead triages blocked tasks -------------------------------------------------------------------------------
FAKE_TRIAGE = str(Path(__file__).with_name("fake_triage.py"))


def triage_worker(env, mode, **studio_extra):
    w = studio_worker(env)
    w.cfg.adapters["lead"]["args"] = [FAKE_TRIAGE]
    from workcard.adapters import get_adapter
    w.adapters["lead"] = get_adapter("lead", w.cfg.adapters["lead"])
    w.cfg.studio = {**w.cfg.studio, **studio_extra}
    os.environ["FAKE_TRIAGE"] = mode
    return w


def failing_task(q):
    # writes quests/a.txt but the check wants quests/b.txt: it blocks every time
    acc = [f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'quests/b.txt\'))"']
    c = TaskCard(goal="write quests/a.txt", acceptance=acc, scope={"paths": ["quests/**"]}, publish="push",
                 requires={"agent": "fake"})
    return q.create("acme/app", "write quests/a.txt", render_body(c), ["fm:ready"])


@pytest.mark.slow
def test_a_lead_retries_a_blocked_task_once_with_guidance_then_escalates(env):
    w = triage_worker(env, "retry")
    failing_task(w.queue)
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "ready" and rec["lead_retries"] == 1 and "LEAD-RETRY" in rec["guidance"]
    assert w.queue.get("acme/app", 1).state == "ready"
    assert any("Quests & World lead triage**: **retry" in c for c in w.queue.comments("acme/app", 1))
    assert "LEAD-RETRY" in w._retry_context(w.queue.get("acme/app", 1))
    # the same cause twice on the same card text stops the card before its lead is asked (state.track_repeat); the person
    # who sees the guidance edits the card, so the second block is the lead's to judge
    edited = TaskCard(goal="write quests/a.txt, then quests/c.txt", scope={"paths": ["quests/**"]}, publish="push", requires={"agent": "fake"},
                      acceptance=[f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'quests/b.txt\'))"'])
    w.queue.edit_body("acme/app", 1, render_body(edited))
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    run_once(w)                                                    # second block: the retry allowance is spent
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and rec["triage"][-1]["action"] == "escalate"
    assert "retry limit reached" in rec["triage"][-1]["note"]
    assert any("trying with this guidance" in c or "needs the director" in c for c in w.queue.comments("acme/app", 1))
    leads = w.control.lead_runs()
    assert {x["role"] for x in leads} == {"lead-triage"} and all(x["team"] == "quests" for x in leads)
    assert all(r.get("type") != "lead" for r in w.control.results())


@pytest.mark.slow
def test_a_lead_split_or_escalation_lands_on_the_directors_desk(env):
    from workcard.dashboard import build_state
    w = triage_worker(env, "split")
    failing_task(w.queue)
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and rec["triage"][-1]["action"] == "split"
    desk = build_state(w.cfg, w.queue, w.control)["studio"]["desk"]
    (row,) = [d for d in desk if d["key"] == "acme/app#1"]
    assert row["kind"] == "blocked" and "split" in row["why"] and "LEAD-SPLIT" in row["reasons"][0]


@pytest.mark.slow
def test_a_triage_that_edits_the_worktree_is_void(env):
    w = triage_worker(env, "edit")
    failing_task(w.queue)
    run_once(w)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and not rec.get("triage")
    assert any("could not triage" in c for c in w.queue.comments("acme/app", 1))


def test_binaries_the_card_allows_on_a_reviewed_team_are_medium_not_high():
    """2026-11-08: every Blender kit card makes models and textures; they must not all land on the director's desk."""
    from dataclasses import replace
    base = studio.teams(cfg())["quests"]
    reviewed = replace(base, require_reviews=["independent"])
    allowed = card(allow_binary=["quests/art/**"])
    png = [ch("quests/art/stone.png", binary=True)]
    assert risk.assess(png, ["pytest"], [], allowed, reviewed)["tier"] == "medium"
    assert risk.assess(png, ["pytest"], [], allowed, base)["tier"] == "high"                 # no independent review
    assert risk.assess(png, ["pytest"], [], card(), reviewed)["tier"] == "high"              # the card did not allow it
    other = [ch("quests/map.unity", binary=True)]
    assert risk.assess(other, ["pytest"], [], allowed, reviewed)["tier"] == "high"           # outside allow_binary

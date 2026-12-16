"""Playable-build handoff and the owner's feedback loop."""
import pytest

from workcard import cli, mandate, state
from workcard.dashboard import build_state
from workcard.notify import Notifier
from workcard.queue import FileQueue  # noqa: F401
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.util import write_json
from tests.test_candidate import A, B, C, approve, env, set_task, verified  # noqa: F401  (env is a fixture)

HEAD, PKG = "acme/app#3", "acme/app#4"
D = "d" * 40


def world(env, **policy):
    """Two screens verified, an integrator verified at C, and a packaging job waiting on it."""
    cfg, q, ctl, w = env
    q.create("acme/app", "Package the build", render_body(TaskCard(
        goal="package the game build", type="job", job={"runner": "unity", "args": {}}, milestone="Select", after=[3])), ["fm:proposed"])
    approve(env, launch="Open Northwind.exe, sign in as the test account",
            walkthrough=["Sign in", "Create a character", "Open Mail"], known_gaps=["Audio is placeholder"],
            criteria=["Mail does not steal focus"], **policy)
    for n, sha in ((1, A), (2, B)):
        verified(ctl, f"acme/app#{n}", sha)
    pins = {f"acme/app#{n}": state.pin(ctl.task(f"acme/app#{n}")) for n in (1, 2)}
    verified(ctl, HEAD, C, inputs=pins)
    for n in (1, 2, 3):                                  # the worker's reconciler projects control state onto labels
        q.set_state("acme/app", n, "verified")
    return cfg, q, ctl, w


def package(ctl, sha=C, artifacts=("https://builds.example/northwind-c.zip",)):
    set_task(ctl, PKG, state="done", kind="job", inputs={HEAD: {"sha": sha, "run_id": "r1"}})
    write_json(ctl.root / "runs/acme__app/4/r1/result.json",
               {"key": PKG, "run_id": "r1", "ok": True, "artifacts": list(artifacts)})


def snapshot(q, ctl, policy):
    results, recs = ctl.results(), {r["key"]: r for r in ctl.tasks()}
    return mandate.candidate(q.list("acme/app"), recs, "Select", policy, results), results, recs


def test_a_candidate_is_playable_only_when_its_package_is_built_from_the_current_commit(env):
    cfg, q, ctl, w = world(env)
    policy = mandate.active(ctl.mandates())["Select"]["policy"]
    cand, *_ = snapshot(q, ctl, policy)
    assert cand["packages"] == [{"key": PKG, "state": None, "current": False, "artifacts": []}] and not cand["playable"]
    package(ctl)
    cand, *_ = snapshot(q, ctl, policy)
    assert cand["playable"] and cand["packages"][0]["artifacts"] == ["https://builds.example/northwind-c.zip"]
    package(ctl, sha=B)                                                                 # packaged from an older commit
    assert not snapshot(q, ctl, policy)[0]["playable"]


def test_the_handoff_has_everything_needed_to_play_and_every_kept_failure(env):
    cfg, q, ctl, w = world(env, reviews=["gameplay"])
    package(ctl)
    ctl.add_review(HEAD, C, "ann", "gameplay", "pass")
    set_task(ctl, HEAD, failures=[{"generation": 1, "failing": [{"cmd": "npm run build", "status": "failed", "tail": "x"}], "skipped": []}])
    write_json(ctl.root / "runs/acme__app/3/r1/result.json", {
        "key": HEAD, "run_id": "r1", "ok": True, "branch": "fm/3/g2", "artifacts": [],
        "stages": [{"cmd": "npm test", "status": "passed", "skipped": 2}, {"cmd": "playtest-bot", "status": "unrun"}]})
    m = mandate.active(ctl.mandates())["Select"]
    cand, results, recs = snapshot(q, ctl, m["policy"])
    assert cand["playable"]
    h = mandate.handoff(m, cand, results, recs)
    assert h["sha"] == C and h["artifacts"] == ["https://builds.example/northwind-c.zip"] and h["branch"] == "fm/3/g2"
    assert h["launch"].startswith("Open Northwind.exe") and h["walkthrough"] == ["Sign in", "Create a character", "Open Mail"]
    assert h["criteria"] == ["Mail does not steal focus"] and h["reviews"] == [{"role": "gameplay", "verdict": "pass", "by": "ann"}]
    assert "Audio is placeholder" in h["known_gaps"]                                    # declared by the owner
    assert any("1 failed attempt(s) before this build" in g for g in h["known_gaps"])    # preserved, not hidden
    assert "check not run: playtest-bot" in h["known_gaps"] and "2 test(s) skipped by: npm test" in h["known_gaps"]


def test_the_handoff_is_published_once_per_commit_and_alerts_once(env):
    cfg, q, ctl, w = world(env)
    package(ctl)
    issues = q.list("acme/app")
    w._load_mandates()
    w._publish_handoffs(issues)
    w._publish_handoffs(issues)                                                         # a second pass changes nothing
    assert [h["sha"] for h in ctl.handoffs()] == [C] and len(w._handoffs_now) == 1
    events = Notifier(cfg, ctl).events([], [], {}, {}, handoffs=w._handoffs_now)
    assert [e[0] for e in events] == ["build"] and events[0][1] == f"build:Select:{C}"
    text = events[0][2]
    assert "Playable build ready: Select" in text and C in text and "northwind-c.zip" in text
    assert "Sign in → Create a character → Open Mail" in text and "Audio is placeholder" in text and "work feedback" in text

    verified(ctl, HEAD, D, gen=2, inputs=ctl.task(HEAD)["inputs"])                      # a new commit: the package is out of date
    w._load_mandates()
    w._publish_handoffs(q.list("acme/app"))
    assert w._handoffs_now == [] and [h["sha"] for h in ctl.handoffs()] == [C]


def test_feedback_becomes_a_chained_correction_and_a_replacement_build(env, monkeypatch):
    cfg, q, ctl, w = world(env)
    package(ctl)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.accept.identity", lambda cfg: "sam")
    cli.cmd_feedback(type("A", (), {"milestone": "Select", "text": "Mail steals focus"})())
    cli.cmd_feedback(type("A", (), {"milestone": "Select", "text": "The action bar is unreadable"})())   # queued behind the first
    fixes = [(i.number, parse_card(i.body)) for i in q.list("acme/app") if parse_card(i.body).fixes]
    assert [(n, c.fixes) for n, c in fixes] == [(5, 3), (6, 5)]                         # each builds on the previous head
    assert all(i.state == "ready" for i in q.list("acme/app") if i.number in (5, 6))
    notes = ctl.feedback("Select")
    assert [(e["text"], e["correction"]) for e in notes] == [("Mail steals focus", "acme/app#5"),
                                                            ("The action bar is unreadable", "acme/app#6")]
    # the second fix waits for the first to produce a verified commit
    issue6 = q.get("acme/app", 6)
    assert w._waiting_for(issue6, parse_card(issue6.body)).startswith("Waiting for #5")
    verified(ctl, "acme/app#5", D, inputs={HEAD: state.pin(ctl.task(HEAD))})
    assert w._waiting_for(issue6, parse_card(issue6.body)) == ""                          # released, built on D


def test_feedback_is_kept_even_when_the_correction_limit_is_reached(env, monkeypatch):
    cfg, q, ctl, w = world(env, max_corrections=0)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.accept.identity", lambda cfg: "sam")
    cli.cmd_feedback(type("A", (), {"milestone": "Select", "text": "Settings tab order is wrong"})())
    e = ctl.feedback("Select")[0]
    assert e["correction"] is None and "0-correction limit" in e["refused"]
    with pytest.raises(SystemExit):
        cli.cmd_feedback(type("A", (), {"milestone": "No mandate here", "text": "x"})())


def test_launch_steps_are_pinned_with_the_mandate(env):
    cfg, q, ctl, w = world(env)
    m = ctl.mandates()[0]
    write_json(ctl.root / mandate.rel("Select"), {**m, "handoff": {**m["handoff"], "launch": "run this other thing"}})
    assert mandate.active(ctl.mandates()) == {}                                          # edited after approval: not honoured


def test_the_dashboard_shows_the_build_who_has_the_next_move_and_the_feedback(env, monkeypatch):
    cfg, q, ctl, w = world(env)
    package(ctl)
    w._load_mandates()
    w._publish_handoffs(q.list("acme/app"))
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.accept.identity", lambda cfg: "sam")
    st = build_state(cfg, q, ctl)
    row = next(m for m in st["production"]["milestones"] if m["name"] == "Select")
    assert row["handoff"]["current"] and row["handoff"]["sha"] == C and st["needs_you"]["build"] == [{"milestone": "Select", "sha": C}]
    owners = {t["key"]: t["owner"] for t in st["tasks"]}
    assert owners[HEAD] == "you (playthrough)" and owners["acme/app#2"] == "Workcard (feeds the candidate)"
    assert st["needs_you"]["review_count"] == 0                                         # the parts are not review items
    cli.cmd_feedback(type("A", (), {"milestone": "Select", "text": "Mail steals focus"})())
    st = build_state(cfg, q, ctl)
    row = next(m for m in st["production"]["milestones"] if m["name"] == "Select")
    assert row["feedback"][0]["correction"] == "acme/app#5" and row["candidate"]["head"] == "acme/app#5"
    assert not row["handoff"]["current"]                                                 # the old build is marked as earlier
    assert {t["key"]: t["owner"] for t in st["tasks"]}["acme/app#5"] == "next free worker"


def test_handoffs_are_listed_oldest_first_whatever_their_commit_names_sort_like(env):
    cfg, q, ctl, w = world(env)
    write_json(ctl.root / "handoffs/select" / ("f" * 40 + ".json"), {"milestone": "Select", "sha": "f" * 40, "at": "2026-11-04T10:00:00.000001"})
    write_json(ctl.root / "handoffs/select" / ("0" * 40 + ".json"), {"milestone": "Select", "sha": "0" * 40, "at": "2026-11-04T10:00:00.000002"})
    assert [h["sha"][0] for h in ctl.handoffs()] == ["f", "0"]                          # by time, not by file name

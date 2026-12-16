"""Integrator and candidate: merge pinned revisions, keep failure history, retry and correct inside the mandate."""
import subprocess
import sys

import pytest

from workcard import approval, mandate, state
from workcard.config import Config, RepoCfg
from workcard.dashboard import build_state
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.worker import Running, Worker
from tests.test_studio_assets import LocalControl

A, B, C = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture
def env(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 max_cpu_percent=101, min_free_ram_gb=0)
    for d in ("claims", "locks", "tasks"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    card = lambda goal, **kw: render_body(TaskCard(goal=goal, acceptance=["true"], milestone="Select", **kw))
    q.create("acme/app", "Character screen", card("build the character screen"), ["fm:proposed"])    # 1
    q.create("acme/app", "Settings screen", card("build the settings screen"), ["fm:proposed"])        # 2
    q.create("acme/app", "Integrate UI", card("integrate both screens", integrates=[1, 2]), ["fm:proposed"])   # 3
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def approve(env, **policy):
    cfg, q, ctl, _ = env
    return mandate.approve(q, ctl, cfg, "Select", "owner@lap1", **policy)


def set_task(ctl, key, **fields):
    rec = state.read(ctl.root, key)
    rec.update(fields)
    state.write(ctl.root, rec)


def verified(ctl, key, sha, gen=1, **extra):
    set_task(ctl, key, state="verified", generation=gen, verified={"sha": sha, "run_id": f"r{gen}"}, **extra)


# -- integrating pinned revisions in a real git worktree ----------------------------------------------------
def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_repo(tmp_path):
    repo = tmp_path / "wt"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "shared.txt").write_text("one\ntwo\nthree\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    shas = {}
    for name, files in (("a", {"screen_a.txt": "A\n"}), ("b", {"screen_b.txt": "B\n"}),
                        ("c", {"shared.txt": "one\nCHANGED\nthree\n"}), ("d", {"shared.txt": "one\nOTHER\nthree\n"})):
        git(repo, "checkout", "-q", "-b", name, "main")
        for f, text in files.items():
            (repo / f).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", name)
        shas[name] = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return repo, shas


def integrator_run(env, tmp_path, picks):
    cfg, q, ctl, w = env
    repo, shas = make_repo(tmp_path)
    issue = q.get("acme/app", 3)
    card = TaskCard(goal="integrate the screens", acceptance=["true"], integrates=[1, 2])
    r = Running(issue.key, "r9", "fake", "agent", "acme/app", [], True)
    r.inputs = {f"acme/app#{n}": {"sha": shas[name], "run_id": "r1"} for n, name in picks.items()}
    w._integrate(issue, card, r, repo)
    return repo, shas, r


def test_integrator_merges_clean_pins_and_hands_conflicts_to_the_agent(env, tmp_path):
    repo, shas, r = integrator_run(env, tmp_path, {1: "a", 2: "b"})
    assert (repo / "screen_a.txt").exists() and (repo / "screen_b.txt").exists() and r.unmerged == []
    assert "merged cleanly: acme/app#1" in r.integration and w_checks(env, repo, r) == []

    repo2, shas2, r2 = integrator_run(env, tmp_path / "second", {1: "c", 2: "d"})        # both edit the same line
    assert r2.unmerged == [("acme/app#2", shas2["d"])]
    assert f"git merge {shas2['d']}" in r2.integration and "not merged" in r2.integration
    stages = w_checks(env, repo2, r2)
    assert [s["cmd"] for s in stages] == ["all pinned revisions are merged"] and stages[0]["status"] == "failed"
    subprocess.run(["git", "merge", "--no-edit", "-q", shas2["d"]], cwd=repo2, capture_output=True)      # conflicts
    (repo2 / "shared.txt").write_text("one\nCHANGED and OTHER\nthree\n")
    git(repo2, "add", "-A")
    git(repo2, "commit", "-qm", "resolved")
    assert w_checks(env, repo2, r2) == []                                                  # both sides are in now


def w_checks(env, repo, r):
    return env[3]._integration_checks(repo, r)


def test_leftover_conflict_markers_fail_the_integration(env, tmp_path):
    repo, shas, r = integrator_run(env, tmp_path, {1: "a", 2: "b"})
    (repo / "wiring.txt").write_text("<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> other\n")
    git(repo, "add", "-A")
    assert [s["cmd"] for s in w_checks(env, repo, r)] == ["no unresolved merge conflicts"]


# -- failures are kept, shown to the next attempt, retried inside the mandate ----------------------------------
def fail(ctl, key, gen, cmd="npm run build", tail="TS2322: bad type", checks=True):
    assert ctl.claim(key, f"r{gen}", "fake") == gen
    failure = {"generation": gen, "run_id": f"r{gen}", "at": "t", "host": "lap1", "reason": None,
               "failing": [{"cmd": cmd, "status": "failed", "tail": tail}], "skipped": [{"cmd": "playtest", "status": "unrun"}]}
    ctl.submit(key, f"r{gen}", gen, None, "blocked", {"failure": failure, "failed_checks": [cmd] if checks else None})


def test_every_failure_is_kept_and_the_next_attempt_sees_the_last(env):
    cfg, q, ctl, w = env
    fail(ctl, "acme/app#3", 1)
    set_task(ctl, "acme/app#3", state="ready")
    fail(ctl, "acme/app#3", 2, tail="TS2345: other")
    rec = ctl.task("acme/app#3")
    assert [f["generation"] for f in rec["failures"]] == [1, 2] and rec["failures"][0]["failing"][0]["tail"] == "TS2322: bad type"
    assert rec["failures"][1]["skipped"] == [{"cmd": "playtest", "status": "unrun"}]               # the skip is preserved too
    context = w._retry_context(q.get("acme/app", 3))
    assert "Previous attempt failed" in context and "TS2345: other" in context and "TS2322" not in context


def test_failed_checks_are_retried_until_the_mandate_runs_out_of_attempts(env):
    cfg, q, ctl, w = env
    approve(env, max_attempts=2)
    q.set_state("acme/app", 3, "blocked")
    fail(ctl, "acme/app#3", 1)
    w._load_mandates()
    w._retry_failed_checks("Select", *w._mandates["Select"], q.list("acme/app"))
    assert ctl.task("acme/app#3")["state"] == "ready" and ctl.task("acme/app#3")["retried_by"] == "mandate:Select"
    assert q.get("acme/app", 3).state == "ready" and len(ctl.task("acme/app#3")["failures"]) == 1
    q.set_state("acme/app", 3, "blocked")
    fail(ctl, "acme/app#3", 2)                                                                     # second and last attempt
    w._load_mandates()
    w._retry_failed_checks("Select", *w._mandates["Select"], q.list("acme/app"))
    assert ctl.task("acme/app#3")["state"] == "blocked"                                            # needs a person now
    assert any(l["kind"] == "attempts" for l in w._mandates["Select"][1]["limits"])


def test_a_block_that_is_not_a_failed_check_is_left_for_a_person(env):
    cfg, q, ctl, w = env
    approve(env)
    q.set_state("acme/app", 3, "blocked")
    fail(ctl, "acme/app#3", 1, checks=False)                                                       # e.g. the agent never started
    w._load_mandates()
    w._retry_failed_checks("Select", *w._mandates["Select"], q.list("acme/app"))
    assert ctl.task("acme/app#3")["state"] == "blocked"


# -- candidate lineage, specialist reviews and scoped corrections ---------------------------------------------
def candidate_world(env, **policy):
    cfg, q, ctl, w = env
    approve(env, **policy)
    for n, sha in ((1, A), (2, B)):
        verified(ctl, f"acme/app#{n}", sha)
    verified(ctl, "acme/app#3", C, inputs={"acme/app#1": state.pin(ctl.task("acme/app#1")), "acme/app#2": state.pin(ctl.task("acme/app#2"))})
    return cfg, q, ctl, w


def active_mandate(ctl):
    return mandate.active(ctl.mandates())["Select"]


def test_a_defect_review_dispatches_a_scoped_correction_that_extends_the_candidate(env):
    cfg, q, ctl, w = candidate_world(env, reviews=["gameplay"])
    issues = q.list("acme/app")
    cand = mandate.candidate(issues, {r["key"]: r for r in ctl.tasks()}, "Select", active_mandate(ctl)["policy"])
    assert cand["head"] == "acme/app#3" and cand["sha"] == C and not cand["playable"] and cand["missing_reviews"] == ["gameplay"]

    assert ctl.add_review("acme/app#3", B, "ann", "gameplay", "pass")[0] is False            # not the verified commit: refused
    assert ctl.add_review("acme/app#3", C, "ann", "gameplay", "defect", "Mail steals focus")[0]
    key, why = mandate.correct(q, ctl, cfg, active_mandate(ctl), "acme/app#3", "Mail steals focus", "gameplay review by ann")
    assert key == "acme/app#4" and why == ""
    fix = q.get("acme/app", 4)
    card = parse_card(fix.body)
    assert fix.state == "ready" and approval.is_approved(ctl, fix)                           # approved by the mandate, not by hand
    assert card.fixes == 3 and card.milestone == "Select" and card.acceptance == parse_card(q.get("acme/app", 3).body).acceptance
    assert card.integrates == [] and "Mail steals focus" in fix.body and card.pinned_dependencies == [3]

    after = mandate.candidate(q.list("acme/app"), {r["key"]: r for r in ctl.tasks()}, "Select")
    assert after["chain"] == ["acme/app#3", "acme/app#4"] and after["head"] == "acme/app#4" and after["state"] is None   # queued, not run yet
    verified(ctl, "acme/app#4", "d" * 40, inputs={"acme/app#3": state.pin(ctl.task("acme/app#3"))})
    new = mandate.candidate(q.list("acme/app"), {r["key"]: r for r in ctl.tasks()}, "Select", active_mandate(ctl)["policy"])
    assert new["sha"] == "d" * 40 and new["missing_reviews"] == ["gameplay"]                 # the old review does not carry over


def test_a_candidate_is_playable_once_reviews_pass_and_nothing_is_stale(env):
    cfg, q, ctl, w = candidate_world(env, reviews=["gameplay"])
    policy = active_mandate(ctl)["policy"]
    state_ = lambda: mandate.candidate(q.list("acme/app"), {r["key"]: r for r in ctl.tasks()}, "Select", policy)
    assert ctl.add_review("acme/app#3", C, "ann", "gameplay", "pass")[0]
    assert state_()["playable"]
    verified(ctl, "acme/app#1", "e" * 40, gen=2)                                             # an upstream screen changed
    c = state_()
    assert not c["playable"] and c["stale"][0]["key"] == "acme/app#1"


def test_corrections_stop_at_the_limit(env):
    cfg, q, ctl, w = candidate_world(env, max_corrections=1)
    m = active_mandate(ctl)
    assert mandate.correct(q, ctl, cfg, m, "acme/app#3", "first problem", "owner")[0] == "acme/app#4"
    key, why = mandate.correct(q, ctl, cfg, m, "acme/app#4", "second problem", "owner")
    assert key is None and "1-correction limit" in why
    assert mandate.correct(q, ctl, cfg, m, "acme/app#3", "wrong head", "owner")[0] is None  # #3 is no longer the head


def test_dashboard_shows_the_candidate_failures_and_reviews(env):
    cfg, q, ctl, w = candidate_world(env, reviews=["gameplay"])
    ctl.add_review("acme/app#3", C, "ann", "gameplay", "defect", "Mail steals focus")
    set_task(ctl, "acme/app#1", failures=[{"generation": 1, "host": "lap2", "reason": None,
             "failing": [{"cmd": "npm test", "status": "failed", "tail": "boom"}], "skipped": [{"cmd": "x", "status": "unrun"}]}])
    st = build_state(cfg, q, ctl)
    row = next(m for m in st["production"]["milestones"] if m["name"] == "Select")
    assert row["candidate"]["head"] == "acme/app#3" and row["candidate"]["open_defects"][0]["role"] == "gameplay"
    assert not row["candidate"]["playable"]
    task = {t["key"]: t for t in st["tasks"]}
    assert task["acme/app#1"]["failures"][0]["failing"][0]["tail"] == "boom"
    assert task["acme/app#3"]["reviews"][0]["verdict"] == "defect"

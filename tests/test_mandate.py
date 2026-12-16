"""Milestone mandate: one approval for a milestone, enforced limits, automatic rebuild of stale work."""
import sys

import pytest

from workcard import approval, mandate, state
from workcard.config import Config, RepoCfg
from workcard.dashboard import build_state
from workcard.notify import Notifier
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import write_json
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

UP, DOWN = "acme/app#1", "acme/app#2"
A, B = "a" * 40, "b" * 40


@pytest.fixture
def env(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 max_cpu_percent=101, min_free_ram_gb=0)
    for d in ("claims", "locks", "tasks"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    card = lambda title, **kw: render_body(TaskCard(goal=f"{title} for the screen", acceptance=["true"], milestone="Select", **kw))
    q.create("acme/app", "Character screen", card("build the screen"), ["fm:proposed"])
    q.create("acme/app", "Wiring", card("wire the screen", after=[1]), ["fm:proposed"])
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def approve(env, **policy):
    cfg, q, ctl, _ = env
    return mandate.approve(q, ctl, cfg, "Select", "owner@lap1", criteria=["Mail does not steal focus"], **policy)


def verified(ctl, key, sha, gen=1, **extra):
    rec = state.read(ctl.root, key)
    rec.update(state="verified", generation=gen, verified={"sha": sha, "run_id": f"r{gen}"}, **extra)
    state.write(ctl.root, rec)


def test_one_approval_pins_and_releases_the_whole_milestone(env):
    cfg, q, ctl, _ = env
    out = approve(env, max_usd=20)
    assert out["released"] == [UP, DOWN] and q.get("acme/app", 1).state == "ready"
    assert all(approval.is_approved(ctl, q.get("acme/app", n)) for n in (1, 2))        # per-card pins, via the mandate
    m = ctl.mandates()[0]
    assert m["policy"] == {"max_attempts": 3, "max_usd": 20, "vendors": None, "auto_rebuild": True,
                            "max_corrections": 5, "reviews": []}
    assert m["criteria"] == ["Mail does not steal focus"] and mandate.intact(m) and "Select" in mandate.active([m])
    with pytest.raises(ValueError):
        mandate.approve(q, ctl, cfg, "No such milestone", "owner")
    # editing a card afterwards un-approves just that card: the digest no longer matches
    i = q.get("acme/app", 2)
    i.body = i.body.replace("wire the screen", "wire everything")
    q._save(i)
    assert not approval.is_approved(ctl, q.get("acme/app", 2)) and approval.is_approved(ctl, q.get("acme/app", 1))


def test_a_tampered_or_revoked_mandate_is_not_honoured(env):
    cfg, q, ctl, _ = env
    approve(env, max_usd=20)
    path = ctl.root / mandate.rel("Select")
    m = ctl.mandates()[0]
    write_json(path, {**m, "policy": {**m["policy"], "max_usd": 9999}})              # edited without re-approving
    assert mandate.active(ctl.mandates()) == {}
    write_json(path, m)
    assert "Select" in mandate.active(ctl.mandates())
    assert ctl.revoke_mandate("Select", "owner") and mandate.active(ctl.mandates()) == {}


def test_limits_stop_new_runs_and_say_why(env):
    cfg, q, ctl, w = env
    approve(env, max_usd=20, max_attempts=2, vendors=["codex"])
    w._why_now = {}
    spend = ({}, {})
    write_json(ctl.root / "runs/acme__app/1/r1/result.json", {"key": UP, "run_id": "r1", "cost_usd": 25.0})
    w._load_mandates()
    assert not w._try_start(q.get("acme/app", 1), spend)
    assert "spend $25.00 reached the $20 limit" in w._why_now[UP] and "your decision is needed" in w._why_now[UP]
    assert w._mandates["Select"][1]["limits"][0]["kind"] == "spend"

    write_json(ctl.root / "runs/acme__app/1/r1/result.json", {"key": UP, "run_id": "r1", "cost_usd": 1.0})
    rec = state.read(ctl.root, UP)
    rec.update(state="blocked", generation=2)
    state.write(ctl.root, rec)
    w._load_mandates()
    assert not w._try_start(q.get("acme/app", 1), spend) and "used its 2 attempts" in w._why_now[UP]

    card = TaskCard(goal="build the screen now", acceptance=["true"])           # an agent the mandate does not allow
    assert w.match(card, {}, {}, allowed=["codex"]) is None and "only allows codex" in w._match_reason
    assert w.match(card, {}, {}, allowed=["fake"]) == ("fake", "agent")


def stale_world(env, **policy):
    cfg, q, ctl, w = env
    approve(env, **policy)
    verified(ctl, UP, A)
    verified(ctl, DOWN, "c" * 40, inputs={UP: state.pin(ctl.task(UP))})
    for n in (1, 2):
        q.set_state("acme/app", n, "verified")
    verified(ctl, UP, B, gen=2)                                                  # upstream re-verified elsewhere
    return cfg, q, ctl, w


def run_pass(w, q):
    w._load_mandates()
    w._auto_rebuild(q.list("acme/app"))


def test_stale_work_is_rebuilt_automatically_within_the_mandate(env):
    cfg, q, ctl, w = stale_world(env)
    run_pass(w, q)
    assert ctl.task(DOWN)["state"] == "ready" and q.get("acme/app", 2).state == "ready"
    assert ctl.task(DOWN)["rebuilt_by"] == "mandate:Select" and ctl.task(UP)["state"] == "verified"
    assert approval.is_approved(ctl, q.get("acme/app", 2))                       # still the approved text


@pytest.mark.parametrize("why", ["attempts used", "upstream being redone", "auto-rebuild off"])
def test_stale_work_is_left_alone_when_the_mandate_says_stop(env, why):
    cfg, q, ctl, w = stale_world(env, auto_rebuild=(why != "auto-rebuild off") or False)
    if why == "attempts used":
        verified(ctl, DOWN, "c" * 40, gen=3, inputs={UP: {"sha": A, "run_id": "r1"}})
    if why == "upstream being redone":
        rec = state.read(ctl.root, UP)
        rec.update(state="claimed")
        state.write(ctl.root, rec)
    run_pass(w, q)
    assert ctl.task(DOWN)["state"] == "verified" and q.get("acme/app", 2).state == "verified"
    if why == "attempts used":
        assert any(l["kind"] == "attempts" and l["key"] == DOWN for l in w._mandates["Select"][1]["limits"])


def test_only_verified_work_can_be_rebuilt(env):
    cfg, q, ctl, w = stale_world(env)
    assert not ctl.rebuild_stale(UP, "x")                                       # nothing stale upstream
    ctl.accept(DOWN, "c" * 40, "lead")
    assert not ctl.rebuild_stale(DOWN, "x") and ctl.task(DOWN)["state"] == "accepted"   # accepted: needs a correction


def test_limit_reached_alerts_the_owner_and_shows_on_the_dashboard(env):
    cfg, q, ctl, w = env
    approve(env, max_usd=10)
    write_json(ctl.root / "runs/acme__app/1/r1/result.json", {"key": UP, "run_id": "r1", "cost_usd": 12.5, "ok": True})
    st = build_state(cfg, q, ctl)
    row = next(m for m in st["production"]["milestones"] if m["name"] == "Select")
    assert row["mandate"]["usd_used"] == 12.5 and row["mandate"]["limits"][0]["kind"] == "spend"
    assert st["needs_you"]["mandate"][0]["milestone"] == "Select"
    w._load_mandates()
    hits = [{"milestone": n, "limits": s["limits"]} for n, (_, s) in w._mandates.items() if s["limits"]]
    events = Notifier(cfg, ctl).events([], [], {}, {}, mandates=hits)
    assert [e[0] for e in events] == ["mandate"] and "reached the $10 limit" in events[0][2]


def test_a_milestone_with_unapproved_cards_says_it_needs_a_mandate(env):
    cfg, q, ctl, _ = env
    row = next(m for m in build_state(cfg, q, ctl)["production"]["milestones"] if m["name"] == "Select")
    assert row["awaiting_mandate"] == 2 and "mandate" not in row


def test_a_defect_on_any_mandate_card_files_a_correction_not_only_the_candidate(env):
    """2026-11-07: verified UI cards #611 and #612 got a defect and sat all night: only the candidate was corrected."""
    cfg, q, ctl, _ = env
    approve(env, max_corrections=2)
    m = mandate.active(ctl.mandates())["Select"]
    key, why = mandate.correct(q, ctl, cfg, m, UP, "the bag icon test does not bite", "independent:codex")
    assert key and not why
    fix = q.get("acme/app", int(key.split("#")[1]))
    from workcard.taskspec import parse_card
    assert parse_card(fix.body).fixes == 1 and fix.state == "ready"
    again, why = mandate.correct(q, ctl, cfg, m, UP, "same card, second defect", "independent:codex")
    assert again is None and "open correction" in why            # one open correction per card
    second, why = mandate.correct(q, ctl, cfg, m, key, "the correction has a defect", "independent:codex")
    assert second and not why                                     # a correction of the correction: depth 1 -> 2
    third, why = mandate.correct(q, ctl, cfg, m, second, "and again", "independent:codex")
    assert third is None and "limit" in why                       # depth 2 reaches max_corrections = 2


def test_an_invalid_card_on_the_board_does_not_stop_a_correction(env, monkeypatch):
    """2026-11-08: forecast.cards_for gives None for an invalid card (#198, #206, #208); correct() read `.fixes` on it and
    crashed with 'NoneType has no attribute fixes', so #690's defect filed no correction."""
    cfg, q, ctl, _ = env
    approve(env, max_corrections=2)
    m = mandate.active(ctl.mandates())["Select"]
    real = mandate.forecast.cards_for
    monkeypatch.setattr(mandate.forecast, "cards_for", lambda issues: {**real(issues), "acme/app#999": None})
    key, why = mandate.correct(q, ctl, cfg, m, UP, "the bag icon test does not bite", "independent:codex")
    assert key and not why

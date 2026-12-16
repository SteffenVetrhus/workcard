"""Seen 2026-11-09: a machine showed "0 / 2 slots" while it said all its agent slots were busy (two lead reviews
held them after their builds submitted); its "why" text lagged its slots column; codex built #881 and codex also
gave it its independent review; and dashboard words like "won't merge" and "CAPPED" read as problems when Workcard
was doing what it should (#890's fix re-run as #905, claude-managed off by a deliberate $1 cap)."""
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest

from workcard import state
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue, Issue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, now, write_json
from workcard.worker import Running, Worker
from tests.test_studio_assets import LocalControl


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="LAPTOP-DA39309G", vendors=["fake"], queue_backend="file",
                 queue_path=str(tmp_path / "q"), adapters={"fake": {"kind": "generic", "command": sys.executable}},
                 repos=[RepoCfg("acme/app")], reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0,
                 min_free_disk_gb=0, heartbeat_seconds=60)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def build(key, slot="agent", vendor="codex"):
    return Running(key, f"run-{key[-3:]}", vendor, slot, "acme/app", [], True)


def heartbeat_info(w):
    seen = {}
    w.control.heartbeat = lambda runs, info: seen.update(info) or set()
    w._run_schedules = lambda: None
    w._last_hb_write -= 61                          # a changed record is pushed once the change window has passed (2026-11-25)
    w.heartbeat()
    return seen


# -- 1. every slot user is reported, with its kind and card --------------------------------------------------------
def test_the_heartbeat_reports_reviews_that_hold_a_slot_after_their_build_submitted(world):
    cfg, q, ctl, w = world
    w.running["acme/app#854"] = build("acme/app#854")
    w.running["acme/app#898"] = build("acme/app#898")
    with w._reviewing("acme/app#898", "lead review", "codex"):
        users = heartbeat_info(w)["slot_users"]
        assert not w._slot_free("agent")                              # both slots are busy, as the worker said
    assert sorted((u["key"], u["kind"], u["slot"]) for u in users) == [
        ("acme/app#854", "build", "agent"), ("acme/app#898", "lead review", "agent")]


def test_a_review_the_reconciler_runs_outside_a_build_is_a_slot_user_too(world):
    cfg, q, ctl, w = world
    with w._reviewing("acme/app#881", "independent review", "codex"):
        (u,) = heartbeat_info(w)["slot_users"]
        assert (u["key"], u["kind"], u["vendor"]) == ("acme/app#881", "independent review", "codex")
    assert heartbeat_info(w)["slot_users"] == []


def test_the_dashboard_and_fm_status_count_slot_users_not_claims(world):
    from workcard.board import status_lines
    from workcard.dashboard import build_state
    cfg, q, ctl, w = world
    write_json(cfg.control_dir / "workers" / "LAPTOP-DA39309G.json", {
        "host": "LAPTOP-DA39309G", "vendors": ["codex"], "slots": {"agent": 2}, "heartbeat": iso(),
        "running": ["acme/app#854", "acme/app#898"],
        "slot_users": [{"key": "acme/app#854", "kind": "build", "slot": "agent", "vendor": "codex"},
                       {"key": "acme/app#898", "kind": "lead review", "slot": "agent", "vendor": "codex"}]})
    (wk,) = build_state(cfg, q, ctl)["workers"]                      # no claim: both builds already submitted
    assert wk["agent_slots_used"] == 2
    assert wk["slots_text"] == "2 / 2: #854 build, #898 lead review"
    assert [u["kind"] for u in wk["slot_users"]] == ["build", "lead review"]
    line = next(l for l in status_lines(cfg, q, ctl) if "LAPTOP-DA39309G" in l)
    assert "slots=2 / 2: #854 build, #898 lead review" in line


def test_review_slots_let_a_review_give_its_agent_slot_back_to_builds(world):
    cfg, q, ctl, w = world
    cfg.slots["agent"] = 2
    w.running["acme/app#1"] = build("acme/app#1")
    w.running["acme/app#2"] = build("acme/app#2")
    with w._reviewing("acme/app#1", "lead review", "codex"):          # default: no review slots, today's behaviour
        assert not w._slot_free("agent")
    cfg.slots["review"] = 1
    with w._reviewing("acme/app#1", "lead review", "codex"):
        assert w._slot_free("agent")                                  # a build may start in the slot it gave back
        users = {u["key"]: u["slot"] for u in heartbeat_info(w)["slot_users"]}
        assert users == {"acme/app#1": "review", "acme/app#2": "agent"}
        with w._reviewing("acme/app#2", "independent review", "codex"):
            users = {u["key"]: u["slot"] for u in heartbeat_info(w)["slot_users"]}
            assert users["acme/app#2"] == "agent"                      # the one review slot is taken: it keeps its own
    assert w.running["acme/app#1"].review_slot                        # never handed back: no overcommit while finishing


# -- 2. the why snapshot carries its time ------------------------------------------------------------------------
def test_the_why_snapshot_is_stamped_and_its_age_is_shown(world):
    from workcard.dashboard import build_state
    from workcard.why import explain
    cfg, q, ctl, w = world
    w.tick()
    assert w._why_at and heartbeat_info(w)["why_at"] == w._why_at
    n = q.create("acme/app", "Quest", render_body(TaskCard(goal="write a quest", acceptance=["true"])), ["fm:ready"])
    key = f"acme/app#{n}"
    write_json(cfg.control_dir / "workers" / "LAPTOP-DA39309G.json", {
        "host": "LAPTOP-DA39309G", "vendors": ["codex"], "slots": {"agent": 2}, "heartbeat": iso(), "slot_users": [],
        "why_at": iso(now() - timedelta(minutes=2, seconds=5)),
        "idle": "1 ready task(s) not started. First: All agent slots on this machine are busy.",
        "why": {key: "All agent slots on this machine are busy."}})
    (wk,) = build_state(cfg, q, ctl)["workers"]
    assert wk["why_age"] == "as of 2 min ago"
    lines = explain(cfg, q, ctl, key)
    assert any("All agent slots on this machine are busy. (as of 2 min ago)" in l for l in lines)


# -- 3. an independent review prefers another vendor than the builder ---------------------------------------------
def fake_adapters(w, **families):
    w.adapters = {v: SimpleNamespace(family=f, remote=(f == "cloud")) for v, f in families.items()}


def test_an_independent_review_goes_to_another_vendor_than_the_one_that_built_it(world):
    cfg, q, ctl, w = world
    cfg.reviews = {"independent": {"vendor": "codex"}, "mechanical": {"vendor": "codex"}}
    fake_adapters(w, codex="codex", claude="claude")
    assert w._review_vendor("independent", "codex") == ("claude", False)          # #881: codex built it
    assert w._review_vendor("independent", "claude") == ("codex", False)
    assert w._review_vendor("mechanical", "codex") == ("codex", True)             # other roles keep their vendor
    fake_adapters(w, codex="codex", **{"claude-managed": "cloud"})
    assert w._review_vendor("independent", "codex") == ("codex", True)            # a paid cloud vendor is not guessed
    cfg.reviews["independent"]["fallback"] = ["claude-managed"]
    w.adapters["claude-managed"].ask = lambda *a, **k: None
    assert w._review_vendor("independent", "codex") == ("claude-managed", False)  # unless fallback names it


def test_the_dispatched_review_runs_on_the_other_vendor(world, tmp_path):
    cfg, q, ctl, w = world
    cfg.reviews = {"independent": {"vendor": "codex"}}
    fake_adapters(w, codex="codex", claude="claude")
    seen = {}
    w._review_checkout = lambda *a: tmp_path
    w._drop_review_checkout = lambda *a: None
    w._role_review_in = lambda role, issue, card, team, wt, result, vendor, adapter, same_vendor=False, stand_in="": \
        seen.update(vendor=vendor, same=same_vendor)
    issue = Issue("acme/app", 881, "t", "", ["fm:verified"])
    w._role_review("independent", issue, TaskCard(goal="build something", acceptance=["true"]), None, None,
                   {"vendor": "codex", "tested_sha": "a" * 40, "base_sha": "b" * 40})
    assert seen == {"vendor": "claude", "same": False}


def test_a_same_vendor_review_is_recorded_and_shown_on_the_desk_and_in_fm_why(world):
    from workcard.dashboard import _desk_row
    from workcard.why import explain
    cfg, q, ctl, w = world
    n = q.create("acme/app", "t", render_body(TaskCard(goal="build something", acceptance=["true"])), ["fm:verified"])
    key, sha = f"acme/app#{n}", "c" * 40
    rec = state.read(ctl.root, key)
    rec.update(state="verified", generation=1, verified={"sha": sha, "run_id": "r1", "generation": 1})
    state.write(ctl.root, rec)
    ok, _ = ctl.add_review(key, sha, "independent:codex", "independent", "pass", "fine",
                           extra={"same_vendor": True, "built_by": "codex"})
    assert ok
    rec = ctl.task(key)
    assert rec["reviews"][-1]["same_vendor"] is True and rec["reviews"][-1]["built_by"] == "codex"
    row = _desk_row(q.get("acme/app", n), rec, {"why": "x"}, None)
    assert any(r.startswith("same-vendor review: independent by independent:codex") for r in row["reasons"])
    assert any("same-vendor review" in l for l in explain(cfg, q, ctl, key))


# -- 4. plain words for what happens next -------------------------------------------------------------------------
def test_a_merge_fix_re_run_says_what_happens_next_instead_of_wont_merge():
    from workcard.dashboard import _merge_row
    i = Issue("o/r", 890, "quest", "", ["fm:accepted"])
    rec = {"key": "o/r#890", "state": "accepted", "accepted": {"sha": "b" * 40},
           "merge_failure": {"kind": "conflict", "detail": "conflicts with main in: a.txt", "fix": "o/r#899"}}
    recs = {"o/r#899": {"state": "cancelled"}, "o/r#905": {"state": "claimed"}}
    row = _merge_row(i, rec, None, recs, {"o/r#890": "o/r#905"})
    assert row["kind"] == "merging" and row["why"].startswith("re-running on the new main as #905")
    rec["merge_failure"]["needs_person"] = "rebased 3 times and still does not merge (max_rebases 3)"
    assert _merge_row(i, rec, None, recs, {})["kind"] == "merge"      # only this one is a problem


def test_a_deliberate_cap_nothing_waits_on_is_information_not_a_warning(world):
    from workcard.board import spend_month_line
    from workcard.dashboard import build_state
    cfg, q, ctl, w = world
    cfg.monthly_usd = {"claude-managed": 1.0}
    cfg.adapters["claude-managed"] = {"kind": "managed"}
    write_json(cfg.control_dir / "spend" / now().strftime("%Y-%m-%d") / "lap.json",
               {"claude-managed": {"tokens": 10, "usd": 1.0}})
    write_json(cfg.control_dir / "workers" / "LAPTOP-DA39309G.json", {
        "host": "LAPTOP-DA39309G", "vendors": ["codex", "claude"], "slots": {"agent": 2}, "heartbeat": iso()})
    q.create("acme/app", "any agent", render_body(TaskCard(goal="any agent may do it", acceptance=["true"])), ["fm:ready"])
    st = build_state(cfg, q, ctl)
    assert st["needs_you"]["near_cap"] == []
    (info,) = st["needs_you"]["cap_info"]
    assert info["note"] == "claude-managed: cloud worker off by your cap, nothing waits on it"
    (v,) = st["cloud"]["vendors"]
    assert v["cap_intended"] and "nothing waits on it" in v["cap_note"]
    assert "CAPPED" not in spend_month_line(cfg, {"claude-managed": 1.0})
    q.create("acme/app", "managed only", render_body(TaskCard(goal="only the cloud may do it", acceptance=["true"],
                                                              requires={"agent": "claude-managed"})), ["fm:ready"])
    st = build_state(cfg, q, ctl)
    (c,) = st["needs_you"]["near_cap"]                                # now a card waits on it: a real warning
    assert c["vendor"] == "claude-managed" and c["waiting"] == ["acme/app#2"]

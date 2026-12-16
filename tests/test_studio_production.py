"""Game-studio round, part 2: priorities, critical path, freezes, forecast, costs, burn-up history."""
from datetime import date


from workcard import forecast
from workcard.config import Config
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body


def tree(tmp_path):
    """#1 slice epic -> #2 validators (P2), #3 quest (needs #2), #4 boss (needs #3), #5 polish (P1, alone), #6 done."""
    q = FileQueue(tmp_path / "q")
    mk = lambda t, **c: q.create("acme/game", t, render_body(TaskCard(**c)), ["fm:ready"])
    S = dict(size="S", acceptance=["true"])
    mk("Vertical slice", goal="ship the vertical slice", size="epic", milestone="Vertical slice")
    mk("Validators", goal="zone validators exist", parent=1, milestone="Vertical slice", **S)
    mk("Quest", goal="the first quest works", parent=1, depends_on=[2], milestone="Vertical slice", **S)
    mk("Boss", goal="the boss fight works", parent=1, depends_on=[3], milestone="Vertical slice", **{**S, "size": "M"})
    mk("Polish", goal="menu polish is done", parent=1, priority="P1", milestone="Vertical slice", **S)
    mk("Old", goal="an old finished task", parent=1, milestone="Vertical slice", **S)
    q.set_state("acme/game", 6, "done")
    return q


def test_order_by_priority_then_what_waits_then_age(tmp_path):
    q = tree(tmp_path)
    issues = q.list("acme/game")
    ready = [i for i in issues if i.state == "ready" and i.number != 1]
    assert [i.number for i in forecast.order(ready, issues)] == [5, 2, 3, 4]    # P1 first, then #2 (2 waiting), #3 (1)
    assert forecast.dependents_weight(issues)["acme/game#2"] == 2


def test_critical_path_and_counts(tmp_path):
    issues = tree(tmp_path).list("acme/game")
    assert [r["key"] for r in forecast.critical_path(issues)] == ["acme/game#2", "acme/game#3"]
    assert forecast.milestone_counts(issues) == {"Vertical slice": {"scope": 5, "done": 1}}


def test_freeze_lets_only_p0_and_hotfixes_through():
    cfg = Config(home=None, milestones=[{"name": "Alpha", "due": "2026-12-15", "freeze": date(2026, 12, 8)}])
    before, after = date(2026, 12, 7), date(2026, 12, 8)
    normal = TaskCard(goal="normal feature work", acceptance=["x"], milestone="Alpha")
    assert not forecast.frozen(cfg, normal, before) and forecast.frozen(cfg, normal, after)
    assert not forecast.frozen(cfg, TaskCard(goal="urgent crash fix", acceptance=["x"], milestone="Alpha", priority="P0"), after)
    assert not forecast.frozen(cfg, TaskCard(goal="hotfix for save data", acceptance=["x"], milestone="Alpha", hotfix=True), after)
    assert not forecast.frozen(cfg, TaskCard(goal="no milestone at all", acceptance=["x"]), after)


def test_frozen_card_is_not_started(tmp_path):
    from workcard import approval
    from tests.test_safety import offline_worker
    w, q = offline_worker(tmp_path, milestones=[{"name": "Alpha", "freeze": "2000-01-01"}])
    n = q.create("acme/app", "late feature", render_body(TaskCard(goal="a late feature idea", acceptance=["true"],
                                                                  milestone="Alpha")), ["fm:ready"])
    approval.record(w.control, [q.get("acme/app", n)], "t")
    assert not w._try_start(q.get("acme/app", n), ({}, {}))
    assert w.control.claim_calls == []


def test_forecast_from_past_durations(tmp_path):
    issues = tree(tmp_path).list("acme/game")
    results = [{"ok": True, "size": "S", "usage": {"minutes": 60}}] * 5 + [{"ok": True, "size": "M", "usage": {"minutes": 240}}] * 5
    cfg = Config(home=None, milestones=[{"name": "Vertical slice", "due": "2026-11-02"}], forecast={"hours_per_day": 1})
    (m,) = forecast.forecast(cfg, issues, results, capacity=1, today=date(2026, 11, 1), seed=1)
    # remaining: 3 x S (60 min) + 1 x M (240 min) = 420 min = 7 working hours at 1 h/day -> 7 days
    assert (m["remaining"], m["p50"], m["p85"]) == (4, "2026-11-08", "2026-11-08")
    assert m["status"] == "late" and (m["done"], m["scope"]) == (1, 5)
    cfg.milestones[0]["due"] = "2026-12-01"
    assert forecast.forecast(cfg, issues, results, capacity=1, today=date(2026, 11, 1), seed=1)[0]["status"] == "on track"
    (fast,) = forecast.forecast(cfg, issues, results, capacity=7, today=date(2026, 11, 1), seed=1)
    assert fast["p50"] == "2026-11-02"                                           # 7 slots: one day


def test_costs_roll_up_to_feature_and_milestone(tmp_path):
    issues = tree(tmp_path).list("acme/game")
    results = [{"key": "acme/game#2", "ok": True, "cost_usd": 1.25, "usage": {"tokens": 1000}},
               {"key": "acme/game#3", "ok": False, "cost_usd": 0.75, "usage": {"tokens": 500}},
               {"key": "acme/game#99", "ok": True, "cost_usd": 2.0, "usage": {"tokens": 10}}]
    c = forecast.costs(issues, results)
    slice_row = next(r for r in c["by_feature"] if r["name"] == "acme/game#1")
    assert (slice_row["usd"], slice_row["tokens"], slice_row["runs"], slice_row["passed"]) == (2.0, 1500, 2, 1)
    assert slice_row["title"] == "Vertical slice"
    assert {r["name"] for r in c["by_milestone"]} == {"Vertical slice", forecast.NO_MILESTONE}


def test_history_has_a_single_writer(tmp_path):
    from tests.test_studio_assets import LocalControl
    ctl = LocalControl(Config(home=tmp_path / "h", host="a"))
    assert ctl.write_once("history/2026-11-01.json", {"n": 1})
    assert not ctl.write_once("history/2026-11-01.json", {"n": 2})
    assert ctl.history() == [{"n": 1}]

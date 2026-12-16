"""2026-11-25, the dashboard with less noise: finished milestones folded away, lanes, corrections counted under the card
they correct, honest slot counts, and a board that follows team.toml. Each test is one item of that change."""
from datetime import timedelta

from workcard import config, forecast, mandate, studio
from workcard.dashboard import _build_view, build_state
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, now, write_json
from tests.test_dashboard import LocalControl, world  # noqa: F401  (fixture)


def add(q, title, state, **kw):
    kw.setdefault("acceptance", ["pytest -q"])
    kw.setdefault("size", "S")
    kw.setdefault("goal", f"write the {title.lower()} thing")
    return q.create("acme/app", title, render_body(TaskCard(**kw)), [f"fm:{state}"])


def milestone(st, name):
    return next(m for m in st["production"]["milestones"] if m["name"] == name)


# -- 1, 14: finished milestones and lanes ---------------------------------------------------------------------------
def test_a_milestone_with_no_open_cards_is_finished_and_has_no_forecast(world):
    cfg, q, ctl = world
    add(q, "Kit a", "merged", milestone="Kit")
    add(q, "Kit b", "merged", milestone="Kit")
    add(q, "Kit dropped", "cancelled", milestone="Kit")        # used to count as remaining work: "forecast 2026-11-26"
    add(q, "Slice a", "ready", milestone="Slice")
    st = build_state(cfg, q, ctl)
    kit, sl = milestone(st, "Kit"), milestone(st, "Slice")
    assert (kit["finished"], kit["status"], kit["remaining"], kit["p50"], kit["p85"]) == (True, "done", 0, None, None)
    assert (sl["finished"], sl["remaining"]) == (False, 1) and sl["p50"]


def test_a_lane_has_open_cards_and_counts_but_never_a_forecast_or_a_finished_state(world):
    cfg, q, ctl = world
    cfg.lanes = ["Upkeep", "Waiting for play"]
    add(q, "Chore a", "ready", milestone="Upkeep")
    add(q, "Chore b", "merged", milestone="Upkeep")
    add(q, "Chore c", "merged", milestone="Waiting for play")   # everything done: a milestone would be "finished"
    write_json(cfg.control_dir / "history" / "2026-11-24.json",
               {"date": "2026-11-24", "milestones": {"Upkeep": {"scope": 2, "done": 1}, "Slice": {"scope": 1, "done": 0}}})
    st = build_state(cfg, q, ctl)
    up, waiting = milestone(st, "Upkeep"), milestone(st, "Waiting for play")
    assert (up["lane"], up["status"], up["finished"], up["p50"], up["p85"], up["due"]) == (True, "lane", False, None, None, None)
    assert (up["scope"], up["done"], up["remaining"]) == (2, 1, 1)
    assert (waiting["lane"], waiting["status"], waiting["finished"]) == (True, "lane", False)
    assert "Upkeep" not in st["production"]["burnup"] and "Slice" in st["production"]["burnup"]


def test_lanes_is_a_reloadable_team_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "control").mkdir(parents=True)
    (tmp_path / "home" / "worker.toml").write_text('host = "w"\n', encoding="utf-8")
    team = tmp_path / "home" / "control" / "team.toml"
    team.write_text('lanes = ["Upkeep"]\n', encoding="utf-8")
    cfg = config.load()
    assert cfg.lanes == ["Upkeep"] and "lanes" in config.RELOADABLE and forecast.is_lane(cfg, "Upkeep")
    team.write_text('lanes = ["Upkeep", "Waiting"]\n', encoding="utf-8")
    assert config.reload_shared(cfg).lanes == ["Upkeep", "Waiting"]
    assert studio.problems({"lanes": ["Upkeep"]}) == [] and studio.problems({"lanes": "Upkeep"})


# -- 2: the superseded candidate panel ----------------------------------------------------------------------------
def test_an_earlier_build_is_shown_only_for_an_open_approved_milestone(world):
    cfg, q, ctl = world
    add(q, "Kit a", "merged", milestone="Kit")
    n = add(q, "Slice a", "ready", milestone="Slice")
    for ms in ("Kit", "Slice"):
        write_json(cfg.control_dir / "handoffs" / ms / "abc123.json", {"milestone": ms, "sha": "abc123", "at": iso(), "launch": ""})
    st = build_state(cfg, q, ctl)
    assert [milestone(st, m)["handoff"]["show"] for m in ("Kit", "Slice")] == [False, False]   # finished / no mandate
    pinned = {f"acme/app#{n}": "x"}
    m = {"milestone": "Slice", "by": "owner", "at": iso(), "cards": pinned, "criteria": [], "revoked": False,
         "policy": dict(mandate.DEFAULT_POLICY)}
    m["digest"] = mandate._digest(m)
    write_json(cfg.control_dir / mandate.rel("Slice"), m)
    st = build_state(cfg, q, ctl)
    assert milestone(st, "Slice")["handoff"]["show"] is True and milestone(st, "Kit")["handoff"]["show"] is False


# -- 3: feature progress ------------------------------------------------------------------------------------------
def test_features_list_only_open_work_and_never_a_correction(world):
    cfg, q, ctl = world
    old = add(q, "Old feature", "planned", size="epic", goal="ship the old feature", acceptance=[])
    add(q, "Old part", "merged", parent=old)
    gone = add(q, "Dropped feature", "cancelled", size="epic", goal="ship the dropped feature", acceptance=[])
    add(q, "Dropped part", "cancelled", parent=gone)
    # an auto-filed correction of the blocked Validator (#5), a child of the same epic: no row of its own, counts in #5's row
    add(q, "Fix the review defect on #5", "ready", parent=1, fixes=5)
    st = build_state(cfg, q, ctl)
    (f,) = st["features"]
    assert f["key"] == "acme/app#1" and "Fix the review defect on #5" not in [c["title"] for c in f["children"]]
    kids = {c["key"]: (c["done"], c["total"]) for c in f["children"]}
    assert kids["acme/app#5"] == (0, 2) and f["total"] == 6
    closed = st["features_closed"]
    assert closed["count"] == 2 and {r["title"] for r in closed["rows"]} == {"Old feature", "Dropped feature"}
    assert all("children" not in r for r in closed["rows"])


# -- 4: critical path ---------------------------------------------------------------------------------------------
def test_a_cancelled_card_is_never_on_the_critical_path(world):
    cfg, q, ctl = world
    a = add(q, "Cancelled blocker", "cancelled")
    add(q, "Waits on it", "ready", depends_on=[a])
    b = add(q, "Real blocker", "ready")
    add(q, "Waits on real", "ready", depends_on=[b])
    path = [r["key"] for r in build_state(cfg, q, ctl)["production"]["critical_path"]]
    assert path == [f"acme/app#{b}"]


# -- 5: cost by feature -------------------------------------------------------------------------------------------
def test_a_corrections_cost_rolls_into_the_card_it_corrects_and_the_top_ten_are_recent(tmp_path):
    q = FileQueue(tmp_path / "q")
    mk = lambda t, **c: q.create("acme/app", t, render_body(TaskCard(acceptance=["true"], size="S", **{"goal": f"write the {t.lower()} thing", **c})), ["fm:merged"])
    nums = [mk(f"Feature {k:02d}") for k in range(12)]
    fix = mk("Correct the first", fixes=nums[0])
    fix2 = mk("Correct the correction", fixes=fix)
    t = now()
    res = lambda n, usd, days: {"key": f"acme/app#{n}", "cost_usd": usd, "finished_at": iso(t - timedelta(days=days)), "ok": True,
                                "billing": "api", "usage": {"tokens": 10}}
    results = [res(n, 1.0 + k, 2) for k, n in enumerate(nums)] + [res(fix, 5.0, 1), res(fix2, 7.0, 1), res(nums[3], 100.0, 90)]
    c = forecast.costs(q.list("acme/app"), results, today=t)
    life = {r["name"]: r for r in c["by_feature"]}
    assert len(life) == 12 and f"acme/app#{fix}" not in life and f"acme/app#{fix2}" not in life
    assert life[f"acme/app#{nums[0]}"]["usd"] == 13.0                      # 1 + 5 + 7
    assert life[f"acme/app#{nums[3]}"]["usd"] == 104.0                     # the 90-day-old run counts in the lifetime list
    recent = c["by_feature_recent"]
    assert len(recent) == 10 and recent[0]["name"] == f"acme/app#{nums[0]}"
    assert f"acme/app#{nums[3]}" not in {r["name"] for r in recent[:1]} and recent[0]["usd"] == 13.0
    assert next(r for r in recent if r["name"] == f"acme/app#{nums[3]}")["usd"] == 4.0    # only its last 30 days


# -- 6: trends ------------------------------------------------------------------------------------------------
def test_a_series_with_only_exit_code_is_not_a_trend():
    rec = lambda **v: [{"run_id": "r1", "at": iso(), "values": v, "checks": [], "ok": True}]
    out = _build_view({"job-1385": rec(exit_code=0), "playtest": rec(frame_ms=14.0), "mixed": rec(exit_code=0, frame_ms=3.0)}, {}, {})
    assert [s["name"] for s in out["series"]] == ["mixed", "playtest"]


# -- 7: assets ------------------------------------------------------------------------------------------------
def test_the_assets_tab_says_so_when_there_are_no_assets(world):
    cfg, q, ctl = world
    st = build_state(cfg, q, ctl)
    assert st["assets"]["empty"] is True
    write_json(cfg.control_dir / "locks" / "a.json", {"repo": "acme/app", "pattern": "Assets/Scenes/Marsh.unity", "owner": "me",
                                                       "reason": "x", "expires_at": iso(now() + timedelta(hours=2))})
    assert build_state(cfg, q, ctl)["assets"]["empty"] is False


# -- 8: cloud sessions ----------------------------------------------------------------------------------------
def test_the_cloud_panel_is_one_line_when_nothing_runs_or_waits(world):
    cfg, q, ctl = world
    cfg.adapters["claude-managed"] = {"kind": "managed"}
    cfg.monthly_usd["claude-managed"] = 1
    write_json(cfg.control_dir / "spend" / now().strftime("%Y-%m-%d") / "lap1.json", {"claude-managed": {"tokens": 5, "usd": 15.36}})
    c = build_state(cfg, q, ctl)["cloud"]
    assert c["idle"] is True and c["queued"] == 0
    assert c["summary"].startswith("No cloud run is running or queued") and "$15.36" in c["summary"]
    add(q, "Cloud job", "ready", requires={"agent": "claude-managed"})
    c = build_state(cfg, q, ctl)["cloud"]
    assert c["idle"] is False and c["queued"] == 1 and c["summary"] == ""


# -- 11: shipped ----------------------------------------------------------------------------------------------
def test_cancelled_and_superseded_cards_are_not_in_the_shipped_denominator(world):
    cfg, q, ctl = world
    before = build_state(cfg, q, ctl)["kpis"]
    add(q, "Dropped", "cancelled")
    add(q, "Replaced", "superseded")
    add(q, "Shipped", "merged")
    k = build_state(cfg, q, ctl)["kpis"]
    assert (k["leaves_done"], k["leaves_total"]) == (before["leaves_done"] + 1, before["leaves_total"] + 1)


# -- 12: machine slots ----------------------------------------------------------------------------------------
def test_slots_are_never_shown_over_full(world):
    cfg, q, ctl = world
    users = [{"key": f"acme/app#{n}", "kind": k, "slot": "agent", "vendor": "claude"} for n, k in ((3, "build"), (4, "build"), (5, "lead review"))]
    users.append({"key": "acme/app#6", "kind": "lead review", "slot": "review", "vendor": "claude"})
    write_json(cfg.control_dir / "workers" / "lap1.json", {"host": "lap1", "vendors": ["claude"], "slots": {"agent": 2, "review": 1},
                                                           "heartbeat": iso(), "slot_users": users})
    w = next(x for x in build_state(cfg, q, ctl)["workers"] if x["host"] == "lap1")
    assert (w["agent_slots_used"], w["agent_slots_total"]) == (2, 2)                     # was 3 / 2
    assert (w["review_slots_used"], w["review_overflow"]) == (2, 1)                       # the review slot's, and the one beyond the agent slots


# -- 13: the team's lead --------------------------------------------------------------------------------------
def test_the_board_follows_team_toml_without_a_restart(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    (home / "control").mkdir(parents=True)
    (home / "worker.toml").write_text('host = "viewer"\n[queue]\nbackend = "file"\npath = "%s"\n[[repos]]\nname = "acme/app"\n'
                                      % str(tmp_path / "q").replace("\\", "/"), encoding="utf-8")
    team = home / "control" / "team.toml"
    team.write_text('[teams.game]\ntitle = "Game"\nlead = "claude"\naccept = "low"\n', encoding="utf-8")
    cfg = config.load()
    q, ctl = FileQueue(cfg.queue_path), LocalControl(cfg)
    lead = lambda: next(t for t in build_state(cfg, q, ctl)["studio"]["teams"] if t["id"] == "game")["lead"]
    assert lead() == "claude"
    team.write_text('[teams.game]\ntitle = "Game"\nlead = "codex"\naccept = "low"\n', encoding="utf-8")
    assert lead() == "codex"                                  # the dashboard read team.toml once, at start, before this


# -- 15: corrections inherit the milestone ----------------------------------------------------------------------
def test_a_correction_counts_under_the_milestone_of_the_card_it_corrects(world):
    cfg, q, ctl = world
    orig = add(q, "Slice a", "ready", milestone="Slice")
    fix = add(q, "Fix the review defect on #%d" % orig, "ready", fixes=orig)
    fix2 = add(q, "Fix the review defect on #%d" % fix, "ready", fixes=fix)       # a correction of a correction
    issues = q.list("acme/app")
    assert forecast.cards_for(issues)[f"acme/app#{fix}"].milestone is None              # the mandates keep reading what is written
    shown = forecast.cards_for(issues, corrections=True)
    assert shown[f"acme/app#{fix}"].milestone == shown[f"acme/app#{fix2}"].milestone == "Slice"
    st = build_state(cfg, q, ctl)
    assert (milestone(st, "Slice")["scope"], milestone(st, "Slice")["remaining"]) == (3, 3)
    assert all(m["name"] != "(no milestone)" or m["scope"] == 5 for m in st["production"]["milestones"])   # only the world's own cards
    rows = {t["number"]: t for t in st["tasks"]}
    assert rows[fix]["milestone"] == rows[fix2]["milestone"] == "Slice"

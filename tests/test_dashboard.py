"""`work dashboard`: the state builder against synthetic recorded state, secrets, and the server."""
import json
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta

import pytest

from workcard.config import Config, RepoCfg
from workcard.control import ControlRepo
from workcard.dashboard import _Remote, _Snapshots, build_state, make_server
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, now, read_json, today, write_json


def test_snapshot_retains_the_last_good_state_when_a_build_fails():
    snapshots = iter([TimeoutError("control locked"), {"generated_at": "first"},
                      TimeoutError("control locked"), {"generated_at": "second"}])

    def build():
        result = next(snapshots)
        if isinstance(result, Exception):
            raise result
        return result

    cache = _Snapshots(build, interval=3600)
    strip = lambda st: {k: v for k, v in st.items() if k != "snapshot"}
    assert strip(cache.get(wait=5, ticket=cache.refresh())) == {"error": "TimeoutError: control locked"}
    assert strip(cache.get(wait=5, ticket=cache.refresh())) == {"generated_at": "first"}
    assert strip(cache.get(wait=5, ticket=cache.refresh())) == {"generated_at": "first",
                                                                 "refresh_warning": "TimeoutError: control locked"}
    st = cache.get(wait=5, ticket=cache.refresh())
    assert strip(st) == {"generated_at": "second"} and st["snapshot"]["error"] is None


def test_the_snapshot_is_served_at_once_while_a_slow_build_runs():
    gate, builds = threading.Event(), []

    def build():
        builds.append(1)
        if len(builds) > 1:
            gate.wait(10)                                      # the second build hangs (a fetch, GitHub, a lock)
        return {"generated_at": f"build {len(builds)}"}

    cache = _Snapshots(build, interval=3600)
    assert cache.get(wait=5)["generated_at"] == "build 1"
    cache.refresh()
    for _ in range(100):
        if cache.meta()["building"]:
            break
        time.sleep(0.01)
    t0 = time.monotonic()
    st = cache.get()
    assert time.monotonic() - t0 < 0.5                         # not held up by the build
    assert st["generated_at"] == "build 1" and st["snapshot"]["building"] and st["snapshot"]["age_s"] is not None
    gate.set()
    assert cache.get(wait=5, ticket=cache.refresh())["generated_at"] == "build 3"


def test_only_one_build_runs_at_a_time():
    running, peak, lock = [0], [0], threading.Lock()

    def build():
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return {"generated_at": "x"}

    cache = _Snapshots(build, interval=0.01)
    threads = [threading.Thread(target=lambda: cache.get(wait=2, ticket=cache.refresh())) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1 and 1 <= cache.builds <= 12


def test_a_first_request_without_wait_gets_a_pending_answer():
    gate = threading.Event()
    cache = _Snapshots(lambda: gate.wait(10) and {"generated_at": "late"}, interval=3600)
    st = cache.get()
    assert st["pending"] is True and st["snapshot"]["version"] == 0
    gate.set()
    assert cache.get(wait=5)["generated_at"] == "late"


def test_a_hung_network_read_is_cut_off_and_the_last_answer_kept():
    remote = _Remote(timeout=0.2)
    assert remote.call("issues", lambda: [1, 2], []) == [1, 2]
    gate, warnings = threading.Event(), []
    t0 = time.monotonic()
    assert remote.call("issues", lambda: gate.wait(10) and [3], [], warnings=warnings) == [1, 2]
    assert time.monotonic() - t0 < 2 and "no answer" in warnings[0]
    gate.set()
    for _ in range(100):                                           # the late answer is kept for the next build
        if remote.last["issues"] == [3]:
            break
        time.sleep(0.01)
    assert remote.call("issues", lambda: [4], [], max_age=60) == [3]


DUMMY = "dummy-dashboard-secret-0042"


class LocalControl(ControlRepo):
    """Real read paths over a control directory laid out on disk; no git."""

    def refresh(self):
        pass


def card(goal, size="S", parent=None, **kw):
    if size in ("S", "M"):
        kw.setdefault("acceptance", ["pytest -q"])
    return TaskCard(goal=goal, size=size, parent=parent, **kw)


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="viewer", queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg("acme/app")], prefer=["claude-api", "claude", "codex"],
                 daily_tokens={"claude": 1000}, monthly_usd={"claude-api": 190}, heartbeat_seconds=60,
                 adapters={"claude-api": {"kind": "claude", "env_from": {"ANTHROPIC_API_KEY": "FOREMAN_DASH_KEY"}}})
    q = FileQueue(cfg.queue_path)
    mk = lambda title, c, state: q.create("acme/app", title, render_body(c), [f"fm:{state}"])
    epic = mk("Ashen Marsh", card("ship the Ashen Marsh zone", "epic"), "planned")             # 1
    quests = mk("Quests", card("all quests for the zone", "L", epic), "planned")              # 2
    mk("Quest A", card("write quest a", parent=quests), "done")                                # 3
    mk("Quest B", card("write quest b", parent=quests), "review")                              # 4
    mk("Validator", card("write the validator", parent=epic), "blocked")                       # 5
    mk("Boss loot", card("write boss loot", parent=epic), "proposed")                          # 6
    mk("Quest C", card("write quest c", parent=quests,
                       budget={"minutes": 30, "tool_calls": 80, "tokens": 400_000}), "claimed")  # 7

    root = cfg.control_dir
    t = now()
    write_json(root / "workers" / "lap1.json", {"host": "lap1", "vendors": ["claude"], "slots": {"agent": 2},
                                                "heartbeat": iso(t)})
    write_json(root / "workers" / "lap2.json", {"host": "lap2", "vendors": ["codex"], "slots": {"agent": 2},
                                                "heartbeat": iso(t - timedelta(hours=1))})
    write_json(root / "claims" / "acme__app" / "7.json", {"key": "acme/app#7", "worker": "lap1", "run_id": "r7",
                                                           "vendor": "claude", "expires_at": iso(t + timedelta(minutes=9))})
    run = root / "runs" / "acme__app" / "7" / "r7"
    write_json(run / "state.json", {"started_at": iso(t - timedelta(minutes=10)), "tool_calls": 70, "tokens": 100,
                                    "files": []})
    write_json(run / "card.json", {"card": {"budget": {"minutes": 30, "tool_calls": 80, "tokens": 400_000}}})
    acc = lambda ok: [{"cmd": "pytest tests/zone", "ok": ok}]
    write_json(root / "runs" / "acme__app" / "3" / "r1" / "result.json", {"key": "acme/app#3", "run_id": "r1", "ok": True, "acceptance": acc(True)})
    write_json(root / "runs" / "acme__app" / "5" / "r2" / "result.json", {"key": "acme/app#5", "run_id": "r2", "ok": False, "acceptance": acc(False)})
    write_json(root / "runs" / "acme__app" / "4" / "r3" / "result.json", {"key": "acme/app#4", "run_id": "r3", "ok": True,
                                                                          "backstop": True, "acceptance": acc(True)})
    write_json(root / "spend" / today() / "lap1.json", {"claude": {"tokens": 900, "usd": 0}, "claude-api": {"tokens": 100, "usd": 160.0}})
    three_days_ago = (t - timedelta(days=3)).strftime("%Y-%m-%d")
    write_json(root / "spend" / three_days_ago / "lap2.json", {"codex": {"tokens": 500, "usd": 0}})
    return cfg, q, LocalControl(cfg)


def test_kpis_workers_and_needs(world):
    st = build_state(*world)
    k = st["kpis"]
    assert (k["leaves_done"], k["leaves_total"]) == (1, 5)
    assert k["first_try_pass_rate"] == 67                              # #3 and #4 passed first time, #5 failed
    assert (k["tokens_today"], k["tokens_cap"], k["usd_month"], k["usd_cap"]) == (1000, 1000, 160.0, 190)
    w = {x["host"]: x for x in st["workers"]}
    assert w["lap1"]["status"] == "up" and w["lap1"]["agent_slots_used"] == 1
    assert w["lap2"]["status"] == "silent" and w["lap2"]["silent_minutes"] >= 59
    n = st["needs_you"]
    assert n["blocked"] == [{"key": "acme/app#5", "title": "Validator", "failing_cmd": "pytest tests/zone"}]
    assert [b["key"] for b in n["backstop"]] == ["acme/app#4"]
    assert n["review_count"] == 1
    assert n["awaiting_approval"] == [{"key": "acme/app#1", "title": "Ashen Marsh", "proposed": 1}]
    assert {(c["vendor"], c["kind"]) for c in n["near_cap"]} == {("claude", "daily tokens"), ("claude-api", "monthly usd")}


def test_running_meters_from_heartbeat_snapshot(world):
    rows = build_state(*world)["running"]
    (r,) = [x for x in rows if x["kind"] == "build"]
    assert [x["kind"] for x in rows] == ["build", "free"]              # lap1: one build, one free agent slot
    m = {x["metric"]: x for x in r["meters"]}
    assert r["key"] == "acme/app#7" and r["title"] == "Quest C" and r["host"] == "lap1"
    assert r["elapsed_pct"] in (33, 34) and r["budget_min"] == 30 and r["tokens_pct"] == 0 and r["url"] == "#task/acme/app/7"
    assert m["minutes"]["percent"] in (33, 34) and not m["minutes"]["warn"]
    assert m["tool_calls"]["percent"] == 88 and m["tool_calls"]["warn"]          # amber from 80%
    assert m["tokens"]["percent"] == 0


def test_feature_rollup_and_spend_series(world):
    st = build_state(*world)
    (f,) = st["features"]
    assert (f["key"], f["done"], f["total"]) == ("acme/app#1", 1, 5)
    kids = {c["key"]: (c["done"], c["total"], c["state"]) for c in f["children"]}
    assert kids == {"acme/app#2": (1, 3, "planned"), "acme/app#5": (0, 1, "blocked"), "acme/app#6": (0, 1, "proposed")}
    s = st["spend"]
    assert len(s["dates"]) == 7 and s["dates"][-1] == today()
    assert s["vendors"] == ["claude-api", "claude", "codex"]                      # fixed order from `prefer`
    assert s["series"]["claude"][-1] == 900 and s["series"]["codex"][-4] == 500 and sum(s["series"]["codex"]) == 500


def _get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.status, r.headers.get("Content-Type"), r.read().decode("utf-8")


def test_server_serves_page_and_state_without_secrets(world, monkeypatch):
    cfg, q, ctl = world
    monkeypatch.setenv("FOREMAN_DASH_KEY", DUMMY)
    i = q.get("acme/app", 5)
    i.title = f"Validator {DUMMY}"                       # a secret that leaked into recorded data
    q._save(i)
    server = make_server(cfg, q, ctl, port=0, refresh=7)
    host, port = server.server_address
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        assert host == "127.0.0.1"
        code, ctype, page = _get(f"http://127.0.0.1:{port}/")
        assert code == 200 and "text/html" in ctype and "const REFRESH = 7;" in page
        code, ctype, body = _get(f"http://127.0.0.1:{port}/api/state")
        assert code == 200 and ctype == "application/json"
        assert DUMMY not in body and "Validator ***" in body
        assert "FOREMAN_DASH_KEY" not in body and "env_from" not in body
        assert json.loads(body)["kpis"]["leaves_total"] == 5
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=30)
        assert e.value.code == 405                         # read-only
    finally:
        server.shutdown()
        server.server_close()


def test_tasks_view_lists_every_card_with_next_action(world):
    st = build_state(*world)
    rows = {t["key"]: t for t in st["tasks"]}
    assert [t["state"] for t in st["tasks"]][:3] == ["blocked", "review", "claimed"]     # needs-you first
    assert rows["acme/app#5"]["next"].startswith("Fix the failing check")
    assert rows["acme/app#5"]["run"]["stages"][0]["ok"] is False
    assert rows["acme/app#7"]["host"] == "lap1" and rows["acme/app#7"]["next"] == "Running on lap1."
    assert rows["acme/app#6"]["next"].startswith("Awaiting approval")


def test_workers_and_ready_tasks_explain_themselves(world):
    cfg, q, ctl = world
    q.set_state("acme/app", 6, "ready")
    root = cfg.control_dir
    hb = read_json(root / "workers" / "lap1.json")
    write_json(root / "workers" / "lap1.json", {**hb, "idle": "1 ready task(s) not started. First: lacks unity.",
                                                "unavailable": {"codex": "command 'codex' not on PATH"},
                                                "why": {"acme/app#6": "This machine lacks: unity."}})
    st = build_state(cfg, q, ctl)
    lap1 = next(w for w in st["workers"] if w["host"] == "lap1")
    assert lap1["idle"].endswith("lacks unity.") and lap1["unavailable"]["codex"].startswith("command")
    row = next(t for t in st["tasks"] if t["key"] == "acme/app#6")
    assert row["state"] == "ready" and "lap1: This machine lacks: unity." in row["next"]


def test_gates_are_separate_for_checks_evidence_review_and_acceptance(world):
    st = build_state(*world)
    gates = lambda key: {g["gate"]: (g["status"], g["detail"]) for t in st["tasks"] if t["key"] == key for g in t["gates"]}
    blocked = gates("acme/app#5")
    assert blocked["Automated checks"] == ("fail", "1 of 1 check(s) failed") and blocked["Owner acceptance"][0] == "na"
    review = gates("acme/app#4")                       # checks pass, but nobody has reviewed or accepted it
    assert review["Automated checks"][0] == "pass" and review["Evidence"][0] == "pending"
    assert review["Review"][0] == "pending" and review["Owner acceptance"][0] == "pending"
    assert gates("acme/app#6")["Automated checks"] == ("na", "not run yet")


def _with_github_milestones(q, assign: dict, github: list):
    from dataclasses import replace
    orig = q.list
    q.list = lambda repo, state=None: [replace(i, milestone=assign[i.number]) if i.number in assign else i
                                       for i in orig(repo, state)]
    q.milestones = lambda repo: github


def test_github_milestones_show_up_with_progress_due_dates_and_counts(world):
    cfg, q, ctl = world
    _with_github_milestones(q, {3: "Character Select", 4: "Character Select", 5: "Character Select"},
                            [{"name": "Character Select", "due": "2099-03-01", "state": "open", "open": 2, "closed": 1,
                              "url": "https://github.com/acme/app/milestone/1", "description": ""},
                             {"name": "Polish", "due": None, "state": "open", "open": 3, "closed": 1,
                              "url": "https://github.com/acme/app/milestone/2", "description": ""},
                             {"name": "Old", "due": None, "state": "closed", "open": 0, "closed": 4, "url": None, "description": ""}])
    st = build_state(cfg, q, ctl)
    ms = {m["name"]: m for m in st["production"]["milestones"]}
    cs = ms["Character Select"]
    assert (cs["scope"], cs["done"], cs["due"]) == (3, 1, "2099-03-01")            # cards counted, due date from GitHub
    assert cs["github"]["open"] == 2 and cs["github"]["url"].endswith("/milestone/1")
    polish = ms["Polish"]                                                          # no Workcard cards: still visible
    assert (polish["scope"], polish["done"], polish["status"]) == (4, 1, "github")
    assert "Old" not in ms                                                         # closed and empty: hidden
    assert next(t for t in st["tasks"] if t["key"] == "acme/app#4")["milestone"] == "Character Select"


def test_milestone_on_a_parent_covers_its_tasks(world):
    from workcard import forecast
    cfg, q, ctl = world
    _with_github_milestones(q, {2: "Quests"}, [])
    cards = forecast.cards_for(q.list("acme/app"))
    assert cards["acme/app#3"].milestone == "Quests" and cards["acme/app#4"].milestone == "Quests"   # children of #2
    assert cards["acme/app#5"].milestone is None                                                    # a sibling of #2


def test_stale_results_and_pinned_waits_are_explained(world):
    from workcard import state
    cfg, q, ctl = world
    root = cfg.control_dir
    state.write(root, {**state.read(root, "acme/app#3"), "state": "verified", "verified": {"sha": "c" * 40, "run_id": "r1"}})
    state.write(root, {**state.read(root, "acme/app#4"), "state": "verified", "verified": {"sha": "d" * 40, "run_id": "r3"},
                       "inputs": {"acme/app#3": {"sha": "a" * 40, "run_id": "r0"}}})        # built on an older #3
    st = build_state(cfg, q, ctl)
    row = next(t for t in st["tasks"] if t["key"] == "acme/app#4")
    assert row["stale"] == [{"key": "acme/app#3", "built_on": "a" * 40, "now": "c" * 40}]
    assert row["next"].startswith("Stale: built on an older revision of acme/app#3")
    gates = {g["gate"]: g["status"] for g in row["gates"]}
    assert gates["Automated checks"] == "stale"
    assert row["inputs"] == [{"key": "acme/app#3", "sha": "a" * 40}]
    # a ready card that waits for a verified commit says so, and is not offered as "can start"
    i = q.get("acme/app", 6)
    assert "after: []" in i.body                                  # cards render every field, so edit that line
    i.body = i.body.replace("after: []", "after:\n  - 5")
    q._save(i)
    q.set_state("acme/app", 6, "ready")
    row6 = next(t for t in build_state(cfg, q, ctl)["tasks"] if t["key"] == "acme/app#6")
    assert row6["waiting_on"] == [5] and row6["next"] == "Waiting for #5 to produce a verified commit."


def test_a_browser_that_disconnects_mid_response_is_not_an_error(capsys):
    from workcard.dashboard import _QuietServer
    srv = _QuietServer.__new__(_QuietServer)
    try:
        raise ConnectionAbortedError(10053, "aborted by the host")
    except ConnectionAbortedError:
        srv.handle_error(None, ("127.0.0.1", 1))
    assert "Traceback" not in capsys.readouterr().err


def test_a_slow_build_does_not_block_the_page_or_other_requests(world, monkeypatch):
    import workcard.dashboard as dash
    cfg, q, ctl = world
    gate, real = threading.Event(), dash.build_state
    calls = []

    def slow(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            gate.wait(20)                                    # every build after the first hangs until released
        return real(*a, **k)
    monkeypatch.setattr(dash, "build_state", slow)
    server = make_server(cfg, q, ctl, port=0, refresh=7)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        first = json.loads(_get(base + "/api/state")[2])            # waits for the first snapshot
        assert first["kpis"]["leaves_total"] == 5 and first["snapshot"]["version"] == 1
        server.snapshots.refresh()                                  # a second build starts and hangs
        for _ in range(200):
            if server.snapshots.meta()["building"]:
                break
            time.sleep(0.01)
        results = {}

        def fetch(name, path):
            t0 = time.monotonic()
            results[name] = (_get(base + path), time.monotonic() - t0)
        threads = [threading.Thread(target=fetch, args=(f"s{i}", "/api/state?wait=0")) for i in range(4)]
        threads.append(threading.Thread(target=fetch, args=("page", "/")))
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert all(secs < 2 for _, secs in results.values()), results
        st = json.loads(results["s0"][0][2])
        assert st["kpis"]["leaves_total"] == 5 and st["snapshot"]["building"] is True
        unchanged = json.loads(_get(base + "/api/state?wait=0&since=1")[2])
        assert unchanged == {"unchanged": True, "snapshot": unchanged["snapshot"]}
    finally:
        gate.set()
        server.shutdown()
        server.server_close()


def test_a_cancelled_or_closed_card_leaves_the_desk(world):
    """Found 2026-11-24: two cards cancelled weeks earlier still sat on "Your desk" as Backstop items."""
    cfg, q, control = world
    assert [b["key"] for b in build_state(cfg, q, control)["needs_you"]["backstop"]] == ["acme/app#4"]
    q.set_state("acme/app", 4, "cancelled")
    assert build_state(cfg, q, control)["needs_you"]["backstop"] == []
    q.set_state("acme/app", 4, "review")
    q.close_issue("acme/app", 4)
    assert build_state(cfg, q, control)["needs_you"]["backstop"] == []


def test_the_tasks_subtitle_counts_what_the_progress_bar_counts():
    """2026-11-26: "619 tasks · 545 shipped" sat beside "543 of 587 shipped". One basis: work cards (leaves_total)."""
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    line = next(l for l in html.splitlines() if 'getElementById("tasks-sub")' in l)
    assert "${subTotal} task" in line and "${subDone} shipped" in line and "not counted" in line
    assert "${tasks.length} task" not in line
    assert "subTotal = kp.leaves_total || tasks.length" in html and "taskUi.kpis = st.kpis" in html


def test_the_live_view_is_wired_into_the_page():
    """2026-11-26 (owner: "I want the dashboard to feel alive"): the Live tab exists, opens by default, is drawn on every
    refresh and ticks between refreshes; its motion is switched off for people who ask for reduced motion."""
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    assert '<a href="#live">' in html and 'data-tab="live"' in html
    for part in ("lv-l-ready", "lv-l-build", "lv-l-review", "lv-l-merged", "lv-building", "lv-milestones", "lv-machines", "lv-feed"):
        assert f'id="{part}"' in html, part
    assert "const steps = [() => renderLive(st)," in html and "setInterval(liveTick, 1000)" in html
    assert 'let fallback = "live";' in html
    assert "prefers-reduced-motion: reduce" in html and "lvMotion()" in html
    assert "progress is an estimate" in html                      # an estimated bar says it is one
    # the lane classes must not reuse the page's own `.build` card style (it broke the Building lane's layout)
    assert 'class="lv-lane build"' not in html and 'class="lv-lane l-build"' in html


def test_the_work_constellation_is_part_of_the_live_view():
    """2026-11-26: cards as dots and dependencies as lines, drawn from the state the page already has."""
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    assert '<canvas id="lv-graph"' in html and 'id="lv-tip"' in html
    assert "function lvGraphUpdate(all)" in html and "lvGraphUpdate(st.tasks || [])" in html
    assert "depends_on" in html[html.index("function lvGraphUpdate(all)"):html.index("function lvGraphColors()")]
    assert "document.hidden" in html[html.index("function lvGraphFrame(now)"):]          # it idles when nobody looks


def test_themes_and_the_switcher_are_part_of_the_page():
    """2026-11-26 (owner: "restyle the whole dashboard ... a theme swapper so I am not so bored by looking at it")."""
    import re
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    themes = ["space", "synth", "terminal", "ember", "aurora"]
    for name in themes:
        block = re.search(r':root\[data-theme="%s"\] \{ color-scheme: (dark|light);(.*?)\n  \}' % name, html, flags=re.S)
        assert block, name
        for token in ("--bg:", "--surface:", "--text:", "--accent:", "--ok-dot:", "--glow:", "--viz-0:", "--viz-build:", "--viz-label:"):
            assert token in block.group(2), (name, token)          # a theme that misses a token falls back to another theme's colour
        assert f'["{name}",' in html                              # and the switcher offers it
    assert '["classic", "Classic"' in html and 'id="theme-sw"' in html and 'id="theme-rot"' in html
    head = html[:html.index("<body")]
    assert 'localStorage.getItem("fm-theme")' in head            # applied before the page paints
    assert "lvG.pal = null" in html and 'getPropertyValue("--viz-" + n)' in html   # the constellation follows the theme


def test_the_constellation_frame_stays_cheap_and_can_fill_the_screen():
    """2026-11-26 (owner: "the animations are laggy", "I want to put it in fullscreen on a monitor"). Measured in a
    browser with 150 cards: canvas shadowBlur alone halved the frame rate (48 fps with, 84 without). The frame draws
    glows from sprites, so a shadow or a per-node gradient creeping back in is a regression."""
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    frame = html[html.index("function lvGraphFrame(now)"):html.index("(function lvGraphScreen()")]
    assert "shadowBlur =" not in frame and "g.createRadialGradient" not in frame
    assert "lvG.sprites" in frame and "g.drawImage(" in frame and "lvG.field" in frame
    assert "const lite = lvG.slow > 90" in frame                  # a slow machine drops the extras instead of stuttering
    assert "backdrop-filter" not in html                          # blurred cards over a moving field were the page's cost
    assert "translate3d(44px, 44px, 0)" in html and 'class="th-grid"' in html
    assert 'id="lv-g-full"' in html and "requestFullscreen" in html and 'href="#wall"' in html
    assert 'const wall = t === "wall"' in html and "body.wall .lv-graph" in html


def test_every_endless_live_animation_moves_only_transform_or_opacity():
    """An endless animation of width, box-shadow or background-position makes the browser lay out or repaint every frame;
    transform and opacity are slid by the compositor. One-off effects (a card landing, a feed line arriving) may paint."""
    import re
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    css = html[html.index("<style>"):html.index("</style>")].replace("\n", " ")
    frames = {name: set(re.findall(r"([a-z-]+)\s*:", body)) for name, body in re.findall(r"@keyframes ([\w-]+) \{(.*?)\}\s*\}", css)}
    endless = set(re.findall(r"animation:\s*([\w-]+)[^;]*\binfinite\b", css))
    assert {"lv-beat", "lv-stripes", "lv-shimmer", "lv-flow", "lv-sweep", "lv-breathe", "th-drift"} <= endless
    for name in endless - {"shimmer"}:                           # `shimmer` is the loading skeleton, gone once the board is in
        assert frames[name] <= {"transform", "opacity"}, (name, frames[name])
    assert "transition: width 1s linear" not in css              # the estimated bar slides its fill; it does not resize it
    assert ".lv-bar > i\").style.transform" in html


def test_wall_mode_rotates_through_its_scenes():
    """2026-11-26 (owner: "wall mode could toggle between screens ... 30 sec each"): graph, being built, the board,
    milestones, just happened; arrows step, space pauses, an empty scene is skipped."""
    from pathlib import Path
    import workcard
    html = (Path(workcard.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    for scene in ("graph", "build", "board", "milestones", "feed"):
        assert f'["{scene}", ' in html and f'data-scene="{scene}"]' in html, scene
    assert 'if (typeof wallSync === "function") wallSync(wall)' in html           # the tab switcher starts and stops it
    assert "Number(document.body.dataset.wallSecs) || 30" in html                 # 30 seconds unless the page says otherwise
    assert "function wallHas(id)" in html and 'e.key === "ArrowRight"' in html and 'e.key === " "' in html
    assert "function wallState()" in html and "const wallUi" not in html          # hoisted: the switcher runs before this code

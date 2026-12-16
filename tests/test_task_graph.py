"""The task page (`#task/<repo>/<n>`, `/api/task`) and the Running now rows: pure builders over control-repo-shaped
state, with the correction chain #696→…→#877 and #651 waiting on #696 and #845 as it stood on the board."""
import json
import threading
import urllib.error
import urllib.request
from datetime import timedelta

import pytest

from workcard import state, taskgraph, why
from workcard.config import Config, RepoCfg
from workcard.dashboard import build_state, make_server
from workcard.queue import FileQueue, Issue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, now, write_json
from tests.test_dashboard import LocalControl

REPO = "acme/app"
T0 = now() - timedelta(hours=6)
CHAIN = [696, 735, 764, 808, 814, 836, 842, 877]


def key(n: int) -> str:
    return f"{REPO}#{n}"


def at(minutes: float) -> str:
    return iso(T0 + timedelta(minutes=minutes))


def card(goal: str, **kw) -> TaskCard:
    kw.setdefault("acceptance", ["pytest -q"])
    return TaskCard(goal=goal, **kw)


def rec(root, n: int, st: str, history: list[tuple[float, str, str]], **fields) -> dict:
    """A task record as the control repo writes it: state, generation, holds, dated history."""
    r = state.read(root, key(n))
    r.update(state=st, generation=fields.pop("generation", 1), **fields)
    r["history"] = [{"at": at(m), "event": ev, "state": s} for m, ev, s in history]
    write_json(state.path(root, key(n)), r)
    return r


@pytest.fixture
def board(tmp_path):
    cfg = Config(home=tmp_path / "home", host="viewer", queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg(REPO)], heartbeat_seconds=60,
                 adapters={"claude": {"kind": "claude", "args": ["--model", "claude-opus-4-5"]}, "codex": {"kind": "codex"},
                           "claude-managed": {"kind": "managed"}},
                 teams={"env": {"title": "Environment", "lead": "codex", "accept": "low", "paths": ["Art/**"]}})
    q = FileQueue(cfg.queue_path)
    root = cfg.control_dir

    def mk(n, title, c, st, closed=False):          # issue numbers as the real board had them
        q._save(Issue(REPO, n, title, render_body(c), [f"fm:{st}"], closed=closed))
    mk(640, "Hold kit textures", card("texture the Hold kit", scope={"paths": ["Art/Kit/Hold/**"]}), "merged", closed=True)
    mk(651, "Glass Steps relayout", card("rebuild the Glass Steps from the relayout plan", depends_on=[696, 845],
                                         scope={"paths": ["Art/Zones/GlassSteps/**"]}), "ready")
    mk(696, "Env kit: Hold closing pieces", card("model the Hold's closing pieces", scope={"paths": ["Art/Kit/Hold/**"]}), "superseded", closed=True)
    prev = 696
    for n in CHAIN[1:]:
        mk(n, f"Fix the review defect on #{prev}", card(f"correct #{prev}", corrects=prev, scope={"paths": ["Art/Kit/Hold/**"]}),
           "accepted" if n == 877 else "superseded", closed=n != 877)
        prev = n
    mk(888, "Glass Steps lighting", card("light the Glass Steps", scope={"paths": ["Art/Zones/GlassSteps/Lighting/**"]}), "claimed")
    mk(889, "Boss 2 arena", card("block out the arena", scope={"paths": ["Art/Zones/Arena/**"]}), "verified")
    mk(890, "Hold kit audit", card("audit the Hold kit pieces", scope={"paths": ["Art/Kit/Hold/**"]}), "merged", closed=True)
    # -- control records
    rec(root, 640, "merged", [(0, "claimed generation 1 by WIN", "claimed"), (30, "generation 1 submitted: verified", "verified"),
                              (40, "accepted abc by owner", "accepted"), (45, "set merged", "merged")],
        holds={"exclusive": [], "groups": []}, merged={"at": at(45), "sha": "m" * 40, "into": "main"})
    rec(root, 696, "superseded", [(50, "claimed generation 1 by WIN", "claimed"), (80, "generation 1 submitted: verified", "verified"),
                                  (90, "accepted aaa by owner", "accepted"), (120, "superseded by acme/app#735", "superseded")],
        superseded_by=key(735), verified={"sha": "a" * 40, "run_id": "r696"}, accepted={"sha": "a" * 40, "by": "owner", "at": at(90)},
        reviews=[{"role": "independent", "verdict": "defect", "by": "codex", "sha": "a" * 40, "note": "seam on the lintel", "at": at(85),
                  "correction": key(735)}])
    prev = 696
    for i, n in enumerate(CHAIN[1:], start=1):
        base = 100 + 20 * i
        nxt = CHAIN[i + 1] if i + 1 < len(CHAIN) else None
        rec(root, n, "superseded" if nxt else "accepted",
            [(base, "claimed generation 1 by WIN", "claimed"), (base + 10, "generation 1 submitted: verified", "verified"),
             (base + 15, "accepted by lead:env", "accepted")] + ([(base + 25, f"superseded by {key(nxt)}", "superseded")] if nxt else []),
            corrects=key(prev), superseded_by=key(nxt) if nxt else None, team="env",
            verified={"sha": f"{i:x}" * 40, "run_id": f"r{n}"}, accepted={"sha": f"{i:x}" * 40, "by": "lead:env", "at": at(base + 15)},
            risk={"tier": "medium", "reasons": ["integration or correction work"], "lines": 40, "files": 2},
            holds={"exclusive": [], "groups": []} if nxt else {"exclusive": ["Art/Kit/Hold/**"], "groups": []})
        prev = n
    rec(root, 888, "claimed", [(300, "claimed generation 2 by WIN", "claimed")], generation=2, worker="WIN", run_id="r888",
        holds={"exclusive": [], "groups": []})
    rec(root, 889, "verified", [(200, "claimed generation 1 by lap2", "claimed"), (250, "generation 1 submitted: verified", "verified")],
        team="env", verified={"sha": "e" * 40, "run_id": "r889", "at": at(250)}, run_id="r889",
        risk={"tier": "low", "reasons": ["small change inside the team's area, with real checks"], "lines": 12, "files": 1},
        review_dispatch={"lead": {"sha": "e" * 40, "attempts": 1, "at": iso(now() - timedelta(minutes=4)), "by": "lap2"}})
    rec(root, 890, "merged", [(60, "claimed generation 1 by lap2", "claimed"), (70, "generation 1 submitted: verified", "verified"),
                              (75, "accepted by owner", "accepted"), (78, "set merged", "merged")])
    # -- claims, workers, runs
    t = now()
    write_json(root / "claims" / "acme__app" / "888.json", {"key": key(888), "repo": REPO, "worker": "WIN", "run_id": "r888", "vendor": "claude",
                                                             "generation": 2, "kind": "agent", "scope": ["Art/Zones/GlassSteps/Lighting/**"],
                                                             "exclusive": [], "claimed_at": iso(t - timedelta(minutes=12)),
                                                             "expires_at": iso(t + timedelta(minutes=9))})
    run = root / "runs" / "acme__app" / "888" / "r888"
    write_json(run / "state.json", {"started_at": iso(t - timedelta(minutes=12)), "tool_calls": 40, "tokens": 120_000, "files": []})
    write_json(run / "card.json", {"key": key(888), "vendor": "claude", "card": {"budget": {"minutes": 30, "tool_calls": 80, "tokens": 400_000}}})
    (run / "ledger.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"ts": iso(t - timedelta(minutes=11)), "kind": "model", "model": "claude-opus-4-5-20251101"},
        {"ts": iso(t - timedelta(minutes=2)), "kind": "tool", "tool": "Edit", "files": ["Art/Zones/GlassSteps/Lighting/sun.asset"]},
        {"ts": iso(t - timedelta(minutes=1)), "kind": "usage", "tokens_total": 120000}]) + "\n", encoding="utf-8")
    write_json(root / "workers" / "WIN.json", {"host": "WIN", "vendors": ["claude"], "slots": {"agent": 2}, "heartbeat": iso(t),
                                               "why": {key(651): f"Waiting: scope overlaps {key(888)} running on WIN."}})
    write_json(root / "workers" / "lap2.json", {"host": "lap2", "vendors": ["codex"], "slots": {"agent": 1}, "heartbeat": iso(t)})
    write_json(root / "runs" / "acme__app" / "889" / "r889" / "result.json",
               {"key": key(889), "run_id": "r889", "generation": 1, "ok": True, "host": "lap2", "vendor": "codex", "tested_sha": "e" * 40,
                "finished_at": at(250), "acceptance": [{"cmd": "pytest -q", "ok": True}], "artifacts": ["C:/shots/arena.png"]})
    return cfg, q, LocalControl(cfg)


def _detail(board, n):
    cfg, q, ctl = board
    recs = {r["key"]: r for r in state.all_tasks(ctl.root)}
    return taskgraph.task_detail(cfg, key(n), q.list(REPO), recs, ctl.claims(), ctl.workers(), ctl.locks(), ctl.results(),
                                 ctl.lead_runs(), None)


def test_correction_chain_lands_with_its_last_correction(board):
    d = _detail(board, 651)
    nodes = {x["key"]: x for x in d["graph"]["nodes"]}
    assert nodes[key(651)]["kind"] == "self" and nodes[key(845)]["kind"] == "up"
    assert key(696) not in nodes                       # replaced: the map shows the correction that carries its work
    assert nodes[key(877)]["kind"] == "up" and nodes[key(877)]["state"] == "accepted" and nodes[key(877)]["replaces"] == [696]
    assert nodes[key(877)]["hint"] == "#877 accepted, in the merge queue (replaces #696)"
    assert {(x["from"], x["to"]): x["rel"] for x in d["graph"]["edges"]}[(key(877), key(651))] == "depends on"
    assert "depends on #696 is superseded; lands with #877 (accepted, in the merge queue)" in d["hints"]
    assert "depends on #845 not started" in d["hints"]
    assert taskgraph.chain_end(key(696), {r["key"]: r for r in state.all_tasks(board[2].root)}) == key(877)
    # the chain itself: #877 corrects #842, which was superseded by it
    d877 = _detail(board, 877)
    e = {(x["from"], x["to"]): x["rel"] for x in d877["graph"]["edges"]}
    assert e[(key(842), key(877))] == "corrects"
    d842 = _detail(board, 842)
    assert {(x["from"], x["to"]): x["rel"] for x in d842["graph"]["edges"]}[(key(842), key(877))] == "superseded by"
    assert "this task is superseded; its work lands with #877 accepted, in the merge queue" in d842["hints"]


def test_scope_overlap_blocker_right_now_and_the_worker_reason(board):
    d = _detail(board, 651)
    nodes = {x["key"]: x for x in d["graph"]["nodes"]}
    assert nodes[key(888)]["kind"] == "blocker" and nodes[key(888)]["state"] == "claimed"
    live = [x for x in d["graph"]["edges"] if x["live"]]
    assert {(x["from"], x["to"], x["rel"]) for x in live} == {(key(888), key(651), "scope overlap")}
    assert "waiting on #888 running on WIN (scope overlap)" in d["hints"]
    assert d["decides"]["who"] == "nobody yet" and "waits for #696" in d["decides"]["why"] or "cannot start" in d["decides"]["why"]
    texts = [f["text"] for f in d["findings"]]
    assert any(t.startswith("scope overlaps acme/app#888, running on WIN") for t in texts)
    assert any(t.startswith("WIN: Waiting: scope overlaps") for t in texts)
    # and from the other side: the running task shows whom it holds up
    d888 = _detail(board, 888)
    n888 = {x["key"]: x for x in d888["graph"]["nodes"]}
    assert n888[key(651)]["kind"] == "blocked"
    assert d888["decides"] == {"who": "WIN", "why": "it is running there (generation 2)"}


def test_history_cards_it_blocked_earlier_are_inferred_from_timing(board):
    d = _detail(board, 640)                            # merged at +45 min; #696 (same paths) claimed at +50
    nodes = {x["key"]: x for x in d["graph"]["nodes"]}
    assert nodes[key(696)]["kind"] == "history" and "probably waited on it" in nodes[key(696)]["hint"]
    inferred = [x for x in d["graph"]["edges"] if x["inferred"]]
    assert {(x["from"], x["to"]) for x in inferred} == {(key(640), key(696)), (key(640), key(890))}   # #890: 15 min after
    assert key(888) not in nodes and key(651) not in nodes                                            # other paths: not inferred
    # the recorded side: the defect review's correction
    d696 = _detail(board, 696)
    e = {(x["from"], x["to"]): x["rel"] for x in d696["graph"]["edges"]}
    assert e[(key(696), key(735))] in ("corrects", "superseded by", "correction filed")
    tl = [x for x in d696["timeline"] if x["kind"] == "review"]
    assert tl and tl[0]["verdict"] == "defect" and "correction acme/app#735" in tl[0]["text"]


def test_why_next_move_in_plain_words(board):
    cfg, q, ctl = board
    recs = {r["key"]: r for r in state.all_tasks(ctl.root)}
    others = list(recs.values())
    i = q.get(REPO, 889)
    found = why.reasons(cfg, key(889), i.state, None, recs[key(889)], others, ctl.workers(), ctl.claims())
    assert found == [(why.STOP, "the card does not parse, so no worker can take it")]
    from workcard.taskspec import parse_card
    c = parse_card(i.body)
    found = why.reasons(cfg, key(889), i.state, c, recs[key(889)], others, ctl.workers(), ctl.claims())
    assert found[0][0] == why.RUN and found[0][1].startswith("verified at eeeeeeeeeeee; lead decides: waiting for the Environment lead's review")
    move = why.next_move(cfg, key(889), i.state, c, recs[key(889)], found)
    assert move == {"who": "the Environment lead", "why": "waiting for the Environment lead's review"}
    acc = why.next_move(cfg, key(877), "accepted", c, recs[key(877)], why.reasons(cfg, key(877), "accepted", c, recs[key(877)], others, [], []))
    assert acc == {"who": "the merge queue", "why": "accepted; it lands on the queue's next pass"}
    sup = why.next_move(cfg, key(842), "superseded", c, recs[key(842)], [])
    assert sup == {"who": "nobody", "why": "its correction acme/app#877 carries the work"}
    assert why.next_move(cfg, key(1), "proposed", c, {}, []) == {"who": "you", "why": "it is proposed, not released: approve it (work approve) or plan it"}
    assert why.next_move(cfg, key(1), "ready", c, {"state": "ready"}, []) == {"who": "a worker", "why": "nothing blocks it; the next free worker claims it"}


def test_timeline_and_header_of_a_verified_task(board):
    d = _detail(board, 889)
    assert d["state"] == "verified" and d["risk"]["tier"] == "low" and d["team"] == "env"
    kinds = [(x["kind"], x["ok"]) if "ok" in x else x["kind"] for x in d["timeline"]]
    assert kinds[0] == "generation" and ("run", True) in kinds and "state" in kinds
    assert d["links"]["issue"] == "https://github.com/acme/app/issues/889"
    assert d["links"]["branch"] == "fm/acme/app/889/g1" and d["links"]["branch_url"].endswith("/tree/fm/acme/app/889/g1")
    assert d["links"]["evidence"] == ["arena.png"] and d["verified"]["sha"] == "e" * 40
    assert taskgraph.task_detail(board[0], key(4242), board[1].list(REPO), {}, [], [], [], [], [], None) is None


def test_running_now_rows_by_machine_with_reviews_and_free_slots(board):
    cfg, q, ctl = board
    st = build_state(cfg, q, ctl)
    rows = st["running"]
    assert [(r["host"], r["kind"]) for r in rows] == [("WIN", "build"), ("WIN", "free"), ("lap2", "review"), ("lap2", "free")]
    b = rows[0]
    assert (b["key"], b["title"], b["vendor"], b["model"], b["generation"]) == (key(888), "Glass Steps lighting", "claude", "claude-opus-4-5-20251101", 2)
    assert b["budget_min"] == 30 and b["elapsed_pct"] in (40, 41, 42) and b["tokens_pct"] == 30 and b["state"] == "claimed"
    assert b["last"]["text"] == "Edit Art/Zones/GlassSteps/Lighting/sun.asset" and b["last"]["kind"] == "tool"
    assert b["url"] == "#task/acme/app/888" and {m["metric"] for m in b["meters"]} == {"minutes", "tool_calls", "tokens"}
    rv = rows[2]
    assert (rv["key"], rv["role"], rv["vendor"], rv["host"], rv["state"]) == (key(889), "lead", "codex", "lap2", "verified")
    assert rv["budget_min"] == 15 and 3 <= rv["elapsed_min"] <= 6
    # no ledger model: the adapter's configured --model is the fallback
    assert taskgraph._model({}, [], cfg, "claude") == "claude-opus-4-5" and taskgraph._model({}, [], cfg, "codex") is None


def test_the_task_api_and_page_are_served(board):
    cfg, q, ctl = board
    server = make_server(cfg, q, ctl, port=0, read_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/state?wait=30", timeout=60) as r:
            assert json.loads(r.read())["running"]
        with urllib.request.urlopen(base + "/api/task?key=acme/app%23651", timeout=60) as r:
            d = json.loads(r.read())
        assert d["key"] == key(651) and {x["key"] for x in d["graph"]["nodes"]} >= {key(651), key(877), key(845), key(888)}
        assert "waiting on #888 running on WIN (scope overlap)" in d["hints"]
        with urllib.request.urlopen(base + "/task?key=acme/app%23651", timeout=60) as r:
            page = r.read().decode("utf-8")
        assert 'data-tab="task"' in page and "function graphSvg" in page and "/api/task" in page
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/task?key=acme/app%234242", timeout=60)
        assert e.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/task?key=651", timeout=60)
        assert e.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_the_task_page_does_not_walk_the_run_history_per_click(board, monkeypatch):
    """#117: 90+ s per click on WIN (1,779 result.json files, walked several times per request). The page is answered
    from what the poll's build holds: 2,000 result files on disk, and the endpoint reads none of them."""
    import time
    cfg, q, ctl = board
    for n in range(2000):
        d = ctl.root / "runs" / "acme" / "app" / str(10000 + n) / "run1"
        d.mkdir(parents=True)
        (d / "result.json").write_text(json.dumps({"key": f"acme/app#{10000 + n}", "run_id": "run1", "ok": True}))
    server = make_server(cfg, q, ctl, port=0, read_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/state?wait=60", timeout=120) as r:
            assert json.loads(r.read())["running"]
        # Counted on this server's control object only: a dashboard an earlier test started keeps its state thread
        # (it rebuilds every 30 s while someone looked in the last two minutes), and patching the class counted that
        # thread's walks too. 2026-12-12: it failed CI on Linux 3.11 that way, the endpoint itself walking nothing.
        walked = []
        for name in ("results", "lead_runs"):
            orig = getattr(ctl, name)
            monkeypatch.setattr(ctl, name, lambda _o=orig, _n=name: walked.append(_n) or _o())
        t0 = time.monotonic()
        with urllib.request.urlopen(base + "/api/task?key=acme/app%23651", timeout=60) as r:
            assert json.loads(r.read())["key"] == key(651)
        assert time.monotonic() - t0 < 1.0 and walked == []
    finally:
        server.shutdown()
        server.server_close()


def test_an_unapproved_or_mandate_held_ready_card_is_never_shown_as_free_to_start(board):
    """Review defect on #55: the page used the same facts as `work why` except the approval pin and the mandate limits."""
    from workcard import approval, mandate
    cfg, q, ctl = board
    root = ctl.root
    q._save(Issue(REPO, 900, "Arena props", render_body(card("place the arena props", milestone="Arena",
                                                               scope={"paths": ["Art/Zones/Arena/Props/**"]})), ["fm:ready"]))
    issues = q.list(REPO)
    recs = {r["key"]: r for r in state.all_tasks(root)}
    args = (cfg, key(900), issues, recs, ctl.claims(), ctl.workers(), ctl.locks(), ctl.results(), ctl.lead_runs(), None)
    d = taskgraph.task_detail(*args, control_root=root, mandates=ctl.mandates())
    texts = [f["text"] for f in d["findings"]]
    assert texts == [f"not approved at its current text (edited since?): work approve {key(900)}"]
    assert d["decides"]["who"] == "nobody yet" and "not approved" in d["decides"]["why"]
    assert not any("nothing blocks it" in t for t in texts)
    # pinned at its current text: free to start
    i = q.get(REPO, 900)
    write_json(root / "approved" / "acme__app" / "900.json", {"key": key(900), "digest": approval.digest(i), "by": "owner", "at": iso()})
    d = taskgraph.task_detail(*args, control_root=root, mandates=ctl.mandates())
    assert [f["text"] for f in d["findings"]] == ["nothing blocks it; the next worker pass should claim it"]
    assert d["decides"] == {"who": "a worker", "why": "nothing blocks it; the next free worker claims it"}
    # ... until its milestone's mandate has spent its limit
    m = {"milestone": "Arena", "by": "owner", "at": iso(), "cards": {key(900): approval.digest(i)}, "criteria": [],
         "policy": mandate.policy_from(max_usd=1.0, max_attempts=3), "revoked": False}
    m["digest"] = mandate._digest(m)
    write_json(root / mandate.rel("Arena"), m)
    write_json(root / "runs" / "acme__app" / "900" / "r900" / "result.json",
               {"key": key(900), "run_id": "r900", "ok": False, "vendor": "claude-managed", "cost_usd": 2.0, "finished_at": iso()})
    d = taskgraph.task_detail(cfg, key(900), issues, recs, ctl.claims(), ctl.workers(), ctl.locks(), ctl.results(), ctl.lead_runs(),
                              None, control_root=root, mandates=ctl.mandates())
    assert [f["text"] for f in d["findings"]] == ["mandate Arena: spend $2.00 reached the $1 limit"]
    assert d["decides"]["who"] == "nobody yet"
    # without the clone and the mandates (a plain call) the two checks are skipped, as work why skips them when not asked
    assert taskgraph.approved(None, i) is None and taskgraph.mandate_limits(cfg, None, issues, [], recs, []) == []


def test_the_task_api_never_lists_issues_itself(board):
    """Review note on #55: before the first state build the answer is 503 "building", not a network call."""
    cfg, q, ctl = board
    gate, calls, orig = threading.Event(), [], q.list

    def slow_list(repo, state=None):
        calls.append(repo)
        gate.wait(30)
        return orig(repo, state)
    q.list = slow_list
    server = make_server(cfg, q, ctl, port=0, read_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for _ in range(100):                                   # the first build is now inside queue.list
            if calls:
                break
            threading.Event().wait(0.02)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/task?key=acme/app%23651", timeout=10)
        assert e.value.code == 503 and json.loads(e.value.read())["pending"] is True
        assert calls == [REPO]                                 # the build's own listing, none for the request
        gate.set()
        with urllib.request.urlopen(base + "/api/state?wait=30", timeout=60) as r:
            assert json.loads(r.read())["running"]
        with urllib.request.urlopen(base + "/api/task?key=acme/app%23651", timeout=60) as r:
            assert json.loads(r.read())["key"] == key(651)
        assert calls == [REPO]
    finally:
        gate.set()
        server.shutdown()
        server.server_close()


def test_the_page_leads_with_plain_words_and_keeps_history_apart(board):
    """Owner feedback on #55: the top says what it waits on and what waits on it, in words; no state names, no
    superseded cards (a replaced card is shown as the correction that carries its work); history is listed apart."""
    d = _detail(board, 651)
    waits = {w["number"]: w for w in d["graph"]["waits_on"]}
    assert set(waits) == {877, 845, 888}                       # #696 is replaced: #877 stands in for it
    assert waits[877]["text"] == "accepted, waiting to merge (replaces #696, which this depends on)"
    assert waits[845]["text"] == "not started (this depends on it)"
    assert waits[888]["text"] == "running on WIN; working in the same files" and waits[888]["live"] is True
    assert d["graph"]["waiting_on_it"] == [] and d["graph"]["history"] == []
    assert d["decides"]["why"].startswith("it cannot start yet; it waits on #877 (accepted, waiting to merge")
    assert "superseded" not in d["decides"]["why"]
    d888 = _detail(board, 888)
    (w,) = d888["graph"]["waiting_on_it"]
    assert (w["number"], w["live"], w["text"]) == (651, True, "ready to start; cannot start while this holds its files")
    d640 = _detail(board, 640)
    assert d640["graph"]["waits_on"] == [] and {h["number"] for h in d640["graph"]["history"]} == {696, 890}
    assert all("probably waited on it" in h["text"] for h in d640["graph"]["history"])
    d842 = _detail(board, 842)
    (w,) = d842["graph"]["waiting_on_it"]
    assert (w["number"], w["text"]) == (877, "accepted, waiting to merge; it corrects this")


def test_milestone_scope_leaves_out_replaced_and_cancelled_cards(board):
    """Owner feedback on #55: the Hold kit went through five cards, three of them replaced by corrections; it is
    "3 of 3 done", not "3 of 5"."""
    from workcard import forecast
    cfg, q, ctl = board
    for n in (640, 696, 842, 877, 890):
        i = q.get(REPO, n)
        i.body = i.body.replace("goal:", "milestone: Hold kit\ngoal:", 1)
        q._save(i)
    counts = forecast.milestone_counts(q.list(REPO))
    assert counts["Hold kit"] == {"scope": 3, "done": 3}          # #696 and #842 are superseded: not scope
    q.set_state(REPO, 890, "cancelled")
    assert forecast.milestone_counts(q.list(REPO))["Hold kit"] == {"scope": 2, "done": 2}


def test_a_failed_issue_listing_still_answers_the_task_page_and_names_the_error(board):
    """Re-check of #55: with gh logged out the page used to get 503 "building" forever. Once a build has finished the
    answer comes from the control record and says which repo's listing failed and why."""
    cfg, q, ctl = board

    def broken(repo, state=None):
        raise RuntimeError("gh: not logged in")
    q.list = broken
    server = make_server(cfg, q, ctl, port=0, read_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/state?wait=30", timeout=60) as r:
            st = json.loads(r.read())
        assert st["warnings"] == ["issues acme/app: RuntimeError: gh: not logged in"]
        with urllib.request.urlopen(base + "/api/task?key=acme/app%23888", timeout=60) as r:
            d = json.loads(r.read())
        assert d["warnings"] == ["could not list issues for acme/app: RuntimeError: gh: not logged in"]
        assert d["state"] == "claimed" and d["decides"] == {"who": "WIN", "why": "it is running there (generation 2)"}
        assert d["findings"][0]["icon"] == why.WARN and d["findings"][0]["text"].startswith("its issue is not in the last issue listing")
        assert not any("does not parse" in f["text"] for f in d["findings"])
        with pytest.raises(urllib.error.HTTPError) as e:        # no issue and no record: still a plain 404, with the reason
            urllib.request.urlopen(base + "/api/task?key=acme/app%234242", timeout=60)
        assert e.value.code == 404 and json.loads(e.value.read())["warnings"]
    finally:
        server.shutdown()
        server.server_close()


def test_a_record_without_its_issue_uses_the_record_state_not_the_card(board):
    cfg, q, ctl = board
    recs = {r["key"]: r for r in state.all_tasks(ctl.root)}
    d = taskgraph.task_detail(cfg, key(877), [], recs, [], [], [], [], [], None)   # no issues listed at all
    assert d["state"] == "accepted" and d["decides"] == {"who": "the merge queue", "why": "accepted; it lands on the queue's next pass"}
    assert d["findings"][0]["text"].startswith("its issue is not in the last issue listing")
    d = taskgraph.task_detail(cfg, key(888), [], recs, [], [], [], [], [], None)
    assert d["decides"]["who"] == "WIN"
    # a worker's own reason is not "nothing blocks it" (work why prints no ✔ line then either)
    found = [(why.NOTE, "WIN: This machine lacks: unity.")]
    assert why.next_move(cfg, key(1), "ready", object(), {"state": "ready"}, found) == {"who": "nobody yet", "why": "no worker has taken it: WIN: This machine lacks: unity."}


def test_only_a_workers_reason_for_this_card_makes_the_headline(board):
    """An idle note ("<host> idle: ...") is about the machine, not this card: it never turns "a worker claims it" into
    "nobody yet"; a worker's reason for this card does."""
    cfg = board[0]
    idle = [(why.NOTE, "lap2 idle: 3 ready task(s) not started. First: lacks unity.")]
    assert why.next_move(cfg, key(1), "ready", object(), {"state": "ready"}, idle) == {"who": "a worker", "why": "nothing blocks it; the next free worker claims it"}
    both = idle + [(why.NOTE, "WIN: This machine lacks: unity.")]
    assert why.next_move(cfg, key(1), "ready", object(), {"state": "ready"}, both) == {"who": "nobody yet", "why": "no worker has taken it: WIN: This machine lacks: unity."}

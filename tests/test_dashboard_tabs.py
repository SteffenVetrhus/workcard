"""Dashboard tabs: production (forecast, burn-up, critical path, costs), build & QA trends, assets."""
import json
import threading
import urllib.request
from datetime import timedelta

from workcard.dashboard import build_state, make_server
from workcard.util import iso, now, write_json
from tests.test_dashboard import world  # noqa: F401  (fixture)


def enrich(cfg, q):
    root = cfg.control_dir
    cfg.milestones = [{"name": "Vertical slice", "due": "2099-01-01"}]
    for n in (3, 4, 5, 6, 7):                                 # put the leaves in the milestone
        i = q.get("acme/app", n)
        i.body = i.body.replace("goal:", "milestone: Vertical slice\ngoal:")
        q._save(i)
    for d, done in (("2026-10-28", 0), ("2026-10-29", 1)):
        write_json(root / "history" / f"{d}.json", {"date": d, "milestones": {"Vertical slice": {"scope": 5, "done": done}}})
    for k, (v, ok) in enumerate([(14.0, True), (21.5, False)]):
        write_json(root / "metrics" / "playtest-marsh" / f"r{k}.json",
                   {"run_id": f"r{k}", "at": iso(now() - timedelta(days=2 - k)), "values": {"frame_ms_p95": v},
                    "checks": [{"metric": "frame_ms_p95", "rule": "<= 16.6", "value": v, "ok": ok}], "ok": ok})
    write_json(root / "locks" / "a.json", {"repo": "acme/app", "pattern": "Assets/Scenes/Marsh.unity", "owner": "me@desk",
                                           "reason": "lighting", "expires_at": iso(now() + timedelta(hours=2))})
    shot = cfg.home / "artifacts" / "shot_Overview.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    outside = cfg.home.parent / "outside.png"
    outside.write_bytes(b"\x89PNG")
    write_json(root / "runs" / "acme__app" / "7" / "r9" / "result.json",
               {"key": "acme/app#7", "run_id": "r9", "ok": False, "finished_at": iso(),
                "artifacts": [str(shot), str(outside), "https://example.invalid/render.png", str(shot.with_suffix(".txt"))],
                "metric_checks": [{"metric": "frame_ms_p95", "rule": "<= 16.6", "value": 21.5, "ok": False}]})


def test_production_build_and_asset_views(world):
    cfg, q, ctl = world
    enrich(cfg, q)
    st = build_state(cfg, q, ctl)
    (m,) = st["production"]["milestones"]
    assert (m["name"], m["scope"], m["done"], m["status"]) == ("Vertical slice", 5, 1, "on track")
    assert st["production"]["burnup"]["Vertical slice"] == {"dates": ["2026-10-28", "2026-10-29"], "scope": [5, 5], "done": [0, 1]}
    assert st["production"]["costs"]["by_feature"][0]["name"] in {"acme/app#1", "acme/app#2"}
    (s,) = st["build"]["series"]
    assert s["name"] == "playtest-marsh" and s["ok"] is False and s["rules"] == {"frame_ms_p95": "<= 16.6"}
    assert [p["ok"] for p in s["metrics"]["frame_ms_p95"]] == [True, False]
    assert st["build"]["failing"][0]["key"] == "acme/app#7"
    assert st["assets"]["locks"][0]["pattern"] == "Assets/Scenes/Marsh.unity"
    assert [g["name"] for g in st["assets"]["gallery"]] == ["shot_Overview.png", "outside.png", "render.png"]


def test_gallery_serves_only_allowed_local_images(world):
    cfg, q, ctl = world
    enrich(cfg, q)
    server = make_server(cfg, q, ctl, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/state", timeout=30) as r:
            st = json.loads(r.read())
        srcs = [g["src"] for g in st["assets"]["gallery"]]
        assert srcs[1] == "https://example.invalid/render.png" and len(srcs) == 2   # outside.png dropped
        assert str(cfg.home) not in json.dumps(st["assets"])                          # no local paths sent
        ev = {e["name"]: e["src"] for t in st["tasks"] if t["key"] == "acme/app#7" for e in t["evidence"]}
        assert ev["shot_Overview.png"] == srcs[0] and ev["render.png"] == "https://example.invalid/render.png"
        assert ev["outside.png"] is None and str(cfg.home) not in json.dumps(st["tasks"])   # unserved: name only
        with urllib.request.urlopen(base + srcs[0], timeout=30) as r:
            assert r.headers["Content-Type"] == "image/png" and r.read().startswith(b"\x89PNG")
        with urllib.request.urlopen(base + srcs[0], timeout=30) as r:                 # stable id across refreshes
            assert r.status == 200
    finally:
        server.shutdown()
        server.server_close()

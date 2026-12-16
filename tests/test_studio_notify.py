"""Game-studio round, part 4: Discord notifications against a local stand-in webhook."""
import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from workcard.config import Config, RepoCfg
from workcard.notify import Notifier
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from tests.test_studio_assets import LocalControl

SECRET = "dummy-webhook-token-0099"


@pytest.fixture
def hook(monkeypatch):
    posts = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("FOREMAN_TEST_DISCORD", f"http://127.0.0.1:{server.server_address[1]}/api/webhooks/1/{SECRET}")
    yield posts
    server.shutdown()


def world(tmp_path, **notify):
    cfg = Config(home=tmp_path / "h", host="lap1", repos=[RepoCfg("acme/game")], queue_backend="github",
                 daily_tokens={"claude": 1000}, monthly_usd={"claude-api": 100},
                 notify={"discord_webhook_env": "FOREMAN_TEST_DISCORD", **notify})
    q = FileQueue(tmp_path / "q")
    mk = lambda t, state, **c: q.create("acme/game", t, render_body(TaskCard(**c)), [f"fm:{state}"])
    mk(f"Validator {SECRET}", "blocked", goal="zone validators exist", acceptance=["x"])            # 1
    mk("Marsh zone", "planned", goal="ship the marsh zone", size="epic")                            # 2
    mk("Spawn tables", "proposed", goal="spawn tables for the marsh", acceptance=["x"], parent=2)   # 3
    return cfg, q, LocalControl(cfg)


def scan(n, q, **kw):
    results = [{"key": "acme/game#1", "run_id": "r1", "ok": False}]
    series = {"nightly-build": [{"run_id": "n1", "ok": False, "checks": [{"metric": "build_size_mb", "ok": False}]}]}
    forecasts = [{"name": "Vertical slice", "status": "at risk", "due": "2026-12-01", "p50": "2026-11-28",
                  "p85": "2026-12-06", "remaining": 7}]
    return n.scan(q.list("acme/game"), results, {"claude": 900}, {"claude-api": 85.0}, forecasts, series,
                  local=kw.get("local", datetime(2026, 11, 2, 10, 0)))


def test_each_event_is_posted_once_without_secrets_or_pings(tmp_path, hook):
    cfg, q, ctl = world(tmp_path, digest_at="09:00")
    n = Notifier(cfg, ctl)
    sent = scan(n, q)
    kinds = " ".join(p["content"] for p in hook)
    for needle in ("Blocked** acme/game#1", "approval** acme/game#2", "claude** at 90%", "claude-api** at 85%",
                   "Vertical slice is at risk", "nightly-build failed", "daily digest"):
        assert needle in kinds, needle
    assert len(sent) == len(hook) == 7
    assert SECRET not in json.dumps(hook) and all(p["allowed_mentions"] == {"parse": []} for p in hook)
    assert "<https://github.com/acme/game/issues/1>" in hook[0]["content"]
    assert scan(n, q) == [] and len(hook) == 7                          # already sent: nothing new
    other_worker = Notifier(Config(**{**cfg.__dict__, "host": "lap2"}), LocalControl(cfg))
    assert scan(other_worker, q) == []                                  # recorded in the control repo


def test_event_filter_and_disabled_without_webhook(tmp_path, hook, monkeypatch):
    cfg, q, ctl = world(tmp_path, events=["blocked"])
    assert [p["content"][:12] for p in (scan(Notifier(cfg, ctl), q) and hook)] == ["🛑 **Blocked*"]
    monkeypatch.delenv("FOREMAN_TEST_DISCORD")
    cfg2, q2, ctl2 = world(tmp_path / "b")
    assert not Notifier(cfg2, ctl2).enabled and scan(Notifier(cfg2, ctl2), q2) == []


def test_webhook_variable_is_kept_from_agents_and_checks(tmp_path, monkeypatch):
    from workcard.worker import Worker
    monkeypatch.setenv("FOREMAN_TEST_DISCORD", "https://discord.example/api/webhooks/1/" + SECRET)
    cfg = Config(home=tmp_path / "h", host="lap1", vendors=["claude"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"claude": {"kind": "claude", "command": __import__("sys").executable}},
                 notify={"discord_webhook_env": "FOREMAN_TEST_DISCORD"})
    w = Worker(cfg, queue=FileQueue(tmp_path / "q"), control=LocalControl(cfg), log=lambda m: None)
    assert "FOREMAN_TEST_DISCORD" not in w.scrubbed_env()
    assert "FOREMAN_TEST_DISCORD" not in w.adapters["claude"].child_env()
    assert SECRET not in w.redact(f"oops {SECRET}")


def test_review_alert_waits_for_authoritative_published_result(tmp_path, hook):
    cfg, q, ctl = world(tmp_path, events=["review"])
    number = q.create("acme/game", "Review the HUD", "x", ["fm:verified"])
    key = f"acme/game#{number}"
    sha = "a" * 40
    pr = "https://github.com/acme/game/pull/9"
    n = Notifier(cfg, ctl)

    assert scan(n, q) == []
    assert ctl.claim(key, "r1", "claude") == 1
    assert ctl.submit(key, "r1", 1, None, "verified", {"verified": {"sha": sha}})
    assert scan(n, q) == []

    ctl.mark_published(key, 1, pr)
    assert len(scan(n, q)) == 1
    assert hook[0]["content"] == f"🔎 **Ready for review** {key} Review the HUD at `{sha}` <{pr}>"
    other_worker = Notifier(Config(**{**cfg.__dict__, "host": "lap2"}), LocalControl(cfg))
    assert scan(other_worker, q) == []
    assert len(hook) == 1

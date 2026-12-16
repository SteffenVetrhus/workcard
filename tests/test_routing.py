"""Vendor routing: team.toml `[routing.substitute]` lets a card that asks for one agent run on another, cards can opt
out, the setting reloads without a restart, and `work status` says when an idle vendor was kept off by the card's agent."""
import sys

from workcard import board, config
from workcard.control import ControlRepo
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.worker import Worker

SUB = {"kind": "claude", "command": sys.executable}
CODEX = {"kind": "codex", "command": sys.executable}
ROUTE = {"substitute": {"claude": ["codex"]}}

CLAUDE = TaskCard(goal="add a quest giver", acceptance=["true"], requires={"agent": "claude"})
STRICT = TaskCard(goal="add a quest giver", acceptance=["true"], requires={"agent": "claude", "agent_strict": True})
UNITY = TaskCard(goal="wire the bag screen", acceptance=["true"], requires={"agent": "claude", "caps": ["unity"]})


def _worker(env, vendors=("claude", "codex"), **kw):
    cfg = env["make_cfg"]("lap1", vendors=list(vendors), adapters={"claude": SUB, "codex": CODEX},
                          prefer=["codex", "claude"], **kw)
    return Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)


def test_claude_card_runs_on_codex_when_routed(env):
    assert _worker(env).match(CLAUDE, {}, {}) == ("claude", "agent")              # today: never codex
    assert _worker(env, routing=ROUTE).match(CLAUDE, {}, {}) == ("codex", "agent")  # prefer orders the substitute first


def test_substitute_respects_caps_and_fallback(env):
    w = _worker(env, routing=ROUTE, daily_tokens={"codex": 100})
    assert w.match(CLAUDE, {"codex": 99}, {}) == ("codex", "agent")
    assert w.match(CLAUDE, {"codex": 100}, {}) == ("claude", "agent")              # codex capped: back to claude


def test_strict_card_and_kept_caps_stay_on_the_named_agent(env):
    w = _worker(env, routing=ROUTE)
    assert w.match(STRICT, {}, {}) == ("claude", "agent")
    w = _worker(env, routing={**ROUTE, "keep_caps": ["unity"]})
    w.caps = ["unity"]
    assert w.match(UNITY, {}, {}) == ("claude", "agent")
    assert parse_card(render_body(STRICT)).requires.agent_strict is True


def test_capped_substitute_never_stalls_the_named_agent(env):
    w = _worker(env, routing=ROUTE, daily_tokens={"codex": 100}, fallback_to_subscription=False)
    assert w.match(CLAUDE, {"codex": 100}, {}) == ("claude", "agent")   # same as without [routing]
    assert w.match(CLAUDE, {"codex": 99}, {}) == ("codex", "agent")


def test_keep_caps_uses_the_prefix_rule(env):
    w = _worker(env, routing={**ROUTE, "keep_caps": ["unity"]})
    w.caps = ["unity-6000.0.23f1"]
    versioned = TaskCard(goal="wire the bag screen", acceptance=["true"],
                         requires={"agent": "claude", "caps": ["unity-6000.0"]})
    assert w.match(versioned, {}, {}) == ("claude", "agent")


def test_keep_caps_counts_caps_implied_by_the_checks(env):
    w = _worker(env, routing={**ROUTE, "keep_caps": ["unity"]})
    w.caps = ["unity-6000.0.23f1"]
    implied = TaskCard(goal="wire the bag screen", acceptance=[{"cmd": "true", "unity": True}],
                       requires={"agent": "claude"})
    assert "unity" in w.implied_caps(implied)
    assert w.match(implied, {}, {}) == ("claude", "agent")
    assert w.match(CLAUDE, {}, {}) == ("codex", "agent")


def test_idle_vendor_reason_names_the_agent_mismatch(env):
    w = _worker(env, vendors=("codex",))
    assert w.match(CLAUDE, {}, {}) is None
    assert w._match_reason.startswith("codex idle on lap1: card needs agent claude (no [routing] substitute).")
    w = _worker(env, vendors=("codex",), routing=ROUTE)
    assert w.match(STRICT, {}, {}) is None and "(requires.agent_strict)" in w._match_reason
    assert w.match(CLAUDE, {}, {}) == ("codex", "agent")


def test_capped_claude_with_idle_codex_says_both(env):
    w = _worker(env, daily_tokens={"claude": 10})
    assert w.match(CLAUDE, {"claude": 10}, {}) is None
    assert "codex idle on lap1: card needs agent claude" in w._match_reason
    assert "claude reached its daily token cap" in w._match_reason


def test_fm_status_shows_the_mismatch(env):
    from workcard import approval
    w = _worker(env, vendors=("codex",))
    w.queue.create("acme/app", "quest giver", render_body(CLAUDE), ["fm:ready"])
    ctl = ControlRepo(w.cfg)
    approval.record(ctl, [w.queue.get("acme/app", 1)], "test")
    w.serve(once=True)
    w.heartbeat()
    ctl.refresh()
    line = next(x for x in board.status_lines(w.cfg, w.queue, ctl) if "quest giver" in x)
    assert "← codex idle on lap1: card needs agent claude (no [routing] substitute)" in line


def test_routing_reloads_without_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    (tmp_path / "control").mkdir()
    worker_toml = tmp_path / "worker.toml"
    worker_toml.write_text('host = "lap1"\n', encoding="utf-8")
    team = tmp_path / "control" / config.TEAM_FILE
    team.write_text('prefer = ["codex", "claude"]\n', encoding="utf-8")
    cfg = config.load(worker_toml)
    assert cfg.routing == {}
    team.write_text('prefer = ["codex", "claude"]\n[routing]\nkeep_caps = ["unity"]\n[routing.substitute]\n'
                    'claude = ["codex"]\n', encoding="utf-8")
    config.reload_shared(cfg)
    assert cfg.routing == {"keep_caps": ["unity"], "substitute": {"claude": ["codex"]}}
    assert config.needs_restart({}, {"routing": cfg.routing}) == []
    assert cfg.substitutes(CLAUDE) == (["codex"], "")

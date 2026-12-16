"""2026-12-11: effort is a setting, not wording in the brief; budgets calibrate on each vendor's latest setup."""
from __future__ import annotations

from workcard.adapters.base import RunContext
from workcard.adapters.claude import ClaudeAdapter
from workcard.adapters.codex import CodexAdapter
from workcard.config import adapter_effort_problems
from workcard.ledger import Ledger
from workcard.planner import MIN_SAMPLES, calibrate, current_setups
from workcard.protocol import build_prompt


class _Ledger:
    card = {"acceptance": ["python -I tools/check.py"]}


def _ctx(tmp_path):
    return RunContext("acme/app#7", tmp_path / "wt", tmp_path / "wt" / ".foreman", "", _Ledger(), tmp_path / "l",
                      private_dir=tmp_path / "private")


# -- the brief no longer tells the model how to reason ----------------------------------------------------------
def test_the_builder_brief_says_nothing_about_how_to_reason():
    text = build_prompt({"key": "acme/app#7", "title": "t", "card": {"goal": "g", "acceptance": ["true"]}})
    assert "reasoning" not in text.lower() and "be brief" not in text.lower()


# -- effort is passed through the CLI's own control -------------------------------------------------------------
def test_claude_effort_becomes_the_effort_flag(tmp_path):
    cmd = ClaudeAdapter({"effort": "High"}).build_command(_ctx(tmp_path))
    i = cmd.index("--effort")
    assert cmd[i + 1] == "high" and cmd[-2] == "--settings"
    assert "--effort" not in ClaudeAdapter().build_command(_ctx(tmp_path))       # unset: the CLI's own default


def test_an_effort_written_in_args_wins(tmp_path):
    a = ClaudeAdapter({"effort": "high", "args": ["--permission-mode", "acceptEdits", "--effort", "low"]})
    cmd = a.build_command(_ctx(tmp_path))
    assert cmd.count("--effort") == 1 and a.effort_level() == "low"
    c = CodexAdapter({"effort": "high", "args": ["-c", "model_reasoning_effort=minimal"]})
    assert c.effort_args() == [] and c.effort_level() == "minimal"


def test_codex_effort_becomes_a_config_override(tmp_path):
    cmd = CodexAdapter({"effort": "xhigh"}).build_command(_ctx(tmp_path))
    assert cmd == ["codex", "exec", "--json", "--sandbox", "workspace-write", "-c", 'model_reasoning_effort="xhigh"', "-"]


def test_a_level_the_cli_does_not_take_is_left_out_and_reported(tmp_path):
    assert ClaudeAdapter({"effort": "minimal"}).effort is None                   # a codex level, not a claude one
    assert "--effort" not in ClaudeAdapter({"effort": "minimal"}).build_command(_ctx(tmp_path))
    problems = adapter_effort_problems({"adapters": {
        "claude": {"effort": "minimal"}, "codex": {"effort": "high"}, "claude-api": {"kind": "claude", "effort": "max"},
        "agy": {"kind": "generic", "command": "agy", "effort": "high"}}})
    assert len(problems) == 2
    assert "[adapters.claude] effort = 'minimal' is not a claude level" in problems[0]
    assert "[adapters.agy] effort: the generic adapter has no effort setting" in problems[1]


# -- the model a run used reaches its result --------------------------------------------------------------------
def test_the_ledger_keeps_the_reported_model(tmp_path):
    led = Ledger.create(tmp_path, {"budget": {"minutes": 60}}, {"key": "acme/app#7"}, measures={"tokens"})
    assert led.state().get("model") is None
    led.record("model", model="claude-opus-5-5")
    assert led.state()["model"] == "claude-opus-5-5"


# -- calibration on each vendor's latest setup ------------------------------------------------------------------
def _runs(n, tokens, vendor="claude", model=None, effort=None, at="2026-12-01T00:00:00Z", size="S"):
    r = {"size": size, "ok": True, "type": "agent", "vendor": vendor, "finished_at": at,
         "usage": {"minutes": 10, "tool_calls": 20, "tokens": tokens, "files": 2}}
    if model:
        r["model"] = model
    if effort:
        r["effort"] = effort
    return [dict(r) for _ in range(n)]


def test_runs_on_an_older_model_stop_counting():
    old = _runs(20, 50_000, at="2026-11-01T00:00:00Z")                          # recorded before results had a model
    new = _runs(MIN_SAMPLES, 150_000, model="claude-opus-5-5", effort="high", at="2026-12-10T00:00:00Z")
    assert current_setups(old + new) == {("claude", "claude-opus-5-5", "high")}
    s = calibrate(old + new)["S"]
    assert s["source"] == "calibrated" and s["tokens"] == 180_000 and s["samples"] == MIN_SAMPLES
    assert s["setups"] == ["claude claude-opus-5-5 high"]


def test_too_few_runs_on_the_new_setup_falls_back_to_the_default():
    old = _runs(20, 50_000, at="2026-11-01T00:00:00Z")
    new = _runs(MIN_SAMPLES - 1, 150_000, model="claude-opus-5-5", at="2026-12-10T00:00:00Z")
    s = calibrate(old + new)["S"]
    assert s["source"] == "default" and s["tokens"] == 200_000 and s["samples"] == MIN_SAMPLES - 1


def test_a_card_gets_the_largest_budget_of_the_vendors_that_may_run_it():
    claude = _runs(MIN_SAMPLES, 100_000, model="claude-opus-5-5")
    codex = _runs(MIN_SAMPLES, 300_000, vendor="codex", effort="high")
    for r in codex:
        r["usage"]["tool_calls"] = 5
    s = calibrate(claude + codex)["S"]
    assert s["tokens"] == 360_000 and s["tool_calls"] == 24                     # each metric's largest p75, plus 20%
    assert s["samples"] == 2 * MIN_SAMPLES and s["setups"] == ["claude claude-opus-5-5", "codex high"]


def test_results_without_any_setup_still_calibrate_as_before():
    runs = [{"size": "S", "ok": True, "type": "agent",
             "usage": {"minutes": m, "tool_calls": 10 * m, "tokens": 1000 * m, "files": 2}} for m in range(1, 7)]
    s = calibrate(runs)["S"]
    assert s["source"] == "calibrated" and s["samples"] == 6 and s["setups"] == ["unrecorded"]

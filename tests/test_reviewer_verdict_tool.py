"""2026-11-26: a Claude reviewer reached "pass", called the Workcard verdict tool, was refused by its own permission
list and ended with "record it by hand"; the stop reminder then told it to run the builder's `work done`. #1707 lost six
review attempts this way and waited for a person."""
import json
from types import SimpleNamespace

from workcard import hooks
from workcard.adapters.claude import FOREMAN_MCP_TOOLS, ClaudeAdapter
from workcard.ledger import Ledger


def _run(tmp_path, role):
    run_dir = tmp_path / ".foreman"
    Ledger.create(run_dir, {"acceptance": [{"cmd": "dotnet test"}], "budget": {}},
                  {"key": "o/r#1", "title": "t", "run_id": "x", "vendor": "claude", "host": "h", "role": role})
    return run_dir


def _stop(tmp_path):
    out, _, code = hooks.claude("Stop", {"cwd": str(tmp_path)})
    assert code == 0
    return json.loads(out)["reason"] if out else ""


def test_a_reviewer_may_call_the_verdict_tool():
    assert "mcp__foreman__foreman_verdict" in FOREMAN_MCP_TOOLS
    assert "mcp__foreman__foreman_verdict" in ClaudeAdapter.allowed_tools({"acceptance": []})


def test_a_review_is_told_to_record_a_verdict_not_to_run_fm_done(tmp_path, monkeypatch):
    monkeypatch.delenv("FOREMAN_RUN_DIR", raising=False)
    _run(tmp_path, "review-independent")
    reason = _stop(tmp_path)
    assert "work verdict pass" in reason and "work done" not in reason


def test_a_review_with_a_verdict_may_stop(tmp_path, monkeypatch):
    monkeypatch.delenv("FOREMAN_RUN_DIR", raising=False)
    run_dir = _run(tmp_path, "review-independent")
    (run_dir / "verdict.json").write_text("{}", encoding="utf-8")
    assert _stop(tmp_path) == ""


def test_a_builder_is_still_told_to_run_its_checks_and_fm_done(tmp_path, monkeypatch):
    monkeypatch.delenv("FOREMAN_RUN_DIR", raising=False)
    _run(tmp_path, "")
    reason = _stop(tmp_path)
    assert "work done" in reason and "dotnet test" in reason


# -- a review that ended without a verdict goes to another reviewer next -------------------------------------------
class _W:
    """Just enough of a worker for `_review_vendor` and `_silent_reviewers`."""
    from workcard.worker import Worker as _Worker
    _review_vendor, _silent_reviewers, _family = _Worker._review_vendor, _Worker._silent_reviewers, _Worker._family

    def __init__(self, reviews, families, task=None, limited=()):
        self.cfg = SimpleNamespace(reviews=reviews)
        self.adapters = {v: SimpleNamespace(family=f, remote=False) for v, f in families.items()}
        self.control = SimpleNamespace(task=lambda key: task or {})
        self._limited = set(limited)

    def _limits(self):
        return {v: {} for v in self._limited}

    def _review_usable(self, v):
        return v in self.adapters


FAMILIES = {"codex": "codex", "claude": "claude", "antigravity": "gemini"}


def _task(*history):
    return {"review_dispatch": {"independent": {"sha": "abc", "attempts": len(history), "history": list(history)}}}


def test_the_reviewers_that_went_silent_are_read_from_the_attempt_history():
    w = _W({"independent": {"vendor": "claude"}}, FAMILIES, _task(
        {"why": "no verdict", "detail": "claude wrote no verdict"}, {"why": "interrupted", "detail": "the worker was stopping"},
        {"why": "error", "detail": "no verdict was recorded"}))
    assert w._silent_reviewers("o/r#1", "abc", "independent") == {"claude"}
    assert w._silent_reviewers("o/r#1", "another-sha", "independent") == set()


def test_after_no_verdict_the_next_attempt_goes_to_another_reviewer_never_the_builder():
    w = _W({"independent": {"vendor": "claude"}}, FAMILIES)
    assert w._review_vendor("independent", "codex") == ("claude", False)
    assert w._review_vendor("independent", "codex", avoid={"claude"}) == ("antigravity", False)
    assert w._review_vendor("independent", "codex", avoid={"claude", "antigravity"}) == ("claude", False)   # none left
    only = _W({"independent": {"vendor": "claude"}}, {"codex": "codex", "claude": "claude"})
    assert only._review_vendor("independent", "codex", avoid={"claude"}) == ("claude", False)   # codex built it: not codex


def test_a_silent_reviewer_goes_last_when_the_bound_one_built_the_commit():
    w = _W({"independent": {"vendor": "codex"}}, FAMILIES)
    assert w._review_vendor("independent", "codex") == ("antigravity", False)
    assert w._review_vendor("independent", "codex", avoid={"antigravity"}) == ("claude", False)

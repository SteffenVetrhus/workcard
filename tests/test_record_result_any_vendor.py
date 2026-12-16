"""2026-11-26 audit, findings 3 and 4: a Claude or Antigravity session could finish a review, a lead triage or a
director turn and fail to record it (one door: an `work` command a permission rule could refuse; the output fallback
only read Codex events; the Stop hook told triage and director sessions to run the builder's checks and `work done`),
and the attempt was then repeated unchanged by the same vendor. Each test below pins one of the doors that was shut."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from workcard import hooks
from workcard.adapters import get_adapter
from workcard.adapters.base import RunContext
from workcard.adapters.claude import ClaudeAdapter, rule_path
from workcard.adapters.codex import CodexAdapter
from workcard.ledger import Ledger
from workcard.util import read_json
from workcard.worker import (Worker, _event_texts, _record_file, director_from_output, parse_lead_command,
                            verdict_from_output)
from tests.test_codex_verdict_file import review  # noqa: F401  (the fixture: a real checkout and a worker)


# -- 1. every local vendor is told to write the result file, and Claude is allowed to ---------------------------------
def test_every_local_vendor_gets_the_record_file_and_a_cloud_one_does_not(tmp_path):
    f = tmp_path / ".foreman" / "review-independent" / "verdict.json"
    agy = get_adapter("antigravity", {"kind": "generic", "command": "agy", "output": "stream-json"})
    for adapter in (ClaudeAdapter(), CodexAdapter(), agy):
        assert _record_file(adapter, f) == f.resolve(), adapter.name
    assert _record_file(SimpleNamespace(remote=True), f) is None
    assert _record_file(None, f) is None


def test_the_claude_review_brief_names_the_verdict_file(review):  # noqa: F811
    w, wt, team, issue, card, result, seen = review
    w._role_review_in("independent", issue, card, team, wt, result, "claude", ClaudeAdapter())
    path = str((wt / ".foreman" / "review-independent" / "verdict.json").resolve())
    assert path in seen["prompts"][0] and "cannot be refused" in " ".join(seen["prompts"][0].split())
    assert "work verdict pass --note" in seen["prompts"][0]            # in addition to the command, not instead of it


def _ctx(tmp_path, role):
    wt = tmp_path / "wt"
    run_dir = wt / ".foreman" / (role or "")
    led = Ledger.create(run_dir, {"acceptance": [{"cmd": "dotnet test"}], "budget": {}},
                        {"key": "o/r#1", "title": "t", "run_id": "x", "vendor": "claude", "host": "h", "role": role})
    return RunContext("o/r#1", wt, run_dir, "brief", led, run_dir / "agent.log", private_dir=tmp_path / "private")


@pytest.mark.parametrize("role", ["review-independent", "lead-review", "lead-triage", "director"])
def test_a_claude_session_that_only_judges_may_write_its_result_file_and_nothing_else(tmp_path, role):
    ctx = _ctx(tmp_path, role)
    cmd = ClaudeAdapter().build_command(ctx)
    allow = read_json(Path(cmd[cmd.index("--settings") + 1]))["permissions"]["allow"]
    base = rule_path(ctx.run_dir.resolve())
    for name in ("verdict.json", "triage.json", "director.json"):
        assert f"Write({base}/{name})" in allow and f"Edit({base}/{name})" in allow
    assert not any(r.startswith(("Write(", "Edit(")) and not r.startswith((f"Write({base}/", f"Edit({base}/")) for r in allow)
    # 5. no edit permission for tracked files: acceptEdits is gone for this session
    assert cmd[cmd.index("--permission-mode") + 1] == "default" and "acceptEdits" not in cmd


def test_a_claude_builder_keeps_accept_edits_and_gets_no_result_file_rule(tmp_path):
    cmd = ClaudeAdapter().build_command(_ctx(tmp_path, ""))
    allow = read_json(Path(cmd[cmd.index("--settings") + 1]))["permissions"]["allow"]
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert not any(r.startswith(("Write(", "Edit(")) for r in allow)


def test_a_permission_mode_the_team_set_on_purpose_is_left_alone():
    assert ClaudeAdapter.read_only_args(["--permission-mode", "bypassPermissions"]) == ["--permission-mode", "bypassPermissions"]
    assert ClaudeAdapter.read_only_args(["--permission-mode=acceptEdits", "--model", "x"]) == ["--permission-mode=default", "--model", "x"]


# -- 2. the output fallback reads Claude stream-json and Antigravity output --------------------------------------------
SESSION = "5b0c9a1e-0f5e-4a59-9d0e-3c1b4b8f7a10"


def _assistant(mid, *blocks):
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "type": "message", "role": "assistant", "model": "claude-opus-4-7", "content": list(blocks),
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 4, "cache_creation_input_tokens": 812, "cache_read_input_tokens": 20114, "output_tokens": 61}},
        "parent_tool_use_id": None, "session_id": SESSION})


def _tool_result(tid, content, is_error=False):
    return json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": tid, "type": "tool_result", "content": content, "is_error": is_error}]},
        "parent_tool_use_id": None, "session_id": SESSION})


def _claude_log(final_text, *middle):
    """A `claude -p --output-format stream-json --verbose` transcript: init, turns, the closing result event."""
    return "\n".join([
        json.dumps({"type": "system", "subtype": "init", "cwd": "C:\\\\reviews\\\\1707-independent", "session_id": SESSION,
                    "tools": ["Bash", "Read", "Grep", "Glob", "Edit", "Write", "mcp__foreman__foreman_verdict"],
                    "mcp_servers": [{"name": "foreman", "status": "connected"}], "model": "claude-opus-4-7",
                    "permissionMode": "default", "apiKeySource": "none"}),
        _assistant("msg_01", {"type": "text", "text": "I'll read the diff against the card's goal."}),
        _assistant("msg_02", {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {"file_path": "TASK.md"}}),
        # the brief itself, read back as a tool result: its example commands must never be taken for a decision
        _tool_result("toolu_01", 'Finish with exactly one command:\n  `work verdict pass --note "<one paragraph>"`\n'
                                 "  work verdict defect --note 'the brief quotes a defect'\n"),
        *middle,
        _assistant("msg_09", {"type": "text", "text": final_text}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 184211,
                    "duration_api_ms": 171004, "num_turns": 14, "result": final_text, "session_id": SESSION,
                    "total_cost_usd": 0.4172, "usage": {"input_tokens": 61, "cache_creation_input_tokens": 9120,
                                                         "cache_read_input_tokens": 301442, "output_tokens": 3888},
                    "permission_denials": [{"tool_name": "Bash", "tool_use_id": "toolu_07",
                                            "tool_input": {"command": "work verdict pass --note \"...\""}}]}),
    ]) + "\n"


def test_a_verdict_in_a_claude_stream_json_final_message_is_recorded(tmp_path):
    final = ('The new test fails when the guard is removed; the diff matches the goal.\n\n'
             'The shell refused the command, so here it is:\n\n'
             '`work verdict pass --note "The ash test bites: reverting line 41 fails it. Nothing else changed."`')
    (tmp_path / "agent.log").write_text(_claude_log(final), encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v and v["verdict"] == "pass" and v["from"] == "output"
    assert v["note"] == "The ash test bites: reverting line 41 fails it. Nothing else changed."


def test_a_verdict_a_claude_reviewer_only_ran_as_a_refused_command_is_recorded(tmp_path):
    refused = [
        _assistant("msg_05", {"type": "tool_use", "id": "toolu_07", "name": "Bash", "input": {
            "command": 'work verdict defect --note "The char test cannot fail: it asserts on its own fixture."',
            "description": "Record the verdict"}}),
        _tool_result("toolu_07", "Claude requested permissions to use Bash, but you haven't granted it yet.", True),
    ]
    (tmp_path / "agent.log").write_text(_claude_log("I could not record the verdict; please record it by hand.", *refused),
                                        encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v and v["verdict"] == "defect" and v["note"].startswith("The char test cannot fail")


def test_a_claude_session_that_gave_no_verdict_records_none_from_the_brief_it_read(tmp_path):
    (tmp_path / "agent.log").write_text(_claude_log('I ran out of ideas. The hook says `work verdict pass --note "..."`.'),
                                        encoding="utf-8")
    verdict_from_output(tmp_path)
    assert not (tmp_path / "verdict.json").exists()


def test_a_triage_and_a_director_decision_in_a_claude_stream_are_recorded(tmp_path):
    t, d = tmp_path / "t", tmp_path / "d"
    t.mkdir(), d.mkdir()
    (t / "agent.log").write_text(_claude_log(
        'The check names a path that does not exist.\n\nfm triage retry --note "Run it from tools/, the path is relative."'),
        encoding="utf-8")
    verdict_from_output(t)
    assert read_json(t / "triage.json")["action"] == "retry" and "relative" in read_json(t / "triage.json")["note"]
    (d / "agent.log").write_text(_claude_log(
        'Nothing a machine may decide.\n\n`work director owner --note "Pick: 1) widen scope 2) drop the check. Recommended: 1."`'),
        encoding="utf-8")
    director_from_output(d)
    got = read_json(d / "director.json")
    assert got["action"] == "owner" and got["note"].startswith("Pick: 1)") and got["from"] == "output"


def _agy_log(*pieces, response=None):
    """`agy --output-format stream-json`, as tests/fixtures/agy-stream-json.jsonl: the answer arrives in text_delta
    pieces of one agent_response step, then once more whole on the result event."""
    conv = "d8d8216b-b901-466f-9213-f2ff28e8d047"
    step = lambda i, **kw: json.dumps({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": i, **kw}})
    lines = [json.dumps({"event": "init", "conversation_id": conv, "init": {
        "model": "gemini-3.8-flash-high", "cwd": "C:\\\\reviews\\\\1728-independent", "tools": ["run_command", "view_file"],
        "permission_mode": "request-review"}}),
        step(0, state="DONE", step_type="user_input"),
        step(1, state="ACTIVE", step_type="agent_response", text_delta="Reading the diff.\n"),
        step(1, state="DONE", step_type="agent_response", text_delta="",
             usage={"input_tokens": 7073, "output_tokens": 43, "total_tokens": 7116}),
        step(2, state="DONE", step_type="tool_call"),
        *[step(3, state="ACTIVE", step_type="agent_response", text_delta=p) for p in pieces],
        step(3, state="DONE", step_type="agent_response", text_delta="\n", duration_seconds=3.9,
             usage={"input_tokens": 9000, "output_tokens": 120, "total_tokens": 9120})]
    if response is not None:
        lines.append(json.dumps({"event": "result", "result": {
            "conversation_id": conv, "status": "SUCCESS", "response": response, "duration_seconds": 41.2, "num_turns": 3,
            "usage": {"input_tokens": 16073, "output_tokens": 163, "total_tokens": 16236}}}))
    return "\n".join(lines) + "\n"


def test_a_verdict_in_an_antigravity_result_event_is_recorded(tmp_path):
    said = 'The sawpit frame matches the brief.\n\nfm verdict pass --note "Frame reads at standing height; logs sit on the slip."\n'
    (tmp_path / "agent.log").write_text(_agy_log("The sawpit frame ", "matches the brief.", response=said), encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v and v["verdict"] == "pass" and v["note"] == "Frame reads at standing height; logs sit on the slip."


def test_a_verdict_split_over_antigravity_text_deltas_is_recorded_when_no_result_event_came(tmp_path):
    (tmp_path / "agent.log").write_text(_agy_log("Two findings.\n\nfm verdict def", 'ect --note "The slip logs float ',
                                                 'above the ground by 12 cm."'), encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v and v["verdict"] == "defect" and v["note"] == "The slip logs float above the ground by 12 cm."


def test_plain_text_output_still_parses_and_tool_results_are_never_read():
    assert _event_texts("no events here\nfm verdict pass --note \"x\"\n") == ""
    texts = _event_texts(_claude_log("done"))
    assert "the brief quotes a defect" not in texts and "I'll read the diff" in texts
    assert parse_lead_command('work verdict pass --note "..."') is None           # a quoted reminder, not a decision
    assert parse_lead_command('work verdict pass --note "ok"') == ("verdict", "pass", "ok")


# -- 3. the Stop hook asks each role for its own recording step --------------------------------------------------------
def _run(tmp_path, role):
    run_dir = tmp_path / ".foreman"
    Ledger.create(run_dir, {"acceptance": [{"cmd": "dotnet test"}], "budget": {}},
                  {"key": "o/r#1", "title": "t", "run_id": "x", "vendor": "claude", "host": "h", "role": role})
    return run_dir


def _stop(tmp_path):
    out, _, code = hooks.claude("Stop", {"cwd": str(tmp_path)})
    assert code == 0
    return json.loads(out)["reason"] if out else ""


@pytest.mark.parametrize("role,cmd,name", [("lead-triage", "work triage retry", "triage.json"),
                                           ("director", "work director owner", "director.json"),
                                           ("lead-review", "work verdict pass", "verdict.json"),
                                           ("review-independent", "work verdict pass", "verdict.json")])
def test_each_judging_role_is_asked_for_its_own_step_and_may_stop_once_recorded(tmp_path, monkeypatch, role, cmd, name):
    monkeypatch.delenv("FOREMAN_RUN_DIR", raising=False)
    run_dir = _run(tmp_path, role)
    reason = _stop(tmp_path)
    assert cmd in reason and str(run_dir / name) in reason
    assert "dotnet test" not in reason and "work done" not in reason          # never the builder's instruction
    assert parse_lead_command(reason) is None                                      # quoted back, it is not a decision
    (run_dir / name).write_text("{}", encoding="utf-8")
    assert _stop(tmp_path) == ""


def test_another_roles_file_does_not_let_a_director_stop(tmp_path, monkeypatch):
    monkeypatch.delenv("FOREMAN_RUN_DIR", raising=False)
    run_dir = _run(tmp_path, "director")
    (run_dir / "verdict.json").write_text("{}", encoding="utf-8")
    assert "work director" in _stop(tmp_path)


# -- 4. rotation: void and failed attempts, by family, the lead too; a stand-in is named -------------------------------
class _W:
    """Just enough of a worker for the vendor choices."""
    _review_vendor, _silent_reviewers, _family = Worker._review_vendor, Worker._silent_reviewers, Worker._family
    _acting, _acting_lead, _lead_for_review, _by = Worker._acting, Worker._acting_lead, Worker._lead_for_review, Worker._by

    def __init__(self, families, reviews=None, task=None, limited=(), studio=None, adapters_cfg=None, remote=()):
        self.cfg = SimpleNamespace(reviews=reviews or {}, studio=studio or {}, adapters=adapters_cfg or {}, billing={})
        self.adapters = {v: SimpleNamespace(family=f, remote=v in remote, ask=None) for v, f in families.items()}
        self.control = SimpleNamespace(task=lambda key: task or {})
        self._limited = set(limited)

    def _limits(self):
        return {v: {"vendor": v, "until": "2026-11-29T16:30:00+00:00"} for v in self._limited}

    def _review_usable(self, v):
        a = self.adapters.get(v)
        return a is not None and not a.remote and v not in self._limited


FAMILIES = {"codex": "codex", "claude": "claude", "claude-api": "claude", "antigravity": "antigravity"}


def _task(role, *history):
    return {"review_dispatch": {role: {"sha": "abc", "attempts": len(history), "history": list(history)}}}


def test_void_and_failed_attempts_name_their_vendor_and_send_the_next_one_elsewhere():
    w = _W(FAMILIES, {"independent": {"vendor": "claude"}}, _task(
        "independent", {"why": "void", "detail": Worker._by("claude", "it changed the worktree")},
        {"why": "error", "detail": Worker._by("antigravity", "OSError: [WinError 206] The filename or extension is too long")},
        {"why": "limit", "detail": "[codex] not an ending that counts"}, {"why": "error", "detail": "no verdict was recorded"}))
    assert w._silent_reviewers("o/r#1", "abc", "independent") == {"claude", "antigravity"}
    one = _W(FAMILIES, {"independent": {"vendor": "claude"}}, _task(
        "independent", {"why": "void", "detail": "[claude] it changed the worktree"}))
    avoid = one._silent_reviewers("o/r#1", "abc", "independent")
    assert one._review_vendor("independent", "codex", avoid=avoid) == ("antigravity", False)


def test_a_billed_twin_of_a_silent_reviewer_does_not_follow_it():
    two = {"codex": "codex", "claude": "claude", "claude-api": "claude"}
    w = _W(two, {"independent": {"vendor": "claude"}})
    assert w._review_vendor("independent", "codex", avoid={"claude"}) == ("claude", False)    # not claude-api
    bound_built = _W(FAMILIES, {"independent": {"vendor": "codex"}})                           # silent family goes last
    assert bound_built._review_vendor("independent", "codex", avoid={"antigravity"}) == ("claude", False)
    assert bound_built._review_vendor("independent", "codex", avoid={"claude"}) == ("antigravity", False)


def test_a_lead_whose_attempt_ended_without_a_verdict_hands_the_next_one_to_a_lead_fallback():
    team = SimpleNamespace(lead="codex", name="Engine")
    hist = _task("lead", {"why": "no verdict", "detail": "codex wrote no verdict"})
    w = _W(FAMILIES, task=hist, studio={"lead_fallback": ["claude"]})
    vendor, why = w._lead_for_review(team, "o/r#1", "abc")
    assert vendor == "claude" and "ended without a verdict" in why
    assert w._lead_for_review(team, "o/r#1", "another-sha") == ("codex", "")                  # a new commit: the lead again
    assert _W(FAMILIES, task=hist)._lead_for_review(team, "o/r#1", "abc") == ("codex", "")    # no lead_fallback: as before
    both = _task("lead", {"why": "no verdict", "detail": "codex wrote no verdict"},
                 {"why": "void", "detail": "[claude] it changed the worktree"})
    assert _W(FAMILIES, task=both, studio={"lead_fallback": ["claude"]})._lead_for_review(team, "o/r#1", "abc")[0] == "codex"


def test_a_void_review_is_closed_with_its_vendor_and_a_stand_in_is_named_in_the_verdict_comment(review):  # noqa: F811
    w, wt, team, issue, card, result, seen = review
    ended, extras = [], []
    w._review_over = lambda issue_, sha, role, why, detail="": ended.append((why, detail)) or {}
    w.control.add_review = lambda key, s, who, role, verdict, note, **kw: (extras.append(kw) or seen["reviews"].append(
        (who, verdict, note)) or True, "ok")

    def session(adapter, issue_, card_, team_, wt_, run_dir, prompt, role, run_id, sha_, vendor=None):
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "verdict.json").write_text(json.dumps({"verdict": "pass", "note": "tests bite"}), encoding="utf-8")
        return {}
    w._lead_session = session
    agy = get_adapter("antigravity", {"kind": "generic", "command": sys.executable})
    v = w._role_review_in("independent", issue, card, team, wt, result, "antigravity", agy,
                          stand_in="stand-in for `claude`: claude's last attempt at this review ended without a verdict")
    assert v and v["verdict"] == "pass"
    said = seen["comments"][-1]
    assert "**Stand-in review** by `antigravity`" in said and "stand-in for `claude`" in said
    assert extras[-1]["extra"]["acting_vendor"] == "antigravity"
    w._role_review_in("independent", issue, card, team, wt, result, "antigravity", agy)
    assert "Stand-in" not in seen["comments"][-1]                                # the bound reviewer: nothing to say
    (wt / "README.md").write_text("tampered\n")
    assert w._role_review_in("independent", issue, card, team, wt, result, "antigravity", agy) is None
    assert ended[-1] == ("void", "[antigravity] it changed the worktree")


def test_a_review_that_fails_to_start_is_closed_with_its_vendor(review):  # noqa: F811
    w, wt, team, issue, card, result, seen = review
    w.cfg.reviews = {"independent": {"vendor": "fake"}}
    ended = []
    w._review_over = lambda issue_, sha, role, why, detail="": ended.append((why, detail)) or {}
    w._review_checkout = lambda *a: wt
    w._drop_review_checkout = lambda *a: None

    def boom(*a, **kw):
        raise OSError("[WinError 206] The filename or extension is too long")
    w._role_review_in = boom
    with pytest.raises(OSError):
        w._role_review_run("independent", issue, card, team, wt, result)
    assert ended == [("error", "[fake] OSError: [WinError 206] The filename or extension is too long")]


# -- 6. both the lead's vendor and its fallback are out: another local family stands in --------------------------------
def test_when_the_vendor_and_its_fallback_are_out_another_local_family_stands_in():
    w = _W(FAMILIES, limited={"codex", "claude"}, studio={"lead_fallback": ["claude"], "director_fallback": ["claude"]},
           adapters_cfg={"claude-api": {"kind": "claude", "env_from": {"ANTHROPIC_API_KEY": "FOREMAN_CLAUDE_API_KEY"}}})
    vendor, why = w._acting("codex", "lead_fallback")
    assert vendor == "antigravity" and "codex is over its usage limit" in why and "lead_fallback" in why
    assert w._acting("codex", "director_fallback")[0] == "antigravity"
    assert _W(FAMILIES, limited={"codex"}, studio={"lead_fallback": ["claude"]})._acting("codex", "lead_fallback") == (
        "claude", "codex is over its usage limit")                                # a listed fallback still goes first


def test_a_billed_or_cloud_vendor_never_stands_in_unless_a_fallback_names_it():
    fam = {"codex": "codex", "claude": "claude", "claude-api": "claude", "openai-api": "openai", "claude-cloud": "cloud"}
    cfg = {"claude-api": {"kind": "claude", "env_from": {"ANTHROPIC_API_KEY": "K"}},
           "openai-api": {"kind": "generic", "env_from": {"OPENAI_API_KEY": "K2"}}}
    w = _W(fam, limited={"codex", "claude"}, studio={"lead_fallback": ["claude"]}, adapters_cfg=cfg, remote={"claude-cloud"})
    vendor, why = w._acting("codex", "lead_fallback")
    assert vendor is None
    # the hold that remains names its end and how to lift it early
    assert "codex is over its usage limit until" in why and "once the limit lifts" in why and "work limits clear codex" in why
    named = _W(fam, limited={"codex", "claude"}, studio={"lead_fallback": ["claude", "openai-api"]}, adapters_cfg=cfg)
    assert named._acting("codex", "lead_fallback")[0] == "openai-api"


def test_a_vendor_that_is_not_limited_runs_itself():
    assert _W(FAMILIES)._acting("codex", "lead_fallback") == ("codex", "")

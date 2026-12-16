"""An agent repeating the same call with nothing changed is told to change approach (after Hermes Agent's tool-call
loop guardrail)."""
import json

from workcard.adapters.base import RunContext
from workcard.adapters.codex import CodexAdapter
from workcard.hooks import call_signature, handle
from workcard.ledger import Ledger


# -- the repeat guard ---------------------------------------------------------------------------------------------------
CARD = {"goal": "g", "acceptance": [{"cmd": "pytest"}], "budget": {"tool_calls": 1000, "minutes": 600},
        "scope": {"paths": ["**"]}}


def bash(cmd, out="1 failed"):
    return call_signature("Bash", {"command": cmd}, {"stdout": out})


def test_the_same_call_with_no_edit_in_between_is_flagged_on_the_third_and_every_fifth(tmp_path):
    led = Ledger.create(tmp_path / ".foreman", CARD, {"key": "a/b#1"})
    got = [led.record("tool", tool="Bash", call=bash("dotnet test", f"took {i}s")) for i in range(1, 11)]
    flagged = [i + 1 for i, m in enumerate(got) if any("repeat" in x for x in m)]
    assert flagged == [3, 5, 10]
    assert "no file was edited" in got[2][0] and "dotnet test" in got[2][0] and "work checkpoint" in got[2][0]
    assert led.state()["repeats"] == 3


def test_an_edit_in_between_resets_the_count_unless_the_output_is_the_same(tmp_path):
    led = Ledger.create(tmp_path / ".foreman", CARD, {"key": "a/b#1"})
    edit = call_signature("Edit", {"file_path": "src/a.py", "old_string": "x", "new_string": "y"}, {"ok": True})
    msgs = []
    for i in range(4):
        msgs += led.record("tool", tool="Bash", call=bash("dotnet test", f"{i} failed, took {i}s"))
        msgs += led.record("tool", tool="Edit", files=["src/a.py"],
                           call={**edit, "sig": f"edit{i}"})          # a different edit each time: real work
    assert not any("repeat" in m for m in msgs)
    for i in range(3):                                                 # edits, but the test says exactly the same
        msgs = led.record("tool", tool="Bash", call=bash("pytest -x", "1 failed: test_a"))
        led.record("tool", tool="Edit", files=["src/a.py"], call={**edit, "sig": f"e{i}"})
    assert any("same output" in m for m in msgs)


def test_the_runs_own_protocol_calls_are_never_repeats():
    assert call_signature("Bash", {"command": "work budget"}) is None
    assert call_signature("Bash", {"command": 'python -m workcard checkpoint "x"'}) is None
    assert call_signature("mcp__foreman__foreman_note", {"text": "x"}) is None
    assert call_signature("Read", {"file_path": "a.py"})["label"] == "Read: a.py"


def test_claude_hook_tells_the_agent_on_the_third_identical_call(tmp_path):
    Ledger.create(tmp_path / ".foreman", CARD, {"key": "a/b#1", "title": "t"})
    payload = {"cwd": str(tmp_path), "tool_name": "Bash", "tool_input": {"command": "dotnet build"},
               "tool_response": {"stdout": "error CS0103"}}
    outs = [handle("claude", "PostToolUse", json.dumps(payload))[0] for _ in range(3)]   # in process: this checkout
    assert outs[:2] == ["", ""]
    assert "repeat: you made this exact call 3 times" in json.loads(outs[2])["hookSpecificOutput"]["additionalContext"]


def test_codex_repeats_are_recorded_in_the_ledger(tmp_path):
    led = Ledger.create(tmp_path / ".foreman", CARD, {"key": "a/b#1"})
    ctx = RunContext("a/b#1", tmp_path, led.dir, "", led, tmp_path / "log")
    a = CodexAdapter()
    item = {"type": "item.completed", "item": {"type": "command_execution", "command": "bash -lc 'make test'",
                                               "aggregated_output": "FAIL"}}
    for _ in range(3):
        a.on_line(json.dumps(item), ctx)
    a.on_line(json.dumps({"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "foreman",
                                                             "tool": "foreman_budget"}}), ctx)
    warns = [json.loads(x) for x in (led.dir / "ledger.jsonl").read_text().splitlines()]
    assert [w["msg"] for w in warns if w["kind"] == "warn" and "repeat" in w["msg"]]
    assert led.state()["repeats"] == 1
    from workcard.runtools import budget
    assert "] repeat:" in budget(tmp_path)                             # where a Codex agent sees it

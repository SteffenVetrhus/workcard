import json
import subprocess
import sys

from workcard.ledger import Ledger

CARD = {"goal": "do the thing", "acceptance": [{"cmd": "pytest"}],
        "budget": {"tool_calls": 2, "tokens": 10**9, "minutes": 60, "files": 9},
        "scope": {"paths": ["src/**"], "forbid": []}}


def hook(event, payload, cwd):
    p = subprocess.run([sys.executable, "-m", "workcard", "hook", "claude", event],
                       input=json.dumps(payload), capture_output=True, text=True, cwd=cwd)
    return p.returncode, p.stdout, p.stderr


def test_claude_hook_cycle(tmp_path):
    Ledger.create(tmp_path / ".foreman", CARD, {"key": "a/b#1", "title": "t"})
    base = {"cwd": str(tmp_path)}
    rc, out, _ = hook("SessionStart", base, tmp_path)
    assert rc == 0 and "Workcard working protocol" in json.loads(out)["hookSpecificOutput"]["additionalContext"]

    rc, out, _ = hook("PostToolUse", {**base, "tool_name": "Edit",
                                      "tool_input": {"file_path": str(tmp_path / "README.md")}}, tmp_path)
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "outside the task scope" in ctx and "50%" in ctx

    rc, out, _ = hook("Stop", base, tmp_path)
    assert json.loads(out)["decision"] == "block"
    rc, out, _ = hook("Stop", {**base, "stop_hook_active": True}, tmp_path)
    assert out == ""

    (tmp_path / ".foreman" / "STOP").write_text("x")
    rc, _, err = hook("PreToolUse", {**base, "tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}, tmp_path)
    assert rc == 2 and "backstop" in err
    rc, _, _ = hook("PreToolUse", {**base, "tool_name": "Bash", "tool_input": {"command": "work checkpoint hi"}}, tmp_path)
    assert rc == 0


def test_hook_outside_foreman_run_is_silent(tmp_path):
    assert hook("PostToolUse", {"cwd": str(tmp_path), "tool_name": "Edit"}, tmp_path) == (0, "", "")

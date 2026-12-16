"""The MCP server as the Claude Code / Codex apps would drive it: over stdio JSON-RPC."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def server(env, tmp_path):
    home = tmp_path / "mcp-home"
    home.mkdir()
    (home / "worker.toml").write_text(
        f'host = "app"\n[control]\nurl = "{env["control"].replace(chr(92), "/")}"\n'
        f'[queue]\nbackend = "file"\npath = "{str(env["qdir"]).replace(chr(92), "/")}"\n'
        f'[[repos]]\nname = "acme/app"\n', encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-m", "workcard", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         text=True, encoding="utf-8", env={**os.environ, "FOREMAN_HOME": str(home)}, cwd=tmp_path)
    ids = iter(range(1, 1000))

    def rpc(method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            msg["id"] = next(ids)
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        return None if notify else json.loads(p.stdout.readline())

    def tool(name, **args):
        r = rpc("tools/call", {"name": name, "arguments": args})["result"]
        return r["isError"], r["content"][0]["text"]

    yield rpc, tool
    p.stdin.close()
    p.wait(timeout=10)


def test_handshake_and_tools(server):
    rpc, _ = server
    init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"]["name"] == "foreman"
    rpc("notifications/initialized", notify=True)
    names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
    assert {"foreman_create_task", "foreman_plan_context", "foreman_submit_plan", "foreman_approve"} <= names
    assert rpc("nope")["error"]["code"] == -32601


def test_in_app_breakdown_flow(server):
    rpc, tool = server
    rpc("initialize", {"protocolVersion": "2024-11-05"})
    err, text = tool("foreman_create_task", title="Ashen Marsh", card={"goal": "ship the Ashen Marsh zone", "size": "epic"})
    assert not err and "acme/app#1" in text and "fm:proposed" in text and "foreman_plan_context" in text

    err, text = tool("foreman_plan_context", number=1)
    ctx = json.loads(text)
    assert ctx["allowed_child_sizes"] == ["S", "M", "L"] and "Leaves are size S or M" in ctx["rules"]

    err, text = tool("foreman_submit_plan", number=1, children=[{"title": "bad", "goal": "x", "size": "S"}])
    assert err and "goal" in text

    err, text = tool("foreman_submit_plan", number=1, children=[
        {"title": "validators", "goal": "zone validator tests exist", "size": "S", "acceptance": ["pytest tests/zone"],
         "scope": {"paths": ["tests/zone/**"]}},
        {"title": "boss", "goal": "world boss encounter", "size": "L"}])
    assert not err and "#2 [S]" in text and "break these down next: #3" in text

    err, text = tool("foreman_tree", number=1)
    assert "fm:planned" in text and "#3 [L] fm:proposed" in text
    err, text = tool("foreman_approve", number=1)
    assert "released to fm:ready: #2" in text and "still need a plan: #3" in text
    err, text = tool("foreman_status")
    assert not err and "BOARD acme/app" in text


def test_run_tools_outside_a_run_report_errors(server):
    _, tool = server
    err, text = tool("foreman_budget")
    assert err and "not inside a foreman run" in text


@pytest.mark.parametrize("control_state", [None, "verified"])
def test_task_result_requires_verified_sha(control_state):
    from workcard.mcp_server import _task_result

    control = SimpleNamespace(task_run=lambda _: ({"state": control_state, "generation": 0}, None, {}, {}))
    issue = SimpleNamespace(key="acme/app#1", state="verified")
    data = _task_result(control, issue, ["lead"])
    assert data["state"] == control_state and data["queue_state"] == "verified"
    assert data["verified_sha"] is None
    assert "reconcile" in data["next_action"] and "work accept" not in data["next_action"]


@pytest.mark.parametrize(("result", "expected"), [
    ({"binary_violations": ["Assets/Hud.prefab"]}, "Forbidden file changes: Assets/Hud.prefab"),
    ({"metric_checks": [{"metric": "frame_ms_p95", "value": 19.4, "rule": "<= 16.6", "ok": False}]},
     "Failed quality gates: frame_ms_p95 = 19.4 (required <= 16.6)"),
])
def test_task_result_shows_blocking_worker_findings(result, expected):
    from workcard.mcp_server import _task_result

    control = SimpleNamespace(task_run=lambda _: ({"state": "blocked", "generation": 1}, None, result, {}))
    issue = SimpleNamespace(key="acme/app#1", state="blocked")
    data = _task_result(control, issue, ["lead"])
    assert data["blocker"] == expected
    assert all(data[key] == value for key, value in result.items())

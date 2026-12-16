"""Offline MCP handoff using the real worker and a disposable code repository."""
import getpass
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from workcard.worker import Worker
from tests.conftest import FAKE_AGENT, bare_repo, git
from tests.test_mcp import server  # noqa: F401  (a fixture: pytest passes it by name)
from tests.test_v1_fencing import wait_for

pytestmark = pytest.mark.slow


@pytest.mark.parametrize("scenario", ["verified", "failed-check", "moved-head"])
def test_hud_task_delivery(env, server, monkeypatch, scenario):
    tmp = env["tmp"]
    rpc, tool = server
    rpc("initialize", {"protocolVersion": "2025-06-18"})
    probe = Path(__file__).with_name("fixtures_hud_key_probe.py").read_text(encoding="utf-8-sig")
    code = bare_repo(tmp / "hud.git", {"inventory.key": "wrong-key\n", "probe.py": probe})
    env._code = code
    base = git("rev-parse", "main", cwd=code).stdout.strip()
    python = Path(sys.executable).as_posix()
    follow_up_cmd = f'"{python}" -c "print(\'follow-up ran\')"'
    if scenario == "moved-head":
        follow_up_cmd = "git -c user.name=probe -c user.email=probe@local commit --allow-empty -m moved"
    binding = "wrong-key" if scenario == "failed-check" else "physical-i"
    card = {
        "goal": "Pressing physical I opens the synthetic inventory HUD; write inventory.key",
        "size": "S", "base": base, "scope": {"paths": ["inventory.key"]},
        "acceptance": [{"cmd": f'"{python}" probe.py', "report": "hud-report.xml"},
                       follow_up_cmd],
    }

    def call(name, **args):
        error, response = tool(name, **args)
        assert not error, response
        print(name, response)
        return response

    def inspect(state):
        # A read-only MCP tool reuses its control clone for 120 s when "the worker's tick" refreshed it (control.READ_FRESH_S).
        # This server has its own home and no worker polling it, so its first read would hide every later change: age the stamp.
        stamp = tmp / "mcp-home" / "control" / ".git" / "fm-refreshed"
        if stamp.exists():
            os.utime(stamp, (0, 0))
        data = json.loads(call("foreman_task_result", number=1))
        assert data["state"] == state
        return data

    call("foreman_create_task", title="Open inventory with I", card=card)
    inspect("proposed")
    call("foreman_approve", number=1)
    inspect("ready")
    started, release = tmp / "started", tmp / "release"
    cfg = env["make_cfg"]("pilot-worker", adapters={"fake": {
        "kind": "generic", "command": sys.executable,
        "args": [FAKE_AGENT, "--started", str(started), "--hold", str(release), "--tag", binding],
    }})
    worker = Worker(cfg)
    thread = threading.Thread(target=worker.serve, kwargs={"once": True})
    thread.start()
    try:
        wait_for(started)
        claimed = inspect("claimed")
        assert claimed["worker"] == "pilot-worker" and claimed["generation"] == 1
        assert claimed["base_sha"] == base
    finally:
        release.touch()
        thread.join(timeout=120)
    assert not thread.is_alive()

    passed = binding == "physical-i"
    result = inspect("verified" if scenario == "verified" else "blocked")
    assert result["worker"] == "pilot-worker"
    assert result["evidence_valid"] == (scenario != "moved-head")
    check, follow_up = result["stages"]
    assert (check["total"], check["passed"], check["failed_count"], check["skipped"]) == (
        2, int(passed), int(not passed), 1)
    assert check["exit_code"] == int(not passed)
    assert follow_up["status"] == ("passed" if passed else "unrun")
    assert git("rev-parse", "main", cwd=code).stdout.strip() == base
    if not passed:
        assert "Physical I did not open inventory" in result["blocker"]
        assert check["failures"] == ["HudProbe.test_physical_i_opens_inventory"]
        assert result["verified_sha"] is None and result["tested_sha"] != base
        return

    if scenario == "moved-head":
        assert "HEAD moved" in result["blocker"]
        assert result["verified_sha"] is None
        assert not git("ls-remote", "--heads", code, "fm/*").stdout
        return

    sha = result["verified_sha"]
    assert sha == result["tested_sha"] != base
    assert git("diff", "--name-only", base, sha, cwd=code).stdout.strip() == "inventory.key"
    assert git("rev-parse", "fm/acme/app/1/g1", cwd=code).stdout.strip() == sha
    # The reviewer uses the existing CLI with its own local offline identity and config.
    home = tmp / "review-home"
    home.mkdir()
    (home / "worker.toml").write_text(
        f'reviewers = [{json.dumps(getpass.getuser())}]\n'
        f'[control]\nurl = "{Path(env["control"]).as_posix()}"\n'
        f'[queue]\nbackend = "file"\npath = "{env["qdir"].as_posix()}"\n'
        f'[[repos]]\nname = "acme/app"\nurl = "{Path(code).as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    for candidate, expected in [(base, 1), (sha, 0)]:
        args = [sys.executable, "-m", "workcard", "accept", "acme/app#1", "--sha", candidate]
        review = subprocess.run(args, capture_output=True, text=True)
        print("work accept", candidate, review.stdout, review.stderr)
        assert review.returncode == expected
        inspect("verified" if expected else "accepted")
    assert git("rev-parse", "refs/tags/fm/accepted/acme/app/1", cwd=code).stdout.strip() == sha
    assert git("rev-parse", "main", cwd=code).stdout.strip() == base

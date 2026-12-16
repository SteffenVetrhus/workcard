"""Cloud sessions as agents: the worker hands off a branch, waits for the marked commit, and verifies the
result itself. Uses tests/fake_cloud.py in place of `claude --cloud` (real git, no network, no tokens)."""
import sys
import threading
from pathlib import Path

import pytest

from workcard import approval
from workcard.adapters import get_adapter
from workcard.adapters.base import RunContext
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.conftest import git
from tests.test_safety import offline_worker

PY = sys.executable.replace("\\", "/")
FAKE_CLOUD = str(Path(__file__).with_name("fake_cloud.py"))


def exists(path):
    return f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"'


def cloud_cfg(env, host="lap1", **adapter):
    cfg = env["make_cfg"](host)
    cfg.vendors = ["cloud"]
    cfg.adapters = {"cloud": {"kind": "cloud", "command": sys.executable, "args": [FAKE_CLOUD],
                              "family": "claude", "poll_seconds": 0.2, "full_fetch_every": 2, **adapter}}
    cfg.backstop_grace_seconds = 0
    return cfg


def run_once(cfg, q):
    w = Worker(cfg, queue=q, log=lambda m: None)
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    assert not t.is_alive()
    return w


def file_at(env, sha, path):
    clone = env.tmp / "look"
    if not clone.exists():
        git("clone", "-q", env["code"], str(clone))
    git("fetch", "-q", "origin", sha, cwd=clone)
    return git("show", f"{sha}:{path}", cwd=clone).stdout


def task(q, goal, **kw):
    path = goal.split("write ")[-1] if "write " in goal else "never.txt"
    card = TaskCard(goal=goal, acceptance=kw.pop("acceptance", [exists(path)]), scope={"paths": ["**"]},
                    publish="push", budget=kw.pop("budget", {"minutes": 0.02}), **kw)
    return q.create("acme/app", goal, render_body(card), ["fm:ready"])


# -- unit ------------------------------------------------------------------------------------------------
def test_cloud_adapter_settings_and_command(tmp_path):
    a = get_adapter("claude-cloud", {"kind": "cloud", "command": "claude", "args": ["--cloud", "{instruction}"]})
    assert a.remote and a.family == "claude" and a.measures == ()
    from workcard.ledger import Ledger
    led = Ledger.create(tmp_path / "run", {"scope": {}}, {"key": "k"})
    ctx = RunContext("o/r#1", tmp_path, tmp_path, "brief", led, tmp_path / "log",
                     env={"FOREMAN_RUN_ID": "run-1", "FOREMAN_HANDOFF": "fm/o/r/1/g1-agent"})
    cmd = a.build_command(ctx)
    assert cmd[:2] == ["claude", "--cloud"] and ".foreman-task.md" in cmd[2] and "Foreman-Done: run-1" in cmd[2]
    a.on_line("Created session https://claude.ai/code/session_01AbC\n", ctx)
    assert ctx.env["FOREMAN_SESSION"] == "https://claude.ai/code/session_01AbC"
    assert get_adapter("x", {"kind": "cloud", "command": "codex"}).family == "codex"


def test_the_summary_skips_vendor_trailers():
    from workcard.adapters.cloud import summary
    # the final commit of a real Claude Code cloud session (probe on 2026-11-04)
    real = ("Add cloud probe file\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n"
            "Claude-Session: https://claude.ai/code/session_01X\nForeman-Done: probe-1\n")
    assert summary(real, "Foreman-Done: probe-1") == "Add cloud probe file"
    body = "did it\n\nWrote the quest log.\n\nSigned-off-by: a <a@b>\nForeman-Done: r"
    assert summary(body, "Foreman-Done: r") == "Wrote the quest log."


def test_cloud_runs_use_the_cloud_slot_not_the_local_agent_slots(tmp_path):
    w, _ = offline_worker(tmp_path, slots={"agent": 0, "cloud": 1})
    w.adapters["cloud"] = get_adapter("cloud", {"kind": "cloud", "command": sys.executable, "family": "claude"})
    card = TaskCard(goal="add the quest log view", acceptance=["x"], requires={"agent": "claude"})
    assert w.match(card, {}) == ("cloud", "cloud")
    w.cfg.slots["cloud"] = 0
    assert w.match(card, {}) is None and "slots" in w._match_reason


# -- end to end --------------------------------------------------------------------------------------------
@pytest.mark.slow
def test_a_cloud_session_does_the_work_and_the_worker_verifies_it(env):
    q = FileQueue(env["qdir"])
    task(q, "write quests/lantern.txt", budget={"minutes": 1})
    w = run_once(cloud_cfg(env), q)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", w.control.task_run("acme/app#1")[2]
    sha = rec["verified"]["sha"]
    assert file_at(env, sha, "quests/lantern.txt") == "from the cloud\n"
    names = git("ls-tree", "-r", "--name-only", sha, cwd=env.tmp / "look").stdout.split()
    assert ".foreman-task.md" not in names                              # the brief never reaches the result
    assert git("rev-list", "--count", f"{sha}^..{sha}", cwd=env.tmp / "look").stdout.strip() == "1"
    _, _, result, evidence = w.control.task_run("acme/app#1")
    assert evidence["valid"] and "Wrote the file" in result["agent_summary"]
    assert any("cloud session (https://claude.ai/code/session_FAKE123)" in c for c in q.comments("acme/app", 1))


@pytest.mark.slow
def test_a_session_that_pushes_to_its_own_branch_is_still_found(env):
    q = FileQueue(env["qdir"])
    task(q, "write quests/elsewhere.txt", budget={"minutes": 1})
    w = run_once(cloud_cfg(env), q)
    assert w.control.task("acme/app#1")["state"] == "verified"


@pytest.mark.slow
def test_a_session_that_reports_blocked_is_not_verified(env):
    q = FileQueue(env["qdir"])
    task(q, "give up on the boss engine", acceptance=["true"], budget={"minutes": 1})
    w = run_once(cloud_cfg(env), q)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and "reported it is blocked" in rec["blocked_reason"]
    assert "engine API is missing" in rec["blocked_reason"]


@pytest.mark.slow
def test_a_session_that_never_finishes_hits_the_backstop_and_is_not_verified(env):
    q = FileQueue(env["qdir"])
    task(q, "stall then write quests/slow.txt", budget={"minutes": 0.02})   # ~3.6 s at the backstop
    w = run_once(cloud_cfg(env), q)
    rec = w.control.task("acme/app#1")
    # it pushed work but never said it was done: a snapshot of a branch that may still move is not a result
    assert rec["state"] == "blocked"
    assert "did not push a commit marked" in rec["blocked_reason"] and "-agent" in rec["blocked_reason"]


@pytest.mark.slow
def test_a_session_that_fails_to_start_blocks_with_its_output(env):
    q = FileQueue(env["qdir"])
    task(q, "write quests/x.txt", budget={"minutes": 1})
    import os
    os.environ["FAKE_CLOUD_EXIT"] = "4"
    try:
        w = run_once(cloud_cfg(env), q)
    finally:
        del os.environ["FAKE_CLOUD_EXIT"]
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and "exited with code 4" in rec["blocked_reason"]


# -- routine launcher (headless, plan-billed): a local server stands in for the fire endpoint -------------
import http.server  # noqa: E402
import json as _json  # noqa: E402
import re as _re  # noqa: E402
import subprocess as _sp  # noqa: E402


class FakeRoutine:
    """POST /v1/claude_code/routines/<id>/fire. Like a routine session it starts from the default branch:
    it clones the repo, follows the payload's checkout command, then behaves like fake_cloud (but pushes to
    a claude/... branch of its own, as routine sessions may)."""

    def __init__(self, code_url, status=200, fail_first=0):
        self.code_url, self.status, self.fail_first, self.calls = code_url, status, fail_first, []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                    "version": self.headers.get("anthropic-version"), "text": body.get("text", "")})
                if len(outer.calls) <= outer.fail_first:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    self.wfile.write(b'{"error": "rate limited"}')
                    return
                if outer.status != 200:
                    self.send_response(outer.status)
                    self.end_headers()
                    self.wfile.write(b'{"error": {"message": "token mismatch"}}')
                    return
                outer.run_session(body["text"])
                out = _json.dumps({"type": "routine_fire", "claude_code_session_id": "session_R1",
                                   "claude_code_session_url": "https://claude.ai/code/session_R1"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(out)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def run_session(self, text):
        import tempfile
        branch = _re.search(r"git fetch origin (\S+)`", text).group(1)
        work = Path(tempfile.mkdtemp()) / "routine"
        _sp.run(["git", "clone", "-q", self.code_url, str(work)], check=True)
        _sp.run(["git", "fetch", "-q", "origin", branch], cwd=work, check=True)
        _sp.run(["git", "checkout", "-q", "-B", branch, f"origin/{branch}"], cwd=work, check=True)   # as the payload says
        env = {**__import__("os").environ, "FAKE_CLOUD_TARGET": "claude/routine-run-1"}
        _sp.run([sys.executable, FAKE_CLOUD], cwd=work, check=True, env=env, capture_output=True)

    def close(self):
        self.server.shutdown()


def routine_cfg(env, server):
    cfg = env["make_cfg"]("lap1")
    cfg.vendors = ["claude-routine"]
    cfg.adapters = {"claude-routine": {"kind": "cloud", "routine": "trig_TEST", "token_env": "FOREMAN_TEST_ROUTINE_TOKEN",
                                       "api_base": server.url, "poll_seconds": 0.2}}
    cfg.backstop_grace_seconds = 0
    return cfg


def test_a_routine_needs_only_its_token(monkeypatch):
    monkeypatch.delenv("FOREMAN_ROUTINE_TOKEN", raising=False)
    a = get_adapter("r", {"kind": "cloud", "routine": "trig_x", "command": "definitely-not-installed"})
    assert a.family == "claude" and not a.available() and a.missing_env() == ["WORKCARD_ROUTINE_TOKEN"]
    monkeypatch.setenv("FOREMAN_ROUTINE_TOKEN", "sk-ant-oat01-secretvalue")
    assert a.available() and a.redact("token sk-ant-oat01-secretvalue") == "token ***"
    from workcard.adapters.base import secret_names
    assert "FOREMAN_ROUTINE_TOKEN" in secret_names({"r": {"kind": "cloud", "routine": "trig_x"}})


@pytest.mark.slow
def test_a_routine_session_does_the_work_and_the_worker_verifies_it(env, monkeypatch):
    monkeypatch.setenv("FOREMAN_TEST_ROUTINE_TOKEN", "sk-ant-oat01-testtoken")
    server = FakeRoutine(env["code"], fail_first=1)                       # first fire is rate limited
    try:
        q = FileQueue(env["qdir"])
        task(q, "write quests/routine.txt", budget={"minutes": 1})
        w = run_once(routine_cfg(env, server), q)
    finally:
        server.close()
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", w.control.task_run("acme/app#1")[2]
    assert file_at(env, rec["verified"]["sha"], "quests/routine.txt") == "from the cloud\n"
    assert len(server.calls) == 2 and server.calls[1]["path"] == "/v1/claude_code/routines/trig_TEST/fire"
    assert server.calls[1]["auth"] == "Bearer sk-ant-oat01-testtoken" and server.calls[1]["version"] == "2026-10-21"
    assert "-agent" in server.calls[1]["text"] and "Foreman-Done:" in server.calls[1]["text"]
    assert any("session_R1" in c for c in q.comments("acme/app", 1))
    assert not any("sk-ant-oat01-testtoken" in c for c in q.comments("acme/app", 1))


@pytest.mark.slow
def test_a_refused_routine_fire_blocks_with_the_reason_and_no_token(env, monkeypatch):
    monkeypatch.setenv("FOREMAN_TEST_ROUTINE_TOKEN", "sk-ant-oat01-testtoken")
    server = FakeRoutine(env["code"], status=401)
    try:
        q = FileQueue(env["qdir"])
        task(q, "write quests/x.txt", budget={"minutes": 1})
        w = run_once(routine_cfg(env, server), q)
    finally:
        server.close()
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and "HTTP 401" in rec["blocked_reason"] and "sk-ant" not in rec["blocked_reason"]

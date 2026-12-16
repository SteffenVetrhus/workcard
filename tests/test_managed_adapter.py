"""Managed Agents as a cloud agent. A fake client stands in for `anthropic.Anthropic()`: sessions.create
clones the mounted repo at its checkout branch and runs tests/fake_cloud.py there, like a real session."""
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from workcard import approval
from workcard.adapters import get_adapter
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.test_cloud_adapter import FAKE_CLOUD, exists, file_at

ENV = {"FOREMAN_TEST_KEY": "sk-ant-api03-secretkey", "FOREMAN_TEST_GH": "github_pat_secrettoken"}


class FakeAnthropic:
    """The subset of client.beta used by ManagedAdapter, recording every call."""

    def __init__(self, code_url, stop="end_turn", cost_cents="137", ask=False, fail_create=None):
        self.code_url, self.stop, self.cost, self.ask, self.fail_create = code_url, stop, cost_cents, ask, fail_create
        self.calls, self.sessions = [], {}
        b = NS(environments=NS(create=self._env), agents=NS(create=self._agent),
               sessions=NS(create=self._session, retrieve=self._retrieve,
                           events=NS(list=self._events, send=self._send)))
        self.beta = b

    def _env(self, **kw):
        self.calls.append(("environments.create", kw))
        return NS(id="env_1")

    def _agent(self, **kw):
        self.calls.append(("agents.create", kw))
        return NS(id="agent_1", version=1)

    def _session(self, **kw):
        self.calls.append(("sessions.create", kw))
        if self.fail_create:
            raise RuntimeError(self.fail_create)
        (res,) = kw["resources"]
        work = Path(tempfile.mkdtemp()) / "repo"
        subprocess.run(["git", "clone", "-q", "-b", res["checkout"]["name"], self.code_url, str(work)], check=True)
        if self.stop == "end_turn":
            subprocess.run([sys.executable, FAKE_CLOUD], cwd=work, check=True, capture_output=True,
                           env={**os.environ, "FAKE_CLOUD_TARGET": "claude/managed-1"})
        sid = f"sesn_{len(self.sessions) + 1}"
        self.sessions[sid] = {"denied": False}
        return NS(id=sid, status="running")

    def _retrieve(self, session_id):
        self.calls.append(("sessions.retrieve", session_id))
        usage = NS(input_tokens=1000, output_tokens=200, cache_read_input_tokens=50,
                   list_cost=NS(amount=self.cost, currency="USD"))
        return NS(id=session_id, status="idle", usage=usage)

    def _events(self, session_id, **kw):
        self.calls.append(("events.list", kw))
        if self.ask and not self.sessions[session_id]["denied"]:
            return [NS(type="session.status_idle", stop_reason=NS(type="requires_action", event_ids=["sevt_9"]))]
        stop = "end_turn" if self.ask else self.stop
        return [NS(type="session.status_idle", stop_reason=NS(type=stop))]

    def _send(self, session_id, events):
        self.calls.append(("events.send", events))
        self.sessions[session_id]["denied"] = True


def managed_cfg(env, **adapter):
    cfg = env["make_cfg"]("lap1")
    cfg.vendors = ["claude-managed"]
    cfg.adapters = {"claude-managed": {"kind": "managed", "api_key_env": "FOREMAN_TEST_KEY",
                                       "github_token_env": "FOREMAN_TEST_GH", "poll_seconds": 0.2, **adapter}}
    cfg.backstop_grace_seconds = 0
    return cfg


def run_with(env, q, fake, **adapter):
    cfg = managed_cfg(env, **adapter)
    w = Worker(cfg, queue=q, log=lambda m: None)
    w.adapters["claude-managed"]._client = fake
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    assert not t.is_alive()
    return w


def task(q, goal):
    card = TaskCard(goal=goal, acceptance=[exists(goal.split("write ")[-1]) if "write " in goal else "true"],
                    scope={"paths": ["**"]}, publish="push", budget={"minutes": 1})
    return q.create("acme/app", goal, render_body(card), ["fm:ready"])


@pytest.fixture
def secrets(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    if "anthropic" not in sys.modules:                  # the SDK is optional; FakeAnthropic replaces the client
        try:
            import anthropic  # noqa: F401
        except ImportError:
            monkeypatch.setitem(sys.modules, "anthropic", NS())


# -- unit ------------------------------------------------------------------------------------------------
def test_managed_adapter_needs_its_key_its_token_and_the_sdk(monkeypatch):
    a = get_adapter("m", {"kind": "managed"})
    assert a.remote and a.family == "claude" and set(a.measures) == {"tokens", "usd"}
    monkeypatch.delenv("FOREMAN_CLAUDE_API_KEY", raising=False)
    monkeypatch.delenv("FOREMAN_MANAGED_GITHUB_TOKEN", raising=False)
    assert a.missing_env() == ["WORKCARD_CLAUDE_API_KEY", "WORKCARD_MANAGED_GITHUB_TOKEN"] and not a.available()
    monkeypatch.setenv("FOREMAN_CLAUDE_API_KEY", "sk-ant-api03-k" * 2)
    monkeypatch.setenv("FOREMAN_MANAGED_GITHUB_TOKEN", "github_pat_x" * 2)
    assert a.redact("key sk-ant-api03-ksk-ant-api03-k") == "key ***"
    from workcard.adapters.base import secret_names
    assert {"FOREMAN_CLAUDE_API_KEY", "FOREMAN_MANAGED_GITHUB_TOKEN"} <= secret_names({"m": {"kind": "managed"}})


def test_a_measured_vendor_works_under_a_monthly_dollar_cap(tmp_path):
    from tests.test_safety import offline_worker
    w, _ = offline_worker(tmp_path, monthly_usd={"m": 190})
    w.adapters = {"m": get_adapter("m", {"kind": "managed"})}
    card = TaskCard(goal="add the quest log view", acceptance=["x"], requires={"agent": "claude"})
    assert w.match(card, {}, {"m": 12.0}) == ("m", "cloud")
    assert w.match(card, {}, {"m": 190.0}) is None and "monthly dollar cap" in w._match_reason


# -- end to end ------------------------------------------------------------------------------------------
@pytest.mark.slow
def test_a_managed_session_does_the_work_its_cost_is_recorded_and_ids_are_reused(env, secrets):
    q = FileQueue(env["qdir"])
    task(q, "write quests/managed.txt")
    fake = FakeAnthropic(env["code"])
    w = run_with(env, q, fake, session_budget_usd=2.5)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", w.control.task_run("acme/app#1")[2]
    assert file_at(env, rec["verified"]["sha"], "quests/managed.txt") == "from the cloud\n"
    (create,) = [kw for name, kw in fake.calls if name == "sessions.create"]
    (res,) = create["resources"]
    assert res["checkout"] == {"type": "branch", "name": rec["verified"]["branch"] + "-agent"}
    assert res["authorization_token"] == ENV["FOREMAN_TEST_GH"] and res["url"] == "https://github.com/acme/app"
    assert create["budget"] == {"type": "limit", "max_list_cost": {"amount": "250", "currency": "USD"}}
    assert "Foreman-Done:" in create["initial_events"][0]["content"][0]["text"]
    _, _, result, _ = w.control.task_run("acme/app#1")
    assert result["usage"]["usd"] == 1.37 and result["usage"]["tokens"] == 1250
    assert w.control.spend_usd_month().get("claude-managed") == 1.37
    assert not any(ENV["FOREMAN_TEST_GH"] in c or ENV["FOREMAN_TEST_KEY"] in c for c in q.comments("acme/app", 1))
    # a second run reuses the agent and environment created by the first
    task(q, "write quests/second.txt")
    run_with(env, q, fake)
    assert [n for n, _ in fake.calls].count("agents.create") == 1
    assert [n for n, _ in fake.calls].count("environments.create") == 1


@pytest.mark.slow
def test_a_session_that_hits_its_budget_blocks_at_once(env, secrets):
    q = FileQueue(env["qdir"])
    task(q, "write quests/expensive.txt")
    w = run_with(env, q, FakeAnthropic(env["code"], stop="budget_reached"))
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and "reached its $5 budget" in rec["blocked_reason"]


@pytest.mark.slow
def test_a_session_that_ends_without_the_done_line_blocks(env, secrets):
    q = FileQueue(env["qdir"])
    task(q, "stall on purpose")
    fake = FakeAnthropic(env["code"], stop="end_turn")
    fake.stop = "quiet"                                   # session ends but pushes nothing marked
    fake._events = lambda session_id, **kw: [NS(type="session.status_idle", stop_reason=NS(type="end_turn"))]
    fake.beta.sessions.events.list = fake._events
    w = run_with(env, q, fake)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and "finished its turn without pushing a commit marked" in rec["blocked_reason"]


@pytest.mark.slow
def test_paused_tool_calls_are_denied_when_nobody_watches(env, secrets):
    q = FileQueue(env["qdir"])
    task(q, "write quests/asked.txt")
    fake = FakeAnthropic(env["code"], ask=True)
    w = run_with(env, q, fake)
    sends = [ev for name, ev in fake.calls if name == "events.send"]
    assert sends and sends[0][0]["type"] == "user.tool_confirmation" and sends[0][0]["result"] == "deny"
    assert sends[0][0]["tool_use_id"] == "sevt_9"
    assert w.control.task("acme/app#1")["state"] == "verified"


@pytest.mark.slow
def test_a_session_that_cannot_be_created_blocks_without_leaking_secrets(env, secrets):
    q = FileQueue(env["qdir"])
    task(q, "write quests/x.txt")
    w = run_with(env, q, FakeAnthropic(env["code"], fail_create=f"401 invalid x-api-key {ENV['FOREMAN_TEST_KEY']}"))
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked" and "could not start a Managed Agents session" in rec["blocked_reason"]
    assert ENV["FOREMAN_TEST_KEY"] not in rec["blocked_reason"]

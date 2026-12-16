"""2026-11-29: an agent that cannot work on a machine is taken out of rotation there.

On one machine Claude was not logged in (exit 1 after 150 ms, "Not logged in · Please run /login") and for one night
Codex started and stopped without a word. 164 attempts in two weeks ended blocked with no tool call and no token;
each retry landed on the same broken setup (five times for one card), and leads amended cards that were never wrong.
Now such a run is a tooling block (it does not count, no lead triages it first), the vendor is held on that machine
for a while, the owner hears it once, and the card goes to another agent or machine.
"""
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from workcard import vendorhold
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard
from workcard.worker import Running, Worker
from tests.test_studio_assets import LocalControl

T0 = datetime(2026, 11, 29, 6, 0, tzinfo=timezone.utc)
NOT_LOGGED_IN = ('{"type":"result","is_error":true,"num_turns":1,"result":"Not logged in · Please run /login",'
                 '"duration_ms":157}\n')


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="desktop", vendors=["claude", "codex"], queue_backend="file",
                 queue_path=str(tmp_path / "q"),
                 adapters={"claude": {"kind": "generic", "command": sys.executable},
                           "codex": {"kind": "generic", "command": sys.executable}},
                 repos=[RepoCfg("acme/game")], reviewers=["alice"], max_cpu_percent=101, min_free_ram_gb=0,
                 min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lambda m: None)
    for a in w.adapters.values():
        a.measures = ("tool_calls", "tokens")          # as the real Claude and Codex adapters report
    return cfg, w


def _run(tmp_path, vendor="claude", log="", used=None, exit_code=None, name="run"):
    run_dir = tmp_path / name
    run_dir.mkdir()
    (run_dir / "agent.log").write_text(log, encoding="utf-8")
    (run_dir / "state.json").write_text(json.dumps({"tool_calls": 0, "tokens": 0, **(used or {})}))
    r = Running("acme/game#7", f"{name}-id", vendor, "agent", "acme/game", ["**"], True)
    r.agent_exit = {"code": exit_code, "tail": log} if exit_code is not None else None
    return r, run_dir


CARD = TaskCard(goal="the zone's spawn table", acceptance=["true"])


# -- recognising a run that did no work ----------------------------------------------------------------------------------
def test_a_run_without_a_tool_call_or_token_is_a_tooling_block(world, tmp_path):
    _, w = world
    r, run_dir = _run(tmp_path, vendor="codex")                       # Codex, exit 0, no output at all
    t = w._tooling_cause(CARD, r, run_dir, "blocked", False, True)
    assert t["kind"] == "no-work" and t["reason"].startswith("blocked: tooling") and "max_attempts" in t["reason"]


def test_a_login_prompt_is_read_from_the_output_whatever_the_exit_code(world, tmp_path):
    _, w = world
    r, run_dir = _run(tmp_path, log=NOT_LOGGED_IN, exit_code=1)
    t = w._tooling_cause(CARD, r, run_dir, "blocked", False, True)
    assert t["kind"] == "agent-exit" and t["said"] == "Not logged in · Please run /login"
    r, run_dir = _run(tmp_path, log=NOT_LOGGED_IN, exit_code=0, used={"tokens": 12}, name="run2")
    t = w._tooling_cause(CARD, r, run_dir, "blocked", False, True)
    assert t["kind"] == "no-work" and "Not logged in" in t["reason"] and "desktop" in t["reason"]


def test_a_run_that_worked_and_changed_nothing_stays_an_ordinary_block(world, tmp_path):
    _, w = world
    r, run_dir = _run(tmp_path, used={"tool_calls": 40, "tokens": 90000})
    assert w._tooling_cause(CARD, r, run_dir, "blocked", False, True) is None     # the card's problem, not the agent's


def test_vendors_that_report_no_usage_or_run_remotely_are_never_judged_by_counts():
    assert vendorhold.did_no_work({}, ("tool_calls", "tokens"))
    assert not vendorhold.did_no_work({}, ())                                     # a generic CLI that reports nothing
    assert not vendorhold.did_no_work({}, ("tokens",))
    assert not vendorhold.did_no_work({}, ("tool_calls", "tokens"), remote=True)  # a cloud session works elsewhere
    assert not vendorhold.did_no_work({"tool_calls": 1}, ("tool_calls", "tokens"))


# -- the hold --------------------------------------------------------------------------------------------------------------
def test_a_held_agent_gets_no_card_here_and_another_agent_does(world, tmp_path):
    cfg, w = world
    r, run_dir = _run(tmp_path, log=NOT_LOGGED_IN, exit_code=1)
    w._judge_vendor(r, run_dir, w._tooling_cause(CARD, r, run_dir, "blocked", False, True))
    assert "claude" in vendorhold.active(cfg.home)
    assert not w._vendor_may_run("claude", CARD, "any") and "did no work on this machine" in w._vendor_why["claude"]
    assert w._vendor_may_run("codex", CARD, "any")
    assert "claude" in w._unavailable_now()                     # the heartbeat says why, for work status and the others
    assert w.match(TaskCard(goal="needs claude", acceptance=["true"], requires={"agent": "claude"}), {}) is None


def test_the_hold_runs_out_and_doubles_for_each_one_in_a_row(tmp_path):
    first = vendorhold.place(tmp_path, "claude", "Not logged in", "r1", at=T0)
    assert first["until"] == (T0 + timedelta(minutes=30)).isoformat(timespec="seconds")
    assert vendorhold.active(tmp_path, at=T0 + timedelta(minutes=29))
    assert not vendorhold.active(tmp_path, at=T0 + timedelta(minutes=31))
    again = vendorhold.place(tmp_path, "claude", "Not logged in", "r2", at=T0 + timedelta(minutes=31))
    assert again["streak"] == 2 and vendorhold.active(tmp_path, at=T0 + timedelta(minutes=31 + 59))
    for n in range(10):
        last = vendorhold.place(tmp_path, "claude", "x", f"r{n}", at=T0)
    assert last["until"] == (T0 + timedelta(seconds=vendorhold.MAX_HOLD_S)).isoformat(timespec="seconds")


def test_a_run_that_did_work_lifts_the_hold(world, tmp_path):
    cfg, w = world
    vendorhold.place(cfg.home, "claude", "Not logged in", "r1")
    r, run_dir = _run(tmp_path, used={"tool_calls": 12, "tokens": 40000})
    w._judge_vendor(r, run_dir, None)
    assert vendorhold.load(cfg.home) == {}
    assert w._vendor_may_run("claude", CARD, "any")


def test_the_owner_hears_the_first_hold_once_not_every_retry(world, tmp_path, monkeypatch):
    cfg, w = world
    sent = []
    import workcard.notify as notify

    class Notifier:
        def __init__(self, *a):
            pass

        def deliver(self, events):
            sent.extend(events)
            return []
    monkeypatch.setattr(notify, "Notifier", Notifier)
    for n in range(3):
        r, run_dir = _run(tmp_path, log=NOT_LOGGED_IN, exit_code=1, name=f"run{n}")
        w._judge_vendor(r, run_dir, w._tooling_cause(CARD, r, run_dir, "blocked", False, True))
    assert len(sent) == 1 and sent[0][0] == "owner" and "claude cannot work on desktop" in sent[0][2]


def test_deleting_the_file_lifts_every_hold_and_a_broken_file_holds_nothing(tmp_path):
    vendorhold.place(tmp_path, "claude", "x", "r1")
    (tmp_path / vendorhold.FILE).unlink()
    assert vendorhold.active(tmp_path) == {}
    (tmp_path / vendorhold.FILE).write_text("{not json")
    assert vendorhold.active(tmp_path) == {}
    (tmp_path / vendorhold.FILE).write_text('{"claude": {"until": "soon"}}')
    assert vendorhold.active(tmp_path) == {}


def test_doctor_shows_a_held_agent(world, tmp_path, monkeypatch):
    cfg, w = world
    from workcard import doctor
    vendorhold.place(cfg.home, "claude", "Not logged in · Please run /login", "r1")
    monkeypatch.setattr(doctor.shutil, "which", lambda c: "/usr/bin/" + str(c))
    held = [c for c in doctor.checks(cfg, network=False) if c.name == "vendor claude held"]
    assert held and held[0].status == doctor.WARN and "Not logged in" in held[0].detail

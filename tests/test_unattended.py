"""2026-11-26: three opt-in settings for a team that runs from Friday to Sunday with nobody at the desk.

1. `[merge] on_red = "fix_first"`: a red full check files a scoped Main red card, releases it, and holds the rest.
2. `[notify] stalled_after_minutes`: one `stalled` message when no card can move, never for a single question.
3. `[merge] full_check_hosts`: only the named machines run the full check.
All three are off unless set."""
import json
import sys
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from workcard import approval, mergeq, notify, state, studio
from workcard.board import status_lines
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.util import iso, now, read_json, write_json
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

REPO = "acme/app"
SUITE = "dotnet test server"
RED_OUTPUT = """\
  Passed Northwind.Sim.Tests.AuraTests.Applies [3 ms]
  Failed Northwind.Sim.Tests.AuraTests.Stacks_Decay [1 s]
  Error Message:
   Assert.Equal() Failure
  Failed Northwind.Realm.Tests.MailTests.Sends [< 1 ms]
Failed!  - Failed:     2, Passed:  1, Skipped:     0, Total:  3, Duration: 1 s
"""
HOLD = "Holding: main is red (acme/app#2); fix first (`[merge] on_red`)"


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg(REPO)],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def card(q, title, state_="ready", **fields):
    fields.setdefault("goal", f"write the {title} for the quest log")
    fields.setdefault("acceptance", ["true"])
    n = q.create(REPO, title, render_body(TaskCard(**fields)), [f"fm:{state_}"])
    return q.get(REPO, n)


def red(w, sha="a", tail=RED_OUTPUT):
    bad = {"cmd": SUITE, "status": "failed", "failures": None, "tail": tail}
    return mergeq.MainCheck(mergeq.MergeQueue(w))._record(REPO, "main", sha * 40, [bad], bad, "nightly", None)


def green(w, sha="c"):
    good = {"cmd": SUITE, "status": "passed"}
    return mergeq.MainCheck(mergeq.MergeQueue(w))._record(REPO, "main", sha * 40, [good], None, "nightly", None)


def main_reds(q):
    return [i for i in q.list(REPO) if i.title.startswith("Main red")]


def held_by(w, issue):
    index = {i.number: i for i in w.queue.list(REPO)}
    return w._red_hold(issue, parse_card(issue.body), index)


def set_task(ctl, n, st, **extra):
    rec = state.read(ctl.root, f"{REPO}#{n}")
    rec.update(state=st, generation=1, **extra)
    state.write(ctl.root, rec, f"set {st}")


# -- 1. fix first -------------------------------------------------------------------------------------------------------
def test_fix_first_releases_a_scoped_main_red_card_and_holds_every_other_claim(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    work = card(q, "journal")                                                     # 1: ordinary ready work
    approval.record(ctl, [work], "me")
    line = red(w)
    assert "RED" in line and "acme/app#2" in line
    issue = q.get(REPO, 2)
    assert issue.title == f"Main red: {SUITE}" and issue.state == "ready"         # released, with nobody asked
    pinned = read_json(ctl.root / "approved" / "acme__app" / "2.json")
    assert pinned["by"] == approval.MERGE_QUEUE_APPROVER + REPO and approval.is_approved(ctl, issue)
    c = parse_card(issue.body)
    assert c.priority == "P0" and c.preflight is False
    cmds = [a.cmd for a in c.acceptance]
    assert cmds == [f'{SUITE} --filter "FullyQualifiedName~Northwind.Sim.Tests.AuraTests"',
                    f'{SUITE} --filter "FullyQualifiedName~Northwind.Realm.Tests.MailTests"']
    assert SUITE not in cmds                                                      # never the whole suite (2026-11-24)
    assert "Northwind.Sim.Tests.AuraTests.Stacks_Decay" in issue.body
    assert read_json(ctl.root / mergeq.main_path(REPO))["red"] == {
        "since": read_json(ctl.root / mergeq.main_path(REPO))["red"]["since"], "sha": "a" * 40, "check": SUITE,
        "card": "acme/app#2", "hold": True}
    assert mergeq.red_hold(cfg, ctl, REPO) == "acme/app#2"
    # the worker starts nothing else in the repo, and says why in plain words
    w._why_now = {}
    assert w._try_start(work, ({}, {}), {1: work, 2: issue}) is False
    assert w._why_now == {"acme/app#1": HOLD} and not w.running
    assert w._idle_reason(0, w._why_now) == HOLD + ". 1 ready task(s) not started."
    assert held_by(w, issue) is None                                              # the Main red card itself may start


def test_an_environment_red_or_one_naming_no_test_stays_a_proposal_and_holds_nothing(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    work = card(q, "journal")
    docker = RED_OUTPUT + "Cannot connect to the Docker daemon at npipe:////./pipe/docker_engine. Is it running?\n"
    red(w, tail=docker)
    issue = q.get(REPO, 2)
    assert issue.state == "proposed" and not (ctl.root / "approved" / "acme__app" / "2.json").exists()
    assert [a.cmd for a in parse_card(issue.body).acceptance] == [SUITE]          # the proposal, as without the setting
    assert "did not release it" in issue.body and "Docker" in issue.body
    assert "hold" not in read_json(ctl.root / mergeq.main_path(REPO))["red"]
    assert mergeq.red_hold(cfg, ctl, REPO) is None and held_by(w, work) is None
    for tail, why in (("error MSB1009: Project file does not exist.\nBuild FAILED.", "missing path"),
                      ("System.IO.IOException: Failed to bind to address http://127.0.0.1:5000: address already in use.", "port"),
                      ("Build FAILED.\n    3 Error(s)", "no failing test could be read")):
        cmds, reason = mergeq.scoped_fix(cfg, {"cmd": SUITE, "tail": tail}, *mergeq.failed_tests(
            [{"status": "failed", "tail": tail}]))
        assert cmds == [] and why in reason, (tail, reason)
    # a suite no filter can be built for, and a red too wide for one card, are not scoped either
    names = ["Northwind.Sim.Tests.AuraTests.Stacks_Decay"]
    assert mergeq.scoped_fix(cfg, {"cmd": "./build.ps1 verify", "tail": ""}, names, 1)[0] == []
    many = [f"Ns.Class{i}.Test" for i in range(mergeq.FIX_FIRST_MAX_CLASSES + 1)]
    assert mergeq.scoped_fix(cfg, {"cmd": SUITE, "tail": ""}, many, len(many))[0] == []
    assert len(mergeq.scoped_fix(cfg, {"cmd": SUITE, "tail": ""}, many[:-1], len(many) - 1)[0]) == mergeq.FIX_FIRST_MAX_CLASSES
    cfg.merge["fix_first_filter"] = "./build.ps1 test -Filter {class}"
    assert mergeq.scoped_fix(cfg, {"cmd": "./build.ps1 verify", "tail": ""}, names, 1) == (
        ["./build.ps1 test -Filter Northwind.Sim.Tests.AuraTests"], "")
    assert mergeq.filtered_checks("python -m pytest tests -q", ["tests/test_a.py", "tests/test_b.py::TestC"]) == [
        "python -m pytest tests/test_a.py", "python -m pytest tests/test_b.py::TestC"]
    assert mergeq.filtered_checks("dotnet test server && echo done", ["Ns.Class"]) == []


def test_corrections_of_the_main_red_card_and_hotfix_cards_are_still_claimable(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    work = card(q, "journal")                                                     # 1
    red(w)                                                                        # 2: the Main red card
    fix = card(q, "fix of the fix", fixes=2)                                      # 3
    chain = card(q, "second round", corrects=3)                                   # 4: leads to #2 through #3
    hot = card(q, "payment outage", hotfix=True)                                  # 5
    merge_fix = card(q, "merge fix", integrates=[2])                              # 6: what the queue files on a conflict
    other_fix = card(q, "fix of the journal", fixes=1)                            # 7: a correction, but not of #2
    assert [held_by(w, i) for i in (fix, chain, hot, merge_fix)] == [None, None, None, None]
    assert held_by(w, work) == "acme/app#2" and held_by(w, other_fix) == "acme/app#2"
    # the merge queue lands only the Main red card and what fixes it
    sha = {"sha": "f" * 40, "by": "lead:engine"}
    set_task(ctl, 1, "accepted", accepted=sha)
    set_task(ctl, 3, "accepted", accepted=sha, fixes="acme/app#2")
    set_task(ctl, 4, "accepted", accepted=sha, corrects="acme/app#3")
    mq = mergeq.MergeQueue(w)
    assert sorted(r["key"] for r in mq.pending(REPO)) == ["acme/app#3", "acme/app#4"]
    assert [r["key"] for r in mq.candidates(REPO, "head")] == ["acme/app#4"]      # (#3 waits for its own correction)
    set_task(ctl, 2, "accepted", accepted=sha)
    q.set_state(REPO, 3, "merged"), q.set_state(REPO, 4, "merged")                # no open correction holds #2 back
    set_task(ctl, 3, "merged"), set_task(ctl, 4, "merged")
    assert [r["key"] for r in mq.candidates(REPO, "head")] == ["acme/app#2"]
    cfg.merge = {}                                                                # without the setting nothing is held
    assert sorted(r["key"] for r in mq.pending(REPO)) == ["acme/app#1", "acme/app#2"]


def test_green_lifts_the_hold_with_nobody_involved_and_so_does_the_landed_card(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    work = card(q, "journal")
    red(w)
    assert held_by(w, work) == "acme/app#2"
    assert "green" in green(w)
    assert held_by(w, work) is None and mergeq.red_hold(cfg, ctl, REPO) is None
    assert ctl.task("acme/app#2")["state"] == "cancelled" and q.get(REPO, 2).state == "cancelled"
    red(w, "d")                                                                   # red again: a new card, a new hold
    assert held_by(w, work) == "acme/app#3"
    set_task(ctl, 3, "verified")
    assert held_by(w, work) == "acme/app#3"                                       # verified is not landed
    set_task(ctl, 3, "superseded", superseded_by="acme/app#9")                    # a correction took its place
    set_task(ctl, 9, "accepted")
    assert held_by(w, work) == "acme/app#9"                                       # ... and holds until it lands
    set_task(ctl, 9, "merged")
    assert held_by(w, work) is None                                               # the fix is on main: work goes on


def test_a_second_red_run_files_no_second_card_and_keeps_the_hold(world):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    work = card(q, "journal")
    red(w)
    worse = RED_OUTPUT + "  Failed Northwind.Sim.Tests.AuraTests.Expires [2 ms]\n"
    line = red(w, "b", worse)
    assert "acme/app#2" in line and len(main_reds(q)) == 1 and len(q.list(REPO)) == 2
    assert any("still red" in c and "AuraTests.Expires" in c for c in q.comments(REPO, 2))
    assert read_json(ctl.root / mergeq.main_path(REPO))["red"]["hold"] is True
    assert held_by(w, work) == "acme/app#2" and q.get(REPO, 2).state == "ready"


@pytest.mark.parametrize("merge", [{}, {"on_red": "propose"}, {"on_red": "fixfirst"}])
def test_without_fix_first_a_red_main_is_proposed_exactly_as_before(world, merge):
    cfg, q, ctl, w = world
    cfg.merge = dict(merge)
    work = card(q, "journal")
    line = red(w)
    assert "RED" in line and "acme/app#2" in line
    issue = q.get(REPO, 2)
    assert issue.title == f"Main red: {SUITE}" and issue.labels == ["fm:proposed"] and issue.state == "proposed"
    assert not (ctl.root / "approved" / "acme__app" / "2.json").exists()          # nobody released it
    assert ctl.task(issue.key).get("state") not in ("ready", "claimed")
    assert [a.cmd for a in parse_card(issue.body).acceptance] == [SUITE]
    assert "Failing tests: 2 in 2 class(es):" in issue.body
    assert "not approved" in issue.body and "Split it into cards scoped to the failing tests" in issue.body
    assert "on_red" not in issue.body
    assert set(read_json(ctl.root / mergeq.main_path(REPO))["red"]) == {"since", "sha", "check", "card"}
    assert mergeq.red_hold(cfg, ctl, REPO) is None and held_by(w, work) is None
    set_task(ctl, 1, "accepted", accepted={"sha": "f" * 40, "by": "lead:engine"})
    assert [r["key"] for r in mergeq.MergeQueue(w).pending(REPO)] == ["acme/app#1"]
    green(w)
    assert ctl.task(issue.key)["state"] == "cancelled"


def test_misspelt_settings_are_named_when_team_toml_is_checked():
    assert studio.problems({"merge": {"on_red": "fix_first", "full_check_hosts": ["WIN"]},
                            "notify": {"stalled_after_minutes": 45}}) == []
    said = studio.problems({"merge": {"on_red": "fixfirst", "full_check_hosts": "WIN"},
                            "notify": {"stalled_after_minutes": "soon"}})
    assert len(said) == 3 and "on_red" in said[0] and "full_check_hosts" in said[1] and "stalled_after_minutes" in said[2]


# -- 2. the stall notice ------------------------------------------------------------------------------------------------
@pytest.fixture
def hook(monkeypatch):
    posts = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["content"])
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("FOREMAN_TEST_DISCORD", f"http://127.0.0.1:{server.server_address[1]}/api/webhooks/1/x")
    yield posts
    server.shutdown()


def moved(ctl, n, st, minutes_ago, **extra):
    """A task record whose last change of state was `minutes_ago`."""
    key = f"{REPO}#{n}"
    rec = {**state.read(ctl.root, key), "state": st, "generation": 1, **extra}
    rec["history"] = [{"at": iso(now() - timedelta(minutes=minutes_ago)), "event": f"set {st}", "state": st}]
    write_json(state.path(ctl.root, key), rec)


def stuck_board(world, minutes=30):
    """One blocked card and one ready card this worker cannot take; the last change was two hours ago."""
    cfg, q, ctl, w = world
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD", "stalled_after_minutes": minutes,
                  "events": ["stalled"]}                                          # the full stop only: no single questions
    card(q, "mail tests", "blocked")                                              # 1
    card(q, "aura tests")                                                         # 2
    moved(ctl, 1, "blocked", 120, blocked_reason="its checks failed twice")
    w._why = {"acme/app#2": "No agent or slot on this machine can take it."}
    return cfg, q, ctl, w


def seen_for(w, q, minutes):
    """This worker has watched the stall for `minutes` (its first sight of it was that long ago)."""
    w._stall_seen = None
    assert w._stalled_event(q.list(REPO), at=now() - timedelta(minutes=minutes)) is None
    return w._stalled_event(q.list(REPO))


def test_a_stall_is_told_once_after_n_minutes_and_again_only_after_work_moved(world, hook):
    cfg, q, ctl, w = stuck_board(world)
    assert seen_for(w, q, 10) is None                                             # ten minutes: not yet
    assert hook == []
    event = seen_for(w, q, 31)
    assert event and event[0] == "stalled"
    w._notify(q.list(REPO), ({}, {}))
    assert len(hook) == 1
    text = hook[0]
    assert "no card can move" in text and "2 card(s) are open" in text
    assert "Blocked: its checks failed twice: #1" in text and "No agent or slot on this machine can take it: #2" in text
    w._notify(q.list(REPO), ({}, {}))                                             # the same stall: said once
    other = Worker(cfg, queue=q, control=ctl, log=lambda m: None)                 # and once across machines
    other._why = dict(w._why)
    assert seen_for(other, q, 31)
    other._notify(q.list(REPO), ({}, {}))
    assert len(hook) == 1
    moved(ctl, 1, "blocked", 40, blocked_reason="its checks failed a third time")   # it ran again and stopped again
    assert seen_for(w, q, 20) is None                                             # a new stall: the count starts over
    assert hook == [text]
    assert seen_for(w, q, 35)
    w._notify(q.list(REPO), ({}, {}))
    assert len(hook) == 2 and "failed a third time" in hook[1]


def test_a_stall_needs_the_time_since_the_last_change_too(world, hook):
    cfg, q, ctl, w = stuck_board(world)
    moved(ctl, 1, "blocked", 5, blocked_reason="its checks failed twice")         # it stopped five minutes ago
    assert seen_for(w, q, 60) is None
    w._notify(q.list(REPO), ({}, {}))
    assert hook == []


def test_no_stall_on_an_empty_board_when_paused_while_something_runs_or_can_start(world, hook):
    cfg, q, ctl, w = stuck_board(world)
    issues = q.list(REPO)
    assert notify.stall(cfg, ctl, issues, [mine(w)])                              # the stall itself, for comparison
    assert notify.stall(cfg, ctl, [], [mine(w)]) is None                          # nothing open
    done = card(q, "old work", "merged")
    assert notify.stall(cfg, ctl, [done], [mine(w)]) is None
    assert notify.stall(cfg, ctl, [card(q, "a plan", "proposed")], [mine(w)]) is None
    ctl.team_pause("me@win", "play-testing")                                      # a person paused the team
    assert notify.stall(cfg, ctl, issues, [mine(w)]) is None
    ctl.team_resume("me@win")
    assert notify.stall(cfg, ctl, issues, [mine(w, paused=True)]) is None         # ... or every machine
    assert notify.stall(cfg, ctl, issues, [mine(w, running=["acme/app#9"])]) is None
    assert notify.stall(cfg, ctl, issues, [mine(w, slot_users=[{"key": "acme/app#1", "what": "review"}])]) is None
    assert notify.stall(cfg, ctl, issues, [mine(w), mine(w, host="win", running=["acme/app#9"])]) is None
    assert notify.stall(cfg, ctl, issues, [mine(w), mine(w, host="win", updating={"to": "abc1234"})]) is None
    assert notify.stall(cfg, ctl, issues, [mine(w), mine(w, host="win", why={})]) is None   # WIN has not refused #2
    assert notify.stall(cfg, ctl, issues, [mine(w, why={})]) is None              # a ready card nobody refused
    assert notify.stall(cfg, ctl, issues, [mine(w)])                              # and it is still there
    # through the worker: a paused machine and a running card send nothing, however long it lasts
    (cfg.home / "PAUSED").write_text("paused\n")
    assert seen_for(w, q, 90) is None
    (cfg.home / "PAUSED").unlink()
    assert seen_for(w, q, 90)
    card(q, "running", "claimed")                                                 # a card some machine is building
    assert notify.stall(cfg, ctl, q.list(REPO), [mine(w)]) is None and seen_for(w, q, 90) is None
    q.set_state(REPO, 5, "blocked")
    assert seen_for(w, q, 90)
    cfg.notify.pop("stalled_after_minutes")                                       # off unless set
    assert w._stalled_event(q.list(REPO)) is None
    w._notify(q.list(REPO), ({}, {}))
    assert hook == []


def mine(w, host="lap1", **over):
    return {"host": host, "heartbeat": iso(), "running": [], "slot_users": [], "why": dict(w._why), "paused": False,
            "team_paused": False, "updating": None, **over}


def test_a_held_board_names_the_main_red_card_and_fm_status_says_the_same(world, hook):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD", "stalled_after_minutes": 30}
    for name in ("journal", "mail", "bank"):
        approval.record(ctl, [card(q, name)], "me")                               # 1-3
    red(w)                                                                        # 4: released, then it blocked
    q.set_state(REPO, 4, "blocked")
    moved(ctl, 4, "blocked", 90, blocked_reason="the agent ran out of turns")
    hold = "Holding: main is red (acme/app#4); fix first (`[merge] on_red`)"
    w._why = {f"acme/app#{n}": hold for n in (1, 2, 3)}
    s = notify.stall(cfg, ctl, q.list(REPO), [mine(w)])
    assert s["open"] == 4 and s["reasons"][0] == (
        "Holding: main is red (acme/app#4); fix first ([merge] on_red)", ["acme/app#1", "acme/app#2", "acme/app#3"])
    assert s["unblock"].startswith("acme/app#4") and 89 <= s["minutes"] <= 91
    text = notify.stall_text(s, 90)
    assert "for 90 minutes" in text and "#1, #2, #3" in text and "What would unblock the most: acme/app#4" in text
    write_json(ctl.root / "workers" / "lap1.json", mine(w))
    lines = status_lines(cfg, q, ctl)
    assert [l for l in lines if l.startswith("STALLED:")] == [s["line"]] and "acme/app#4" in s["line"]
    cfg.notify.pop("stalled_after_minutes")
    assert not any(l.startswith("STALLED") for l in status_lines(cfg, q, ctl))


def test_a_red_main_nobody_can_fix_is_told_at_once_when_stall_notices_are_on(world, hook):
    cfg, q, ctl, w = world
    cfg.merge = {"on_red": "fix_first"}
    red(w, tail="Cannot connect to the Docker daemon. Is the docker daemon running?")
    assert hook == []                                                             # no `stalled_after_minutes`: silent
    green(w)
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD", "stalled_after_minutes": 30}
    red(w, "d", "Cannot connect to the Docker daemon. Is the docker daemon running?")
    assert len(hook) == 1 and "main is red" in hook[0] and "Docker" in hook[0] and "acme/app#2" in hook[0]
    red(w, "e", "Cannot connect to the Docker daemon. Is the docker daemon running?")
    assert len(hook) == 1                                                         # still red: the same card, not again
    cfg.notify["events"] = ["stalled"]                                            # the filter a quiet weekend uses
    assert notify.Notifier(cfg, ctl).events([card(q, "x", "blocked")], [], {}, {}) == []


# -- 3. full_check_hosts ------------------------------------------------------------------------------------------------
def test_only_a_listed_host_runs_the_full_check(world, monkeypatch):
    cfg, q, ctl, w = world
    cfg.merge = {"full_check": SUITE, "full_check_every": 1, "full_check_hosts": ["WIN"]}
    write_json(ctl.root / mergeq.main_path(REPO), {"pending": 1})
    ran = []
    monkeypatch.setattr(mergeq.MergeQueue, "_clone", lambda self, repo: ran.append(repo) or (_ for _ in ()).throw(RuntimeError("stop here")))
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    assert mc.due(REPO) == "1 merge(s) since the last full check"
    assert not mergeq.full_check_here(cfg) and mc.run(REPO) is None and ran == []          # lap1 is not listed: skipped
    assert not (ctl.root / "leases").exists()                                            # silently: not even the lease
    assert read_json(ctl.root / mergeq.main_path(REPO)) == {"pending": 1}                 # left for the listed machine
    calls = []
    monkeypatch.setattr(mergeq.MainCheck, "run", lambda self, repo, at=None: calls.append(repo))
    w._run_merge_queue(once=True)
    assert calls == []                                                                   # the worker never starts it
    monkeypatch.undo()
    monkeypatch.setattr(mergeq.MergeQueue, "_clone", lambda self, repo: ran.append(repo) or (_ for _ in ()).throw(RuntimeError("stop here")))
    cfg.host = "win"                                                                      # host names compare without case
    assert mergeq.full_check_here(cfg)
    with pytest.raises(RuntimeError, match="stop here"):
        mc.run(REPO)
    assert ran == [REPO]                                                                 # the listed machine runs it
    cfg.host, cfg.merge = "lap1", {"full_check": SUITE, "full_check_every": 1}             # no list: any machine
    with pytest.raises(RuntimeError, match="stop here"):
        mc.run(REPO)
    assert ran == [REPO, REPO]

"""2026-11-26: codex hit its account's usage limit and the board stopped for half an hour. Every Codex session ended in a
second with an `error` / `turn.failed` event; Workcard read builds as "blocked: no changes", lead reviews as "codex wrote
no verdict" (three attempts on five cards in ten minutes), and still listed codex as available.

A usage limit is the vendor's state, not the card's: it is detected from the vendor's own error (limits.detect), recorded
once for every machine (`limits/<vendor>.json`), routed around while it lasts, and the run that found it is given back."""
import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from workcard import approval, cli, limits, notify, state, studio
from workcard.board import status_lines
from workcard.config import Config, RepoCfg
from workcard.control import ControlRepo
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, parse_card, render_body
from workcard.util import iso, now, read_json, write_json
from workcard.worker import Worker
from tests.conftest import FAKE_AGENT
from tests.test_studio_assets import LocalControl
from tests.test_unattended import card, hook, mine, moved, seen_for, world  # noqa: F401  (fixtures)

REPO, K = "acme/app", "acme/app#1"
SAID = ("You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at "
        "Nov 29th, 2026 5:30 PM.")
CODEX_LIMIT = "\n".join([
    '{"type":"thread.started","thread_id":"0199c5e2"}',
    '{"type":"turn.started"}',
    json.dumps({"type": "error", "message": SAID}, ensure_ascii=False),
    json.dumps({"type": "turn.failed", "error": {"message": SAID}}, ensure_ascii=False)]) + "\n"
AT = datetime(2026, 11, 26, 18, 0).astimezone()            # the evening it happened, on this machine's clock
RESET = datetime(2026, 11, 29, 17, 30).astimezone()        # "Nov 29th, 2026 5:30 PM" on this machine
EPOCH = int(RESET.timestamp())                             # how Claude Code names the same moment
FAKE_LIMIT = str(Path(__file__).with_name("fake_codex_limit.py"))


# -- 1. detection -----------------------------------------------------------------------------------------------------
def test_the_codex_output_of_that_evening_is_a_limit_until_the_time_it_names():
    hit = limits.detect(CODEX_LIMIT, exit_code=1, vendor="codex", at=AT)
    assert hit["vendor"] == "codex" and "hit your usage limit" in hit["message"]
    assert hit["until"] == RESET and hit["until"].tzinfo is not None
    assert limits.detect(CODEX_LIMIT, at=AT)["vendor"] == "codex"                    # the envelope alone is enough, and names it
    rec = limits.record("codex", hit["until"], hit["message"], "lap1", AT)
    assert set(rec) == {"vendor", "until", "message", "seen_at", "by_host"} and rec["by_host"] == "lap1"
    assert limits.when(rec) == "Sun 29 Nov 17:30" and limits.line(rec) == "codex is over its usage limit until Sun 29 Nov 17:30"


def test_no_time_in_the_message_means_the_default_wait():
    out = '{"type":"turn.started"}\n{"type":"error","message":"You have hit your usage limit."}\n{"type":"turn.failed","error":{"message":"You have hit your usage limit."}}\n'
    assert limits.detect(out, at=AT)["until"] == AT + timedelta(minutes=60)
    assert limits.detect(out, at=AT, default_minutes=15)["until"] == AT + timedelta(minutes=15)
    stale = out.replace("usage limit.", "usage limit. Try again at Nov 20th, 2026 9:00 AM.")   # a time already past
    assert limits.detect(stale, at=AT)["until"] == AT + timedelta(minutes=60)
    cfg = Config(home=Path("x"))
    assert limits.default_wait(cfg) == 60
    cfg.limits = {"default_wait_minutes": 20}
    assert limits.default_wait(cfg) == 20
    cfg.limits = {"default_wait_minutes": "soon"}
    assert limits.default_wait(cfg) == 60


@pytest.mark.parametrize("output", [
    # the agent's own words, in a run that finished normally
    '{"type":"item.completed","item":{"type":"agent_message","text":"The API returns 429 when you hit your usage limit; I added a retry."}}\n'
    '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\n',
    # a command whose output says it
    '{"type":"item.completed","item":{"type":"command_execution","command":"pytest","aggregated_output":"E  usage limit reached"}}\n'
    '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\n',
    # an error the CLI recovered from: it went on working and finished
    '{"type":"error","message":"You have hit your usage limit, retrying"}\n'
    '{"type":"item.completed","item":{"type":"file_change","changes":[{"path":"a.py"}]}}\n{"type":"turn.completed"}\n',
    # Claude Code: the words in an assistant message, then a successful result
    '{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"Claude usage limit reached is the error text we must handle."}]}}\n'
    '{"type":"result","subtype":"success","is_error":false,"result":"Handled the usage limit reached message."}\n',
    # an error that is not about a limit
    '{"type":"error","message":"stream disconnected before completion"}\n{"type":"turn.failed","error":{"message":"stream disconnected"}}\n',
    # plain text, last line, but the process succeeded
    "I documented what happens when you've hit your usage limit.\n",
])
def test_the_words_alone_in_a_run_that_worked_are_not_a_limit(output):
    assert limits.detect(output, exit_code=0, vendor="codex", at=AT) is None


def test_plain_text_needs_a_failed_exit_the_message_last_and_no_tool_activity():
    said = f"Claude AI usage limit reached|{EPOCH}\n"
    assert limits.detect(said, exit_code=0, at=AT) is None
    assert limits.detect(said + "done\n", exit_code=1, at=AT) is None                   # not the last output
    worked = '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Edit"}]}}\n' + said
    assert limits.detect(worked, exit_code=1, at=AT) is None                            # it had been working
    hit = limits.detect("some banner\n" + said + "[foreman] note\n", exit_code=1, at=AT)
    assert hit["vendor"] == "claude" and hit["until"] == RESET


@pytest.mark.parametrize("output, code, until", [
    ('{"type":"result","subtype":"success","is_error":true,"result":"Claude AI usage limit reached|%d"}\n' % EPOCH, 1, RESET),
    ('{"type":"result","is_error":true,"result":"Claude usage limit reached. Your limit will reset at 9pm."}\n', 1,
     datetime(2026, 11, 26, 21, 0).astimezone()),
    ('{"type":"result","is_error":true,"result":"You\'ve reached your usage limit. Your limit will reset at 5pm."}\n', 1,
     datetime(2026, 11, 27, 17, 0).astimezone()),                                       # 5pm has passed: tomorrow
    ("You've reached your usage limit · resets 7:30pm\n", 1, datetime(2026, 11, 26, 19, 30).astimezone()),
    ('{"type":"error","error":{"type":"rate_limit_error","message":"This request would exceed your account\'s rate limit."},'
     '"headers":{"retry-after":"1800"}}\n', 1, AT + timedelta(seconds=1800)),
    ('API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"Too many requests"}} retry-after: 120\n', 1,
     AT + timedelta(seconds=120)),
    ('{"type":"error","message":"Quota exceeded for this billing period. Try again in 2 hours 30 minutes."}\n', None,
     AT + timedelta(hours=2, minutes=30)),                                              # any vendor's JSON error envelope
    ('{"event":"error","error":{"message":"You exceeded your current quota"}}\n', None, AT + timedelta(minutes=60)),
])
def test_claude_messages_a_429_and_a_generic_quota_error_are_limits(output, code, until):
    hit = limits.detect(output, exit_code=code, vendor="claude", at=AT)
    assert hit and hit["vendor"] == "claude" and hit["until"] == until, hit


def test_misspelt_limit_settings_are_named_when_team_toml_is_checked():
    assert studio.problems({"limits": {"default_wait_minutes": 30},
                            "studio": {"lead_fallback": ["claude"], "director_fallback": ["claude", "agy"]}}) == []
    said = studio.problems({"limits": {"default_wait_minutes": 0}, "studio": {"lead_fallback": "claude", "director_fallback": [1]}})
    assert len(said) == 3 and "default_wait_minutes" in said[0] and "lead_fallback" in said[1] and "director_fallback" in said[2]


# -- 2. the record, shared by every machine ---------------------------------------------------------------------------
def two_vendor_cfg(tmp_path, host="lap1", **kw):
    """`codex` and `claude` as two local CLIs (stand-ins), codex preferred."""
    cfg = Config(home=tmp_path / host, host=host, vendors=["codex", "claude"], queue_backend="file",
                 queue_path=str(tmp_path / "q"), prefer=["codex", "claude"],
                 adapters={"codex": {"kind": "generic", "command": sys.executable, "args": [FAKE_LIMIT]},
                           "claude": {"kind": "generic", "command": sys.executable, "args": [FAKE_AGENT]}},
                 repos=[RepoCfg(REPO)], reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class SharedControl(LocalControl):
    """Two hosts over one control folder: what two machines see after a fetch."""

    def __init__(self, cfg, root):
        super().__init__(cfg)
        self.root = root


@pytest.fixture
def pair(tmp_path):
    root = tmp_path / "control"
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (root / d).mkdir(parents=True)
    q = FileQueue(str(tmp_path / "q"))
    made = []
    for host in ("lap1", "win"):
        cfg = two_vendor_cfg(tmp_path, host)
        made.append(Worker(cfg, queue=q, control=SharedControl(cfg, root), log=lambda m: None))
    return NS(q=q, root=root, w1=made[0], w2=made[1], tmp=tmp_path)


def refused(w, name="run", text=CODEX_LIMIT, code=1):
    """A session folder as a refused Codex session leaves it."""
    run_dir = w.cfg.home / "sessions" / name
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "agent.log").write_text(text, encoding="utf-8")
    (run_dir / "EXIT").write_text(str(code), encoding="utf-8")
    return run_dir


def codex_says(until):
    """The Codex output of that evening, naming `until` the way Codex writes a time ("Nov 29th, 2026 5:30 PM")."""
    th = "th" if 10 <= until.day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(until.day % 10, "th")
    stamp = f"{until:%b} {until.day}{th}, {until.year} {until.hour % 12 or 12}:{until:%M} {'AM' if until.hour < 12 else 'PM'}"
    assert "Nov 29th, 2026 5:30 PM" in CODEX_LIMIT
    return CODEX_LIMIT.replace("Nov 29th, 2026 5:30 PM", stamp)


def test_one_machine_sees_the_limit_and_the_other_stops_using_the_vendor(pair):
    w1, w2 = pair.w1, pair.w2
    any_card, codex_card = TaskCard(goal="write the journal", acceptance=["true"]), \
        TaskCard(goal="write the journal", acceptance=["true"], requires={"agent": "codex"})
    assert w2.match(any_card, {}) == ("codex", "agent")                              # the preferred vendor, before
    reset = (datetime.now() + timedelta(days=3)).replace(second=0, microsecond=0).astimezone()   # three days from now
    rec = w1._limit_hit(refused(w1, text=codex_says(reset)), "codex")
    assert rec["vendor"] == "codex" and rec["by_host"] == "lap1" and "hit your usage limit" in rec["message"]
    on_disk = read_json(pair.root / "limits" / "codex.json")
    assert on_disk == rec and set(on_disk) == {"vendor", "until", "message", "seen_at", "by_host"}
    assert limits.until_of(on_disk) == reset
    until = f"{reset:%a} {reset.day} {reset:%b %H:%M}"                               # e.g. Sun 29 Nov 17:30
    # the other host, same control repo: codex is out, the next preferred vendor takes the card
    assert w2.match(any_card, {}) == ("claude", "agent")
    assert w2.match(codex_card, {}) is None                                          # a card that names codex waits
    assert f"codex is over its usage limit until {until}" in w2._match_reason and "needs agent codex" in w2._match_reason
    w2.heartbeat()
    beat = read_json(pair.root / "workers" / "win.json")
    assert beat["unavailable"] == {"codex": f"over its usage limit until {until}"} and beat["vendors"] == ["claude"]
    lines = status_lines(w2.cfg, pair.q, w2.control)
    assert any(l.startswith(f"LIMIT: codex is over its usage limit until {until}") and "work limits clear codex" in l
               for l in lines)
    # a later refusal that names no time never shortens the wait
    again = w2._limit_hit(refused(w2, text=CODEX_LIMIT.replace(" at Nov 29th, 2026 5:30 PM", " later")), "codex")
    assert again["until"] == rec["until"] and read_json(pair.root / "limits" / "codex.json")["by_host"] == "lap1"
    # prose about a limit in a session that worked records nothing
    ok = '{"type":"item.completed","item":{"type":"agent_message","text":"handled: usage limit reached"}}\n{"type":"turn.completed"}\n'
    w2.control.clear_limit("codex")
    assert w2._limit_hit(refused(w2, text=ok, code=0), "codex") is None and w2._limits() == {}


def held_until(ctl, vendor, minutes=180, message="You've hit your usage limit."):
    return ctl.record_limit(vendor, now() + timedelta(minutes=minutes), message)


def test_a_passed_record_is_ignored_and_dropped(pair):
    w1, w2 = pair.w1, pair.w2
    a_card = TaskCard(goal="write the journal", acceptance=["true"])
    held_until(w1.control, "codex")
    assert w2.match(a_card, {}) == ("claude", "agent")
    write_json(limits.path(pair.root, "codex"), limits.record("codex", now() - timedelta(minutes=1), "old", "lap1"))
    assert w2._limits() == {} and w2.control.limits() == {} and w2._unavailable_now() == {}
    assert w2.match(a_card, {}) == ("codex", "agent")                                # used again, nobody did anything
    assert not any(l.startswith("LIMIT") for l in status_lines(w2.cfg, pair.q, w2.control))
    assert w2.control.drop_passed_limits() == ["codex"] and not limits.path(pair.root, "codex").exists()
    assert w2.control.drop_passed_limits() == []


def test_fm_limits_lists_them_and_clear_puts_the_vendor_back(pair, monkeypatch, capsys):
    w1, w2 = pair.w1, pair.w2
    monkeypatch.setattr(cli, "_ctx", lambda *a, **k: (w1.cfg, pair.q, w1.control))
    cli.cmd_limits(argparse.Namespace(action=None, vendor=None))
    assert "no vendor is over its usage limit" in capsys.readouterr().out
    rec = held_until(w2.control, "codex")
    cli.cmd_limits(argparse.Namespace(action=None, vendor=None))
    out = capsys.readouterr().out
    assert limits.line(rec) in out and "on win" in out
    a_card = TaskCard(goal="write the journal", acceptance=["true"])
    assert w2.match(a_card, {}) == ("claude", "agent")
    cli.cmd_limits(argparse.Namespace(action="clear", vendor="codex"))
    assert "codex is used again" in capsys.readouterr().out
    assert w2.match(a_card, {}) == ("codex", "agent") and not limits.path(pair.root, "codex").exists()
    with pytest.raises(SystemExit, match="no usage limit is on record for codex"):
        cli.cmd_limits(argparse.Namespace(action="clear", vendor="codex"))
    a = cli.build_parser().parse_args(["limits", "clear", "codex"])
    assert a.fn is cli.cmd_limits and (a.action, a.vendor) == ("clear", "codex")
    assert cli.build_parser().parse_args(["limits"]).action is None


# -- 3. a build that hits the limit ------------------------------------------------------------------------------------
def test_a_build_that_hits_the_limit_is_given_back_uncounted_and_the_next_vendor_builds_it(env):
    """Real git, one card, two vendors. codex is preferred and refuses the session; the card must come back ready with
    its generation unchanged, the limit on record, and then be built by claude: by this machine, and offered so by another."""
    q = FileQueue(env["qdir"])
    py = sys.executable.replace("\\", "/")
    check = f'"{py}" -c "import os,sys; sys.exit(not os.path.exists(\'area/out.txt\'))"'
    q.create(REPO, "the journal", render_body(TaskCard(goal="write area/out.txt", acceptance=[check],
                                                       scope={"paths": ["area/**"]})), ["fm:ready"])
    adapters = {"codex": {"kind": "generic", "command": sys.executable, "args": [FAKE_LIMIT]},
                "claude": {"kind": "generic", "command": sys.executable, "args": [FAKE_AGENT]}}
    said = []
    w1 = Worker(env["make_cfg"]("lap1", vendors=["codex", "claude"], adapters=adapters, prefer=["codex", "claude"]), queue=q,
                log=said.append)
    approval.record(w1.control, q.list(REPO, "ready"), "test")
    w1.serve(once=True)
    ctl = ControlRepo(env["make_cfg"]("observer"))
    ctl.refresh()
    rec = ctl.task(K)
    comments = q.comments(REPO, 1)
    assert rec["state"] == "ready" and rec["generation"] == 0, (rec, said)           # as if it had never been claimed
    assert not rec.get("blocked_reason") and not rec.get("failures") and not rec.get("tooling_generations")
    assert q.get(REPO, 1).state == "ready" and ctl.claims() == []
    assert any("claimed by `lap1` using `codex`" in c for c in comments)
    (note,) = [c for c in comments if "usage limit" in c]
    assert "`codex` is over its usage limit until" in note and "this card was not attempted" in note
    assert not any("blocked" in c.lower() or "no changes" in c for c in comments)
    held = ctl.limits()
    assert set(held) == {"codex"} and held["codex"]["by_host"] == "lap1" and "hit your usage limit" in held["codex"]["message"]
    assert not (w1.cfg.home / "worktrees" / "acme__app" / "1-g1").exists()           # the refused run's worktree is gone
    # another machine on the same control repo: it does not start codex, the next preferred vendor takes the card
    w2 = Worker(env["make_cfg"]("win", vendors=["codex", "claude"], adapters=adapters, prefer=["codex", "claude"]), queue=q,
                log=lambda m: None)
    w2.control.refresh()
    assert w2.match(parse_card(q.get(REPO, 1).body), {}) == ("claude", "agent")
    assert "over its usage limit until" in w2._unavailable_now()["codex"]
    # and this machine builds it with claude, as generation 1, in the place the refused run had
    w1.serve(once=True)
    ctl.refresh()
    rec = ctl.task(K)
    assert rec["state"] == "verified" and rec["generation"] == 1, (rec, q.comments(REPO, 1), said)
    assert rec["verified"]["vendor"] == "claude" and state.attempts(rec) == 1


# -- 4. reviews, the lead, the director -------------------------------------------------------------------------------
@pytest.fixture
def studio_env(tmp_path):
    """A verified card of a team whose lead is `codex`, over a real checkout; `independent` is not required unless a test
    says so. `script` says what each session does: "limit" leaves the refused Codex output, "pass" a verdict."""
    import subprocess

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=wt, check=True,
                              capture_output=True, text=True).stdout.strip()
    wt = tmp_path / "wt"
    wt.mkdir()
    git("init", "-q", "-b", "main")
    (wt / "README.md").write_text("app\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (wt / "README.md").write_text("app v2\n")
    git("commit", "-q", "-am", "change")
    sha = git("rev-parse", "HEAD")
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg(REPO)], reviewers=["me"],
                 max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0,
                 teams={"quests": {"title": "Quests", "lead": "codex", "accept": "medium"}},
                 studio={"name": "Northwind"}, reviews={"retry_minutes": 0})
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    q, ctl = FileQueue(cfg.queue_path), LocalControl(cfg)
    q.create(REPO, "the journal", render_body(TaskCard(goal="write the journal", acceptance=["true"], team="quests")),
             ["fm:verified"])
    approval.record(ctl, [q.get(REPO, 1)], "owner")           # it ran, so it was approved: reviews read the approved text
    rec = state.read(ctl.root, K)
    rec.update(state="verified", generation=1, team="quests", risk={"tier": "low", "reasons": []},
               verified={"sha": sha, "base": base, "branch": "b", "run_id": "r1", "vendor": "fake", "at": iso()})
    state.write(ctl.root, rec)
    write_json(ctl.root / "runs" / state.key_path(K) / "r1" / "result.json",
               {"tested_sha": sha, "base_sha": base, "run_id": "r1", "vendor": "fake", "stages": [],
                "risk": {"tier": "low", "reasons": []}})
    w = Worker(cfg, queue=q, control=ctl, log=lambda m: None)
    for name in ("codex", "claude"):
        w.adapters[name] = NS(remote=False, family=name)
    seen = NS(sessions=[], script=[])

    def session(adapter, issue, card_, team, wt_, run_dir, prompt, role, run_id, sha_, vendor=None):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        seen.sessions.append((role, vendor or team.lead))
        act = seen.script.pop(0) if seen.script else "none"
        if act == "limit":
            (run_dir / "agent.log").write_text(CODEX_LIMIT, encoding="utf-8")
            (run_dir / "EXIT").write_text("1", encoding="utf-8")
        elif act == "pass":
            write_json(run_dir / "verdict.json", {"verdict": "pass", "note": "looked"})
        elif act in ("retry", "escalate"):
            write_json(run_dir / "triage.json", {"action": act, "note": "LEAD-NOTE"})
        elif act == "owner":
            write_json(run_dir / "director.json", {"action": "owner", "note": "OWNER-NOTE: pick one"})
        return {}
    w._lead_session = session
    w._review_checkout = lambda repo, sha_, tag: str(wt)
    w._drop_review_checkout = lambda repo, path: None
    w._skills_text = lambda issue, card_, wt_, **k: ""
    w._studio_accept = lambda *a, **k: None
    w._settle_round = lambda *a: None

    def passes(n=1):
        for _ in range(n):
            w._review_rounds(REPO, {r["key"]: r for r in ctl.tasks()}, {i.key: i for i in q.list(REPO)})
    return NS(cfg=cfg, q=q, ctl=ctl, w=w, wt=wt, sha=sha, base=base, seen=seen, passes=passes,
              comments=lambda: q.comments(REPO, 1), lead=lambda: ctl.task(K)["review_dispatch"]["lead"])


def test_a_lead_review_that_hits_the_limit_is_not_an_attempt_and_the_fallback_lead_reviews_next(studio_env):
    e = studio_env
    e.cfg.studio["lead_fallback"] = ["claude"]
    e.seen.script += ["limit", "pass"]
    e.passes()
    d = e.lead()
    assert e.seen.sessions == [("lead-review", "codex")]
    assert d["attempts"] == 0 and not d["open"] and d["history"][-1]["why"] == "limit" and not d["history"][-1]["counted"]
    assert set(e.ctl.limits()) == {"codex"} and e.ctl.task(K).get("reviews", []) == []
    assert not any("no verdict" in c or "the director decides" in c for c in e.comments())
    (held,) = [c for c in e.comments() if "usage limit" in c]
    assert "did not run" in held and "does not count as an attempt" in held
    e.passes()                                                                       # the next pass: claude acts as lead
    assert e.seen.sessions == [("lead-review", "codex"), ("lead-review", "claude")]
    (r,) = e.ctl.task(K)["reviews"]
    assert (r["role"], r["verdict"], r["by"]) == ("lead", "pass", "lead:quests")       # still the team's lead review
    assert r["acting_vendor"] == "claude" and r["instead_of"] == "codex" and e.lead()["attempts"] == 1
    assert any("Quests lead review" in c and "Lead review by claude (codex is over its usage limit)" in c for c in e.comments())


def test_with_no_fallback_the_lead_review_is_held_and_resumes_after_fm_limits_clear(studio_env, monkeypatch):
    e = studio_env
    # 2026-11-26 (audit finding 4): with no listed fallback another local vendor family now stands in, so a hold
    # only remains on a machine where the limited vendor is the only agent
    e.w.adapters = {"codex": e.w.adapters["codex"]}
    e.seen.script += ["limit", "pass"]
    e.passes(n=4)                                                                    # refused once, then held: no more sessions
    assert e.seen.sessions == [("lead-review", "codex")]
    d = e.lead()
    assert d["attempts"] == 0 and not d["open"] and len(d["history"]) == 1 and not d.get("stopped")
    assert not state.review_gave_up(e.ctl.task(K), 3) and len([c for c in e.comments() if "usage limit" in c]) == 1
    assert e.w._lead_held(e.ctl.task(K)).startswith("codex is over its usage limit until")
    monkeypatch.setattr(cli, "_ctx", lambda *a, **k: (e.cfg, e.q, e.ctl))
    cli.cmd_limits(argparse.Namespace(action="clear", vendor="codex"))               # the owner topped up
    e.passes()                                                                       # nobody ran work review-again
    assert e.seen.sessions == [("lead-review", "codex"), ("lead-review", "codex")]
    (r,) = e.ctl.task(K)["reviews"]
    assert r["verdict"] == "pass" and "acting_vendor" not in r and e.lead()["attempts"] == 1


def test_a_dispatched_review_uses_its_fallback_while_its_vendor_is_limited_and_is_held_without_one(studio_env):
    e = studio_env
    e.cfg.teams["quests"] = {"title": "Quests", "lead": "", "accept": "none", "require_reviews": ["independent"]}
    e.cfg.reviews = {"independent": {"vendor": "codex", "fallback": ["claude"]}, "retry_minutes": 0}
    e.seen.script += ["limit", "pass"]
    e.passes()
    d = e.ctl.task(K)["review_dispatch"]["independent"]
    assert e.seen.sessions == [("review-independent", "codex")] and d["attempts"] == 0 and d["history"][-1]["why"] == "limit"
    assert not any("no verdict" in c or "record one with" in c for c in e.comments())
    assert e.w._review_vendor("independent", "fake") == ("claude", False)
    e.passes()
    assert e.seen.sessions[-1] == ("review-independent", "claude")
    assert [(r["role"], r["verdict"], r["by"]) for r in e.ctl.task(K)["reviews"]] == [("independent", "pass", "independent:claude")]
    # no fallback, and the only other vendor built the commit: held, not dispatched, not counted
    e.cfg.reviews["independent"] = {"vendor": "codex"}
    del e.w.adapters["claude"]
    assert e.w._review_vendor("independent", "fake") is None
    e.ctl.clear_limit("codex")
    assert e.w._review_vendor("independent", "fake") == ("codex", False)


def blocked(e):
    rec = state.read(e.ctl.root, K)
    rec.update(state="blocked", generation=1, blocked_reason="checks failed")
    state.write(e.ctl.root, rec)
    e.q.set_state(REPO, 1, "blocked")
    approval.record(e.ctl, [e.q.get(REPO, 1)], "me")
    issue = e.q.get(REPO, 1)
    c = parse_card(issue.body)
    return issue, c, e.w.team_of(issue, c), {"run_id": "r1", "generation": 1, "stages": []}


def test_a_triage_that_hits_the_limit_uses_no_retry_and_the_fallback_lead_triages(studio_env):
    e = studio_env
    e.cfg.studio["lead_fallback"] = ["claude"]
    issue, c, team, result = blocked(e)
    e.seen.script += ["limit", "retry"]
    entry = e.w._lead_triage(issue, c, team, e.wt, result)
    assert e.seen.sessions == [("lead-triage", "codex"), ("lead-triage", "claude")] and entry["action"] == "retry"
    rec = e.ctl.task(K)
    assert rec["state"] == "ready" and rec["lead_retries"] == 1 and len(rec["triage"]) == 1
    assert any("lead triage" in x and "Lead triage by claude (codex is over its usage limit)" in x for x in e.comments())
    assert not any("could not triage" in x for x in e.comments())


def test_with_no_fallback_a_refused_triage_counts_nothing_and_does_not_blame_the_lead(studio_env):
    e = studio_env
    # 2026-11-26 (audit finding 4): with no listed fallback another local vendor family now stands in, so a hold
    # only remains on a machine where the limited vendor is the only agent
    e.w.adapters = {"codex": e.w.adapters["codex"]}
    issue, c, team, result = blocked(e)
    e.seen.script += ["limit"]
    assert e.w._lead_triage(issue, c, team, e.wt, result) is None
    rec = e.ctl.task(K)
    assert e.seen.sessions == [("lead-triage", "codex")] and rec["state"] == "blocked"
    assert not rec.get("lead_retries") and not rec.get("triage") and not rec.get("director_turns")
    assert not any("could not triage" in x for x in e.comments())
    (said,) = [x for x in e.comments() if "usage limit" in x]
    assert "did not triage this block" in said and "No retry was used" in said
    assert e.w._lead_triage(issue, c, team, e.wt, result) is None                    # held now: no session at all
    assert len(e.seen.sessions) == 1


def test_the_automatic_director_hands_its_turn_back_and_its_fallback_decides(studio_env):
    e = studio_env
    e.cfg.studio.update(director_agent="codex", director_fallback=["claude"])
    e.cfg.teams["quests"]["lead"] = "claude"
    issue, c, team, result = blocked(e)
    e.seen.script += ["escalate", "limit", "owner"]
    assert e.w._lead_triage(issue, c, team, e.wt, result)["action"] == "escalate"
    assert e.seen.sessions == [("lead-triage", "claude"), ("director", "codex"), ("director", "claude")]
    rec = e.ctl.task(K)
    assert rec["director_turns"] == 1                                                # the refused session used none
    assert [d["action"] for d in rec["director"]] == ["owner"]
    assert any("Director session by claude (codex is over its usage limit)" in x for x in e.comments())
    # with no fallback (and, since the 2026-11-26 audit, no other local vendor family to stand in) the turn is not
    # used either, and the card says why it waits
    e.cfg.studio.pop("director_fallback")
    e.w.adapters = {"codex": e.w.adapters["codex"]}
    e.w._director_turn(issue, c, team, e.wt, result, {"kind": "escalate", "entry": {"note": "x"}})
    rec = e.ctl.task(K)
    assert rec["director_turns"] == 1 and len(e.seen.sessions) == 3
    assert "codex is over its usage limit until" in rec["director"][-1]["note"]


# -- 5. the stall notice names it first -------------------------------------------------------------------------------
def test_the_stalled_message_names_the_limit_first_when_nothing_can_build(world, hook):  # noqa: F811
    cfg, q, ctl, w = world
    cfg.notify = {"discord_webhook_env": "FOREMAN_TEST_DISCORD", "stalled_after_minutes": 30, "events": ["stalled"]}
    for name in ("mail tests", "aura tests"):                                        # 1, 2: blocked for another reason
        card(q, name, "blocked")
    work = card(q, "journal")                                                        # 3: ready, and only `fake` builds here
    approval.record(ctl, [work], "me")
    for n in (1, 2):
        moved(ctl, n, "blocked", 120, blocked_reason="its checks failed twice")
    rec = held_until(ctl, "fake", minutes=3 * 24 * 60)
    line = limits.line(rec)
    w._why_now = {}
    assert w._try_start(work, ({}, {}), {3: work}) is False and not w.running
    assert w._why_now[work.key].startswith(line)
    w._why = dict(w._why_now)
    s = notify.stall(cfg, ctl, q.list(REPO), [mine(w)])
    assert s["limits"] == [line] and s["reasons"][0] == (line, [work.key])            # before the two blocked cards
    assert s["reasons"][1] == ("Blocked: its checks failed twice", ["acme/app#1", "acme/app#2"])
    assert s["line"].startswith(f"STALLED: no card can move; 3 open. {line}. ") and "work limits clear fake" in s["unblock"]
    assert seen_for(w, q, 31)
    w._notify(q.list(REPO), ({}, {}))
    (text,) = hook
    assert text.index(line) < text.index("Blocked: its checks failed twice") and text.splitlines()[1].startswith(f"**{line}**")
    w._notify(q.list(REPO), ({}, {}))
    assert len(hook) == 1                                                            # once: no separate notice for the limit
    # a limit that rerouting absorbs (no card waits for it) is not named
    ctl.clear_limit("fake")
    held_until(ctl, "codex")
    w._why = {work.key: "No agent or slot on this machine can take it."}
    s = notify.stall(cfg, ctl, q.list(REPO), [mine(w)])
    assert s["limits"] == [] and "usage limit" not in notify.stall_text(s, 40) and s["reasons"][0][0].startswith("Blocked")


def test_a_held_lead_review_is_the_stall_reason_of_its_finished_card(world):  # noqa: F811
    cfg, q, ctl, w = world
    cfg.notify = {"stalled_after_minutes": 30}
    cfg.teams = {"quests": {"lead": "codex", "accept": "medium"}}
    card(q, "journal", "verified", team="quests")
    moved(ctl, 1, "verified", 90, team="quests", verified={"sha": "a" * 40})
    rec = held_until(ctl, "codex")
    s = notify.stall(cfg, ctl, q.list(REPO), [mine(w)])
    assert s["limits"] == [limits.line(rec)] and s["reasons"][0][0] == f"Review held: {limits.line(rec)}"
    cfg.studio = {"lead_fallback": ["claude"]}                                       # a fallback lead: not held by the limit
    s = notify.stall(cfg, ctl, q.list(REPO), [mine(w)])
    assert s["limits"] == [] and s["reasons"][0][0] == "Finished, waiting for a review or an acceptance"

"""2026-11-25: three verified cards sat for four hours. Each had passed its checks, a dispatched review was running when the
worker was restarted for an `work update`, the review ended with no verdict, and Workcard said "record one with work review"
and waited for a person for good (the only way out was to cancel and refile). A review that ends without a verdict is now
sent again by itself, up to `[reviews] max_attempts` (default 3) per commit and role; a stop or restart does not count;
after the last attempt the card says how often it tried and why, and goes to the director's desk."""
import argparse
import dataclasses
import json
import subprocess
import sys

import pytest

from workcard import accept, cli, config, state, studio
from workcard.queue import FileQueue
from workcard.util import write_json
from workcard.worker import Worker
from tests.test_gap_fixes import K, add, approved_as_it_ran, set_rec
from tests.test_studio_assets import LocalControl

REPO = "acme/app"


def _git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    """A verified card whose `independent` review (vendor fake) is dispatched by the reconciler, over a real checkout.
    `session.script` says what each review session does: "none" writes no verdict, "pass" / "defect" write one,
    "touch" edits a file, "stop" is a worker stop (the stop event is set), "boom" raises."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git("init", "-q", "-b", "main", cwd=wt)
    (wt / "README.md").write_text("app\n")
    _git("add", "-A", cwd=wt)
    _git("commit", "-q", "-m", "base", cwd=wt)
    base = _git("rev-parse", "HEAD", cwd=wt)
    (wt / "README.md").write_text("app v2\n")
    _git("commit", "-q", "-am", "change", cwd=wt)
    sha = _git("rev-parse", "HEAD", cwd=wt)
    cfg = config.Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file",
                        queue_path=str(tmp_path / "q"), adapters={"fake": {"kind": "generic", "command": sys.executable}},
                        repos=[config.RepoCfg(REPO)], reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0,
                        min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    cfg.teams = {"art": {"require_reviews": ["independent"], "lead": "", "accept": "none"}}
    cfg.reviews = {"independent": {"vendor": "fake", "prefer_other_vendor": False}, "retry_minutes": 0}
    q, ctl = FileQueue(cfg.queue_path), LocalControl(cfg)
    add(q, state_="verified", team="art")
    approved_as_it_ran(ctl)
    set_rec(ctl, K, state="verified", generation=1, team="art", risk={"tier": "low"},
            verified={"sha": sha, "branch": "b", "run_id": "r1", "at": "2026-11-25T10:00:00+00:00"})
    write_json(ctl.root / "runs" / state.key_path(K) / "r1" / "result.json", {"tested_sha": sha, "base_sha": base, "run_id": "r1",
                                                                             "stages": [], "risk": {"tier": "low", "reasons": []}})
    seen = {"sessions": [], "comments": [], "script": []}

    def wire(w):
        def session(adapter, issue, card, team, wt_, run_dir, prompt, role, run_id, sha_, vendor=None):
            run_dir.mkdir(parents=True, exist_ok=True)
            seen["sessions"].append((w.cfg.host, role))
            act = seen["script"].pop(0) if seen["script"] else "none"
            if act in ("pass", "defect"):
                (run_dir / "verdict.json").write_text(json.dumps({"verdict": act, "note": "looked"}), encoding="utf-8")
            elif act == "touch":
                (wt_ / "README.md").write_text("tampered\n")
            elif act == "stop":
                w.stop.set()
            elif act == "boom":
                raise RuntimeError("the agent crashed")
            elif act == "interrupt":
                raise KeyboardInterrupt
            elif act == "timeout":
                (run_dir / "TIMEOUT").write_text("x")
            return {}
        w._lead_session = session
        w._review_checkout = lambda repo, sha_, tag: str(wt)
        w._drop_review_checkout = lambda repo, path: None
        w._comment = lambda repo, n, text: seen["comments"].append(text)
        w._studio_accept = lambda *a, **k: None
        w._settle_round = lambda *a: None
        return w

    w = wire(Worker(cfg, queue=q, control=ctl, log=lambda m: None))

    def passes(worker=None, n=1):
        for _ in range(n):
            wk = worker or w
            wk._review_rounds(REPO, {r["key"]: r for r in wk.control.tasks()}, {i.key: i for i in wk.queue.list(REPO)})

    ns = argparse.Namespace(cfg=cfg, q=q, ctl=ctl, w=w, sha=sha, base=base, seen=seen, passes=passes, wire=wire, wt=wt)
    ns.disp = lambda: ctl.task(K)["review_dispatch"]["independent"]
    ns.disp_of = lambda role: ctl.task(K)["review_dispatch"][role]
    ns.script = lambda *acts: seen["script"].extend(acts)
    return ns


def test_a_review_that_returns_no_verdict_is_sent_again_and_its_pass_counts(env):
    env.script("none", "pass")
    env.passes()
    d = env.disp()
    assert d["attempts"] == 1 and not d["open"] and d["history"][-1]["why"] == "no verdict" and d["history"][-1]["counted"]
    assert env.ctl.task(K).get("reviews", []) == []                      # the retry path invents nothing
    env.passes()
    assert len(env.seen["sessions"]) == 2
    (r,) = env.ctl.task(K)["reviews"]
    assert (r["role"], r["verdict"], r["note"]) == ("independent", "pass", "looked")
    assert not any("waits for a person" in c or "record one with" in c for c in env.seen["comments"])


def test_after_max_attempts_it_stops_asks_a_person_with_the_reasons_and_never_dispatches_again(env):
    env.script("none", "timeout", "none", "none", "none")
    env.passes(n=6)
    assert len(env.seen["sessions"]) == 3                                # three attempts, then nothing more
    assert env.ctl.task(K).get("reviews", []) == []                      # no pass and no defect was made up
    (said,) = [c for c in env.seen["comments"] if "tried 3 times" in c]  # said once, not once per pass
    assert "no verdict" in said and "ran out of time" in said and "work review-again" in said and "work review " in said
    rec = env.ctl.task(K)
    assert state.review_gave_up(rec, 3) and rec["review_dispatch"]["independent"]["stopped"]
    dec = studio.decision(env.cfg, rec, lambda k: rec)
    assert dec["owner"] == "director" and "ended without a verdict 3 times" in dec["why"]
    from workcard.why import explain
    text = "\n".join(explain(env.cfg, env.q, env.ctl, K))
    assert "tried 3 times and stopped" in text and "reviews still out: independent" in text


def test_max_attempts_is_a_setting(env):
    env.cfg.reviews["max_attempts"] = 2
    env.script("none", "none", "none")
    env.passes(n=5)
    assert len(env.seen["sessions"]) == 2 and any("tried 2 times" in c for c in env.seen["comments"])
    assert config.review_max_attempts(env.cfg) == 2
    env.cfg.reviews["max_attempts"] = "junk"
    assert config.review_max_attempts(env.cfg) == 3


def test_a_review_cut_short_by_a_stop_is_not_an_attempt_and_goes_out_again(env):
    env.script("stop", "pass")
    env.passes()
    d = env.disp()
    assert d["attempts"] == 0 and not d["open"] and d["history"][-1]["why"] == "interrupted" and not d["history"][-1]["counted"]
    (line,) = state.review_pending_lines(env.ctl.task(K), 3)
    assert "attempt 1 of 3" in line and "interrupted" in line and "not counted" in line
    env.w.stop.clear()                                                   # a worker is up again
    env.passes()                                                         # no wait: the attempt was given back
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["pass"]
    assert env.disp()["attempts"] == 1
    assert not any("tried" in c for c in env.seen["comments"])


def test_ctrl_c_in_a_review_is_given_back_and_propagates(env):
    env.script("interrupt")
    with pytest.raises(KeyboardInterrupt):
        env.passes()
    d = env.disp()
    assert d["attempts"] == 0 and not d["open"] and d["history"][-1]["why"] == "interrupted"


def test_a_review_killed_with_its_worker_is_found_by_the_next_worker_start_and_not_counted(env):
    """`work update` kills the worker process: nothing in Python runs. The record still says open, by the old start."""
    assert env.ctl.take_review(K, env.sha, "independent", 3, 0, boot="the-old-worker")
    assert env.disp()["open"] and env.disp()["attempts"] == 1
    env.passes()                                                         # the new worker (another boot, same home)
    d = env.disp()
    assert d["history"][0]["why"] == "interrupted" and not d["history"][0]["counted"]
    assert len(env.seen["sessions"]) == 1 and d["attempts"] == 1         # given back, then taken again at once: still 1
    assert [h["why"] for h in d["history"]] == ["interrupted", "no verdict"]      # then it ran, and ended with no verdict


def test_a_killed_review_that_still_runs_is_not_started_twice_by_the_same_worker(env):
    assert env.ctl.take_review(K, env.sha, "independent", 3, 0, boot=env.w.boot)
    env.passes(n=3)
    assert env.seen["sessions"] == [] and env.disp()["open"]             # open and its own: it is running, leave it


def test_a_review_left_open_by_another_machine_waits_then_counts_as_a_failed_attempt(env):
    other = dataclasses.replace(env.cfg, host="lap2", home=env.cfg.home.parent / "home2")
    (other.control_dir).mkdir(parents=True, exist_ok=True)
    assert env.ctl.take_review(K, env.sha, "independent", 3, 0, boot="lap2-boot") is True
    rec = env.ctl.task(K)
    rec["review_dispatch"]["independent"].update(by="lap2", home=str(other.home))
    set_rec(env.ctl, K, review_dispatch=rec["review_dispatch"])
    env.passes(n=2)
    assert env.seen["sessions"] == [] and env.disp()["open"]             # it may still be running over there
    rec = env.ctl.task(K)
    rec["review_dispatch"]["independent"]["started"] = "2026-11-25T08:00:00+00:00"
    set_rec(env.ctl, K, review_dispatch=rec["review_dispatch"])
    env.script("pass")
    env.passes()
    d = env.disp()
    assert d["history"][0]["why"] == "stale" and d["history"][0]["counted"] and d["attempts"] == 2
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["pass"]


def test_the_attempt_count_survives_a_restart_and_is_seen_by_a_second_machine(env):
    env.script("none", "none")
    env.passes(n=2)
    assert env.disp()["attempts"] == 2
    again = env.wire(Worker(env.cfg, queue=env.q, control=LocalControl(env.cfg), log=lambda m: None))   # a restarted worker
    assert again.boot != env.w.boot
    cfg2 = dataclasses.replace(env.cfg, host="lap2")
    second = env.wire(Worker(cfg2, queue=env.q, control=LocalControl(cfg2), log=lambda m: None))        # another machine
    env.script("none")
    env.passes(second)                                                    # its attempt is the third
    assert env.disp()["attempts"] == 3 and env.seen["sessions"][-1][0] == "lap2"
    env.passes(again, n=3)
    assert len(env.seen["sessions"]) == 3 and any("tried 3 times" in c for c in env.seen["comments"])


def test_a_new_commit_starts_the_count_again(env):
    env.script("none", "none")
    env.passes(n=2)
    new = "b" * 40
    set_rec(env.ctl, K, verified={"sha": new, "branch": "b", "run_id": "r2", "at": "2026-11-25T11:00:00+00:00"})
    assert state.review_dispatch(env.ctl.task(K), "independent") is None
    assert env.ctl.take_review(K, new, "independent", 3, 0, boot="x")
    assert env.disp()["attempts"] == 1 and env.disp()["sha"] == new and "history" not in env.disp()


def test_fm_review_again_re_sends_one_that_had_stopped_without_cancelling_the_card(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_ctx", lambda: (env.cfg, env.q, env.ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    env.script("none", "none", "none", "pass")
    env.passes(n=5)
    assert state.review_gave_up(env.ctl.task(K), 3) and len(env.seen["sessions"]) == 3
    cli.cmd_review_again(argparse.Namespace(key=K, role="independent"))
    assert "independent review will be dispatched again" in capsys.readouterr().out
    d = env.disp()
    assert d["attempts"] == 0 and "stopped" not in d and d["history"][-1]["why"] == "sent again by a person"
    assert env.ctl.task(K)["state"] == "verified" and env.ctl.task(K).get("reviews", []) == []   # nothing recorded by it
    env.passes()
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["pass"] and len(env.seen["sessions"]) == 4
    with pytest.raises(SystemExit) as e:                                  # now it has its verdict: nothing to send
        cli.cmd_review_again(argparse.Namespace(key=K, role=None))
    assert "nothing to send again" in str(e.value)


def test_a_void_review_is_sent_again_inside_the_same_limit(env):
    env.script("touch", "pass")
    env.passes()
    d = env.disp()
    assert d["history"][0]["why"] == "void" and d["history"][0]["counted"] and d["attempts"] == 1
    assert (env.wt / "README.md").read_text() == "app v2\n"               # the tree was restored to the reviewed commit
    env.passes()
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["pass"]
    assert not any("waits for a person" in c for c in env.seen["comments"])


def test_a_crashed_review_session_counts_and_is_sent_again(env):
    env.script("boom", "pass")
    env.passes()
    d = env.disp()
    assert d["history"][0]["why"] == "error" and "RuntimeError" in d["history"][0]["detail"] and d["attempts"] == 1
    env.passes()
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["pass"]


def test_a_defect_the_reviewer_really_wrote_is_recorded_as_a_defect(env):
    env.script("defect")
    env.passes()
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["defect"] and not env.disp()["open"]
    assert "history" not in env.disp()                                    # a verdict is no failed attempt
    assert len(env.seen["sessions"]) == 1


def test_the_lead_review_follows_the_same_rule(env):
    env.cfg.teams = {"art": {"require_reviews": [], "lead": "fake", "accept": "low"}}
    env.script("none", "none", "none")
    env.passes(n=6)
    assert [r for _, r in env.seen["sessions"]] == ["lead-review"] * 3
    assert env.ctl.task(K).get("reviews", []) == []
    assert any("lead review: tried 3 times" in c for c in env.seen["comments"])
    rec = env.ctl.task(K)
    assert studio.decision(env.cfg, rec, lambda k: rec)["owner"] == "director"
    env.ctl.review_again(K, "lead", "me")
    env.script("pass")
    env.passes()
    assert [(r["role"], r["verdict"]) for r in env.ctl.task(K)["reviews"]] == [("lead", "pass")]


def test_records_from_before_attempts_were_tracked_get_a_clean_slate_once(env):
    """The cards of 2026-11-25: three dispatches counted up front by the old worker, killed ones included, no history."""
    set_rec(env.ctl, K, review_dispatch={"independent": {"sha": env.sha, "attempts": 3, "at": "2026-11-25T12:44:00+00:00", "by": "lap1"}})
    env.script("pass")
    env.passes(n=2)
    assert [r["verdict"] for r in env.ctl.task(K)["reviews"]] == ["pass"]
    assert not any("tried" in c for c in env.seen["comments"])


def test_the_running_view_shows_an_open_attempt_but_not_an_ended_one(env):
    from workcard.taskgraph import running_view
    assert env.ctl.take_review(K, env.sha, "independent", 3, 0, boot=env.w.boot)

    def rows():
        recs = {r["key"]: r for r in env.ctl.tasks()}
        return [r for r in running_view(env.cfg, env.ctl.root, [], recs, {i.key: i for i in env.q.list(REPO)}, []) if r.get("kind") == "review"]
    assert [r["role"] for r in rows()] == ["independent"]
    env.ctl.review_ended(K, env.sha, "independent", "no verdict")
    assert rows() == []


def test_a_lead_session_that_crashes_is_closed_as_a_counted_attempt_and_sent_again(env):
    env.cfg.teams = {"art": {"require_reviews": [], "lead": "fake", "accept": "low"}}
    env.script("boom", "pass")
    env.passes()
    d = env.disp_of("lead")
    assert d["history"][0]["why"] == "error" and d["attempts"] == 1 and not d["open"]
    env.passes()
    assert [(r["role"], r["verdict"]) for r in env.ctl.task(K)["reviews"]] == [("lead", "pass")]

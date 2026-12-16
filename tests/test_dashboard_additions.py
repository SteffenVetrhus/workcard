"""2026-11-25f, what the board adds after the noise came out (#79): since you last looked, the health strip, the vendor
scorecard, plan limits, desk age and what waits behind a card, a queue estimate, the control repo's traffic and the
follow-up notes line. Each test is one item of that change; every decision lives in build_state, never in the page."""
import json
import subprocess
from datetime import timedelta

import pytest

from workcard import insights, mergeq, state
from workcard.forecast import _card
from workcard.config import Config, RepoCfg
from workcard.dashboard import build_state
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, now, write_json
from tests.test_dashboard import LocalControl
from tests.test_northwind_lessons import world as mq_world  # noqa: F401  (fixture)

TEAMS = {"eng": {"title": "Engine", "lanes": ["server"], "paths": ["**"], "accept": "none"}}     # no lead: it all goes to you


def ago(**kw):
    return iso(now() - timedelta(**kw))


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(insights, "_TRAFFIC", {})
    cfg = Config(home=tmp_path / "home", host="viewer", queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg("acme/app")], teams=TEAMS, studio={"director": "me"}, heartbeat_seconds=60)
    ctl = LocalControl(cfg)
    for d in ("claims", "tasks", "approved", "runs", "workers", "spend"):
        (cfg.control_dir / d).mkdir(parents=True, exist_ok=True)
    return cfg, FileQueue(cfg.queue_path), ctl


def add(q, title, st, **kw):
    kw.setdefault("acceptance", ["pytest -q"])
    kw.setdefault("size", "S")
    kw.setdefault("goal", f"write the {title.lower()} thing")
    return f"acme/app#{q.create('acme/app', title, render_body(TaskCard(**kw)), [f'fm:{st}'])}"


def put(ctl, key, st, **extra):
    rec = state.read(ctl.root, key)
    rec.update(state=st, generation=1, **extra)
    state.write(ctl.root, rec)
    return rec


def verified(ctl, key, at, **extra):
    sha = f"{abs(hash(key)) % 16 ** 12:012x}" * 3 + "0" * 4
    return put(ctl, key, "verified", verified={"sha": sha, "at": at}, risk={"tier": "low", "reasons": []}, team="eng",
               history=[{"at": at, "event": "verified", "state": "verified"}], **extra)


def event(ctl, key, st, at, title="x"):
    p = ctl.root / "events" / f"{at[:10]}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": at, "key": key, "state": st, "from": "ready", "title": title}) + "\n")


def result(ctl, key, vendor, run="r1", sha=None, minutes=20, tokens=1000, size="S", at=None, ok=True, st="verified"):
    n = key.rpartition("#")[2]
    write_json(ctl.root / "runs" / "acme__app" / n / run / "result.json",
               {"key": key, "run_id": run, "ok": ok, "vendor": vendor, "size": size, "state": st, "tested_sha": sha or key + run,
                "usage": {"minutes": minutes, "tokens": tokens}, "finished_at": at or ago(hours=2), "acceptance": []})


# -- 1: since you last looked ----------------------------------------------------------------------------------------------
def test_since_lists_merged_blocked_and_new_desk_cards_with_time_team_milestone_and_lane(board):
    cfg, q, ctl = board
    cfg.lanes = ["Upkeep"]
    merged = add(q, "Kit door", "merged", milestone="Kit", team="eng")
    desk = add(q, "Chore sweep", "verified", milestone="Upkeep", team="eng")
    blocked = add(q, "Slice loot", "blocked", milestone="Slice", team="eng")
    old = add(q, "Ancient", "merged", milestone="Kit")
    accepted_since = add(q, "Reached the desk then moved on", "merged", milestone="Kit")
    put(ctl, merged, "merged")
    verified(ctl, desk, ago(hours=3))
    put(ctl, blocked, "blocked")
    event(ctl, merged, "merged", ago(hours=5), "Kit door")
    event(ctl, desk, "verified", ago(hours=3))
    event(ctl, blocked, "blocked", ago(hours=1))
    event(ctl, old, "merged", ago(days=9))                                   # older than the 7 days the state carries
    event(ctl, accepted_since, "verified", ago(hours=6))                     # verified once, but it is not on the desk now
    ev = build_state(cfg, q, ctl)["insights"]["since"]
    assert [(e["kind"], e["key"]) for e in ev] == [("blocked", blocked), ("needs_you", desk), ("merged", merged)]   # newest first
    by = {e["key"]: e for e in ev}
    assert by[merged]["milestone"] == "Kit" and by[merged]["team"] == "Engine" and by[merged]["title"] == "Kit door" and not by[merged]["lane"]
    assert by[desk]["lane"] is True and by[desk]["milestone"] == "Upkeep"             # a lane is its own group
    assert by[blocked]["at"] and by[blocked]["milestone"] == "Slice"


def test_a_card_that_was_retried_is_not_listed_as_newly_blocked(board):
    cfg, q, ctl = board
    key = add(q, "Flaky", "ready")
    put(ctl, key, "ready")
    event(ctl, key, "blocked", ago(hours=1))
    assert build_state(cfg, q, ctl)["insights"]["since"] == []


def test_the_page_filters_by_the_time_this_browser_last_saw_the_board():
    """The per-browser last-seen filter is the one decision on the page: it reads localStorage and a Mark as seen button."""
    from pathlib import Path
    html = (Path(insights.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    assert 'localStorage.getItem(SEEN_KEY)' in html and "data-seen" in html and "Mark as seen" in html
    assert "Date.parse(e.at) > from" in html


# -- 2: the health strip ---------------------------------------------------------------------------------------------------------
def test_main_green_or_red_says_when_and_where_and_a_never_run_check_says_so(board):
    cfg, q, ctl = board
    assert build_state(cfg, q, ctl)["insights"]["health"]["main"] == []                       # no full check set up: nothing to say
    cfg.merge = {"full_check": "pytest -q"}
    assert build_state(cfg, q, ctl)["insights"]["health"]["main"] == [{"repo": "acme/app", "ran": False}]
    write_json(ctl.root / mergeq.main_path("acme/app"), {"last_run": {"sha": "a" * 40, "at": ago(hours=5), "why": "nightly (02:00)",
                                                                       "ok": True, "host": "lap1", "checks": []}})
    (m,) = build_state(cfg, q, ctl)["insights"]["health"]["main"]
    assert (m["ran"], m["ok"], m["host"], m["why"], m["stale"], m["sha"]) == (True, True, "lap1", "nightly (02:00)", False, "a" * 12)
    write_json(ctl.root / mergeq.main_path("acme/app"),
               {"last_run": {"sha": "b" * 40, "at": ago(days=4), "why": "3 merge(s) since the last full check", "ok": False,
                             "failed_count": 2, "checks": []}, "red": {"since": ago(days=4)}})
    (m,) = build_state(cfg, q, ctl)["insights"]["health"]["main"]
    assert (m["ok"], m["stale"], m["failed_count"]) == (False, True, 2) and "host" not in m and m["red_since"]    # an old run names no machine


def test_the_merge_queue_records_which_machine_ran_the_full_check(mq_world):
    from workcard.util import read_json
    cfg, q, ctl, w = mq_world
    mc = mergeq.MainCheck(mergeq.MergeQueue(w))
    mc._record("acme/app", "main", "c" * 40, [{"cmd": "pytest", "status": "passed"}], None, "nightly", None)
    assert read_json(ctl.root / mergeq.main_path("acme/app"))["last_run"]["host"] == cfg.host


def test_each_machine_shows_version_commit_whether_it_is_behind_why_it_is_paused_and_what_it_can_do(board):
    cfg, q, ctl = board
    hb = lambda **kw: {"slots": {"agent": 2}, "heartbeat": iso(), "vendors": ["claude"], "caps": ["windows"], **kw}
    write_json(ctl.root / "workers" / "lap1.json", {"host": "lap1", **hb(version="0.9.1", commit="abc1234" + "0" * 33, caps=["unity", "windows"])})
    write_json(ctl.root / "workers" / "lap2.json", {"host": "lap2", **hb(version="0.9.0", commit="0011223" + "0" * 33, paused=True,
                                                                            paused_reason="update failed", vendors=["codex"])})
    write_json(ctl.root / "workers" / "lap3.json", {"host": "lap3", **hb(version="0.9.1", commit="abc1234" + "0" * 33, heartbeat=ago(hours=3))})
    ms = {m["host"]: m for m in build_state(cfg, q, ctl)["insights"]["health"]["machines"]}
    assert (ms["lap1"]["status"], ms["lap1"]["commit"], ms["lap1"].get("behind"), ms["lap1"]["caps"]) == ("up", "abc1234", None, ["unity", "windows"])
    assert (ms["lap2"]["status"], ms["lap2"]["reason"], ms["lap2"]["behind"], ms["lap2"]["newest"], ms["lap2"]["vendors"]) == \
        ("paused", "update failed", True, "0.9.1 (abc1234)", ["codex"])
    assert ms["lap3"]["status"] == "silent" and ms["lap3"]["silent_minutes"] >= 170 and ms["lap3"]["behind"] is False


# -- 3: the vendor scorecard -------------------------------------------------------------------------------------------------------
def test_the_scorecard_counts_builds_first_pass_corrections_median_minutes_and_tokens_per_vendor(board):
    cfg, q, ctl = board
    keys = [add(q, f"Card {n}", "verified") for n in range(5)]
    old = add(q, "Last month", "merged")
    for k, vendor, mins in [(keys[0], "claude", 10), (keys[1], "claude", 30), (keys[2], "claude", 20), (keys[3], "codex", 40), (keys[4], "codex", 60)]:
        result(ctl, k, vendor, minutes=mins)
    result(ctl, old, "claude", at=ago(days=20))                                  # outside the 7 days
    review = lambda key, verdict, **kw: put(ctl, key, "verified", reviews=[{"role": "lead", "by": "lead:eng", "sha": key + "r1", "verdict": verdict,
                                                                              "at": ago(hours=1), **kw}])
    review(keys[0], "pass")
    review(keys[1], "defect", correction=keys[4])                                    # claude's card got a correction
    review(keys[3], "pass")
    # keys[2]: no review yet, so it is not counted in the rate; keys[4] is the correction (a build of its own)
    put(ctl, keys[4], "verified", reviews=[{"role": "lead", "by": "lead:eng", "sha": keys[4] + "r1", "verdict": "defect", "at": ago(hours=1)}])
    sc = {r["vendor"]: r for r in insights.scorecard(ctl.results(), {r["key"]: r for r in state.all_tasks(ctl.root)}, {}, {"claude": 5000})}
    assert (sc["claude"]["built"], sc["claude"]["reviewed"], sc["claude"]["first_pass_pct"]) == (3, 2, 50)
    assert (sc["claude"]["corrections"], sc["claude"]["median_minutes"], sc["claude"]["tokens"]) == (1, 20, 5000)
    assert (sc["codex"]["built"], sc["codex"]["reviewed"], sc["codex"]["first_pass_pct"], sc["codex"]["corrections"]) == (2, 2, 50, 0)
    assert sc["codex"]["median_minutes"] == 50 and sc["codex"]["tokens"] is None                   # codex reported no tokens: "not recorded"
    st = build_state(cfg, q, ctl)["insights"]["scorecard"]
    assert {r["vendor"]: r["built"] for r in st} == {"claude": 3, "codex": 2}


def test_a_correction_counts_against_the_vendor_that_built_the_card_it_corrects(board):
    cfg, q, ctl = board
    orig = add(q, "Original", "verified")
    fix = add(q, "Fix", "ready", fixes=int(orig.rpartition("#")[2]))
    result(ctl, orig, "codex")
    put(ctl, orig, "verified", reviews=[])
    put(ctl, fix, "ready", history=[{"at": ago(hours=1), "event": "filed", "state": "ready"}])
    recs = {r["key"]: r for r in state.all_tasks(ctl.root)}
    cards = {i.key: _card(i) for i in q.list("acme/app")}
    sc = {r["vendor"]: r for r in insights.scorecard(ctl.results(), recs, cards, {})}
    assert sc["codex"]["corrections"] == 1
    old = {**recs, fix: {**recs[fix], "history": [{"at": ago(days=9), "event": "filed", "state": "ready"}]}}      # filed before the window
    assert {r["vendor"]: r for r in insights.scorecard(ctl.results(), old, cards, {})}["codex"]["corrections"] == 0


# -- 4: plan limits -------------------------------------------------------------------------------------------------------------------
def test_plan_limits_show_tokens_today_and_this_week_next_to_caps_and_never_invent_one(board):
    cfg, q, ctl = board
    cfg.daily_tokens, cfg.monthly_usd = {"claude": 2000}, {"codex": 100.0}
    d = lambda n: (now() - timedelta(days=n)).strftime("%Y-%m-%d")
    for n in range(7):
        write_json(ctl.root / "spend" / d(n) / "lap1.json", {"claude": {"tokens": 1000, "usd": 5.0}, "codex": {"tokens": 400, "usd": 0}})
    rows = {r["vendor"]: r for r in insights.plan_limits(cfg, {"claude": 1000, "codex": 400}, {d(n): {"claude": 1000, "codex": 400} for n in range(7)},
                                                         {"claude": 35.0, "codex": 25.0}, now())}
    monday_count = now().weekday() + 1                                           # days of this week so far, today included
    assert rows["claude"]["tokens_today"] == 1000 and rows["claude"]["tokens_week"] == 1000 * monday_count
    assert (rows["claude"]["daily_cap"], rows["claude"]["daily_pct"]) == (2000, 50)
    assert (rows["codex"]["daily_cap"], rows["codex"]["daily_pct"], rows["codex"]["usd_cap"], rows["codex"]["usd_pct"]) == (None, None, 100.0, 25)
    assert rows["claude"]["usd_cap"] is None and rows["claude"]["usd_pct"] is None and "weekly_cap" not in rows["claude"]
    assert build_state(cfg, q, ctl)["insights"]["plan_limits"]


# -- 5: the desk: how long it waited and what is behind it -------------------------------------------------------------------------------
def test_desk_cards_say_how_long_they_waited_and_how_many_open_cards_are_behind_them_and_sort_by_that(board):
    cfg, q, ctl = board
    a = add(q, "Hub", "verified", team="eng")
    mid = add(q, "Middle", "ready", depends_on=[int(a.rpartition("#")[2])])
    add(q, "Far", "ready", depends_on=[int(mid.rpartition("#")[2])])                       # through a chain
    add(q, "Pinned", "ready", after=[int(a.rpartition("#")[2])])                            # `after`
    add(q, "Dropped", "cancelled", depends_on=[int(a.rpartition("#")[2])])                  # not open: not counted
    add(q, "Done", "merged", depends_on=[int(a.rpartition("#")[2])])
    b = add(q, "Side", "verified", team="eng")
    add(q, "Behind side", "ready", depends_on=[int(b.rpartition("#")[2])])
    old = add(q, "Oldest but alone", "verified", team="eng")
    new = add(q, "Newest and alone", "verified", team="eng")
    verified(ctl, a, ago(hours=1)), verified(ctl, b, ago(hours=2)), verified(ctl, old, ago(hours=9)), verified(ctl, new, ago(minutes=5))
    desk = build_state(cfg, q, ctl)["studio"]["desk"]
    assert [d["key"] for d in desk] == [a, b, old, new]                                          # cards behind first, then age
    assert [d["behind"] for d in desk] == [3, 1, 0, 0]
    assert all(d["waiting_since"] for d in desk) and desk[2]["waiting_since"] < desk[3]["waiting_since"]


def test_a_correction_of_a_card_counts_behind_it_and_what_waits_on_the_correction_too(board):
    cfg, q, ctl = board
    n = lambda k: int(k.rpartition("#")[2])
    a = add(q, "Original", "verified")
    fix = add(q, "Fix", "ready", fixes=n(a))
    add(q, "After the fix", "ready", depends_on=[n(fix)])
    filed = add(q, "Filed by review", "ready")                                           # linked only by the defect review's `correction`
    done = add(q, "Fix, already merged", "merged", fixes=n(a))                           # finished: waits on nothing
    put(ctl, a, "verified", reviews=[{"role": "lead", "sha": "s", "verdict": "defect", "correction": filed}])
    issues = q.list("acme/app")
    cards = {i.key: _card(i) for i in issues}
    recs = {r["key"]: r for r in state.all_tasks(ctl.root)}
    assert insights.cards_behind(issues, cards, recs)[a] == 2 + 1                         # fix + what waits on it + the review's correction
    assert done not in insights.cards_behind(issues, cards, recs)


def test_waiting_starts_when_the_review_found_the_defect_not_when_it_was_verified():
    rec = {"state": "verified", "history": [{"at": "2026-11-25T08:00:00+00:00", "state": "verified", "event": "verified"}],
           "verified": {"sha": "s1", "at": "2026-11-25T08:00:00+00:00"},
           "reviews": [{"role": "lead", "sha": "s1", "verdict": "defect", "at": "2026-11-25T10:30:00+00:00"}]}
    assert insights.waiting_since(rec, "above what the lead may accept") == "2026-11-25T08:00:00+00:00"
    assert insights.waiting_since(rec, "a review found a defect: lead: x") == "2026-11-25T10:30:00+00:00"
    assert insights.waiting_since({"state": "ready", "history": []}) is None                       # not recorded: left out


# -- 6: the queue estimate -------------------------------------------------------------------------------------------------------------------
def test_the_queue_estimate_is_a_range_from_past_runs_and_says_when_there_are_too_few(board):
    cfg, q, ctl = board
    write_json(ctl.root / "workers" / "lap1.json", {"host": "lap1", "slots": {"agent": 2}, "heartbeat": iso(), "vendors": ["claude"]})
    for n in range(6):
        add(q, f"Ready {n}", "ready")
    add(q, "Mid build", "claimed")
    add(q, "Waiting for review", "verified")
    st = build_state(cfg, q, ctl)["insights"]["queue"]
    assert (st["building"], st["verified"], st["slots"], st["enough"]) == (7, 1, 2, False) and "finish_from" not in st      # no past runs
    for n in range(4):
        result(ctl, f"acme/app#99{n}", "claude", run=f"r{n}", minutes=30 + 10 * n)
    st = build_state(cfg, q, ctl)["insights"]["queue"]
    assert st["enough"] and st["runs"] == 4 and 0 < st["from_minutes"] <= st["to_minutes"]
    assert st["finish_from"] <= st["finish_to"] and st["from_minutes"] >= 7 * 30 / 2 * 0.8              # 7 builds of 30-60 min over 2 slots
    again = build_state(cfg, q, ctl)["insights"]["queue"]
    assert (again["from_minutes"], again["to_minutes"]) == (st["from_minutes"], st["to_minutes"])        # steady between refreshes


def test_no_estimate_when_nothing_is_released_and_none_without_a_machine_up(board):
    cfg, q, ctl = board
    add(q, "Planned", "proposed")
    assert build_state(cfg, q, ctl)["insights"]["queue"] is None
    add(q, "Ready", "ready")
    st = build_state(cfg, q, ctl)["insights"]["queue"]
    assert st["slots"] == 0 and st["enough"] is False


# -- 7: control repo traffic -----------------------------------------------------------------------------------------------------------------------
def git(root, *args, **env):
    import os
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env={**os.environ, **env})


def test_traffic_counts_heartbeat_and_other_commits_per_day_from_the_control_clone_and_caches_the_log(board, monkeypatch):
    cfg, q, ctl = board
    root = ctl.root
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@t"), git(root, "config", "user.name", "t")
    stamp = lambda d: {"GIT_COMMITTER_DATE": f"{d} 12:00:00", "GIT_AUTHOR_DATE": f"{d} 12:00:00"}
    today, yesterday = now().astimezone().strftime("%Y-%m-%d"), (now() - timedelta(days=1)).astimezone().strftime("%Y-%m-%d")
    for i, (d, subject) in enumerate([((now() - timedelta(days=12)).strftime("%Y-%m-%d"), "[lap1] heartbeat"), (yesterday, "[lap1] heartbeat"),
                                       (today, "[lap1] heartbeat"), (today, "[lap2] heartbeat"), (today, "[lap1] claim acme/app#4")]):
        (root / f"f{i}").write_text("x")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", subject, **stamp(d))
    tr = build_state(cfg, q, ctl)["insights"]["traffic"]
    assert len(tr["days"]) == 7 and (tr["heartbeat"], tr["other"]) == (3, 1)                    # the 12-day-old commit is out
    assert tr["days"][-1] == {"day": today, "heartbeat": 2, "other": 1} and tr["days"][-2]["heartbeat"] == 1
    calls = []
    import workcard.util as util
    orig = util.run
    monkeypatch.setattr(util, "run", lambda *a, **k: (calls.append(a), orig(*a, **k))[1])
    build_state(cfg, q, ctl)
    assert calls == []                                                                           # cached for a few minutes: no second git log


def test_traffic_is_left_out_when_the_control_folder_is_not_a_git_clone(board):
    cfg, q, ctl = board
    assert build_state(cfg, q, ctl)["insights"]["traffic"] is None


# -- 8: follow-up notes ------------------------------------------------------------------------------------------------------------------------------
def test_follow_up_notes_are_counted_on_the_open_collecting_cards_and_link_to_them(board):
    cfg, q, ctl = board
    c1 = add(q, "Follow-ups: Kit", "proposed")
    c2 = add(q, "Follow-ups: Slice", "proposed")
    closed = add(q, "Follow-ups: Done", "merged")
    n = lambda k: int(k.rpartition("#")[2])
    write_json(ctl.root / "followups" / "a.json", {"scope": "a", "repo": "acme/app", "issue": n(c1), "notes": [{"id": "1"}, {"id": "2"}]})
    write_json(ctl.root / "followups" / "b.json", {"scope": "b", "repo": "acme/app", "issue": n(c2), "notes": [{"id": "3"}]})
    write_json(ctl.root / "followups" / "c.json", {"scope": "c", "repo": "acme/app", "issue": n(closed), "notes": [{"id": "4"}]})
    write_json(ctl.root / "followups" / "d.json", {"scope": "d", "repo": "acme/app", "issue": None, "notes": [{"id": "5"}]})
    f = build_state(cfg, q, ctl)["insights"]["followups"]
    assert (f["notes"], f["cards"], f["keys"]) == (3, 2, [c1, c2])


def test_no_follow_up_line_when_there_are_none(board):
    cfg, q, ctl = board
    assert build_state(cfg, q, ctl)["insights"]["followups"] is None

"""2026-12-03: finish work before starting new work. the-game had 32 open PRs for 15 jobs (one job had 7): each
correction and merge fix was a new card with a new PR, and new cards kept starting in front of them. The owner: "A new
task is not started if there are things in the PR queue. Things should go from start to finish." ([flow], flow.py)"""
import json
import threading

from workcard import approval, board, flow, statusview, studio, why
from workcard.config import RELOADABLE
from workcard.control import ControlRepo
from tests.test_gap_fixes import add, set_rec, world  # noqa: F401  (fixture)

R = "acme/app#"


def rec(n, st, **kw):
    return {"key": f"{R}{n}", "state": st, "generation": 1, **kw}


def ready(q, ctl, paths=None, **card):
    n = add(q, scope={"paths": paths or [f"src/{len(q.list('acme/app'))}/**"]}, **card)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    return n


def claimed(ctl, n, st="claimed", **kw):
    set_rec(ctl, f"{R}{n}", state=st, generation=1, **kw)
    return n


def a_pass(w, q, ctl):
    """One scheduling pass over every ready card: (keys claimed in order, {key: reason}). Nothing really runs."""
    started, w._why_now = [], {}
    real = ctl.claim

    def claim(key, run_id, vendor, **kw):
        gen = real(key, run_id, vendor, **kw)
        if gen:
            started.append(int(key.rpartition("#")[2]))
        return 0                                   # the record says claimed; no run thread starts
    ctl.claim = claim
    try:
        issues = q.list("acme/app")
        w._flow_begin(issues)
        w._start_ready(w._flow.order([i for i in issues if i.state == "ready"]), ({}, {}), {})
    finally:
        ctl.claim = real
    return started, w._why_now


# -- what a job is -------------------------------------------------------------------------------------------------------
def test_a_job_is_its_root_with_all_corrections_and_merge_fixes():
    jobs = flow.open_jobs([rec(1, "accepted"), rec(2, "verified", fixes=f"{R}1"), rec(3, "claimed", fixes=f"{R}2"),
                           rec(4, "ready", integrates=[f"{R}1"]), rec(5, "blocked"),
                           rec(6, "merged"), rec(7, "cancelled"), rec(8, "done", kind="job"), rec(9, "claimed", kind="job"),
                           {"key": f"{R}10", "state": "ready", "generation": 0}, rec(11, "planned")])
    assert list(jobs) == [f"{R}1", f"{R}5"]                  # closest to merging first
    assert {r["key"] for r in jobs[f"{R}1"]} == {f"{R}{n}" for n in (1, 2, 3, 4)}


def test_a_job_stays_open_until_its_root_merges_or_is_cancelled():
    fix = rec(2, "verified", corrects=f"{R}1")
    assert list(flow.open_jobs([rec(1, "superseded", superseded_by=f"{R}2"), fix])) == [f"{R}1"]
    for st in ("merged", "cancelled"):
        assert not flow.open_jobs([rec(1, st), {**fix, "state": "superseded"}])
    # a correction still open after its root landed is work of its own, not a hidden eighth PR
    assert list(flow.open_jobs([rec(1, "merged"), fix])) == [f"{R}2"]
    # an integrator of several cards is no merge fix of the first one
    assert list(flow.open_jobs([rec(1, "verified"), rec(2, "verified"),
                                rec(3, "claimed", integrates=[f"{R}1", f"{R}2"])])) == [f"{R}1", f"{R}2", f"{R}3"]


# -- 1. the limit ----------------------------------------------------------------------------------------------------------
def test_without_the_setting_nothing_changes(world):
    cfg, q, ctl, w = world
    for n in range(1, 4):
        assert ctl.claim(f"{R}{n}", f"r{n}", "fake", scope=[f"src/{n}/**"])
    assert flow.limit(cfg) == 0 and not flow.one_pr(cfg) and flow.jobs_line(cfg, ctl.tasks()) == ""


def test_at_the_limit_a_new_job_is_refused_and_everything_that_finishes_one_runs(world):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 1}
    claimed(ctl, 1, "verified", verified={"sha": "a" * 40})
    assert not ctl.claim(f"{R}2", "r", "fake", scope=["b/**"])
    assert ctl.last_refusal == "work-in-progress limit: finish #1 first (jobs 1/1)"
    assert ctl.claim(f"{R}3", "r", "fake", scope=["c/**"], fixes=f"{R}1")                    # its correction
    assert ctl.claim(f"{R}4", "r", "fake", scope=["d/**"], integrates=[f"{R}1"])             # its merge fix
    assert ctl.claim(f"{R}5", "r", "fake", scope=["e/**"], wip_exempt=True)                  # P0 or hotfix
    assert ctl.claim(f"{R}6", "r", "fake", scope=["f/**"], serves=[f"{R}1"])                 # an open job waits for it
    assert not ctl.claim(f"{R}7", "r", "fake", scope=["g/**"], serves=[f"{R}99"])            # that job is not open
    assert ctl.claim(f"{R}8", "r", "fake", kind="job")                                       # a build opens no PR
    for n in (1, 3, 4, 5, 6):
        set_rec(ctl, f"{R}{n}", state="merged")
    assert ctl.claim(f"{R}2", "r", "fake", scope=["b/**"])                                   # the jobs landed


def test_p0_and_hotfix_cards_run_at_the_limit_and_others_do_not(world):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 1}
    claimed(ctl, ready(q, ctl, state_="claimed"))
    new, p0, hot = ready(q, ctl), ready(q, ctl, priority="P0"), ready(q, ctl, hotfix=True)
    started, reasons = a_pass(w, q, ctl)
    assert started == [p0, hot] and "finish #1 first" in reasons[f"{R}{new}"]


def test_two_jobs_claimed_in_one_pass_cannot_pass_the_limit(world):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 1}
    ready(q, ctl), ready(q, ctl)
    started, reasons = a_pass(w, q, ctl)                # the pass's own view is older than its first claim
    assert started == [1] and "work-in-progress limit: finish #1 first" in reasons[f"{R}2"]


def test_prerequisites_never_deadlock_at_the_limit(world):
    """An open job waits for #2, #2 waits for #3 (neither started), and for the planned parent #4 with child #5; its
    correction #6, which nobody claimed, waits for #7. All of those run; the unrelated #8 does not."""
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 1}
    root = ready(q, ctl, depends_on=[2, 4])
    claimed(ctl, root, "ready")                          # started once and sent back: the job is open
    ready(q, ctl, depends_on=[3])
    ready(q, ctl)
    add(q, "the plan", "planned", size="L", goal="a planned parent")
    ready(q, ctl, parent=4)
    ready(q, ctl, fixes=1, after=[7])
    ready(q, ctl)
    ready(q, ctl)
    assert [n for n in range(1, 9) if w_serves(w, q, n)] == [2, 3, 4, 5, 7]
    started, reasons = a_pass(w, q, ctl)
    assert sorted(started) == [3, 5, 7]                  # 2 and 1 wait for their own prerequisites
    assert list(k for k, v in reasons.items() if "work-in-progress" in v.lower()) == [f"{R}8"]
    for n in (3, 5, 7):
        set_rec(ctl, f"{R}{n}", state="merged")
        q.set_state("acme/app", n, "merged")
    set_rec(ctl, f"{R}4", state="done", kind="parent")
    assert a_pass(w, q, ctl)[0] == [2]
    set_rec(ctl, f"{R}2", state="merged")
    q.set_state("acme/app", 2, "merged")
    assert a_pass(w, q, ctl)[0] == [1]                   # and the job that held the limit moves again


def w_serves(w, q, n):
    w._flow_begin(q.list("acme/app"))
    return w._flow.serves(f"{R}{n}")


def test_three_machines_claiming_at_once_open_one_job(env):
    """Real git, three control clones: the limit holds because it is decided inside the pushed transaction."""
    ctls = []
    for host in ("win", "desktop", "laptop"):
        cfg = env.make_cfg(host, flow={"max_open_jobs": 1})
        c = ControlRepo(cfg)
        c.refresh()
        ctls.append(c)
    gate, got = threading.Barrier(3), {}

    def go(n, c):
        gate.wait()
        got[n] = c.claim(f"{R}{n}", f"run-{n}", "fake", scope=[f"src/{n}/**"])
    threads = [threading.Thread(target=go, args=(n, c)) for n, c in enumerate(ctls, 1)]
    [t.start() for t in threads]
    [t.join(timeout=120) for t in threads]
    assert sorted(got.values()) == [0, 0, 1], got
    winner = next(n for n, g in got.items() if g)
    for n, c in enumerate(ctls, 1):
        if n != winner:
            assert c.last_refusal == f"work-in-progress limit: finish #{winner} first (jobs 1/1)"


# -- 2. the order, 3. fixes before new cards --------------------------------------------------------------------------------
def test_fixes_of_the_job_closest_to_merging_start_first_then_p0_then_new_jobs(world):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 9}
    far = claimed(ctl, ready(q, ctl, state_="blocked"), "blocked", verified={"sha": "a" * 40})
    near = claimed(ctl, ready(q, ctl, state_="accepted"), "accepted", accepted={"sha": "b" * 40})
    needed = ready(q, ctl)
    new = ready(q, ctl, priority="P1")
    p0 = ready(q, ctl, priority="P0")
    far_fix = ready(q, ctl, fixes=far, depends_on=[needed])
    merge_fix = ready(q, ctl, integrates=[near])
    issues = [i for i in q.list("acme/app") if i.state == "ready"]
    w._flow_begin(q.list("acme/app"))
    from workcard import forecast
    plain = forecast.order(issues, q.list("acme/app"))
    assert [i.number for i in w._flow.order(plain)] == [merge_fix, far_fix, p0, needed, new]


def test_a_waiting_fix_wins_over_a_new_card_on_the_same_files(world):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 9}
    root = claimed(ctl, ready(q, ctl, ["quests/**"], state_="verified"), "verified", verified={"sha": "a" * 40})
    new = ready(q, ctl, ["quests/boss.cs"])
    other = ready(q, ctl, ["art/**"])
    urgent = ready(q, ctl, ["quests/hot.cs"], priority="P0")
    fix = ready(q, ctl, ["quests/**"], fixes=root, requires={"caps": ["unity"]})        # this machine cannot run it
    started, reasons = a_pass(w, q, ctl)
    assert started == [urgent, other]
    assert reasons[f"{R}{new}"] == f"Waiting: {R}{fix} of an open job goes first on the same files or group."
    assert ctl.task(f"{R}{urgent}")["state"] == "claimed"                 # running work is never stopped for it
    q.set_state("acme/app", fix, "cancelled")
    set_rec(ctl, f"{R}{fix}", state="cancelled")
    set_rec(ctl, f"{R}{urgent}", state="merged")
    ctl.force_release(f"{R}{urgent}")
    assert new in a_pass(w, q, ctl)[0]                                    # the fix is gone: nothing waits for it


def test_a_fix_nobody_approved_holds_no_new_card_back(world):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 9}
    root = claimed(ctl, ready(q, ctl, ["quests/**"], state_="verified"), "verified", verified={"sha": "a" * 40})
    new = ready(q, ctl, ["quests/boss.cs"])
    add(q, "unapproved", fixes=root, scope={"paths": ["quests/**"]})
    assert a_pass(w, q, ctl)[0] == [new]


# -- 4. one PR per job ------------------------------------------------------------------------------------------------------
def prs(q):
    return json.loads((q._dir("acme/app") / "prs.json").read_text())


def with_pr(ctl, q, n, st="verified", **kw):
    url = q.open_pr("acme/app", f"fm/acme/app/{n}/g1", "main", f"#{n}", "b")
    claimed(ctl, n, st, verified={"sha": f"{n}" * 40, "branch": f"fm/acme/app/{n}/g1"}, pr=url, published=True, **kw)
    return url


def test_a_job_shows_one_pr_and_a_cancelled_correction_gives_it_back(world):
    cfg, q, ctl, w = world
    q._dir("acme/app").mkdir(parents=True, exist_ok=True)
    urls = [with_pr(ctl, q, 1, "accepted"), with_pr(ctl, q, 2, fixes=f"{R}1"), with_pr(ctl, q, 3, fixes=f"{R}2"),
            with_pr(ctl, q, 4)]
    recs = lambda: {r["key"]: r for r in ctl.tasks()}
    w._close_stale_prs("acme/app", recs())
    assert not any(p.get("closed") for p in prs(q))                       # off by default
    cfg.flow = {"one_pr_per_job": True}
    w._close_stale_prs("acme/app", recs())
    assert [bool(p.get("closed")) for p in prs(q)] == [True, True, False, False]
    assert urls[2] in prs(q)[0]["close_comment"] and "branch is kept" in prs(q)[0]["close_comment"]
    calls = []
    w.queue.close_pr, real = (lambda *a: calls.append(a)), w.queue.close_pr
    w._close_stale_prs("acme/app", recs())
    set_rec(ctl, f"{R}3", state="claimed")                                # it runs again: nothing flips
    w._close_stale_prs("acme/app", recs())
    assert calls == []
    w.queue.close_pr = real
    set_rec(ctl, f"{R}3", state="cancelled")
    w._close_stale_prs("acme/app", recs())
    assert [bool(p.get("closed")) for p in prs(q)] == [True, False, True, False]
    assert "pr_superseded" not in ctl.task(f"{R}2")


def test_a_pr_github_would_not_close_is_tried_again(world):
    cfg, q, ctl, w = world
    cfg.flow = {"one_pr_per_job": True}
    q._dir("acme/app").mkdir(parents=True, exist_ok=True)
    with_pr(ctl, q, 1), with_pr(ctl, q, 2, fixes=f"{R}1")
    real = q.close_pr

    def offline(*a):
        raise RuntimeError("gh: connection reset")
    q.close_pr = offline
    w._close_stale_prs("acme/app", {r["key"]: r for r in ctl.tasks()})
    assert not ctl.task(f"{R}1").get("pr_superseded")
    q.close_pr = real
    w._close_stale_prs("acme/app", {r["key"]: r for r in ctl.tasks()})
    assert prs(q)[0]["closed"] and ctl.task(f"{R}1")["pr_superseded"]


def test_the_merge_queue_reopens_a_replaced_pr_before_it_merges_it(world):
    from workcard.mergeq import MergeQueue
    cfg, q, ctl, w = world
    cfg.merge = {"queue": True, "push": "pr"}
    q._dir("acme/app").mkdir(parents=True, exist_ok=True)
    url = with_pr(ctl, q, 1, "accepted", accepted={"sha": "1" * 40}, pr_superseded="file-pr://acme/app/9")
    q.close_pr("acme/app", url, "replaced")
    mq = MergeQueue(w)
    mq._fetch = lambda clone, base: "h2"                       # the base moved while the checks ran (2026-12-13):
    assert mq._push(None, "acme/app", "main", ctl.task(f"{R}1"), "m", "h") == (None, "moved")   # not what was checked
    assert not prs(q)[0].get("merged_head")
    mq._fetch = lambda clone, base: "h"                        # the base is still the commit the checks ran on
    assert mq._push(None, "acme/app", "main", ctl.task(f"{R}1"), "m", "h") == ("pr", "")
    assert not prs(q)[0].get("closed") and prs(q)[0]["merged_head"] == "1" * 40


# -- 5. what people see -----------------------------------------------------------------------------------------------------
def test_status_idle_reason_and_why_name_the_job_to_finish(world, monkeypatch):
    cfg, q, ctl, w = world
    cfg.flow = {"max_open_jobs": 1}
    claimed(ctl, ready(q, ctl, state_="verified"), "verified", verified={"sha": "a" * 40})
    n = ready(q, ctl)
    started, reasons = a_pass(w, q, ctl)
    assert started == []
    idle = w._idle_reason(0, {"x": "Waiting for #9 to be accepted or merged.", **reasons})
    assert idle.lower().startswith("work-in-progress limit: finish #1 first") and "2 ready task(s)" in idle
    assert statusview.free_slot_reason({"why": reasons}, {f"{R}{n}"}) == \
        "1 ready, none fits (1 work-in-progress limit: finish #1 first)"
    assert "jobs 1/1" in statusview.board_count_line(statusview.gather(cfg, q, ctl))
    assert "OPEN WORK    jobs 1/1" in board.status_lines(cfg, q, ctl)
    assert any("work-in-progress limit: finish #1 first (jobs 1/1)" in x for x in why.explain(cfg, q, ctl, f"{R}{n}"))
    cfg.flow = {}
    assert not any("work-in-progress" in x for x in why.explain(cfg, q, ctl, f"{R}{n}"))


def test_the_settings_are_checked_and_apply_without_a_restart():
    assert "flow" in RELOADABLE
    assert studio.problems({"flow": {"max_open_jobs": 12, "one_pr_per_job": True}}) == []
    for bad in ({"max_open_jobs": "12"}, {"max_open_jobs": -1}, {"max_open_jobs": True}, {"one_pr_per_job": 1},
                {"max_jobs": 3}):
        assert any("[flow]" in p for p in studio.problems({"flow": bad})), bad

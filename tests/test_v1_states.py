"""v1 P1-P5, P7 and the smaller items, at unit level (control logic on a local folder, no git push)."""
import json
import subprocess
import sys

import pytest

from workcard import state, testreports, verify
from workcard.config import Config, RepoCfg
from workcard.ledger import Ledger, format_summary
from workcard.taskspec import Acceptance, TaskCard
from tests.test_studio_assets import LocalControl

PY = sys.executable.replace("\\", "/")
K = "acme/game#1"


@pytest.fixture
def ctl(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", reviewers=["lead"], repos=[RepoCfg("acme/game")],
                 queue_backend="file", queue_path=str(tmp_path / "q"))
    for d in ("claims", "locks", "tasks"):
        (cfg.control_dir / d).mkdir(parents=True)
    return LocalControl(cfg)


def verify_task(ctl, key, gen, run, sha="a" * 40, **claim):
    assert ctl.claim(key, run, "claude", **claim) == gen
    assert ctl.submit(key, run, gen, None, "verified", {"verified": {"sha": sha, "branch": state.branch(key, gen)}})


# -- P1 generations and submit ------------------------------------------------------------------------
def test_generations_increase_and_only_the_current_one_submits(ctl):
    assert ctl.claim(K, "r1", "claude") == 1
    ctl.cfg.lease_ttl_seconds = -600                     # r1 goes silent
    ctl.heartbeat({K: ("r1", None)}, {"host": "lap1"})
    assert ctl.take_expired(K, "r1", "requeue-x")
    ctl.drop_claim(K, "requeue-x")
    assert ctl.task(K)["state"] == "ready"
    ctl.cfg.lease_ttl_seconds = 600
    assert ctl.claim(K, "r2", "claude") == 2
    assert not ctl.submit(K, "r1", 1, None, "verified", {"verified": {"sha": "x"}})     # stale
    assert (ctl.root / "runs" / "acme__game" / "1" / "r1" / "stale.json").exists()
    assert ctl.task(K)["state"] == "claimed" and ctl.task(K)["generation"] == 2
    assert ctl.submit(K, "r2", 2, None, "verified", {"verified": {"sha": "b" * 40}})
    assert ctl.task(K)["state"] == "verified" and ctl.lease(K) is None
    assert state.branch(K, 2) == "fm/acme/game/1/g2" and state.accepted_tag(K) == "fm/accepted/acme/game/1"


def test_expired_lease_cannot_submit_or_renew_before_takeover(ctl, tmp_path):
    ctl.cfg.lease_ttl_seconds = -600
    assert ctl.claim(K, "r1", "claude") == 1
    ctl.cfg.lease_ttl_seconds = 600
    assert ctl.heartbeat({K: ("r1", None)}, {"host": "lap1"}) == {K}
    run = tmp_path / "candidate"
    run.mkdir()
    (run / "evidence.json").write_text('{"tested_sha": "candidate"}')
    assert not ctl.submit(K, "r1", 1, run, "verified", {"verified": {"sha": "candidate"}})
    task, claim, result, evidence = ctl.task_run(K)
    assert task["state"] == "claimed" and claim["expired"]
    assert result == evidence == {}
    retained = ctl.root / "runs" / "acme__game" / "1" / "r1"
    assert json.loads((retained / "stale.json").read_text())["reason"] == "lease expired before submission"
    assert (retained / "evidence.json").exists()
    assert ctl.take_expired(K, "r1", "requeue-x")


# -- P2 acceptance ------------------------------------------------------------------------------------
def test_accept_binds_to_the_verified_sha_and_freezes(ctl):
    verify_task(ctl, K, 1, "r1", sha="c0ffee" + "0" * 34)
    ok, why = ctl.accept(K, "deadbeef", "lead")
    assert not ok and "verified at c0ffee" in why and "exact full SHA" in why
    assert not ctl.accept(K, "c0ffee", "lead")[0]                 # a prefix under 7 characters is not enough
    ok, _ = ctl.accept(K, "c0ffee" + "0" * 34, "lead")
    assert ok and ctl.task(K)["accepted"]["sha"] == "c0ffee" + "0" * 34
    assert ctl.claim(K, "r9", "claude") == 0 and "accepted" in ctl.last_refusal   # frozen
    ok, why = ctl.accept(K, "c0ffee" + "0" * 34, "other")                          # frozen: says who, changes nothing
    assert ok and "already accepted by lead" in why and ctl.task(K)["accepted"]["by"] == "lead"


def test_only_listed_reviewers_accept(ctl, monkeypatch):
    from workcard import accept
    from workcard.queue import FileQueue
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    q = FileQueue(ctl.cfg.queue_path)
    q.create("acme/game", "t", "x", ["fm:verified"])
    verify_task(ctl, K, 1, "r1")
    assert accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "intern")[0] is False
    ok, msg = accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "lead")
    assert ok and "fm/accepted/acme/game/1" in msg and q.get("acme/game", 1).state == "accepted"
    assert accept.accept(Config(home=ctl.cfg.home), q, ctl, K, "a" * 40, "lead")[0] is False   # no reviewers set


def test_pr_approval_counts_only_from_a_listed_reviewer_on_the_exact_head(ctl, monkeypatch):
    from workcard import accept
    from tests.test_safety import offline_worker
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    w, q = offline_worker(ctl.cfg.home.parent, reviewers=["lead"])
    w.control = ctl
    w.cfg.repos = [RepoCfg("acme/game")]
    q.create("acme/game", "t", "x", ["fm:verified"])
    verify_task(ctl, K, 1, "r1", sha="f" * 40)
    approvals = [{"login": "lead", "commit": "0" * 40}, {"login": "random", "commit": "f" * 40}]
    q.pr_approvals = lambda repo, head: approvals
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert ctl.task(K)["state"] == "verified"                    # stale approval, unlisted approver
    approvals.append({"login": "lead", "commit": "f" * 40})
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert ctl.task(K)["state"] == "accepted" and q.get("acme/game", 1).state == "accepted"


def test_cancelled_or_closed_never_satisfies_a_dependency(ctl):
    from tests.test_safety import offline_worker
    w, _ = offline_worker(ctl.cfg.home.parent)
    w.control = ctl
    card = TaskCard(goal="quest after validators", acceptance=["x"], depends_on=[1])
    issue = type("I", (), {"repo": "acme/game", "key": "acme/game#2"})()
    assert not w._deps_done(issue, card)
    ctl.set_task_state(K, "cancelled")
    assert not w._deps_done(issue, card)
    ctl.set_task_state(K, "merged")
    assert w._deps_done(issue, card)
    assert TaskCard(goal="corrects the boss fight", acceptance=["x"], corrects=7, base_from=3).dependencies == [3, 7]


# -- P3/P5 holds, groups, corrections -------------------------------------------------------------------
def test_holds_last_until_merged_and_groups_are_exclusive_unless_shared(ctl):
    verify_task(ctl, K, 1, "r1", exclusive=["Assets/Scenes/Marsh.unity"], groups=["zone-session-lifecycle", "ui-copy"])
    assert ctl.claim("acme/game#2", "r2", "claude", scope=["Assets/Scenes/**"]) == 0          # verified still holds
    assert "held by acme/game#1" in ctl.last_refusal
    assert ctl.claim("acme/game#3", "r3", "claude", scope=["Docs/**"], groups=["zone-session-lifecycle"]) == 0
    assert "zone-session-lifecycle" in ctl.last_refusal
    assert ctl.claim("acme/game#4", "r4", "claude", scope=["Docs/**"], groups=["ui-copy"], shared_groups=("ui-copy",))
    ctl.set_task_state(K, "merged")                                                            # releases holds
    assert ctl.claim("acme/game#3", "r3", "claude", scope=["Tools/**"], groups=["zone-session-lifecycle"])


def test_correction_supersedes_only_when_accepted_and_can_fail_safely(ctl):
    M = "acme/game#5"
    verify_task(ctl, K, 1, "r1", exclusive=["Assets/Scenes/Marsh.unity"], groups=["boss-fight"])
    assert ctl.claim(M, "r5", "claude", corrects=K) == 0 and "only an accepted task" in ctl.last_refusal
    ctl.accept(K, "a" * 40, "lead")
    # the correction may work on the corrected task's paths; the original stays accepted meanwhile
    assert ctl.claim(M, "m1", "claude", scope=["Assets/Scenes/**"], groups=["boss-fight"], corrects=K) == 1
    assert ctl.task(K)["state"] == "accepted"
    assert ctl.claim("acme/game#8", "r8", "claude", corrects=K) == 0 and "already in progress" in ctl.last_refusal
    # it fails once and is retried: nothing is stuck (the old bug: the retry was refused forever)
    assert ctl.submit(M, "m1", 1, None, "blocked", {"blocked_reason": "crash"})
    assert ctl.set_task_state(M, "ready", expect=("blocked",))
    assert ctl.claim(M, "m2", "claude", scope=["Assets/Scenes/**"], corrects=K) == 2
    assert ctl.submit(M, "m2", 2, None, "verified", {"verified": {"sha": "b" * 40, "branch": state.branch(M, 2)}})
    ctl.accept(M, "b" * 40, "lead")
    old, new = ctl.task(K), ctl.task(M)
    assert old["state"] == "superseded" and old["superseded_by"] == M
    assert old["holds"] == {"exclusive": [], "groups": []}                    # nothing left stuck
    assert new["holds"] == {"exclusive": ["Assets/Scenes/Marsh.unity"], "groups": ["boss-fight"]}
    assert state.satisfied(old, ctl.task)                                     # dependents of K follow M
    assert ctl.claim("acme/game#6", "r6", "claude", scope=["Docs/**"], groups=["boss-fight"]) == 0


def test_cancelled_correction_leaves_the_original_accepted(ctl):
    verify_task(ctl, K, 1, "r1", groups=["boss-fight"])
    ctl.accept(K, "a" * 40, "lead")
    assert ctl.claim("acme/game#5", "m1", "claude", corrects=K) == 1
    ctl.set_task_state("acme/game#5", "cancelled")
    assert ctl.task(K)["state"] == "accepted" and ctl.task(K)["holds"]["groups"] == ["boss-fight"]


# -- P4/P7 evidence, stages, baselines --------------------------------------------------------------------
JUNIT = """<testsuite><testcase classname="t.Zone" name="spawns"/><testcase classname="t.Zone" name="navmesh">
<failure/></testcase><testcase classname="t.Quest" name="flaky"><failure/></testcase><testcase classname="t.X" name="s"><skipped/></testcase></testsuite>"""
TRX = """<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"><Results>
<UnitTestResult testName="A" outcome="Passed"/><UnitTestResult testName="B" outcome="Failed"/><UnitTestResult testName="C" outcome="NotExecuted"/></Results></TestRun>"""


def test_reports_give_test_identities(tmp_path):
    (tmp_path / "j.xml").write_text(JUNIT)
    (tmp_path / "t.trx").write_text(TRX)
    assert testreports.parse(tmp_path / "j.xml") == {"format": "junit", "total": 4, "failed": ["t.Quest.flaky", "t.Zone.navmesh"], "skipped": 1, "passed": 1, "failed_count": 2, "valid": True, "error": None}
    assert testreports.parse(tmp_path / "t.trx") == {"format": "trx", "total": 3, "failed": ["B"], "skipped": 1, "passed": 1, "failed_count": 1, "valid": True, "error": None}
    assert testreports.parse(tmp_path / "missing.xml") is None


def test_stages_no_new_failures_failed_and_unrun(tmp_path):
    (tmp_path / "junit_src.xml").write_text(JUNIT)
    fail = f'"{PY}" -c "import shutil; shutil.copy(\'junit_src.xml\', \'j.xml\'); raise SystemExit(1)"'
    ok = f'"{PY}" -c "print(1)"'
    acc = [Acceptance(cmd=ok), Acceptance(cmd=fail, report="j.xml"), Acceptance(cmd=ok)]
    known = {fail: {"failures": ["t.Zone.navmesh", "t.Quest.flaky"]}}
    stages = verify.run_stages(acc, tmp_path, None, known)
    assert [s["status"] for s in stages] == ["passed", "no_new_failures", "passed"]
    assert stages[1]["skipped"] == 1 and stages[1]["new_failures"] == []
    known[fail]["failures"] = ["t.Zone.navmesh"]
    stages = verify.run_stages(acc, tmp_path, None, known)
    assert [s["status"] for s in stages] == ["passed", "failed", "unrun"]          # later stage never "passed"
    assert stages[1]["new_failures"] == ["t.Quest.flaky"] and stages[2]["exit_code"] is None
    assert [s["status"] for s in verify.run_stages(acc, tmp_path, None, {})] == ["passed", "failed", "unrun"]
    recs = verify.baseline_records("acme/game", stages, "abc", {"os": "x"})
    (rec,) = recs.values()
    assert rec["command"] == fail and rec["failures"] == ["t.Quest.flaky", "t.Zone.navmesh"]
    assert [s["status"] for s in verify.run_stages(acc, tmp_path, None, known, skip_all=True)] == ["unrun"] * 3


def test_a_leftover_report_cannot_excuse_a_failure(tmp_path):
    (tmp_path / "j.xml").write_text(JUNIT)                     # e.g. written earlier by the agent itself
    crash = f'"{PY}" -c "raise SystemExit(3)"'                   # fails without writing a report
    (stage,) = verify.run_stages([Acceptance(cmd=crash, report="j.xml")], tmp_path, None,
                                 {crash: {"failures": ["t.Quest.flaky", "t.Zone.navmesh"]}})
    assert stage["status"] == "failed" and stage["failures"] is None and not (tmp_path / "j.xml").exists()


def test_evidence_is_invalid_if_anything_changes_after_testing(tmp_path):
    from workcard.util import run
    git = lambda cwd, *a, check=True: run(["git", *a], cwd=cwd, check=check)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("1")
    for cmd in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"]):
        subprocess.run(["git", *cmd], cwd=tmp_path, check=True)
    sha = git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    assert verify.worktree_state(git, tmp_path, sha) == (True, "")
    (tmp_path / "a.txt").write_text("2")
    ok, why = verify.worktree_state(git, tmp_path, sha)
    assert not ok and "changed after testing" in why
    ev = verify.evidence(sha, "base", [], verify.environment(Config(home=tmp_path, host="h")), [tmp_path / "a.txt"], ok, why)
    assert ev["tested_sha"] == sha and not ev["valid"] and len(ev["artifacts"][0]["sha256"]) == 64
    assert ev["environment"]["python"] and ev["environment"]["os"]


# -- smaller: unknown usage ------------------------------------------------------------------------------
def test_usage_a_vendor_cannot_measure_is_unknown_not_zero(tmp_path):
    led = Ledger.create(tmp_path, {"budget": {"tool_calls": 10, "tokens": 1000, "minutes": 60}}, {"key": K}, measures=set())
    used = led.summary()["used"]
    assert used["tool_calls"] is None and used["tokens"] is None and used["usd"] is None
    assert "tokens unknown" in format_summary(led.summary()) and led.record("fm", tool="checkpoint") == []
    from workcard.planner import calibrate
    runs = [{"size": "S", "ok": True, "type": "agent", "usage": {"minutes": 5, "tool_calls": None, "tokens": None, "files": 1}}] * 6
    c = calibrate(runs)["S"]
    assert c["minutes"] == 6 and c["tokens"] == 200_000            # unknown excluded -> default, not 0


# -- pinned handoff: a verified commit releases downstream work; a moved pin makes results stale ----------
def test_a_verified_commit_releases_downstream_work_without_acceptance(ctl):
    from tests.test_safety import offline_worker
    w, _ = offline_worker(ctl.cfg.home.parent)
    w.control = ctl
    issue = type("I", (), {"repo": "acme/game", "key": "acme/game#2"})()
    screen = TaskCard(goal="wire the character screen", acceptance=["x"], after=[1])
    assert "verified commit" in w._waiting_for(issue, screen)               # #1 has not produced anything
    verify_task(ctl, K, 1, "r1", sha="a" * 40)
    assert w._waiting_for(issue, screen) == ""                              # verified is enough ...
    assert "accepted or merged" in w._waiting_for(
        issue, TaskCard(goal="needs the accepted build", acceptance=["x"], depends_on=[1]))   # ... unless asked to wait
    assert w._pins(issue, screen) == {K: {"sha": "a" * 40, "run_id": "r1"}}
    assert TaskCard(goal="build on the screen", acceptance=["x"], build_on=1).pinned_dependencies == [1]
    ctl.set_task_state(K, "claimed")                                        # upstream is being redone
    assert w._waiting_for(issue, screen).endswith("to produce a verified commit.")
    with pytest.raises(ValueError):
        w._pins(issue, screen)


def test_results_go_stale_when_an_upstream_pin_moves(ctl):
    up, down = "acme/game#1", "acme/game#2"
    verify_task(ctl, up, 1, "r1", sha="a" * 40)
    inputs = {up: state.pin(ctl.task(up))}
    verify_task(ctl, down, 1, "r2", sha="b" * 40)
    ctl.set_task_state(down, "verified", inputs=inputs)
    assert state.stale_inputs(ctl.task(down), ctl.task) == []
    ctl.set_task_state(up, "claimed")                                       # redone: no pin right now
    assert state.stale_inputs(ctl.task(down), ctl.task) == [{"key": up, "built_on": "a" * 40, "now": None}]
    assert ctl.claim(up, "r3", "claude") is not False
    ctl.submit(up, "r3", ctl.task(up)["generation"], None, "verified", {"verified": {"sha": "c" * 40, "branch": "x"}})
    assert state.stale_inputs(ctl.task(down), ctl.task) == [{"key": up, "built_on": "a" * 40, "now": "c" * 40}]
    ctl.accept(up, "c" * 40, "lead")                                        # accepting the same commit changes nothing
    assert state.pin(ctl.task(up))["sha"] == "c" * 40
    assert state.stale_inputs({"state": "claimed", "inputs": inputs}, ctl.task) == []   # a task being rebuilt is not judged


def test_a_correction_does_not_wait_on_the_paths_its_original_holds(ctl):
    """2026-11-08: #705 fixed #684, which held the kit's texture folder (verified) while its merge waited for #705."""
    verify_task(ctl, K, 1, "r1", exclusive=["Assets/Kits/ruins/**"])
    fix = "acme/game#9"
    assert ctl.claim(fix, "f0", "claude", scope=["Assets/Kits/ruins/textures/**"]) == 0           # a stranger still waits
    assert "exclusive paths held by acme/game#1" in ctl.last_refusal
    assert ctl.claim(fix, "f1", "claude", scope=["Assets/Kits/ruins/textures/**"], fixes=K) == 1  # its own correction does not


def test_a_merge_fix_of_a_correction_does_not_wait_on_its_lineage(ctl):
    """2026-11-08: O <- C (fixes O) <- M (merge fix, integrates C). O and C both still hold their paths until M lands,
    and M used to wait on both."""
    o, c, m = "acme/game#1", "acme/game#2", "acme/game#3"
    verify_task(ctl, o, 1, "r1", exclusive=["Assets/Kits/ruins/**"])
    assert ctl.claim(c, "c1", "claude", scope=["Assets/Kits/ruins/**"], fixes=o) == 1
    ctl.submit(c, "c1", 1, None, "verified", {"verified": {"sha": "c" * 40, "branch": "x"}})
    ctl.accept(c, "c" * 40, "lead")
    assert ctl.claim("acme/game#8", "s1", "claude", scope=["Assets/Kits/ruins/a.png"]) == 0     # a stranger waits
    assert ctl.claim(m, "m1", "claude", scope=["Assets/Kits/ruins/**"], integrates=[c]) == 1, ctl.last_refusal


# -- 2026-12-13: the acceptance tag --------------------------------------------------------------------------------
def _code_repo(tmp_path):
    from tests.conftest import bare_repo, git
    url = bare_repo(tmp_path / "game.git", {"README.md": "game\n"})
    work = tmp_path / "game.git-seed"
    first = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    (work / "README.md").write_text("game v2\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "v2", cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)
    return url, work, first, git("rev-parse", "HEAD", cwd=work).stdout.strip()


def test_a_tag_moved_on_the_remote_does_not_stop_the_next_acceptance(tmp_path):
    """`git fetch --tags` refuses the whole fetch when a tag moved ("would clobber existing tag"). Workcard moves
    fm/accepted/... itself for a rebased card, so one such move made every later accept on that machine fail."""
    from workcard import accept
    from tests.conftest import git
    url, work, first, second = _code_repo(tmp_path)
    cfg = Config(home=tmp_path / "home", host="lap1", repos=[RepoCfg("acme/game", url=url)])
    assert accept.tag_accepted(cfg, "acme/game", "fm/accepted/acme/game/1", first) is None
    git("push", "-q", "--force", "origin", f"{second}:refs/tags/fm/accepted/acme/game/1", cwd=work)   # another machine moved it
    assert accept.tag_accepted(cfg, "acme/game", "fm/accepted/acme/game/2", second) is None
    assert "already points at" in accept.tag_accepted(cfg, "acme/game", "fm/accepted/acme/game/1", first)
    assert accept.tag_accepted(cfg, "acme/game", "fm/accepted/acme/game/1", first, move=True) is None
    assert first in git("ls-remote", "--tags", url, "refs/tags/fm/accepted/acme/game/1").stdout


def _verified(ctl, monkeypatch, tagged):
    from workcard import accept
    from workcard.queue import FileQueue

    def tag(cfg, repo, name, sha, move=False):
        tagged.append(move)
        return None
    monkeypatch.setattr(accept, "tag_accepted", tag)
    q = FileQueue(ctl.cfg.queue_path)
    q.create("acme/game", "t", "x", ["fm:verified"])
    verify_task(ctl, K, 1, "r1")
    return accept, q


def test_a_tag_left_by_an_acceptance_that_was_refused_is_moved_and_a_listed_login_in_another_case_accepts(ctl, monkeypatch):
    tagged = []
    accept, q = _verified(ctl, monkeypatch, tagged)
    ok, _ = accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "Lead")          # reviewers = ["lead"]: logins ignore case
    assert ok and tagged == [True]                                       # no acceptance on record: a tag elsewhere is stale


def test_a_defect_recorded_while_the_tag_is_made_is_not_accepted_over(ctl, monkeypatch):
    from workcard import accept
    tagged = []
    accept, q = _verified(ctl, monkeypatch, tagged)

    def tag(cfg, repo, name, sha, move=False):
        ctl.add_review(K, "a" * 40, "mira", "visual", "defect", "the door never opens")
        return None
    monkeypatch.setattr(accept, "tag_accepted", tag)
    ok, msg = accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "lead")
    assert not ok and "was recorded while it was being accepted" in msg and "the door never opens" in msg
    assert ctl.task(K)["state"] == "verified"
    ok, _ = accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "lead", override_defect=True)
    assert ok and ctl.task(K)["accepted"]["overrode_defects"]


def test_a_declared_name_does_not_accept_a_card_that_lives_on_github(ctl, monkeypatch):
    """2026-12-13: the queue backend is each machine's own setting, and with the file queue the name is WORKCARD_USER.
    A home with the file queue and a team's control repo accepted that team's card as any listed reviewer."""
    tagged = []
    accept, q = _verified(ctl, monkeypatch, tagged)
    rec = state.read(ctl.root, K)
    rec["pr"] = "https://github.com/acme/game/pull/7"
    state.write(ctl.root, rec)
    assert accept.declared(ctl.cfg)                               # the file queue: nothing vouches for "lead"
    ok, msg = accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "lead")
    assert not ok and "is a GitHub card" in msg and tagged == [] and ctl.task(K)["state"] == "verified"
    rec["pr"] = "file-pr://acme/game/7"                           # the sandbox's own pull request: as before
    state.write(ctl.root, rec)
    assert accept.accept(ctl.cfg, q, ctl, K, "a" * 40, "lead")[0]

"""PR projection fixes found on a real multi-laptop repo: one PR per verified generation (no duplicates
across machines), PRs closed when their work no longer stands, and listings that do not lose old issues."""
import json
import subprocess
from datetime import timedelta

from workcard import state
from workcard.config import Config, RepoCfg
from workcard.control import publish_claim
from workcard.queue import LIST_LIMIT, GitHubQueue
from workcard.util import iso, now
from tests.test_studio_assets import LocalControl
from tests.test_v1_review_fixes import worker_for
from tests.test_v1_states import K, ctl, verify_task  # noqa: F401  (fixture)


def other_laptop(ctl, host="lap2"):
    """A second machine on the same control state (LocalControl transactions run against one folder)."""
    cfg = Config(home=ctl.cfg.home, host=host, reviewers=["lead"], repos=[RepoCfg("acme/game")],
                 queue_backend="file", queue_path=ctl.cfg.queue_path)
    return LocalControl(cfg)


def submit_verified(ctl, run="r1", gen=1, claimed_by="lap1"):
    assert ctl.claim(K, run, "claude") == gen
    v = {"sha": "c" * 40, "branch": state.branch(K, gen), "generation": gen}
    ctl.submit(K, run, gen, None, "verified", {"verified": v, "publish": "draft_pr", "published": False,
                                                "title": "Boss loot", "publishing": publish_claim(claimed_by, gen)})


def prs(q):
    p = q._dir("acme/game") / "prs.json"
    return json.loads(p.read_text()) if p.exists() else []


def expire_publish_claim(ctl):
    rec = ctl.task(K)
    rec["publishing"]["until"] = iso(now() - timedelta(seconds=1))
    state.write(ctl.root, rec)


# -- one PR per generation ----------------------------------------------------------------------------
def test_another_laptop_does_not_open_a_pr_the_verifying_worker_is_opening(ctl):
    submit_verified(ctl)                                   # lap1 verified it and holds the publish claim
    w2, q = worker_for(other_laptop(ctl))
    w2.cfg.host = "lap2"
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    w2.reconcile_states("acme/game", q.list("acme/game"))
    assert prs(q) == [] and ctl.task(K)["published"] is False


def test_an_expired_publish_claim_is_taken_over_by_exactly_one_laptop(ctl):
    submit_verified(ctl)
    expire_publish_claim(ctl)                              # lap1 died before it opened the PR
    w2, q = worker_for(other_laptop(ctl, "lap2"))
    w3, _ = worker_for(other_laptop(ctl, "lap3"))
    w2.cfg.host, w3.cfg.host = "lap2", "lap3"
    w3.queue = q
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    assert other_laptop(ctl, "lap2").claim_publish(K, 1)                # lap2 wins the claim first ...
    assert not other_laptop(ctl, "lap3").claim_publish(K, 1)            # ... so lap3 is refused
    w3.reconcile_states("acme/game", q.list("acme/game"))
    assert prs(q) == []
    w2.reconcile_states("acme/game", q.list("acme/game"))
    (pr,) = prs(q)
    assert pr["head"] == state.branch(K, 1) and "Closes #1" in pr["body"]
    rec = ctl.task(K)
    assert rec["published"] is True and "publishing" not in rec
    w3.reconcile_states("acme/game", q.list("acme/game"))
    assert len(prs(q)) == 1


def test_a_record_from_before_publish_claims_is_still_published_once(ctl):
    assert ctl.claim(K, "r1", "claude") == 1
    ctl.submit(K, "r1", 1, None, "verified", {"verified": {"sha": "c" * 40, "branch": state.branch(K, 1), "generation": 1},
                                             "publish": "draft_pr", "published": False, "title": "Boss loot"})
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    w.reconcile_states("acme/game", q.list("acme/game"))
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert len(prs(q)) == 1 and ctl.task(K)["published"] is True


def test_claim_publish_refuses_anything_but_an_unpublished_current_generation(ctl):
    assert not ctl.claim_publish(K, 1)                                  # never started
    submit_verified(ctl)
    assert not ctl.claim_publish(K, 2)                                  # wrong generation
    ctl.mark_published(K, 1, "file-pr://acme/game/1")
    assert not ctl.claim_publish(K, 1)                                  # already published


# -- PRs closed when their work no longer stands --------------------------------------------------------
def test_cancelling_a_task_closes_its_pr_once_and_keeps_the_branch(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    submit_verified(ctl)
    url = q.open_pr("acme/game", state.branch(K, 1), "main", "t", "b")
    ctl.mark_published(K, 1, url)
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert not prs(q)[0].get("closed")                                  # verified: the PR stays open
    assert ctl.set_task_state(K, "cancelled")
    w.reconcile_states("acme/game", q.list("acme/game"))
    (pr,) = prs(q)
    assert pr["closed"] and "cancelled" in pr["close_comment"] and "branch is kept" in pr["close_comment"]
    assert ctl.task(K)["pr_closed"] is True
    calls = []
    q.close_pr = lambda *a: calls.append(a)
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert calls == []                                                  # closed once, not every tick


def test_a_newer_generation_closes_the_pr_it_replaces(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    submit_verified(ctl)
    first = q.open_pr("acme/game", state.branch(K, 1), "main", "t", "b")
    ctl.mark_published(K, 1, first)
    assert ctl.set_task_state(K, "ready", expect=("verified",))         # rebuilt / retried
    submit_verified(ctl, run="r2", gen=2)
    second = q.open_pr("acme/game", state.branch(K, 2), "main", "t", "b")
    ctl.mark_published(K, 2, second)
    assert ctl.task(K)["prs_to_close"] == [first]
    w.reconcile_states("acme/game", q.list("acme/game"))
    old, new = prs(q)
    assert old["closed"] and "generation 2 replaced it" in old["close_comment"] and not new.get("closed")
    rec = ctl.task(K)
    assert "prs_to_close" not in rec and rec["pr"] == second and not rec.get("pr_closed")


def test_a_superseded_task_closes_its_pr(ctl, monkeypatch):
    from workcard import accept
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:accepted"])
    verify_task(ctl, K, 1, "r1", sha="f" * 40)
    url = q.open_pr("acme/game", state.branch(K, 1), "main", "t", "b")
    ctl.mark_published(K, 1, url)
    ctl.accept(K, "f" * 40, "lead")
    fix = "acme/game#2"
    assert ctl.claim(fix, "r2", "claude", corrects=K) == 1
    ctl.submit(fix, "r2", 1, None, "verified", {"verified": {"sha": "e" * 40, "branch": state.branch(fix, 1)},
                                                "corrects": K})
    ctl.accept(fix, "e" * 40, "lead")
    assert ctl.task(K)["state"] == "superseded"
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert prs(q)[0]["closed"] and "superseded by acme/game#2" in prs(q)[0]["close_comment"]


def test_a_pr_that_cannot_be_closed_is_retried_next_pass(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    submit_verified(ctl)
    ctl.mark_published(K, 1, q.open_pr("acme/game", state.branch(K, 1), "main", "t", "b"))
    ctl.set_task_state(K, "cancelled")
    real = q.close_pr

    def offline(*a):
        raise RuntimeError("gh: connection reset")
    q.close_pr = offline
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert not ctl.task(K).get("pr_closed")
    q.close_pr = real
    w.reconcile_states("acme/game", q.list("acme/game"))
    assert ctl.task(K)["pr_closed"] is True and prs(q)[0]["closed"]


# -- GitHub backend -------------------------------------------------------------------------------------
def gh_runner(calls, stdout="[]", rc=0, stderr=""):
    def runner(cmd, input=None, check=False, timeout=None):
        calls.append(cmd[1:])
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
    return runner


def test_listing_is_not_capped_at_500_and_warns_at_the_limit(monkeypatch, capsys):
    # 2026-11-27 (issue #100): `list` reads REST now; the GraphQL listing is only the fallback when REST fails with
    # nothing listed before, so the cap is checked on that fallback itself.
    calls = []
    monkeypatch.setattr("workcard.queue.run", gh_runner(calls))
    assert GitHubQueue()._list_graphql("o/r") == []
    assert calls[0][calls[0].index("--limit") + 1] == str(LIST_LIMIT) and LIST_LIMIT > 500
    assert "warning" not in capsys.readouterr().err
    monkeypatch.setattr("workcard.queue.LIST_LIMIT", 2)
    rows = json.dumps([{"number": n, "title": "t", "body": "", "labels": [], "state": "OPEN"} for n in (2, 1)])
    monkeypatch.setattr("workcard.queue.run", gh_runner(calls, rows))
    assert len(GitHubQueue()._list_graphql("o/r")) == 2
    assert "o/r has 2+ issues" in capsys.readouterr().err


def test_closing_an_already_closed_or_merged_pr_is_not_an_error(monkeypatch):
    calls = []
    monkeypatch.setattr("workcard.queue.run", gh_runner(calls))
    GitHubQueue().close_pr("o/r", "https://github.com/o/r/pull/7", "bye")
    assert calls[0][:3] == ["pr", "close", "https://github.com/o/r/pull/7"] and "--delete-branch" not in calls[0]
    for err in ("Pull request #7 is already closed", "Pull request #7 can't be closed because it was already merged"):
        monkeypatch.setattr("workcard.queue.run", gh_runner(calls, "", 1, err))
        GitHubQueue().close_pr("o/r", "https://github.com/o/r/pull/7", "bye")


def test_merging_a_draft_pr_marks_it_ready_first(monkeypatch):
    calls = []
    monkeypatch.setattr("workcard.queue.run", gh_runner(calls))
    GitHubQueue().merge_pr("o/r", "fm/o/r/1/g1", "a" * 40)
    assert calls[0][:2] == ["pr", "ready"] and calls[1][:2] == ["pr", "merge"] and "--match-head-commit" in calls[1]
    calls.clear()

    def runner(cmd, input=None, check=False, timeout=None):
        calls.append(cmd[1:])
        err = 'Pull request #7 is already "ready for review"' if cmd[1:3] == ["pr", "ready"] else ""
        return subprocess.CompletedProcess(cmd, 1 if err else 0, "", err)
    monkeypatch.setattr("workcard.queue.run", runner)
    GitHubQueue().merge_pr("o/r", "fm/o/r/1/g1", "a" * 40)
    assert calls[-1][:2] == ["pr", "merge"]


# -- issues closed on GitHub end their tasks ------------------------------------------------------------
def test_a_closed_issue_whose_pr_was_merged_on_github_is_marked_merged(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "Boss loot", "x", ["fm:verified"])
    submit_verified(ctl)
    branch = state.branch(K, 1)
    q.open_pr("acme/game", branch, "main", "t", "b")
    q.merge_pr("acme/game", branch, "c" * 40)                     # merged on GitHub at the verified head
    issue = q.get("acme/game", 1)
    issue.closed = True
    q._save(issue)
    w.reconcile_states("acme/game", q.list("acme/game"))
    rec = ctl.task(K)
    assert rec["state"] == "merged" and rec["merged"]["via"] == "github" and rec["merged"]["accepted"] is False
    assert q.get("acme/game", 1).state == "merged"


def test_closed_issues_that_never_landed_are_cancelled(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "verified but dropped", "x", ["fm:verified"])
    submit_verified(ctl)
    q.create("acme/game", "blocked and dropped", "x", ["fm:blocked"])
    assert ctl.claim("acme/game#2", "r2", "claude") == 1
    ctl.submit("acme/game#2", "r2", 1, None, "blocked", {"blocked_reason": "checks failed"})
    for n in (1, 2):
        i = q.get("acme/game", n)
        i.closed = True
        q._save(i)
    w.reconcile_states("acme/game", q.list("acme/game"))
    for k in (K, "acme/game#2"):
        rec = ctl.task(k)
        assert rec["state"] == "cancelled" and rec["cancelled"]["reason"] == "issue closed on GitHub"
    assert q.get("acme/game", 1).state == "cancelled" and q.get("acme/game", 2).state == "cancelled"
    open_one = ctl.task(K)
    w.reconcile_states("acme/game", q.list("acme/game"))           # nothing more happens on the next pass
    assert ctl.task(K)["state"] == open_one["state"]


def test_an_accepted_task_closed_on_github_without_merging_leaves_the_queue(ctl):
    w, q = worker_for(ctl)
    q.create("acme/game", "Mail on Storm-glass", "x", ["fm:accepted"])
    submit_verified(ctl)
    ctl.accept(K, "c" * 40, "lead")
    issue = q.get("acme/game", 1)
    issue.closed = True
    q._save(issue)
    w.reconcile_states("acme/game", q.list("acme/game"))
    rec = ctl.task(K)
    assert rec["state"] == "superseded" and rec["superseded"]["reason"] == "issue closed on GitHub"
    assert q.get("acme/game", 1).state == "superseded"


def test_integration_cards_may_finish_a_merge():
    from workcard.adapters.claude import ClaudeAdapter
    assert "Bash(git merge:*)" in ClaudeAdapter.allowed_tools({"acceptance": [], "integrates": [174]})
    assert "Bash(git merge:*)" not in ClaudeAdapter.allowed_tools({"acceptance": []})

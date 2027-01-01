""""Request changes" on a card's pull request becomes a correction, approved by the reviewer who asked (reconcile.py)."""
import pytest

from workcard import approval, queue as queue_mod
from workcard.queue import GitHubQueue
from workcard.taskspec import parse_card
from tests.test_board_stalls import corrections
from tests.test_gap_fixes import K, SHA, add, approved_as_it_ran, set_rec, world  # noqa: F401  (fixture)

OLD = "0" * 40


def ask(login="me", commit=SHA, rid=11, body="the door never opens", pr=9):
    return {"id": rid, "login": login, "commit": commit, "body": body, "pr": pr}


@pytest.fixture
def pr(world, monkeypatch):
    """A verified card whose pull request has the change requests in `asks` and the line comments in `lines`."""
    cfg, q, ctl, w = world
    cfg.reviewers = ["me"]
    add(q, state_="verified")
    approved_as_it_ran(ctl)
    set_rec(ctl, K, state="verified", generation=1, verified={"sha": SHA, "branch": "b", "run_id": "r"}, reviews=[])

    class PR:
        asks, lines, read, said, log = [], [], [], [], []

        def tick(self):
            w.reconcile_states("acme/app", q.list("acme/app"))
            return corrections(q)
    p = PR()
    p.cfg, p.q, p.ctl, p.w = cfg, q, ctl, w
    monkeypatch.setattr(q, "pr_change_requests", lambda repo, head: p.asks, raising=False)
    monkeypatch.setattr(q, "pr_review_comments", lambda repo, n, rid: p.read.append(rid) or p.lines, raising=False)
    monkeypatch.setattr(w, "_comment", lambda repo, n, body: p.said.append((n, body)))
    monkeypatch.setattr(w, "log", p.log.append)
    return p


def test_it_files_one_correction_approved_by_the_reviewer(pr):
    pr.asks, pr.lines = [ask()], [{"path": "src/door.py", "line": 12, "body": "hinge is on the wrong side"}]
    (fix,) = pr.tick()
    card = parse_card(fix.body)
    assert card.fixes == 1 and fix.state == "ready" and approval.is_approved(pr.ctl, fix)
    assert "the door never opens" in fix.body and "`src/door.py:12`: hinge is on the wrong side" in fix.body
    (r,) = pr.ctl.task(K)["reviews"]
    assert r["by"] == "me" and r["verdict"] == "defect" and r["github_review"] == 11 and r["correction"] == fix.key
    assert any(n == 9 and fix.key in body for n, body in pr.said)                # answered where they asked
    assert len(pr.tick()) == 1 and len(pr.said) == 1 and pr.read == [11]         # taken once


def test_only_a_listed_reviewer_on_the_verified_commit(pr):
    pr.asks = [ask(login="stranger"), ask(commit=OLD, rid=12)]
    assert pr.tick() == [] and not pr.ctl.task(K)["reviews"]
    assert pr.read == [] and not any("stranger" in x for x in pr.log)            # nothing of a stranger's is read
    assert sum("not on the verified" in x for x in pr.log) == 1


def test_a_request_without_words_is_not_taken(pr):
    pr.asks = [ask(body="")]
    assert pr.tick() == [] and any("without saying which" in x for x in pr.log)


def test_two_reviewers_land_in_one_correction(pr):
    pr.cfg.reviewers = ["me", "ana"]
    pr.asks = [ask(), ask(login="ana", rid=12, body="and the handle is missing")]
    (fix,) = pr.tick()
    assert "the door never opens" in fix.body and "the handle is missing" in fix.body
    assert approval.is_approved(pr.ctl, pr.q.get("acme/app", fix.number))


def test_it_stands_against_an_approval_of_the_same_commit(pr, monkeypatch):
    monkeypatch.setattr(pr.q, "pr_approvals", lambda *a: [{"login": "me", "commit": SHA}], raising=False)
    pr.asks = [ask()]
    pr.tick()
    assert pr.ctl.task(K)["state"] == "verified"


def test_a_failed_read_does_not_stop_the_pass(pr, monkeypatch):
    def boom(*a):
        raise RuntimeError("502")
    monkeypatch.setattr(pr.q, "pr_review_comments", boom, raising=False)
    pr.asks = [ask()]
    assert pr.tick() == [] and any("502" in x for x in pr.log)


def test_the_same_review_is_recorded_once_by_two_machines(pr):
    for want in (True, False):
        assert pr.ctl.add_review(K, SHA, "me", "github-me", "defect", "x", extra={"github_review": 11})[0] is want


# -- what GitHub says -----------------------------------------------------------------------------------------------------
def reviews(monkeypatch, *rows):
    q, calls = GitHubQueue(), []

    def get(path, poll=False):
        calls.append(path)
        return [{"number": 9, "state": "open", "head": {"ref": "b", "sha": SHA}}] if "/pulls?" in path else list(rows)
    monkeypatch.setattr(q, "_get_json", get)
    return q, calls


def row(rid, state, body="", login="me"):
    return {"id": rid, "state": state, "body": body, "commit_id": SHA, "user": {"login": login}}


@pytest.mark.parametrize("state,body,want", [
    ("CHANGES_REQUESTED", "fix it", "fix it"), ("COMMENTED", "/changes fix it", "fix it"), ("COMMENTED", "/changes:\nfix it", "fix it"),
    ("COMMENTED", "/changes", ""), ("COMMENTED", "nice /changes", None), ("COMMENTED", "/changeset is odd", None),
    ("COMMENTED", "", None), ("DISMISSED", "fix it", None)])
def test_which_reviews_ask_for_changes(monkeypatch, state, body, want):
    q, _ = reviews(monkeypatch, row(1, state, body))
    got = q.pr_change_requests("acme/app", "b")
    assert [x["body"] for x in got] == ([] if want is None else [want])


def test_a_later_approval_takes_the_request_back_and_one_read_serves_both(monkeypatch):
    q, calls = reviews(monkeypatch, row(1, "CHANGES_REQUESTED", "a"), row(2, "CHANGES_REQUESTED", "b", "ana"), row(3, "APPROVED"))
    assert [x["login"] for x in q.pr_change_requests("acme/app", "b")] == ["ana"]
    assert [x["login"] for x in q.pr_approvals("acme/app", "b")] == ["me"] and len(calls) == 2
    q.pr_approvals("acme/app", "b")
    assert len(calls) == 4                                                       # only the read just made is reused


def test_an_unreadable_pr_asks_for_nothing(monkeypatch):
    q = GitHubQueue()

    def get(*a, **k):
        raise queue_mod.QueueError("502")
    monkeypatch.setattr(q, "_get_json", get)
    assert q.pr_change_requests("acme/app", "b") == [] and q.pr_approvals("acme/app", "b") == []


@pytest.mark.parametrize("may_not,filed", [("accept", 0), ("release", 1)])
def test_people_rules_hold(pr, monkeypatch, may_not, filed):
    from workcard import people
    stops = {"accept": people.ACCEPT, "release": people.RELEASE}[may_not]
    monkeypatch.setattr(people, "check_card", lambda cfg, c, q, action, key, **kw: "refused: not yours" if action == stops else None)
    monkeypatch.setattr(pr.w.control, "task", pr.ctl.task)
    from workcard import mandate
    monkeypatch.setattr(mandate, "auto_approver", lambda *a, **k: None)
    pr.asks = [ask()]
    found = pr.tick()
    assert len(found) == filed
    if filed:                                                                     # recorded and filed, approved by nobody
        assert found[0].state == "proposed" and any("work approve" in body for n, body in pr.said if n == 9)

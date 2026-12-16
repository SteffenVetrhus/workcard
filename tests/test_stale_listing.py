"""2026-12-02, issue 123: the cached board listing kept a card's pre-edit body after `gh issue edit`.

GitHub's incremental `issues?since=` listing returned the old body, `since` moved past the edit, and the cached row kept
it for over an hour. `work approve` (which reads each card fresh) pinned the new text and said "released to fm:ready:
nothing"; workers hashed the stale listed body and refused the card as "edited since approval", so two machines sat
idle. Now a worker rereads a card whose listed text fails its approval, a single-issue read writes itself back into the
cached listing, and `work approve` says when the listing was stale."""
import argparse
import json
import time
from types import SimpleNamespace

import pytest

from workcard import approval, cli
from workcard.queue import FileQueue, GitHubQueue
from tests.test_gap_fixes import add, world  # noqa: F401  (fixture)

REPO = "acme/app"


class StaleListing(FileQueue):
    """A queue whose listing keeps an older text of the numbers in `old` ({number: body}), as GitHubQueue's cached
    listing did; `get` reads the live issue."""
    old: dict = {}

    def list(self, repo, state=None):
        out = super().list(repo, state)
        for i in out:
            if i.number in self.old:
                i.body = self.old[i.number]
        return out


def edited_and_reapproved(q, ctl, **card):
    """A ready card approved, edited and approved again on its live text, while the listing keeps the first body."""
    n = add(q, "the card", **card)
    before = q.get(REPO, n)
    approval.record(ctl, [before], "owner")
    live = q.get(REPO, n)
    live.body = live.body.replace("build the quest log", "build the quest log, with tabs")
    FileQueue._save(q, live)
    approval.record(ctl, [q.get(REPO, n)], "owner")
    q.old = {n: before.body}
    return n


@pytest.fixture
def stale(world):
    cfg, _, ctl, w = world
    q = StaleListing(cfg.queue_path)
    w.queue = q
    return cfg, q, ctl, w


def why_not_started(w, issue):
    w._why_now = {}
    assert not w._try_start(issue, ({}, {}))
    return w._why_now[issue.key]


def test_worker_judges_the_live_text_when_the_listing_is_stale(stale):
    cfg, q, ctl, w = stale
    first = add(q, "the dependency")
    approval.record(ctl, [q.get(REPO, first)], "owner")
    n = edited_and_reapproved(q, ctl, depends_on=[first])
    listed = next(i for i in q.list(REPO) if i.number == n)
    assert not approval.is_approved(ctl, listed) and approval.is_approved(ctl, q.get(REPO, n))
    # past the approval check: it waits on its dependency, not on an approval it already has
    assert why_not_started(w, listed) == f"Waiting for #{first} to be accepted or merged."


def test_worker_still_refuses_when_the_live_text_is_not_approved(stale):
    cfg, q, ctl, w = stale
    n = edited_and_reapproved(q, ctl)
    live = q.get(REPO, n)
    live.body = live.body.replace("with tabs", "with tabs and a map")       # edited again, not approved
    FileQueue._save(q, live)
    listed = next(i for i in q.list(REPO) if i.number == n)
    assert why_not_started(w, listed) == "Not approved, or edited since approval (`work approve`)."


def test_approve_says_when_the_listing_was_stale(stale, monkeypatch, capsys):
    cfg, q, ctl, _ = stale
    n = edited_and_reapproved(q, ctl)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=f"{REPO}#{n}"))
    out = capsys.readouterr().out
    assert f"the board listing had an older text of #{n}; refreshed it from GitHub" in out


# -- GitHubQueue: a single-issue read heals the cached listing row --------------------------------------------------
def rest_issue(n, body, updated_at, labels=("fm:ready",)):
    return {"number": n, "title": "the card", "body": body, "state": "open", "milestone": None,
            "labels": [{"name": l} for l in labels], "updated_at": updated_at}


def cached_queue(tmp_path, rows):
    q = GitHubQueue(cache_dir=tmp_path, fresh_s=3600)
    q._save(q._cache_name(REPO), {"etag": "e", "since": "2026-12-02T10:00:00Z", "full_at": time.time(),
                                  "checked_at": time.time(), "rows": {str(r["number"]): {**r, "state": "OPEN"} for r in rows}})
    return q


def test_get_writes_the_live_body_back_into_the_cached_listing(tmp_path, monkeypatch):
    q = cached_queue(tmp_path, [rest_issue(7, "old body", "2026-12-02T10:00:00Z")])
    live = rest_issue(7, "new body", "2026-12-02T10:00:00Z", labels=("fm:ready", "p1"))
    monkeypatch.setattr(q, "_get_json", lambda path, poll=False: live)
    assert q.get(REPO, 7).body == "new body"
    (listed,) = q.list(REPO)                                  # fresh_s: from the cache, no GitHub call
    assert listed.body == "new body" and "p1" in listed.labels
    assert approval.digest(listed) == approval.digest(q.get(REPO, 7))


def test_get_keeps_a_row_the_listing_wrote_later(tmp_path, monkeypatch):
    q = cached_queue(tmp_path, [rest_issue(7, "newer body", "2026-12-02T11:00:00Z")])
    monkeypatch.setattr(q, "_get_json", lambda path, poll=False: rest_issue(7, "older read", "2026-12-02T10:00:00Z"))
    q.get(REPO, 7)
    (listed,) = q.list(REPO)
    assert listed.body == "newer body"


# -- the read-modify-write race: a writer that loaded the cache earlier must not put older rows back ------------------
# After the 13 issues were commented on, the listing returned the new body and `since` advanced, yet six rows still held
# the old body: another process on the machine saved the cache dict it had loaded before, over the newer file.
def row(n, body, updated_at):
    return {**rest_issue(n, body, updated_at), "state": "OPEN"}


def write_cache(q, rows, since):
    q._save(q._cache_name(REPO), {"etag": f"e-{since}", "since": since, "full_at": time.time(), "checked_at": time.time(),
                                  "rows": {str(r["number"]): r for r in rows}})


def test_a_writer_that_loaded_earlier_does_not_put_an_older_row_back(tmp_path, monkeypatch):
    q = GitHubQueue(cache_dir=tmp_path)
    write_cache(q, [row(7, "old body", "2026-12-02T10:00:00Z"), row(8, "card 8", "2026-12-02T09:00:00Z")],
                "2026-12-02T10:00:00Z")
    loaded_earlier = q._load(q._cache_name(REPO))                  # the long-running worker's copy
    other = GitHubQueue(cache_dir=tmp_path)                        # `work status` lists meanwhile: the new body
    write_cache(other, [row(7, "new body", "2026-12-02T17:23:53Z"), row(8, "card 8", "2026-12-02T09:00:00Z")],
                "2026-12-02T17:23:53Z")
    calls = iter([loaded_earlier])
    real_load = q._load
    monkeypatch.setattr(q, "_load", lambda name: next(calls, None) or real_load(name))
    monkeypatch.setattr(q, "_slow_s", lambda: 0.0)
    monkeypatch.setattr(q, "_probe", lambda repo, etag: (False, etag))   # nothing changed: it saves its copy back
    assert {i.number: i.body for i in q.list(REPO)}[7] == "new body"
    disk = real_load(q._cache_name(REPO))
    assert disk["rows"]["7"]["body"] == "new body" and disk["since"] == "2026-12-02T17:23:53Z"


def test_a_listing_with_the_same_updated_at_does_not_undo_a_single_issue_read(tmp_path, monkeypatch):
    q = GitHubQueue(cache_dir=tmp_path)
    write_cache(q, [row(7, "old body", "2026-12-02T10:00:00Z")], "2026-12-02T10:00:00Z")
    monkeypatch.setattr(q, "_get_json", lambda path, poll=False: rest_issue(7, "new body", "2026-12-02T10:00:00Z"))
    q.get(REPO, 7)                                                  # heals the row
    lagging = json.dumps(rest_issue(7, "old body", "2026-12-02T10:00:00Z"))   # the list endpoint lags the edit
    monkeypatch.setattr(q, "_slow_s", lambda: 0.0)
    monkeypatch.setattr(q, "_probe", lambda repo, etag: (True, "e2"))
    monkeypatch.setattr(q, "_gh", lambda *a, **k: lagging + "\n")
    (listed,) = q.list(REPO)
    assert listed.body == "new body"
    monkeypatch.setattr(q, "_gh", lambda *a, **k: json.dumps(rest_issue(7, "edited again", "2026-12-02T11:00:00Z")))
    (listed,) = q.list(REPO)                                        # a later edit still replaces it
    assert listed.body == "edited again"


# -- a listing older than the probe must not leave the probe's etag behind --------------------------------------------
# DESKTOP and LAPTOP kept pre-edit bodies and lacked three new cards an hour after WIN listed them: the probe saw the
# change and its etag was kept, the listing that followed came back without it, and every later probe answered 304.
class LaggingGitHub:
    """The probe (newest issue, conditional on its etag) and the `since` listing, which returns `listed` until caught up."""

    def __init__(self, newest, listed):
        self.newest, self.listed, self.probes = newest, listed, []

    def run_gh(self, args, ok=None, what=""):
        sent = next((a.split(": ", 1)[1] for a in args if a.startswith("If-None-Match: ")), None)
        self.probes.append(sent)
        etag = f'"{self.newest["updated_at"]}"'
        if sent == etag:
            return SimpleNamespace(returncode=1, stdout="HTTP/2.0 304 Not Modified\r\n\r\n", stderr="")
        return SimpleNamespace(returncode=0, stdout=f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\n\r\n" + json.dumps([self.newest]),
                               stderr="")

    def gh(self, *args, **kw):
        return "\n".join(json.dumps(d) for d in self.listed) + "\n"


def test_a_listing_older_than_the_probe_is_probed_again_until_it_catches_up(tmp_path, monkeypatch):
    q = GitHubQueue(cache_dir=tmp_path)
    write_cache(q, [row(7, "old body", "2026-12-02T10:00:00Z")], "2026-12-02T10:00:00Z")
    new_card = rest_issue(3755, "filed at 17:20", "2026-12-02T17:20:00Z")
    fake = LaggingGitHub(newest=new_card, listed=[rest_issue(7, "old body", "2026-12-02T10:00:00Z")])
    monkeypatch.setattr(q, "_run_gh", fake.run_gh)
    monkeypatch.setattr(q, "_gh", fake.gh)
    monkeypatch.setattr(q, "_slow_s", lambda: 0.0)
    assert [i.number for i in q.list(REPO)] == [7]                    # the list endpoint lags the new card
    fake.listed = [new_card, rest_issue(7, "old body", "2026-12-02T10:00:00Z")]
    assert 3755 in {i.number for i in q.list(REPO)}                   # probed afresh, listed again: it is there
    assert fake.probes[-1] is None


def test_a_single_read_adds_an_issue_the_listing_lacks(tmp_path, monkeypatch):
    q = cached_queue(tmp_path, [rest_issue(7, "card 7", "2026-12-02T10:00:00Z")])
    monkeypatch.setattr(q, "_get_json", lambda path, poll=False: rest_issue(3755, "new card", "2026-12-02T17:20:00Z"))
    q.get(REPO, 3755)
    assert {i.number for i in q.list(REPO)} == {7, 3755}


def test_worker_reads_approved_cards_the_listing_lacks(stale):
    cfg, q, ctl, w = stale
    listed_card = add(q, "listed")
    late = add(q, "filed a moment ago")
    approval.record(ctl, [q.get(REPO, listed_card), q.get(REPO, late)], "owner")
    listing = [i for i in q.list(REPO) if i.number != late]
    assert [i.number for i in w._unlisted_approved(REPO, listing)] == [late]
    assert w._unlisted_approved(REPO, q.list(REPO)) == []

"""2026-11-28: `work approve` run straight after filing an issue ended in `KeyError` (planner.approve looked the card up
in the listing, and the GitHub queue's listing is cached, so an issue filed seconds ago is not in it yet); a second call
10-40 s later worked. The commands that look their target up in a listing now read it directly when the listing lacks
it, and an issue that does not exist ends in one line naming the card."""
import argparse

import pytest

from workcard import approval, cli, mandate, planner
from workcard.queue import FileQueue
from workcard.taskspec import CardError, Requires
from tests.test_gap_fixes import K, add, edit_body, world  # noqa: F401  (fixture)


class LaggingQueue(FileQueue):
    """A queue whose listing lags behind `get`, as GitHubQueue's cached listing does: the numbers in `late` exist
    (get reads them) and are not listed yet."""
    late: set = set()

    def list(self, repo, state=None):
        return [i for i in super().list(repo, state) if i.number not in self.late]


@pytest.fixture
def lagging(world):
    cfg, q, ctl, _ = world
    return cfg, LaggingQueue(cfg.queue_path), ctl


def test_approve_releases_a_card_that_is_not_in_the_listing_yet(lagging, monkeypatch, capsys):
    cfg, q, ctl = lagging
    add(q, "an older card")
    n = add(q, "filed a second ago", state_="proposed")
    q.late = {n}
    assert n not in {i.number for i in q.list("acme/app")} and q.get("acme/app", n).state == "proposed"
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=f"acme/app#{n}"))
    assert f"released to fm:ready: #{n}" in capsys.readouterr().out
    assert q.get("acme/app", n).state == "ready" and approval.is_approved(ctl, q.get("acme/app", n))


def test_approve_of_an_issue_that_does_not_exist_ends_in_one_line_naming_it(lagging, monkeypatch):
    cfg, q, ctl = lagging
    add(q)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.cmd_approve(argparse.Namespace(target="acme/app#999"))
    assert str(e.value) == "no issue acme/app#999"
    with pytest.raises(CardError, match="no issue acme/app#999"):          # what the MCP tool turns into its error
        planner.approve(q, "acme/app", 999, ctl, "owner")


def test_approve_repins_an_edited_card_that_is_not_in_the_listing(lagging):
    cfg, q, ctl = lagging
    n = add(q)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    edit_body(q, n)
    q.late = {n}
    assert planner.repin_edited(q, "acme/app", n, ctl, "owner") == [n]
    assert approval.is_approved(ctl, q.get("acme/app", n))


def test_approve_warns_about_the_vendor_of_a_card_that_is_not_in_the_listing(lagging):
    cfg, q, ctl = lagging
    add(q, "under the mandate", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["claude", "codex"])
    n = add(q, "new vendor", milestone="Select", requires=Requires(agent="antigravity"))
    q.late = {n}
    (line,) = cli._vendor_warnings(cfg, q, ctl, "acme/app", n)
    assert line.startswith(f"WARNING: #{n} will not start:") and "antigravity" in line


def test_tree_shows_an_issue_that_is_not_in_the_listing_yet(lagging, monkeypatch, capsys):
    cfg, q, ctl = lagging
    add(q, "an older card")
    n = add(q, "filed a second ago", state_="proposed")
    q.late = {n}
    assert planner.tree_lines(q, "acme/app", n) == [f"#{n} [S] fm:proposed filed a second ago"]   # the MCP tool's tree
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_tree(argparse.Namespace(target=f"acme/app#{n}"))
    assert "filed a second ago" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.cmd_tree(argparse.Namespace(target="acme/app#999"))
    assert str(e.value) == "no issue acme/app#999"
    with pytest.raises(CardError, match="no issue acme/app#999"):
        planner.tree_lines(q, "acme/app", 999)


# -- a parent that is listed while the children filed seconds ago are not ----------------------------------------------
# GitHub's own listing can lag behind issue creation; the commands here already read a listing fetched for them
# (cli._ctx makes the queue with fresh_s=0), so the client has nothing more to bypass. `work approve` says what it sees.
def parent_with_late_children(lagging):
    cfg, q, ctl = lagging
    parent = add(q, "the epic", state_="proposed", size="L")
    kids = [add(q, f"child {k}", state_="proposed", parent=parent) for k in (1, 2)]
    q.late = set(kids)
    return cfg, q, ctl, parent, kids


def test_approve_of_a_parent_whose_children_are_not_listed_says_so_and_a_second_run_releases_them(lagging, monkeypatch, capsys):
    cfg, q, ctl, parent, kids = parent_with_late_children(lagging)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=f"acme/app#{parent}"))
    out = capsys.readouterr().out
    assert f"no children listed yet for #{parent}; if you filed them a moment ago, run this again" in out
    assert all(q.get("acme/app", k).state == "proposed" for k in kids)
    q.late = set()                                                           # the listing caught up
    cli.cmd_approve(argparse.Namespace(target=f"acme/app#{parent}"))
    out = capsys.readouterr().out
    assert "no children listed yet" not in out and all(q.get("acme/app", k).state == "ready" for k in kids)


def test_approve_of_a_small_card_does_not_say_no_children_listed(lagging):
    cfg, q, ctl = lagging
    n = add(q, "a leaf", state_="proposed")
    left: list = []
    assert planner.approve(q, "acme/app", n, ctl, "owner", skipped=left)[0] == [n] and not left

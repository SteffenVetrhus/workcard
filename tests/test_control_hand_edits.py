"""2026-11-09: a team.toml commit made by hand in a worker's control clone vanished when the worker's next transaction
reset the clone to origin (its push had been rejected because a heartbeat moved origin first). Hand edits are kept now,
and `work team edit` merges with a change pushed while the editor was open instead of writing over it."""
import pytest

from workcard import cli
from workcard.control import ControlRepo
from workcard.util import run

pytestmark = pytest.mark.slow


def _git(c, *args):
    return run(["git", *args], cwd=c.root).stdout


def _team(c, text):
    c.transact(lambda root: (root / "team.toml").write_text(text, encoding="utf-8"), "seed team.toml")


def _hand_commit(c, text, subject="team: route claude cards to codex"):
    (c.root / "team.toml").write_text(text, encoding="utf-8")
    _git(c, "add", "-A")
    _git(c, "commit", "-q", "-m", subject)


def test_hand_commit_survives_a_reset_after_origin_moved(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    _team(a, 'prefer = ["claude"]\n')
    a.refresh()
    _hand_commit(a, 'prefer = ["codex", "claude"]\n')
    b.transact(lambda root: (root / "workers.txt").write_text("b\n", encoding="utf-8"), "heartbeat")   # origin moves
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")      # resets the clone
    assert a.file_on_origin("team.toml") == 'prefer = ["codex", "claude"]\n'
    assert a.file_on_origin("workers.txt") == "b\n"
    assert a.unreplayed_edits() == []


def test_uncommitted_hand_edit_survives(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    (a.root / "team.toml").write_text("x = 2\n", encoding="utf-8")                                   # not committed
    b.transact(lambda root: (root / "other.txt").write_text("b\n", encoding="utf-8"), "heartbeat")
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")
    assert a.file_on_origin("team.toml") == "x = 2\n"


def test_conflicting_hand_commit_is_kept_aside_and_reported(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    _hand_commit(a, "x = 2\n", subject="hand: x two")
    b.transact(lambda root: (root / "team.toml").write_text("x = 3\n", encoding="utf-8"), "edit team.toml")
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")
    assert a.file_on_origin("team.toml") == "x = 3\n"
    lost = a.unreplayed_edits()
    assert [x["subject"] for x in lost] == ["hand: x two"]
    refs = _git(a, "for-each-ref", "--format=%(refname)", "refs/foreman/rescued")
    assert refs.strip(), "the hand commit must stay reachable"
    assert "x = 2" in _git(a, "show", f"{lost[0]['sha']}:team.toml")


def test_transaction_commits_that_failed_to_push_are_not_replayed(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    a.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    (a.root / "team.toml").write_text("x = 9\n", encoding="utf-8")
    _git(a, "add", "-A")
    _git(a, "commit", "-q", "-m", "[lapA] a transaction whose push was rejected")
    (a.root / ".git" / "fm-dirty").touch()
    a.refresh()
    assert a.file_on_origin("team.toml") == "x = 1\n"
    assert (a.root / "team.toml").read_text(encoding="utf-8") == "x = 1\n"


def test_team_edit_merges_a_change_pushed_while_editing(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    base = 'prefer = ["claude"]\n\n[defaults]\nslots = 2\n'
    _team(a, base)
    b.refresh()
    b.transact(lambda root: (root / "team.toml").write_text(base.replace("slots = 2", "slots = 3"), encoding="utf-8"),
               "edit team.toml")
    ours = base.replace('["claude"]', '["codex", "claude"]')
    saved = cli.save_team_file(a, base, ours, "edit team.toml")
    assert saved == 'prefer = ["codex", "claude"]\n\n[defaults]\nslots = 3\n'
    assert a.file_on_origin("team.toml").replace("\r", "") == saved


def test_team_edit_refuses_a_real_conflict(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    _team(a, "x = 1\n")
    b.refresh()
    b.transact(lambda root: (root / "team.toml").write_text("x = 3\n", encoding="utf-8"), "edit team.toml")
    with pytest.raises(SystemExit, match="changed the same lines"):
        cli.save_team_file(a, "x = 1\n", "x = 2\n", "edit team.toml")
    assert a.file_on_origin("team.toml") == "x = 3\n"


def test_untracked_droppings_are_not_pushed(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    (a.root / "team.toml.swp").write_text("editor swap\n", encoding="utf-8")
    b.transact(lambda root: (root / "other.txt").write_text("b\n", encoding="utf-8"), "heartbeat")
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")
    assert a.file_on_origin("team.toml.swp") is None


def test_half_finished_team_toml_is_kept_aside_not_pushed(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    b = ControlRepo(env["make_cfg"]("lapB"))
    a.ensure(); b.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    (a.root / "team.toml").write_text("x = [1,\n", encoding="utf-8")                                 # mid-save
    b.transact(lambda root: (root / "other.txt").write_text("b\n", encoding="utf-8"), "heartbeat")
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")
    assert a.file_on_origin("team.toml").replace("\r", "") == "x = 1\n"
    lost = a.unreplayed_edits()
    assert len(lost) == 1 and "would not parse" in lost[0]["why"]


# -- 2026-12-13: the same with origin unmoved --------------------------------------------------------------------------
def test_with_origin_unmoved_a_transaction_does_not_push_what_lies_in_the_clone(env):
    """With nothing new on origin the clone was left as it was, and the transaction's `git add -A` pushed every file
    in it under its own message: a half-saved team.toml and a file dropped into approved/ reached origin in a commit
    named "heartbeat"."""
    a = ControlRepo(env["make_cfg"]("lapA"))
    a.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    (a.root / "team.toml").write_text("x = [1,\n", encoding="utf-8")                                 # mid-save
    (a.root / "approved").mkdir(exist_ok=True)
    (a.root / "approved" / "stray.json").write_text('{"digest": "x"}', encoding="utf-8")
    (a.root / "notes.swp").write_text("editor swap\n", encoding="utf-8")
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")
    assert a.file_on_origin("beat.txt").replace("\r", "") == "a\n"
    assert a.file_on_origin("team.toml").replace("\r", "") == "x = 1\n"
    assert a.file_on_origin("approved/stray.json") is None and a.file_on_origin("notes.swp") is None
    assert not (a.root / "approved" / "stray.json").exists()
    lost = a.unreplayed_edits()
    assert len(lost) == 1 and "would not parse" in lost[0]["why"]
    subject = _git(a, "log", "-1", "--format=%s", "origin/main").strip()
    assert subject == "[lapA] heartbeat" and _git(a, "show", "--stat", "--format=", "origin/main").split() [0] == "beat.txt"


def test_with_origin_unmoved_a_good_hand_edit_is_a_commit_of_its_own(env):
    a = ControlRepo(env["make_cfg"]("lapA"))
    a.ensure()
    _team(a, "x = 1\n")
    a.refresh()
    (a.root / "team.toml").write_text("x = 2\n", encoding="utf-8")                                   # saved, not committed
    a.transact(lambda root: (root / "beat.txt").write_text("a\n", encoding="utf-8"), "heartbeat")
    assert a.file_on_origin("team.toml").replace("\r", "") == "x = 2\n"
    subjects = _git(a, "log", "-2", "--format=%s", "origin/main").splitlines()
    assert subjects == ["[lapA] heartbeat", "hand edit kept by Workcard (uncommitted in the control clone)"]

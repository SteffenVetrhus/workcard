"""File names with letters such as å (2027-01-01). Git prints "art/bl\\303\\245.cs", quotes included, unless it is asked for
names ended by NUL. Each place that read the printed form compared it with real paths and found no match."""
import unicodedata
from types import SimpleNamespace as NS

import pytest

from workcard import mergeq, risk, verify
from workcard.util import run
from workcard.worker import Worker, churn_paths
from tests.conftest import git

IDS = ("-c", "user.name=t", "-c", "user.email=t@t")


def raw(cwd, *args, check=True, **kw):
    return run(["git", *args], cwd=cwd, check=check)


def commit(repo, msg="c"):
    git("add", "-A", cwd=repo)
    git(*IDS, "commit", "-q", "-m", msg, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "r"
    (d / "src").mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=d)
    for i in range(7):
        (d / "src" / f"blå {i}.cs").write_text(f"{i}\n", encoding="utf-8")
    (d / "innstillinger på.asset").write_text("x\n", encoding="utf-8")
    commit(d, "base")
    return d


def test_deleted_files_count_as_deleted(repo):
    base = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    for i in range(6):
        (repo / "src" / f"blå {i}.cs").unlink()
    (repo / "src" / "blå 6.cs").write_text("new\n", encoding="utf-8")
    (repo / "src" / "ny.cs").write_text("n\n")
    got = {c["path"]: c["status"] for c in risk.changes(raw, repo, base, commit(repo))}
    assert got == {**{f"src/blå {i}.cs": "D" for i in range(6)}, "src/blå 6.cs": "M", "src/ny.cs": "A"}
    measured = risk.assess(risk.changes(raw, repo, base, "HEAD"), ["pytest -q"], [])
    assert measured["tier"] == "high" and any("delet" in r for r in measured["reasons"])


def drop(repo, edited):
    w = Worker.__new__(Worker)
    w.cfg, w._git = NS(defaults={}), raw
    git("add", "-A", cwd=repo)
    led = NS(state=lambda: {"files_measured": True, "files": edited})
    return sorted(w._drop_churn(repo, git("rev-parse", "HEAD", cwd=repo).stdout.strip(), NS(scope=NS(paths=["src/**"])), led, []))


def test_a_stray_change_is_really_reverted_and_the_agents_own_stays(repo):
    (repo / "innstillinger på.asset").write_text("an editor rewrote it\n", encoding="utf-8")
    (repo / "løs.meta").write_text("m\n", encoding="utf-8")
    (repo / "src" / "blå 1.cs").write_text("in scope\n", encoding="utf-8")
    (repo / "mitt århus.txt").write_text("the agent wrote this\n", encoding="utf-8")
    assert drop(repo, ["mitt århus.txt"]) == ["innstillinger på.asset", "løs.meta"]
    assert (repo / "innstillinger på.asset").read_text(encoding="utf-8") == "x\n" and not (repo / "løs.meta").exists()
    assert (repo / "src" / "blå 1.cs").read_text(encoding="utf-8") == "in scope\n"
    assert (repo / "mitt århus.txt").exists()


@pytest.mark.parametrize("git_form,agent_form", [("NFC", "NFD"), ("NFD", "NFC")])
def test_the_two_ways_to_write_a_letter_are_one_file(git_form, agent_form):
    """Reverting deletes: an agent's file must not be taken for a stray one because a Mac spelt å with two characters."""
    path, said = unicodedata.normalize(git_form, "docs/blå.md"), unicodedata.normalize(agent_form, "docs/blå.md")
    assert path != said
    assert churn_paths([("A", path)], ["src/**"], [], [said]) == []
    assert churn_paths([("A", path)], ["src/**"], [], ["/work/tree/" + said]) == []
    assert churn_paths([("A", path)], ["src/**"], [], ["docs/other.md"]) == [("A", path)]          # as git has it


def test_a_merge_fix_gets_the_real_names_of_the_files_in_conflict(repo):
    git("checkout", "-q", "-b", "card", cwd=repo)
    (repo / "src" / "blå 1.cs").write_text("card\n", encoding="utf-8")
    commit(repo)
    git("checkout", "-q", "main", cwd=repo)
    (repo / "src" / "blå 1.cs").write_text("main\n", encoding="utf-8")
    commit(repo)
    assert raw(repo, *IDS, "merge", "-q", "card", check=False).returncode != 0
    mq = mergeq.MergeQueue.__new__(mergeq.MergeQueue)
    assert mq._conflicts(repo) == ["src/blå 1.cs"]


def test_a_checks_report_with_such_a_name_does_not_void_the_evidence(repo):
    sha = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    (repo / "prøver.xml").write_text("<x/>", encoding="utf-8")
    assert verify.worktree_state(raw, repo, sha, ignore=["prøver.xml"]) == (True, "")
    assert not verify.worktree_state(raw, repo, sha)[0]

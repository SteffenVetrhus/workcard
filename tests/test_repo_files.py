"""A repo's own files for Workcard live in `.workcard/`, apart from a run's folder (issue 6).

`.foreman/` in a code repo meant two things: the folder every run works in, which a worker's clone ignores, and the
place of the repo's recipes and director rules. A card could not add a recipe (git ignored the new file), an edit to
a tracked file there escaped every scope warning, and an agent was told that the folder's presence means "inside a
run". The repo's files are now read from `.workcard/`, with `.foreman/` as the fallback, and only what a run itself
puts into its folder is exempt from the scope rules."""
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from workcard import approval, doctor, names, recipes, taskspec
from workcard.config import Config, RepoCfg
from workcard.ledger import Ledger
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from workcard.worker.runs import churn_paths
from tests.conftest import bare_repo, git
from tests.test_fetched_base import RECIPE, commit, fetch
from tests.test_safety import offline_worker

PY = sys.executable.replace("\\", "/")
TEMPLATES = Path(recipes.__file__).parent / "templates"


def repo(path: Path, files: dict) -> Path:
    """A git checkout at `path` with `files` committed."""
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=path)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", "-f", cwd=path)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed", cwd=path)
    return path


# -- recipes ---------------------------------------------------------------------------------------------------------
def test_a_checkouts_recipes_are_read_from_dot_workcard(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1")
    root = repo(tmp_path / "game", {".workcard/recipes/gate.yml": RECIPE.format(title="Gate")})
    found = recipes.find(cfg, cwd=root)
    assert found["gate"].source == "game checkout" and found["gate"].body["card"]["title"] == "Gate {name}"


def test_the_old_folder_is_read_while_the_new_one_has_no_recipes(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1")
    root = repo(tmp_path / "game", {".foreman/recipes/gate.yml": RECIPE.format(title="Old gate")})
    assert recipes.find(cfg, cwd=root)["gate"].body["card"]["title"] == "Old gate {name}"
    (root / ".workcard").mkdir()                                  # the folder alone (a director.md, say) changes nothing
    assert "gate" in recipes.find(cfg, cwd=root)
    (root / ".workcard" / "recipes").mkdir()
    (root / ".workcard" / "recipes" / "harbour.yml").write_text(RECIPE.format(title="Harbour"), encoding="utf-8")
    found = recipes.find(cfg, cwd=root)                           # moved: the old folder is no longer read
    assert "harbour" in found and "gate" not in found


@pytest.fixture
def cloned(tmp_path):
    origin = bare_repo(tmp_path / "origin.git", {"README.md": "x"})
    work = tmp_path / "origin.git-seed"
    cfg = Config(home=tmp_path / "home", host="lap1", repos=[RepoCfg("acme/app", url=origin)])
    clone = cfg.home / "repos" / "acme__app"
    clone.parent.mkdir(parents=True)
    git("clone", "-q", origin, str(clone))
    taskspec._TREES.clear()
    return cfg, clone, work


def test_the_workers_clone_reads_the_new_folder_on_the_fetched_base_and_falls_back(cloned, tmp_path):
    cfg, clone, work = cloned
    commit(work, {".foreman/recipes/gate.yml": RECIPE.format(title="Old gate")}, "old place")
    fetch(clone)
    assert recipes.find(cfg, "acme/app", cwd=tmp_path)["gate"].body["card"]["title"] == "Old gate {name}"
    commit(work, {".workcard/recipes/gate.yml": RECIPE.format(title="Gate")}, "moved", remove=(".foreman/recipes/gate.yml",))
    fetch(clone)
    found = recipes.find(cfg, "acme/app", cwd=tmp_path)
    assert found["gate"].source == "acme/app clone" and found["gate"].body["card"]["title"] == "Gate {name}"


def test_doctor_names_a_repo_that_still_keeps_its_files_in_the_run_folder(cloned):
    cfg, clone, work = cloned
    assert doctor.repo_file_checks(cfg) == []
    commit(work, {".foreman/recipes/gate.yml": RECIPE.format(title="Gate"), ".foreman/director.md": "rules\n"}, "old place")
    fetch(clone)
    (check,) = doctor.repo_file_checks(cfg)
    assert check.status == doctor.WARN and ".foreman/recipes" in check.detail and ".foreman/director.md" in check.detail
    assert "git mv .foreman/recipes .workcard/recipes" in check.fix
    commit(work, {".workcard/recipes/gate.yml": RECIPE.format(title="Gate"), ".workcard/director.md": "rules\n"}, "moved",
           remove=(".foreman/recipes/gate.yml", ".foreman/director.md"))
    fetch(clone)
    assert doctor.repo_file_checks(cfg) == []


# -- the director's rules --------------------------------------------------------------------------------------------
def test_the_director_rules_are_read_from_the_new_file_first(tmp_path):
    from workcard.worker import DIRECTOR_RULES, OLD_DIRECTOR_RULES
    assert (DIRECTOR_RULES, OLD_DIRECTOR_RULES) == names.repo_paths("director.md") == (".workcard/director.md", ".foreman/director.md")
    from workcard.worker.briefs import director_prompt
    from workcard.queue import Issue
    w, _ = offline_worker(tmp_path)
    issue = Issue("acme/app", 1, "quest", render_body(TaskCard(goal="add a quest giver", acceptance=["true"])), ["fm:blocked"])
    card = taskspec.parse_card(issue.body)
    new = director_prompt(w.cfg, None, issue, card, {"stages": []}, {}, "", {"kind": "escalate"}, [], rules="RULE-ONE")
    assert "## The repository's standing rules for the automatic director (.workcard/director.md)\nRULE-ONE" in new
    old = director_prompt(w.cfg, None, issue, card, {"stages": []}, {}, "", {"kind": "escalate"}, [], rules="RULE-ONE",
                          rules_path=OLD_DIRECTOR_RULES)
    assert "automatic director (.foreman/director.md)\nRULE-ONE" in old


# -- only a run's own files are exempt from the scope rules ----------------------------------------------------------
def test_a_tracked_file_in_the_run_folder_gets_the_scope_warning_of_any_other_file(tmp_path):
    wt = repo(tmp_path / "wt", {".foreman/director.md": "rules\n", ".foreman/recipes/gate.yml": "x\n", "src/a.txt": "a\n"})
    led = Ledger.create(wt / ".foreman", {"scope": {"paths": ["src/**"]}}, {"key": "k"})
    st = led.state()
    assert "outside the task scope" in led._scope_msgs(st, ".foreman/director.md")[0]
    assert "outside the task scope" in led._scope_msgs(st, ".foreman/recipes/gate.yml")[0]
    assert "outside the task scope" in led._scope_msgs(st, "docs/x.md")[0]              # as for any other file
    assert led._scope_msgs(st, "src/a.txt") == []


def test_the_runs_own_files_are_still_no_part_of_the_change(tmp_path):
    wt = repo(tmp_path / "wt", {"src/a.txt": "a\n"})
    led = Ledger.create(wt / ".foreman", {"scope": {"paths": ["src/**"]}}, {"key": "k"})
    st = led.state()
    for own in (".foreman/notes.md", ".foreman/artifacts/walkthrough.webm", ".foreman/checkpoint.md"):
        assert led._scope_msgs(st, own) == []


def test_an_agent_is_told_that_a_new_recipe_in_the_run_folder_is_not_committed(tmp_path):
    wt = repo(tmp_path / "wt", {"src/a.txt": "a\n"})
    led = Ledger.create(wt / ".foreman", {"scope": {"paths": [".foreman/recipes/**"]}}, {"key": "k"})
    st = led.state()
    (msg,) = led._scope_msgs(st, ".foreman/recipes/harbour.yml")
    assert "will not be part of your change" in msg and "`.workcard/`" in msg
    assert led._scope_msgs(st, ".foreman/recipes/harbour.yml") == []                    # said once


def test_churn_never_reverts_anything_in_the_run_folder():
    """A revert there could overwrite the run's own records, so the rule for that folder is the warning, not a revert."""
    changed = [("M", ".foreman/director.md"), ("M", ".foreman/notes.md"), ("A", ".foreman/card.json"),
               ("M", ".workcard/director.md"), ("M", "Assets/x.meta"), ("M", "src/a.txt")]
    assert churn_paths(changed, ["src/**"], [], []) == [("M", ".workcard/director.md"), ("M", "Assets/x.meta")]


def test_a_review_that_edits_a_tracked_file_in_the_run_folder_changed_the_worktree(tmp_path):
    w, _ = offline_worker(tmp_path)
    wt = repo(tmp_path / "wt", {".foreman/director.md": "rules\n", "src/a.txt": "a\n"})
    (wt / ".foreman" / "review-art").mkdir()
    (wt / ".foreman" / "review-art" / "verdict.json").write_text("{}")
    assert w._review_dirty(wt) == ""                                    # the review's own files, ignored or not
    (wt / ".foreman" / "director.md").write_text("PLANTED\n")
    assert ".foreman/director.md" in w._review_dirty(wt)


def test_touched_lists_a_tracked_file_in_the_run_folder_and_not_the_runs_own(tmp_path):
    w, _ = offline_worker(tmp_path)
    wt = repo(tmp_path / "wt", {".foreman/director.md": "rules\n", "src/a.txt": "a\n"})
    base = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
    (wt / ".foreman" / "card.json").write_text("{}")
    (wt / ".foreman" / "director.md").write_text("changed\n")
    (wt / "src" / "b.txt").write_text("b\n")
    assert sorted(w._touched(wt, base)) == [".foreman/director.md", "src/b.txt"]


# -- "am I inside a run?" --------------------------------------------------------------------------------------------
def test_the_instructions_detect_a_run_by_its_variable_not_by_a_folder():
    agents = (TEMPLATES / "AGENTS.md").read_text(encoding="utf-8")
    skill = (TEMPLATES / "skill" / "SKILL.md").read_text(encoding="utf-8")
    for text in (agents, skill):
        assert "WORKCARD_RUN_DIR" in text and "WORKCARD_CARD" in text
        assert "folder alone does not mean that" in " ".join(text.split())
    assert "no `.foreman/` directory" not in agents and "When a `.foreman/` folder exists" not in skill


def test_a_repo_with_recipes_is_not_inside_a_run(tmp_path, monkeypatch):
    """What `work` itself goes by: a recipes folder, in either place, is not a run."""
    from workcard import runtools
    for name in runtools.RUN_ENV:
        monkeypatch.delenv(name, raising=False)
    for folder in (".workcard", ".foreman"):
        root = tmp_path / folder.strip(".")
        (root / folder / "recipes").mkdir(parents=True)
        (root / folder / "recipes" / "gate.yml").write_text("x")
        assert runtools.run_context(root) == (None, "")


# -- end to end (real git) -------------------------------------------------------------------------------------------
@pytest.mark.slow
def test_a_card_can_add_and_edit_a_recipe_in_dot_workcard(env):
    seed = env.tmp / "app.git-seed"
    _ = env["code"]
    commit(seed, {".workcard/recipes/gate.yml": RECIPE.format(title="Gate")}, "recipes")
    w = Worker(env["make_cfg"]("lap1"), queue=FileQueue(env["qdir"]), log=lambda m: None)
    exists = f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'.workcard/recipes/harbour.yml\'))"'
    for path in (".workcard/recipes/harbour.yml", ".workcard/recipes/gate.yml"):       # a new recipe, then an edit
        card = TaskCard(goal=f"write {path}", scope={"paths": [".workcard/recipes/**"]}, publish="push",
                        acceptance=[exists if "harbour" in path else "git --version"])
        n = w.queue.create("acme/app", path, render_body(card), ["fm:ready"])
        approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
        t = threading.Thread(target=w.serve, kwargs={"once": True})
        t.start()
        t.join(timeout=120)
        w.control.refresh()
        rec = w.control.task(f"acme/app#{n}")
        assert rec["state"] == "verified", rec
        look = env.tmp / f"look-{n}"
        git("clone", "-q", env["code"], str(look))
        git("fetch", "-q", "origin", rec["verified"]["sha"], cwd=look)
        changed = subprocess.run(["git", "diff", "--name-only", f"{rec['base']}..{rec['verified']['sha']}"], cwd=look,
                                 capture_output=True, text=True, check=True).stdout.split()
        assert changed == [path]

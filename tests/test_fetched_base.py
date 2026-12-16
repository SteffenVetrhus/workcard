"""2026-11-28 (finding #36): the worker fetches its main clone of a code repo (<home>/repos/<owner>__<repo>) and never
checks it out again, because worktrees hang off it. Its working tree stays at the commit of the first clone, so a
recipe added to `.foreman/recipes/` later was never found there (`work recipe`, `[[schedules]]`). Recipes are now read
from the fetched base branch (`origin/<base>`). The scope check's file list already was (taskspec.repo_files runs
`git ls-tree origin/<base>`); a test holds it there."""
import pytest

from workcard import recipes, taskspec
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, filing_errors, filing_warnings, parse_card, repo_files
from tests.conftest import bare_repo, git

RECIPE = ("params: {{name: {{required: true}}}}\n"
          "card: {{title: '{title} {{name}}', goal: 'build the {title} for {{name}} end to end', acceptance: ['true'],\n"
          "       scope: {{paths: ['Packages/kit/{{name_slug}}/**']}}}}\n")


def commit(work, files: dict, message: str, remove: tuple = ()):
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
    for name in remove:
        (work / name).unlink()
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message, cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)


@pytest.fixture
def cloned(tmp_path):
    """A bare code repo, the worker's clone of it at the first commit, and a second checkout to push from."""
    origin = bare_repo(tmp_path / "origin.git", {"README.md": "x"})
    work = tmp_path / "origin.git-seed"                                   # bare_repo's own checkout
    commit(work, {"server/src/Gate.cs": "x", ".foreman/recipes/gate.yml": RECIPE.format(title="Gate")}, "first")
    cfg = Config(home=tmp_path / "home", host="lap1", repos=[RepoCfg("acme/app", url=origin)])
    clone = cfg.home / "repos" / "acme__app"
    clone.parent.mkdir(parents=True)
    git("clone", "-q", origin, str(clone))
    taskspec._TREES.clear()
    return cfg, clone, work


def fetch(clone):
    """What the worker does to its clone at the start of every run: a fetch, never a checkout."""
    head = git("rev-parse", "HEAD", cwd=clone).stdout
    git("fetch", "-q", "origin", "--prune", cwd=clone)
    assert git("rev-parse", "HEAD", cwd=clone).stdout == head
    taskspec._TREES.clear()                                               # the file list is cached for two minutes


def test_a_recipe_added_after_the_first_clone_is_found_after_a_fetch(cloned, tmp_path):
    cfg, clone, work = cloned
    assert recipes.find(cfg, "acme/app", cwd=tmp_path)["gate"].source == "acme/app clone"
    commit(work, {".foreman/recipes/harbour.yml": RECIPE.format(title="Harbour")}, "second")
    assert "harbour" not in recipes.find(cfg, "acme/app", cwd=tmp_path)   # not fetched yet
    fetch(clone)
    assert not (clone / ".foreman" / "recipes" / "harbour.yml").exists()  # the working tree is still the first clone's
    found = recipes.find(cfg, "acme/app", cwd=tmp_path)
    assert found["harbour"].source == "acme/app clone" and found["gate"].source == "acme/app clone"
    assert "harbour" in recipes.find(cfg, "acme/app", cwd=cfg.home)       # where a `[[schedules]]` entry looks
    q = FileQueue(tmp_path / "q")
    n, _ = recipes.file(cfg, q, None, "acme/app", found, "harbour", {"name": "North Pier"})
    assert parse_card(q.get("acme/app", n).body).scope.paths == ["Packages/kit/north-pier/**"]


def test_the_scope_check_sees_a_folder_added_after_the_first_clone(cloned):
    """The file list of the scope check (taskspec.repo_files) already came from `git ls-tree origin/<base>`, not from
    the working tree: this holds it there. A path under the new folder is nothing new, and a near miss is refused."""
    cfg, clone, work = cloned
    assert "server/src/Gate.cs" in repo_files(cfg, "acme/app")
    commit(work, {"Packages/kit/core/a.txt": "x"}, "second")
    fetch(clone)
    assert not (clone / "Packages").exists()                              # the working tree is still the first clone's
    assert "Packages/kit/core/a.txt" in repo_files(cfg, "acme/app")
    card = TaskCard(goal="add the north pier kit", acceptance=["true"], scope={"paths": ["Packages/kit/north-pier/**"]})
    assert filing_errors(card, cfg, "acme/app") == [] and filing_warnings(card, cfg, "acme/app") == []
    typo = TaskCard(goal="add the north pier kit", acceptance=["true"], scope={"paths": ["Package/kit/north-pier/**"]})
    assert any("did you mean `Packages/kit/north-pier/**`?" in e for e in filing_errors(typo, cfg, "acme/app"))


def test_a_recipe_changed_or_removed_on_the_base_branch_is_read_as_it_is_there(cloned, tmp_path):
    cfg, clone, work = cloned
    commit(work, {".foreman/recipes/gate.yml": RECIPE.format(title="Sea gate")}, "edit")
    fetch(clone)
    x = recipes.expand(recipes.find(cfg, "acme/app", cwd=tmp_path)["gate"], {"name": "Ashen"})
    assert x["title"] == "Sea gate Ashen"                              # the working tree still says "Gate"
    commit(work, {}, "remove", remove=(".foreman/recipes/gate.yml",))
    fetch(clone)
    assert (clone / ".foreman" / "recipes" / "gate.yml").exists()         # left in the stale working tree
    assert "gate" not in recipes.find(cfg, "acme/app", cwd=tmp_path)


def test_a_clone_without_the_base_ref_is_read_from_its_working_tree(cloned, tmp_path):
    cfg, clone, work = cloned
    git("remote", "remove", "origin", cwd=clone)                          # no origin/main: nothing fetched to read
    (clone / ".foreman" / "recipes" / "local.yml").write_text(RECIPE.format(title="Local"), encoding="utf-8")
    found = recipes.find(cfg, "acme/app", cwd=tmp_path)
    assert found["gate"].source == "acme/app clone" and found["local"].source == "acme/app clone"

"""2026-11-25: pyproject.toml said `version = "0.1.0"` for 243 commits, so `workcard --version` showed `fm 0.1.0 (bfeaf6d)` on
every machine and only the commit moved. The number is now `0.1.<commits on main>`, worked out when the package is
built (setup.py + workcard/version.py); a build that cannot count commits still succeeds with `0.1.0+unknown`."""
import importlib
import importlib.metadata
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import workcard
from workcard import ui, update, version

ROOT = Path(__file__).resolve().parent.parent


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                    "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    """A checkout with three commits."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    for n in range(3):
        (root / "f.txt").write_text(str(n))
        git(root, "add", "f.txt")
        git(root, "commit", "-q", "-m", f"c{n}")
    return root


# -- (base, count) -> version ------------------------------------------------------------------------------------------
def test_compose_puts_the_commit_count_last():
    assert version.compose("0.1", 243) == "0.1.243"
    assert version.compose("0.1", 1) == "0.1.1"
    assert version.compose("1.0", 1200) == "1.0.1200"


@pytest.mark.parametrize("count", [None, 0, -1, "243", 2.0, True])
def test_compose_marks_an_unknown_count(count):
    assert version.compose("0.1", count) == "0.1.0+unknown"


def test_the_base_is_two_numbers_and_the_results_are_valid_versions():
    assert version.BASE == "0.2"                     # a person bumps this for a real release, nothing else
    from packaging.version import Version            # pytest depends on packaging
    assert Version(version.compose(version.BASE, 243)) > Version(version.compose(version.BASE, 242))
    assert Version(version.compose(version.BASE, None)).local == "unknown"


# -- counting ----------------------------------------------------------------------------------------------------------
def test_commit_count_is_the_history_behind_head(repo):
    assert version.commit_count(repo) == 3
    assert version.build_version(repo) == "0.2.3"


def test_a_shallow_clone_is_not_counted(repo, tmp_path):
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), str(shallow))
    assert version.commit_count(shallow) is None     # rev-list would say 1: the depth, not the history
    assert version.build_version(shallow) == "0.2.0+unknown"


def test_a_tree_without_git_is_not_counted_even_inside_another_checkout(repo):
    inner = repo / "unpacked"                        # an archive unpacked inside some other repository
    inner.mkdir()
    assert version.commit_count(inner) is None       # not the outer repository's 3
    assert version.build_version(inner) == "0.2.0+unknown"


def test_a_source_archive_keeps_the_version_it_was_built_with(tmp_path):
    (tmp_path / "PKG-INFO").write_text("Metadata-Version: 2.4\nName: foreman\nVersion: 0.1.243\n\nVersion: 9.9.9\n")
    assert version.build_version(tmp_path) == "0.1.243"


def test_a_build_without_git_still_gets_a_version(repo, monkeypatch):
    def no_git(*a, **k):
        raise FileNotFoundError("git")
    monkeypatch.setattr(version.subprocess, "run", no_git)
    assert version.commit_count(repo) is None
    assert version.build_version(repo) == "0.2.0+unknown"


def test_build_version_never_raises(repo, monkeypatch):
    def boom(root):
        raise RuntimeError("anything")
    monkeypatch.setattr(version, "commit_count", boom)
    assert version.build_version(repo) == "0.2.0+unknown"


# -- the build ---------------------------------------------------------------------------------------------------------
def test_the_version_is_not_typed_in_pyproject():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert "version" not in project and project["dynamic"] == ["version"]
    assert "build_version(HERE)" in (ROOT / "setup.py").read_text(encoding="utf-8")


def test_version_py_loads_by_path_without_foreman_or_its_dependencies():
    """setup.py runs where only setuptools is installed."""
    code = ("import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('_v', {str(ROOT / 'workcard' / 'version.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            "assert not [m for m in sys.modules if m.split('.')[0] in ('workcard', 'pydantic', 'yaml', 'psutil')]\n"
            "print(mod.compose(mod.BASE, 243))\n")
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, cwd=ROOT.parent)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "0.2.243"


# -- what a person sees ------------------------------------------------------------------------------------------------
@pytest.fixture
def installed(monkeypatch):
    """The installed distribution says 0.1.243."""
    monkeypatch.setattr(importlib.metadata, "version", lambda name: {"workcard": "0.1.243"}[name])


def test_ui_version_is_the_installed_distributions_version(installed):
    assert ui.version() == "0.1.243"


def test_fm_version_shows_the_computed_number_then_the_commit(installed, monkeypatch):
    assert update.install_info()["version"] == "0.1.243"
    monkeypatch.setattr(update, "install_info", lambda: {"version": ui.version(), "commit": "bfeaf6d0123456"})
    assert update.version_line() == "workcard 0.1.243 (bfeaf6d)"


def test_dunder_version_follows_the_installed_distribution(installed, monkeypatch):
    """The MCP server and the plugin manifest read workcard.__version__: it was a second hand-typed 0.1.0."""
    try:
        assert importlib.reload(workcard).__version__ == "0.1.243"
    finally:
        monkeypatch.undo()
        importlib.reload(workcard)


def test_no_installed_distribution_says_dev(monkeypatch):
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert ui.version() == "dev"

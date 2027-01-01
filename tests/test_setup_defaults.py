"""`work setup` writes `[defaults] forbid` for the repo it finds (issue 7).

The built-in `forbid` list protects a Unity project's scenes, prefabs and art. `work setup` wrote no `[defaults]`
table, so a web team got that list without ever seeing it, and its first card that touched a PNG icon was refused. A
new team.toml now says what is protected: the Unity list where a Unity project was found, nothing where one was not.
The built-in default does not change, and an existing team.toml is never rewritten."""
import tomllib

import pytest

from workcard import cli, config
from workcard.setup import defaults_block, detect_repo, ensure_team_file, team_kind
from tests.conftest import git
from tests.test_adoption import TeamFileControl


def checkout(path, files, origin=None):
    path.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=path)
    if origin:
        git("remote", "add", "origin", origin, cwd=path)
    for name in files:
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("x")
    return path


# -- what the checkout shows -----------------------------------------------------------------------------------------
def test_a_pnpm_workspace_is_no_unity_project_and_its_targets_run_through_pnpm(tmp_path):
    root = checkout(tmp_path / "app", ["pnpm-workspace.yaml", "pnpm-lock.yaml", "package.json", "apps/web/logo.png"])
    found = detect_repo(root / "apps")
    assert found == {"root": root.resolve(), "kind": "other", "targets": "pnpm {target}",
                     "install": "pnpm install --frozen-lockfile"}


@pytest.mark.parametrize("mark", ["ProjectSettings/ProjectVersion.txt", "unity/ProjectSettings/ProjectVersion.txt",
                                  "clients/game/ProjectSettings/ProjectVersion.txt"])
def test_a_unity_project_is_found_at_the_root_or_up_to_two_folders_down(tmp_path, mark):
    assert detect_repo(checkout(tmp_path / "game", [mark, "Makefile"])) ["kind"] == "unity"


def test_the_package_manager_is_read_from_its_lock_file(tmp_path):
    for n, (files, want) in enumerate(((["yarn.lock", "package.json"], "yarn {target}"), (["package-lock.json"], "npm run {target}"),
                                       (["package.json"], "npm run {target}"), (["Makefile"], "make {target}"),
                                       (["pyproject.toml"], None))):
        assert detect_repo(checkout(tmp_path / str(n), files))["targets"] == want


def test_a_folder_that_is_no_checkout_or_another_repos_checkout_says_nothing(tmp_path):
    (tmp_path / "plain").mkdir()
    assert detect_repo(tmp_path / "plain") is None
    mine = checkout(tmp_path / "dotfiles", ["ProjectSettings/ProjectVersion.txt"], origin="https://github.com/me/dotfiles.git")
    assert detect_repo(mine, ["acme/app"]) is None                 # not the repo the team is set up for: no guess from it
    assert detect_repo(mine, ["me/dotfiles"])["kind"] == "unity" and detect_repo(mine)["kind"] == "unity"
    ssh = checkout(tmp_path / "app", ["package.json"], origin="git@github.com:Acme/App.git")
    assert detect_repo(ssh, ["acme/app"])["kind"] == "other"


# -- which kind a new team gets --------------------------------------------------------------------------------------
def test_the_kind_is_the_one_given_else_the_checkouts_else_the_answer_else_unknown(tmp_path):
    web = checkout(tmp_path / "app", ["pnpm-lock.yaml"])
    (tmp_path / "plain").mkdir()
    said, never = [], lambda q: pytest.fail("asked although it could tell")
    assert team_kind(None, [], True, never, said.append, cwd=web) == ("other", "pnpm {target}")
    assert "no Unity project in it" in said[0]
    assert team_kind("unity", [], True, never, said.append, cwd=web) == ("unity", "pnpm {target}")     # --kind wins
    asked = []
    answer = lambda reply: (lambda q: asked.append(q) or reply)
    assert team_kind(None, [], False, answer("y"), said.append, cwd=tmp_path / "plain") == ("unity", None)
    assert team_kind(None, [], False, answer(""), said.append, cwd=tmp_path / "plain") == ("other", None)
    assert asked == ["Does this team work on a Unity project? [y/N] "] * 2
    # --yes outside a checkout: nothing is known, nothing is written, the built-in list applies as before
    assert team_kind(None, [], True, never, said.append, cwd=tmp_path / "plain") == (None, None)


# -- what is written -------------------------------------------------------------------------------------------------
def test_a_team_without_a_unity_project_starts_with_nothing_protected(tmp_path, monkeypatch):
    out = []
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], ["acme/app"], out.append, login="alice", kind="other",
                     targets="pnpm {target}")
    text = (tmp_path / config.TEAM_FILE).read_text(encoding="utf-8")
    team = tomllib.loads(text)
    assert team["defaults"] == {"forbid": []} and team["artifacts"] == {"store": "none"}
    assert '# forbid = ["**/*.unity"' in text                                     # the Unity list, as an example
    assert '# targets = { windows = "pnpm {target}", posix = "pnpm {target}" }' in text
    assert any("forbid is empty" in line for line in out)
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "control").mkdir(parents=True)
    (tmp_path / "home" / "control" / config.TEAM_FILE).write_text(text, encoding="utf-8")
    assert config.load().defaults["forbid"] == []                                 # a PNG icon is no longer refused


def test_a_unity_team_sees_the_list_it_is_protected_by(tmp_path):
    out = []
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], ["acme/game"], out.append, login="alice", kind="unity")
    team = tomllib.loads((tmp_path / config.TEAM_FILE).read_text(encoding="utf-8"))
    assert team["defaults"]["forbid"] == config.BINARY_FORBID and "**/*.png" in team["defaults"]["forbid"]
    assert any("protects Unity scenes" in line for line in out)


def test_with_nothing_known_no_table_is_written_and_the_built_in_default_is_unchanged(tmp_path):
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], ["acme/app"], lambda m: None, login="alice")
    assert "defaults" not in tomllib.loads((tmp_path / config.TEAM_FILE).read_text(encoding="utf-8"))
    assert config.Config(home=tmp_path).defaults["forbid"] == config.BINARY_FORBID   # a team with no `forbid` keeps the guard
    assert defaults_block(None) == "" and defaults_block("web") == ""


def test_an_existing_team_file_is_never_rewritten(tmp_path):
    before = 'prefer = ["claude"]\n\n[[repos]]\nname = "acme/app"\nbase = "main"\n'
    (tmp_path / config.TEAM_FILE).write_text(before, encoding="utf-8")
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], ["acme/app"], lambda m: None, login="alice", kind="other",
                     targets="pnpm {target}")
    assert (tmp_path / config.TEAM_FILE).read_text(encoding="utf-8") == before


def test_setup_takes_the_kind_on_the_command_line(monkeypatch):
    seen = {}
    monkeypatch.setattr("workcard.setup.setup", lambda **kw: seen.update(kw) or 0)
    with pytest.raises(SystemExit):
        cli.cmd_setup(cli.build_parser().parse_args(["setup", "--control", "me/control", "--kind", "other"]))
    assert seen["kind"] == "other"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["setup", "--kind", "web"])

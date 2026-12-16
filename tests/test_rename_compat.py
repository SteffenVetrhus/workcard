"""The tool was called Foreman. What an installation made before the rename wrote down must keep working."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_old_package_name_gives_the_same_modules():
    import foreman.adapters
    import foreman.runners
    import workcard.adapters
    import workcard.runners
    assert foreman.adapters is workcard.adapters and foreman.adapters.Adapter is workcard.adapters.Adapter
    assert foreman.runners.Runner is workcard.runners.Runner
    from foreman.cli import main
    from workcard.cli import main as new_main
    assert main is new_main


def test_python_m_foreman_still_runs_the_cli():
    """Services, MCP configs and hooks registered by older versions run `python -m foreman ...`."""
    r = subprocess.run([sys.executable, "-m", "foreman", "--version"], cwd=ROOT, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0 and r.stdout.startswith("workcard "), r.stderr


# -- commands, entry points and packaging -----------------------------------------------------------------------------
def test_both_commands_are_installed_and_run_the_same_main():
    import tomllib
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "workcard"
    # `work` is the short form; `fm`, the old one, stays installed for now (hidden) so older install scripts can update
    assert data["project"]["scripts"] == {"workcard": "workcard.cli:main", "work": "workcard.cli:main",
                                          "fm": "workcard.cli:main"}
    assert "foreman" in data["tool"]["setuptools"]["packages"]["find"]["include"]    # `python -m foreman` keeps working


class _EP:
    def __init__(self, name, value):
        self.name, self.value = name, value

    def load(self):
        return self.value


def _groups(monkeypatch, groups):
    import importlib.metadata
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: groups.get(group, []))


def test_plugins_registered_under_the_old_entry_point_groups_still_load(monkeypatch):
    from workcard.adapters import Adapter, get_adapter
    from workcard.runners import Runner, get_runner

    class OldAdapter(Adapter):
        name = "old"

    class OldRunner(Runner):
        pass

    _groups(monkeypatch, {"foreman.adapters": [_EP("gemini", OldAdapter)], "foreman.runners": [_EP("houdini", OldRunner)]})
    assert isinstance(get_adapter("gemini"), OldAdapter)
    assert isinstance(get_runner("houdini"), OldRunner)


def test_the_new_entry_point_group_wins_over_the_old_one(monkeypatch):
    from workcard.runners import Runner, get_runner

    class Old(Runner):
        pass

    class New(Runner):
        pass

    _groups(monkeypatch, {"foreman.runners": [_EP("houdini", Old)], "workcard.runners": [_EP("houdini", New)]})
    assert type(get_runner("houdini")) is New


def test_an_update_source_with_the_old_package_name_installs_the_new_one(monkeypatch):
    """uv refuses `foreman @ git+...` once the repository builds `workcard`: 'Package metadata name `workcard` does not
    match given name `foreman`'. Only the requirement's name changes."""
    import shutil
    from workcard import update
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    cmd = update.installer("foreman[managed] @ git+https://github.com/acme/foreman@main")
    assert cmd[-1] == "workcard[managed] @ git+https://github.com/acme/foreman@main"
    assert update.installer("workcard @ git+https://github.com/acme/foreman")[-1] == "workcard @ git+https://github.com/acme/foreman"
    assert update.new_name_spec("foremanx @ git+https://h/o/r") == "foremanx @ git+https://h/o/r"     # another package
    assert update.rollback_command("foreman @ git+https://h/o/r", "abc1234")[-1] == "workcard @ git+https://h/o/r@abc1234"


# -- per-machine names: the new one first, the old one still works -----------------------------------------------------
def test_home_is_the_new_folder_on_a_new_machine(tmp_path, monkeypatch):
    from workcard import config, names
    monkeypatch.delenv("FOREMAN_HOME", raising=False)
    monkeypatch.setattr(config.Path, "home", classmethod(lambda cls: tmp_path))
    assert config.home() == tmp_path / ".workcard"
    assert names.default_home(tmp_path) == str(tmp_path / ".workcard")


def test_an_existing_foreman_home_is_used_and_not_moved(tmp_path, monkeypatch):
    from workcard import config, updatelock
    monkeypatch.delenv("FOREMAN_HOME", raising=False)
    monkeypatch.setattr(config.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".foreman").mkdir()
    (tmp_path / ".foreman" / "worker.toml").write_text("host = 'laptop'\n")
    assert config.home() == tmp_path / ".foreman"
    assert updatelock.home_of([]) == str(tmp_path / ".foreman")       # the update lock is looked for in the same place
    assert (tmp_path / ".foreman" / "worker.toml").exists() and not (tmp_path / ".workcard").exists()
    (tmp_path / ".workcard").mkdir()                                  # once the new one exists, it wins
    assert config.home() == tmp_path / ".workcard" and updatelock.home_of([]) == str(tmp_path / ".workcard")


def test_home_variables_new_name_first_then_old(tmp_path, monkeypatch):
    from workcard import config, updatelock
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "old"))
    assert config.home() == tmp_path / "old" and updatelock.home_of([]) == str(tmp_path / "old")
    monkeypatch.setenv("WORKCARD_HOME", str(tmp_path / "new"))
    assert config.home() == tmp_path / "new" and updatelock.home_of([]) == str(tmp_path / "new")


def test_setting_a_variable_sets_both_names():
    from workcard import names
    env = {"WORKCARD_HOME": "/shell"}
    names.setenv("HOME", "/flag", env)                             # `fm --home /flag`: the shell's value must not win
    assert env == {"WORKCARD_HOME": "/flag", "FOREMAN_HOME": "/flag"}


def test_every_old_variable_name_is_still_read(monkeypatch):
    from workcard import accept, console, detect, names, ui
    from workcard.config import Config
    monkeypatch.setenv("FOREMAN_USER", "alice")
    assert names.getenv("USER") == "alice"
    assert accept.identity(Config(home=None, host="laptop", queue_backend="file")) == "alice"
    monkeypatch.setenv("WORKCARD_USER", "bob")
    assert accept.identity(Config(home=None, host="laptop", queue_backend="file")) == "bob"
    monkeypatch.setenv("FOREMAN_VERBOSE", "1")
    assert console.verbose()
    monkeypatch.setenv("FOREMAN_WIDTH", "50")
    assert console.width() == 50
    monkeypatch.setenv("FOREMAN_PLAIN", "1")
    assert not ui.enabled()
    monkeypatch.setenv("FOREMAN_NO_TOOL_DETECT", "1")
    assert names.getenv(detect.NO_DETECT_ENV) == "1"


def test_a_run_gets_its_variables_under_both_names(tmp_path):
    from workcard.adapters.base import GenericAdapter, RunContext
    ctx = RunContext("o/r#1", tmp_path, tmp_path / ".foreman", "brief", None, tmp_path / "agent.log",
                     env={"FOREMAN_RUN_ID": "r1", "FOREMAN_HANDOFF": "fm/h", "FOREMAN_REPO": "acme/game",
                          "FOREMAN_HOME": str(tmp_path)})
    env = GenericAdapter({"command": "true"}).env(ctx)
    for name, value in (("RUN_ID", "r1"), ("HANDOFF", "fm/h"), ("REPO", "acme/game"), ("HOME", str(tmp_path)),
                        ("RUN_DIR", str(tmp_path / ".foreman"))):
        assert env[f"WORKCARD_{name}"] == env[f"FOREMAN_{name}"] == value


def test_secret_variables_keep_working_under_their_first_name(monkeypatch):
    from workcard.adapters.base import source_names
    from workcard.adapters.managed import ManagedAdapter
    monkeypatch.delenv("WORKCARD_CLAUDE_API_KEY", raising=False)
    monkeypatch.setenv("FOREMAN_CLAUDE_API_KEY", "sk-old")
    a = ManagedAdapter({"kind": "managed"})
    assert a.api_key_env == "FOREMAN_CLAUDE_API_KEY"               # only the first name is set on this machine
    monkeypatch.delenv("FOREMAN_CLAUDE_API_KEY")
    assert ManagedAdapter({"kind": "managed"}).api_key_env == "WORKCARD_CLAUDE_API_KEY"
    names = source_names({"m": {"kind": "managed"}, "c": {"kind": "cloud", "routine": "x"}})
    assert {"WORKCARD_CLAUDE_API_KEY", "FOREMAN_CLAUDE_API_KEY", "WORKCARD_ROUTINE_TOKEN", "FOREMAN_ROUTINE_TOKEN"} <= names


def test_an_update_lock_is_passed_by_either_name(tmp_path, monkeypatch):
    from workcard import updatelock
    (tmp_path / updatelock.NAME).write_text(f"pid=1\nsince={__import__('time').time()}\n")
    monkeypatch.delenv(updatelock.ENV, raising=False)
    monkeypatch.setenv(updatelock.OLD_ENV, "1")                    # an install script from before the rename
    updatelock.guard(["--home", str(tmp_path), "status"])          # does not leave


# -- installed-machine transitions --------------------------------------------------------------------------------------
def _fake_service_home(tmp_path, monkeypatch, system="Linux"):
    from workcard import service
    calls = []
    monkeypatch.setattr(service.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: system)
    monkeypatch.setattr(service, "run", lambda cmd, **kw: calls.append(cmd) or type("R", (), {"returncode": 0,
                                                                                            "stdout": "", "stderr": ""})())
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    return service, calls


def test_the_worker_is_registered_under_the_new_name_and_runs_the_new_module(tmp_path, monkeypatch):
    service, _ = _fake_service_home(tmp_path, monkeypatch)
    (path, text), = service.plan("Linux")["files"].items()
    assert path.endswith("workcard-worker.service") and " -m workcard " in text
    (path, text), = service.plan("Darwin")["files"].items()
    assert path.endswith("com.workcard.worker.plist") and "<string>workcard</string>" in text
    p = service.plan("Windows")
    assert p["commands"][0][:4] == ["schtasks", "/Create", "/TN", "Workcard Worker"]
    assert "-m workcard --home" in next(iter(p["files"].values()))


def test_registering_the_worker_removes_the_registration_made_before_the_rename(tmp_path, monkeypatch):
    service, calls = _fake_service_home(tmp_path, monkeypatch)
    old = tmp_path / ".config" / "systemd" / "user" / "foreman-worker.service"
    old.parent.mkdir(parents=True)
    old.write_text("[Service]\nExecStart=/x/tools/foreman/bin/python -m foreman worker start --supervise\n")
    assert service.status()["installed"] and service.status().get("old_name")      # found under the old name
    assert service.registered("Linux")["unit"] == "foreman-worker.service"           # what an update stops and starts
    home = tmp_path / "home"
    home.mkdir()
    (home / "worker.toml").write_text('host = "laptop"\n')
    lines = service.install()
    assert not old.exists() and any("before the rename" in l for l in lines)
    assert ["systemctl", "--user", "disable", "--now", "foreman-worker.service"] in calls
    disable = calls.index(["systemctl", "--user", "disable", "--now", "foreman-worker.service"])
    assert disable < calls.index(["systemctl", "--user", "enable", "--now", "workcard-worker.service"])  # never two
    assert (tmp_path / ".config" / "systemd" / "user" / "workcard-worker.service").exists()
    assert service.registered("Linux")["unit"] == "workcard-worker.service" and not service.status().get("old_name")


def test_uninstall_removes_the_old_registration_too(tmp_path, monkeypatch):
    service, calls = _fake_service_home(tmp_path, monkeypatch, "Darwin")
    old = tmp_path / "Library" / "LaunchAgents" / "com.foreman.worker.plist"
    old.parent.mkdir(parents=True)
    old.write_text("<plist/>")
    service.uninstall()
    assert not old.exists() and ["launchctl", "unload", "-w", str(old)] in calls


def test_an_update_stops_the_old_task_when_only_that_one_is_registered(tmp_path, monkeypatch):
    from workcard import service, update
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service, "task_registered", lambda name=service.TASK_NAME: name == service.OLD_TASK_NAME)
    assert update.service_stop_command("Windows") == ["schtasks", "/End", "/TN", "Foreman Worker"]
    assert update.service_start_command("Windows") == ["schtasks", "/Run", "/TN", "Foreman Worker"]
    monkeypatch.setattr(service, "task_registered", lambda name=service.TASK_NAME: True)
    assert update.service_stop_command("Windows") == ["schtasks", "/End", "/TN", "Workcard Worker"]


OLD_PY = "C:/Users/alice/AppData/Roaming/uv/tools/foreman/Scripts/python.exe"


def test_an_mcp_server_that_starts_the_old_install_is_pointed_at_this_one(tmp_path, monkeypatch):
    import json
    import shutil
    from workcard import integrations
    calls = []
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv("FOREMAN_NO_VENDOR_CLI", raising=False)
    (tmp_path / "claude").mkdir()
    (tmp_path / "claude" / ".claude.json").write_text(json.dumps({"mcpServers": {"foreman": {
        "type": "stdio", "command": OLD_PY, "args": ["-m", "foreman", "mcp"], "env": {"FOREMAN_HOME": "C:/dev/.fm"}}}}))
    (tmp_path / "codex").mkdir()
    (tmp_path / "codex" / "config.toml").write_text(
        f'model = "gpt-5"\n\n[mcp_servers.foreman]\ncommand = "{OLD_PY}"\nargs = ["-m", "foreman", "mcp"]\n\n'
        '[mcp_servers.foreman.env]\nFOREMAN_HOME = "C:/dev/.fm"\n\n[mcp_servers.other]\ncommand = "x"\n')
    monkeypatch.setattr(shutil, "which", lambda n: "/usr/bin/claude" if n == "claude" else None)
    monkeypatch.setattr(integrations, "run", lambda cmd, **kw: calls.append(cmd) or type("R", (), {"returncode": 0})())
    out = integrations.refresh_after_rename()
    assert calls[0] == ["claude", "mcp", "remove", "--scope", "user", "foreman"]
    added = json.loads(calls[1][-1])
    assert calls[1][:6] == ["claude", "mcp", "add-json", "--scope", "user", "foreman"]      # the name stays
    assert added["args"] == ["-m", "workcard", "mcp"] and added["env"] == {"FOREMAN_HOME": "C:/dev/.fm"}
    import tomllib
    data = tomllib.loads((tmp_path / "codex" / "config.toml").read_text())
    assert data["mcp_servers"]["foreman"]["args"] == ["-m", "workcard", "mcp"]
    assert data["mcp_servers"]["foreman"]["command"] != OLD_PY and data["mcp_servers"]["other"]["command"] == "x"
    assert data["mcp_servers"]["foreman"]["env"] == {"FOREMAN_HOME": "C:/dev/.fm"} and data["model"] == "gpt-5"
    assert len(out) == 2
    (tmp_path / "claude" / ".claude.json").write_text(json.dumps({"mcpServers": {"foreman": added}}))   # as claude wrote it
    assert integrations.refresh_after_rename() == []                                # both done: nothing more to change


def test_a_custom_mcp_command_is_left_alone(tmp_path, monkeypatch):
    import json
    from workcard import integrations
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"foreman": {"command": "fm", "args": ["mcp"]}}}))
    assert integrations.refresh_after_rename() == []
    assert not integrations._old_tool_python(integrations._python())
    assert integrations._old_tool_python("/home/alice/.local/share/uv/tools/foreman/bin/python")
    assert not integrations._old_tool_python("/home/alice/.local/share/uv/tools/foreman-x/bin/python")


def test_claude_hooks_written_before_the_rename_are_replaced_not_doubled(tmp_path):
    import json
    from workcard.adapters.base import RunContext
    from workcard.adapters.claude import ClaudeAdapter
    path = tmp_path / ".claude" / "settings.local.json"
    path.parent.mkdir()
    old = {"hooks": [{"type": "command", "command": '"/x/tools/foreman/bin/python" -m foreman hook claude Stop'}]}
    mine = {"hooks": [{"type": "command", "command": "my-own-hook"}]}
    path.write_text(json.dumps({"hooks": {"Stop": [old, mine]}}))
    ClaudeAdapter({}).prepare(RunContext("o/r#1", tmp_path, tmp_path / ".foreman", "", None, tmp_path / "a.log"))
    stop = json.loads(path.read_text())["hooks"]["Stop"]
    assert mine in stop and old not in stop and len(stop) == 2
    assert "-m workcard hook claude Stop" in json.dumps(stop)


def test_the_tools_own_notes_are_recognised_under_both_prefixes():
    """A vendor's limit message is still the last output when the tool's own notes follow it, old prefix or new."""
    import time
    from workcard import limits
    from workcard.names import NOTE, NOTE_PREFIXES
    assert NOTE == "[workcard]" and "[foreman]" in NOTE_PREFIXES
    said = f"Claude AI usage limit reached|{int(time.time()) + 3600}\n"
    for prefix in NOTE_PREFIXES:
        hit = limits.detect(said + f"{prefix} note\n", exit_code=1)
        assert hit and hit["vendor"] == "claude"


def test_the_install_from_before_the_rename_is_found_beside_this_one(tmp_path):
    from workcard import update
    tools = tmp_path / "tools"
    (tools / "workcard").mkdir(parents=True)
    (tools / "foreman").mkdir()
    spec = "foreman[managed] @ git+https://github.com/acme/foreman@main"
    assert update.old_install(spec, "abc1234", prefix=str(tools / "workcard")) is None        # not a uv tool folder
    (tools / "foreman" / "uv-receipt.toml").write_text("[tool]\n")
    assert update.old_install(spec, "abc1234", prefix=str(tools / "workcard")) == {
        "folder": str(tools / "foreman"), "cleanup": ["uv", "tool", "uninstall", "foreman"],
        "relink": ["uv", "tool", "install", "--force", "workcard[managed] @ git+https://github.com/acme/foreman@abc1234"]}
    (tools / "foreman" / "uv-receipt.toml").unlink()
    (tools / "foreman" / "pipx_metadata.json").write_text("{}")
    assert update.old_install(spec, None, prefix=str(tools / "workcard"))["cleanup"] == ["pipx", "uninstall", "foreman"]
    assert update.old_install(spec, None, prefix=str(tmp_path / ".venv")) is None             # a development checkout


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_the_update_script_removes_the_old_install_after_the_check_and_puts_fm_back(system):
    from workcard import update
    leftover = {"folder": "/h/tools/foreman", "cleanup": ["uv", "tool", "uninstall", "foreman"],
                "relink": ["uv", "tool", "install", "--force", "workcard @ git+https://h/o/r@abc"]}
    _, text = update.script(Path("/h/.workcard"), 1, ["uv", "tool", "install", "x"], system, expect="abc",
                            previous="def", tool="/h/tools/workcard", rollback=["uv", "tool", "install", "x@def"],
                            leftover=leftover)
    check, remove = text.index("The new install is whole"), text.index("uv tool uninstall foreman")
    relink = text.index("uv tool install --force 'workcard @ git+https://h/o/r@abc'")
    register = text.index("worker install", remove)
    assert check < remove < relink < register                      # only a checked install replaces the old one
    # always, not only when `workcard` is gone: uv also deletes the shared `fm` launcher (a real run lost it), and
    # plugins built before the rename still start `fm mcp`
    assert "--version" not in text[remove:relink]
    assert "/h/tools/foreman" in text[:text.index("== work update started")]   # its processes are stopped too
    plain = update.script(Path("/h/.workcard"), 1, ["uv", "tool", "install", "x"], system, expect="abc",
                          previous="def", tool="/h/tools/workcard")[1]
    assert "uninstall" not in plain                                # nothing to remove: the script is unchanged


def test_the_doctor_finds_a_home_under_either_name(tmp_path):
    from workcard import doctor
    for name in (".workcard", ".foreman"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "worker.toml").write_text('host = "laptop"\n')
    found = doctor.other_homes(tmp_path / ".workcard", user_home=str(tmp_path))
    assert found == [tmp_path / ".workcard", tmp_path / ".foreman"]            # two setups on one machine: said so



# -- `fm` is going: `work` is the short form ----------------------------------------------------------------------------
class _Tty:
    def __init__(self, tty=True):
        self.tty, self.text = tty, ""

    def isatty(self):
        return self.tty

    def write(self, s):
        self.text += s

    def flush(self):
        pass


def test_a_person_typing_fm_is_told_the_new_name(monkeypatch):
    from workcard import cli, updatelock
    for k in ("WORKCARD_RUN_DIR", "FOREMAN_RUN_DIR", updatelock.ENV, updatelock.OLD_ENV):
        monkeypatch.delenv(k, raising=False)
    err = _Tty()
    assert cli.old_name_note("/home/alice/.local/bin/fm", err) and "type `work`" in err.text
    assert cli.old_name_note(r"C:\Users\alice\.local\bin\fm.exe", _Tty())


def test_fm_says_nothing_to_apps_scripts_runs_and_the_new_names(monkeypatch):
    from workcard import cli, updatelock
    for k in ("WORKCARD_RUN_DIR", "FOREMAN_RUN_DIR", updatelock.ENV, updatelock.OLD_ENV):
        monkeypatch.delenv(k, raising=False)
    assert not cli.old_name_note("/x/bin/fm", _Tty(tty=False))                # an app's `fm mcp`, a pipe, a script
    assert not cli.old_name_note("/x/bin/work", _Tty()) and not cli.old_name_note("/x/bin/workcard", _Tty())
    monkeypatch.setenv(updatelock.OLD_ENV, "1")                                # an older install script's own `fm`
    assert not cli.old_name_note("/x/bin/fm", _Tty())
    monkeypatch.delenv(updatelock.OLD_ENV)
    monkeypatch.setenv("FOREMAN_RUN_DIR", "/w/.foreman")                       # an agent inside a run
    assert not cli.old_name_note("/x/bin/fm", _Tty())


def test_the_old_slash_commands_are_replaced_and_someone_elses_are_kept(tmp_path, monkeypatch):
    from workcard import integrations
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("FOREMAN_NO_VENDOR_CLI", "1")
    commands = tmp_path / "commands"
    commands.mkdir()
    (commands / "fm-task.md").write_text("Use the foreman skill to turn this into a single task card\n")      # ours
    (commands / "fm-status.md").write_text("Call foreman_status and summarise\n")                             # ours
    (commands / "fm-approve.md").write_text("my own approve notes\n")                                         # not ours
    out = integrations.install("claude")
    assert sorted(p.name for p in commands.glob("work-*.md")) == [c.name for c in integrations.COMMANDS]
    assert not (commands / "fm-task.md").exists() and not (commands / "fm-status.md").exists()
    assert (commands / "fm-approve.md").read_text() == "my own approve notes\n"
    assert any("removed" in l and "fm-task.md" in l and "/work-task" in l for l in out)


def test_agent_output_is_read_with_either_command_name():
    from workcard import amend, director, worker
    for cmd in ("work", "workcard", "fm"):
        assert worker.LEAD_COMMAND.search(f'{cmd} verdict pass --note "looks right"')
        assert director._LINE.search(f"{cmd} director retry --note again")
        assert amend._AMEND_LINE.search(f"{cmd} triage amend --add-scope a/b.py")


def test_the_word_work_in_prose_is_not_taken_for_a_command():
    from workcard import console
    text = "run work accept acme/app#12 --sha x; the work on acme/app#12 waits"
    assert console.short_keys(text, ["acme/app"]) == "run work accept 12 --sha x; the work on #12 waits"
    assert console.short_keys("fm why acme/app#3", ["acme/app"]) == "fm why 3"                # the old name too

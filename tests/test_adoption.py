"""Batch 2: team config, detection, doctor, setup, background service, pause, permissions, demo."""
import json
import sys
from pathlib import Path

import pytest

from workcard import config, detect, doctor, service
from workcard.adapters.claude import FOREMAN_MCP_TOOLS, ClaudeAdapter
from workcard.resources import has_caps
from workcard.taskspec import TaskCard

PY = sys.executable.replace("\\", "/")


@pytest.fixture
def fm_home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "control").mkdir(parents=True)
    monkeypatch.setenv("FOREMAN_HOME", str(h))
    return h


# -- team config -------------------------------------------------------------------------------
def test_team_settings_shared_machine_settings_local(fm_home):
    (fm_home / "control" / "team.toml").write_text(
        'prefer = ["claude-api", "claude"]\n[monthly_usd]\nclaude-api = 190\n'
        '[adapters.claude]\nargs = ["--permission-mode", "acceptEdits"]\n'
        '[[repos]]\nname = "org/game"\n', encoding="utf-8")
    (fm_home / "worker.toml").write_text(
        'host = "renderbox"\ncaps = ["gpu"]\n[monthly_usd]\nclaude-api = 9999\n'
        '[adapters.claude]\ncommand = "C:/tools/claude.exe"\n', encoding="utf-8")
    cfg = config.load()
    assert cfg.host == "renderbox" and cfg.caps == ["gpu"]
    assert [r.name for r in cfg.repos] == ["org/game"] and cfg.prefer == ["claude-api", "claude"]
    assert cfg.monthly_usd == {"claude-api": 190}                      # shared caps: team file wins
    assert any("shared caps" in w for w in cfg.warnings)
    assert cfg.adapters["claude"] == {"args": ["--permission-mode", "acceptEdits"], "command": "C:/tools/claude.exe"}

    (fm_home / "control" / "team.toml").write_text('prefer = ["codex"]\n[[repos]]\nname = "org/other"\n', encoding="utf-8")
    config.reload_shared(cfg)                                          # what a running worker does each tick
    assert cfg.prefer == ["codex"] and [r.name for r in cfg.repos] == ["org/other"] and cfg.host == "renderbox"


def test_without_team_file_machine_may_set_caps(fm_home):
    (fm_home / "worker.toml").write_text('[monthly_usd]\nclaude-api = 50\n', encoding="utf-8")
    assert config.load().monthly_usd == {"claude-api": 50}


def test_broken_team_file_is_reported_not_fatal(fm_home):
    (fm_home / "control" / "team.toml").write_text("prefer = [", encoding="utf-8")
    cfg = config.load()
    assert any("not valid TOML" in w for w in cfg.warnings)


def test_doctor_fails_on_a_team_file_that_does_not_parse(fm_home, monkeypatch):
    # 2026-11-28: a warning before, though no team setting is read from such a file
    (fm_home / "worker.toml").write_text('[queue]\nbackend = "file"\n', encoding="utf-8")
    (fm_home / "control" / "team.toml").write_text('prefer = ["codex"]\nreviewers = alice\n', encoding="utf-8")
    monkeypatch.setattr("workcard.service.status", lambda: {"installed": False, "detail": "not installed"})
    (bad,) = [c for c in doctor.checks(config.load(), network=False) if c.name == "config"]
    assert bad.status == doctor.FAIL and "team.toml is not valid TOML" in bad.detail and "line 2" in bad.detail
    assert bad.fix.startswith("work team edit")


def test_fm_team_edit_repairs_a_team_file_that_does_not_parse(fm_home, tmp_path, monkeypatch):
    from workcard import cli
    from tests.test_studio_assets import LocalControl
    (fm_home / "control" / "team.toml").write_text('prefer = ["codex"\n', encoding="utf-8")
    cfg = config.load()
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, None, LocalControl(cfg)))
    good = tmp_path / "good.toml"
    good.write_text('prefer = ["codex"]\n', encoding="utf-8")
    cli.cmd_team(type("A", (), {"sub": "edit", "file": str(good)})())          # what the doctor's fix line names
    assert config.load().prefer == ["codex"] and not config.load().warnings


# 2026-11-28: host, caps, [control] and [queue] written in team.toml were applied to every machine
MACHINE_KEYS_IN_TEAM = ('host = "WIN-1"\ncaps = ["gpu"]\nvendors = ["codex"]\nprefer = ["codex"]\n'
                        '[slots]\nagent = 4\n[tools]\nblender = "/opt/blender/blender"\n'
                        '[control]\nurl = "https://example.com/other-control.git"\nbranch = "side"\n'
                        '[queue]\nbackend = "file"\npath = "/srv/queue"\n')


def test_machine_only_keys_in_the_team_file_are_ignored_with_a_warning(fm_home):
    import socket
    team = fm_home / "control" / "team.toml"
    team.write_text(MACHINE_KEYS_IN_TEAM, encoding="utf-8")
    cfg = config.load()                                                # a machine with no worker.toml of its own
    assert cfg.host == socket.gethostname() and cfg.caps == []
    assert (cfg.control_url, cfg.control_branch, cfg.queue_backend, cfg.queue_path) == ("", "main", "github", "")
    (said,) = cfg.warnings
    assert said.startswith(f"{team} sets host, caps, [control], [queue]") and "worker.toml" in said and "work team edit" in said
    # the rest of the file applies, and so do the team defaults the docs describe: [slots], [tools], vendors
    assert cfg.prefer == ["codex"] and cfg.vendors == ["codex"] and cfg.slots["agent"] == 4 and "blender" in cfg.tools
    (fm_home / "worker.toml").write_text('host = "renderbox"\ncaps = ["fast-ssd"]\n[queue]\nbackend = "file"\n',
                                         encoding="utf-8")
    cfg = config.load()                                                # the machine's own file still sets them
    assert (cfg.host, cfg.caps, cfg.queue_backend, cfg.queue_path) == ("renderbox", ["fast-ssd"], "file", "")


def test_fm_team_edit_refuses_to_save_machine_only_keys(fm_home, tmp_path, monkeypatch):
    from workcard import cli, studio
    from tests.test_studio_assets import LocalControl
    assert studio.problems({"prefer": ["codex"], "slots": {"agent": 4}, "tools": {}, "vendors": ["codex"]}) == []
    (one,) = studio.problems({"caps": ["gpu"]})
    assert one.startswith("caps cannot be set in team.toml") and "this key describes one machine" in one
    team = fm_home / "control" / "team.toml"
    team.write_text('prefer = ["claude"]\n', encoding="utf-8")
    cfg = config.load()
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, None, LocalControl(cfg)))
    new = tmp_path / "new.toml"
    new.write_text(MACHINE_KEYS_IN_TEAM, encoding="utf-8")
    with pytest.raises(SystemExit, match=r"not saved:\n  host, caps, \[control\], \[queue\] cannot be set in team.toml"):
        cli.cmd_team(type("A", (), {"sub": "edit", "file": str(new)})())
    assert team.read_text(encoding="utf-8") == 'prefer = ["claude"]\n'
    with pytest.raises(SystemExit, match=r"not saved:\n  \[queue\] cannot be set in team.toml"):
        cli.cmd_team_set(type("A", (), {"key": "queue.backend", "value": '"file"'})())
    assert team.read_text(encoding="utf-8") == 'prefer = ["claude"]\n'


def test_doctor_names_machine_only_keys_in_the_team_file(fm_home, monkeypatch):
    (fm_home / "worker.toml").write_text('[queue]\nbackend = "file"\n', encoding="utf-8")
    (fm_home / "control" / "team.toml").write_text('caps = ["gpu"]\n', encoding="utf-8")
    monkeypatch.setattr("workcard.service.status", lambda: {"installed": False, "detail": "not installed"})
    results = doctor.checks(config.load(), network=False)
    assert any(c.name == "config" and c.status == doctor.WARN and "sets caps" in c.detail for c in results)
    assert not any(c.status == doctor.FAIL and "caps" in c.detail for c in results)       # ignored keys are a warning


# 2026-11-28: a bad settings file ended every command in a traceback
def test_an_unknown_key_in_a_repos_entry_is_ignored_with_a_warning(fm_home):
    team = fm_home / "control" / "team.toml"
    team.write_text('[[repos]]\nname = "acme/app"\nbranch = "dev"\n\n[[repos]]\nurl = "https://example.com/x.git"\n\n'
                    '[[repos]]\nname = "acme/tools"\nbase = "trunk"\n', encoding="utf-8")
    cfg = config.load()                                                # was: TypeError from RepoCfg(**r)
    assert [(r.name, r.base) for r in cfg.repos] == [("acme/app", "main"), ("acme/tools", "trunk")]
    key, name = cfg.warnings
    assert str(team) in key and "[[repos]] acme/app" in key and "unknown key(s) branch" in key and "name, url, base" in key
    assert str(team) in name and "has no name" in name
    worker = fm_home / "worker.toml"
    worker.write_text('[[repos]]\nname = "acme/app"\nBase = "dev"\n', encoding="utf-8")   # the machine file is named too
    team.unlink()
    assert any(str(worker) in w and "unknown key(s) Base" in w for w in config.load().warnings)


def test_a_repos_entry_that_is_not_a_table_is_ignored_with_a_warning(fm_home):
    team = fm_home / "control" / "team.toml"
    team.write_text('repos = ["acme/app", {name = "acme/tools"}]\n', encoding="utf-8")
    cfg = config.load()                                                # was: AttributeError in every command
    assert [r.name for r in cfg.repos] == ["acme/tools"]
    (warning,) = cfg.warnings
    assert str(team) in warning and "'acme/app'" in warning and "[[repos]]" in warning and 'name = "owner/repo"' in warning
    team.write_text('repos = "acme/app"\n', encoding="utf-8")
    cfg = config.load()
    assert cfg.repos == [] and len(cfg.warnings) == 1


BROKEN_WORKER ='host = "WIN-1"\n[tools]\nblender = "C:\\Program Files\\Blender\\blender.exe"\n'   # backslashes in "..."


def test_a_worker_toml_that_does_not_parse_ends_a_command_with_one_line(fm_home):
    from workcard import cli
    path = fm_home / "worker.toml"
    path.write_text(BROKEN_WORKER, encoding="utf-8")
    with pytest.raises(config.SettingsError):                          # a ValueError: a running worker's reload keeps its settings
        config.load()
    for argv in (["locks"], ["why", "7"], ["team", "show"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        said = str(e.value.code)                                       # a text: printed to stderr, exit code 1
        assert said.startswith(f"{path} is not valid TOML (") and "line 3, column" in said and "\n" not in said
        assert "work doctor" in said


def test_a_worker_toml_that_does_not_parse_exits_1_without_a_traceback(fm_home):
    import subprocess
    (fm_home / "worker.toml").write_text(BROKEN_WORKER, encoding="utf-8")
    p = subprocess.run([sys.executable, "-m", "workcard", "--home", str(fm_home), "locks"], capture_output=True, text=True)
    assert p.returncode == 1 and "Traceback" not in p.stderr and p.stdout == ""
    assert p.stderr.strip().count("\n") == 0 and "worker.toml is not valid TOML" in p.stderr


def test_doctor_runs_on_a_worker_toml_that_does_not_parse_and_fails_that_check(fm_home, monkeypatch, capsys):
    from workcard import cli
    path = fm_home / "worker.toml"
    path.write_text(BROKEN_WORKER, encoding="utf-8")
    (fm_home / "control" / "team.toml").write_text('[[repos]]\nname = "acme/app"\n', encoding="utf-8")
    monkeypatch.setattr("workcard.service.status", lambda: {"installed": False, "detail": "not installed"})
    cfg = config.load(strict=False)
    assert cfg.unreadable.startswith(f"{path} is not valid TOML") and [r.name for r in cfg.repos] == ["acme/app"]
    (check,) = [c for c in doctor.checks(cfg, network=False) if c.name == "worker config"]
    assert check.status == doctor.FAIL and "line 3, column" in check.detail and str(path) in check.fix
    monkeypatch.setenv("FOREMAN_PLAIN", "1")
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor", "--offline"])
    assert e.value.code == 1 and "[FAIL] worker config" in capsys.readouterr().out


def test_doctor_with_a_broken_worker_toml_adds_no_consequence_failures(fm_home, monkeypatch):
    """2026-11-28: the other checks ran on defaults and added "control repo: not configured" and the like."""
    (fm_home / "worker.toml").write_text(BROKEN_WORKER, encoding="utf-8")
    monkeypatch.setattr("workcard.service.status", lambda: {"installed": False, "detail": "not installed"})
    results = doctor.checks(config.load(strict=False), network=False)
    names = [c.name for c in results]
    assert [c.name for c in results if c.status == doctor.FAIL] == ["worker config"]
    assert not any("not configured" in c.detail for c in results) and "control repo" not in names
    assert names.count("other checks") == 1 and "python" in names and "workcard home" in names
    (skip,) = [c for c in results if c.name == "other checks"]
    assert "skipped" in skip.detail and "worker.toml" in skip.fix


# -- capabilities and detection --------------------------------------------------------------------
@pytest.mark.parametrize("have,need,ok", [
    (["unity-6000.0.23f1"], ["unity-6000"], True), (["unity-6000.0.23f1"], ["unity-6000.0"], True),
    (["unity-6000.0.23f1"], ["unity-2022"], False), (["blender-4.2"], ["blender"], True),
    (["blender-4.2"], ["blender-4"], True), (["blender-4.2"], ["blender-4.3"], False), (["gpu"], ["gpu"], True)])
def test_capability_versions_match_by_prefix(have, need, ok):
    assert has_caps(have, need) is ok


def test_detect_blender_and_unity_installs(tmp_path):
    b = tmp_path / "Blender Foundation"
    for v in ("Blender 3.6", "Blender 4.2"):
        (b / v).mkdir(parents=True)
        (b / v / "blender.exe").write_text("")
    u = tmp_path / "Editor"
    for v in ("2022.3.40f1", "6000.0.23f1"):
        (u / v / "Editor").mkdir(parents=True)
        (u / v / "Editor" / "Unity.exe").write_text("")
    blender = detect.find_blender([b])
    unity = detect.find_unity([u])
    assert set(blender) == {"blender-3.6", "blender-4.2", "blender"} and "4.2" in blender["blender"]
    assert set(unity) == {"unity-2022.3.40f1", "unity-6000.0.23f1", "unity"} and "6000.0.23f1" in unity["unity"]


def test_sync_folder_detection(tmp_path):
    roots = [(tmp_path / "OneDrive - Contoso", "OneDrive")]
    assert detect.synced_folder(tmp_path / "OneDrive - Contoso" / "dev", roots) == "OneDrive"
    assert detect.synced_folder(tmp_path / "dev" / "OneDrive-named-folder", roots) is None


def test_job_gets_the_requested_editor(tmp_path):
    from tests.test_safety import offline_worker
    w, _ = offline_worker(tmp_path, tools={"unity": "U6", "unity-6000.0.23f1": "U6", "unity-2022.3.40f1": "U22"})
    card = TaskCard(type="job", goal="play test the marsh zone", requires={"caps": ["unity-2022"]},
                    job={"runner": "unity", "args": {}})
    assert w._tools_for(card)["unity"] == "U22"


# -- least-privilege permissions for Claude runs -----------------------------------------------------
def test_claude_run_allows_exactly_its_acceptance_commands():
    rules = ClaudeAdapter.allowed_tools({"acceptance": [{"cmd": "pytest tests/test_zone.py"}, {"cmd": "npm test"},
                                                        {"cmd": 'python -c "print(1)"'}]}, windows=False)
    own = [f"Bash({launcher} {cmd}:*)" for launcher in ("work", "workcard", "fm", "python -m workcard", "python -m foreman")
           for cmd in ("budget", "checkpoint", "note", "done", "ask", "verdict", "triage", "director", "measure")]
    assert rules == [*own,                        # what a run reports with: never `work:*` (2026-12-13, test_in_run_guard)
                     "Bash(pytest tests/test_zone.py)", "Bash(npm test)",
                     *FOREMAN_MCP_TOOLS]          # plus the run's own report tools (they are not commands)


# -- background service and pause --------------------------------------------------------------------
@pytest.mark.parametrize("system", ["Windows", "Darwin", "Linux"])
def test_service_definitions(system, fm_home):
    p = service.plan(system)
    text = json.dumps(p)
    assert "--supervise" in text and "--home" in text and "worker" in text
    if system == "Windows":
        assert p["commands"][0][:2] == ["schtasks", "/Create"] and "/XML" in p["commands"][0] and "LogonTrigger" in text
    else:
        assert len(p["files"]) == 1 and p["commands"]


def test_pause_stops_claiming(tmp_path):
    from tests.test_safety import offline_worker

    class Ctl:
        root = tmp_path / "control"

        def refresh(self): pass
        def claims(self): return []
        def spend(self): return {}
        def spend_usd_month(self): return {}

    w, q = offline_worker(tmp_path)
    w.control = Ctl()
    (w.cfg.home).mkdir(parents=True, exist_ok=True)
    (w.cfg.home / "PAUSED").write_text("x")
    assert w.paused and w.tick() == 0


# -- doctor --------------------------------------------------------------------------------------------
def test_doctor_reports_problems_with_fixes(fm_home, monkeypatch):
    (fm_home / "worker.toml").write_text('vendors = ["claude-api"]\n[queue]\nbackend = "file"\n'
                                         '[adapters.claude-api]\nkind = "claude"\ncommand = "' + PY + '"\n'
                                         'env_from = { ANTHROPIC_API_KEY = "FOREMAN_TEST_MISSING_KEY" }\n'
                                         '[tools]\nblender = "C:/nope/blender.exe"\n', encoding="utf-8")
    monkeypatch.delenv("FOREMAN_TEST_MISSING_KEY", raising=False)
    monkeypatch.setattr("workcard.service.status", lambda: {"installed": False, "detail": "not installed"})   # no real scheduler
    results = {c.name: c for c in doctor.checks(config.load(), network=False)}
    assert results["worker config"].status == doctor.OK
    assert results["control repo"].status == doctor.FAIL and "work setup" in results["control repo"].fix
    assert results["vendor claude-api"].status == doctor.FAIL and "FOREMAN_TEST_MISSING_KEY" in results["vendor claude-api"].detail
    assert results["tool blender"].status == doctor.FAIL
    assert "[FAIL]" in doctor.render(list(results.values()))


# -- setup: the team file ----------------------------------------------------------------------------------
class TeamFileControl:
    """The part of ControlRepo that setup.ensure_team_file uses, without git."""

    def __init__(self, root):
        self.root = root

    def transact(self, change, message):
        change(self.root)


def test_a_new_team_file_lists_the_person_who_ran_setup_as_reviewer(tmp_path):
    # 2026-11-28: a new team.toml named no reviewer, so the first `work accept` refused with "no reviewers configured"
    import tomllib
    from workcard.setup import ensure_team_file
    out = []
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], ["acme/app"], out.append, login="alice")
    text = (tmp_path / "team.toml").read_text(encoding="utf-8")
    assert tomllib.loads(text)["reviewers"] == ["alice"]             # top level: above the first table
    assert any("alice is its reviewer" in line for line in out)
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], ["acme/app"], out.append, login="bob")
    assert (tmp_path / "team.toml").read_text(encoding="utf-8") == text   # an existing file keeps its reviewers


def test_a_new_team_file_without_a_login_says_what_to_add(tmp_path):
    import tomllib
    from workcard.setup import ensure_team_file
    out = []
    ensure_team_file(TeamFileControl(tmp_path), ["claude"], [], out.append, login=None)
    text = (tmp_path / "team.toml").read_text(encoding="utf-8")
    assert "reviewers" not in tomllib.loads(text) and '# reviewers = ["<your GitHub login>"]' in text
    said = "\n".join(out)
    assert "nobody can work accept yet" in said and "work team edit" in said and 'reviewers = ["<your GitHub login>"]' in said


def test_the_reviewer_is_who_fm_accept_will_see(monkeypatch):
    from workcard import setup as setup_mod
    from workcard.accept import identity
    monkeypatch.setenv("FOREMAN_USER", "alice")
    file_queue = config.Config(home=Path("."), queue_backend="file")
    assert setup_mod.reviewer_login(file_queue) == identity(file_queue) == "alice"
    github = config.Config(home=Path("."), queue_backend="github")
    monkeypatch.setattr(setup_mod, "gh_login", lambda: "octo-cat")
    assert setup_mod.reviewer_login(github) == "octo-cat"            # never FOREMAN_USER: work accept does not read it there
    for not_a_login in (None, '{"message": "Bad credentials"}'):
        monkeypatch.setattr(setup_mod, "gh_login", lambda v=not_a_login: v)
        assert setup_mod.reviewer_login(github) is None


# -- setup: the control repo -------------------------------------------------------------------------------
class FakeGh:
    """Stands in for setup.run: `gh repo view` finds nothing, and every call is kept."""

    def __init__(self, may_create: bool):
        self.calls, self.may_create = [], may_create

    def __call__(self, cmd, **kw):
        import subprocess
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "repo", "create"]:
            assert self.may_create, "the control repo was created without being asked for"
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Could not resolve to a Repository")


def test_setup_yes_refuses_a_control_repo_that_does_not_exist(fm_home, monkeypatch):
    # 2026-11-28: `work setup --yes --control acme/foreman-contrl` (a typo) on a joining machine made a new private repo
    from workcard import setup as setup_mod
    gh = FakeGh(may_create=False)
    monkeypatch.setattr(setup_mod, "run", gh)
    out = []
    rc = setup_mod.setup(control="acme/foreman-contrl", yes=True, integrate=False, service=False, say=out.append)
    said = "\n".join(out)
    assert rc == 1 and "acme/foreman-contrl does not exist" in said and "--create-control" in said
    assert gh.calls == [["gh", "repo", "view", "acme/foreman-contrl", "--json", "name"]]
    assert not (fm_home / "worker.toml").exists()                    # it stopped before it wrote anything


def test_create_control_creates_the_repo_without_a_question(monkeypatch):
    from workcard import setup as setup_mod

    def never(question):
        raise AssertionError(f"asked: {question}")
    for yes in (True, False):
        gh = FakeGh(may_create=True)
        monkeypatch.setattr(setup_mod, "run", gh)
        out = []
        assert setup_mod.ensure_github_repo("acme/foreman-control", never, out.append, yes=yes, create=True)
        assert gh.calls[-1][:5] == ["gh", "repo", "create", "acme/foreman-control", "--private"]
        assert out == ["  created private repo acme/foreman-control"]


def test_without_yes_setup_still_asks_before_creating_the_control_repo(monkeypatch):
    from workcard import setup as setup_mod
    asked = []
    gh = FakeGh(may_create=False)
    monkeypatch.setattr(setup_mod, "run", gh)
    assert not setup_mod.ensure_github_repo("acme/foreman-control", lambda q: asked.append(q) or False, lambda m: None)
    assert asked == ["Control repo acme/foreman-control does not exist. Create it as a PRIVATE repo?"]
    gh.may_create = True
    assert setup_mod.ensure_github_repo("acme/foreman-control", lambda q: True, lambda m: None)


def test_fm_setup_passes_create_control_through(monkeypatch):
    from workcard import cli
    got = {}
    monkeypatch.setattr("workcard.setup.setup", lambda **kw: got.update(kw) or 0)
    for argv, want in ((["setup", "--yes", "--control", "acme/foreman-control", "--create-control"], True),
                       (["setup", "--yes", "--control", "acme/foreman-control"], False),
                       (["init", "--control", "acme/foreman-control", "--create-control"], True)):
        a = cli.build_parser().parse_args(argv)
        with pytest.raises(SystemExit):
            a.fn(a)
        assert got["create_control"] is want and got["yes"] is True


# -- setup: an existing worker.toml ------------------------------------------------------------------------
# 2026-11-28: setup wrote worker.toml again from its template and dropped everything added by hand
HAND_EDITED = '''\
# This machine only. Tuned by hand: do not lose this.
host = "WIN-1"
vendors = ["claude", "claude-api"]   # the API vendor was added by hand
caps = ["fast-ssd"]

[slots]
agent = 6                             # six agents: this box has 64 GB
job = 2

[tools]
blender = "E:/Blender/blender.exe"    # not where setup looks

[adapters.claude-api]
kind = "claude"
command = "claude"

[control]
url = "https://github.com/acme/foreman-control.git"

[queue]
backend = "github"
path = ""
'''
CONTROL_URL = "https://github.com/acme/foreman-control.git"
FOUND = {"vendors": ["claude", "codex"], "tools": {"blender-4.2": "C:\\Program Files\\Blender\\blender.exe"},
         "caps": ["blender-4.2", "gpu"]}
NOTHING_NEW = {"vendors": ["claude"], "tools": {}, "caps": []}


def worker_file(fm_home, text=HAND_EDITED):
    path = fm_home / "worker.toml"
    path.write_text(text, encoding="utf-8")
    return path, config.load()


def test_setup_keeps_an_existing_worker_toml_and_adds_what_it_found(fm_home):
    import tomllib
    from workcard.setup import update_worker_toml
    path, loaded = worker_file(fm_home)
    out = []
    update_worker_toml(path, None, FOUND, CONTROL_URL, "github", "", loaded, out.append)
    text = path.read_text(encoding="utf-8")
    kept = iter(text.split("\n"))
    changed = ("vendors = ", "caps = ")
    assert all(line in kept for line in HAND_EDITED.split("\n") if not line.startswith(changed))   # every line, in order
    now = tomllib.loads(text)
    assert now["vendors"] == ["claude", "claude-api", "codex"] and "# the API vendor was added by hand" in text
    assert now["caps"] == ["fast-ssd", "blender-4.2", "gpu"]
    assert now["tools"] == {"blender": "E:/Blender/blender.exe", "blender-4.2": "C:/Program Files/Blender/blender.exe"}
    assert now["slots"] == {"agent": 6, "job": 2} and now["adapters"]["claude-api"]["kind"] == "claude"
    assert now["host"] == "WIN-1" and now["control"]["url"] == CONTROL_URL
    assert (fm_home / "worker.toml.bak").read_text(encoding="utf-8") == HAND_EDITED    # the file as it was
    said = "\n".join(out)
    assert "vendors: added codex" in said and "caps: added blender-4.2, gpu" in said and "[tools]: added blender-4.2" in said
    assert len(out) == 4 and "updated" in out[0]                     # one line per change, after the line naming the file


def test_setup_says_when_it_kept_worker_toml_as_it_is(fm_home):
    from workcard.setup import update_worker_toml
    path, loaded = worker_file(fm_home)
    out = []
    update_worker_toml(path, None, NOTHING_NEW, CONTROL_URL, "github", "", loaded, out.append)
    assert out == [f"  kept {path} as it is"]
    assert path.read_text(encoding="utf-8") == HAND_EDITED and not (fm_home / "worker.toml.bak").exists()


def test_setup_changes_host_control_and_queue_only_when_told(fm_home):
    import tomllib
    from workcard.setup import update_worker_toml
    path, loaded = worker_file(fm_home)
    out = []
    update_worker_toml(path, "WIN-2", NOTHING_NEW, "D:\\teams\\control.git", "file", "D:\\teams\\queue", loaded, out.append)
    text = path.read_text(encoding="utf-8")
    now, was = tomllib.loads(text), tomllib.loads(HAND_EDITED)
    assert now["host"] == "WIN-2" and now["control"] == {"url": "D:/teams/control.git"}
    assert now["queue"] == {"backend": "file", "path": "D:/teams/queue"}
    for key in ("vendors", "caps", "slots", "tools", "adapters"):
        assert now[key] == was[key]
    assert text.startswith("# This machine only. Tuned by hand: do not lose this.\n") and len(out) == 5


def test_setup_names_the_line_it_could_not_place_in_worker_toml(fm_home):
    import tomllib
    from workcard.setup import update_worker_toml
    hand = HAND_EDITED.replace('vendors = ["claude", "claude-api"]   # the API vendor was added by hand',
                               'vendors = [\n  "claude",       # subscription\n  "claude-api",   # API credits\n]')
    path, loaded = worker_file(fm_home, hand)
    out = []
    update_worker_toml(path, None, FOUND, CONTROL_URL, "github", "", loaded, out.append)
    text = path.read_text(encoding="utf-8")
    assert '"claude",       # subscription' in text and tomllib.loads(text)["vendors"] == ["claude", "claude-api"]
    assert "not changed" in out[0] and 'vendors = ["claude", "claude-api", "codex"]' in out[0]
    assert tomllib.loads(text)["caps"] == ["fast-ssd", "blender-4.2", "gpu"]          # the other additions are made


def test_setup_fills_a_worker_toml_that_has_only_tables(fm_home):
    import tomllib
    from workcard.setup import update_worker_toml
    hand = '# hand-made\n\n# how much runs here\n[slots]\nagent = 4\n'
    path, loaded = worker_file(fm_home, hand)
    update_worker_toml(path, "WIN-1", FOUND, CONTROL_URL, "github", "", loaded, lambda m: None)
    text = path.read_text(encoding="utf-8")
    now = tomllib.loads(text)
    assert now["host"] == "WIN-1" and now["vendors"] == ["claude", "codex"] and now["caps"] == ["blender-4.2", "gpu"]
    assert now["slots"] == {"agent": 4} and now["control"]["url"] == CONTROL_URL and "blender-4.2" in now["tools"]
    assert text.index('host = "WIN-1"') < text.index("# how much runs here") < text.index("[slots]")


def test_setup_does_not_overwrite_a_worker_toml_that_does_not_parse(fm_home, monkeypatch):
    from workcard import setup as setup_mod
    broken = 'host = "WIN-1"\nvendors = ["claude"\n[slots]\nagent = 6\n'
    (fm_home / "worker.toml").write_text(broken, encoding="utf-8")
    monkeypatch.setattr(setup_mod, "detect_machine", lambda say: pytest.fail("setup went on"))
    out = []
    rc = setup_mod.setup(control=str(fm_home / "control.git"), yes=True, integrate=False, service=False,
                         queue="file", say=out.append)
    said = "\n".join(out)
    assert rc == 1 and "worker.toml is not valid TOML" in said and "line 3" in said and "does not overwrite" in said
    assert (fm_home / "worker.toml").read_text(encoding="utf-8") == broken and not (fm_home / "worker.toml.bak").exists()


@pytest.mark.slow
def test_setup_again_keeps_hand_edits_to_worker_toml(env, tmp_path, monkeypatch):
    from workcard.setup import setup
    qdir = str(tmp_path / "queue")
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "laptop1"))
    kw = dict(control=env.control, yes=True, integrate=False, service=False, queue="file", queue_path=qdir)
    setup(repos=["acme/app"], host="laptop1", say=lambda m: None, **kw)
    path = tmp_path / "laptop1" / "worker.toml"
    by_hand = (path.read_text(encoding="utf-8").replace("agent = 2", "agent = 6")
               + '\n[adapters.mine]   # added by hand\ncommand = "mine"\n')
    path.write_text(by_hand, encoding="utf-8")
    out = []
    setup(say=out.append, **kw)
    assert path.read_text(encoding="utf-8") == by_hand and f"  kept {path} as it is" in out
    cfg = config.load()
    assert cfg.slots["agent"] == 6 and cfg.adapters["mine"] == {"command": "mine"} and cfg.host == "laptop1"


@pytest.mark.slow
def test_setup_again_without_queue_keeps_the_machines_queue(env, tmp_path, monkeypatch):
    """2026-11-28: --queue defaulted to github in the parser, so a plain `work setup` switched a file-queue machine."""
    from workcard.setup import setup
    qdir = str(tmp_path / "queue")
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "laptop1"))
    kw = dict(control=env.control, yes=True, integrate=False, service=False)
    setup(repos=["acme/app"], host="laptop1", say=lambda m: None, queue="file", queue_path=qdir, **kw)
    path = tmp_path / "laptop1" / "worker.toml"
    before = path.read_text(encoding="utf-8")
    out = []
    setup(say=out.append, **kw)                                       # no queue given
    assert path.read_text(encoding="utf-8") == before and f"  kept {path} as it is" in out
    assert config.load().queue_backend == "file"
    out = []
    setup(say=out.append, queue="github", **kw)                       # asked for on purpose: still switches, and says so
    assert config.load().queue_backend == "github" and '[queue] backend: "github"' in "\n".join(out)


def test_setup_and_init_leave_queue_unset_unless_given():
    from workcard.cli import build_parser
    for cmd in ("setup", "init"):
        a = build_parser().parse_args([cmd, "--control", "acme/c"])
        assert a.queue is None and a.queue_path is None


# -- setup and demo (real git: slow) -----------------------------------------------------------------------
@pytest.mark.slow
def test_setup_first_machine_then_second_machine(env, tmp_path, monkeypatch):
    from workcard.setup import setup
    out = []
    qdir = str(tmp_path / "queue")
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "laptop1"))
    monkeypatch.setenv("FOREMAN_USER", "alice")
    rc = setup(control=env.control, repos=["acme/app"], host="laptop1", yes=True, integrate=False,
               service=False, queue="file", queue_path=qdir, say=out.append)
    cfg1 = config.load()
    assert cfg1.source and cfg1.team_path.exists() and [r.name for r in cfg1.repos] == ["acme/app"]
    assert cfg1.reviewers == ["alice"]                               # the person who ran setup may accept
    assert "Health check" in "\n".join(out) and rc in (0, 1)

    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "laptop2"))
    setup(control=env.control, host="laptop2", yes=True, integrate=False, service=False,
          queue="file", queue_path=qdir, say=out.append)
    cfg2 = config.load()
    assert cfg2.host == "laptop2" and [r.name for r in cfg2.repos] == ["acme/app"]   # from team.toml


@pytest.mark.slow
def test_demo_runs_the_whole_flow():
    from workcard.demo import run_demo
    summary = run_demo(say=lambda m: None)
    assert summary["prs"] == 3
    assert summary["locked_waiting"] == "ready" and summary["playtest"] == "blocked"
    states = list(summary["states"].values())
    assert states.count("accepted") == 3 and states.count("done") == 1     # 3 leaves accepted, the epic done

"""2026-11-09, work update on both laptops: uv failed with 'failed to remove directory ...\\uv\\tools\\foreman\\Scripts:
access denied' because the worker, fm.exe and the apps' `work mcp` servers still held files; a second run left PAUSED
behind with the OLD version installed ('No module named foreman.resource' after a half-done install) and nothing said
so, and `work status` on the other laptop showed only PAUSED, not which version each machine ran."""
import json
import sys
from pathlib import Path

import pytest

from workcard import board, cli, doctor, service, update
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.util import iso
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

INSTALL = ["uv", "tool", "install", "--force", "--reinstall", "--refresh", "foreman[managed] @ git+https://x/y"]
TOOL = r"C:\Users\x\AppData\Roaming\uv\tools\foreman"


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


# -- (a) the script stops the task and every process in the tool folder, and waits for them, before installing ----------
def test_windows_script_ends_the_task_stops_the_folders_processes_and_waits_before_installing():
    _, text = update.script(Path("C:/x"), 4242, INSTALL, "Windows", tool=TOOL)
    stop = text.index("schtasks /End /TN 'Workcard Worker'")
    assert text.index("Get-Process -Id 4242") < stop                            # the caller first, it holds the folder too
    assert "$tool = '" + TOOL + "'.TrimEnd('\\') + '\\'" in text            # with its separator: not a sibling foreman-x
    assert "ExecutablePath.StartsWith($tool" in text and '-like "*$tool*"' in text
    assert f"$env:FOREMAN_HOME = {update._ps_quote(Path('C:/x'))}" in text  # work --home X update checks and clears in X
    assert "'*-m foreman*'" in text and "'*fm.exe*'" in text                    # the worker, the apps' servers, the launcher
    wait = text.index(f"AddSeconds({update.HOLDERS_WAIT_S})")
    # (2026-11-26: the functions above the main part stop holders too, before a further try of the installer)
    assert stop < text.index("Stop-Process", stop) < wait < text.index("== installing") < text.index("uv tool install", wait)
    assert "still holding the tool folder after 60s" in text                   # bounded, and says who is left


def test_sh_script_stops_the_service_and_the_folders_processes_and_waits_before_installing():
    _, text = update.script(Path("/home/x/.foreman"), 4242, INSTALL, "Linux", tool="/home/x/.local/share/uv/tools/foreman")
    stop = text.index("systemctl --user stop workcard-worker.service")
    assert text.index("kill -0 4242") < stop < text.index("for p in $(holders)", stop)
    assert "pgrep -f -- '-m foreman'" in text and "tool='/home/x/.local/share/uv/tools/foreman'; tool=\"${tool%/}/\"" in text
    assert 'pgrep -f -- "$tool"' in text
    home = update._sh_quote(Path('/home/x/.foreman'))
    assert f"export WORKCARD_HOME={home} FOREMAN_HOME={home}" in text
    assert stop < text.index(f"seq {update.HOLDERS_WAIT_S}") < text.index("uv tool install", stop)
    assert "still holding the tool folder" in text


def test_service_start_commands_match_the_stop_commands():
    assert update.service_start_command("Windows") == ["schtasks", "/Run", "/TN", "Workcard Worker"]
    assert update.service_start_command("Linux") == ["systemctl", "--user", "start", "workcard-worker.service"]


# -- (b) the script checks the new install, always removes PAUSED, and leaves UPDATE-FAILED on failure ------------------
@pytest.mark.parametrize("system", ["Windows", "Linux"])
@pytest.mark.parametrize("follow", [False, True])
def test_script_checks_the_install_against_the_expected_commit_and_clears_paused_on_every_path(system, follow):
    _, text = update.script(Path("C:/x"), 1, INSTALL, system, follow=follow, expect="abc1234567", previous="0123456789", tool=TOOL)
    check = text.index("workcard update --check --expect-commit abc1234567 --previous-commit 0123456789")
    start = text.index("== installing")           # (2026-11-26: the failure functions above it name both commands)
    assert text.index("uv tool install", start) < check < text.index("work worker install", start)   # checked before it is resumed
    assert "UPDATE-FAILED" in text and "work update again" in text              # the marker work status and work doctor show
    assert "work is not on PATH after the install" in text                      # a broken launcher is a failure, not a pass
    if system == "Windows":
        assert "$LASTEXITCODE = 1" in text                                    # a missing work cannot inherit uv's exit 0
        assert text.count("Remove-Item -Force $paused") == 2                  # in Fail and at the end
        assert text.index("Remove-Item -Force $paused") < text.index("exit 1")
        assert "schtasks /Run /TN 'Workcard Worker'" in text                   # the old worker is started again on failure
    else:
        assert text.count('rm -f "$paused"') == 2
        assert text.index('rm -f "$paused"') < text.index("exit 1")
        assert "systemctl --user start workcard-worker.service" in text
    assert "the worker stays paused" not in text


def test_script_without_a_known_commit_still_runs_the_check():
    _, text = update.script(Path("C:/x"), 1, INSTALL, "Windows", tool=TOOL)
    assert "workcard update --check 2>&1" in text and "--expect-commit" not in text


def test_check_install_writes_the_marker_with_the_reason_and_clears_it_on_success(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "abc1234567"})
    monkeypatch.setattr(update, "KEY_MODULES", ("workcard", "workcard.no_such_module_2026_11_09"))
    assert update.check_install(tmp_path, expect="abc1234567", say=said.append) == 1
    marker = (tmp_path / "UPDATE-FAILED").read_text()
    assert "No module named" in marker and "workcard.no_such_module_2026_11_09" in marker   # the partial-install symptom
    assert str(tmp_path / "update.log") in marker and "work update again" in marker
    assert update.update_failed(tmp_path).startswith("work update failed ") and "No module named" in update.update_failed(tmp_path)
    monkeypatch.setattr(update, "KEY_MODULES", ("workcard", "workcard.resources"))
    said.clear()
    assert update.check_install(tmp_path, expect="fedcba9876", say=said.append) == 1
    assert "installed commit abc1234 is not the expected fedcba9" in (tmp_path / "UPDATE-FAILED").read_text()
    assert update.check_install(tmp_path, expect="abc1234", previous="0000000", say=said.append) == 0
    assert not (tmp_path / "UPDATE-FAILED").exists() and update.update_failed(tmp_path) is None
    assert said[-1] == "install check ok: workcard 0.1.0 at abc1234"
    assert update.check_install(tmp_path, previous="abc1234567", say=said.append) == 0
    assert "the same commit as before" in said[-1]                           # honest when nothing changed


def test_check_install_with_an_expected_commit_refuses_an_install_that_records_none(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": None})
    assert update.check_install(tmp_path, expect="abc1234567", say=lambda m: None) == 1
    assert "records no commit" in (tmp_path / "UPDATE-FAILED").read_text()


def test_expected_commit_comes_from_ls_remote_on_the_sources_ref(monkeypatch):
    assert update.source_ref("foreman[managed] @ git+https://github.com/o/r@main") == ("https://github.com/o/r", "main")
    assert update.source_ref("foreman @ git+https://github.com/o/r") == ("https://github.com/o/r", "HEAD")
    assert update.source_ref("foreman") is None and update.expected_commit("foreman") is None
    # an ssh source has an `@` in its user part; only the one after the last `/` is the ref (review of #48)
    assert update.source_ref("foreman @ git+ssh://git@github.com/o/r@main") == ("ssh://git@github.com/o/r", "main")
    assert update.source_ref("foreman @ git+ssh://git@github.com/o/r.git") == ("ssh://git@github.com/o/r.git", "HEAD")
    assert update.source_ref("foreman @ git+https://github.com/o/r@v1.2#egg=foreman") == ("https://github.com/o/r", "v1.2")
    ran = []
    monkeypatch.setattr(update, "run", lambda cmd, **kw: ran.append(cmd) or type("P", (), {
        "returncode": 0, "stdout": "1111111111111111111111111111111111111111\tHEAD\n"
                                   "2222222222222222222222222222222222222222\trefs/heads/main\n", "stderr": ""})())
    assert update.expected_commit("foreman @ git+https://github.com/o/r@main") == "2" * 40
    assert ran[0][:3] == ["git", "ls-remote", "https://github.com/o/r"]
    assert update.expected_commit("foreman @ git+https://github.com/o/r") == "1" * 40


def test_fm_update_check_is_a_subcommand_the_script_can_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "abc1234567"})
    (tmp_path / "UPDATE-FAILED").write_text("work update failed earlier\n")
    with pytest.raises(SystemExit) as e:
        cli.main(["update", "--check", "--expect-commit", "abc1234"])
    assert e.value.code == 0 and not (tmp_path / "UPDATE-FAILED").exists()
    assert "install check ok" in capsys.readouterr().out


def test_update_pauses_with_a_reason_and_a_time_and_hands_the_expected_commit_to_the_script(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": "foreman @ git+https://x/y@main"})
    cfg.home.mkdir()

    class Ctl:
        root = tmp_path / "home" / "control"

        def refresh(self):
            pass

        def _active_claims(self, root):
            return []
    ran = []
    monkeypatch.setattr(update, "run", lambda cmd, **kw: ran.append(cmd) or type("P", (), {
        "returncode": 0, "stdout": "abc1234567890\trefs/heads/main\n", "stderr": ""})())
    monkeypatch.setattr(update.subprocess, "Popen", lambda *a, **kw: None)
    # update.subprocess is the global module: on Windows service.registered() asks Task Scheduler through it, so stub
    # that query too (elsewhere registered() only looks for files)
    monkeypatch.setattr(service, "task_registered", lambda name=service.TASK_NAME: False)
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "0123456789abc"})
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/" + n)
    out = []
    assert update.update(cfg, Ctl(), say=out.append, sleep=lambda s: None) == 0
    assert update.pause_reason(cfg.home).startswith("paused for work update since 20")
    assert ran[0][0] in ("schtasks", "launchctl", "systemctl") and ran[1][:2] == ["git", "ls-remote"]   # stop, then resolve
    text = next(cfg.home.glob("update.*")).read_text()
    assert "--expect-commit abc1234567890" in text and "--previous-commit 0123456789abc" in text
    assert any("expecting commit abc1234" in line for line in out)


# -- (c) work status shows each worker's version, why it is paused and a failed update -------------------------------------
def test_heartbeat_carries_the_version_the_pause_reason_and_a_failed_update(world, monkeypatch):
    cfg, q, ctl, w = world
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "abc1234567"})
    w.heartbeat()
    hb = json.loads((ctl.root / "workers" / "lap1.json").read_text())
    assert hb["version"] == "0.1.0" and hb["commit"] == "abc1234567"
    assert hb["paused"] is False and hb["paused_reason"] is None and hb["update_failed"] is None
    (cfg.home / "PAUSED").write_text("paused for work update since 2026-11-09T10:00:00+00:00\n")
    update.write_failed(cfg.home, "install exited 2")
    w.heartbeat()
    hb = json.loads((ctl.root / "workers" / "lap1.json").read_text())
    assert hb["paused"] is True and hb["paused_reason"] == "paused for work update since 2026-11-09T10:00:00+00:00"
    assert hb["update_failed"].startswith("work update failed ") and hb["update_failed"].endswith(": install exited 2")


def test_status_shows_each_workers_version_pause_reason_and_failed_update(world, monkeypatch):
    cfg, q, ctl, w = world
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "abc1234567"})
    w.heartbeat()
    (ctl.root / "workers" / "lap2.json").write_text(json.dumps({
        "host": "lap2", "heartbeat": iso(), "vendors": ["claude"], "running": [], "caps": [], "load": {"cpu_percent": 3},
        "version": "0.1.0", "commit": "fedcba9876543", "paused": True,
        "paused_reason": "paused for work update since 2026-11-09T10:00:00+00:00",
        "update_failed": "work update failed 2026-11-09T10:05:00+00:00: install exited 2"}))
    lines = board.status_lines(cfg, q, ctl)
    lap1 = next(l for l in lines if l.strip().startswith("lap1"))
    lap2 = next(l for l in lines if l.strip().startswith("lap2"))
    assert "workcard 0.1.0@abc1234" in lap1 and "PAUSED" not in lap1
    assert "workcard 0.1.0@fedcba9" in lap2
    assert "PAUSED here: paused for work update since 2026-11-09T10:00:00+00:00 (work worker resume)" in lap2
    assert "UPDATE FAILED: work update failed 2026-11-09T10:05:00+00:00: install exited 2" in lap2
    assert not any("UPDATE FAILED on this machine" in l for l in lines)
    update.write_failed(cfg.home, "install exited 2")                        # the local marker shows even with no worker up
    lines = board.status_lines(cfg, q, ctl)
    assert any(l.strip().startswith("UPDATE FAILED on this machine: work update failed") and "update.log" in l for l in lines)


def test_a_plain_pause_renders_as_before():
    assert board.worker_flags({"paused": True, "paused_reason": "paused"}) == "  PAUSED here (work worker resume)"
    assert board.worker_flags({"paused": True}) == "  PAUSED here (work worker resume)"
    assert board.worker_flags({"version": "0.1.0"}) == "  workcard 0.1.0"
    assert board.worker_flags({}) == ""


def test_the_doctor_shouts_about_a_failed_update_and_says_why_the_worker_is_paused(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home")
    cfg.home.mkdir()
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "abc1234567"})
    results = {c.name: c for c in doctor.checks(cfg, network=False)}
    assert results["workcard version"].status == doctor.OK and results["workcard version"].detail == "workcard 0.1.0 at commit abc1234"
    assert "update" not in results and "paused" not in results
    update.write_failed(cfg.home, "install exited 2")
    (cfg.home / "PAUSED").write_text("paused for work update since 2026-11-09T10:00:00+00:00\n")
    results = {c.name: c for c in doctor.checks(cfg, network=False)}
    assert results["update"].status == doctor.FAIL and "install exited 2" in results["update"].detail
    assert "update.log" in results["update"].fix and "work update" in results["update"].fix
    assert results["paused"].detail == "this worker is paused: paused for work update since 2026-11-09T10:00:00+00:00"


def test_fm_version_names_the_install_commit(monkeypatch, capsys):
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": "abc1234567"})
    assert update.version_line() == "workcard 0.1.0 (abc1234)"
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == "workcard 0.1.0 (abc1234)"
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": None})
    assert update.version_line() == "workcard 0.1.0"


def test_install_info_reads_the_commit_pip_recorded(monkeypatch):
    import importlib.metadata as md

    class Dist:
        def read_text(self, name):
            assert name == "direct_url.json"
            return json.dumps({"url": "https://github.com/o/r", "vcs_info": {"vcs": "git", "commit_id": "abc1234567"}})
    monkeypatch.setattr(md, "distribution", lambda name: Dist())
    assert update.install_info()["commit"] == "abc1234567"
    monkeypatch.setattr(md, "distribution", lambda name: (_ for _ in ()).throw(md.PackageNotFoundError(name)))
    assert update.install_info()["commit"] is None

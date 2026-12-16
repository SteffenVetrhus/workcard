"""Run the worker in the background at login, so nobody has to keep a terminal open.

  Windows  Task Scheduler task "Workcard Worker" (at logon, windowless via pythonw, keeps running on battery and
           past Task Scheduler's default 3-day limit, started again when it fails; defined in XML because schtasks
           has no flags for those). It does not start at boot: see task_xml.
  macOS    ~/Library/LaunchAgents/com.workcard.worker.plist (launchd, restarts on exit)
  Linux    ~/.config/systemd/user/workcard-worker.service (systemd --user, restarts on failure)

Every variant runs `python -m workcard worker start --supervise`, which restarts the worker loop
after a crash. Logs go to <home>/worker.log.

Before the rename the three were "Foreman Worker", com.foreman.worker and foreman-worker.service, running
`python -m foreman`. `install` removes such a registration before it makes the new one (two would start two
supervisors), `uninstall` removes both, and `status` and the update script find either (registered).
"""
from __future__ import annotations

import getpass
import os
import platform
import sys
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from .config import home
from .util import run

TASK_NAME = "Workcard Worker"
LAUNCHD_LABEL = "com.workcard.worker"
SYSTEMD_UNIT = "workcard-worker.service"
# the names a machine set up before the rename registered
OLD_TASK_NAME = "Foreman Worker"
OLD_LAUNCHD_LABEL = "com.foreman.worker"
OLD_SYSTEMD_UNIT = "foreman-worker.service"
RESTART_INTERVAL = "PT5M"       # Task Scheduler: start a failed worker task again after this long ...
RESTART_COUNT = 100             # ... at most this many times in a row


def _python(windowless: bool) -> str:
    exe = Path(sys.executable)
    if windowless and exe.name.lower() == "python.exe" and (exe.parent / "pythonw.exe").exists():
        exe = exe.parent / "pythonw.exe"
    return str(exe)


def _quote(arg: str) -> str:
    return f'"{arg}"' if " " in arg else arg


def _windows_user() -> str:
    user = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if domain else user


def task_xml(command: str, arguments: str, user: str) -> str:
    """The Task Scheduler definition. A worker on a laptop must survive being unplugged, and it runs for weeks.

    2026-11-26, restart: `--supervise` starts a crashed worker again, but nothing started a dead supervisor again
    (the task had RestartCount 0), so one killed process meant no worker until the next logon. RestartOnFailure asks
    Task Scheduler to start the task again every RESTART_INTERVAL, up to RESTART_COUNT times. An update ends the
    task on purpose (`schtasks /End`) and holds update.lock while it installs, so a start in that window does
    nothing (updatelock.py).

    2026-11-26, no start at boot: the trigger stays "at logon" on purpose. A boot trigger runs before anyone is
    logged on, and a task can only run then with LogonType Password (Task Scheduler stores the account's password)
    or S4U (no password, but no access to the user's saved credentials or the network as that user, so git, gh and
    the agents' logins all fail, and Unity or Blender get no desktop). With the InteractiveToken this task uses, a
    boot trigger never starts anything. A machine that must come back by itself after a Windows Update restart
    needs automatic logon for this account (an owner setting, outside Workcard); the other machines send the
    "has gone silent" notice (notify.silent_events) meanwhile."""
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Workcard worker</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure><Interval>{RESTART_INTERVAL}</Interval><Count>{RESTART_COUNT}</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments></Exec>
  </Actions>
</Task>
'''


def plan(system: str | None = None) -> dict:
    """What install() would do, without doing it: {"files": {path: text}, "commands": [[...]]}."""
    system = system or platform.system()
    h = str(home())
    args = ["-m", "workcard", "--home", h, "worker", "start", "--supervise"]   # services get no custom env
    if system == "Windows":
        arguments = f'-m workcard --home "{h}" worker start --supervise'
        path = str(home() / "worker-task.xml")
        tr = f'"{_python(True)}" {arguments}'
        return {"files": {path: task_xml(_python(True), arguments, _windows_user())},
                "commands": [["schtasks", "/Create", "/TN", TASK_NAME, "/XML", path, "/F"],
                             ["schtasks", "/Run", "/TN", TASK_NAME]],
                # the plain form, only if Task Scheduler refuses the XML: it starts a worker, on the battery defaults
                "fallback": ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr, "/SC", "ONLOGON", "/RL", "LIMITED", "/F"]}
    log = home() / "worker.service.log"
    if system == "Darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        prog = "".join(f"<string>{a}</string>" for a in [_python(False), *args])
        text = (f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                f'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>'
                f"<key>Label</key><string>{LAUNCHD_LABEL}</string>"
                f"<key>ProgramArguments</key><array>{prog}</array>"
                f"<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>"
                f"<key>StandardOutPath</key><string>{log}</string><key>StandardErrorPath</key><string>{log}</string>"
                f"</dict></plist>\n")
        return {"files": {str(path): text}, "commands": [["launchctl", "load", "-w", str(path)]]}
    path = Path.home() / ".config" / "systemd" / "user" / SYSTEMD_UNIT
    text = ("[Unit]\nDescription=Workcard worker\nAfter=network-online.target\n\n"
            f"[Service]\nExecStart={' '.join(_quote(x) for x in [_python(False), *args])}\n"
            "Restart=on-failure\nRestartSec=30\n\n"
            "[Install]\nWantedBy=default.target\n")
    return {"files": {str(path): text},
            "commands": [["systemctl", "--user", "daemon-reload"],
                         ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT]]}


def install(dry_run: bool = False) -> list[str]:
    from . import config
    cfg = config.load()
    if cfg.source is None:
        from .doctor import other_homes
        others = [str(p) for p in other_homes(cfg.home) if p.resolve() != Path(cfg.home).resolve()]
        hint = (f"; this machine's config is in {', '.join(others)}: set WORKCARD_HOME to it" if others
                else "; run `work setup` first")
        return [f"refused: {cfg.home} has no worker.toml, so a worker registered here would do nothing{hint}"]
    p = plan()
    out = [] if dry_run else remove_old()
    for path, text in p["files"].items():
        out.append(f"write {path}")
        if not dry_run:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Task Scheduler reads the encoding its XML declares
            Path(path).write_text(text, encoding="utf-16" if path.endswith(".xml") else "utf-8")
    from .detect import in_packaged_app
    if in_packaged_app():
        out.append("warning: this process runs in an MSIX app; a task that points at a Python in the app's private "
                   "storage cannot start outside it. Install from your own PowerShell instead.")
    for cmd in p["commands"]:
        out.append("run " + " ".join(cmd))
        if not dry_run:
            r = run(cmd, check=False, timeout=60)
            if r.returncode != 0:
                out.append(f"  failed: {(r.stderr or r.stdout).strip()[:300]}")
                if "/Create" in cmd and task_registered():
                    # 2026-11-08: Task Scheduler refuses to replace a task made by another session (access denied), though
                    # /Run works. The plain fallback would make a task that stops on battery, so keep the existing one.
                    out.append("  the task already exists and Task Scheduler refused to replace it: keeping it and starting it")
                    continue
                if p.get("fallback") and "/Create" in cmd:
                    out.append("  retrying without the XML definition: this task STOPS WHEN THE LAPTOP IS UNPLUGGED")
                    r = run(p["fallback"], check=False, timeout=60)
                    if r.returncode != 0:
                        out.append(f"  failed: {(r.stderr or r.stdout).strip()[:300]}")
    return out


def task_registered(name: str = TASK_NAME) -> bool:
    """Is the background worker task already registered with Task Scheduler?"""
    return run(["schtasks", "/Query", "/TN", name], check=False, timeout=30).returncode == 0


def old_files(system: str | None = None) -> list[Path]:
    """The launchd plist or systemd unit a machine set up before the rename has (whether or not it exists)."""
    system = system or platform.system()
    if system == "Darwin":
        return [Path.home() / "Library" / "LaunchAgents" / f"{OLD_LAUNCHD_LABEL}.plist"]
    if system == "Windows":
        return []
    return [Path.home() / ".config" / "systemd" / "user" / OLD_SYSTEMD_UNIT]


def has_old(system: str | None = None) -> bool:
    """Is the registration made before the rename still there?"""
    system = system or platform.system()
    if system == "Windows":
        return task_registered(OLD_TASK_NAME)
    return any(p.exists() for p in old_files(system))


def registered(system: str | None = None) -> dict:
    """{"task": ..., "plist": ..., "unit": ...}: the registration to stop and start. The new names, unless only the
    one made before the rename exists (an update that `work worker install` has not finished yet)."""
    system = system or platform.system()
    try:
        # only this machine's own registrations can be looked at; a script written for another system gets the new names
        old = system == platform.system() and has_old(system) and not (
            task_registered() if system == "Windows" else any(Path(p).exists() for p in plan(system)["files"]))
    except OSError:
        old = False
    if system == "Darwin":
        return {"plist": str(old_files(system)[0]) if old else next(iter(plan(system)["files"]))}
    return {"task": OLD_TASK_NAME if old else TASK_NAME, "unit": OLD_SYSTEMD_UNIT if old else SYSTEMD_UNIT}


def remove_old(system: str | None = None) -> list[str]:
    """Stop and remove the registration made before the rename, if there is one. Called before the new one is made."""
    system = system or platform.system()
    if not has_old(system):
        return []
    if system == "Windows":
        r = run(["schtasks", "/End", "/TN", OLD_TASK_NAME], check=False, timeout=60)
        r = run(["schtasks", "/Delete", "/TN", OLD_TASK_NAME, "/F"], check=False, timeout=60)
        return [f"removed the task {OLD_TASK_NAME!r} (the name before the rename)" if r.returncode == 0
                else f"failed to remove the task {OLD_TASK_NAME!r}: {(r.stderr or r.stdout).strip()[:300]}"]
    out = []
    for path in old_files(system):
        if not path.exists():
            continue
        if system == "Darwin":
            run(["launchctl", "unload", "-w", str(path)], check=False, timeout=60)
        else:
            run(["systemctl", "--user", "disable", "--now", OLD_SYSTEMD_UNIT], check=False, timeout=60)
        path.unlink(missing_ok=True)
        out.append(f"removed {path} (the name before the rename)")
    return out


def stops_on_battery(xml: str) -> bool:
    """A task definition that does not start, or stops, on battery. Task Scheduler defaults both to true."""
    try:
        root = ElementTree.fromstring(xml.lstrip("\ufeff").encode("utf-16"))
    except ElementTree.ParseError:
        return False
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    settings = root.find(f"{ns}Settings")
    if settings is None:
        return True
    return any((settings.findtext(f"{ns}{name}") or "true").strip().lower() != "false"
               for name in ("DisallowStartIfOnBatteries", "StopIfGoingOnBatteries"))


def restarts_on_failure(xml: str) -> bool:
    """Does this task definition ask Task Scheduler to start the worker again when it fails? A task registered
    before 2026-11-26 does not (task_xml). A definition that cannot be read counts as fine, as in stops_on_battery."""
    try:
        root = ElementTree.fromstring(xml.lstrip("\ufeff").encode("utf-16"))
    except ElementTree.ParseError:
        return True
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    try:
        return int((root.findtext(f"{ns}Settings/{ns}RestartOnFailure/{ns}Count") or "0").strip()) > 0
    except ValueError:
        return False


def uninstall() -> list[str]:
    system = platform.system()
    old = remove_old(system)
    if system == "Windows":
        if old and not task_registered():
            return old
        r = run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], check=False)
        return old + [f"removed task {TASK_NAME}" if r.returncode == 0 else (r.stderr or r.stdout).strip()]
    for path in plan(system)["files"]:
        if system == "Darwin":
            run(["launchctl", "unload", "-w", path], check=False)
        else:
            run(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT], check=False)
        Path(path).unlink(missing_ok=True)
    return ["background worker removed"]


def status() -> dict:
    system = platform.system()
    if system == "Windows":
        name = TASK_NAME
        r = run(["schtasks", "/Query", "/TN", name, "/FO", "LIST"], check=False, timeout=30)
        if r.returncode != 0:
            name = OLD_TASK_NAME
            r = run(["schtasks", "/Query", "/TN", name, "/FO", "LIST"], check=False, timeout=30)
        if r.returncode != 0:
            return {"installed": False, "detail": "not installed"}
        state = next((l.split(":", 1)[1].strip() for l in r.stdout.splitlines() if l.lower().startswith("status")), "?")
        xml = run(["schtasks", "/Query", "/TN", name, "/XML"], check=False, timeout=30)
        return {"installed": True, "detail": f"task '{name}' ({state})", "old_name": name == OLD_TASK_NAME,
                "stops_on_battery": xml.returncode == 0 and stops_on_battery(xml.stdout),
                # an install from before 2026-11-26: `work doctor` says to run `work worker install` (an update does not
                # register the task again, it only ends and starts it)
                "no_restart": xml.returncode == 0 and not restarts_on_failure(xml.stdout)}
    files = list(plan(system)["files"])
    installed = bool(files) and Path(files[0]).exists()
    if not installed and has_old(system):
        return {"installed": True, "detail": str(old_files(system)[0]), "old_name": True}
    return {"installed": installed, "detail": files[0] if installed else "not installed"}

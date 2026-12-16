"""What this machine can do (capabilities) and whether it has room for more work right now."""
from __future__ import annotations

import fnmatch
import platform
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

from .util import RunStopped, file_lock, run


def detect_caps(cfg) -> list[str]:
    caps = set(cfg.caps)
    caps.add(f"os-{platform.system().lower()}")
    if shutil.which("python") or shutil.which("python3"):
        caps.add("python")
    if shutil.which("node"):
        caps.add("node")
    if shutil.which("nvidia-smi"):
        caps.update({"gpu", "nvidia"})
    for tool in ("dotnet", "git", "make", "pwsh"):     # common check prerequisites, by their usual names
        if shutil.which(tool):
            caps.add(tool)
    if shutil.which("docker") and docker_up():          # on the PATH is not enough: the daemon must answer
        caps.add("docker")
    from . import detect
    for tool, exe in detect.tools(cfg).items():         # worker.toml's [tools] and what is installed now (issue 108)
        if exe and (Path(exe).exists() or shutil.which(exe)):
            caps.add(tool)
    return sorted(caps)


def docker_up(timeout: float = 15) -> bool:
    """`docker info` answers: the daemon runs. A crashed daemon (a stale socket) made a worker claim Docker cards and
    fail them one after another."""
    try:
        return run(["docker", "info", "--format", "{{.ServerVersion}}"], check=False, timeout=timeout).returncode == 0
    except Exception:
        return False


OS_ALIASES = {"windows": "os-windows", "win": "os-windows", "linux": "os-linux", "macos": "os-darwin",
              "mac": "os-darwin", "darwin": "os-darwin", "osx": "os-darwin"}


def has_caps(available: list[str], required: list[str]) -> bool:
    """'blender' is met by 'blender-4.2'; 'unity-6000' by 'unity-6000.0.23f1'; 'blender-4.2' needs
    4.2.x. A requirement matches a capability exactly or as a prefix ending at '-' or '.'. Plain OS names
    (windows, linux, macos) mean the os-* capability."""
    for r in required:
        r = OS_ALIASES.get(r.lower(), r)
        if not any(a == r or a.startswith(r + "-") or a.startswith(r + ".") for a in available):
            return False
    return True


def gpu_busy_percent() -> float | None:
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                  timeout=5).stdout
        vals = [float(x) for x in out.split()]
        return max(vals) if vals else None
    except Exception:
        return None


def free_disk_gb(path) -> float | None:
    """Free space on the drive that holds `path` (or its nearest existing parent), in GB; None if unknown."""
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        return round(shutil.disk_usage(p).free / 1e9, 1)
    except OSError:
        return None


def load(cfg) -> dict:
    try:
        import psutil
        cpu = psutil.cpu_percent(interval=0.5)
        free_gb = psutil.virtual_memory().available / 1e9
    except Exception:
        cpu, free_gb = 0.0, 999.0
    return {"cpu_percent": cpu, "free_ram_gb": round(free_gb, 1), "gpu_percent": gpu_busy_percent(),
            "free_disk_gb": free_disk_gb(cfg.home)}


def has_headroom(cfg, snapshot: dict, remote: bool = False) -> tuple[bool, str]:
    """Whether this machine may start more work. A cloud session (`remote`) runs elsewhere, so a busy CPU does
    not count against it: by the time its result comes back to be checked here, today's load has moved on, and
    the checks that would hurt queue for the Unity slot. Memory still counts: the worktree and those checks need
    it, and a machine that is out of it should not take on anything. The same holds for disk space (`min_free_disk_gb`):
    every run needs a worktree here."""
    if not remote and snapshot["cpu_percent"] > cfg.max_cpu_percent:
        return False, f"cpu {snapshot['cpu_percent']}% > {cfg.max_cpu_percent}%"
    if snapshot["free_ram_gb"] < cfg.min_free_ram_gb:
        return False, f"free ram {snapshot['free_ram_gb']}GB < {cfg.min_free_ram_gb}GB"
    disk, floor = snapshot.get("free_disk_gb"), float(getattr(cfg, "min_free_disk_gb", 0) or 0)
    if disk is not None and floor and disk < floor:       # a worktree with a Unity Library is several GB
        return False, f"free disk {disk}GB < {floor:g}GB (min_free_disk_gb; failed worktrees are collected first)"
    return True, ""


# -- the per-host limit on Unity-heavy checks ---------------------------------------------------------------
SLOT_HELD_ENV = "WORKCARD_UNITY_SLOT"     # set for a command that runs under a slot the worker already holds
                                          # (with FOREMAN_UNITY_SLOT, its first name: names.both)
SLOT_MAX_AGE_S = 7 * 86400                # slots of dead processes are freed at once; this is only a last resort
# How a command that starts the Unity editor reads. Build-script targets are named in [unity] heavy_checks.
EDITOR_PATTERNS = ("*-batchmode*", "*unity.exe*", "*work unity test*", "*workcard unity test*", "*fm unity test*", "*foreman unity test*")


def unity_heavy(cfg, cmd: str, target: str | None = None, declared: bool | None = None) -> bool:
    """Whether a check occupies this machine's Unity slot. The card's `unity: true|false` on the check decides;
    otherwise it is heavy if its command starts the editor, or its target or command matches team setting
    `[unity] heavy_checks` (globs, e.g. ["smoke", "art-*"], for build scripts that hide the editor)."""
    if declared is not None:
        return declared
    text = (cmd or "").lower()
    if any(fnmatch.fnmatch(text, p) for p in EDITOR_PATTERNS):
        return True
    for tool, path in (cfg.tools or {}).items():
        if tool.startswith("unity") and path and str(path).replace("\\", "/").lower() in text.replace("\\", "/"):
            return True
    for pattern in (cfg.unity or {}).get("heavy_checks") or []:
        if heavy_match(str(pattern), text, target):
            return True
    return False


def command_names(cmd: str) -> list[str]:
    """The script and program names in a command line: `powershell.exe -NoProfile -File tools/cold-launch.ps1 -Fast`
    gives powershell.exe, powershell, cold-launch.ps1 and cold-launch (and the other words)."""
    out = []
    for word in re.findall(r'"[^"]*"|\'[^\']*\'|\S+', cmd or ""):
        name = word.strip("\"'").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
        if name and not name.startswith("-"):
            out += [name, name.rsplit(".", 1)[0]] if "." in name else [name]
    return list(dict.fromkeys(out))


def heavy_match(pattern: str, cmd: str, target: str | None = None) -> bool:
    """A `[unity] heavy_checks` glob matches the whole command, the build target, or any script or program name in
    the command, so `cold-launch*` matches `powershell.exe -NoProfile -File tools/cold-launch.ps1` (it never did)."""
    p = pattern.lower()
    text = (cmd or "").lower()
    if fnmatch.fnmatch(text, p) or (target and fnmatch.fnmatch(target.lower(), p)):
        return True
    return any(fnmatch.fnmatch(name, p) for name in command_names(text))


@contextmanager
def host_slot(home, name: str, limit: int, stopped=lambda: False, on_wait=None, poll_s: float = 1.0):
    """Wait for one of `limit` slots on this machine, hold it, and yield the seconds waited. The slots are lock
    files under the Workcard home, so the worker's runs, its merge queue and a manual `work unity test` all count,
    and a slot of a process that died frees itself. Raises RunStopped once `stopped()` says to give up."""
    folder, count, started, told = Path(home) / "host-slots" / name, max(1, int(limit or 1)), time.monotonic(), False
    while True:
        if stopped():
            raise RunStopped()
        for i in range(count):
            lock = file_lock(folder / f"{i}.lock", timeout=0, stale_after=SLOT_MAX_AGE_S)
            try:
                lock.__enter__()
            except TimeoutError:
                continue
            try:
                yield time.monotonic() - started
            finally:
                lock.__exit__(None, None, None)
            return
        if not told and on_wait:
            on_wait()
        told = True
        time.sleep(poll_s)

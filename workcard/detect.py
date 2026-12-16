"""Find what this machine has installed, so `work setup` can write the config instead of the user."""
from __future__ import annotations

import os
import platform
import re
import shutil
import time
from pathlib import Path
from . import names

VENDOR_COMMANDS = {"claude": "claude", "codex": "codex"}


_STAGE = {"a": 0, "b": 1, "f": 2, "p": 3}       # Unity's suffix: alpha < beta < final < patch (6000.0.23f1, 2022.3.5p1)


def _version_key(v: str) -> tuple:
    """Sort key of a version, newest last. The numbers compare as numbers ("4.10" is after "4.9"), then Unity's suffix
    ("6000.0.23b3" is before "6000.0.23f1"; none counts as final). Text without a number sorts first."""
    m = re.search(r"(\d+(?:\.\d+)*)(?:([abfp])(\d+))?", str(v).lower())
    if not m:
        return ((), 0, 0)
    return (tuple(int(x) for x in m.group(1).split(".")), _STAGE.get(m.group(2), _STAGE["f"]), int(m.group(3) or 0))


def newest(names) -> str | None:
    """The newest of these tool names ("unity-6000.0.9f1", "unity-6000.0.23f1") by the version after the first "-"; a
    plain "unity" is older than any of them. 2026-11-28: two places took the last name in text order, where 6000.0.9f1
    is after 6000.0.23f1 and blender-4.9 after blender-4.10."""
    return max(names, key=lambda k: _version_key(str(k).partition("-")[2]), default=None)


def blender_roots() -> list[Path]:
    system = platform.system()
    if system == "Windows":
        pf = [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")]
        return [Path(p) / "Blender Foundation" for p in pf if p]
    if system == "Darwin":
        return [Path("/Applications")]
    return [Path("/opt"), Path("/usr/local"), Path.home() / "Applications"]


def find_blender(roots: list[Path] | None = None) -> dict[str, str]:
    """{"blender-4.2": path, ...} plus "blender" -> newest."""
    found = {}
    for root in roots if roots is not None else blender_roots():
        if not root.exists():
            continue
        for d in root.iterdir():
            m = re.search(r"blender[ \-]?(\d+\.\d+)", d.name, re.I)
            if not m:
                continue
            for exe in (d / "blender.exe", d / "Contents" / "MacOS" / "Blender", d / "blender"):
                if exe.exists():
                    found[f"blender-{m.group(1)}"] = str(exe)
                    break
    loose = None                                        # a Blender whose version nothing on disk names
    if roots is None:                                   # 2026-11-28: a Blender outside the usual folders
        for d in blender_elsewhere():
            hit = _blender_in(d)
            if hit and hit[0]:
                found.setdefault(f"blender-{hit[0]}", hit[1])       # the usual folder wins for the same version
            elif hit:
                loose = loose or hit[1]
    on_path = shutil.which("blender")
    if not found and (loose or on_path):
        found["blender"] = loose or on_path
    if found and "blender" not in found:
        found["blender"] = found[max(found, key=lambda k: _version_key(k.split("-", 1)[1]))]
    return found


# -- Blender outside the usual folders (2026-11-28) -------------------------------------------------------------------
# The desktop's Blender sits on its E: drive, so issue 108's look in Program Files found nothing and its Blender cards
# stayed unclaimed with nobody at the machine. On Windows the search now also reads the installer's own record (the
# registry's uninstall entries) and looks two folders deep on every fixed drive for a folder with "blender" in its
# name, plus Steam's library folders. The result is kept for two minutes: every check asks for the tool table.
SCAN_SKIP = {"windows", "users", "programdata", "recovery", "perflogs", "system volume information"}
ELSEWHERE_TTL = 120.0
_elsewhere: dict = {"at": 0.0, "dirs": []}


def _subdirs(p: Path) -> list[Path]:
    try:
        return sorted(Path(e.path) for e in os.scandir(p) if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def _blender_in(d: Path) -> tuple[str | None, str] | None:
    """(version or None, path of the program) when folder `d` holds Blender itself. The version is read from the
    folder's name ("Blender 5.2", "blender-5.2.0-windows-x64") or from the "5.2" folder Blender ships beside it."""
    try:
        exe = next((x for x in (d / "blender.exe", d / "blender") if x.is_file()), None)
    except OSError:
        exe = None
    if exe is None:
        return None
    m = re.search(r"blender[ \-]?(\d+\.\d+)", d.name, re.I)
    if m:
        return m.group(1), str(exe)
    inside = [x.name for x in _subdirs(d) if re.fullmatch(r"\d+\.\d+", x.name)]
    return (max(inside, key=_version_key) if inside else None), str(exe)


def fixed_drives() -> list[Path]:
    """The machine's fixed disks on Windows (C:\\, E:\\ ...), never a network or removable drive."""
    try:
        import ctypes
        import string
        k = ctypes.windll.kernel32
        mask = k.GetLogicalDrives()
        roots = [f"{c}:\\" for i, c in enumerate(string.ascii_uppercase) if mask >> i & 1]
        return [Path(r) for r in roots if k.GetDriveTypeW(r) == 3]
    except Exception:
        return []


def registry_blender_dirs() -> list[Path]:
    """The folders Blender's installer recorded, from the uninstall entries of the machine and of this user."""
    try:
        import winreg
    except ImportError:
        return []
    out = []
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive, view in ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY), (winreg.HKEY_CURRENT_USER, 0)):
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as root:
                for i in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, i)) as entry:
                            name = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                            if name.lower().startswith("blender"):
                                out.append(Path(str(winreg.QueryValueEx(entry, "InstallLocation")[0])))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def scan_for_blender(drives: list[Path]) -> list[Path]:
    """Folders that may hold Blender on these drives: any folder with "blender" in its name at the top of a drive or
    one level down, each with its own subfolders ("E:\\Blender Foundation\\Blender 5.2"), and Steam's library."""
    out = []
    for drive in drives:
        for top in _subdirs(drive):
            name = top.name.lower()
            if name in SCAN_SKIP or name.startswith("$"):
                continue
            out += [top / "steamapps" / "common" / "Blender", top / "Steam" / "steamapps" / "common" / "Blender"]
            nests = [top] if "blender" in name else [d for d in _subdirs(top) if "blender" in d.name.lower()]
            for nest in nests:
                out.append(nest)
                out += _subdirs(nest)
    return out


def blender_elsewhere() -> list[Path]:
    """Folders outside blender_roots() to look for Blender in (Windows only), kept for ELSEWHERE_TTL seconds."""
    if platform.system() != "Windows":
        return []
    now = time.monotonic()
    if _elsewhere["at"] and now - _elsewhere["at"] < ELSEWHERE_TTL:
        return list(_elsewhere["dirs"])
    try:
        dirs = registry_blender_dirs() + scan_for_blender(fixed_drives())
    except Exception:
        dirs = []
    _elsewhere.update(at=now, dirs=dirs)
    return list(dirs)


def unity_roots() -> list[Path]:
    system = platform.system()
    if system == "Windows":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        return [Path(pf) / "Unity" / "Hub" / "Editor"]
    if system == "Darwin":
        return [Path("/Applications/Unity/Hub/Editor")]
    return [Path.home() / "Unity" / "Hub" / "Editor"]


def find_unity(roots: list[Path] | None = None) -> dict[str, str]:
    """{"unity-6000.0.23f1": path, ...} plus "unity" -> newest editor (Unity Hub layout)."""
    found = {}
    for root in roots if roots is not None else unity_roots():
        if not root.exists():
            continue
        for d in root.iterdir():
            for exe in (d / "Editor" / "Unity.exe", d / "Unity.app" / "Contents" / "MacOS" / "Unity",
                        d / "Editor" / "Unity"):
                if exe.exists():
                    found[f"unity-{d.name}"] = str(exe)
                    break
    if found:
        found["unity"] = found[max(found, key=lambda k: _version_key(k.split("-", 1)[1]))]
    return found


# -- tools installed after `work setup` (issue 108, 2026-11-27) -----------------------------------------------------------
# `work setup` wrote what it found into `[tools]` of worker.toml and nothing looked again: a desktop got Blender after
# its setup, reported no `blender` capability, and five art cards stood unclaimed with nobody at the machine to edit
# the file. Now every reader of the tool table (capabilities, jobs, checks, `work unity-test`, `work doctor`) asks
# `tools(cfg)`: worker.toml's entries, plus whatever is installed in the usual places right now.
NO_DETECT_ENV = "WORKCARD_NO_TOOL_DETECT"           # set (to anything) to use worker.toml's [tools] only (or FOREMAN_...)
FROM_FILE, FROM_DETECTION = "worker.toml", "detected"
TOOL_ENV = {"blender": "BLENDER"}                   # the variable a check finds the tool's path in


def installed_tools() -> dict[str, str]:
    """Blender and Unity found on this machine now: {"blender-5.2": path, "blender": newest, "unity-...": path}."""
    if names.getenv(NO_DETECT_ENV):
        return {}
    found = {}
    for find in (find_blender, find_unity):
        try:
            found.update(find())
        except Exception:
            pass
    return found


def _usable(path) -> bool:
    return bool(path) and (Path(str(path)).exists() or bool(shutil.which(str(path))))


def tool_sources(cfg, found: dict | None = None) -> dict[str, tuple[str, str]]:
    """{tool: (path, "worker.toml" | "detected")}. An entry in worker.toml wins over a detected one. One whose path
    is gone gives way to a detected tool of the same name (the tool moved; the file is stale), and stays listed
    when nothing was detected, so `work doctor` still shows it as missing."""
    found = installed_tools() if found is None else found
    out = {name: (path, FROM_DETECTION) for name, path in found.items() if path}
    for name, path in (getattr(cfg, "tools", None) or {}).items():
        if _usable(path) or name not in out:
            out[name] = (path, FROM_FILE)
    return out


def tools(cfg, found: dict | None = None) -> dict[str, str]:
    """The tool table to use: worker.toml's `[tools]` and what is installed now (tool_sources)."""
    return {name: path for name, (path, _) in tool_sources(cfg, found).items()}


def tool_env(table: dict, env: dict | None = None) -> dict[str, str]:
    """{"BLENDER": path} for the tools a check finds through a variable, left out when `env` already sets it or the
    path is not there. A repository's own scripts read it (`$env:BLENDER`) instead of assuming an install folder."""
    env = os.environ if env is None else env
    return {var: str(table[name]) for name, var in TOOL_ENV.items()
            if _usable(table.get(name)) and not env.get(var)}


def find_vendors() -> list[str]:
    return [v for v, cmd in VENDOR_COMMANDS.items() if shutil.which(cmd)]


def has_nvidia_gpu() -> bool:
    return bool(shutil.which("nvidia-smi"))


def sync_roots() -> list[tuple[Path, str]]:
    home = Path.home()
    roots = [(Path(os.environ[v]), "OneDrive") for v in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
             if os.environ.get(v)]
    roots += [(home / "Dropbox", "Dropbox"), (home / "Google Drive", "Google Drive"), (home / "My Drive", "Google Drive"),
              (home / "iCloudDrive", "iCloud Drive"), (home / "Library" / "Mobile Documents", "iCloud Drive"),
              (home / "Library" / "CloudStorage", "a cloud sync folder")]
    return roots


def synced_folder(path: Path, roots: list[tuple[Path, str]] | None = None) -> str | None:
    """Name of the sync tool whose folder contains this path (they corrupt git worktrees), or None."""
    p = Path(os.path.abspath(path))
    for root, name in roots if roots is not None else sync_roots():
        try:
            if p.is_relative_to(Path(os.path.abspath(root))):
                return name
        except ValueError:
            continue
    return None


# -- Windows MSIX apps: a packaged app's writes to %APPDATA% land in its private storage -----------------------
_LAUNCHER_TARGET = re.compile(rb"[A-Za-z]:\\[^\x00\r\n\"<>|*?]*?pythonw?\.exe", re.I)
_PRIVATE_INSTALLS = tuple(f"{base}/{name}" for name in ("workcard", "foreman")      # the tool folder, new name and old
                          for base in ("Roaming/uv/tools", "Local/pipx/venvs", "Local/pipx/pipx/venvs"))


def in_packaged_app() -> bool:
    """This process runs with an MSIX package identity (false on anything but Windows)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        size = ctypes.c_uint32(0)
        return ctypes.WinDLL("kernel32").GetCurrentPackageFullName(ctypes.byref(size), None) != 15700  # NO_PACKAGE
    except (OSError, AttributeError):
        return False


def launcher_target(path) -> str | None:
    """The Python a Windows console-script launcher (uv, pip) starts, read from the launcher. None if not one."""
    try:
        found = _LAUNCHER_TARGET.search(Path(path).read_bytes())
    except OSError:
        return None
    return found.group(0).decode("utf-8", errors="replace") if found else None


def private_installs(local_appdata: str | None = None) -> list[Path]:
    """Copies of Workcard inside an MSIX app's private storage: only processes of that app can see them."""
    base = local_appdata or os.environ.get("LOCALAPPDATA")
    if not base:
        return []
    return [p for pattern in _PRIVATE_INSTALLS for p in sorted((Path(base) / "Packages").glob(f"*/LocalCache/{pattern}"))]

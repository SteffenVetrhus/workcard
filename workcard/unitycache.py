"""Reuse Unity's import cache (`Library/`) across worktrees: opt-in, per machine, never trusted half-written.

A new worktree starts with an empty Library, so its first Unity build imports every asset. With

    [unity]
    library_cache = "unity/Library"       # team.toml: the Library's path in the repo, relative to its root

a run's first Unity-heavy check (or Unity job) starts from this machine's copy under
`<FOREMAN_HOME>/unity-library/`, and a run whose Unity work succeeded refreshes that copy. A card can name its own
path (`library_cache: "game/Library"`) or opt out (`library_cache: false`): a truly cold build, with anything already
at the path removed and the cache neither read nor written. Cards without Unity-heavy work never reach this code.

Safety:
- A snapshot is copied to a temp folder and renamed into place, then a pointer file is replaced atomically. Only the
  snapshot the pointer names is ever read, so a half-written copy is never used, and the last refresh simply wins.
- A worktree gets its Library the same way: copied aside, then renamed to the path.
- A seed holds the cache's lock while it copies, and old snapshots are deleted under the same lock, so a snapshot
  cannot disappear from under a seed. Refreshes copy without the lock and take it only to publish.
- A path that git tracks, that git does not ignore, or that leaves the repo is refused: a Library must never make
  the source tree dirty, because that voids the run's evidence.
- Everything here is an optimisation. A failure is logged and the build simply runs without the cache.
"""
from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from pathlib import Path, PurePosixPath

from .util import RunStopped, file_lock, read_json, write_json

LOCK_TIMEOUT_S = 1800          # a seed of a large Library takes minutes; past this the build just runs cold
TEMP_MAX_AGE_S = 86400         # temp folders this old were left by a process that died
POINTER = "current.json"


def configured(cfg, card) -> tuple[str | None, bool]:
    """(the Library's path for this card, whether the card wants a cold build). (None, False): not in use."""
    team = (cfg.unity or {}).get("library_cache") or None
    wanted = getattr(card, "library_cache", None)
    if wanted is False:
        return team, True
    if isinstance(wanted, str) and wanted.strip():
        return wanted.strip(), False
    return team, False


def _long(path: Path) -> str:
    """Library paths go deep; Windows needs this prefix past 260 characters."""
    text = os.path.abspath(path)
    return "\\\\?\\" + text if os.name == "nt" and not text.startswith("\\\\") else text


def _remove(path: Path) -> None:
    shutil.rmtree(_long(path), ignore_errors=True)


def _has_files(path: Path) -> bool:
    try:
        with os.scandir(_long(path)) as it:
            return next(it, None) is not None
    except OSError:
        return False


def _rename(src: Path, dst: Path) -> None:
    """Antivirus and the search indexer briefly hold fresh files on Windows, which fails a directory rename."""
    Path(_long(dst)).parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(5):
        try:
            os.rename(_long(src), _long(dst))
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(1)


def _copy(src: Path, dst: Path, stopped) -> None:
    def check(_folder, _names):
        if stopped():
            raise RunStopped()
        return ()
    shutil.copytree(_long(src), _long(dst), symlinks=True, ignore=check)


def refusal(git, worktree: Path, rel: str) -> str:
    """Why this path may not hold a cached Library, or ""."""
    path = PurePosixPath(str(rel).replace("\\", "/"))
    if path.is_absolute() or re.match(r"^[A-Za-z]:", str(path)) or ".." in path.parts or not path.parts \
            or str(path) == "." or ".git" in path.parts:
        return f"{rel!r} is not a folder inside the repo"
    if git(worktree, "ls-files", "--", str(path), check=False).stdout.strip():
        return f"{path} is tracked by git"
    if git(worktree, "check-ignore", "-q", f"{path}/", check=False).returncode != 0:
        return f"{path} is not ignored by git, so a copy would make the source tree dirty"
    return ""


def cache_dir(cfg, repo: str, rel: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(rel).strip("/\\"))
    return Path(cfg.home) / "unity-library" / repo.replace("/", "__") / name


def _lock(cache: Path):
    return file_lock(cache / ".lock", timeout=LOCK_TIMEOUT_S)


def seed(cfg, repo: str, rel: str, worktree: Path, git, log, stopped=lambda: False) -> str:
    """Give the worktree this machine's Library. Returns hit | miss | present | refused | failed."""
    why = refusal(git, worktree, rel)
    if why:
        log(f"Unity Library cache refused: {why}")
        return "refused"
    dest = Path(worktree) / rel
    if _has_files(dest):
        log(f"Unity Library cache: {rel} is already there, not seeding")
        return "present"
    cache = cache_dir(cfg, repo, rel)
    if not (cache / POINTER).exists():
        log(f"Unity Library cache miss: nothing cached yet for {rel}")
        return "miss"
    temp = cache / f"seed-{uuid.uuid4().hex}"
    started = time.monotonic()
    try:
        with _lock(cache):
            version = (read_json(cache / POINTER) or {}).get("version")
            if not version or not _has_files(cache / version):
                log(f"Unity Library cache miss: no usable snapshot for {rel}")
                return "miss"
            _copy(cache / version, temp, stopped)
        _remove(dest)                            # at most an empty folder: a full one returned above
        _rename(temp, dest)
    except (OSError, shutil.Error, TimeoutError) as e:
        log(f"Unity Library cache failed, building without it: {type(e).__name__}: {str(e)[:300]}")
        return "failed"
    finally:
        _remove(temp)
    log(f"Unity Library cache hit: seeded {rel} in {time.monotonic() - started:.0f}s")
    return "hit"


def refresh(cfg, repo: str, rel: str, worktree: Path, git, log) -> bool:
    """Publish the worktree's Library as this machine's snapshot. The caller knows its Unity work succeeded."""
    why = refusal(git, worktree, rel)
    if why:
        log(f"Unity Library cache not refreshed: {why}")
        return False
    src = Path(worktree) / rel
    if not _has_files(src):
        log(f"Unity Library cache not refreshed: {rel} is empty")
        return False
    cache = cache_dir(cfg, repo, rel)
    Path(_long(cache)).mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    temp, version = cache / f"tmp-{token}", f"v-{token}"
    started = time.monotonic()
    try:
        _copy(src, temp, lambda: False)
        with _lock(cache):
            _rename(temp, cache / version)
            write_json(cache / POINTER, {"version": version, "from": str(worktree), "at": time.time()})
            _collect(cache, version)
    except (OSError, shutil.Error, TimeoutError) as e:
        log(f"Unity Library cache not refreshed: {type(e).__name__}: {str(e)[:300]}")
        return False
    finally:
        _remove(temp)
    log(f"Unity Library cache refreshed from {rel} in {time.monotonic() - started:.0f}s")
    return True


def _collect(cache: Path, keep: str) -> None:
    """Under the lock: no seed is reading, so only the current snapshot is needed. Other refreshes' temp folders are
    in use until they are old."""
    for p in cache.iterdir():
        if not p.is_dir() or p.name == keep:
            continue
        try:
            old = time.time() - p.stat().st_mtime > TEMP_MAX_AGE_S
        except OSError:
            continue
        if p.name.startswith("v-") or old:
            _remove(p)


def make_cold(git, worktree: Path, rel: str | None, log) -> None:
    """A card that asked for a cold build gets one, even in a warm worktree that kept its Library."""
    if not rel:
        log("Unity Library cache: this card opted out")
        return
    why = refusal(git, worktree, rel)
    if why:
        log(f"Unity cold build: not clearing {rel}: {why}")
        return
    dest = Path(worktree) / rel
    if _has_files(dest):
        _remove(dest)
        log(f"Unity cold build: removed the existing {rel}")
    else:
        log(f"Unity cold build: the card opted out of the cache, {rel} stays empty")

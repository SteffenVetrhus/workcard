"""Where the files a run produces (renders, builds, test reports, recordings) go. Never into git.

[artifacts] store = "lan"        path = "\\\\nas\\workcard"   (any shared folder / Tailscale share)
[artifacts] store = "gh-release" repo = "org/workcard-control" (assets on one rolling release)
[artifacts] store = "none"       (keep on the worker; paths are reported only)

A job's runner says which files it produced. On an agent card the files are whatever the checks left in the run's
artifacts folder, `<run folder>/artifacts/` (issue 2): the worker empties that folder before it verifies, so nothing
the agent's own session or the pre-flight left there stands in for the tested commit (`fresh`, `collect`).

[artifacts] max_mb = 200         a file over this many MB is not published (not set: no limit)
[artifacts] max_run_mb = 1000    nor are the files past this many MB in one run, in name order (not set: no limit)
[artifacts] keep_days = 30       files of a card that is merged, done or cancelled go this many days after the run
                                 (not set: kept for good); `expire`, on the worker's cleanup pass and in `work gc`
"""
from __future__ import annotations

import calendar
import os
import re
import shutil
import time
from pathlib import Path

from .util import run

RELEASE_TAG = "fm-artifacts"
FOLDER = "artifacts"                    # in a run folder
METRICS = "metrics*.json"               # numbers for the quality gates (metrics.py): read where they are, never published
FINISHED = ("merged", "done", "cancelled", "superseded")
# <owner>__<repo>-<n>-<run id>, and a run id starts with its UTC time (worker.common.new_run_id)
PREFIX = re.compile(r"(?P<repo>.+)-(?P<n>\d+)-(?P<at>\d{8}T\d{6})-[^/]*")


def prefix(key: str, run_id: str) -> str:
    return f"{key.replace('/', '__').replace('#', '-')}-{run_id}"


def _is_link(path) -> bool:
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda p: False)(path))


def fresh(folder: Path) -> None:
    """Empty a run's artifacts folder before its commit is verified, and leave it there for the checks to write into.
    The quality-gate numbers at its top level (METRICS) stay: they are read the way they always were. A link in the
    folder's place is removed as a link, never followed."""
    folder = Path(folder)
    if _is_link(folder) or (os.path.lexists(folder) and not folder.is_dir()):
        try:
            folder.unlink()
        except OSError:
            os.rmdir(folder)                       # a junction
    folder.mkdir(parents=True, exist_ok=True)
    for entry in list(folder.iterdir()):
        if _is_link(entry) or not entry.is_dir():
            if entry.match(METRICS) and not _is_link(entry):
                continue
            entry.unlink(missing_ok=True)
        else:
            shutil.rmtree(entry, ignore_errors=True)


def collect(folder: Path) -> list[tuple[Path, str]]:
    """[(file, name)] of what is in a run's artifacts folder, in name order; a name is the path below the folder with
    forward slashes, so two checks that each write a `shot.png` into their own subfolder do not collide. Links are
    never followed: a check runs code the agent wrote, and a link could name any file on the machine."""
    folder = Path(folder)
    if _is_link(folder) or not folder.is_dir():
        return []
    out = []
    for root, dirs, files in os.walk(folder, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not _is_link(os.path.join(root, d)))
        for name in sorted(files):
            path = Path(root) / name
            if _is_link(path) or not path.is_file():
                continue
            rel = path.relative_to(folder).as_posix()
            if "/" not in rel and path.match(METRICS):
                continue
            out.append((path, rel))
    return sorted(out, key=lambda item: item[1])


def _mb(cfg, key: str) -> float | None:
    try:
        value = float((cfg.artifacts or {}).get(key) or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def select(cfg, files: list[tuple[Path, str]]) -> tuple[list[tuple[Path, str]], list[dict]]:
    """(the files to publish, [{name, mb, why}] for those left out by `[artifacts] max_mb` and `max_run_mb`)."""
    per_file, per_run = _mb(cfg, "max_mb"), _mb(cfg, "max_run_mb")
    kept, skipped, total = [], [], 0.0
    for path, name in files:
        try:
            mb = path.stat().st_size / 1e6
        except OSError:
            continue
        if per_file is not None and mb > per_file:
            skipped.append({"name": name, "mb": round(mb, 1), "why": f"over [artifacts] max_mb = {per_file:g}"})
        elif per_run is not None and total + mb > per_run:
            skipped.append({"name": name, "mb": round(mb, 1), "why": f"the run is over [artifacts] max_run_mb = {per_run:g}"})
        else:
            kept.append((path, name))
            total += mb
    return kept, skipped


def put(cfg, key: str, run_id: str, files: list, names: list[str] | None = None) -> list[str]:
    """Publish `files` and return where each one is. `names` (collect's) keep a file's subfolder: in the path under
    the shared folder, and with `-` for `/` in a release asset's name. Without them a file goes by its own name."""
    if not files:
        return []
    files = [Path(f) for f in files]
    names = list(names) if names is not None else [f.name for f in files]
    store = cfg.artifacts.get("store", "none")
    pre = prefix(key, run_id)
    if store == "lan":
        dest = Path(cfg.artifacts["path"]) / pre
        out = []
        for f, name in zip(files, names):
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
            out.append(str(target))
        return out
    if store == "gh-release":
        repo = cfg.artifacts["repo"]
        if run(["gh", "release", "view", RELEASE_TAG, "-R", repo], check=False).returncode != 0:
            run(["gh", "release", "create", RELEASE_TAG, "-R", repo, "--title", "Workcard artifacts",
                 "--notes", "Rolling artifact store written by Workcard workers."])
        out = []
        for f, name in zip(files, names):
            named = f.with_name(f"{pre}-{name.replace('/', '-')}")
            shutil.copy2(f, named)
            try:
                run(["gh", "release", "upload", RELEASE_TAG, str(named), "-R", repo, "--clobber"])
            finally:
                named.unlink(missing_ok=True)          # the copy only carried the asset's name
            out.append(f"https://github.com/{repo}/releases/download/{RELEASE_TAG}/{named.name}")
        return out
    return [str(f) for f in files]


# -- retention -------------------------------------------------------------------------------------------------------
def keep_days(cfg) -> float | None:
    """`[artifacts] keep_days`, or None when files are kept for good (not set, 0 or not a number)."""
    try:
        days = float((cfg.artifacts or {}).get("keep_days") or 0)
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def _expired(name: str, state_of, days: float, now: float) -> str | None:
    """The card's key when the stored folder or asset `name` belongs to a finished card and its run is past
    `days`; None otherwise, and for any name this module did not write."""
    m = PREFIX.match(name)
    if not m:
        return None
    try:
        at = calendar.timegm(time.strptime(m["at"], "%Y%m%dT%H%M%S"))
    except ValueError:
        return None
    if now - at < days * 86400:
        return None
    key = f"{m['repo'].replace('__', '/')}#{m['n']}"
    try:
        state = state_of(key)
    except Exception:
        return None
    return key if state in FINISHED else None


def expire(cfg, state_of, now: float | None = None, dry_run: bool = False) -> list[str]:
    """Remove the stored files of cards that are merged, done, cancelled or superseded, `[artifacts] keep_days` after
    their run. `state_of(key)` gives a card's state. Returns what was removed (or would be: `dry_run`). A card still on
    its way keeps its files however old they are: a reviewer may yet need them. Never raises."""
    days = keep_days(cfg)
    if days is None:
        return []
    now = time.time() if now is None else now
    store = (cfg.artifacts or {}).get("store", "none")
    gone: list[str] = []
    try:
        if store == "lan":
            root = Path(cfg.artifacts["path"])
            for d in sorted(p for p in root.iterdir() if p.is_dir() and not _is_link(p)) if root.is_dir() else []:
                if _expired(d.name, state_of, days, now):
                    if not dry_run:
                        shutil.rmtree(d, ignore_errors=True)
                    if dry_run or not d.exists():
                        gone.append(str(d))
        elif store == "gh-release":
            import json
            repo = cfg.artifacts["repo"]
            listed = run(["gh", "release", "view", RELEASE_TAG, "-R", repo, "--json", "assets"], check=False, timeout=120)
            assets = (json.loads(listed.stdout or "{}").get("assets") or []) if listed.returncode == 0 else []
            for name in sorted(str(a.get("name") or "") for a in assets):
                if _expired(name, state_of, days, now):
                    if dry_run or run(["gh", "release", "delete-asset", RELEASE_TAG, name, "-R", repo, "--yes"],
                                      check=False, timeout=120).returncode == 0:
                        gone.append(name)
    except Exception:
        pass
    return gone

"""Which per-card worktrees under `<home>/worktrees/<repo>/<n>-g<gen>` may go, and how much space finished cards hold.

The worker removes them (`Worker._collect_worktrees`); `work status -v` reads the same plan so the two cannot
disagree about what is "finished". 2026-11-28 (#115): WIN's disk filled behind worktrees of merged and cancelled cards."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import state
from .util import read_json

ORPHAN_AGE_S = 3600     # a worktree with no card.json is still being set up for a while; after this it is dead


def _listing(cfg, running: dict[str, int]):
    """(by_key, orphans): the worktrees that name a card, and those that do not (no `.foreman/card.json`)."""
    busy = {f"{k.rsplit('#', 1)[-1]}-g{g}" for k, g in running.items()}
    by_key: dict[str, list] = {}
    orphans: list = []
    for repo_dir in (cfg.home / "worktrees").glob("*"):
        repo = repo_dir.name.replace("__", "/", 1)
        for wt in repo_dir.glob("*-g*"):
            meta = read_json(wt / ".foreman" / "card.json", {}) or {}
            key = meta.get("key")
            m = re.search(r"-g(\d+)$", wt.name)
            gen = int(meta.get("generation") or (m.group(1) if m else 0))
            if key:
                by_key.setdefault(key, []).append((wt, repo, gen))
            elif re.fullmatch(r"\d+-g\d+", wt.name) and wt.name not in busy \
                    and time.time() - wt.stat().st_mtime >= ORPHAN_AGE_S:
                orphans.append((wt, repo, "?", "no .foreman/card.json: it belongs to no card"))
    return by_key, orphans


def plan(cfg, control, running: dict[str, int], pressure: bool = False, keep_failed: str = "latest") -> list:
    """The worktrees to remove, as (path, repo, key, why). `running` maps a card key to the generation running here.

    A finished task's worktrees (merged, done, cancelled, superseded) go at once, or after `[defaults] gc_days`;
    `pressure` (the disk is below the floor) ignores that grace period. Of an open task, the running generation and
    the verified one (review evidence) stay; of its failed generations `keep_failed` keeps the latest ("latest"),
    all or none. At most `max_failed_worktrees` failed ones stay on this machine, the oldest go first."""
    keep_days = 0.0 if pressure else float((cfg.defaults or {}).get("gc_days", 0))
    by_key, doomed = _listing(cfg, running)
    failed, current = [], {}
    for key, wts in by_key.items():
        rec = control.task(key)
        finished = rec.get("state") in state.RELEASES_HOLDS
        keep = {running[key]} if key in running else set()
        if not finished:
            keep.add((rec.get("verified") or {}).get("generation"))
            if rec.get("state") == "claimed":
                keep.add(rec.get("generation"))             # a run of this task may be starting here
        current[key] = int(rec.get("generation") or 0)
        for wt, repo, gen in wts:
            if gen in keep:
                continue
            if finished:
                if time.time() - wt.stat().st_mtime >= keep_days * 86400:
                    doomed.append((wt, repo, key, rec.get("state")))
            else:
                failed.append((wt, repo, key, gen))
    if keep_failed != "all":
        kept = []
        for item in failed:
            wt, repo, key, gen = item
            if keep_failed == "latest" and gen >= current[key]:          # the card's latest run, and it failed
                kept.append(item)
            else:
                doomed.append((wt, repo, key, f"failed generation {gen}, a newer one exists" if keep_failed == "latest"
                               else f"failed generation {gen}"))
        failed = kept
    cap = int(cfg.max_failed_worktrees or 0)
    if cap >= 0 and len(failed) > cap:
        failed.sort(key=lambda x: x[0].stat().st_mtime)
        for wt, repo, key, _gen in failed[:len(failed) - cap]:
            doomed.append((wt, repo, key, f"over the {cap} kept failed worktrees (max_failed_worktrees)"))
    return doomed


def tree_bytes(path: Path) -> int:
    """Size of a folder, without following links. Slow on a Unity tree (tens of thousands of files): ask only when
    a person asked (`work status -v`), never on a pass or a page load."""
    total, stack = 0, [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        try:
                            total += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            pass
        except OSError:
            pass
    return total


def finished_usage(cfg, control, running: dict[str, int]) -> tuple[int, int]:
    """(folders, bytes) held by worktrees that are due to go: what a collection would free right now."""
    doomed = plan(cfg, control, running, pressure=True, keep_failed=keep_policy(cfg))
    return len(doomed), sum(tree_bytes(wt) for wt, *_ in doomed)


def keep_policy(cfg) -> str:
    v = cfg.keep_failed_worktrees
    if v is True or str(v).lower() in ("all", "true"):
        return "all"
    if v is False or str(v).lower() in ("none", "false", "0"):
        return "none"
    return "latest"


def remove(cfg, doomed: list, log=lambda m: None) -> list[Path]:
    """Remove the worktrees `plan` chose: git forgets each one, then its folder goes. Returns those that are gone."""
    removed = []
    for wt, repo, key, why in doomed:
        repo_dir = cfg.home / "repos" / repo.replace("/", "__")
        if (repo_dir / ".git").exists():
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo_dir, capture_output=True, timeout=900)
        shutil.rmtree(wt, ignore_errors=True)
        if not wt.exists():
            removed.append(wt)
            log(f"collected worktree {wt.parent.name}/{wt.name} ({key}: {why})")
    return removed

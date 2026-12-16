"""Where large job outputs (renders, builds, test reports) go. Never into git.

[artifacts] store = "lan"        path = "\\\\nas\\workcard"   (any shared folder / Tailscale share)
[artifacts] store = "gh-release" repo = "org/workcard-control" (assets on one rolling release)
[artifacts] store = "none"       (keep on the worker; paths are reported only)
"""
from __future__ import annotations

import shutil
from pathlib import Path

from .util import run

RELEASE_TAG = "fm-artifacts"


def put(cfg, key: str, run_id: str, files: list[Path]) -> list[str]:
    if not files:
        return []
    store = cfg.artifacts.get("store", "none")
    prefix = f"{key.replace('/', '__').replace('#', '-')}-{run_id}"
    if store == "lan":
        dest = Path(cfg.artifacts["path"]) / prefix
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        for f in files:
            shutil.copy2(f, dest / f.name)
            out.append(str(dest / f.name))
        return out
    if store == "gh-release":
        repo = cfg.artifacts["repo"]
        if run(["gh", "release", "view", RELEASE_TAG, "-R", repo], check=False).returncode != 0:
            run(["gh", "release", "create", RELEASE_TAG, "-R", repo, "--title", "Workcard artifacts",
                 "--notes", "Rolling artifact store written by Workcard workers."])
        out = []
        for f in files:
            named = f.with_name(f"{prefix}-{f.name}")
            shutil.copy2(f, named)
            run(["gh", "release", "upload", RELEASE_TAG, str(named), "-R", repo, "--clobber"])
            out.append(f"https://github.com/{repo}/releases/download/{RELEASE_TAG}/{named.name}")
        return out
    return [str(f) for f in files]

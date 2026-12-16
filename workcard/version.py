"""The version number: `<BASE>.<commits on main>`, worked out when the package is built (setup.py), never typed.

Until 2026-11-25 pyproject.toml said `version = "0.1.0"` and nobody changed it in 243 commits, so `work --version` on two
machines differed only in the commit beside it. Now the last number is `git rev-list --count HEAD` of the commit
that is installed: 243 commits give 0.1.243, the next merge gives a higher number, and there is no step to forget.

BASE is the only part a person sets: change it for a real release (0.1 -> 0.2, or 1.0).

setup.py loads this file by path in a build environment that has none of Workcard's dependencies, so it imports the
standard library only. At run time the number is read back from the installed distribution (`ui.version()`).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

BASE = "0.2"
# what a build that cannot count commits gets: valid (PEP 440), sorts with BASE.0 and says it is not a real number
UNKNOWN = "0+unknown"


def compose(base: str, count: int | None) -> str:
    """`0.1` and 243 -> `0.1.243`; no count (or a count that cannot be right) -> `0.1.0+unknown`."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return f"{base}.{UNKNOWN}"
    return f"{base}.{count}"


def _git(root: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)
    except Exception:  # no git, a timeout, anything: the build goes on with the fallback
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def commit_count(root: Path) -> int | None:
    """The commits reachable from HEAD in the checkout at `root`, or None when that cannot be known: no git, `root` is
    not the top of a checkout (an unpacked archive inside some other repository would count that one's commits), or the
    clone is shallow (its count is the depth, not the history)."""
    root = Path(root)
    if not (root / ".git").exists():
        return None
    if _git(root, "rev-parse", "--show-prefix") != "":
        return None
    if _git(root, "rev-parse", "--is-shallow-repository") != "false":
        return None
    out = _git(root, "rev-list", "--count", "HEAD")
    return int(out) if out and out.isdigit() else None


def sdist_version(root: Path) -> str | None:
    """The version in PKG-INFO beside setup.py: a source archive has no .git but was built from a checkout that did."""
    try:
        for line in (Path(root) / "PKG-INFO").read_text(encoding="utf-8").splitlines():
            if line.startswith("Version:"):
                return line.split(":", 1)[1].strip() or None
            if not line.strip():
                break
    except Exception:
        pass
    return None


def build_version(root: Path) -> str:
    """What setup.py puts into the package. Never raises: a failed build is a failed install, and that takes a
    worker down."""
    try:
        count = commit_count(root)
        if count is None:
            return sdist_version(root) or compose(BASE, None)
        return compose(BASE, count)
    except Exception:
        return compose(BASE, None)

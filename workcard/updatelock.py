"""The update lock: while the install script replaces the tool folder, no `work` command may run from it.

2026-11-26 (#93): `work update` had stopped every process that held the tool folder, but a script kept starting new
`work approve` commands; one of them held `uv\\tools\\foreman\\Scripts`, the installer failed with "access denied" and
the machine was left with no `foreman` module at all. The install script now writes <FOREMAN_HOME>/update.lock before
it touches the folder and removes it when the folder is whole again (success, failure or rollback), and every `work`
checks for it first (cli.main and __main__) and leaves at once.

This module is read before anything else in Workcard and must stay cheap: the standard library only, no other Workcard
module, one small file read. The lock is two lines, `pid=<the script's pid>` and `since=<unix seconds>`, written by
PowerShell or bash. It is stale after STALE_S (a script that died half-way must not lock the machine out for good).
The script's own commands (`work update --check`, `work worker install`, ...) pass because it sets FOREMAN_UPDATING.
"""
from __future__ import annotations

import os
import sys
import time

NAME = "update.lock"
STALE_S = 20 * 60
EXIT = 75                              # EX_TEMPFAIL: try again later
ENV = "WORKCARD_UPDATING"              # set by the install script for the commands it runs itself
OLD_ENV = "FOREMAN_UPDATING"           # what an install script written before the rename sets


def home_of(argv=None) -> str:
    """The Workcard home this command acts on: `--home X` before the command, else FOREMAN_HOME, else ~/.foreman
    (config.home, without importing it)."""
    args = list(sys.argv[1:] if argv is None else argv)
    for i, a in enumerate(args):
        if a == "--home" and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--home="):
            return a.split("=", 1)[1]
        if not a.startswith("-"):
            break                                  # the command: what follows is its own
    # names.home_dir, written out here: this module imports nothing else of the package
    env = os.environ.get("WORKCARD_HOME") or os.environ.get("FOREMAN_HOME")
    if env:
        return env
    new, old = (os.path.join(os.path.expanduser("~"), d) for d in (".workcard", ".foreman"))
    return old if not os.path.exists(new) and os.path.isdir(old) else new


def read(home, at: float | None = None) -> dict | None:
    """{"pid": int | None, "since": unix seconds} while an update holds the lock; None when there is no lock or it is
    older than STALE_S. A file without a readable `since` counts from its modification time."""
    path = os.path.join(str(home), NAME)
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            text = f.read(400)
        since = os.path.getmtime(path)
    except OSError:
        return None
    pid = None
    for line in text.replace("\x00", "").splitlines():
        key, _, value = line.strip().partition("=")
        try:
            if key == "pid":
                pid = int(value)
            elif key == "since":
                since = float(value)
        except ValueError:
            pass
    at = time.time() if at is None else at
    if at - since > STALE_S:
        return None
    return {"pid": pid, "since": since}


def message(lock: dict) -> str:
    return (f"Workcard is updating on this machine (since {time.strftime('%H:%M', time.localtime(lock['since']))}); "
            "try again in a minute.")


def guard(argv=None) -> None:
    """Leave at once, with one line and exit code 75, while an update holds the lock."""
    if os.environ.get(ENV) or os.environ.get(OLD_ENV):
        return
    lock = read(home_of(argv))
    if lock:
        print(message(lock), file=sys.stderr, flush=True)
        raise SystemExit(EXIT)

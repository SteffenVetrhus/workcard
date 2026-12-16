"""`work events`: the board's state changes as a stream, instead of polling `work status`.

Every state change is appended to `events/<day>.jsonl` in the control repo by the same commit that makes it
(state.emit), so the stream is exactly the control repo's history: complete, ordered, the same on every machine.
`work events --follow --state verified --exec "notify-send {key} {sha}"` turns the poll into a hook.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from .state import EVENTS


def read(root: Path, seen: dict[str, int], since: str = "") -> list[dict]:
    """New events since the offsets in `seen` (file name -> lines read), oldest first. Updates `seen`."""
    out = []
    folder = Path(root) / EVENTS
    if not folder.is_dir():
        return out
    for f in sorted(folder.glob("*.jsonl")):
        if since and f.stem < since[:10]:
            continue
        lines = f.read_text(encoding="utf-8").splitlines()
        start = seen.get(f.name, 0)
        for line in lines[start:]:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not since or ev.get("at", "") >= since:
                out.append(ev)
        seen[f.name] = len(lines)
    return out


def matches(ev: dict, states: list[str] | None, repo: str | None) -> bool:
    return (not states or ev.get("state") in states) and (not repo or ev.get("key", "").startswith(repo + "#"))


def render(ev: dict) -> str:
    sha = f" {ev['sha'][:12]}" if ev.get("sha") else ""
    frm = f"{ev.get('from') or 'new'} -> " if ev.get("from") != ev.get("state") else ""
    return f"{ev.get('at', '')}  {ev.get('key', ''):<24} {frm}{ev.get('state')}{sha}  {ev.get('title', '')[:60]}".rstrip()


HOOK_FIELDS = ("key", "state", "sha", "title", "from", "at")
# What cmd.exe acts on even inside double quotes (%VAR%, !VAR!, a closing quote) or outside them (& | < > ^).
_CMD_UNSAFE = re.compile(r'[&|<>^%!"`\r\n]')


def hook_command(cmd: str, ev: dict, windows: bool | None = None) -> tuple[str, dict]:
    """(the command line with {key}, {state}, {sha}, {title}, {from}, {at} filled in, the event as environment
    variables WORKCARD_EVENT_KEY, ..._TITLE and so on).

    Each value is quoted for the shell that runs it. For a POSIX shell that is shlex.quote. cmd.exe has no quoting
    that holds for every character, so on Windows a value loses the characters cmd acts on (each becomes a space) and
    is put in double quotes; the environment variables carry the exact text for a hook that needs it.
    2026-12-13: shlex.quote was used on Windows too, where single quotes quote nothing: a card titled `Fix x & calc`
    ran `calc` on the machine that followed the events.
    A `{` that is not one of the six names is left as it is (`.format` raised on it, and the follower died)."""
    windows = os.name == "nt" if windows is None else windows
    values = {k: str(ev.get(k) or "") for k in HOOK_FIELDS}
    if windows:
        quoted = {k: '"' + _CMD_UNSAFE.sub(" ", v) + '"' for k, v in values.items()}
    else:
        quoted = {k: shlex.quote(v) for k, v in values.items()}
    try:
        line = cmd.format(**quoted)
    except (KeyError, IndexError, ValueError):
        line = re.sub(r"\{(%s)\}" % "|".join(HOOK_FIELDS), lambda m: quoted[m.group(1)], cmd)
    return line, {f"WORKCARD_EVENT_{k.upper()}": v for k, v in values.items()}


def run_hook(cmd: str, ev: dict) -> int:
    """Run `cmd` through the shell for one event (hook_command)."""
    line, env = hook_command(cmd, ev)
    return subprocess.run(line, shell=True, env={**os.environ, **env}).returncode


def follow(control, states=None, repo=None, since: str = "", exec_: str | None = None, follow_: bool = True,
           interval: float = 15.0, say=print, as_json: bool = False, stop=None) -> int:
    """Print (and optionally hook) matching events. Without `since`, only events from now on are shown when
    following, and today's when not. Returns the number of events printed."""
    seen: dict[str, int] = {}
    control.refresh()
    if follow_ and not since:
        read(control.root, seen)                     # skip the backlog: from now on
    elif not since:
        from .util import iso
        since = iso()[:10]
    count = 0
    while True:
        for ev in read(control.root, seen, since):
            if not matches(ev, states, repo):
                continue
            say(json.dumps(ev, sort_keys=True) if as_json else render(ev))
            if exec_:
                run_hook(exec_, ev)
            count += 1
        since = ""
        if not follow_ or (stop and stop()):
            return count
        time.sleep(interval)
        control.refresh()

"""Console output for the commands people read: colour, a few symbols, columns that line up, rows that fit the window,
ages in words and local clock times. Standard library only (2026-11-27: the owner asked for `work` output that reads well
in a terminal; no dependency such as `rich`).

The rules every helper keeps:
- Colour only on a terminal (ui.enabled): never when piped, with NO_COLOR, TERM=dumb, FOREMAN_PLAIN=1 / FM_PLAIN=1 or
  `work --plain`, or when the Windows console refuses ANSI escapes. Agents and scripts read `work` through pipes, so piped
  output is plain text with stable wording and no escape codes.
- Symbols (`●`, `·`, `…`) only where colour is on and the stream can encode them; ASCII (`*`, `-`, `...`) otherwise.
  2026-11-24: a cp1252 console turned one `≈` into a traceback (tests/test_cli_console_encoding.py).
- A row never wraps: it is cut to the width with an ellipsis. The width is the terminal's (one column less, since cmd.exe
  starts an empty line after a full one), FOREMAN_WIDTH when set, and no limit when piped (nothing a reader needs is cut).
"""
from __future__ import annotations

import functools
import re
import shutil
import sys
import unicodedata
from datetime import datetime, timezone

from . import names
from . import ui

# name: (fancy, ascii)
SYMBOLS = {
    "up": ("●", "*"), "down": ("○", "o"), "warn": ("▲", "!"), "paused": ("■", "="), "dot": ("·", "-"),
    "ellipsis": ("…", "..."), "arrow": ("→", "->"), "ok": ("✔", "ok"), "fail": ("✖", "x"), "run": ("▸", ">"),
    "approx": ("≈", "~"),
}
VERBOSE_ENV = "WORKCARD_VERBOSE"      # each also read by its first name, FOREMAN_... (names.getenv)
PLAIN_ENV = "WORKCARD_PLAIN"
WIDTH_ENV = "WORKCARD_WIDTH"
_SGR = re.compile(r"\x1b\[[0-9;]*m")
_TOKEN = re.compile(r"(\x1b\[[0-9;]*m)")
_RESET = "\x1b[0m"


# -- what this stream can show ----------------------------------------------------------------------------------------
def color(stream=None) -> bool:
    """Colour for `stream` (default stdout): ui.enabled() for stdout; another stream also has to be a terminal."""
    if stream is None or stream is sys.stdout:
        return ui.enabled()
    try:
        return ui.enabled() and stream.isatty()
    except (AttributeError, ValueError):
        return False


def can_encode(text: str, stream=None) -> bool:
    """True when `stream` (default stdout) can write `text` without a replacement character."""
    enc = getattr(stream or sys.stdout, "encoding", None) or "ascii"
    try:
        text.encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def sym(name: str, stream=None) -> str:
    """The symbol `name`: its Unicode form on a coloured terminal that can encode it, its ASCII form everywhere else
    (piped output is the same on every machine, whatever its code page)."""
    fancy, plain = SYMBOLS[name]
    return fancy if color(stream) and can_encode(fancy, stream) else plain


def sep(stream=None) -> str:
    """The separator between items on one line: ` · ` on a terminal that shows it, `, ` everywhere else."""
    return f" {sym('dot', stream)} " if color(stream) and can_encode(SYMBOLS["dot"][0], stream) else ", "


def paint(text: str, style: str) -> str:
    """`text` in a ui.STYLES style (ok, warn, err, dim, accent, bold) on a terminal; unchanged everywhere else."""
    return ui.paint(text, style)


def verbose() -> bool:
    return bool(names.getenv(VERBOSE_ENV))


# -- widths -----------------------------------------------------------------------------------------------------------
def _cols(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def visible(text: str) -> int:
    """The columns `text` takes on a terminal: colour escapes take none, wide (CJK) characters two."""
    return sum(_cols(ch) for ch in _SGR.sub("", text))


def width(stream=None) -> int | None:
    """The width rows are cut to: FOREMAN_WIDTH when set; the terminal's width less one on a terminal; None (no limit)
    when the output is piped, so an agent reading it gets every word."""
    raw = names.getenv(WIDTH_ENV)
    if raw:
        try:
            return max(int(raw), 20)
        except ValueError:
            pass
    s = stream or sys.stdout
    try:
        tty = s.isatty()
    except (AttributeError, ValueError):
        tty = False
    if not tty:
        return None
    return max(shutil.get_terminal_size((100, 24)).columns - 1, 40)


def fit(text: str, w: int | None, stream=None) -> str:
    """`text` cut to `w` visible columns with an ellipsis; unchanged when it fits or `w` is None. Colour escapes are
    kept whole and a colour open at the cut is closed. Only the first line of `text` is kept: a row never wraps."""
    text = text.split("\n", 1)[0].rstrip("\r")
    if w is None or visible(text) <= w:
        return text
    dots = sym("ellipsis", stream)
    room = max(w - len(dots), 0)
    out, used, open_ = [], 0, False
    for tok in _TOKEN.split(text):
        if not tok:
            continue
        if tok.startswith("\x1b"):
            out.append(tok)
            open_ = tok not in (_RESET, "\x1b[m")
            continue
        for ch in tok:
            c = _cols(ch)
            if used + c > room:
                break
            out.append(ch)
            used += c
        else:
            continue
        break
    return "".join(out).rstrip() + dots + (_RESET if open_ else "")


def pad(text: str, n: int, right: bool = False) -> str:
    gap = " " * max(n - visible(text), 0)
    return gap + text if right else text + gap


def columns(rows: list[list[str]], gap: int = 2, right: set[int] = frozenset(), indent: str = "") -> list[str]:
    """Rows of cells as aligned lines: every column but the last padded to its widest visible cell. `right` names the
    columns aligned to the right (numbers). Empty trailing cells are dropped from a line, never padded."""
    if not rows:
        return []
    n = max(len(r) for r in rows)
    widths = [max((visible(r[i]) for r in rows if i < len(r)), default=0) for i in range(n)]
    out = []
    for r in rows:
        cells = list(r)
        while cells and cells[-1] == "":
            cells.pop()
        parts = [pad(c, widths[i], i in right) if i < len(cells) - 1 else (pad(c, widths[i], True) if i in right else c)
                 for i, c in enumerate(cells)]
        out.append((indent + (" " * gap).join(parts)).rstrip())
    return out


# -- time -------------------------------------------------------------------------------------------------------------
def ago(seconds: float | int | None) -> str:
    """An age in words: `48 s`, `4 min`, `2 h`, `3 d`. "?" when unknown."""
    if seconds is None:
        return "?"
    s = max(int(seconds), 0)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 2 * 86400:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def age_of(value, at: datetime | None = None) -> float | None:
    """Seconds since an ISO time (or datetime); None when it does not parse."""
    d = _parse(value)
    if d is None:
        return None
    return ((at or datetime.now(timezone.utc)) - d).total_seconds()


def clock(value, at: datetime | None = None, tz=None) -> str:
    """An ISO time as this machine's local clock: `10:12` today, `Fri 27 Nov 10:12` on another day. The raw value
    when it does not parse. `tz` (tests) replaces the local zone."""
    d = _parse(value)
    if d is None:
        return str(value or "?")
    here = d.astimezone(tz) if tz else d.astimezone()
    today = (at or datetime.now(timezone.utc)).astimezone(tz) if tz else (at or datetime.now(timezone.utc)).astimezone()
    if here.date() == today.date():
        return here.strftime("%H:%M")
    return f"{here.strftime('%a')} {here.day} {here.strftime('%b %H:%M')}"


def now_line(at: datetime | None = None, tz=None) -> str:
    """`Fri 27 Nov 10:12`: the local time now, for a heading."""
    d = (at or datetime.now(timezone.utc))
    d = d.astimezone(tz) if tz else d.astimezone()
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b %H:%M')}"


# -- card keys --------------------------------------------------------------------------------------------------------
def repo_names(cfg) -> list[str]:
    try:
        return [r.name for r in cfg.repos]
    except Exception:
        return []


def short_key(key: str, repos: list[str]) -> str:
    """`#2091` for `owner/repo#2091` when that is the only repo configured; the full key otherwise."""
    if len(repos) == 1 and str(key).startswith(repos[0] + "#"):
        return "#" + str(key).rpartition("#")[2]
    return str(key)


@functools.lru_cache(maxsize=1)
def command_words() -> tuple[str, ...]:
    """The top-level command names (`accept`, `why`, ...), longest first, read from the real parser once."""
    import argparse
    from .cli import build_parser
    for action in build_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return tuple(sorted(action.choices, key=len, reverse=True))
    return ()


def short_keys(text: str, repos: list[str]) -> str:
    """Every key in `text` shortened as short_key does. In a command (`work accept owner/repo#12 ...`) the key becomes the
    bare number (`work accept 12 ...`): a pasted `#12` starts a comment in PowerShell and in bash, and work accepts both."""
    if len(repos) != 1 or not text:
        return text
    r = re.escape(repos[0])
    # "work" is also a word: only a real command counts (`work accept`), not prose ("the work on owner/repo#12")
    cmds = "|".join(command_words())
    text = re.sub(rf"(\b(?:work|workcard|fm) (?:{cmds})(?: [a-z][\w-]*)? ){r}#(\d+)", r"\g<1>\2", text)
    return re.sub(rf"{r}#(\d+)", r"#\1", text)


# -- chatter ----------------------------------------------------------------------------------------------------------
_last_said: list[str] = []


def progress(text: str, stream=None) -> None:
    """A progress note (`waiting for the control repo...`, `asking GitHub who you are...`) on stderr. On a terminal it
    is shown once (a repeat of the same note is dropped); piped, it is dropped unless verbose (-v or FOREMAN_VERBOSE=1),
    so scripts and agents read only the answer (2026-11-27: the owner filtered these out by hand)."""
    s = stream or sys.stderr
    try:
        tty = s.isatty()
    except (AttributeError, ValueError):
        tty = False
    if not tty and not verbose():
        return
    if tty and not verbose() and _last_said and _last_said[-1] == text:
        return
    _last_said[:] = [text]
    print(paint(text, "dim") if color(s) else text, file=s, flush=True)

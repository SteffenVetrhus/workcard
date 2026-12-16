"""Console styling for the human commands (`work update`, `work setup`, `work doctor`, `work worker install`, the demos).

Standard library only. Every helper returns or prints the plain, undecorated text whenever styling is off, so
piped output, logs, `--json`, the MCP server (which speaks over stdout) and the test suite see exactly the
text they always did. Styling is off when stdout is not a terminal, NO_COLOR is set, TERM=dumb, FM_PLAIN=1 is set,
or the Windows console refuses ANSI escapes.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
from contextlib import contextmanager

# The wordmarks, built letter by letter so every row is the same width (a hand-typed block drifts).
_ASCII = {                                   # figlet's standard letters, unsmushed
    "W": ["__        __", "\\ \\      / /", " \\ \\ /\\ / / ", "  \\ V  V /  ", "   \\_/\\_/   "],
    "O": ["  ___  ", " / _ \\ ", "| | | |", "| |_| |", " \\___/ "],
    "R": [" ____  ", "|  _ \\ ", "| |_) |", "|  _ < ", "|_| \\_\\"],
    "K": [" _  __", "| |/ /", "| ' / ", "| . \\ ", "|_|\\_\\"],
    "C": ["  ____ ", " / ___|", "| |    ", "| |___ ", " \\____|"],
    "A": ["    _    ", "   / \\   ", "  / _ \\  ", " / ___ \\ ", "/_/   \\_\\"],
    "D": [" ____  ", "|  _ \\ ", "| | | |", "| |_| |", "|____/ "],
}
_GLYPHS = {
    "W": ["██╗    ██╗", "██║    ██║", "██║ █╗ ██║", "██║███╗██║", "╚███╔███╔╝", " ╚══╝╚══╝ "],
    "O": [" ██████╗ ", "██╔═══██╗", "██║   ██║", "██║   ██║", "╚██████╔╝", " ╚═════╝ "],
    "R": ["██████╗ ", "██╔══██╗", "██████╔╝", "██╔══██╗", "██║  ██║", "╚═╝  ╚═╝"],
    "K": ["██╗  ██╗", "██║ ██╔╝", "█████╔╝ ", "██╔═██╗ ", "██║  ██╗", "╚═╝  ╚═╝"],
    "C": [" ██████╗", "██╔════╝", "██║     ", "██║     ", "╚██████╗", " ╚═════╝"],
    "A": [" █████╗ ", "██╔══██╗", "███████║", "██╔══██║", "██║  ██║", "╚═╝  ╚═╝"],
    "D": ["██████╗ ", "██╔══██╗", "██║  ██║", "██║  ██║", "██████╔╝", "╚═════╝ "],
}
WORDMARK = "WORKCARD"
LOGO = ["".join(_ASCII[ch][row] for ch in WORDMARK).rstrip() for row in range(5)]   # terminals without UTF-8
BLOCK_LOGO = ["".join(_GLYPHS[ch][row] for ch in WORDMARK) for row in range(6)]
TAGLINE = "quantified parallel agent work"

GRADIENT = (51, 45, 39, 75, 111)          # 256-colour fallback: cyan to periwinkle, one per logo line
SWEEP = ((0x2E, 0xE6, 0xD6), (0x3A, 0x9B, 0xF0), (0x8A, 0x6C, 0xF6), (0xE0, 0x5C, 0xC8))   # truecolour stops
STYLES = {"ok": "32;1", "warn": "33;1", "err": "31;1", "dim": "2", "accent": "36;1", "bold": "1"}
_vt: bool | None = None


def _tty() -> bool:
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _enable_vt() -> bool:
    """Windows consoles need ENABLE_VIRTUAL_TERMINAL_PROCESSING before they render escapes; try it once."""
    global _vt
    if _vt is None:
        if os.name != "nt":
            _vt = True
        else:
            try:
                import ctypes
                k32 = ctypes.windll.kernel32
                handle = k32.GetStdHandle(-11)
                mode = ctypes.c_ulong()
                _vt = bool(k32.GetConsoleMode(handle, ctypes.byref(mode))
                           and k32.SetConsoleMode(handle, mode.value | 0x0004))
            except Exception:
                _vt = False
    return _vt


def enabled() -> bool:
    if (os.environ.get("FM_PLAIN") or os.environ.get("WORKCARD_PLAIN") or os.environ.get("FOREMAN_PLAIN")
            or os.environ.get("NO_COLOR")
            or os.environ.get("TERM") == "dumb"):
        return False
    return _tty() and _enable_vt()


def unicode_ok() -> bool:
    return (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "") == "utf8"


def _color256() -> bool:
    term = os.environ.get("TERM", "")
    return "256" in term or bool(os.environ.get("COLORTERM") or os.environ.get("WT_SESSION")) or os.name == "nt"


def paint(text: str, style: str) -> str:
    if not enabled():
        return text
    return f"\x1b[{STYLES[style]}m{text}\x1b[0m"


def _truecolor() -> bool:
    return os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit") or bool(os.environ.get("WT_SESSION"))


def _gradient(text: str, n: int) -> str:
    code = f"38;5;{n}" if _color256() else "36"
    return f"\x1b[{code};1m{text}\x1b[0m"


def _mix(t: float) -> tuple[int, int, int]:
    """The colour at position t (0..1) along SWEEP."""
    t = min(max(t, 0.0), 1.0) * (len(SWEEP) - 1)
    i = min(int(t), len(SWEEP) - 2)
    f = t - i
    a, b = SWEEP[i], SWEEP[i + 1]
    return tuple(round(a[k] + (b[k] - a[k]) * f) for k in range(3))


def sweep(text: str, offset: float = 0.0, span: int | None = None) -> str:
    """Paint text with a left-to-right truecolour gradient (diagonal across rows when each row gets an offset).
    Whitespace is left unpainted so the escapes stay few. Plain text when styling or truecolour is off."""
    if not enabled() or not _truecolor():
        return text
    span = span or max(len(text), 1)
    out = []
    for i, ch in enumerate(text):
        if ch == " ":
            out.append(ch)
            continue
        r, g, b = _mix(i / span + offset)
        out.append(f"\x1b[38;2;{r};{g};{b};1m{ch}")
    return "".join(out) + "\x1b[0m"


def rgb(text: str, hex_: str, bg: bool = False) -> str:
    """Paint text in a #rrggbb colour (truecolour terminals only; plain otherwise)."""
    if not enabled() or not _truecolor():
        return text
    r, g, b = (int(hex_[i:i + 2], 16) for i in (0, 2, 4))
    return f"\x1b[{48 if bg else 38};2;{r};{g};{b}m{text}\x1b[0m"


def width() -> int:
    return shutil.get_terminal_size((80, 24)).columns


# -- one-line status helpers: return the text, decorated only when styling is on ---------------------------------
def _glyph(fancy: str, ascii_: str) -> str:
    return fancy if unicode_ok() else ascii_


def step(text: str) -> str:
    return f"{paint(_glyph('▸', '>'), 'accent')} {text}" if enabled() else text


def ok(text: str) -> str:
    return f"{paint(_glyph('✔', 'ok'), 'ok')} {text}" if enabled() else text


def warn(text: str) -> str:
    return f"{paint(_glyph('⚠', '!'), 'warn')} {text}" if enabled() else text


def fail(text: str) -> str:
    return f"{paint(_glyph('✖', 'x'), 'err')} {text}" if enabled() else text


def say(text: str = "") -> None:
    print(text, flush=True)


# -- larger pieces -----------------------------------------------------------------------------------------------
def logo_lines() -> list[str]:
    """The wordmark this terminal can show: blocks on UTF-8, ASCII otherwise."""
    return BLOCK_LOGO if unicode_ok() else LOGO


def version() -> str:
    """The installed package's version, `0.1.<commits on main>` (version.py); "dev" from a checkout never installed."""
    try:
        from .names import installed_version
        return installed_version()
    except Exception:
        return "dev"


def rule(title: str = "", fill: str | None = None, w: int | None = None) -> str:
    """A section rule: `── TITLE ─────────`. Plain mode returns the bare title."""
    if not enabled():
        return title
    fill = fill or _glyph("─", "-")
    w = min(w or width(), 100)
    head = f"{fill * 2} {title} " if title else ""
    return paint(fill * 2, "dim") + (f" {paint(title, 'accent')} " if title else "") + paint(fill * max(w - len(head) - 2, 3), "dim")


def mark(subtitle: str = "") -> None:
    """The one-line wordmark for commands people run often (`work status`): the big logo every poll is noise."""
    if not enabled():
        return
    glyph = _glyph("▰▰▰", "===")
    name = sweep(WORDMARK, span=7) if _truecolor() else paint(WORDMARK, "accent")
    dot = _glyph("·", "-")
    say(f"{sweep(glyph, span=3) if _truecolor() else paint(glyph, 'accent')} {name}  "
        + paint(f"{subtitle}  {dot}  v{version()}" if subtitle else f"v{version()}", "dim"))


def banner(subtitle: str = "") -> None:
    """The wordmark with a gradient, the tagline and a dim subtitle. Prints nothing when styling is off (callers
    keep their own heading line), and a one-line mark when the terminal is too narrow for it."""
    if not enabled():
        return
    art = logo_lines()
    if width() < max(len(l) for l in art) + 2:
        say(paint(WORDMARK, "accent") + (f"  {paint(subtitle, 'dim')}" if subtitle else ""))
        return
    say()
    if _truecolor():
        span = max(len(l) for l in art)
        for row, line in enumerate(art):
            say("  " + sweep(line, offset=row * 0.04, span=span + 6))
    else:
        for line, n in zip(art, GRADIENT + GRADIENT[-1:]):
            say("  " + _gradient(line, n))
    dot = _glyph("·", "-")
    meta = f"{TAGLINE}  {dot}  v{version()}" + (f"  {dot}  {subtitle}" if subtitle else "")
    say("  " + paint(meta, "dim"))
    say()

def panel(lines: list[str], title: str = "") -> str:
    """A boxed block. Plain mode returns the lines unchanged, so the text stays grep-able in logs."""
    if not enabled():
        return "\n".join(lines)
    u = unicode_ok()
    tl, tr, bl, br, h, v = ("╭", "╮", "╰", "╯", "─", "│") if u else ("+", "+", "+", "+", "-", "|")
    inner = max([len(l) for l in lines] + [len(title) + 2, 20])
    inner = min(inner, max(20, width() - 4))
    head = f" {title} " if title else ""
    top = paint(tl + h + head + h * (inner + 1 - len(head)) + tr, "accent")
    rows = [f"{paint(v, 'accent')} {l[:inner]:<{inner}} {paint(v, 'accent')}" for l in lines]
    return "\n".join([top, *rows, paint(bl + h * (inner + 2) + br, "accent")])


# -- text that fits the window: wrapping, numbered steps, a box that is always drawn ------------------------------
_SGR = re.compile(r"\x1b\[[0-9;]*m")
_TOKENS = re.compile(r"(\x1b\[[0-9;]*m| +)")
_RESET = "\x1b[0m"


def visible(text: str) -> int:
    """The number of columns `text` takes: its length without colour escapes."""
    return len(_SGR.sub("", text))


def wrap_width() -> int | None:
    """The width to wrap at: one less than the terminal's (cmd.exe starts an empty line after a full one), or None
    when stdout is not a terminal (piped output and logs keep their long lines, byte for byte, so nothing that
    reads them changes)."""
    return max(width() - 1, 40) if _tty() else None


def wrap(text: str, w: int | None, first: str = "", hang: str = "") -> list[str]:
    """`text` as lines of at most `w` columns: the first starts with `first`, the others with `hang` (a hanging
    indent). Breaks at spaces; a word longer than a line is cut. Colour escapes take no room and are never cut:
    a colour that is open at a break is closed there and opened again on the next line. `w` None (or 0): one line
    per paragraph, unwrapped."""
    if not w:
        return [(first if i == 0 else hang) + p for i, p in enumerate(text.split("\n"))]
    w = max(w, len(hang) + 12, visible(first) + 12)
    out: list[str] = []
    active: list[str] = []                         # the colour escapes open at this point
    for para in text.split("\n"):
        prefix = first if not out else hang
        cur, used, gap, started = [prefix, *active], visible(prefix), 0, False

        def new_line():                # reads `active` as it is when called, on purpose: it changes as tokens go by
            nonlocal cur, used, gap, started
            out.append("".join(cur).rstrip(" ") + (_RESET if active else ""))  # noqa: B023
            cur, used, gap, started = [hang, *active], len(hang), 0, False  # noqa: B023

        for tok in _TOKENS.split(para):
            if not tok:
                continue
            if tok.startswith("\x1b"):
                cur.append(tok)
                active = [] if tok in (_RESET, "\x1b[m") else [*active, tok]
            elif tok.isspace():
                gap = len(tok)
            else:
                if started and used + gap + len(tok) > w:
                    new_line()
                if started or not out or gap:      # keep a paragraph's own indent, drop the space at a break
                    cur.append(" " * gap)
                    used += gap
                gap = 0
                while used + len(tok) > w:         # a word longer than the line: cut it
                    room = w - used
                    cur.append(tok[:room])
                    tok = tok[room:]
                    new_line()
                cur.append(tok)
                used += len(tok)
                started = True
        out.append("".join(cur).rstrip(" "))
    return out


STAGE = {"ok": ("✔", "ok", "ok"), "work": ("▸", "..", "accent"), "warn": ("⚠", "warn", "warn"),
         "fail": ("✖", "FAIL", "err"), "todo": ("·", "", "dim")}


def arrow() -> str:
    return "→" if enabled() and unicode_ok() else "->"


def stage(n: int, total: int, state: str, text: str, w: int | None = None) -> str:
    """One numbered step of a sequence on one line: `  [3/8] ok    Worker stopped`. `state` is ok, work, warn, fail
    or todo. The mark is a coloured glyph on a terminal that shows them, the ASCII word everywhere else; long text
    wraps under itself on a terminal."""
    fancy, plain, style = STAGE[state]
    mark = fancy.ljust(2) if enabled() and unicode_ok() else plain.ljust(4)
    head = f"  {paint(f'[{n}/{total}]', 'dim')} {paint(mark, style)}  "
    return "\n".join(wrap(text, w or wrap_width(), first=head, hang=" " * visible(head)))


def box(rows: list, title: str = "", style: str = "accent", w: int | None = None) -> str:
    """A box that is always drawn (panel() returns bare lines when styling is off): rounded Unicode corners on a
    terminal that shows them, `+--` and `|` everywhere else, colour only on a terminal. A row is a line of text or
    a (label, text) pair; the text wraps inside the box and continues under itself, after the label."""
    fancy = enabled() and unicode_ok()
    tl, tr, bl, br, h, v = ("╭", "╮", "╰", "╯", "─", "│") if fancy else ("+", "+", "+", "+", "-", "|")
    total = max(w or min(width() - 1, 100), len(title) + 12, 40)
    inner = total - 4
    body: list[str] = []
    for row in rows:
        label, text = row if isinstance(row, tuple) else ("", row)
        body += wrap(text, inner, first=label, hang=" " * visible(label))
    edge = paint(v, style)
    top = tl + h * 2 + (f" {title} " if title else h * 2) + h * (total - 6 - len(title)) + tr
    return "\n".join([paint(top, style),
                      *(f"{edge} {l}{' ' * (inner - visible(l))} {edge}" for l in body),
                      paint(bl + h * (total - 2) + br, style)])


@contextmanager
def spinner(text: str, say=say):
    """Animate `text` on a terminal while the body runs. Without styling it says the text once, which is what the
    callers printed before. The body must not print while it runs (it would fight the animation)."""
    if not enabled():
        say(text)
        yield
        return
    frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if unicode_ok() else "|/-\\"
    stop = threading.Event()

    def spin():
        i = 0
        while not stop.wait(0.1):
            sys.stdout.write(f"\r\x1b[2K{paint(frames[i % len(frames)], 'accent')} {text}")
            sys.stdout.flush()
            i += 1

    t = threading.Thread(target=spin, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()
        say(step(text))


def narrate(text: str) -> str:
    """Demo narration: highlight "1. " step headings, dim the indented detail lines. Plain text when styling is off."""
    if not enabled():
        return text
    out = []
    for line in text.split("\n"):
        m = re.match(r"^(\d+\. )(.*)$", line)
        if m:
            line = paint(m.group(1), "accent") + paint(m.group(2), "bold")
        elif line.startswith("     "):
            line = paint(line, "dim")
        out.append(line)
    return "\n".join(out)


# -- the status board --------------------------------------------------------------------------------------------
# GitHub label colours, so a chip on the terminal matches the label on the issue.
STATE_COLORS = {"proposed": "c5def5", "planned": "bfd4f2", "ready": "2ea043", "claimed": "fbca04",
                "verified": "388bfd", "accepted": "1f6feb", "merged": "8957e5", "done": "8957e5",
                "blocked": "f85149", "cancelled": "8b949e", "superseded": "8b949e", "review": "388bfd"}
STATE_STYLE = {"ready": "ok", "claimed": "warn", "verified": "accent", "accepted": "accent", "blocked": "err",
               "cancelled": "dim", "superseded": "dim", "done": "dim", "merged": "dim"}
SECTIONS = ("NEEDS YOU", "WORKERS", "CLAIMS", "MANDATES", "BOARD ")
FLAGS = {"SILENT": "err", "EXPIRED": "err", "INVALID CARD": "err", "NOT-APPROVED": "warn",
         "PAUSED here": "warn", "paused at your limit": "warn", "TEAM PAUSED": "err", "LIMIT:": "warn",
         "needs-plan": "warn", "needs work approve": "warn", "STARVING": "err", "waits for work approve": "warn",
         "UPDATE FAILED": "err"}


def chip(state: str, w: int = 0) -> str:
    """A state as a coloured chip: ` ready ` on its label colour (truecolour), else a coloured word. `w` pads the
    label so a column of chips lines up."""
    if not enabled():
        return state
    state_ = state
    state = state.ljust(w)
    if _truecolor() and state_ in STATE_COLORS:
        return f"\x1b[1;38;2;13;17;23;48;2;{';'.join(str(int(STATE_COLORS[state_][i:i + 2], 16)) for i in (0, 2, 4))}m" \
               f" {state} \x1b[0m"
    return paint(state, STATE_STYLE.get(state_, "bold"))


def meter(used: float, cap: float, cells: int = 12) -> str:
    """A bar of `cells` that fills green, then amber past 75%, red at the cap. Empty when styling is off."""
    if not enabled() or cap <= 0:
        return ""
    frac = min(used / cap, 1.0)
    full = round(frac * cells)
    on, off = (_glyph("█", "#"), _glyph("░", "."))
    style = "err" if frac >= 1 else ("warn" if frac >= 0.75 else "ok")
    return paint(on * full, style) + paint(off * (cells - full), "dim")


def tally(states: dict[str, int], cells: int = 40) -> str:
    """One stacked bar for the whole board, each state its share in its colour, with a legend under it."""
    total = sum(states.values())
    if not enabled() or not total:
        return ""
    order = [s for s in STATE_COLORS if states.get(s)]
    bar, block = "", _glyph("█", "#")
    for s in order:
        n = max(1, round(states[s] / total * cells))
        bar += rgb(block * n, STATE_COLORS[s]) if _truecolor() else paint(block * n, STATE_STYLE.get(s, "bold"))
    legend = "  ".join(f"{chip(s)} {states[s]}" for s in order)
    return f"  {bar}\n  {legend}"


_SPEND = re.compile(r"([\w.-]+): (\$?)([\d,]+(?:\.\d+)?)/\$?([\d,]+(?:\.\d+)?)")


def board(lines: list[str]) -> str:
    """Restyle `work status` lines for a terminal: section rules, state chips, red/amber flags, spend meters and a
    tally of the board. Plain mode returns the lines joined, byte for byte."""
    if not enabled():
        return "\n".join(lines)
    out, states = [], {}
    for line in lines:
        m = re.match(r"^\s+#\d+\s+fm:(\w+)", line)
        if m:
            states[m.group(1)] = states.get(m.group(1), 0) + 1
    for line in lines:
        if line.startswith(SECTIONS):
            out.append("")
            out.append(rule(line))
            continue
        if line.startswith(("SPEND TODAY", "SPEND MONTH", "BUDGETS")):
            head, rest = line[:11], line[11:]
            def spend(m):
                used, cap = (float(x.replace(",", "")) for x in (m.group(3), m.group(4)))
                return f"{m.group(0)} {meter(used, cap)}"
            out.append(paint(head, "accent") + _SPEND.sub(spend, rest))
            continue
        m = re.match(r"^(\s+#\d+\s+)fm:(\w+)(\s*)(.*)$", line)
        if m:
            line = paint(m.group(1), "bold") + chip(m.group(2), 10) + "  " + m.group(4)
        line = re.sub(r"(?<=\s)up(?=\s)", paint(_glyph("●", "*"), "ok") + " up", line, count=1) \
            if re.match(r"^  \S+\s+up\s", line) else line
        reason = ""
        if "  ← " in line:                                  # work status: why a ready card is not running
            line, reason = line.split("  ← ", 1)
            reason = "  " + paint(_glyph("←", "<-") + " " + reason, "dim")
        for flag, style in FLAGS.items():
            if flag in line:
                line = line.replace(flag, paint(flag, style))
        out.append(line + reason)
    bar = tally(states)
    if bar:
        out += ["", rule("TALLY"), bar]
    return "\n".join(out)


def splash(commands: list[tuple[str, str]]) -> str:
    """What bare `work` shows on a terminal: the wordmark and a few commands to start from."""
    width_ = max(len(c) for c, _ in commands)
    rows = [f"{paint(c.ljust(width_), 'accent')}  {paint(d, 'dim') if enabled() else d}" for c, d in commands]
    if not enabled():
        return "\n".join(rows)
    return "\n".join(f"  {r}" for r in rows)

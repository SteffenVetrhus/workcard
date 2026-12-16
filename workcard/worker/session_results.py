"""Reading what a review, triage or director session left behind: its result file, its final message, the command it printed.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .. import amend, director, state
from ..runtools import TRIAGE_ACTIONS
from ..util import (iso, write_json)


def director_from_output(run_dir: Path) -> None:
    """A local director whose `work director ...` command could not run still printed it: record it from its output,
    as `verdict_from_output` does for a reviewer. A file the command (or the agent itself) did write wins."""
    if _reviewer_json(run_dir / "director.json").get("action") in director.ACTIONS:
        return
    try:
        text = (run_dir / "agent.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    events = _event_texts(text)
    raw = (director.parse_command(events) if events else None) or director.parse_command(text)
    if raw:
        write_json(run_dir / "director.json", {**raw, "at": iso(), "from": "output"})


LEAD_COMMAND = re.compile(r'(?:work|workcard|fm)\s+(verdict|triage)\s+(pass|defect|retry|split|escalate)\s+--note\s+(["\'])((?:\\.|(?!\3).)*)\3[\s`*_.]*$',
                          re.S | re.M)    # a note never runs past its own closing quote into a later line. Markdown fences or bold


def automated_verdict(v: dict) -> dict:
    """An automated reviewer's or lead's verdict as it is recorded. `pass-with-followup` records a person's decision
    to accept over an open finding, so an agent that writes it (to its verdict file, or by naming the card itself as
    the follow-up) has not passed the work: it is recorded as a defect with its note, and the round files the
    correction as for any defect. 2026-11-09 review of #57: an agent could otherwise turn a defect into a pass."""
    if (v or {}).get("verdict") != state.PASS_WITH_FOLLOWUP:
        return v
    why = (f"recorded as a defect: the reviewer answered pass-with-followup (follow-up {v.get('followup') or 'none named'}), "
           "which only a person may record (work review --verdict pass-with-followup)")
    note = "\n\n".join(x for x in (why, str(v.get("note") or "").strip()) if x)
    return {**v, "verdict": "defect", "note": note}


def verdict_from_output(run_dir: Path) -> None:
    """A local reviewer whose `work verdict` / `work triage` command could not run still printed it: record it from its
    output. 2026-11-08: inside Codex's workspace-write sandbox the uv `work` launcher fails ("uv trampoline failed to
    canonicalize script path"), so every Codex review ended with "gave no verdict". A file the command did write wins."""
    v, t = _reviewer_json(run_dir / "verdict.json"), _reviewer_json(run_dir / "triage.json")
    if v.get("verdict") in state.VERDICTS or t.get("action") in TRIAGE_ACTIONS:
        return
    try:
        text = (run_dir / "agent.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    events = _event_texts(text)       # a JSONL event stream (any vendor): the line sits inside escaped JSON strings
    source = events if events and parse_lead_command(events) else text
    cmd = parse_lead_command(source)
    if cmd:
        kind, action, note = cmd
        write_json(run_dir / ("verdict.json" if kind == "verdict" else "triage.json"),
                   {("verdict" if kind == "verdict" else "action"): action, "note": note[:3000], "at": iso(),
                    "from": "output", **_amend_of(source, action)})


def _reviewer_json(path: Path) -> dict:
    """A verdict or triage file as the reviewer wrote it, which may be UTF-8 with a BOM or UTF-16 (Windows PowerShell
    5.1 `Out-File`). A readable one is rewritten as plain UTF-8 so every later `read_json` sees it; else {}."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return {}
    for enc in ("utf-8-sig", "utf-16"):
        try:
            data = json.loads(raw.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            if enc != "utf-8-sig" or raw.startswith(b"\xef\xbb\xbf"):
                write_json(Path(path), data)
            return data
    return {}


def _amend_of(text: str, action: str) -> dict:
    """{"amend": {...}} for an amend command parsed from a lead's output, else {}."""
    am = amend.parse_command(text or "") if action == "amend" else None
    return {"amend": am[1]} if am else {}


SHELL_WRAPPER = re.compile(r"""\s-(?:Command|c)\s+(["'])(.*)\1\s*$""", re.S | re.I)


SHELL_TOOLS = ("bash", "powershell", "shell", "run_command", "run_shell_command", "run_terminal_cmd", "exec_command")


def _shell_command(c: str) -> str:
    m = SHELL_WRAPPER.search(c)
    return m.group(2) if m else c


def _event_texts(log: str) -> str:
    """What a session's agent ran and said, decoded from its JSONL event stream: shell commands first (unwrapped from
    a `powershell -Command '...'` / `sh -c '...'` wrapper), then what it said in order, then the stream's own final
    result, so a decision in its last message wins. Empty when the log holds no such events (plain text output).
    Never the text of a tool result or of the brief: a file the agent read may quote a command it did not give.

    Read:
    - Codex (`codex exec --json`): `item.completed` items of type command_execution and agent_message;
    - Claude (`claude -p --output-format stream-json`): `assistant` events, whose message content holds `text` blocks
      and `tool_use` blocks (a Bash or PowerShell command), and the closing `result` event's `result`;
    - Antigravity (`agy --output-format stream-json`): `step_update` events of an `agent_response` step, whose
      `text_delta` pieces are joined per step, and the closing `result` event's `response`;
    - Gemini CLI style: `message` events of role assistant (a string, in pieces when `delta` is set), `tool_use`
      events with a `command` parameter, and the `result` event.

    2026-11-26: only the Codex shapes were read. A Claude or Antigravity session that printed its `work verdict ...`
    line (the command was refused, or `work` was not on its path) has it inside escaped JSON strings, which the
    command pattern cannot match, so the review ended "wrote no verdict" and the director "could not decide"."""
    from ..adapters.streamjson import normalize
    commands, said, final = [], [], []
    open_text: dict = {}                   # pieces of one message that arrives in deltas, by step or message

    def flush():
        said.extend(t for t in open_text.values() if t)
        open_text.clear()

    for line in log.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(ev, dict):
            continue
        try:
            ev = normalize(ev)
            t = ev.get("type")
            item = ev.get("item")
            if t == "item.completed" and isinstance(item, dict):                      # Codex
                kind = item.get("type") or item.get("item_type")
                if kind == "agent_message" and isinstance(item.get("text"), str):
                    said.append(item["text"])
                elif kind == "command_execution" and isinstance(item.get("command"), str):
                    commands.append(_shell_command(item["command"]))
            elif t == "assistant" and isinstance(ev.get("message"), dict):            # Claude
                flush()
                content = ev["message"].get("content")
                for b in ([{"type": "text", "text": content}] if isinstance(content, str) else content or []):
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and isinstance(b.get("text"), str):
                        said.append(b["text"])
                    elif b.get("type") == "tool_use" and isinstance(b.get("input"), dict) \
                            and str(b.get("name") or "").lower() in SHELL_TOOLS \
                            and isinstance(b["input"].get("command"), str):
                        commands.append(_shell_command(b["input"]["command"]))
            elif t == "step_update":                                                  # Antigravity
                if ev.get("step_type") == "agent_response" and isinstance(ev.get("text_delta"), str):
                    k = ("step", str(ev.get("conversation_id")), str(ev.get("step_index")))
                    if k not in open_text:
                        flush()
                    open_text[k] = open_text.get(k, "") + ev["text_delta"]
            elif t == "message":                                                      # Gemini CLI style
                if ev.get("role") in ("assistant", "model") and isinstance(ev.get("content"), str):
                    if ev.get("delta"):
                        open_text[("message",)] = open_text.get(("message",), "") + ev["content"]
                    else:
                        flush()
                        said.append(ev["content"])
                else:
                    flush()                                                           # a user or tool turn ends a message
            elif t in ("tool_use", "tool_call"):
                flush()
                args = next((ev[k] for k in ("parameters", "input", "args", "arguments") if isinstance(ev.get(k), dict)), {})
                if isinstance(args.get("command"), str):
                    commands.append(_shell_command(args["command"]))
            elif t == "result":
                flush()
                text = next((ev[k] for k in ("result", "response", "text") if isinstance(ev.get(k), str) and ev[k].strip()), None)
                if text:
                    final.append(text)
        except Exception:                  # an event shape this does not know loses that event, never the session
            continue
    flush()
    return "\n".join(commands + said + final)


PATH_TOKEN = re.compile(r"""(?:^|[\s"'=(])((?:[\w.-]+/)+[\w.*-]+)""")


def names_missing_path(cmd: str, wt: Path) -> bool:
    """True when a check names a relative path (with a directory part) that does not exist in the worktree: a new
    test folder, an evidence image, a manifest the card is meant to create. Such a check fails on the untouched base
    because the work is not done yet, not because the base is red (2026-11-08: #643 and #649 were blocked by
    pre-flight for their own deliverables). Absolute paths, URLs and options are ignored."""
    cmd = re.sub(r"""(["'])(?:[A-Za-z]:[\\/]|/)[^"']*\1""", " ", cmd or "")   # quoted absolute paths with spaces
    for m in PATH_TOKEN.finditer(cmd):
        tok = m.group(1).strip("\"'`")
        if not tok or tok.startswith(("/", "-")) or "://" in tok or ":" in tok.split("/")[0]:
            continue
        if any(ch in tok for ch in "*?"):
            continue
        if not (Path(wt) / tok).exists():
            return True
    return False


def parse_lead_command(text: str) -> tuple[str, str, str] | None:
    """The last `work verdict|triage <action> --note "..."` line in a cloud lead's final message. An amendment
    (`work triage amend --note "..." --replace-check "old" "new" --add-scope path`) carries options after its note:
    it is ("triage", "amend", note) and `_amend_of` gives its options."""
    found = [m for m in LEAD_COMMAND.finditer(text or "")
             if not re.fullmatch(r"\s*(?:<[^>]*>|[.\u2026]*)\s*", m.group(4) or "")]   # the brief's own `--note "<...>"`
                                                           # examples, and a quoted `--note "..."`: neither is a decision
    am = amend.parse_command(text or "")
    if am and (not found or am[2] > found[-1].start()):
        return "triage", "amend", am[0]
    if not found:
        return None
    kind, action, _, note = found[-1].groups()
    if kind == "verdict" and action not in ("pass", "defect") or kind == "triage" and action not in ("retry", "split", "escalate"):
        return None
    return kind, action, re.sub(r"\\([\"'])", r"\1", note).strip()

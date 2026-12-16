"""Vendor hook entry point: `work hook <vendor> <event>` reads the vendor's JSON on stdin and
translates it into ledger events + soft warnings. Returns (stdout, stderr, exit_code)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .ledger import Ledger, claude_transcript_tokens, find_run_dir, format_summary
from .protocol import session_context

FILE_KEYS = ("file_path", "notebook_path", "path")
FM_COMMAND_HINTS = ("work ", "work.exe", "fm ", "fm.exe", "workcard ", "workcard.exe", "-m workcard", "-m foreman")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def _digest(value) -> str:
    return hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def call_signature(tool: str | None, inp: dict, response=None) -> dict | None:
    """{sig, result, label, mutates} for the repeat guard (Ledger._repeat_msgs), or None for the run's own protocol
    calls (`work budget`, foreman_note, ...), which an agent is told to repeat."""
    tool = tool or ""
    cmd = str(inp.get("command", ""))
    if tool.startswith(("mcp__foreman__", "mcp__workcard__")) or any(h in cmd for h in FM_COMMAND_HINTS):
        return None
    label = cmd or " ".join(str(inp[k]) for k in (*FILE_KEYS, "pattern", "url", "query") if inp.get(k)) or tool
    return {"sig": _digest([tool, inp]), "result": _digest(response) if response is not None else None,
            "label": f"{tool}: {label}" if cmd or label != tool else tool, "mutates": tool in EDIT_TOOLS}


def _rel(path: str, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _context(event: str, text: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


def _recording(role, run_dir: Path) -> tuple[str, Path, str] | None:
    """(what the session records, the file that holds it, how to record it) for a session that only judges, by the
    role the worker gave it: `review-<role>` and `lead-review` end with a verdict, `lead-triage` with a triage,
    `director` with the director's decision. None for a builder's run (no role). The examples carry `<...>` notes on
    purpose: the worker's reading of a session's output passes over those, so a reminder the agent quotes back is
    never taken for its decision."""
    role = str(role or "")
    if role == "director":
        name, what, cmd = "director.json", "director decision", (
            '`work director owner --note "<the decision the person must make>"` (or `amend`, `retry`, `review-again`, '
            '`correct`, `approve`, `supersede`, as your brief describes)')
        shape = '{"action": "owner", "note": "<the same note>"}'
    elif "triage" in role:
        name, what, cmd = "triage.json", "triage", (
            '`work triage retry --note "<guidance for the next attempt>"` (or `split`, `escalate`, `amend`, as your brief '
            'describes)')
        shape = '{"action": "retry", "note": "<the same note>"}'
    elif "review" in role:
        name, what, cmd = "verdict.json", "verdict", (
            '`work verdict pass --note "<what you verified>"` or `work verdict defect --note "<every defect>"`')
        shape = '{"verdict": "pass", "note": "<the same note>"}'
    else:
        return None
    path = Path(run_dir) / name
    return what, path, (f"run {cmd} in the shell, and if that is refused or fails, write the file `{path}` containing "
                        f"one JSON object such as `{shape}`")


def _same_file(a, b: Path) -> bool:
    try:
        return bool(a) and Path(a).resolve() == Path(b).resolve()
    except (OSError, ValueError):
        return False


def claude(event: str, payload: dict) -> tuple[str, str, int]:
    run_dir = find_run_dir(Path(payload.get("cwd") or "."))
    if run_dir is None:
        return "", "", 0                     # not a foreman run: stay out of the way
    led = Ledger(run_dir)
    worktree = run_dir.parent

    if event == "SessionStart":
        return _context(event, session_context(led.meta, format_summary(led.summary()))), "", 0

    if event == "PreToolUse":
        cmd = str((payload.get("tool_input") or {}).get("command", ""))
        if led.stop_requested() and not any(h in cmd for h in FM_COMMAND_HINTS):
            rec = _recording((led.meta or {}).get("role"), run_dir)
            tool = str(payload.get("tool_name") or "")
            if rec and (tool.startswith("mcp__foreman__") or tool in ("Write", "Edit")
                        and _same_file((payload.get("tool_input") or {}).get("file_path"), rec[1])):
                return "", "", 0             # its own result file or Workcard's own tool: recording is never blocked
            return "", ("[workcard] runaway backstop: this task is far past its time budget. "
                        + (f"Only allowed now: record your {rec[0]} ({rec[2]})." if rec else
                           "Only allowed now: `work checkpoint \"...\"` then `work done --summary \"...\"`.")), 2
        return "", "", 0

    if event == "PostToolUse":
        inp = payload.get("tool_input") or {}
        files = [_rel(inp[k], worktree) for k in FILE_KEYS
                 if payload.get("tool_name") in EDIT_TOOLS and inp.get(k)]
        if payload.get("transcript_path"):
            led.update_tokens(lambda st: claude_transcript_tokens(Path(payload["transcript_path"]), st))
        msgs = led.record("tool", tool=payload.get("tool_name"), files=files,
                          call=call_signature(payload.get("tool_name"), inp, payload.get("tool_response")))
        return (_context(event, "\n".join(msgs)) if msgs else ""), "", 0

    if event == "Stop":
        if payload.get("stop_hook_active") or (run_dir / "done.json").exists():
            return "", "", 0
        rec = _recording((led.meta or {}).get("role"), run_dir)
        if rec:
            # 2026-11-26: a reviewer was told to run the builder's `work done`; a review ends with a verdict, nothing else.
            # Later the same day: lead-triage and director sessions (the ones Claude takes over when Codex is out)
            # still got the builder's text, ran the acceptance checks, regenerated files and voided their own turn;
            # and their triage.json / director.json did not end the reminder. Each role is asked for its own step.
            what, path, how = rec
            if path.exists():
                return "", "", 0             # it already recorded: it may stop
            return json.dumps({"decision": "block", "reason": (
                f"[workcard] This is a {what} session: before stopping, record your {what} yourself: {how}. "
                "That is the only step left: nothing is built or checked in here, and the result must not be "
                "left for a person.")}), "", 0
        if (run_dir / "verdict.json").exists():
            return "", "", 0
        acc = "; ".join(a["cmd"] for a in led.card.get("acceptance", []))
        return json.dumps({"decision": "block", "reason": (
            f"[workcard] Before stopping: run the acceptance checks ({acc or 'none'}), then "
            f"`work done --summary \"...\"`, or `work checkpoint \"...\"` + `work done` if unfinished.")}), "", 0

    return "", "", 0


HANDLERS = {"claude": claude}


def handle(vendor: str, event: str, raw: str) -> tuple[str, str, int]:
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        payload = {}
    fn = HANDLERS.get(vendor)
    if fn is None:
        return "", f"[workcard] no hook handler for vendor {vendor!r}", 0
    try:
        return fn(event, payload)
    except Exception as e:  # a hook must never break the agent session
        return "", f"[workcard] hook error ignored: {e}", 0

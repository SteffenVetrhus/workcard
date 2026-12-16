"""Stream-json (JSONL) output shared by the Claude adapter and generic CLIs that print it.

A generic CLI opts in with `[adapters.<name>] output = "stream-json"` and its own flag for it (for example
`--output-format stream-json`). Each stdout line that is a JSON object is read; anything else, and any event shape this
does not know, is ignored, so a CLI that changes its events loses usage numbers, never a run.

Read from the events:
- tokens: a `result` event's `usage` or `stats` (the run's total), and before it the `usage` of other events
  (`message.usage` once per message id, a top-level `usage`, codex-style `turn.completed`) as a running sum;
- dollars: `total_cost_usd` or `cost_usd` on the `result` event, when the CLI reports them;
- tool calls: `tool_use` / `tool_call` events and `tool_use` blocks in a message's content;
- the final answer: the `result` event's `result`, `response` or `text`, recorded as a `result` ledger event;
- the model, from an `init` event (or Claude's `system`/`init`), recorded once as a `model` ledger event.

Two envelopes are read: `{"type": "result", ...}` (Claude, Gemini CLI, Codex) and Antigravity's
`{"event": "result", "result": {...}}`, whose data sits under the event's own name (normalize). agy reports usage on
the `step_update` that finishes a step and again, as the total, on `result`; steps count once each (by
conversation and step index) and the result total replaces their sum.
"""
from __future__ import annotations

import json
import math

FINAL_TYPES = ("result",)
TOOL_TYPES = ("tool_use", "tool_call")
RESULT_KEYS = ("result", "response", "text")
MAX_RESULT_CHARS = 4000


def _num(x) -> int:
    """A token count, or 0 for anything that is not a finite, non-negative number (bool, NaN, inf, junk)."""
    try:
        if x is None or isinstance(x, bool):
            return 0
        n = int(x)
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n >= 0 else 0


def _usd(x) -> float | None:
    """A dollar amount: a finite, non-negative int or float; never a bool, NaN, inf or a string."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        v = float(x)
    except (OverflowError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def _turns(x) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and 0 <= x < 10**9 else None


def usage_total(u) -> int | None:
    """Tokens in one usage block. `total_tokens` wins when given; otherwise input + output + cache writes (Claude's
    `input_tokens` already leaves cache reads out), minus `cached_input_tokens` where a vendor counts those inside
    `input_tokens` (OpenAI style). None when the block holds no token numbers at all."""
    if not isinstance(u, dict):
        return None
    if u.get("total_tokens") is not None:
        return _num(u["total_tokens"])
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens")
    if not any(k in u for k in keys):
        return None
    return max(0, sum(_num(u.get(k)) for k in keys) - _num(u.get("cached_input_tokens")))


def parse_line(line: str) -> dict | None:
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    return ev if isinstance(ev, dict) else None


def final_usage(ev: dict) -> int | None:
    return usage_total(ev.get("usage")) if ev.get("usage") is not None else usage_total(ev.get("stats"))


def result_text(ev: dict) -> str | None:
    for k in RESULT_KEYS:
        if isinstance(ev.get(k), str) and ev[k].strip():
            return ev[k][:MAX_RESULT_CHARS]
    return None


def tools_in(ev: dict) -> list[str]:
    t = ev.get("type")
    if t in TOOL_TYPES:
        return [str(ev.get("name") or ev.get("tool_name") or ev.get("tool") or t)]
    msg = ev.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        return [str(b.get("name") or "tool_use") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
    return []


def normalize(ev: dict) -> dict:
    """`{"event": name, name: {...}}` (Antigravity) -> `{"type": name, ...data}`; anything else as it is."""
    name = ev.get("event")
    if "type" not in ev and isinstance(name, str) and isinstance(ev.get(name), dict):
        return {**{k: v for k, v in ev.items() if k not in ("event", name)}, **ev[name], "type": name}
    return ev


def _key(x):
    return x if isinstance(x, (str, int)) and not isinstance(x, bool) else None


def on_event(ev: dict, ctx, state: dict) -> None:
    """Record one event of a run in its ledger. `state` is this run's own parse state (RunContext.parse): the adapter
    object is shared by every run of the vendor on this machine. Total: an event it cannot read is skipped."""
    try:
        _on_event(ev, ctx, state)
    except Exception:                              # unknown shapes lose numbers, never the run
        state["skipped"] = state.get("skipped", 0) + 1


def _on_event(ev: dict, ctx, state: dict) -> None:
    led = ctx.ledger
    ev = normalize(ev)
    t = ev.get("type")
    if (t == "init" or (t == "system" and ev.get("subtype") == "init")) and not state.get("model"):
        model = ev.get("model")
        if isinstance(model, str) and model.strip():
            state["model"] = model[:200]
            led.record("model", model=state["model"])
    for tool in tools_in(ev):
        led.record("tool", tool=tool)
    if ev.get("type") in FINAL_TYPES:
        total = final_usage(ev)
        usd = _usd(ev.get("total_cost_usd", ev.get("cost_usd")))
        text = result_text(ev)
        if total is not None or usd is not None:
            led.record("usage", tokens_total=total, usd=usd, num_turns=_turns(ev.get("num_turns")))
        if text:
            status = ev.get("status")
            ok = status is None or (isinstance(status, str) and status.lower() in ("success", "ok", "done"))
            led.record("result", text=text, is_error=bool(ev.get("is_error")) or not ok)
        state["final"] = True
        return
    if state.get("final"):
        return
    msg = ev.get("message")
    part = None
    if isinstance(msg, dict) and msg.get("usage") is not None:
        mid = msg.get("id") if isinstance(msg.get("id"), (str, int)) and not isinstance(msg.get("id"), bool) else None
        seen = state.setdefault("messages", {})
        u = usage_total(msg["usage"])
        if u is not None:
            part = u - seen.get(mid, 0) if mid else u        # a message repeats its usage on each content block
            if mid:
                seen[mid] = max(seen.get(mid, 0), u)
    elif ev.get("usage") is not None:
        u = usage_total(ev["usage"])
        step = _key(ev.get("step_index"))
        if u is not None and step is not None:          # agy: a step's usage, counted once however often it is sent
            seen = state.setdefault("steps", {})
            sk = f"{_key(ev.get('conversation_id'))}:{step}"
            part = u - seen.get(sk, 0)
            seen[sk] = max(seen.get(sk, 0), u)
        else:
            part = u
    if part and part > 0:
        state["sum"] = state.get("sum", 0) + part
        led.update_tokens(lambda st: state["sum"])

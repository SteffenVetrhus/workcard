"""Per-run ledger: what an agent actually spent, and soft warnings as it approaches its budget.

A run directory is `<worktree>/.foreman/` (inside the workspace so sandboxed agents can write
to it). Hooks run on every tool call, so this module stays dependency-free and fast to import.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import names
from .util import file_lock, iso, match_any, now, parse_iso, read_json, run, write_json

THRESHOLDS = (0.5, 0.8, 1.0)
METRICS = ("minutes", "tool_calls", "tokens", "files")
REPEAT_WARN = 3          # the same call this many times with nothing changed in between: steer the agent
REPEAT_EVERY = 5         # ... and again at every multiple of this
REPEAT_KEEP = 200        # call signatures remembered per run


def find_run_dir(start: Path | None = None) -> Path | None:
    env = os.environ.get("WORKCARD_RUN_DIR") or os.environ.get("FOREMAN_RUN_DIR")
    if env and (Path(env) / "card.json").exists():
        return Path(env)
    p = Path(start or os.getcwd()).resolve()
    for d in (p, *p.parents):
        if (d / ".foreman" / "card.json").exists():
            return d / ".foreman"
    return None


class Ledger:
    def __init__(self, run_dir: Path):
        self.dir = Path(run_dir)
        self.lock = self.dir / ".ledger.lock"

    # -- setup --------------------------------------------------------------------------------
    @classmethod
    def create(cls, run_dir: Path, card: dict, meta: dict, measures: set | None = None) -> "Ledger":
        """`measures`: which of tool_calls/tokens/usd the vendor can report. Anything it cannot is
        recorded as None (unknown), never 0, so it can't pass for a cheap run in budgets or stats."""
        measured = {"tool_calls", "tokens", "usd", "files"} if measures is None else set(measures)
        run_dir.mkdir(parents=True, exist_ok=True)
        write_json(run_dir / "card.json", {**meta, "card": card})
        write_json(run_dir / "state.json", {"started_at": iso(),
                                            "tool_calls": 0 if "tool_calls" in measured else None,
                                            "tokens": 0 if "tokens" in measured else None,
                                            "usd": 0.0 if "usd" in measured else None,
                                            "files": [], "files_measured": "files" in measured,
                                            "warned": [], "scope_warned": []})
        (run_dir / "ledger.jsonl").touch()
        return cls(run_dir)

    @property
    def meta(self) -> dict:
        return read_json(self.dir / "card.json", {}) or {}

    @property
    def card(self) -> dict:
        return self.meta.get("card", {})

    def state(self) -> dict:
        return read_json(self.dir / "state.json", {}) or {}

    # -- recording ----------------------------------------------------------------------------
    def _append(self, event: dict) -> None:
        with open(self.dir / "ledger.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": iso(), **event}) + "\n")

    def record(self, kind: str, tool: str | None = None, files: list[str] | None = None,
               tokens: int | None = None, tokens_total: int | None = None, usd: float | None = None,
               call: dict | None = None, **extra) -> list[str]:
        """Record one event; returns any new warnings that should be shown to the agent.
        `call` = {sig, result, label, mutates} for a tool call: see _repeat_msgs."""
        with file_lock(self.lock):
            st = self.state()
            msgs = []
            if kind == "tool":                       # an event proves the number is measured
                st["tool_calls"] = (st.get("tool_calls") or 0) + 1
                if call:
                    msgs += self._repeat_msgs(st, call)
            if tokens:
                st["tokens"] = (st.get("tokens") or 0) + int(tokens)
            if tokens_total is not None:
                st["tokens"] = max(st.get("tokens") or 0, int(tokens_total))
            if usd is not None:                      # vendors report cumulative session cost
                st["usd"] = max(st.get("usd") or 0.0, float(usd))
            if kind == "model" and extra.get("model"):   # the run's result records it; budgets calibrate per model
                st["model"] = str(extra["model"])
            for f in files or []:
                f = f.replace("\\", "/")
                if f not in st["files"]:
                    st["files"].append(f)
                msgs += self._scope_msgs(st, f)
            msgs += self._budget_msgs(st)
            write_json(self.dir / "state.json", st)
            self._append({"kind": kind, "tool": tool, "files": files or None, "tokens": tokens,
                          "tokens_total": tokens_total, "usd": usd, **extra})
            for m in msgs:
                self._append({"kind": "warn", "msg": m})
            return msgs

    def update_tokens(self, fn) -> None:
        """fn(state) -> running token total; may stash incremental parse state in `state`."""
        with file_lock(self.lock):
            st = self.state()
            st["tokens"] = max(st.get("tokens") or 0, int(fn(st)))
            write_json(self.dir / "state.json", st)

    @staticmethod
    def _repeat_msgs(st: dict, call: dict) -> list[str]:
        """An agent making the same call again and again with nothing changed in between is stuck, not working: the
        same test run with no edit since, the same failing edit. Count a call as a repeat of the last identical one
        when no file was edited between them (`edit_epoch`), or when it returned exactly the same output. Never stops
        the run (the budgets and the backstop do that); it tells the agent, inside the tool result, to change approach.
        After Hermes Agent's tool-call loop guardrail (agent/tool_guardrails.py, MIT)."""
        epoch = int(st.get("edit_epoch") or 0)
        calls = st.setdefault("calls", {})
        sig, result = call.get("sig"), call.get("result")
        prev = calls.pop(sig, None) if sig else None
        same_output = bool(prev and result and prev[2] == result)
        n = prev[0] + 1 if prev and (prev[1] == epoch or same_output) else 1
        if call.get("mutates"):
            st["edit_epoch"] = epoch + 1
        if not sig:
            return []
        calls[sig] = [n, epoch, result]
        while len(calls) > REPEAT_KEEP:
            calls.pop(next(iter(calls)))
        if n < REPEAT_WARN or (n != REPEAT_WARN and n % REPEAT_EVERY):
            return []
        st["repeats"] = int(st.get("repeats") or 0) + 1
        why = "it returned the same output each time" if same_output else "no file was edited in between"
        return [f"[workcard] repeat: you made this exact call {n} times and {why} (`{call.get('label', '')[:120]}`). "
                f"Repeating it will not change the result. Read its output and change approach, or record what "
                f"blocks you with `work checkpoint` and finish with `work done`."]

    def _tracked(self, rel: str) -> bool:
        """Whether the repository tracks `rel` (a path in the worktree this run folder is in). Never raises."""
        try:
            return run(["git", "ls-files", "--error-unmatch", "--", rel], cwd=self.dir.parent, check=False,
                       timeout=30).returncode == 0
        except Exception:
            return False

    def _scope_msgs(self, st: dict, rel: str) -> list[str]:
        scope = self.card.get("scope", {})
        if rel in st["scope_warned"]:
            return []
        if names.in_run_folder(rel) and not self._tracked(rel):
            # The run's own files (its brief, notes, artifacts) are no part of the change. A file the repository keeps
            # in that folder is (issue 6): `.foreman/director.md` of a repo that has not moved it gets the same
            # warning as any other file. One thing a card cannot do there is add a file, and the agent is told why.
            if not rel.startswith(tuple(p + "/" for p in names.repo_paths("recipes")[1:])) and \
                    rel not in names.repo_paths("director.md")[1:]:
                return []
            st["scope_warned"].append(rel)
            return [f"[workcard] {rel} will not be part of your change: `{names.RUN_FOLDER}/` is the run's own folder and git "
                    f"ignores new files in it. A repository's recipes and director rules belong in `{names.REPO_DIR}/`."]
        if match_any(rel, scope.get("derived", [])):
            return []                                # generated outputs: the `generate` step owns them
        reason = None
        if match_any(rel, scope.get("forbid", [])) and not match_any(rel, scope.get("allow", [])):
            reason = "is in a FORBIDDEN path"
        elif scope.get("tests") and match_any(rel, scope["tests"]) and not match_any(rel, scope.get("tests_never", [])):
            return []                                # `[merge] test_scope`: a test the card's change made stale
        elif not match_any(rel, scope.get("paths", ["**"])):
            reason = f"is outside the task scope {scope.get('paths')}"
        if not reason:
            return []
        st["scope_warned"].append(rel)
        if "FORBIDDEN" in reason:
            return [f"[workcard] scope: `{rel}` {reason}. Revert it: a run that changes a forbidden file is blocked, whatever "
                    f"its checks say. If the goal cannot be met without it, ask with `work ask`."]
        return [f"[workcard] scope: `{rel}` {reason}. Revert it unless it is strictly required "
                f"for the acceptance checks, and explain why in `work checkpoint`."]

    def usage(self, st: dict | None = None) -> dict:
        st = st or self.state()
        started = parse_iso(st.get("started_at", iso()))
        usd = st.get("usd", 0.0)
        return {"minutes": round((now() - started).total_seconds() / 60, 1),
                "tool_calls": st.get("tool_calls", 0), "tokens": st.get("tokens", 0),
                "files": len(st.get("files", [])) if st.get("files_measured", True) or st.get("files") else None,
                "usd": None if usd is None else round(usd, 4)}

    def _budget_msgs(self, st: dict) -> list[str]:
        budget = self.card.get("budget", {})
        used = self.usage(st)
        msgs = []
        for m in METRICS:
            cap = budget.get(m)
            if not cap or used[m] is None:           # unknown usage cannot trigger (or silence) a warning
                continue
            pct = used[m] / cap
            for t in THRESHOLDS:
                tag = f"{m}:{t}"
                if pct >= t and tag not in st["warned"]:
                    st["warned"].append(tag)
                    msgs.append(budget_message(m, t, used[m], cap))
        return msgs

    def summary(self) -> dict:
        used = self.usage()
        budget = self.card.get("budget", {})
        pct = {m: round(100 * used[m] / budget[m]) for m in METRICS if budget.get(m) and used[m] is not None}
        return {"used": used, "budget": budget, "percent": pct}

    def stop_requested(self) -> bool:
        return (self.dir / "STOP").exists()


def budget_message(metric: str, t: float, used, cap) -> str:
    head = f"[workcard] budget {int(t * 100)}% used on {metric} ({used}/{cap})."
    if t < 0.8:
        return f"{head} Check you are on the shortest path to the acceptance checks."
    if t < 1.0:
        return (f"{head} Start wrapping up: finish the smallest useful increment, run the "
                f"acceptance commands, and `work checkpoint` anything left.")
    return (f"{head} Budget exceeded. Do not expand scope: run acceptance now, record what "
            f"remains with `work checkpoint`, then `work done`.")


def format_summary(s: dict, billing: str = "") -> str:
    parts = []
    for m in METRICS:
        cap, used = s["budget"].get(m), s["used"][m]
        if used is None:
            parts.append(f"{m} unknown")
        else:
            parts.append(f"{m} {used}/{cap} ({s['percent'].get(m, '-')}%)" if cap else f"{m} {used}")
    if s["used"].get("usd"):
        parts.append(f"usd ≈${s['used']['usd']:.2f} (plan usage, not billed)" if billing == "subscription"
                     else f"usd ${s['used']['usd']:.2f}")
    return " | ".join(parts)


# -- vendor usage parsers ---------------------------------------------------------------------
def claude_transcript_tokens(transcript: Path, st: dict) -> int:
    """Incrementally sum usage from a Claude Code transcript (dedupes streamed message ids)."""
    offset = st.get("transcript_offset", 0)
    by_id: dict = st.setdefault("usage_by_id", {})
    try:
        with open(transcript, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return sum(by_id.values())
    end = data.rfind(b"\n") + 1
    for line in data[:end].splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        msg = ev.get("message") if isinstance(ev, dict) else None
        if isinstance(msg, dict) and msg.get("usage"):
            u = msg["usage"]
            by_id[msg.get("id") or ev.get("uuid", str(len(by_id)))] = (
                u.get("input_tokens", 0) + u.get("output_tokens", 0)
                + u.get("cache_creation_input_tokens", 0))
    st["transcript_offset"] = offset + end
    return sum(by_id.values())

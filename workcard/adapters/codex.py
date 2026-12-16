"""OpenAI Codex CLI: `codex exec --json` and parse its JSONL event stream into the shared ledger.

Codex cannot receive mid-run messages in exec mode, so warnings are logged in the ledger and the
protocol tells the agent to check `work budget` regularly. The worker's backstop still applies.

Windows: the default `--sandbox workspace-write` (and `read-only`, codex exec's own default when no flag is given)
denies every read and program start under %APPDATA% ("Access is denied", Norwegian "Ingen tilgang"). The uv-installed
`work` (%APPDATA%/uv/tools; the ~/.local/bin shim starts that Python) and NuGet's user config
(%APPDATA%/NuGet/NuGet.Config, so `dotnet restore` fails) live there. On such a machine set
`[adapters.codex] args = ["--sandbox", "danger-full-access"]` in team.toml; `work doctor` reports it ("vendor codex
sandbox"). The default stays workspace-write because elsewhere it works and is the narrower grant.
"""
from __future__ import annotations

import json

from ..hooks import call_signature
from .base import Adapter

TOOL_ITEMS = ("command_execution", "file_change", "mcp_tool_call", "web_search")


class CodexAdapter(Adapter):
    name = "codex"
    measures = ("tool_calls", "tokens", "files")             # from the JSON event stream; no cost reported
    default_command = "codex"
    default_args = ["--sandbox", "workspace-write"]
    efforts = ("minimal", "low", "medium", "high", "xhigh")  # `-c model_reasoning_effort=...`
    can_run_fm = False      # 2026-11-09: the sandbox will not start the uv `work` launcher nor any program under %APPDATA%

    def build_command(self, ctx):
        return [self.command, "exec", "--json", *self.args, *self.effort_args(), "-"]

    def effort_args(self) -> list[str]:
        """`-c model_reasoning_effort="<level>"`, unless `args` already sets it (the hand-written argument wins)."""
        if not self.effort or any("model_reasoning_effort" in a for a in self.args):
            return []
        return ["-c", f'model_reasoning_effort="{self.effort}"']

    def on_line(self, line, ctx):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        t = ev.get("type", "")
        if t == "item.completed":
            item = ev.get("item") or {}
            kind = item.get("type") or item.get("item_type")
            if kind in TOOL_ITEMS:
                files = [c.get("path", "") for c in item.get("changes", []) if c.get("path")]
                files = [self._rel(f, ctx) for f in files]
                inp = {"command": item.get("command")} if item.get("command") else \
                    {"changes": item.get("changes"), "server": item.get("server"), "tool": item.get("tool"),
                     "arguments": item.get("arguments"), "query": item.get("query")}
                call = call_signature(kind, inp, item.get("aggregated_output", item.get("result")))
                if item.get("server") in ("foreman", "workcard"):   # the run's own report channel: meant to be repeated
                    call = None
                if call:
                    call["mutates"] = kind == "file_change"
                ctx.ledger.record("tool", tool=kind, files=files, command=item.get("command"), call=call)
        elif t == "turn.completed" and ev.get("usage"):
            u = ev["usage"]
            ctx.ledger.record("usage", tokens=u.get("input_tokens", 0) - u.get("cached_input_tokens", 0)
                              + u.get("output_tokens", 0))

    @staticmethod
    def _rel(path: str, ctx) -> str:
        p = path.replace("\\", "/")
        root = str(ctx.worktree).replace("\\", "/").rstrip("/") + "/"
        return p[len(root):] if p.lower().startswith(root.lower()) else p

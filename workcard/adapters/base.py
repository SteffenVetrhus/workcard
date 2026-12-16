"""Agent adapters: how to launch one vendor's CLI headlessly and turn its output into ledger events.

To add a vendor, subclass Adapter, then either register it in BUILTIN below or expose it via the
`workcard.adapters` entry point group. Any CLI that takes a prompt on stdin also works without
code: `[adapters.mytool] kind = "generic", command = "...", args = [...]` in worker.toml.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .. import names
from ..ledger import Ledger
from ..util import popen_flags


# Agents never need these: the worker pushes and opens PRs itself.
AGENT_NEVER = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
# Acceptance commands and jobs run code the agent may have written: none of these, ever.
SECRET_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", *AGENT_NEVER)


def source_names(adapters_cfg: dict | None) -> set[str]:
    """Names of the machine env vars the [adapters] tables say hold a secret: each adapter's env_from sources and its
    api_key_env, token_env and github_token_env (with the defaults of a Managed Agents adapter and of a routine).
    The worker reads the last three itself (cloud.py, managed.py); no agent process needs them, so the worker strips
    all of these from every local agent (an adapter still gets what its own env_from injects, see child_env)."""
    sources = {src for s in (adapters_cfg or {}).values() for src in s.get("env_from", {}).values()}
    sources |= {s[k] for s in (adapters_cfg or {}).values() for k in ("token_env", "api_key_env", "github_token_env")
                if s.get(k)}
    if any(s.get("kind") == "managed" for s in (adapters_cfg or {}).values()):
        sources |= {k for n in ("CLAUDE_API_KEY", "MANAGED_GITHUB_TOKEN") for k in names.env_keys(n)}
    if any(s.get("routine") and not s.get("token_env") for s in (adapters_cfg or {}).values()):
        sources |= set(names.env_keys("ROUTINE_TOKEN"))
    return sources


def secret_names(adapters_cfg: dict | None) -> set[str]:
    """Upper-cased names of every env var that may hold a secret: the fixed list plus what the
    [adapters] tables name (source_names)."""
    return {n.upper() for n in (*SECRET_ENV, *source_names(adapters_cfg))}


def redact(text: str, names: set[str]) -> str:
    """Replace the values of those env vars (as set in this process) with ***. For URL secrets
    (webhooks) the long path segments are the credential, so each is redacted on its own too."""
    for k, v in os.environ.items():
        if k.upper() in names and v and len(v) >= 8:
            parts = [v]
            if "://" in v:
                parts += [seg for seg in v.split("://", 1)[1].split("?")[0].split("/") if len(seg) >= 16]
            for part in sorted(parts, key=len, reverse=True):
                text = text.replace(part, "***")
    return text


@dataclass
class RunContext:
    key: str
    worktree: Path
    run_dir: Path
    prompt: str
    ledger: Ledger
    log_path: Path
    env: dict = field(default_factory=dict)
    private_dir: Path | None = None    # the worker's own files for this run, outside the worktree (the agent cannot edit them)
    parse: dict = field(default_factory=dict)   # this run's own output-parsing state (adapters are shared by runs)


class Adapter:
    name = "base"
    measures: tuple = ()        # usage this vendor reports: tool_calls, tokens, usd (others are unknown)
    usd_if_reported = False     # True: its output may carry dollars that `measures` cannot promise (a generic stream-json
                                # CLI). A monthly_usd cap holds such a vendor once a run of it has reported dollars.
    default_command = ""
    default_args: list[str] = []
    can_run_fm = True           # False: its sandbox cannot start `work`. (2026-11-26: every local vendor's brief now has it
                                # write the result file as well, so nothing chooses by this any more; it stays as a fact.)
    prompt_mode = "stdin"       # how the prompt reaches the CLI: stdin, or (generic adapters) "arg" / "file"
    efforts: tuple = ()         # the `effort` levels this vendor's CLI takes; () = it has no effort setting

    def __init__(self, settings: dict | None = None):
        s = settings or {}
        self.command = s.get("command", self.default_command)
        self.args = list(s.get("args", self.default_args))
        self.kind = s.get("kind", self.name)
        # `[adapters.<name>] effort = "high"`: how hard the model works, set through the CLI's own control instead of
        # wording in the brief (2026-12-11: "be brief in your reasoning" left the builder prompt). Unset: the CLI's default.
        effort = s.get("effort")
        self.effort: str | None = str(effort).strip().lower() if effort and str(effort).strip().lower() in self.efforts else None
        # child var -> NAME of a machine env var holding the secret. Values never touch config/logs.
        self.env_from: dict[str, str] = dict(s.get("env_from", {}))
        self.strip_names: set[str] = set()       # every adapter's secret sources (source_names); set by the worker

    @property
    def family(self) -> str:
        """Vendor family a card's `requires.agent` matches: claude-api and claude are both 'claude'."""
        return self.kind if self.kind in ("claude", "codex") else self.name

    def missing_env(self) -> list[str]:
        return [src for src in self.env_from.values() if not os.environ.get(src)]

    def available(self) -> bool:
        return bool(shutil.which(self.command)) and not self.missing_env()

    def secrets(self) -> list[str]:
        return [v for src in self.env_from.values() if (v := os.environ.get(src))]

    def redact(self, text: str) -> str:
        for v in self.secrets():
            text = text.replace(v, "***")
        return text

    def child_env(self) -> dict:
        """Environment for this vendor's process. ANTHROPIC_API_KEY switches `claude` from the
        subscription to API billing, so it is removed unless this adapter injects it on purpose. The two keys the
        Codex CLI reads stay for a codex adapter only: any other agent would just be handed another vendor's key."""
        drop = {"ANTHROPIC_API_KEY", *AGENT_NEVER, *self.env_from.values(), *self.strip_names}
        if self.kind != "codex":
            drop |= {"OPENAI_API_KEY", "CODEX_API_KEY"}
        env = {k: v for k, v in os.environ.items() if k.upper() not in {d.upper() for d in drop}}
        for child, src in self.env_from.items():
            if os.environ.get(src):
                env[child] = os.environ[src]
        return env

    def build_command(self, ctx: RunContext) -> list[str]:
        return [self.command, *self.args]

    def effort_args(self) -> list[str]:
        """The CLI arguments that set `effort`; [] when it is unset or this vendor has no such setting."""
        return []

    def effort_level(self) -> str | None:
        """The effort this vendor's runs get, as a run's result records it: one set by hand in `args` (`--effort high`,
        `-c model_reasoning_effort="high"`) wins over `effort`. None: the CLI's own default."""
        for i, a in enumerate(self.args):
            a = str(a)
            if a == "--effort" and i + 1 < len(self.args):
                return str(self.args[i + 1]).lower()
            if a.startswith("--effort="):
                return a.split("=", 1)[1].lower()
            if "model_reasoning_effort=" in a:
                return a.split("=", 1)[1].strip("\"' ").lower()
        return self.effort

    def prepare(self, ctx: RunContext) -> None:
        """Install hooks/config into the worktree before launch."""

    def env(self, ctx: RunContext) -> dict:
        fm_bin = str(Path(sys.executable).parent)
        env = {**self.child_env(), **ctx.env, "FOREMAN_RUN_DIR": str(ctx.run_dir),
               "PATH": fm_bin + os.pathsep + os.environ.get("PATH", "")}
        # the run's variables under both names (names.both): ctx.env holds the first names, scripts may read either
        for k in [k for k in ctx.env if k.startswith(names.OLD_ENV_PREFIX)] + ["FOREMAN_RUN_DIR"]:
            env.update(names.both(k, env[k]))
        return env

    def launch(self, ctx: RunContext) -> subprocess.Popen:
        cmd = self.build_command(ctx)
        exe = shutil.which(cmd[0]) or cmd[0]
        stdin = self.prompt_mode == "stdin"
        proc = subprocess.Popen([exe, *cmd[1:]], cwd=ctx.worktree, env=self.env(ctx),
                                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, **popen_flags())
        if stdin:                            # on a thread: a CLI that reads its prompt late (or never) must not
            t = threading.Thread(target=self._send_prompt, args=(proc, ctx), daemon=True)   # stall the drain
            t.start()
            proc._fm_prompt = t
        return proc

    def _send_prompt(self, proc: subprocess.Popen, ctx: RunContext) -> None:
        """Prompt via stdin: no shell quoting issues on Windows. A CLI that does not read stdin closes it, and the write
        then fails (BrokenPipeError, or EINVAL on Windows): that must not crash the run. The output is still drained
        and the worker blocks the run as tooling if the agent did nothing (2026-11-09, agy -p on #895)."""
        for step in (lambda: proc.stdin.write(ctx.prompt), proc.stdin.close):
            try:
                step()
            except (OSError, ValueError) as e:      # ValueError: write to a pipe already closed by the failed write
                if "stdin_closed" not in ctx.parse:
                    ctx.parse["stdin_closed"] = f"{type(e).__name__}: {e}"
                    try:
                        with open(ctx.log_path, "a", encoding="utf-8") as log:
                            log.write(f"[workcard] {self.name}: the agent closed its stdin before taking the prompt "
                                      f"({ctx.parse['stdin_closed']}); if it does not read stdin, set prompt = \"file\" "
                                      "or \"arg\" in its [adapters] table\n")
                    except OSError:
                        pass

    def consume(self, proc: subprocess.Popen, ctx: RunContext) -> None:
        """Drain output to the run log, parsing usage where the vendor emits it."""
        with open(ctx.log_path, "a", encoding="utf-8") as log:
            failed = False
            for line in proc.stdout:
                line = self.redact(line)
                log.write(line)
                try:
                    self.on_line(line, ctx)
                except Exception as e:          # a parser bug costs usage numbers, never the drain (or the run)
                    if not failed:
                        log.write(f"[workcard] {self.name}: could not parse the output ({type(e).__name__}: {e}); "
                                  "usage from here on may be missing\n")
                    failed = True
        proc.wait()
        sender = getattr(proc, "_fm_prompt", None)
        if sender is not None:
            sender.join(10)                  # the pipe is gone once the process is: the write ends quickly

    def on_line(self, line: str, ctx: RunContext) -> None:
        pass


OUTPUTS = ("text", "stream-json")
PROMPTS = ("stdin", "file", "arg")
LONG_PROMPT_CHARS = 20000     # Windows stops a command line near 32k characters; leave room for the rest of it
PROMPT_FILE = "PROMPT.md"


class GenericAdapter(Adapter):
    """Any CLI agent that reads its prompt on stdin. By default its output is only logged: usage is unknown and tool
    calls are not counted unless the agent calls `work` itself. With `output = "stream-json"` (and the CLI's own flag
    for JSONL output in `args`), token usage, any reported cost, tool events and the final result are read from the
    events (see streamjson.py); unknown event shapes are ignored."""
    name = "generic"

    def __init__(self, settings: dict | None = None):
        super().__init__(settings)
        self.output = str((settings or {}).get("output") or "text")
        if self.output not in OUTPUTS:
            raise ValueError(f"[adapters] output = {self.output!r}: use one of {', '.join(OUTPUTS)}")
        if self.output == "stream-json":
            self.measures = ("tokens",)        # tool calls and dollars count once the CLI reports them
            self.usd_if_reported = True        # ... so a monthly_usd cap can hold it from then on (Worker._pick_vendor)
        # How the prompt reaches the CLI. stdin (default); "file": written to <run dir>/PROMPT.md, its path put where
        # args say {prompt_file} (or appended); "arg": the text itself where args say {prompt} (or appended). Both
        # placeholders work in any mode. "file" is the safe choice on Windows, whose command line stops near 32k chars.
        self.prompt_mode = str((settings or {}).get("prompt") or "stdin")
        if self.prompt_mode not in PROMPTS:
            raise ValueError(f"[adapters] prompt = {self.prompt_mode!r}: use one of {', '.join(PROMPTS)}")

    def build_command(self, ctx: RunContext) -> list[str]:
        path = Path(ctx.run_dir) / PROMPT_FILE
        args = [str(a) for a in self.args]
        if self.prompt_mode == "file" or any("{prompt_file}" in a for a in args):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(ctx.prompt, encoding="utf-8")
        has_file, has_text = any("{prompt_file}" in a for a in args), any("{prompt}" in a for a in args)
        # 2026-11-26: a review brief that inlines a skill and a style brief passed 32k characters; on a machine whose
        # adapter put the text on the command line every attempt died with WinError 206 ("filename or extension too
        # long") and the card waited for a person. A prompt too long for a command line goes to the file instead, and
        # the argument becomes one sentence pointing at it.
        text = ctx.prompt
        if (has_text or self.prompt_mode == "arg") and len(text) > LONG_PROMPT_CHARS:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(ctx.prompt, encoding="utf-8")
            text = f"Your task is in the file {path}. Read all of it first, then do exactly what it says."
        args = [a.replace("{prompt_file}", str(path)).replace("{prompt}", text) for a in args]       # file first:
        if self.prompt_mode == "file" and not has_file:                                              # a prompt may
            args.append(str(path))                                                                   # quote either
        elif self.prompt_mode == "arg" and not has_text:
            args.append(text)
        return [self.command, *args]

    def on_line(self, line: str, ctx: RunContext) -> None:
        if self.output != "stream-json":
            return
        from .streamjson import on_event, parse_line
        try:
            ev = parse_line(line)
        except (ValueError, RecursionError):        # e.g. a huge integer literal or deeply nested junk
            return
        if ev is not None:
            on_event(ev, ctx, ctx.parse)

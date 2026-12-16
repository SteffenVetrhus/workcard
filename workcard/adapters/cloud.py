"""Agents in vendor-managed cloud sessions: no machine of yours runs the agent.

The worker keeps every guarantee it has for local agents. It pushes a handoff branch with the task
brief committed as `.foreman-task.md`, starts the session with a short instruction (the brief never
goes through a command line, so there is no length limit), and waits for a pushed commit carrying the
trailer `Foreman-Done: <run id>`. It then takes that tree, drops the brief, and generates, commits,
re-runs the checks and pushes on the worker, exactly as for a local run. The cloud session's own claims
are never evidence.

    [adapters.claude-cloud]
    kind = "cloud"
    command = "claude"
    args = ["--cloud", "{instruction}"]     # Claude Code on the web; billed to the logged-in plan
    family = "claude"                        # cards with `requires.agent: claude` may use it
    poll_seconds = 30

Placeholders in args: {instruction}, {branch} (the handoff branch), {repo}, {run_id}. Any CLI that
starts a session for the current directory's remote and branch works the same way. (Claude Code CLI
2.1.318 only runs `--cloud` from an interactive terminal, so use a routine for unattended workers.)

Headless and billed to the claude.ai plan: a Claude Code routine with an API trigger.

    [adapters.claude-routine]
    kind = "cloud"
    routine = "trig_..."                     # the routine's API trigger id (claude.ai/code/routines)
    token_env = "WORKCARD_ROUTINE_TOKEN"     # env var holding the trigger token; never in config (FOREMAN_... still read)
    family = "claude"

Create the routine on the web for the code repo, with a saved prompt that defers to the payload, e.g.
"You are a Workcard worker session. Follow the instructions in the routine fire payload exactly." Each
run sends the per-task text (fetch and check out the handoff branch, read the brief, push the result).
Routine sessions may push to a `claude/...` branch of their own; the worker searches every branch for
the done line and requires the result to build on the brief commit. Limits: 30 fires/hour per routine,
100/hour per account (a 429 is retried after Retry-After, up to 3 times).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import names
from ..util import popen_flags
from .base import Adapter, RunContext

TASK_FILE = ".foreman-task.md"
SESSION_RE = re.compile(r"(https://claude\.ai/code/[^\s\"')]+|session_[A-Za-z0-9]+)")


def done_trailer(run_id: str) -> str:
    return f"Foreman-Done: {run_id}"


def blocked_trailer(run_id: str) -> str:
    return f"Foreman-Blocked: {run_id}"


def cloud_protocol(branch: str, run_id: str, checks: list[str]) -> str:
    listed = "\n".join(f"   - `{c}`" for c in checks) or "   - (none listed)"
    return f"""

## You are running in a cloud session (read this before the task above)

- Work on the git branch `{branch}`, which this session started from. The `work` commands mentioned
  above are not available here: ignore them. Budgets still apply: stay inside the scope and be brief.
- Before finishing, run these checks if this environment can (the worker re-runs them either way):
{listed}
- When you are done, commit everything and push to `{branch}` (`git push origin HEAD:{branch}`).
  The LAST commit message must end with a short summary paragraph and then this exact line:
  `{done_trailer(run_id)}`
- If you cannot finish, still commit and push what you have, ending the last commit message with
  the reason and then: `{blocked_trailer(run_id)}`
- Do not delete or edit `{TASK_FILE}`; the worker removes it. Do not open a pull request.
"""


TRAILER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*: \S")


def summary(message: str, mark: str) -> str:
    """The summary in a session's final commit message: the text before the marker, without the trailer
    lines vendors add (Co-Authored-By, Claude-Session, Signed-off-by, ...). Falls back to the subject."""
    lines = message.split(mark)[0].strip().splitlines()
    while lines and (TRAILER_RE.match(lines[-1]) or not lines[-1].strip()):
        lines.pop()
    paras = "\n".join(lines).strip().split("\n\n")
    return paras[-1].strip()[:2000] if paras and paras[-1].strip() else ""


def instruction(run_id: str) -> str:
    return (f"Read {TASK_FILE} in the repository root and do exactly that task. When finished, push to "
            f"this branch with a final commit message ending in the line '{done_trailer(run_id)}'.")


def routine_text(run_id: str, branch: str, repo: str) -> str:
    """Per-run payload for a routine: it starts on the default branch, so it first checks out the handoff."""
    return (f"Workcard task {run_id} for {repo}. First run `git fetch origin {branch}` and "
            f"`git checkout -B {branch} origin/{branch}`. Then read {TASK_FILE} in the repository root and "
            f"do exactly that task. Push the result to `{branch}` (if that push is refused, push to the branch "
            f"you are allowed to; the result is found either way). The final commit message must end with the "
            f"line '{done_trailer(run_id)}'. Do not open a pull request.")


# What a cloud sandbox has unless `[adapters.<name>] caps = [...]` says otherwise. A card that needs anything else
# (dotnet, docker, unity*, os-windows, a GPU) is left to a local agent: cloud sessions came back with untested code.
SANDBOX_CAPS = ("git", "python", "node", "os-linux")


class CloudAdapter(Adapter):
    name = "cloud"
    remote = True                   # the worker hands off a branch and waits instead of watching a process
    measures: tuple = ()            # usage is not reported back: recorded as unknown, never 0
    default_command = "claude"
    default_args = ["--cloud", "{instruction}"]

    @property
    def token_env(self) -> str:
        """The routine's token variable: `token_env`, else WORKCARD_ROUTINE_TOKEN, or FOREMAN_ROUTINE_TOKEN when only
        that one is set (names.secret_env); "" for an adapter that is not a routine."""
        return self._token_env or (names.secret_env("ROUTINE_TOKEN") if self.routine else "")

    def __init__(self, settings: dict | None = None):
        super().__init__(settings)
        s = settings or {}
        self.caps = sorted(set(s.get("caps") or SANDBOX_CAPS))        # what the remote sandbox offers
        self.poll_seconds = float(s.get("poll_seconds", 30))
        self.full_fetch_every = int(s.get("full_fetch_every", 4))     # polls between searches of all branches
        self.routine = s.get("routine") or ""
        self._token_env = s.get("token_env") or ""
        self.api_base = (s.get("api_base") or "https://api.anthropic.com").rstrip("/")
        self.api_version = s.get("api_version") or "2026-10-21"
        if self.routine:
            self.full_fetch_every = int(s.get("full_fetch_every", 1))  # routine sessions push to their own branch
        self._family = s.get("family") or ("claude" if self.routine else Path(self.command).stem.lower())

    # -- availability and secrets (the trigger token lives only in this machine's environment) ----------
    def missing_env(self) -> list[str]:
        missing = super().missing_env()
        if self.token_env and not os.environ.get(self.token_env):
            missing.append(self.token_env)
        return missing

    def available(self) -> bool:
        if self.routine:
            return not self.missing_env()
        return super().available()

    def secrets(self) -> list[str]:
        token = os.environ.get(self.token_env) if self.token_env else None
        return super().secrets() + ([token] if token else [])

    def start(self, ctx: RunContext, on_proc=lambda p: None) -> dict:
        """Start the session: {"code": 0 | n, "tail": text}. The session URL ends up in ctx.env."""
        if self.routine:
            return self._fire(ctx)
        proc = self.launch(ctx)
        on_proc(proc)
        self.consume(proc, ctx)
        return {"code": proc.returncode or 0, "tail": ""}

    def _fire(self, ctx: RunContext, attempts: int = 3) -> dict:
        body = json.dumps({"text": routine_text(ctx.env.get("FOREMAN_RUN_ID", ""), ctx.env.get("FOREMAN_HANDOFF", ""),
                                                 ctx.env.get("FOREMAN_REPO", ""))}).encode("utf-8")
        url = f"{self.api_base}/v1/claude_code/routines/{self.routine}/fire"
        headers = {"Authorization": f"Bearer {os.environ.get(self.token_env, '')}", "Content-Type": "application/json",
                   "anthropic-version": self.api_version}
        last = ""
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.loads(resp.read().decode("utf-8") or "{}")
                session = data.get("claude_code_session_url") or data.get("claude_code_session_id")
                if session:
                    ctx.env["FOREMAN_SESSION"] = session
                    ctx.ledger.record("cloud_session", session=session)
                with open(ctx.log_path, "a", encoding="utf-8") as log:
                    log.write(f"fired routine {self.routine}: {session or data}\n")
                return {"code": 0, "tail": ""}
            except urllib.error.HTTPError as e:
                detail = self.redact(e.read().decode("utf-8", "replace")[:300])
                last = f"routine fire returned HTTP {e.code}: {detail}"
                if e.code == 429 and attempt + 1 < attempts:
                    time.sleep(min(float(e.headers.get("Retry-After") or 30), 300))
                    continue
                if e.code in (502, 503, 504) and attempt + 1 < attempts:
                    time.sleep(5 * (attempt + 1))
                    continue
                return {"code": e.code, "tail": last}
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = f"routine fire failed: {self.redact(str(e))}"
                if attempt + 1 < attempts:
                    time.sleep(5 * (attempt + 1))
                    continue
        return {"code": 1, "tail": last}

    @property
    def family(self) -> str:
        return self._family if self._family in ("claude", "codex") else self.name

    def build_command(self, ctx: RunContext) -> list[str]:
        values = {"instruction": instruction(ctx.env.get("FOREMAN_RUN_ID", "")),
                  "branch": ctx.env.get("FOREMAN_HANDOFF", ""), "repo": ctx.env.get("FOREMAN_REPO", ""),
                  "run_id": ctx.env.get("FOREMAN_RUN_ID", "")}
        out = [self.command]
        for a in self.args:
            for k, v in values.items():
                a = a.replace("{" + k + "}", v)
            out.append(a)
        return out

    def launch(self, ctx: RunContext) -> subprocess.Popen:
        """Start the session. The command returns once the session exists; the agent then runs remotely."""
        cmd = self.build_command(ctx)
        exe = shutil.which(cmd[0]) or cmd[0]
        return subprocess.Popen([exe, *cmd[1:]], cwd=ctx.worktree, env=self.env(ctx), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, **popen_flags())

    def on_line(self, line: str, ctx: RunContext) -> None:
        m = SESSION_RE.search(line)
        if m and not ctx.env.get("FOREMAN_SESSION"):
            ctx.env["FOREMAN_SESSION"] = m.group(1)
            ctx.ledger.record("cloud_session", session=m.group(1))

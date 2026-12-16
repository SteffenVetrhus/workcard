"""Claude Managed Agents: Anthropic runs the agent and its sandbox, billed to an API key.

Same handoff protocol as the other cloud adapters (see cloud.py): the worker pushes a handoff branch with
the brief, the session works on it and pushes a commit marked `Foreman-Done: <run id>`, and the worker
verifies the result itself. What Managed Agents adds:

- The session is created with the repository mounted at the handoff branch. Its GitHub token is injected
  by Anthropic's git proxy and never enters the sandbox.
- Cost is reported (`usage.list_cost`), so `monthly_usd` caps work as for `claude -p` with an API key, and
  each session carries a hard spend limit (`session_budget_usd`) that the platform enforces.
- Status is polled: a session that ends, runs out of retries, hits its budget or refuses is noticed at
  once instead of at the backstop. Tool calls the server pauses for approval are denied (nobody watches).

    [adapters.claude-managed]
    kind = "managed"
    api_key_env = "WORKCARD_CLAUDE_API_KEY"          # this machine's env var with the API key
    github_token_env = "WORKCARD_MANAGED_GITHUB_TOKEN" # fine-grained PAT: Contents read+write on the repo
    model = "claude-opus-5-5"
    session_budget_usd = 5                           # hard cap per session (list price)
    # agent_id / environment_id: reuse existing ones; otherwise created once and cached in ~/.foreman

Needs the `anthropic` package (`pip install "workcard[managed]"`). Sessions are left in place when they
finish (review them in the Console); nothing is archived or deleted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

from .. import names
from ..util import read_json, write_json
from .base import RunContext
from .cloud import CloudAdapter, instruction

DEFAULT_MODEL = "claude-opus-5-5"
SYSTEM = ("You are a coding agent working for Workcard, a task coordinator. Each session gives you one small task "
          "with acceptance checks and a fixed scope. Do only that task, stay inside the scope, run the checks "
          "if you can, commit, and push to the branch you were given. Never open pull requests.")
TOOLSET = {"type": "agent_toolset_20260401",
           "default_config": {"enabled": True, "permission_policy": {"type": "auto"}},
           "configs": [{"name": "web_fetch", "enabled": False}, {"name": "web_search", "enabled": False}]}
NETWORKING = {"type": "limited", "allow_package_managers": True}
MOUNT = "/workspace/repo"


class ManagedAdapter(CloudAdapter):
    name = "managed"
    remote = True
    measures = ("tokens", "usd")

    # The defaults are looked up when used: WORKCARD_..., or FOREMAN_... on a machine that has only the first name set
    # (names.secret_env), whenever that variable was set.
    @property
    def api_key_env(self) -> str:
        return self._api_key_env or names.secret_env("CLAUDE_API_KEY")

    @property
    def github_token_env(self) -> str:
        return self._github_token_env or names.secret_env("MANAGED_GITHUB_TOKEN")

    def __init__(self, settings: dict | None = None):
        super().__init__({"command": "managed-agents", **(settings or {})})
        s = settings or {}
        self._api_key_env = s.get("api_key_env") or ""
        self._github_token_env = s.get("github_token_env") or ""
        self.model = s.get("model") or DEFAULT_MODEL
        self.budget_usd = float(s.get("session_budget_usd", 5))
        self.agent_id = s.get("agent_id") or ""
        self.environment_id = s.get("environment_id") or ""
        self.full_fetch_every = int(s.get("full_fetch_every", 4))
        self._family = "claude"
        self._client = None

    # -- availability and secrets ----------------------------------------------------------------------
    def missing_env(self) -> list[str]:
        return [n for n in (self.api_key_env, self.github_token_env) if not os.environ.get(n)]

    def available(self) -> bool:
        if self.missing_env():
            return False
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return True

    def secrets(self) -> list[str]:
        return [v for n in (self.api_key_env, self.github_token_env) if (v := os.environ.get(n))]

    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(api_key=os.environ[self.api_key_env])
        return self._client

    # -- agent and environment: created once, then reused ------------------------------------------------
    def _ids(self, home: Path) -> tuple[str, str]:
        key = hashlib.sha256(json.dumps([self.model, SYSTEM, TOOLSET, NETWORKING], sort_keys=True).encode()).hexdigest()[:16]
        path = Path(home) / "managed-agents.json"
        cache = read_json(path, {}) or {}
        ids = cache.get(key) or {}
        agent_id = self.agent_id or ids.get("agent_id")
        env_id = self.environment_id or ids.get("environment_id")
        c = self.client()
        if not env_id:
            env_id = c.beta.environments.create(name="workcard", config={"type": "cloud", "networking": NETWORKING}).id
        if not agent_id:
            agent_id = c.beta.agents.create(name="workcard", model=self.model, system=SYSTEM, tools=[TOOLSET]).id
        if ids != {"agent_id": agent_id, "environment_id": env_id} and not (self.agent_id and self.environment_id):
            cache[key] = {"agent_id": agent_id, "environment_id": env_id}
            write_json(path, cache)
        return agent_id, env_id

    # -- one run ---------------------------------------------------------------------------------------
    def start(self, ctx: RunContext, on_proc=lambda p: None) -> dict:
        try:
            agent_id, env_id = self._ids(Path(ctx.env.get("FOREMAN_HOME") or names.home_dir()))
            run_id, branch, repo = ctx.env.get("FOREMAN_RUN_ID", ""), ctx.env.get("FOREMAN_HANDOFF", ""), ctx.env.get("FOREMAN_REPO", "")
            session = self.client().beta.sessions.create(
                agent=agent_id, environment_id=env_id, title=f"Workcard {repo} {run_id}"[:200],
                metadata={"foreman_run": run_id, "foreman_repo": repo},
                budget={"type": "limit", "max_list_cost": {"amount": str(max(1, round(self.budget_usd * 100))),
                                                           "currency": "USD"}},
                resources=[{"type": "github_repository", "url": f"https://github.com/{repo}", "mount_path": MOUNT,
                            "authorization_token": os.environ[self.github_token_env],
                            "checkout": {"type": "branch", "name": branch}}],
                initial_events=[{"type": "user.message", "content": [{"type": "text", "text":
                                 f"The repository is at {MOUNT}, on branch `{branch}`. " + instruction(run_id)}]}],
            )
        except Exception as e:                     # API errors carry no secrets, but redact to be sure
            return {"code": 1, "tail": self.redact(f"could not start a Managed Agents session: {type(e).__name__}: {e}")[:600]}
        ctx.env["FOREMAN_SESSION"] = session.id
        ctx.env["FOREMAN_SESSION_ID"] = session.id
        ctx.ledger.record("cloud_session", session=session.id)
        ctx.ledger.record("model", model=str(self.model))
        with open(ctx.log_path, "a", encoding="utf-8") as log:
            log.write(f"managed agents session {session.id} (agent {agent_id}, environment {env_id})\n")
        return {"code": 0, "tail": ""}

    def check(self, ctx: RunContext) -> tuple[str, str]:
        """("running" | "ended" | "failed", detail). Records cost; denies tool calls paused for approval."""
        sid = ctx.env.get("FOREMAN_SESSION_ID")
        if not sid:
            return "running", ""
        c = self.client()
        try:
            s = c.beta.sessions.retrieve(session_id=sid)
        except Exception as e:
            return "running", f"status unavailable: {type(e).__name__}"      # transient: git polling continues
        self._record_usage(ctx, s)
        if s.status == "terminated":
            return "failed", "the Managed Agents session terminated"
        if s.status != "idle":
            return "running", ""
        idle = next(iter(c.beta.sessions.events.list(session_id=sid, types=["session.status_idle"], order="desc",
                                                     limit=1)), None)
        reason = getattr(getattr(idle, "stop_reason", None), "type", "") if idle else ""
        if reason == "requires_action":
            ids = list(getattr(idle.stop_reason, "event_ids", []) or [])
            if ids:
                c.beta.sessions.events.send(session_id=sid, events=[
                    {"type": "user.tool_confirmation", "tool_use_id": i, "result": "deny",
                     "deny_message": "Unattended run: this call needs approval nobody can give. Find another way "
                                     "or stop and report it as blocked."} for i in ids])
                ctx.ledger.record("cloud_denied", events=ids)
            return "running", ""
        if reason == "end_turn":
            return "ended", "the Managed Agents session finished its turn"
        if reason == "budget_reached":
            return "failed", f"the Managed Agents session reached its ${self.budget_usd:g} budget (session_budget_usd)"
        if reason == "retries_exhausted":
            return "failed", "the Managed Agents session ran out of retries"
        if reason == "refusal":
            return "failed", "the Managed Agents session stopped with a refusal"
        return "running", ""

    # -- leads in the cloud: one question, one answer ------------------------------------------------------
    def ask(self, prompt: str, repo: str, ref: str, home=None, minutes: float = 15, on_session=lambda sid: None):
        """Run a read-only session on `repo` at `ref` (a branch or a full commit SHA) and return
        (its final message, {"tokens", "usd"}). Used for team leads' reviews, triages and plans."""
        c = self.client()
        agent_id, env_id = self._ids(Path(home or names.home_dir()))
        checkout = {"type": "commit", "sha": ref} if re.fullmatch(r"[0-9a-f]{40}", ref or "") else {"type": "branch", "name": ref}
        note = ("\n\n(This session runs in the cloud: the `work` command is not available. Do not edit, commit or push "
                "anything. Where the brief says to run an `work verdict` or `work triage` command, write that exact command "
                "as the last line of your final message instead.)")
        s = c.beta.sessions.create(
            agent=agent_id, environment_id=env_id, title=f"Workcard lead {repo}"[:200],
            budget={"type": "limit", "max_list_cost": {"amount": str(max(1, round(self.budget_usd * 100))), "currency": "USD"}},
            resources=[{"type": "github_repository", "url": f"https://github.com/{repo}", "mount_path": MOUNT,
                        "authorization_token": os.environ[self.github_token_env], "checkout": checkout}],
            initial_events=[{"type": "user.message", "content": [{"type": "text", "text": prompt + note}]}])
        on_session(s.id)
        deadline = time.monotonic() + minutes * 60 * 2
        usage = {"tokens": None, "usd": None}
        while True:
            cur = c.beta.sessions.retrieve(session_id=s.id)
            usage = self._usage(cur) or usage
            if cur.status == "terminated":
                raise RuntimeError("the lead's Managed Agents session terminated")
            if cur.status == "idle":
                idle = next(iter(c.beta.sessions.events.list(session_id=s.id, types=["session.status_idle"],
                                                             order="desc", limit=1)), None)
                reason = getattr(getattr(idle, "stop_reason", None), "type", "") if idle else ""
                if reason == "end_turn":
                    break
                if reason == "requires_action":
                    ids = list(getattr(idle.stop_reason, "event_ids", []) or [])
                    if ids:
                        c.beta.sessions.events.send(session_id=s.id, events=[
                            {"type": "user.tool_confirmation", "tool_use_id": i, "result": "deny",
                             "deny_message": "Read-only review: no approvals are given."} for i in ids])
                elif reason in ("budget_reached", "retries_exhausted", "refusal"):
                    raise RuntimeError(f"the lead's Managed Agents session stopped: {reason}")
            if time.monotonic() > deadline:
                raise RuntimeError("the lead's Managed Agents session did not finish in time")
            time.sleep(self.poll_seconds)
        last = next(iter(c.beta.sessions.events.list(session_id=s.id, types=["agent.message"], order="desc", limit=1)), None)
        text = "".join(getattr(b, "text", "") or "" for b in (getattr(last, "content", None) or []))
        return text, usage

    @staticmethod
    def _usage(s) -> dict | None:
        u = getattr(s, "usage", None)
        if not u:
            return None
        cost = getattr(u, "list_cost", None)
        return {"tokens": sum(int(getattr(u, k, 0) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens")),
                "usd": int(cost.amount) / 100 if cost is not None and getattr(cost, "amount", None) else None}

    def _record_usage(self, ctx: RunContext, s) -> None:
        u = getattr(s, "usage", None)
        if not u:
            return
        tokens = sum(int(getattr(u, k, 0) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens"))
        cost = getattr(u, "list_cost", None)
        usd = int(cost.amount) / 100 if cost is not None and getattr(cost, "amount", None) else None
        ctx.ledger.record("usage", tokens_total=tokens, usd=usd)

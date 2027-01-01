"""The working protocol every agent gets, whatever the vendor. Kept in one place so Claude,
Codex and future adapters receive identical instructions."""
from __future__ import annotations

import yaml

from .testscope import builder_text

PROTOCOL = """\
# Workcard working protocol

You are working on one quantified task. The task card below is your contract.

1. Do only what the goal and acceptance checks require. No drive-by refactors, no extra
   features, no speculative tests. If you find other worthwhile work, record it with
   `work note "..."` instead of doing it.
2. Stay inside `scope.paths`; never touch `scope.forbid`: a run that changes a file there is blocked.
3. You have a budget (minutes, tool calls, tokens, files). Run `work budget` to see what you have
   used. Warnings appear at 50/80/100%. Past 100%: stop expanding, run acceptance and wrap up.
4. Run the acceptance commands yourself before finishing. They are re-run by the worker; the
   task only passes if they pass.
5. If you cannot finish, run `work checkpoint "<what is done, what is left, next step>"` so the
   next agent (any vendor, any machine) can resume.
6. Finish with `work done --summary "<one paragraph: what changed and why>"`.
7. Do not commit, push, open PRs or edit GitHub issues. The worker commits your working tree as it
   stands and runs the checks again itself; files you leave edited are what gets tested.
8. If the goal depends on a decision that is not yours to make (a business rule, an ambiguous
   requirement), do not guess. Run `work ask "<question>" --context "<where it came up, and what each
   reading means>" --option "<one answer>" --option "<another>"` and end your session. Ask before you
   build on the open decision: nothing you wrote is verified, and the next agent starts again with
   the answer.
"""

LOCAL_CHECKS = ("4. Run the acceptance commands yourself before finishing. They are re-run by the worker; the\n"
                "   task only passes if they pass.")
REMOTE_CHECKS = ("4. The worker re-runs the acceptance commands on its own machine after you finish. Run them\n"
                 "   yourself only if this environment has the tools they need; if it does not, say so in your\n"
                 "   summary and carry on. Missing tools here are not a failure of the task.")
assert LOCAL_CHECKS in PROTOCOL
PROTOCOL_REMOTE = PROTOCOL.replace(LOCAL_CHECKS, REMOTE_CHECKS)


def card_block(card: dict) -> str:
    return "```yaml\n" + yaml.safe_dump(card, sort_keys=False, allow_unicode=True) + "```"


def build_prompt(meta: dict, checkpoint: str = "", issue_body_notes: str = "", extra: str = "",
                 remote: bool = False) -> str:
    """The brief. `remote`: a cloud session, which may lack the toolchain the checks need."""
    card = meta["card"]
    parts = [PROTOCOL_REMOTE if remote else PROTOCOL, f"## Task {meta['key']}: {meta.get('title', '')}", card_block(card)]
    if builder_text(card):
        parts.append(builder_text(card))
    if issue_body_notes.strip():
        parts += ["## Notes from the issue", issue_body_notes.strip()]
    if extra.strip():
        parts.append(extra.strip())
    if checkpoint.strip():
        parts += ["## Resume from previous checkpoint", checkpoint.strip()]
    return "\n\n".join(parts)


def session_context(meta: dict, usage_line: str) -> str:
    tests = builder_text(meta["card"])
    return (f"{PROTOCOL}\n## Current task {meta['key']}\n{card_block(meta['card'])}\n" + (f"{tests}\n" if tests else "")
            + f"Budget so far: {usage_line}")

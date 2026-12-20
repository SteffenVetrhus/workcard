"""What an agent can do from inside a run (budget, checkpoint, note, done). Shared by the `work`
CLI and the MCP server, so terminal and app agents behave identically."""
from __future__ import annotations

import json
from pathlib import Path

from . import names
from .ledger import Ledger, find_run_dir, format_summary
from .util import iso, write_json


class NotInRun(Exception):
    pass


# Set by the worker for every agent process it starts (adapters/base.py env, worker.py run env, cloud sessions).
RUN_ENV = tuple(f"{p}{n}" for n in ("RUN_DIR", "RUN_ID", "SESSION", "SESSION_ID", "HANDOFF") for p in ("WORKCARD_", "FOREMAN_"))


def run_live(run_dir: Path) -> bool:
    """Whether a run folder belongs to a run that may still be going: it has its card and no result yet. A kept
    worktree's `.foreman/` folders of runs that ended carry their result.json and do not count.

    No time window (final review of #57): the worker's backstop is configurable and can be off
    (`backstop_factor = 0`), so a run past any fixed window may still be running, and then an agent would reach the
    person path. A folder of a run that died without a result counts as live: a person standing in it is refused
    with a hint (person_hint), which is the safe way round."""
    run_dir = Path(run_dir)
    return (run_dir / "card.json").exists() and not (run_dir / "result.json").exists()


def run_context(cwd: Path | None = None) -> tuple[Path | None, str]:
    """(run folder or None, the marker that shows it) when this process is inside a Workcard run; (None, "") when not.
    Markers: FOREMAN_RUN_DIR (or any other run variable the worker sets for agent processes), or a live run's
    card.json in `.foreman/` or `.foreman/<review>/` above the working folder (a vendor may start the MCP server
    without the agent's environment, but in the agent's folder). When several live runs' folders are there, the
    newest is this one; folders of runs that ended (a kept worktree) do not count. A run variable without a live
    run folder still means inside a run: the caller must not act as a person."""
    import os
    env = names.getenv("RUN_DIR")
    if env and run_live(Path(env)):
        return Path(env), "WORKCARD_RUN_DIR" if os.environ.get("WORKCARD_RUN_DIR") else "FOREMAN_RUN_DIR"
    try:
        here = Path(cwd or os.getcwd()).resolve()
    except OSError:
        here = None
    for d in ((here, *here.parents) if here else ()):
        cards = [c for c in [d / ".foreman" / "card.json", *(d / ".foreman").glob("*/card.json")] if c.is_file()]
        live = [c for c in cards if run_live(c.parent)]
        if live:
            newest = max(live, key=lambda c: c.stat().st_mtime)
            return newest.parent, f"the live run folder {newest.parent}"
        if cards:
            # Only folders of runs that ended (a kept worktree): still never a person's review from here. A verdict
            # written into such a folder would be lost, and an agent can make its own folder look ended
            # (final review of #57), so the caller refuses.
            return None, f"the run folder {cards[0].parent}"
    for name in RUN_ENV:
        if os.environ.get(name):
            return None, name
    return None, ""


def person_hint(marker: str) -> str:
    """What a person who hit a run marker by accident does about it."""
    if marker in RUN_ENV:
        return f"if you are a person, unset {marker} and try again"
    return "if you are a person, run it from outside that folder"


# The `work` commands a process inside a run may start: what an agent reports with (budget, checkpoint, note, done), a
# judging session's own record (verdict, triage, director), the vendor hook, and the commands cards use as checks
# (`work unity test`, `work measure`). `mcp` starts the server; its tools make the same distinction (IN_RUN_TOOLS).
# Every other command acts as a person (approve, accept, task new, team set, update, ...) and is refused there.
IN_RUN_COMMANDS = ("budget", "checkpoint", "note", "done", "ask", "verdict", "triage", "director", "hook", "measure", "mcp")
IN_RUN_SUBCOMMANDS = (("unity", "test"),)
# What an agent's allow rules name: the commands above that an agent types itself (adapters/claude.py).
AGENT_COMMANDS = ("budget", "checkpoint", "note", "done", "ask", "verdict", "triage", "director", "measure")
IN_RUN_TOOLS = ("foreman_budget", "foreman_checkpoint", "foreman_note", "foreman_done", "foreman_ask", "foreman_verdict")


def person_refusal(what: str, allowed: bool, cwd: Path | None = None, instead: tuple = ()) -> str | None:
    """Why `what` (a `work` command or an MCP tool) is refused here, or None when it may run: it acts as a person and
    this process is inside a Workcard run (run_context). 2026-12-13: an agent's allow rule was `work:*`, and nothing
    in the CLI looked where it ran, so an agent in a run could `work task new` a card with any check (filed, approved
    and run), `work approve`, or `work accept` the commit it was reviewing.

    Not a sandbox: a process that can change its environment and its folder is not stopped by this. It closes the
    path for an agent that may only start the commands on its allow list, and makes every other one explicit."""
    if allowed:
        return None
    _, marker = run_context(cwd)
    if not marker:
        return None
    names_ = instead or tuple("work " + c for c in AGENT_COMMANDS)
    return (f"refused: {what} acts as a person, and this is inside a Workcard run ({marker}). Inside a run only "
            f"these work: {', '.join(names_)}. Finish the card and leave the rest to the people it is for "
            f"({person_hint(marker)})")


def command_refusal(cmd: str | None, sub: str | None = None, cwd: Path | None = None) -> str | None:
    """person_refusal for a parsed `work` command (cli.main)."""
    if not cmd:
        return None
    name = f"`work {cmd} {sub}`" if isinstance(sub, str) and sub else f"`work {cmd}`"
    return person_refusal(name, cmd in IN_RUN_COMMANDS or (cmd, sub) in IN_RUN_SUBCOMMANDS, cwd)


def ledger(cwd: Path | None = None) -> Ledger:
    d = find_run_dir(cwd)
    if d is None:
        raise NotInRun("not inside a foreman run (no .foreman/card.json found)")
    return Ledger(d)


def budget(cwd=None) -> str:
    led = ledger(cwd)
    s = led.summary()
    lines = [format_summary(s)]
    worst = max(s["percent"].values(), default=0)
    if led.stop_requested():
        lines.append("BACKSTOP: checkpoint and finish now.")
    elif worst >= 100:
        lines.append("Over budget: run acceptance, checkpoint, then done.")
    elif worst >= 80:
        lines.append("Wrap up soon.")
    if led.state().get("repeats"):           # Codex cannot be told mid-run: the latest repeat warning shows here
        try:
            warns = [json.loads(x) for x in (led.dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x]
        except (OSError, ValueError):
            warns = []
        last = [w["msg"] for w in warns if w.get("kind") == "warn" and "] repeat:" in w.get("msg", "")]
        if last:
            lines.append(last[-1])
    return "\n".join(lines)


def checkpoint(text: str, cwd=None) -> str:
    led = ledger(cwd)
    with open(led.dir / "checkpoint.md", "a", encoding="utf-8") as f:
        f.write(f"## {iso()} ({led.meta.get('vendor')} on {led.meta.get('host')})\n{text}\n\n")
    led.record("fm", tool="checkpoint")
    return "checkpoint saved"


def note(text: str, cwd=None) -> str:
    led = ledger(cwd)
    with open(led.dir / "notes.md", "a", encoding="utf-8") as f:
        f.write(f"- {text}\n")
    led.record("fm", tool="note")
    return "note saved; the worker posts it to the issue"


def verdict(result: str, note: str, cwd=None, defects: list | None = None, followup=None,
            run_dir: Path | None = None, followup_notes: list | None = None) -> str:
    """A reviewer's or team lead's verdict on the exact commit it was given (pass, pass-with-followup or defect).
    `defects` are the findings one by one ({what, where, evidence} or plain text); they are kept as a list and
    appended to the note, so the correction carries each of them whole. `pass-with-followup` passes with a finding
    left open and needs `followup`, the card that carries it. `followup_notes` are a pass's own notes ("file:line:
    what and the corrected text"): kept on the review, collected on a card of their own, never a reason to stop."""
    from . import state
    led = Ledger(run_dir) if run_dir else ledger(cwd)
    if result == state.PASS_WITH_FOLLOWUP:
        raise NotInRun("pass-with-followup records a person's override and is not available inside a run: give pass "
                       "or defect (a person may pass it with a follow-up afterwards: work review --verdict "
                       "pass-with-followup --followup <issue#>)")
    followup, err = state.check_verdict(result, followup)
    if err:
        raise NotInRun(err)
    notes = state.clean_followup_notes(followup_notes) if result == "pass" else []
    items = [d if isinstance(d, dict) else {"what": str(d)} for d in (defects or []) if d]
    lines = [f"- {d.get('what', '')}" + (f" (where: {d['where']})" if d.get("where") else "")
             + (f" (evidence: {d['evidence']})" if d.get("evidence") else "") for d in items]
    full = "\n".join([note.strip(), *lines]).strip()
    write_json(led.dir / "verdict.json", {"verdict": result, "note": full[:8000], "summary": note.strip()[:500],
                                          "defects": items, "at": iso(), **({"followup": followup} if followup else {}),
                                          **({"followup_notes": notes} if notes else {})})
    led.record("fm", tool="verdict")
    return (f"verdict recorded: {state.verdict_text({'verdict': result, 'followup': followup, 'followup_notes': notes})}; "
            "the worker records it on the exact commit")


TRIAGE_ACTIONS = ("retry", "split", "escalate", "amend")


def triage(action: str, note: str, cwd=None, amend: dict | None = None) -> str:
    """A team lead's diagnosis of a blocked task: retry (with guidance), split, escalate, or amend (fix the card:
    `amend` = {"checks": [{"replace", "with"}], "scope_add": [paths]}; the worker validates and applies it)."""
    led = ledger(cwd)
    if action not in TRIAGE_ACTIONS:
        raise NotInRun("triage must be retry, split, escalate or amend")
    has = bool(amend and (amend.get("checks") or amend.get("scope_add")))
    if action == "amend" and not has:
        raise NotInRun('amend needs at least one --replace-check "<exact old cmd>" "<new cmd>" or --add-scope <path>')
    if action != "amend" and has:
        raise NotInRun("--replace-check and --add-scope belong to `work triage amend` only")
    data = {"action": action, "note": note.strip()[:3000], "at": iso()}
    if action == "amend":
        data["amend"] = {"checks": [{"replace": str(c["replace"]), "with": str(c["with"])} for c in amend.get("checks") or []],
                         "scope_add": [str(p) for p in amend.get("scope_add") or []]}
    write_json(led.dir / "triage.json", data)
    led.record("fm", tool="triage")
    return f"triage recorded: {action}"


def director(action: str, note: str, cwd=None, amend: dict | None = None, role: str | None = None,
             target: str | None = None, by: str | None = None) -> str:
    """The automatic director's decision on a card on the director's desk (director.py): amend, retry, review-again,
    correct, approve, supersede or owner. It is written to director.json of its own session only; the worker
    validates and applies it. There is no accept, merge or cancel here: `director.read` refuses every other action."""
    from . import director as rules
    led = ledger(cwd)
    if led.meta.get("role") != "director":
        raise NotInRun("work director records the automatic director's decision and only works inside its own session")
    raw = {"action": action, "note": note, **({"amend": amend} if amend else {}), **({"role": role} if role else {}),
           **({"target": target} if target else {}), **({"by": by} if by else {})}
    decision, why = rules.read(raw)
    if decision is None:
        raise NotInRun(f"not recorded: {why}")
    write_json(led.dir / "director.json", {**decision, "at": iso()})
    led.record("fm", tool="director")
    return f"director decision recorded: {action}"


def ask(question: str, context: str = "", options: list | None = None, cwd=None) -> str:
    """End a build run on a question only a person can answer (questions.py). The worker then verifies nothing and
    the card waits; the next run gets the question and the answer in its brief."""
    from . import questions
    led = ledger(cwd)
    meta = led.meta
    if meta.get("role"):
        raise NotInRun("refused: `work ask` is for the agent that builds a card. A review, triage or director session "
                       "records its own decision (work verdict, work triage, work director)")
    asked, limit = int(meta.get("questions_asked") or 0), meta.get("max_questions")
    limit = questions.MAX_DEFAULT if limit is None else int(limit)
    if asked >= limit:
        raise NotInRun(f"refused: this card has already stopped on {asked} question(s), and [cards] max_questions is "
                       f"{limit}. Decide with what the card and the earlier answers say, record what stays open with "
                       "`work checkpoint`, and finish with `work done`")
    q = questions.normalize({"question": question, "context": context, "options": list(options or [])})
    if q is None:
        raise NotInRun("refused: `work ask` needs the question, as one sentence a person can answer")
    path = led.dir / questions.FILE
    if path.is_symlink():                                # never written through a link left in its place
        path.unlink()
    write_json(path, {**q, "at": iso()})
    led.record("fm", tool="ask")
    return ("question recorded. End your session now: the worker verifies nothing you wrote, and the card waits for a "
            "person's answer. Do not also run `work done`.")


def done(summary: str, cwd=None) -> str:
    led = ledger(cwd)
    write_json(led.dir / "done.json", {"summary": summary, "at": iso()})
    led.record("fm", tool="done")
    return "marked done; the worker will verify acceptance and open the PR"

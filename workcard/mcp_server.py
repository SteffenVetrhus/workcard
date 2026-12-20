"""Workcard as an MCP server (stdio, newline-delimited JSON-RPC). Both Claude Code and Codex, in
their terminal and desktop apps, speak MCP, so this is the one vendor-neutral interface. The
agent you are chatting with does the thinking (e.g. writing a breakdown); these tools validate,
file and report, using exactly the same code paths as the `work` CLI.

Dependency-free on purpose: it only needs initialize, tools/list, tools/call and ping.
"""
from __future__ import annotations

import json
import re
import sys
import traceback
from pathlib import Path


from . import __version__

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = """\
Workcard turns work into quantified task cards on GitHub issues that workers on any machine run
in parallel. Use foreman_plan_context + foreman_submit_plan to break down a task of any size
(you write the breakdown; the tool validates and files it). Nothing runs until the user approves
with foreman_approve. Inside a foreman run, use foreman_budget / foreman_checkpoint /
foreman_note / foreman_done, and foreman_ask when the goal depends on a decision that is not yours."""

REPO = {"type": "string", "description": "owner/name. Optional when only one repo is configured "
                                         "or the current folder is a clone of it."}
NUMBER = {"type": "integer", "description": "issue number"}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


TOOLS = [
    ("foreman_status", "Workers, leases, today's token spend and the task board.",
     _schema({"repo": REPO, "include_closed": {"type": "boolean"}})),
    ("foreman_task_result", "Show the current task state, worker, exact revision, checks and next action.",
     _schema({"repo": REPO, "number": NUMBER}, ["number"])),
    ("foreman_validate_card", "Validate a task card without filing it. Returns errors (including team.toml [cards] refusals) or the normalised card with any card-writing warnings.",
     _schema({"card": {"type": "object"}}, ["card"])),
    ("foreman_create_task", "File one task card as a GitHub issue, always as fm:proposed: nothing runs "
                            "until the user approves it with foreman_approve. Use size epic for a big "
                            "piece of work you will break down next.",
     _schema({"repo": REPO, "title": {"type": "string"}, "card": {"type": "object"},
              "notes": {"type": "string"}}, ["title", "card"])),
    ("foreman_plan_context", "Everything needed to break down one issue: its card, notes, rules, the "
                             "JSON shape for children, allowed child sizes and calibrated budgets. For a plain "
                             "issue that is not a card, pass `source` (owner/repo#n) in place of `number`: the issue "
                             "is left as its author wrote it, a new epic is filed from it (in `into`, default the "
                             "issue's repo) with the issue's text in its notes, and the result's `key` is that epic: "
                             "submit the plan for it.",
     _schema({"repo": REPO, "number": NUMBER, "source": {"type": "string", "description": "a plain issue, owner/repo#n"},
              "into": {"type": "string", "description": "owner/name of the repo the epic is filed in"},
              "again": {"type": "boolean", "description": "file a new epic although the source was planned before"}})),
    ("foreman_submit_plan", "Validate and file a breakdown (children may nest under L/epic items). "
                            "Children are filed as fm:proposed; the parent becomes fm:planned.",
     _schema({"repo": REPO, "number": NUMBER, "children": {"type": "array", "items": {"type": "object"}}},
             ["number", "children"])),
    ("foreman_recipe_list", "Recipes for repeatable work (quest, creature, zone, ui-screen, nightly build...): "
                            "names, descriptions and parameters. Check this before breaking work down by hand.",
     _schema({"repo": REPO})),
    ("foreman_recipe_new", "File a recipe as proposed task(s) without spending tokens on planning. Show the "
                           "user the result; foreman_approve only after they say yes.",
     _schema({"repo": REPO, "name": {"type": "string"},
              "params": {"type": "object", "description": "recipe parameters, plus optional milestone/priority"}},
             ["name"])),
    ("foreman_tree", "Show an issue and all of its descendants with sizes and states.",
     _schema({"repo": REPO, "number": NUMBER}, ["number"])),
    ("foreman_approve", "Release every proposed S/M task under an issue to fm:ready; the answer lists what each "
                        "released card lets a worker run. Only call this when the user has explicitly approved the "
                        "plan. Cards edited since their approval are listed with their changes and left alone: show "
                        "the user those changes, and pass reapprove_edited only after they say yes to them.",
     _schema({"repo": REPO, "number": NUMBER,
              "reapprove_edited": {"type": "boolean", "description": "also approve again the cards edited since their "
                                                                     "approval; only after the user saw each change"}},
             ["number"])),
    ("foreman_verdict", "Record a review verdict. Inside a Workcard review run it writes verdict.json; outside, it "
                        "records the review of the task's exact verified commit (as work review). Give each defect "
                        "separately so the correction carries every one whole.",
     _schema({"repo": REPO, "number": NUMBER, "role": {"type": "string"},
              "verdict": {"type": "string", "enum": ["pass", "pass-with-followup", "defect"],
                          "description": "pass-with-followup: a person's override (passes with a finding left open, "
                                         "carried by the followup card); outside a run only, with no defects"},
              "followup": {"type": "string", "description": "pass-with-followup: the issue that carries the open "
                                                            "finding, e.g. 812 or owner/repo#812"},
              "note": {"type": "string"},
              "followup_notes": {"type": "array", "items": {"type": "string"},
                                 "description": "pass only: follow-ups that do not stop the card, each \"file:line: what "
                                                "and the corrected text\"; Workcard collects them on a Follow-ups card"},
              "defects": {"type": "array", "items": {"type": "object", "properties": {
                  "what": {"type": "string"}, "where": {"type": "string"}, "evidence": {"type": "string"}}}}},
             ["verdict", "note"])),
    ("foreman_cancel", "Cancel a task (work cancel). When open cards depend on it, deps must be 'drop' (remove it from "
                       "their depends_on and re-approve them) or 'keep' (they wait until edited); without it nothing "
                       "is cancelled and the dependents are listed. Only call this when the user asked to cancel.",
     _schema({"repo": REPO, "number": NUMBER, "reason": {"type": "string"},
              "deps": {"type": "string", "enum": ["drop", "keep"]}}, ["number"])),
    ("foreman_land", "Mark a card merged because a reviewed pull request landed its work on the base branch "
                     "(work land): checks the PR is merged into the base, comments and closes the issue. Only call this "
                     "when the user asked.",
     _schema({"repo": REPO, "number": NUMBER, "pr": {"type": "string", "description": "PR number or URL"},
              "note": {"type": "string"},
              "force_unrelated": {"type": "boolean", "description": "only when the user confirmed that a PR which "
                                                                  "does not name the card landed its work"}},
             ["number", "pr"])),
    ("foreman_why", "Why a card is not running or not moving, from every machine's point of view.",
     _schema({"repo": REPO, "number": NUMBER}, ["number"])),
    ("foreman_events", "Recent board state changes (verified, accepted, merged, blocked...), oldest first.",
     _schema({"repo": REPO, "state": {"type": "string"}, "since": {"type": "string",
                                                                    "description": "ISO time or date; default today"}})),
    ("foreman_budget", "[inside a run] Budget used so far.", _schema({})),
    ("foreman_checkpoint", "[inside a run] Record progress so any agent can resume.",
     _schema({"text": {"type": "string"}}, ["text"])),
    ("foreman_note", "[inside a run] Record out-of-scope findings for the issue instead of acting on them.",
     _schema({"text": {"type": "string"}}, ["text"])),
    ("foreman_done", "[inside a run] Declare the task finished; the worker verifies acceptance.",
     _schema({"summary": {"type": "string"}}, ["summary"])),
    ("foreman_ask", "[inside a run] End the run on a question only a person can answer (a business rule, an ambiguous "
                    "requirement) instead of guessing. Nothing you wrote is verified and the card waits for the answer; "
                    "end your session after calling it.",
     _schema({"question": {"type": "string"}, "context": {"type": "string"},
              "options": {"type": "array", "items": {"type": "string"}}}, ["question"])),
]


class ToolError(Exception):
    pass


def _ctx():
    from . import config
    from .control import ControlRepo
    from .queue import make_queue
    cfg = config.load()
    return cfg, make_queue(cfg), ControlRepo(cfg)


def _warnings_text(card, extra: list[str] | None = None) -> str:
    """Card-writing traps (taskspec.lint, plus `extra`) as a tail for a validate or create result: fix them or say why."""
    from .taskspec import lint
    found = lint(card) + list(extra or [])
    return ("\n\nWarnings (fix them before approval, or tell the user why each is intended):\n"
            + "\n".join(f"- {w}" for w in found)) if found else ""


def _repo(cfg, args: dict) -> str:
    if args.get("repo"):
        return args["repo"]
    names = [r.name for r in cfg.repos]
    if len(names) == 1:
        return names[0]
    from .util import run
    url = run(["git", "remote", "get-url", "origin"], check=False).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
    if m and (not names or m.group(1) in names):
        return m.group(1)
    raise ToolError(f"specify repo; configured repos: {names or 'none'}")


def call(name: str, args: dict) -> str:
    from . import planner, runtools
    from .taskspec import (CardError, TaskCard, filing_errors, filing_warnings, overlap_warnings, render_body,
                           split_joined)

    if name in ("foreman_budget", "foreman_checkpoint", "foreman_note", "foreman_done", "foreman_ask"):
        fn = {"foreman_budget": lambda: runtools.budget(),
              "foreman_ask": lambda: runtools.ask(args["question"], args.get("context") or "", args.get("options") or []),
              "foreman_checkpoint": lambda: runtools.checkpoint(args["text"]),
              "foreman_note": lambda: runtools.note(args["text"]),
              "foreman_done": lambda: runtools.done(args["summary"])}[name]
        try:
            return fn()
        except runtools.NotInRun as e:
            raise ToolError(str(e))

    if name == "foreman_verdict":
        run_dir, marker = runtools.run_context()
        if marker:                                     # an agent in a run: never a person's review (2026-11-09, #57)
            if run_dir is None:
                raise ToolError(f"this is a Workcard run ({marker} is set) but no live run folder was found, so no "
                                f"verdict was recorded; write the verdict file your brief names "
                                f"({runtools.person_hint(marker)})")
            mine = (runtools.Ledger(run_dir).meta or {}).get("key") or ""
            if args.get("number"):
                asked = f"{args.get('repo') or mine.rpartition('#')[0]}#{args['number']}"
                if asked != mine:
                    raise ToolError(f"inside the run for {mine or 'another card'} ({marker}): a verdict applies to "
                                    f"that card only, not {asked} ({runtools.person_hint(marker)})")
            try:
                return runtools.verdict(args["verdict"], args["note"], defects=args.get("defects"),
                                        followup=args.get("followup"), run_dir=run_dir,
                                        followup_notes=args.get("followup_notes"))
            except runtools.NotInRun as e:
                raise ToolError(f"{e} ({runtools.person_hint(marker)})")

    # 2026-12-13: only foreman_verdict looked where it ran. An agent in a run whose vendor gives it every tool of this
    # server (Codex, a generic CLI) could file a card and approve it. Inside a run only the run's own tools work.
    refused = runtools.person_refusal(f"the tool {name}", name in runtools.IN_RUN_TOOLS, instead=runtools.IN_RUN_TOOLS)
    if refused:
        raise ToolError(refused)

    if name == "foreman_verdict" and not args.get("number"):
        try:
            return runtools.verdict(args["verdict"], args["note"], defects=args.get("defects"),
                                    followup=args.get("followup"), followup_notes=args.get("followup_notes"))
        except runtools.NotInRun as e:
            raise ToolError(f"{e}; outside a review run, pass number (and role) to record it on the task")

    if name == "foreman_validate_card":
        try:
            card = TaskCard.model_validate(split_joined(args["card"]))     # "a,b" paths/caps: separate entries
        except Exception as e:
            raise ToolError(f"invalid card: {e}")
        try:
            from . import config
            settings = config.load()
        except Exception:
            settings = None                              # no settings on this machine: only the card is checked
        try:
            where = _repo(settings, args) if settings is not None else args.get("repo")
        except ToolError:
            where = None                                 # no repo to look in: the scope is not checked against files
        refused = filing_errors(card, settings, where)
        if refused:
            raise ToolError("invalid card: " + "; ".join(refused))
        return card.to_yaml() + _warnings_text(card, filing_warnings(card, settings, where))

    cfg, queue, control = _ctx()
    from .control import READ_ONLY_TOOLS
    control.reads_only = name in READ_ONLY_TOOLS     # a read never waits for or resets the worker's clone (#71)
    if name == "foreman_status":
        if hasattr(queue, "fresh_s"):
            queue.fresh_s = 90                           # this machine's worker listing, when it is that recent
        from .board import status_lines
        return "\n".join(status_lines(cfg, queue, control, args.get("repo"), args.get("include_closed", False)))

    if name == "foreman_plan_context" and args.get("source") and not args.get("repo"):
        args = {**args, "repo": str(args["source"]).rpartition("#")[0]}      # a plain issue names its own repo
    repo = _repo(cfg, args)
    try:
        if name == "foreman_task_result":
            if not re.fullmatch(r"[\w-]+/[\w.-]+", repo) or repo.endswith(("/.", "/..")):
                raise ToolError("expected repo in owner/name format")
            number = args["number"]
            if type(number) is not int or number < 1:
                raise ToolError("expected a positive issue number")
            issue = queue.get(repo, number)
            control.refresh()
            return json.dumps(_task_result(control, issue, cfg.reviewers), indent=2)
        if name == "foreman_create_task":
            card = TaskCard.model_validate(split_joined(args["card"]))
            refused = filing_errors(card, cfg, repo)
            if refused:
                raise ToolError("refused: " + "; ".join(refused))
            n = queue.create(repo, args["title"], render_body(card, args.get("notes", "")), ["fm:proposed"])
            hint = (f" Show it to the user; after they approve: foreman_approve(number={n})." if card.claimable
                    else f" Next: foreman_plan_context(number={n}) and break it down.")
            try:
                wide = overlap_warnings(card, queue.list(repo), cfg, skip=(f"{repo}#{n}",))
            except Exception:
                wide = []
            return f"created {repo}#{n} [{card.size}] fm:proposed.{hint}" + _warnings_text(card, filing_warnings(card, cfg, repo) + wide)
        if name == "foreman_plan_context":
            from . import recipes
            number = args.get("number")
            source = args.get("source")
            if not source and number is not None:
                from .taskspec import extract_yaml    # a plain issue named by its number is planned from, not rewritten
                if extract_yaml(queue.get(repo, number).body) is None:
                    source = f"{repo}#{number}"
            if source:
                from . import sources
                from .approval import signer
                try:
                    repo, number = sources.adopt(cfg, queue, control, source, args.get("into"), bool(args.get("again")),
                                                 by=signer(cfg))
                except sources.SourceError as e:
                    raise ToolError(str(e))
            elif number is None:
                raise ToolError("give `number` (a card) or `source` (a plain issue, owner/repo#n)")
            ctx = planner.plan_context(queue, control, repo, number, cfg, Path.cwd())
            if source:
                ctx["planned_from"] = (f"{source} was left as it is. {ctx['key']} is the new epic filed from it, with the "
                                       f"issue's text in `notes`: submit the plan with repo={repo!r}, number={number}.")
            ctx["recipes"] = [r.summary() for r in recipes.find(cfg, repo).values()]
            ctx["recipe_hint"] = ("If a child matches a recipe, leave it out of the breakdown and file it "
                                  "afterwards with foreman_recipe_new (cheaper and consistent).")
            return json.dumps(ctx, indent=2)
        if name == "foreman_recipe_list":
            from . import recipes
            return json.dumps([r.summary() for r in recipes.find(cfg, repo).values()], indent=2)
        if name == "foreman_recipe_new":
            from . import recipes
            try:
                n, nodes = recipes.file(cfg, queue, control, repo, recipes.find(cfg, repo), args["name"],
                                        dict(args.get("params") or {}))
            except recipes.RecipeError as e:
                raise ToolError(str(e))
            lines = [f"filed {repo}#{n} (proposed)"] + planner.render_nodes(nodes)
            return "\n".join(lines) + f"\n\nShow the user; after they approve: foreman_approve(number={n})."
        if name == "foreman_submit_plan":
            nodes = planner.file_plan(queue, repo, args["number"], args["children"], cfg, control=control)
            pending = [n.number for n in planner._walk(nodes) if n.needs_plan]
            msg = "\n".join(planner.render_nodes(nodes))
            if pending:
                msg += f"\n\nStill too big, break these down next: {', '.join('#' + str(p) for p in pending)}"
            if any(n.warnings for n in planner._walk(nodes)):
                msg += ("\n\nThe ⚠ lines are card-writing traps (taskspec.lint): fix them in the plan before asking for "
                        "approval, or tell the user why each one is intended.")
            return msg + f"\n\nShow the user this plan. When they approve: foreman_approve(number={args['number']})."
        if name == "foreman_verdict":
            from . import mandate, state
            from .approval import approver
            control.refresh()
            key = f"{repo}#{args['number']}"
            sha = (control.task(key).get("verified") or {}).get("sha")
            if not sha:
                raise ToolError(f"{key} has no verified commit to review")
            lines = [f"- {d.get('what', '')}" + (f" (where: {d['where']})" if d.get("where") else "")
                     + (f" (evidence: {d['evidence']})" if d.get("evidence") else "") for d in args.get("defects") or []]
            note = "\n".join([args["note"].strip(), *lines]).strip()
            role = args.get("role") or "review"
            followup, err = state.check_verdict(args["verdict"], args.get("followup"))
            err = err or mandate.check_followup(queue, key, followup)
            if not err and followup and args.get("defects"):
                err = "a pass-with-followup lists no defects: give the findings to the follow-up card, or record a defect"
            if err:
                raise ToolError(f"refused: {err}")
            ok, msg = control.add_review(key, sha, f"mcp:{approver(cfg)}", role, args["verdict"], note,
                                         **({"followup": followup} if followup else {}),
                                         followup_notes=args.get("followup_notes"))
            if not ok:
                raise ToolError(msg)
            new, why = mandate.settle(queue, control, cfg, key, sha)
            if new and why:
                return msg + f"\ncorrection {new}: {why}"
            return msg + (f"\ncorrection {new} filed" if new else (f"\n{why}" if why != "no defect on this commit" else ""))
        if name == "foreman_why":
            from .why import explain
            return "\n".join(explain(cfg, queue, control, f"{repo}#{args['number']}"))
        if name == "foreman_events":
            from . import events
            control.refresh()
            found = [e for e in events.read(control.root, {}, args.get("since") or "")
                     if events.matches(e, [args["state"]] if args.get("state") else None, args.get("repo"))]
            return "\n".join(events.render(e) for e in found[-200:]) or "no events"
        if name == "foreman_tree":
            return "\n".join(planner.tree_lines(queue, repo, args["number"]))
        if name in ("foreman_cancel", "foreman_land"):
            from . import actions
            from .approval import signer
            key = f"{repo}#{args['number']}"
            if name == "foreman_cancel":
                ok, msg = actions.cancel(cfg, queue, control, key, args.get("reason") or "", deps=args.get("deps"))
            else:
                ok, msg = actions.land(cfg, queue, control, key, str(args["pr"]), args.get("note") or "",
                                       by=f"mcp:{signer(cfg)}", force_unrelated=args.get("force_unrelated") is True)
            if not ok:
                raise ToolError(msg)
            return msg
        if name == "foreman_approve":
            from . import people
            from .approval import signer
            refused = people.tree_refusal(cfg, control, queue, repo, args["number"])   # None with no people configured
            if refused:
                raise ToolError(refused)
            by = f"mcp:{signer(cfg)}"
            left: list = []
            pinned: list = []
            released, unplanned = planner.approve(queue, repo, args["number"], control, by, skipped=left,
                                                  person=True, cfg=cfg, pinned=pinned)
            shown: list[str] = []
            waiting: list[int] = []

            def confirm(edited: list) -> list:         # 2026-12-13: edited cards were approved again unseen
                for issue, card, before in edited:
                    shown.append(f"#{issue.number} {issue.title[:70]} (fm:{issue.state}) was edited since it was approved:")
                    shown.extend(f"    {line}" for line in planner.text_change(before[1] if before else None, issue.body or ""))
                    shown.append("  it now runs:")
                    shown.extend(f"      {line}" for line in planner.what_runs(card, cfg))
                if args.get("reapprove_edited") is True:
                    return [i for i, _, _ in edited]
                waiting.extend(i.number for i, _, _ in edited)
                return []
            repinned = planner.repin_edited(queue, repo, args["number"], control, by, confirm=confirm)
            msg = f"released to fm:ready: {', '.join('#' + str(x) for x in released) or 'nothing'}"
            for issue, card in pinned:
                msg += f"\n  #{issue.number} [{card.size}] {issue.title[:70]}"
                msg += "".join(f"\n      {line}" for line in planner.what_runs(card, cfg))
            if shown:
                msg += "\n" + "\n".join(shown)
            if waiting:
                msg += (f"\nNOT approved again: {', '.join('#' + str(x) for x in waiting)} (edited since approval, so "
                        "nothing runs the new text). Show the user the changes above; when they say yes, call "
                        "foreman_approve again with reapprove_edited: true.")
            if repinned:
                msg += f"\nre-approved after an edit: {', '.join('#' + str(x) for x in repinned)}"
            msg += "".join(f"\n  #{num}: {why}" for num, why in left if num not in repinned
                           and (not released or not why.startswith("already fm:")))
            broken = [num for num, why in left if why.startswith(planner.INVALID)]
            if broken:                               # issue 111: say it last, where it is read
                msg += (f"\n{len(broken)} card(s) were NOT released because their text does not parse: "
                        f"{', '.join('#' + str(x) for x in broken)}. Fix the line named above in each, then approve again.")
            return msg + (f"\nstill need a plan: {', '.join('#' + str(x) for x in unplanned)}" if unplanned else "")
    except CardError as e:
        raise ToolError(str(e))
    raise ToolError(f"unknown tool {name}")


def _task_result(control, issue, reviewers: list[str]) -> dict:
    task, claim, result, evidence = control.task_run(issue.key)
    state = task["state"]
    if state is None and issue.state in ("proposed", "planned", "ready"):
        state = issue.state
    sha = (task.get("verified") or {}).get("sha") if state in ("verified", "accepted", "merged") else None
    next_action = {
        "proposed": "Owner: review and approve the task card.",
        "planned": "Owner: review and approve the plan.",
        "ready": "Worker: claim the approved task.",
        "claimed": "Worker: finish the run and submit its checks.",
        "blocked": f"Owner: resolve the blocker, then use work retry {issue.key}.",
        "accepted": "Owner: decide separately whether to merge the accepted revision.",
    }.get(state)
    if state == "claimed" and claim and claim["expired"]:
        next_action = "Worker: requeue the expired claim."
    if state == "verified" and sha:
        next_action = (f"Reviewer: inspect the evidence, then use work accept {issue.key} --sha {sha} "
                       "or return a concrete correction.")
    elif state == "verified" or (state is None and issue.state == "verified"):
        next_action = "Owner: reconcile the task with its control record before review."
    stages = result.get("stages", evidence.get("stages", []))
    binary_violations = result.get("binary_violations", [])
    metric_checks = result.get("metric_checks", [])
    blocker = (task.get("blocked_reason") or evidence.get("invalid_reason") or result.get("push_error")
               or next((s.get("report_error") or s.get("tail") or s["cmd"]
                        for s in stages if s["status"] == "failed"), None))
    if state == "blocked" and not blocker:
        if binary_violations:
            blocker = "Forbidden file changes: " + ", ".join(binary_violations)
        else:
            failed_metrics = [f"{m['metric']} = {m['value']} (required {m['rule']})"
                              for m in metric_checks if not m["ok"]]
            if failed_metrics:
                blocker = "Failed quality gates: " + ", ".join(failed_metrics)
    return {
        "task": issue.key, "state": state, "queue_state": issue.state, "worker": task.get("worker"),
        "generation": task["generation"], "run_id": task.get("run_id"), "claim": claim,
        "base_sha": task.get("base"), "tested_sha": evidence.get("tested_sha") or result.get("tested_sha"),
        "verified_sha": sha, "accepted": task.get("accepted"), "reviewers": reviewers,
        "pr": task.get("pr"), "evidence_valid": evidence.get("valid"), "stages": stages,
        "binary_violations": binary_violations, "metric_checks": metric_checks,
        "blocker": blocker if state == "blocked" else None, "next_action": next_action,
    }


def handle(msg: dict) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None                                   # notification
    if method == "initialize":
        want = params.get("protocolVersion")
        result = {"protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "foreman", "version": __version__},
                  "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]}
    elif method == "tools/call":
        try:
            text, err = call(params.get("name", ""), params.get("arguments") or {}), False
        except ToolError as e:
            text, err = str(e), True
        except Exception as e:
            text, err = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}", True
        result = {"content": [{"type": "text", "text": text}], "isError": err}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for stream in (stdin, stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()

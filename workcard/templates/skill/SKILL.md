---
name: foreman
description: Break down any task, of any size, into quantified Workcard task cards (GitHub issues with goal, acceptance checks, scope and budget) that Claude, Codex and job runners on any machine execute in parallel. Use when the user asks to plan, split, scope, estimate or queue work, mentions Workcard (formerly Foreman), fm, task cards, epics or the board, or asks for something too big to do safely in one session.
---

# Workcard

Workcard keeps agent work small, verifiable and parallel. You (the agent in this chat) do the
thinking; the Workcard MCP tools validate and file. If the MCP tools are unavailable, the same
actions exist on the `work` CLI (`work task new`, `work plan --from-file`, `work tree`, `work approve`, `work status --board` for the cards).

## When the user asks for work

- **Small and clear** (one focused change, you can name the check that proves it): just do it,
  unless the user wants it queued. Then file one S/M card with `foreman_create_task` (always filed
  as proposed), show it, and call `foreman_approve` only after the user says yes.
- **Anything bigger, vaguer or parallelisable**: do not start implementing. Break it down first, so the
  user approves the plan before any agent spends a budget on it.

## Recipes first (no tokens spent on planning)

Repeatable game work (a quest, a creature, a UI screen, a zone, a nightly build, a playtest) has
recipes. Call `foreman_recipe_list` before planning by hand. If one fits, file it with
`foreman_recipe_new(name, params)`, show the user the tree, and approve only after they say yes. In
a bigger breakdown, leave recipe-shaped parts out and file them as recipes afterwards.

## Scenes, prefabs and art

Agents must not edit binary or merge-unfriendly files (scenes, prefabs, materials, animation
controllers, textures, models): the team's forbid list blocks them, and a run that changes them is
stopped for review. Put data in ScriptableObject `.asset` files and code instead. A card that truly
needs one names it in `allow_binary`, and usually in `exclusive` so nothing else touches it. The user
can hold files with `work lock <path>` while they work in the editor; locked paths are never claimed.

## Breaking down a task (any size)

1. Get or create the parent:
   - an existing issue: `foreman_plan_context(number)`
   - new work: `foreman_create_task(title, card={goal, size: "epic" or "L", ...}, notes)`, then
     `foreman_plan_context` on the new number
2. Read only as much of the repo as you need to split well (structure, existing tests, conventions).
3. Write the breakdown following `rules` and `schema` from the context. Key rules:
   - Leaves are S or M, each with a runnable acceptance command.
   - Children of L/epic are strictly smaller. Nest `children` under L items when you can see that far;
     otherwise leave them for a later pass.
   - Disjoint `scope.paths` per child, so they run in parallel. `depends_on_local` only when order matters.
   - Validators and test harnesses come first; later tasks use them as acceptance.
   - Human work (art, layout, sign-off) is `requires.agent: human`. Renders, bakes and playtests are
     `type: job` with a runner and `requires.caps`.
   - Use the calibrated budgets. Include only what the parent goal needs.
4. `foreman_submit_plan(number, children)`. On validation errors, fix them and resubmit; nothing is filed
   until the whole tree is valid.
5. For every item reported as "still too big", repeat from step 1 with that number, until no
   items need planning.
6. Show the user the tree (`foreman_tree`), with a one-line rationale and the total budget. Ask them to
   approve, trim or change it. **Only call `foreman_approve` after the user explicitly says yes.**

## Card shape

```yaml
type: agent            # agent | job
goal: "One sentence outcome a reviewer can verify"
acceptance: ["pytest tests/test_x.py"]
scope: { paths: ["src/x/**"], forbid: [] }
budget: { minutes: 20, tool_calls: 40, tokens: 200k, files: 4 }
size: S                # S | M | L | epic
requires: { agent: any, caps: [] }
depends_on: []
parallel_safe: true
job: { runner: unity, args: { mode: tests, platform: PlayMode } }   # jobs only
```

## Inside a Workcard run

When the environment variable `WORKCARD_RUN_DIR` is set (`WORKCARD_CARD` names the card), or a cloud session
finds `.foreman-task.md` at the root of the repository, you are executing one card. A `.workcard/` or `.foreman/`
folder alone does not mean that: a repository keeps its recipes there. Inside a run:
- stay in scope and on budget (`foreman_budget` or `work budget`; check every ~15 actions)
- record extra findings with `foreman_note` instead of acting on them
- run the acceptance commands, then `foreman_done(summary)`. If unfinished, `foreman_checkpoint` first
- if the goal depends on a decision that is not yours (a business rule, an ambiguous requirement), do not guess:
  `foreman_ask(question, context, options)` or `work ask`, then end the session. Nothing you wrote is verified and
  the card waits for a person's answer, so ask before you build on the open decision
- do not push or open PRs; the worker does that

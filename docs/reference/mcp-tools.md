# MCP tools

The tools an agent app can call once Workcard is integrated. `work mcp` runs a Model Context Protocol server over
stdio; `work setup` and `work integrate` register it with Claude Code and Codex under the name `foreman` (see
[Use Workcard from Claude Code and Codex](../how-to/use-from-claude-code-and-codex.md)). The tables are generated
from `workcard/mcp_server.py`.

Each tool does what the `work` command of the same name does, with the same rules. Three points are worth knowing:

- `foreman_create_task` always files a card as proposed. Nothing runs until `foreman_approve` is called, and
  the instructions Workcard ships tell the agent to call it only after you say yes.
- `foreman_status` returns the full listing that `work status --full` prints.
- `foreman_task_result` reads the control repo. It returns the current generation's worker, the tested commit,
  each check's outcome and the next action, and it shows the queue label separately when the label lags behind
  the control repo. A failed check includes its output, and the failing test names where a report supplied them.

Where a tool takes `repo`, it may be left out when one code repo is configured.

<!-- BEGIN GENERATED: MCP tools. Edit tools/gen_docs.py, not this region. -->

| Tool | What it does |
|---|---|
| [`foreman_status`](#foreman_status) | Workers, leases, today's token spend and the task board. |
| [`foreman_task_result`](#foreman_task_result) | Show the current task state, worker, exact revision, checks and next action. |
| [`foreman_validate_card`](#foreman_validate_card) | Validate a task card without filing it. |
| [`foreman_create_task`](#foreman_create_task) | File one task card as a GitHub issue, always as fm:proposed: nothing runs until the user approves it with foreman_approve. |
| [`foreman_plan_context`](#foreman_plan_context) | Everything needed to break down one issue: its card, notes, rules, the JSON shape for children, allowed child sizes and calibrated budgets. |
| [`foreman_submit_plan`](#foreman_submit_plan) | Validate and file a breakdown (children may nest under L/epic items). |
| [`foreman_recipe_list`](#foreman_recipe_list) | Recipes for repeatable work (quest, creature, zone, ui-screen, nightly build...): names, descriptions and parameters. |
| [`foreman_recipe_new`](#foreman_recipe_new) | File a recipe as proposed task(s) without spending tokens on planning. |
| [`foreman_tree`](#foreman_tree) | Show an issue and all of its descendants with sizes and states. |
| [`foreman_approve`](#foreman_approve) | Release every proposed S/M task under an issue to fm:ready; the answer lists what each released card lets a worker run. |
| [`foreman_verdict`](#foreman_verdict) | Record a review verdict. |
| [`foreman_cancel`](#foreman_cancel) | Cancel a task (work cancel). |
| [`foreman_land`](#foreman_land) | Mark a card merged because a reviewed pull request landed its work on the base branch (work land): checks the PR is merged into the base, comments and closes the issue. |
| [`foreman_why`](#foreman_why) | Why a card is not running or not moving, from every machine's point of view. |
| [`foreman_events`](#foreman_events) | Recent board state changes (verified, accepted, merged, blocked...), oldest first. |
| [`foreman_budget`](#foreman_budget) | [inside a run] Budget used so far. |
| [`foreman_checkpoint`](#foreman_checkpoint) | [inside a run] Record progress so any agent can resume. |
| [`foreman_note`](#foreman_note) | [inside a run] Record out-of-scope findings for the issue instead of acting on them. |
| [`foreman_done`](#foreman_done) | [inside a run] Declare the task finished; the worker verifies acceptance. |
| [`foreman_ask`](#foreman_ask) | [inside a run] End the run on a question only a person can answer (a business rule, an ambiguous requirement) instead of guessing. |

### `foreman_status`

Workers, leases, today's token spend and the task board.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `include_closed` | boolean |  |  |

### `foreman_task_result`

Show the current task state, worker, exact revision, checks and next action.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |

### `foreman_validate_card`

Validate a task card without filing it. Returns errors (including team.toml [cards] refusals) or the normalised card with any card-writing warnings.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `card` | object | yes |  |

### `foreman_create_task`

File one task card as a GitHub issue, always as fm:proposed: nothing runs until the user approves it with foreman_approve. Use size epic for a big piece of work you will break down next.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `title` | string | yes |  |
| `card` | object | yes |  |
| `notes` | string |  |  |

### `foreman_plan_context`

Everything needed to break down one issue: its card, notes, rules, the JSON shape for children, allowed child sizes and calibrated budgets. For a plain issue that is not a card, pass `source` (owner/repo#n) in place of `number`: the issue is left as its author wrote it, a new epic is filed from it (in `into`, default the issue's repo) with the issue's text in its notes, and the result's `key` is that epic: submit the plan for it.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer |  | issue number |
| `source` | string |  | a plain issue, owner/repo#n |
| `into` | string |  | owner/name of the repo the epic is filed in |
| `again` | boolean |  | file a new epic although the source was planned before |

### `foreman_submit_plan`

Validate and file a breakdown (children may nest under L/epic items). Children are filed as fm:proposed; the parent becomes fm:planned.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |
| `children` | list of objects | yes |  |

### `foreman_recipe_list`

Recipes for repeatable work (quest, creature, zone, ui-screen, nightly build...): names, descriptions and parameters. Check this before breaking work down by hand.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |

### `foreman_recipe_new`

File a recipe as proposed task(s) without spending tokens on planning. Show the user the result; foreman_approve only after they say yes.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `name` | string | yes |  |
| `params` | object |  | recipe parameters, plus optional milestone/priority |

### `foreman_tree`

Show an issue and all of its descendants with sizes and states.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |

### `foreman_approve`

Release every proposed S/M task under an issue to fm:ready; the answer lists what each released card lets a worker run. Only call this when the user has explicitly approved the plan. Cards edited since their approval are listed with their changes and left alone: show the user those changes, and pass reapprove_edited only after they say yes to them.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |
| `reapprove_edited` | boolean |  | also approve again the cards edited since their approval; only after the user saw each change |

### `foreman_verdict`

Record a review verdict. Inside a Workcard review run it writes verdict.json; outside, it records the review of the task's exact verified commit (as work review). Give each defect separately so the correction carries every one whole.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer |  | issue number |
| `role` | string |  |  |
| `verdict` | string | yes | pass-with-followup: a person's override (passes with a finding left open, carried by the followup card); outside a run only, with no defects One of: `pass`, `pass-with-followup`, `defect`. |
| `followup` | string |  | pass-with-followup: the issue that carries the open finding, e.g. 812 or owner/repo#812 |
| `note` | string | yes |  |
| `followup_notes` | list of strings |  | pass only: follow-ups that do not stop the card, each "file:line: what and the corrected text"; Workcard collects them on a Follow-ups card |
| `defects` | list of objects |  |  |

### `foreman_cancel`

Cancel a task (work cancel). When open cards depend on it, deps must be 'drop' (remove it from their depends_on and re-approve them) or 'keep' (they wait until edited); without it nothing is cancelled and the dependents are listed. Only call this when the user asked to cancel.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |
| `reason` | string |  |  |
| `deps` | string |  | One of: `drop`, `keep`. |

### `foreman_land`

Mark a card merged because a reviewed pull request landed its work on the base branch (work land): checks the PR is merged into the base, comments and closes the issue. Only call this when the user asked.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |
| `pr` | string | yes | PR number or URL |
| `note` | string |  |  |
| `force_unrelated` | boolean |  | only when the user confirmed that a PR which does not name the card landed its work |

### `foreman_why`

Why a card is not running or not moving, from every machine's point of view.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `number` | integer | yes | issue number |

### `foreman_events`

Recent board state changes (verified, accepted, merged, blocked...), oldest first.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `repo` | string |  | owner/name. Optional when only one repo is configured or the current folder is a clone of it. |
| `state` | string |  |  |
| `since` | string |  | ISO time or date; default today |

### `foreman_budget`

[inside a run] Budget used so far.

No parameters.

### `foreman_checkpoint`

[inside a run] Record progress so any agent can resume.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `text` | string | yes |  |

### `foreman_note`

[inside a run] Record out-of-scope findings for the issue instead of acting on them.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `text` | string | yes |  |

### `foreman_done`

[inside a run] Declare the task finished; the worker verifies acceptance.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `summary` | string | yes |  |

### `foreman_ask`

[inside a run] End the run on a question only a person can answer (a business rule, an ambiguous requirement) instead of guessing. Nothing you wrote is verified and the card waits for the answer; end your session after calling it.

| Parameter | Type | Required | Notes |
|---|---|---|---|
| `question` | string | yes |  |
| `context` | string |  |  |
| `options` | list of strings |  |  |

<!-- END GENERATED -->

## See also

- [Command reference](cli.md)
- [Use Workcard from Claude Code and Codex](../how-to/use-from-claude-code-and-codex.md)

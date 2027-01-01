# Card reference

Every field of a card, with its type and default. The field tables are generated from the model Workcard
validates cards with (`workcard/taskspec.py`). To write and file a card step by step, see
[Write a card](../how-to/write-a-card.md).

## Where a card lives

A card is the body of a GitHub issue. Workcard reads the first fenced `yaml` block after the marker
`<!-- fm:task -->`, or the first `yaml` block in the body when there is no marker. Text after the block is free
notes for the agent and the reviewer.

````markdown
<!-- fm:task -->
```yaml
type: agent
goal: "The quest log shows the active objective of each quest"
acceptance:
  - "pytest tests/quests/test_quest_log.py"
done_when: "The objective text matches the quest data for every quest in the fixture"
scope:
  paths: ["src/quests/log/**", "tests/quests/test_quest_log.py"]
  forbid: ["src/quests/data/**"]
budget: { minutes: 20, tool_calls: 40, tokens: 200k, files: 4 }
size: S
requires: { agent: any, caps: [] }
depends_on: [41]
priority: P1
milestone: "Vertical slice"
```

Anything below the block is free text for the agent and the reviewer: context, links, constraints.
````

`work task lint --file card.md` checks a card before it is filed. For the card above it prints:

```text
OK: agent size S
  warning: no `team`: the card lands on the director's desk unless a lane label or its paths place it
```

## Rules the model enforces

- `goal` is required and at least 8 characters long.
- An agent card of size S or M needs at least one check.
- A check needs one of `cmd`, `target` or `os`, and must be an exact command: a placeholder such as `<sha>` is
  refused.
- A `type: job` card needs a `job` table. The built-in runners refuse arguments they do not know.
- `base` must be a full 40-character commit SHA. A branch name is refused.
- Card numbers may be written `123` or `"#123"`.
- A metric threshold must look like `"<= 16.6"`.

The team can add filing rules of its own with `[cards]` in `team.toml`: see the
[configuration reference](configuration.md).

<!-- BEGIN GENERATED: card fields. Edit tools/gen_docs.py, not this region. -->

## Card fields

| Field | Type | Default | What it does |
|---|---|---|---|
| `type` | `agent` \| `job` | `"agent"` | `agent`: an agent works on it. `job`: a runner executes `job` and no agent is involved. |
| `goal` | string | required | One sentence stating the outcome, at least 8 characters. |
| `acceptance` | list of checks |  | The checks. An S or M agent card needs at least one. Each entry is a command string or a table (see [Checks](#checks)). |
| `done_when` | string | `"All acceptance commands pass; changes committed for review"` | What the reviewer judges the result against, beyond the checks. |
| `scope` | table | see below | The files the card may and may not change (see [Scope](#scope)). |
| `budget` | table | see below | The run's limits (see [Budget](#budget)). `work task new` fills in the defaults for the size. |
| `size` | `S` \| `M` \| `L` \| `epic` | `"S"` | Only `S` and `M` cards run. `L` and `epic` cards are split first. |
| `requires` | table | see below | What the machine and vendor must offer (see [Requires](#requires)). |
| `depends_on` | list of card numbers |  | Cards that must be accepted, merged or done before this one starts. |
| `parallel_safe` | boolean | `true` | `false`: no other agent card of the repo runs while this one does. |
| `parent` | card number |  | The card this one was split from. Set by the planner. |
| `job` | table |  | Required for `type: job`: the runner and its arguments (see [Job](#job)). |
| `priority` | `P0` \| `P1` \| `P2` \| `P3` |  | `P0` is most urgent. Left out: the parent's priority, else `P2`. |
| `milestone` | string |  | The milestone name. Left out: the parent's milestone. |
| `hotfix` | boolean | `false` | `true`: the card may start during its milestone's freeze, and while the base branch is held red. |
| `exclusive` | list of strings |  | Paths or globs reserved for this card from claim until it is merged. |
| `allow_binary` | list of strings |  | Globs excepted from the team's protected-file list (`[defaults] forbid`). |
| `metrics` | table |  | Quality gates: a metric name and a threshold such as `"<= 16.6"`. Operators: `<=` `>=` `<` `>` `==`. |
| `reserves` | table |  | Amounts taken from shared budgets (`[budgets.<name>]`) while the card is active. |
| `series` | string |  | The name its metrics are kept under as a trend. Left out: the card's key. |
| `repo` | string |  | The code repo (`owner/name`) the work happens in. Left out: the repo the issue is in. A child a plan files gets its parent's. |
| `base` | string |  | Start from this exact commit: a full 40-character SHA. |
| `base_from` | card number |  | Start from that card's accepted commit. Implies a dependency on it. |
| `corrects` | card number |  | This card corrects that accepted card: it starts from its accepted commit and takes over its holds. |
| `after` | list of card numbers |  | Released once each of these cards has a verified commit, without waiting for acceptance. |
| `build_on` | card number |  | Like `after` for one card, and the work starts from that card's verified commit. |
| `integrates` | list of card numbers |  | This card is an integrator: it merges the verified commits of these cards. |
| `fixes` | card number |  | This card corrects that card's verified, not yet accepted, commit and builds on it. |
| `groups` | list of strings |  | Coordination groups: one active card per group at a time, unless the group is shared. |
| `publish` | `none` \| `push` \| `draft_pr` \| `pr` |  | What happens to a verified commit. Left out: `[defaults] publish`, else `draft_pr`. |
| `baseline` | boolean | `false` | `true`: record this run's failing tests as the known failures of the base branch. |
| `generate` | list of checks |  | Commands run after the agent exits and before the worker commits. Left out: `[defaults] generate`. |
| `team` | string |  | The studio team. Left out: taken from a `lane:<x>` label, else from the scope. |
| `skills` | list of strings |  | Skills from `.claude/skills/<name>/SKILL.md` to put in the brief. Left out: the team's. |
| `library_cache` | string or boolean |  | Unity Library reuse: a path to opt in, `false` for a cold build. Left out: `[unity] library_cache`. |
| `preflight` | boolean |  | Run the checks on the untouched base before the agent starts. Left out: `[defaults] preflight`. |
| `prove_tests` | boolean |  | After the card verifies, run its tests against the code as it was before, and say whether they fail. Left out: `[defaults] prove_tests`. |
| `narrow_checks` | boolean |  | Run only the tests the change can reach. Left out: `[tests] narrow`. |
| `source` | string |  | The plain issue this card was planned from, as `owner/repo#n`. `work plan --from` sets it. The source is told when the plan is filed and when the work is done or cancelled. |

## Checks

Each entry of `acceptance` and `generate`. A plain string is short for `{cmd: "..."}`. An entry needs one of `cmd`, `target` or `os`.

| Field | Type | Default | What it does |
|---|---|---|---|
| `cmd` | string |  | The command to run, the same on every machine. |
| `target` | string |  | A name the team maps to a command per OS with `[defaults] targets`. |
| `os` | table |  | A command per OS. Keys: `windows`, `linux`, `darwin`, `posix`. |
| `timeout_s` | integer | `900` | Seconds before the check is stopped and counted as failed. |
| `report` | string |  | A JUnit, NUnit 3 or TRX file the command writes. Workcard reads test counts and failing tests from it. |
| `unity` | boolean |  | `true`: the check takes the machine's Unity slot. Left out: decided from the command. |
| `when` | list of strings |  | `generate` steps only: run the step when the card's scope or its changes match these globs. |

A check and a generate step can read which card, branch and commit they run for from their environment: `WORKCARD_CARD`, `WORKCARD_BRANCH`, `WORKCARD_TESTED_SHA` and the others in [The card's context](environment-variables.md#the-cards-context). Not all of them are set in the merge queue.

## Scope

The `scope` table.

| Field | Type | Default | What it does |
|---|---|---|---|
| `paths` | list of strings | `["**"]` | Globs the card may change. Changes outside them are reverted. |
| `forbid` | list of strings |  | Globs the card must not change, even inside `paths`. A run that changes one is blocked. |

## Budget

The `budget` table.

| Field | Type | Default | What it does |
|---|---|---|---|
| `minutes` | number | `30` | Wall-clock minutes for the agent's session. |
| `tool_calls` | integer | `80` | Tool calls the agent may make. |
| `tokens` | integer | `400000` | Tokens. Accepts `200k` and `1.5m`. |
| `files` | integer | `10` | Files the run may change. |

## Requires

The `requires` table.

| Field | Type | Default | What it does |
|---|---|---|---|
| `agent` | string | `"any"` | `any`, a vendor name or family such as `claude` or `codex`, or `human` for work a person does. |
| `agent_strict` | boolean | `false` | `true`: only the named agent, never a `[routing.substitute]` vendor. |
| `caps` | list of strings |  | Capabilities the machine must have, such as `unity-6000`, `blender` or `gpu`. |
| `host` | list of strings |  | Only these machines may claim the card: names or globs. |
| `exclude_vendors` | list of strings |  | Never these vendors. `cloud` means every remote session. |

## Job

The `job` table of a `type: job` card.

| Field | Type | Default | What it does |
|---|---|---|---|
| `runner` | string | required | `shell`, `blender`, `unity`, or a runner a plug-in registers. |
| `args` | table |  | The runner's arguments (see [recipes and runners](recipes-and-runners.md)). |

## Default budgets by size

`work task new` and the planner start from these. `work stats` shows what past runs really used.

| Size | Minutes | Tool calls | Tokens | Files |
|---|---|---|---|---|
| `S` | 20 | 40 | 200,000 | 4 |
| `M` | 60 | 120 | 800,000 | 12 |
| `L` | 180 | 400 | 3,000,000 | 40 |
| `epic` | 600 | 1500 | 10,000,000 | 200 |

A card written without a `budget` gets the model's own defaults from the Budget table above, whatever its size.

<!-- END GENERATED -->

## See also

- [Write a card](../how-to/write-a-card.md)
- [States](states.md): what each dependency field waits for
- [Recipes and runners](recipes-and-runners.md): the arguments of `job.args`
- [Glossary](glossary.md)

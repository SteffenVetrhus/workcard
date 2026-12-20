# Recipes and job runners

After this page you can file any built-in recipe with the right parameters, write a recipe file of
your own, and write a `type: job` card for the `shell`, `blender` and `unity` runners.

A [recipe](glossary.md) files a tree of cards from a template. A [job](glossary.md) is a card that a
runner executes with no agent. To put recipes on a schedule, see
[Milestones, recipes and schedules](../how-to/milestones-recipes-schedules.md).

## Built-in recipes

```bash
work recipe list
```

```text
  creature         A creature - art by a person, then stats, AI behaviour and a spawn-table entry by agents.
                   --name --zone --data_root? --tests_root?   [built-in]
  nightly-build    Build the player for one platform and gate on build size and errors. Usually run from a schedule.
                   --target? --max_build_mb?   [built-in]
  playtest-bot     Run a PlayMode route through a zone and gate on frame time, memory, failed tests and log errors.
                   --zone --frame_budget_ms? --memory_budget_mb?   [built-in]
  quest            A quest end to end - data asset with objectives and rewards, dialogue, and a playtest in its zone.
                   --name --zone --giver? --data_root? --tests_root?   [built-in]
  ui-screen        A UI Toolkit screen - presenter logic with tests, layout and styles, localised strings.
                   --name --data_root? --tests_root?   [built-in]
  zone             A new zone - validators first, a person's blockout, spawn tables, quests to plan, lighting bake and a performance playtest.
                   --name --levels? --frame_budget_ms? --data_root? --tests_root?   [built-in]
```

A `?` marks an optional parameter. The text in brackets is where the recipe comes from.
`work recipe show <name>` prints one recipe's parameters as JSON:

```bash
work recipe show nightly-build
```

```text
{
  "name": "nightly-build",
  "description": "Build the player for one platform and gate on build size and errors. Usually run from a schedule.",
  "source": "built-in",
  "params": {
    "target": {
      "required": false,
      "default": "StandaloneWindows64",
      "help": "Unity BuildTarget"
    },
    "max_build_mb": {
      "required": false,
      "default": "4000",
      "help": "Build size budget in MB"
    }
  }
}
```

The six built-in recipes are starters for a Unity project. Their paths, test filters and build
methods assume the layout below and the Workcard Unity package (`unity/com.foreman.tools`). Copy a
recipe into your code repo and adapt it when your project differs.

In the tables, `Name` and `Zone` stand for the `--name` and `--zone` values in PascalCase
("Ashen Marsh" becomes `AshenMarsh`), and "After" lists the cards of the same recipe that the card
depends on. Every Unity job card requires the `unity` capability.

### `creature`

A creature: art by a person, then stats, AI behaviour and a spawn-table entry by agents.

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `name` | Yes | | Creature name, for example "Bog Lurker" |
| `zone` | Yes | | Zone where it spawns |
| `data_root` | No | `Assets/Game` | Root folder for game data |
| `tests_root` | No | `Assets/Tests` | Root folder for test assemblies |

Parent card: "Creature: {name}", size L.

| # | Title | Size | Type | After | Scope and check |
|---|---|---|---|---|---|
| 0 | {name}: model, rig and animations | M | agent, `requires.agent: human` (a person does it) | | `{data_root}/Art/Creatures/Name/**`, binary files allowed there. EditMode filter `Creatures.Name.PrefabExists` |
| 1 | {name}: stats and loot data | S | agent | | `{data_root}/Data/Creatures/Name/**`, `{tests_root}/EditMode/Creatures/Name*`. EditMode filter `Creatures.Name.Data` |
| 2 | {name}: AI behaviour | M | agent | 1 | `{data_root}/Scripts/AI/Name*`, `{tests_root}/EditMode/AI/Name*`. EditMode filter `AI.Name` |
| 3 | {name}: spawn in {zone} | S | agent | 0, 1 | `{data_root}/Data/Spawns/Zone/**`. EditMode filter `Spawns.Zone` |

### `nightly-build`

Builds the player for one platform and fails on build size or errors. It files one card.

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `target` | No | `StandaloneWindows64` | Unity BuildTarget |
| `max_build_mb` | No | `4000` | Build size limit in MB |

| Title | Size | Type | Job | Metrics | Series |
|---|---|---|---|---|---|
| Nightly build ({target}) {date} | S | job | `unity`, `mode: build`, `method: Foreman.Tools.Editor.Build.Player`, `extra: ["-foremanTarget {target}"]` | `build_size_mb <= {max_build_mb}`, `log_errors <= 0` | `nightly-build-{target_slug}` |

### `playtest-bot`

Runs a PlayMode route through a zone and fails on frame time, memory, failed tests or log errors.
It files one card.

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `zone` | Yes | | Zone to playtest |
| `frame_budget_ms` | No | `16.6` | Limit for the 95th percentile frame time, in ms |
| `memory_budget_mb` | No | `3000` | Limit for peak memory, in MB |

| Title | Size | Type | Job | Metrics | Series |
|---|---|---|---|---|---|
| Playtest {zone} {date} | S | job | `unity`, `mode: tests`, `platform: PlayMode`, `filter: Zones.Zone.Playtest` | `frame_ms_p95 <= {frame_budget_ms}`, `memory_mb_peak <= {memory_budget_mb}`, `tests_failed <= 0`, `log_errors <= 0` | `playtest-{zone_slug}` |

### `quest`

A quest end to end: a data asset with objectives and rewards, dialogue, and a playtest in its zone.

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `name` | Yes | | Quest title, for example "The Drowned Lantern" |
| `zone` | Yes | | Zone the quest lives in, for example "Ashen Marsh" |
| `giver` | No | `TBD` | The character who gives the quest |
| `data_root` | No | `Assets/Game` | Root folder for game data |
| `tests_root` | No | `Assets/Tests` | Root folder for test assemblies |

Parent card: "Quest: {name}", size L, with the note "Quest giver: {giver}."

| # | Title | Size | Type | After | Scope and check |
|---|---|---|---|---|---|
| 0 | {name}: quest data and completion test | S | agent | | `{data_root}/Data/Quests/Name/**`, `{tests_root}/EditMode/Quests/Name*`. EditMode filter `Quests.Name` |
| 1 | {name}: dialogue | S | agent | 0 | `{data_root}/Data/Dialogue/Name/**`, `{tests_root}/EditMode/Dialogue/Name*`. EditMode filter `Dialogue.Name` |
| 2 | {name}: playtest in {zone} | S | job | 0, 1 | `unity`, `mode: tests`, `platform: PlayMode`, `filter: Quests.Name.PlayMode`. Metrics `tests_failed <= 0`, `log_errors <= 0` |

### `ui-screen`

A UI Toolkit screen: presenter logic with tests, layout and styles, localised strings.

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `name` | Yes | | Screen name, for example "Quest Journal" |
| `data_root` | No | `Assets/Game` | Root folder for game data |
| `tests_root` | No | `Assets/Tests` | Root folder for test assemblies |

Parent card: "UI: {name}", size L.

| # | Title | Size | Type | After | Scope and check |
|---|---|---|---|---|---|
| 0 | {name}: presenter and tests | S | agent | | `{data_root}/Scripts/UI/Name/**`, `{tests_root}/EditMode/UI/Name*`. EditMode filter `UI.Name` |
| 1 | {name}: layout and styles | S | agent | 0 | `{data_root}/UI/Name/**`. EditMode filter `UI.Name.Layout` |
| 2 | {name}: localised strings | S | agent | 1 | `{data_root}/Localization/**`. EditMode filter `Localization` |

### `zone`

A new zone: validators first, a person's blockout, spawn tables, quests to plan, a lighting bake and
a performance playtest.

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `name` | Yes | | Zone name, for example "Ashen Marsh" |
| `levels` | No | `1-10` | Level range |
| `frame_budget_ms` | No | `16.6` | Limit for the 95th percentile frame time of the playtest, in ms |
| `data_root` | No | `Assets/Game` | Root folder for game data |
| `tests_root` | No | `Assets/Tests` | Root folder for test assemblies |

Parent card: "Zone: {name}", size epic.

| # | Title | Size | Type | After | Scope and check |
|---|---|---|---|---|---|
| 0 | {name}: validators | S | agent | | `{tests_root}/EditMode/Zones/Name*`, `{data_root}/Scripts/Validation/**`. EditMode filter `Zones.Name.Validation` |
| 1 | {name}: blockout | M | agent, `requires.agent: human` (a person does it) | | `{data_root}/Scenes/Name*`, exclusive, binary files allowed there. EditMode filter `Zones.Name.Validation` |
| 2 | {name}: spawn tables | S | agent | 0 | `{data_root}/Data/Spawns/Name/**`. EditMode filter `Spawns.Name` |
| 3 | {name}: quests | L | agent | 1 | None. It must be split before anything runs, for example with the `quest` recipe. |
| 4 | {name}: lighting bake | S | job | 1 | `unity`, `mode: build`, `method: Foreman.Tools.Editor.Bake.Lightmaps`, `extra: ["-foremanScene {data_root}/Scenes/Name.unity"]`. The scene is exclusive and binary files are allowed there. Metric `log_errors <= 0` |
| 5 | {name}: performance playtest | S | job | 2, 4 | `unity`, `mode: tests`, `platform: PlayMode`, `filter: Zones.Name.Playtest`. Metrics `frame_ms_p95 <= {frame_budget_ms}`, `log_errors <= 0`, `tests_failed <= 0`. Series `playtest-{name_slug}` |

Every "EditMode filter X" check is the command `work unity test --platform EditMode --filter X`.

## File a recipe

The command takes the recipe name, then the recipe's parameters and the filing options from the
table below, in any order.

```bash
work recipe new playtest-bot --zone "Ashen Marsh" --milestone "Vertical slice" --priority P1
```

```text
filed demo/ashen-marsh#7 (proposed)
review it, then: work approve demo/ashen-marsh#7
```

| Argument | Effect |
|---|---|
| `--<param> <value>` | Sets a recipe parameter. `--<param>=<value>` works too. A hyphen in the name counts as an underscore: `--data-root` sets `data_root`. |
| `--repo <owner/repo>` | The repo to file in. Needed when several repos are configured. |
| `--milestone <name>` | Sets `milestone` on the top card. Child cards inherit it. |
| `--priority <level>` | Sets `priority` on the top card: `P0`, `P1`, `P2` or `P3`. Child cards inherit it. |
| `--approve` | Approves the filed cards at once: every size S or M card becomes `ready`. Without it nothing is released, and the cards wait for `work approve`. |

What filing does:

- **One card or a tree.** A recipe with `card` files that one card. A recipe with `parent` and
  `children` files the parent as `planned` and each child under it. A size L child stays `proposed`
  until it is split.
- **All or nothing.** The whole expansion is validated first. If one card is invalid, nothing is
  filed and the command prints `recipe not filed:` with each problem.
- **Scope paths are checked against the repo** when this machine has a clone of it. A path under a
  top-level folder the repo does not have, such as `Assets/Game/Data/Quests/Name/**` in a repo without
  `Assets/`, is filed with the warning `the card creates a new top-level folder`. It is refused only
  when the missing folder's name is close to an existing one (`assets/` beside `Assets/`).
- **Missing or unknown parameters are refused**, with messages such as
  `recipe playtest-bot needs: --zone` and
  `recipe playtest-bot has no parameter(s) colour; it takes: zone, frame_budget_ms, memory_budget_mb`.
- **No tokens are spent.** Filing a recipe starts no agent.

## Write a recipe

A recipe is one YAML file. Its top-level keys:

| Key | Required | Meaning |
|---|---|---|
| `name` | No | The name used on the command line. Default: the file name without its extension. |
| `description` | No | One line, shown by `work recipe list`. |
| `params` | No | The parameters, by name. Each takes `required`, `default` and `help`. |
| `card` | One of the two | A single card: any [card field](card.md), plus `title` and `notes`. |
| `parent` and `children` | One of the two | A tree. `parent` is the top card, normally size L or epic, with `title` and `notes`. `children` is a list of cards. |

A parameter is required unless it has a `default` or says `required: false`. A parameter with a
`default` is optional.

Each entry of `children` takes any card field, plus:

| Key | Meaning |
|---|---|
| `title` | The issue title. Default: the first 60 characters of `goal`. |
| `notes` | Text placed under the card's YAML in the issue. |
| `depends_on_local` | A list of positions of earlier entries in the same list, counted from 0. Each becomes a `depends_on` on the filed card. |
| `children` | Nested cards. Only a size L or epic entry may have them, up to 4 levels deep. |

Rules for a tree:

- A child of an L or epic card must be smaller than its parent.
- Children inherit `milestone`, `priority`, `team` and `skills` from their parent when they set
  none, and take over the parent's `depends_on`.
- `title` on `card` or `parent` defaults to the recipe name.

### Placeholders

Every string in `card`, `parent` and `children` may contain placeholders in braces. Write a literal
brace as `{{` or `}}`. An unknown placeholder is refused when the recipe is filed.

| Placeholder | Value | With `--name "The sunken bell-tower"` |
|---|---|---|
| `{name}` | The parameter as given | `The sunken bell-tower` |
| `{name_slug}` | Lower case, words joined by `-` | `the-sunken-bell-tower` |
| `{name_snake}` | Lower case, words joined by `_` | `the_sunken_bell_tower` |
| `{name_pascal}` | Each word capitalised, joined | `TheSunkenBellTower` |
| `{name_camel}` | As `_pascal`, first letter in lower case | `theSunkenBellTower` |
| `{date}` | Today's date in UTC | `2026-11-28` |

The four suffixed forms exist for every parameter. A word is a run of letters and digits; every
other character separates words.

A complete single-card recipe:

```yaml
name: quest-text
description: The text file of one quest.
params:
  name: {required: true, help: "Quest title"}
  owner: {default: "content", help: "Team that owns the text"}
card:
  title: "Quest text: {name} {date}"
  goal: "Write quests/{name_slug}.txt for the {owner} team"
  size: S
  scope: {paths: ["quests/**"]}
  acceptance: ["python -c \"import os,sys; sys.exit(not os.path.exists('quests/{name_slug}.txt'))\""]
```

### Where recipes are looked up

Workcard reads recipe files (`*.yml` or `*.yaml`) from three places, in this order. A later recipe
replaces an earlier one with the same name.

| Order | Place | Shown as | Searched by |
|---|---|---|---|
| 1 | The built-in recipes in the Workcard package | `[built-in]` | Everything |
| 2 | `.workcard/recipes/` on the base branch of the code repo, read from the worker's clone, `repos/<owner>__<repo>/` in the Workcard home | `[<owner/repo> clone]` | `work recipe new`; `work recipe list` and `work recipe show` with `--repo`; schedules; the MCP recipe tools |
| 3 | `.workcard/recipes/` at the root of the git checkout you run `work` in | `[<folder> checkout]` | `work recipe` commands and the MCP recipe tools |

The worker fetches the clone in place 2 when it starts a run and never checks it out again, so
Workcard reads the recipes from the fetched base branch (`origin/<base>`), not from the clone's
files. A recipe merged to the base branch is found after the worker's next fetch. A clone that has
no such branch is read from its files. To use a recipe before it is merged or fetched, run the
command inside a checkout that has it (place 3).

## Job runners

A job card sets `type: job` and names a runner and its arguments under `job`. The worker runs the
runner's command in the card's worktree, with no agent.

What every runner does:

| Item | Behaviour |
|---|---|
| Time limit | The card's `budget.minutes` times `backstop_factor` (default 3). At the limit the whole process tree is stopped and the job fails. |
| Log | The command's output goes to `.foreman/job.log` in the worktree. |
| Artifacts | Every file under `.foreman/artifacts/` is an artifact. Artifacts are stored as `[artifacts] store` in `team.toml` says: see [files](files.md). |
| Metrics | Each runner reports the numbers listed below. A job can add more by writing a JSON object of numbers to `.foreman/artifacts/metrics*.json` or `.foreman/metrics.json`. The card's `metrics` field sets the thresholds. |
| Checks | The card's `acceptance` checks run after the command, only if the command succeeded. |
| End state | A passing job that changed no tracked file ends `done`. One that changed files is committed and ends `verified`. A failing job ends `blocked`. |
| Unknown arguments | A built-in runner refuses a `job.args` key it does not know, when the card is filed or linted. |

### `shell`

Runs one command.

| `job.args` key | Required | Default | Meaning |
|---|---|---|---|
| `cmd` | Yes | | The command. A string runs through the shell. A list is run as program and arguments. |
| `artifacts` | No | none | Globs, relative to the worktree, of extra files to keep as artifacts. |
| `slot` | No | `job` | The slot the job takes on the machine, a name from `[slots]` in `worker.toml`: for example `cpu_heavy` or `gpu`. |

- **Slot:** `job`, or the one named in `slot`. A command that starts the Unity editor, or matches
  `[unity] heavy_checks` in `team.toml`, also takes the machine's `unity` slot.
- **Succeeds when** the exit code is 0.
- **Reports:** `exit_code`.

```yaml
type: job
goal: Export the string tables to build/strings.csv
size: S
job:
  runner: shell
  args:
    cmd: python tools/export_strings.py --out build/strings.csv
    artifacts: ["build/strings.csv"]
    slot: cpu_heavy
```

### `blender`

Renders frames with Blender in background mode. The card needs no `blender` in `requires.caps`: the
runner adds it. The Blender program comes from `[tools]` in `worker.toml` or is detected.

| `job.args` key | Required | Default | Meaning |
|---|---|---|---|
| `file` | Yes | | The `.blend` file, relative to the worktree. |
| `frames` | No | `"1"` | One frame (`"12"`) or a range (`"1-240"`). |
| `output` | No | `frame_####` | The output file name pattern. Files are written under `.foreman/artifacts/`. |
| `engine` | No | Blender's own | The render engine, passed as `-E`. |
| `format` | No | Blender's own | The file format, passed as `-F`. |
| `device` | No | Blender's own | The Cycles device, passed as `--cycles-device`: `CUDA`, `OPTIX`, `HIP`, `METAL` or `CPU`. |
| `artifacts` | No | | Accepted on the card. The runner does not read it. |

- **Slot:** `gpu` when the card's `requires.caps` lists `gpu`, otherwise `cpu_heavy`.
- **Succeeds when** the exit code is 0.
- **Reports:** `exit_code`.

```yaml
type: job
goal: Render frames 1 to 24 of the lantern turntable
size: S
requires:
  caps: [gpu]
job:
  runner: blender
  args:
    file: art/lantern/turntable.blend
    frames: "1-24"
    output: lantern_####
    engine: CYCLES
    format: PNG
    device: OPTIX
```

### `unity`

Runs the Unity editor in batch mode: a test run, or a static C# method such as a build. The card
needs no `unity` in `requires.caps`: the runner adds it. A versioned capability such as `unity-6000`
picks the installed editor of that version, the newest one when several match.

| `job.args` key | Required | Default | Meaning |
|---|---|---|---|
| `mode` | No | `tests` | `tests` runs the Unity Test Framework. `build` runs `method` and quits. |
| `platform` | No | `PlayMode` | `tests` only: `PlayMode` or `EditMode`. |
| `filter` | No | none | `tests` only: passed as `-testFilter`. |
| `category` | No | none | `tests` only: passed as `-testCategory`. |
| `method` | With `mode: build` | | The static C# method to run, passed as `-executeMethod`. |
| `project` | No | `.` | The Unity project folder, relative to the worktree. |
| `nographics` | No | `false` | `true` adds `-nographics`. Leave it off for jobs that capture screenshots. |
| `extra` | No | none | A list of strings. Each is split into arguments and added to the command line. |

- **Slot:** `cpu_heavy`, and the machine's `unity` slot, which Unity jobs share with Unity-heavy
  checks (`[slots] unity`, default 1).
- **Writes:** `unity.log` (the Editor log) and, in `tests` mode, `results.xml` (NUnit) under
  `.foreman/artifacts/`. The runner passes `-foremanOut <that folder>`, where the Workcard Unity
  package writes its screenshots and metrics.
- **Succeeds when** the exit code is 0 and the Editor log shows no licence problem. In `tests` mode
  the report must also be a valid NUnit file with at least one test and no failure.
- **Reports:** `exit_code` and `log_errors` (error lines in the Editor log). In `tests` mode also
  `tests_total`, `tests_passed`, `tests_failed` and `tests_skipped`.
- **Cache server:** with `[unity] cache_server = "host:port"` in `team.toml`, the runner adds the
  Unity Accelerator arguments.

```yaml
type: job
goal: The EditMode tests in the Quests assembly pass with no errors in the Editor log
size: S
requires:
  caps: [unity-6000]
job:
  runner: unity
  args:
    mode: tests
    platform: EditMode
    filter: Quests
    project: game
    nographics: true
metrics:
  tests_failed: "<= 0"
  log_errors: "<= 0"
```

### Other runners

A third-party runner is a Python class registered under the `workcard.runners` entry point; a card
names it in `job.runner` and the runner checks its own arguments. See
[CONTRIBUTING](../../CONTRIBUTING.md).

## See also

- [Card reference](card.md): `job`, `metrics`, `series` and every other card field.
- [Milestones, recipes and schedules](../how-to/milestones-recipes-schedules.md): file a recipe
  every night.
- [Unity projects](../how-to/unity-projects.md): the Unity slot, the Library cache and the package.
- [Files and folders](files.md): where job logs, artifacts and metrics are kept.
- [CLI reference](cli.md): every `work recipe` flag.

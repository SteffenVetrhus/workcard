# Configuration reference

After this page you can look up every setting Workcard reads: its table, type, default, the file it
belongs in, and whether a running worker picks up a change. Workcard reads two files with the same
key names. `team.toml` is in the [control repo](glossary.md) and is shared by every machine.
`worker.toml` is in the [Workcard home](glossary.md) (`~/.workcard`, or the folder in `WORKCARD_HOME`)
and holds one machine's settings. Machine values override team values: a top-level key or table in
`worker.toml` replaces the same one from `team.toml` whole. Four tables merge key by key instead:
`[defaults]`, `[slots]`, `[artifacts]` and each `[adapters.<name>]`. The spending caps are the
exception to "the machine wins": once `team.toml` has any setting, only `team.toml` may set
`[daily_tokens]` and `[monthly_usd]`, and `work doctor` warns about a `worker.toml` that tries.

Commands read both files every time they run. A running worker reads them again at the start of
every pass, and the **Reload** column says what that does for a key. `yes`: the worker uses the new
value for new work without a restart. Work that is already running finishes on the settings it
started with, and the worker logs one line, for example
`settings changed: merge, slots; new work uses them`. `restart`: the worker reads the key once, when
it starts. `n/a`: only commands read the key. The **File** column names the file a key belongs in:
`team`, `worker`, or `both` when it is commonly set in either. `not set` in the **Default** column
means the key has no value until you write one.

## Editing settings

| To | Run or edit |
|---|---|
| Print `team.toml` | `work team show` |
| Edit `team.toml` in an editor | `work team edit` |
| Replace `team.toml` with a file | `work team edit --file <file>` |
| Set one key inside a table | `work team set SECTION.KEY VALUE` |
| Set one top-level key | `work team set KEY VALUE` |
| Print one key | `work team get SECTION.KEY`, `work team get KEY` |
| Change one machine's settings | Edit `worker.toml` in the Workcard home with a text editor |

`work team edit` and `work team set` check the result before they save. They refuse invalid TOML and
every value Workcard can check, for example an unknown `[merge] on_red` or a `[teams.<id>] accept`
that is not a level. They save in one commit to the control repo, confirm that the remote has it,
and merge with a change someone else pushed meanwhile. Then they name each changed key that a worker
reads only at start, so you know to restart the workers. When people are configured, only the
director may change `team.toml` (see
[Set up a team of people](../how-to/set-up-a-team-of-people.md)).

`work team set` takes a key and a TOML value. Write a key inside a table as `SECTION.KEY`, and a
top-level key, such as `prefer` or `reviewers`, as its name alone. A string needs its quotes, so
quote it for the shell:

```bash
work team set merge.max_rebases 2
work team set teams.engine.accept '"medium"'
work team set prefer '["codex", "claude"]'
work team get merge.max_rebases
work team get prefer
```

Output of the first command:

```text
merge.max_rebases = 2 saved and confirmed on the control repo; running workers pick it up on their next tick
```

Output of `work team set limits.default_wait_minutes 90`, a key that is read at start:

```text
limits.default_wait_minutes = 90 saved and confirmed on the control repo; running workers pick it up on their next tick
except limits: those are read at start, so restart the workers for them
```

- **Where `work team set` writes.** An existing key keeps its line and its comment. A new key goes
  after the last key of its table, and a new top-level key after the last top-level key, above the
  first table. A table that does not exist yet is added at the end of the file.
- **A table is not a key.** `work team set studio 1` answers `not saved: studio is a table in team.toml`:
  name a key inside it, as `studio.name`. `work team set` also refuses a value it cannot place safely,
  such as a list written over several lines with comments inside; use `work team edit` for those.
- **`work team get` exits 1 for a key that is not set**, with
  `merge.push is not set in team.toml (its default applies)`.
- **`work team set` and `work team get` refuse a `team.toml` that does not parse.** Each prints one line
  with the file and the parser's message, `<path>/team.toml is not valid TOML (<error>)`, says that
  `work team edit` opens the file to repair it, and exits 1.
- **The editor is started directly, without a shell.** `work team edit` runs the program named in
  `VISUAL`, else `EDITOR`, else `notepad` on Windows and `nano` elsewhere, with the file as its only
  argument. The variable must hold one program name or path and no arguments: `code --wait` does not
  work. When your editor needs arguments, edit a copy and save it with `work team edit --file <file>`.
- **Machine-only keys are ignored in `team.toml`.** `host`, `caps`, `[control]` and `[queue]`
  describe one machine and belong in that machine's `worker.toml`. Written in `team.toml` they are
  not applied: `work doctor` warns about them, and `work team edit` and `work team set` refuse to save a file
  that has them, with a line such as `host cannot be set in team.toml`. `[slots]`, `[tools]` and
  `vendors` may be set in `team.toml` as a default for every machine.
- **`work setup` keeps an existing `worker.toml`.** It changes only `[control] url`, `[queue]`, `host`
  when `--host` is given, and adds to `vendors`, `caps` and `[tools]` what it detects and the file
  lacks. It prints each change and keeps the file as it was in `worker.toml.bak`. Everything else,
  comments included, stays. See
  [Run `work setup` again](../how-to/add-a-machine.md#run-work-setup-again).
- **A file that does not parse.** While `worker.toml` is not valid TOML, every `work` command on that
  machine stops with one line that names the file, the line and the column, and exits with 1.
  `work doctor` still runs and reports the file as a problem. A running worker keeps the settings it
  already has. While `team.toml` is not valid TOML, a running worker keeps the team settings it
  already has (the last version that parsed) and still applies changes to its own `worker.toml`, such as
  a removed vendor; it logs the error once:
  `<path> is not valid TOML (<error>); keeping the settings already loaded`. With notices
  configured, one `owner` notice is sent. A command, and a worker that starts, read no team setting
  from such a file and use `worker.toml` and the defaults. `work doctor` reports it as a problem.
  Repair the file with `work team edit`.

> **Windows.** `VISUAL` or `EDITOR` must name something Windows can start by itself, such as a
> `.exe` or a `.cmd`. A `.sh` script fails with `WinError 193`.

## Example files

A short `team.toml`:

```toml
prefer = ["claude", "codex"]
fallback_to_subscription = true
reviewers = ["alice"]

[daily_tokens]
claude = 5000000

[adapters.claude]
args = ["--permission-mode", "acceptEdits"]

[adapters.codex]
args = ["--sandbox", "workspace-write"]

[defaults]
publish = "draft_pr"
rerun_failed = 1

[merge]
queue = true
max_rebases = 3

[artifacts]
store = "none"

[[repos]]
name = "acme/game"
base = "main"
```

A short `worker.toml`, with the tables `work setup` writes:

```toml
host = "WIN-1"
vendors = ["claude", "codex"]
caps = ["gpu", "unity-6000.0.23f1"]

[slots]
agent = 2
job = 2
cpu_heavy = 1
gpu = 1
unity = 1

[tools]
"unity-6000.0.23f1" = "C:/Program Files/Unity/Hub/Editor/6000.0.23f1/Editor/Unity.exe"
"unity" = "C:/Program Files/Unity/Hub/Editor/6000.0.23f1/Editor/Unity.exe"

[control]
url = "https://github.com/acme/workcard-control.git"

[queue]
backend = "github"
path = ""
```

## Top-level keys

These keys stand above every table, so they must come before the first `[table]` line of the file.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `host` | string | not set | worker | restart | The machine's name in claims, `work status` and `requires.host`. When absent, the operating system's host name is used. See [Add a machine](../how-to/add-a-machine.md). |
| `vendors` | list of strings | `["claude"]` | worker | yes | The vendors this machine may start. A name with no `[adapters.<name>]` table must be a built-in kind, such as `claude` or `codex`. A vendor removed from the list takes no new work at once. |
| `caps` | list of strings | not set | worker | restart | Capabilities you declare for this machine, such as `"fast-ssd"`. Workcard adds what it detects: `os-<system>`, `python`, `node`, `gpu`, `nvidia`, `dotnet`, `git`, `make`, `pwsh`, `docker` (only while the daemon answers) and every usable `[tools]` entry. |
| `prefer` | list of strings | not set | team | yes | The order in which vendors are tried for a card that more than one vendor on a machine may run. Vendors not listed come after it. When empty, the vendor that has used the smallest share of its `[daily_tokens]` cap goes first. See [Pay with API credits](../how-to/pay-with-api-credits.md). |
| `fallback_to_subscription` | bool | `true` | team | yes | With `prefer` set: when the first preferred vendor on a machine is at a spending cap, `true` tries the next vendor and `false` starts nothing. |
| `reviewers` | list of strings | not set | team | yes | GitHub logins that may accept a verified commit. With no `[studio] director`, they also count as the director. When `work setup` creates `team.toml`, it writes the login of the person who ran it here; it never changes the list in an existing file. See [Review and accept](../how-to/review-and-accept.md). |
| `lanes` | list of strings | not set | team | yes | Milestone names that are lanes: they show open cards and counts, and never a due date, a forecast or a finished state. See [Milestones, recipes and schedules](../how-to/milestones-recipes-schedules.md). |
| `poll_seconds` | number | `30` | both | restart | Seconds between a worker's passes over the queue. |
| `heartbeat_seconds` | number | `60` | team | restart | Seconds between heartbeats while a worker holds work. Other machines also use it to judge a worker silent. See [Tune the control repo](../how-to/tune-the-control-repo.md). |
| `heartbeat_change_seconds` | number | `60` | team | yes | The shortest gap between two heartbeat commits caused only by a changed record. Never above `heartbeat_seconds`. `0` pushes every change at once. |
| `idle_heartbeat_max_seconds` | number | `3600` | team | yes | An idle worker doubles the gap between its heartbeat commits from `heartbeat_seconds` up to this many seconds. Never below `heartbeat_seconds`; `0` means 3600. |
| `heartbeat_idle_seconds` | number | `0` | team | yes | Deprecated. Only used to judge silent a worker record that does not announce its own heartbeat interval. |
| `lease_ttl_seconds` | number | `600` | team | restart | Seconds a claim lasts without a heartbeat. After that the card returns to the queue. |
| `backstop_factor` | number | `3.0` | both | yes | At this multiple of a card's `budget.minutes`, Workcard asks the agent to wrap up. `0` turns the backstop off for local agents. A job is stopped at this multiple of its minutes (at 1x when `0`). Workcard stops waiting for a cloud session at this multiple plus the grace period (3x when `0`). |
| `backstop_grace_seconds` | number | `300` | both | yes | Seconds after the backstop request before Workcard kills the agent's processes. |
| `keep_failed_worktrees` | `"latest"` \| `"all"` \| `"none"` | `"latest"` | both | restart | Which failed worktrees of an open card stay on disk: the latest generation, all, or none. `true` means `"all"` and `false` means `"none"`. |
| `max_failed_worktrees` | int | `10` | both | restart | The most failed worktrees kept on a machine; the oldest go first. `0` keeps none. A negative number removes the limit. |
| `max_cpu_percent` | number | `90` | both | restart | Above this CPU load a machine starts no new local work. Cloud sessions still start. |
| `min_free_ram_gb` | number | `2` | both | restart | Below this much free memory, in GB, a machine starts nothing new. |
| `min_free_disk_gb` | number | `5` | both | restart | Below this much free space on the Workcard home's drive, in GB, a machine starts nothing new. Failed worktrees are removed first. `0` turns the check off. |

## [defaults]

Team-wide defaults for cards and runs. A `[defaults]` table merges with the built-in defaults key by
key. Shown in use: [Write a card](../how-to/write-a-card.md),
[Verification](../explanation/verification.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `forbid` | list of strings | `["**/*.unity", "**/*.prefab", "**/*.mat", "**/*.controller", "**/*.anim", "**/*.overrideController", "**/*.blend", "**/*.fbx", "**/*.psd", "**/*.png", "**/*.tga", "**/*.exr", "**/*.wav", "**/*.lighting"]` | team | yes | Globs no agent run may change unless the card lists the path in `allow_binary`. The agent sees them added to its card's `scope.forbid`. Setting the key replaces the whole list; `[]` turns the rule off. The default protects a Unity project's scenes, prefabs and art. A new `team.toml` from `work setup` sets the key: the same list when it finds a Unity project, `[]` when it does not (`work setup --kind unity\|other` decides it). |
| `targets` | table | not set | team | yes | Maps a check's `target` name to a command per operating system. Keys: `windows`, `linux`, `darwin`, `posix`. Each value is a command with `{target}` in it, for example `{ windows = "pnpm {target}", posix = "pnpm {target}" }`. |
| `generate` | list of strings or tables | not set | team | yes | Generate steps for every card that has none of its own. Each entry is a command, or a table with the fields of a check plus `when` (globs: run the step only when the card touches them). |
| `checks` | list of strings or tables | not set | team | yes | Checks the team requires. Each entry is a command, or a table with the fields of a check plus `when` (globs). The worker adds them to a card's own checks: an entry runs when the commit being checked changes a file that matches `when`, and an entry without `when` runs for every card. Agent cards only, in a card's run and in the merge queue. A card cannot switch one off. See [Require a check of every card that touches some paths](../how-to/write-a-card.md#require-a-check-of-every-card-that-touches-some-paths). |
| `derived` | list of strings | not set | team | yes | Globs of generated files that `generate` rewrites. They reserve nothing between cards, are never reported as out of scope, and a merge conflict only in them is resolved by regenerating (see `[merge] resolve_derived`). |
| `publish` | `"none"` \| `"push"` \| `"draft_pr"` \| `"pr"` | `"draft_pr"` | team | yes | How a verified commit is published when the card has no `publish` of its own. |
| `preflight` | bool | `false` | team | yes | Run each card's checks on the untouched base before the agent starts, and block the card when one already fails. A card's own `preflight` wins. Never applies to corrections, integrators and baseline runs. |
| `preflight_seconds` | number | `180` | team | yes | Time limit for the whole pre-flight. Checks it does not reach are not judged. |
| `rerun_failed` | int | `1` | team | yes | How many times a check that fails and names its failing tests runs again before it blocks the card. `0` turns reruns off. |
| `prove_tests` | bool | `false` | team | yes | After a card verifies, run its test checks again with its tests kept and the rest of its change taken out, and record whether they fail. Tests that pass either way make the change at least medium risk and are put to the reviewers. Never blocks a card. A card's own `prove_tests` wins. Never applies to integrators, baseline runs and jobs. See [Verification](../explanation/verification.md#do-the-new-tests-fail-without-the-change). |
| `test_files` | list of strings | test folders and the usual test file names | team | yes | Globs that say which files are tests, for `prove_tests`. Setting the key replaces the built-in list (`TEST_FILES` in `workcard/testproof.py`). |
| `tooling_retries` | int | `2` | team | yes | How many times in a row Workcard itself sends a card back to ready after a tooling block. After that the lead triages it. `0` turns the retries off. |
| `tooling_retry_minutes` | number | `5` | team | yes | Minutes a tooling block rests before its automatic retry. |
| `max_corrections` | int | `5` | team | yes | The most corrections filed for one card when no mandate covers it. A mandate has its own limit. See [Review and accept](../how-to/review-and-accept.md). |
| `auto_approve_corrections` | bool | `true` | team | yes | A correction that no mandate covers is approved automatically when its original card was approved. `false` leaves it proposed until `work approve`. |
| `milestone` | string | not set | team | yes | The milestone given to a correction whose original card has none. |
| `gc_days` | number | `0` | team | yes | Days a finished card's worktrees stay on disk. `0` removes them at once. |
| `stale_lock_minutes` | number | `2` | team | yes | Age at which an `index.lock` left in the control repo clone is removed, when no git process is running there. |

## [slots]

How many pieces of work one machine runs at once, by kind of slot. Change slots in `worker.toml` on
the machine they are for. A `[slots]` table in `team.toml` also applies, to every machine, but each
key a machine's `worker.toml` sets wins, and `work setup` writes `agent`, `job`, `cpu_heavy`, `gpu`
and `unity` into every `worker.toml`. In practice `team.toml` can only set the keys machines leave
out: `cloud`, `review` and vendor pools. A run that already holds a slot keeps it when the number
changes. Shown in use: [Add a machine](../how-to/add-a-machine.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `agent` | int | `2` | worker | yes | Local agent runs at once, for every vendor without a pool of its own. |
| `job` | int | `2` | worker | yes | `shell` jobs at once (a shell job may name another slot in its `slot` argument). |
| `cpu_heavy` | int | `1` | worker | yes | Unity jobs, and Blender jobs that do not require the `gpu` capability, at once. |
| `gpu` | int | `1` | worker | yes | Blender jobs that require the `gpu` capability, at once. |
| `cloud` | int | `4` | worker | yes | Cloud and managed sessions this machine waits on at once. `work setup` does not write this key. See [Run on cloud sessions](../how-to/run-on-cloud-sessions.md). |
| `unity` | int | `1` | worker | yes | Unity editor runs at once: Unity jobs, Unity-heavy checks and `work unity test` share it. See [Unity projects](../how-to/unity-projects.md). |
| `review` | int | not set | both | yes | Slots for reviews and triage. When set, a review moves to a free review slot and gives its agent slot back to builds, and up to this many backfilled reviews run at once. When absent, a review keeps the slot it has and one backfilled review runs at a time. |
| `<pool>` | int | not set | worker | yes | Slots for the vendors whose adapter sets `slot = "<pool>"`. When absent or `0`, this machine runs none of that vendor's cards. See [Pay with API credits](../how-to/pay-with-api-credits.md). |

## [tools]

Paths of tools on one machine. `work setup` writes what it finds. Workcard also looks for Blender and
Unity each time it needs them, so a tool installed later is found without an entry. Shown in use:
[Add a machine](../how-to/add-a-machine.md), [Unity projects](../how-to/unity-projects.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `blender` | string | not set | worker | restart | Path of the Blender that `blender` jobs run. Checks and agents get it in the `BLENDER` environment variable. An entry wins over a detected Blender unless its path no longer exists. |
| `blender-<version>` | string | not set | worker | restart | Path of one Blender version, for example `"blender-4.2"`. The key is also a capability of this machine, and a card that requires it runs that version. |
| `unity` | string | not set | worker | restart | Path of the Unity editor that `unity` jobs and `work unity test` run. |
| `unity-<version>` | string | not set | worker | restart | Path of one Unity editor, for example `"unity-6000.0.23f1"`. The key is also a capability, and a card that requires `unity-6000.0` runs this editor. |
| `<name>` | string | not set | worker | restart | Any other tool. When the path exists or the program is on `PATH`, `<name>` becomes a capability of this machine. |

Set `WORKCARD_NO_TOOL_DETECT` to use only this table. See
[environment variables](environment-variables.md).

## [control]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `url` | string | not set | worker | restart | Git URL or local path of the control repo. `work setup --control` writes it. Required. |
| `branch` | string | `"main"` | worker | restart | The branch of the control repo that holds the state. |

## [queue]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `backend` | `"github"` \| `"file"` | `"github"` | worker | restart | Where the cards live: GitHub Issues, or a folder of JSON files for offline use. |
| `path` | string | not set | worker | restart | The folder of the `file` queue. When empty, `queue` in the Workcard home. |

## [[repos]]

One table per code repo. A machine with no `[[repos]]` of its own uses the team's list.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `name` | string | not set | team | yes | The code repo as `owner/repo`. Required. |
| `url` | string | not set | team | yes | Clone URL. When absent, `https://github.com/<name>.git`. |
| `base` | string | `"main"` | team | yes | The base branch: runs start from it and the merge queue merges into it. |
| `setup` | list of commands | not set | team | yes | Commands that install what a fresh checkout needs, such as `["npm ci"]`. Each entry is a command, or a table with `cmd`, `target` or `os`, and `timeout_s`. A machine whose own `[[repos]]` entry has no `setup` uses the team's. See [Install dependencies in every checkout](../how-to/write-a-card.md#install-dependencies-in-every-checkout). |

Any other key in a `[[repos]]` table is ignored, and an entry without a `name` is left out.
`work doctor` warns about both and names the file and the key.

## [adapters.\<name\>]

One table per vendor. `<name>` is the name used in `vendors`, `prefer` and `requires.agent`. A table
in `worker.toml` merges key by key with the table of the same name in `team.toml`. A vendor whose
settings change while one of its runs is in progress is rebuilt when that run ends. Shown in use:
[Add an agent CLI](../how-to/add-an-agent-cli.md),
[Pay with API credits](../how-to/pay-with-api-credits.md),
[Run on cloud sessions](../how-to/run-on-cloud-sessions.md).

### All kinds

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `kind` | `"claude"` \| `"codex"` \| `"generic"` \| `"cloud"` \| `"managed"` | not set | both | yes | Which adapter runs the vendor. When absent, the table name is the kind, so `[adapters.claude]` needs none. A card's `requires.agent: claude` matches every vendor of kind `claude`; the same holds for `codex`. |
| `env_from` | table | not set | both | yes | Maps a variable the agent process gets to the name of a variable on this machine that holds the secret, for example `{ ANTHROPIC_API_KEY = "WORKCARD_CLAUDE_API_KEY" }`. The vendor is unavailable on a machine where the source variable is not set. Not used by kind `managed`. |
| `slot` | string | not set | both | yes | The slot pool the vendor's runs take. When absent, `agent` (`cloud` for kinds `cloud` and `managed`). A pool name starts with a lower-case letter, then lower-case letters, digits, `-` or `_`, at most 32 characters, and is not `job`, `cpu_heavy`, `gpu`, `unity` or `review`. Give the pool a size in `[slots]`. |

### claude

Workcard starts
`<command> -p --output-format stream-json --verbose <args> [--effort <level>] --settings <per-run file>`.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `command` | string | `"claude"` | both | yes | The program to start. |
| `args` | list of strings | `["--permission-mode", "acceptEdits"]` | both | yes | Extra arguments. Setting the key replaces the default list. |
| `effort` | `"low"` \| `"medium"` \| `"high"` \| `"xhigh"` \| `"max"` | not set | both | yes | How hard the model works on every run of this vendor, passed as `--effort`. When absent, Claude Code's own default. An `--effort` written in `args` wins. Each run's result records the effort, and `work stats` calibrates budgets per effort. |
| `allow` | list of strings | not set | both | yes | Commands every run may use besides its card's own checks, each as a prefix such as `"dotnet test:*"`. Workcard turns each into a `Bash(...)` permission rule, and a `PowerShell(...)` one on Windows. An entry with parentheses is ignored. See [Security](../explanation/security.md). |

### codex

Workcard starts `<command> exec --json <args> [-c model_reasoning_effort="<level>"] -`.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `command` | string | `"codex"` | both | yes | The program to start. |
| `args` | list of strings | `["--sandbox", "workspace-write"]` | both | yes | Extra arguments. Setting the key replaces the default list. For the sandbox on Windows, see [Add an agent CLI](../how-to/add-an-agent-cli.md). |
| `effort` | `"minimal"` \| `"low"` \| `"medium"` \| `"high"` \| `"xhigh"` | not set | both | yes | How hard the model works on every run of this vendor, passed as `-c model_reasoning_effort="<level>"`. When absent, Codex's own default. A `model_reasoning_effort` written in `args` wins. Each run's result records the effort, and `work stats` calibrates budgets per effort. |

### generic

Any command-line agent. Workcard starts `<command> <args>`.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `command` | string | not set | both | yes | The program to start. Required. |
| `args` | list of strings | not set | both | yes | Arguments. `{prompt_file}` is replaced by the path of a file that holds the prompt and `{prompt}` by the prompt text. |
| `prompt` | `"stdin"` \| `"file"` \| `"arg"` | `"stdin"` | both | yes | How the prompt reaches the program. `"file"` writes it to `PROMPT.md` in the run folder and appends the path unless `args` has `{prompt_file}`. `"arg"` appends the text unless `args` has `{prompt}`. A prompt over 20,000 characters is never put on the command line: the argument becomes one sentence that points at the file. |
| `output` | `"text"` \| `"stream-json"` | `"text"` | both | yes | `"stream-json"` reads token use, cost, tool calls and the result from JSON lines the program prints. `"text"` only logs the output, so usage is unknown. |

### cloud

A session that runs elsewhere. Workcard pushes a handoff branch and waits for the result commit.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `command` | string | `"claude"` | both | yes | The program that starts a session. Not used with `routine`. |
| `args` | list of strings | `["--cloud", "{instruction}"]` | both | yes | Arguments. Placeholders: `{instruction}`, `{branch}` (the handoff branch), `{repo}`, `{run_id}`. |
| `routine` | string | not set | both | yes | The API trigger id of a Claude Code routine. When set, Workcard fires the routine over HTTPS and does not start `command`. |
| `token_env` | string | not set | both | yes | Name of the variable on this machine that holds the routine's trigger token. When absent and `routine` is set, `WORKCARD_ROUTINE_TOKEN`. |
| `family` | string | not set | both | yes | `"claude"` or `"codex"`: which `requires.agent` the vendor satisfies. When absent, `claude` with `routine`, else the name of `command`. With any other value the vendor satisfies only its own name. |
| `caps` | list of strings | `["git", "node", "os-linux", "python"]` | both | yes | What the remote sandbox offers. A card that needs any other capability is not sent to this vendor. |
| `poll_seconds` | number | `30` | both | yes | Seconds between looks for the result commit. |
| `full_fetch_every` | int | `4` | both | yes | Every this many looks, Workcard searches every branch for the result, not only the handoff branch. With `routine` the default is `1`. |
| `api_base` | string | `"https://api.anthropic.com"` | both | yes | Base URL for firing a routine. |
| `api_version` | string | `"2026-10-21"` | both | yes | The `anthropic-version` header sent when firing a routine. |

### managed

Claude Managed Agents, billed to an API key. Needs the `anthropic` package
(`pip install "workcard[managed]"`). `caps`, `poll_seconds` and `full_fetch_every` work as for
`cloud`, with the same defaults; `command`, `args`, `family` and `env_from` are not used.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `api_key_env` | string | `"WORKCARD_CLAUDE_API_KEY"` | both | yes | Name of the variable on this machine that holds the API key. |
| `github_token_env` | string | `"WORKCARD_MANAGED_GITHUB_TOKEN"` | both | yes | Name of the variable that holds a GitHub token the session uses to read and push the repo. |
| `model` | string | `"claude-opus-5-5"` | both | yes | The model of the managed agent. |
| `session_budget_usd` | number | `5` | both | yes | Hard spend limit for one session, in dollars at list price. |
| `agent_id` | string | not set | both | yes | An existing managed agent to reuse. When absent, Workcard creates one and remembers it in `managed-agents.json` in the Workcard home. |
| `environment_id` | string | not set | both | yes | An existing environment to reuse. When absent, Workcard creates one and remembers it. |

## [routing]

Lets a card that asks for one agent also run on others. Shown in use:
[Add an agent CLI](../how-to/add-an-agent-cli.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `substitute` | table | not set | team | yes | `[routing.substitute]`: each key is a `requires.agent` value and each value a list of vendors or families that may also run such cards, for example `claude = ["codex"]`. `prefer`, capabilities and slots still apply. Cards with `requires.agent_strict: true`, `any` or `human` are not affected. |
| `keep_caps` | list of strings | not set | team | yes | A card that needs any of these capabilities, in `requires.caps` or through its checks, is never substituted. |

## [billing]

How each vendor's dollar figures are counted. See [Money](../explanation/money.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `<vendor>` | `"api"` \| `"subscription"` | not set | team | yes | `"api"`: the vendor's dollars are billed money. `"subscription"`: they are a list-price equivalent. `"metered"` and `"credits"` mean `"api"`; `"plan"` means `"subscription"`. When absent, a vendor of kind `managed`, or one whose `env_from` sets `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CODEX_API_KEY` or `AZURE_OPENAI_API_KEY`, is `"api"`; every other vendor is `"subscription"`. |

## [daily_tokens]

Spending caps per day. Only `team.toml` may set them once `team.toml` has any setting.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `<vendor>` | int | not set | team | yes | The most tokens the vendor may use in one day, summed across all machines. At the cap, no new card starts on it. A vendor that reports no token count is not used at all while it has a cap. |

## [monthly_usd]

Spending caps per month. Only `team.toml` may set them once `team.toml` has any setting.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `<vendor>` | number | not set | team | yes | The most dollars the vendor may report in one calendar month, summed across all machines. The cap counts the dollars the vendor reports whatever its billing, so on a subscription vendor it counts list-price estimates. A vendor that reports no cost is not used at all while it has a cap. A `generic` vendor with `output = "stream-json"` is used under the cap once a spend record in the control repo shows that one of its runs reported dollars, and not before. See [Pay with API credits](../how-to/pay-with-api-credits.md). |

## [limits]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `default_wait_minutes` | number | `60` | team | restart | How long a vendor is left alone after it refuses a session for its usage limit without naming a time. Must be above 0. See [Troubleshoot](../how-to/troubleshoot.md). |

## [studio]

Shown in use: [Set up a studio](../how-to/set-up-a-studio.md),
[Set up a team of people](../how-to/set-up-a-team-of-people.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `name` | string | not set | team | yes | The studio's name in `work status`, the dashboard and the briefs of leads and reviewers. |
| `director` | string or list of strings | not set | team | yes | GitHub login, or logins, of the director. When absent, `reviewers` stand in. |
| `coordinators` | list of strings | not set | team | yes | Logins that may approve, retry and cancel any card and accept none. |
| `high_risk` | list of strings | not set | team | yes | Globs that make a change high risk for every team. No lead may accept a change that touches one, and no lead or automatic director may add one to a card's scope. |
| `triage` | bool | `true` | team | yes | `false` stops leads from triaging blocked cards. |
| `lead_minutes` | number | `15` | team | yes | Time budget of one lead review, review-role session, triage or automatic-director turn. The session is killed at twice this. |
| `lead_retries` | int | `1` | team | yes | How many retries a lead's triage may grant per card. |
| `lead_amends` | int | `1` | team | yes | How many times a lead's triage may amend one card. |
| `lead_fallback` | list of strings | not set | team | yes | Vendors that act as lead, in order, while a team's `lead` vendor is over its usage limit. |
| `review_timeout_minutes` | number | `120` | team | yes | When a review round has a defect and still misses a required review after this long, Workcard files the correction without waiting further. A round whose missing reviews are all held back by the defect (`[reviews.<role>] after`, `blocks_lead`) does not wait for this: it closes on the next worker pass. |
| `director_agent` | string | not set | team | yes | The vendor that runs the automatic director. When absent there is none. |
| `director_turns` | int | `2` | team | yes | The most automatic-director turns per card. Idle-alarm turns are not counted. |
| `director_fallback` | list of strings | not set | team | yes | Vendors that act as automatic director while `director_agent` is over its usage limit. |
| `idle_alarm_minutes` | number | `30` | team | yes | When a machine has a free slot and nothing to start, a card that has waited on the desk this long gets another automatic-director turn, at most once an hour. `0` or less turns it off. |
| `owner_only` | list of strings | ``["a person-only (`high_risk`) path", "accepting, merging or cancelling work", "anything the repository's own rules for the director reserve for the owner"]`` | team | yes | Short phrases that tell the automatic director what to hand to the director. Setting the key replaces the built-in three. |

### [studio.risk]

Thresholds for the risk of a verified change, for every team.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `high_lines` | int | `800` | team | yes | More changed lines than this is high risk. |
| `medium_lines` | int | `200` | team | yes | More changed lines than this is medium risk. |
| `medium_files` | int | `10` | team | yes | More changed files than this is medium risk. |
| `max_deletes` | int | `5` | team | yes | More deleted files than this is high risk. |
| `outside_paths` | `"low"` \| `"medium"` \| `"high"` | `"high"` | team | yes | The risk of a change that touches files outside the team's `paths`. |

No other key is allowed in a risk table.

### [studio.machine_names]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `<host>` | string | not set | team | n/a | A friendlier name for a machine in `work status`, for example `WIN-1 = "Build box"`. |

## [teams.\<id\>]

One table per team. Shown in use: [Set up a studio](../how-to/set-up-a-studio.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `title` | string | not set | team | yes | The team's display name. When empty, the id. |
| `mission` | string | not set | team | yes | One sentence on what the team is for. It goes into the lead's briefs. |
| `lanes` | list of strings | not set | team | yes | Issue labels `lane:<x>` whose cards belong to the team. |
| `paths` | list of strings | not set | team | yes | Globs of the team's area. A card with no `team` field and no lane label belongs to the team its scope falls in. |
| `high_risk` | list of strings | not set | team | yes | Globs that are high risk for this team, on top of `[studio] high_risk`. |
| `skills` | list of strings | not set | team | yes | Names of skills in the code repo, `.claude/skills/<name>/SKILL.md`, that are put into the briefs of the team's cards. |
| `lead` | string | not set | team | yes | The vendor that acts as the team's lead. When empty the team has no lead. |
| `accept` | `"none"` \| `"low"` \| `"medium"` \| `"high"` | `"none"` | team | yes | The highest risk the lead may accept. `"high"` counts as `"medium"` until `require_reviews` has an entry, and never covers a `high_risk` path, an unexpected binary file or checks that prove nothing. |
| `trial` | bool | `false` | team | yes | The lead reviews as usual and accepts nothing. Workcard records each commit it would have accepted and leaves the decision to a person; `work stats --reviews` compares the two. Needs `lead` and `accept`. |
| `require_reviews` | list of strings | not set | team | yes | Review roles that must pass on a verified commit, besides the lead's own review. Bind a role to a vendor in `[reviews.<role>]`; `[reviews.<role>] min_tier` limits a role to commits of that risk tier and above. |
| `owners` | list of strings | not set | team | yes | GitHub logins of the team owners, who may accept and release the team's cards. See [Set up a team of people](../how-to/set-up-a-team-of-people.md). |

### [teams.\<id\>.risk]

The same keys as `[studio.risk]`, for one team. A team's value wins over the studio's.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `high_lines` | int | `800` | team | yes | More changed lines than this is high risk. |
| `medium_lines` | int | `200` | team | yes | More changed lines than this is medium risk. |
| `medium_files` | int | `10` | team | yes | More changed files than this is medium risk. |
| `max_deletes` | int | `5` | team | yes | More deleted files than this is high risk. |
| `outside_paths` | `"low"` \| `"medium"` \| `"high"` | `"high"` | team | yes | The risk of a change that touches files outside the team's `paths`. |

## [reviews]

Shown in use: [Review and accept](../how-to/review-and-accept.md),
[Reviews and corrections](../explanation/reviews-and-corrections.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `bar_file` | string | not set | team | yes | Path, in the code repo, of the repository's own review bar. Its text is added to every review brief and wins over the built-in bar. At most 12,000 characters are read. |
| `max_attempts` | int | `3` | team | yes | How many attempts a review that Workcard runs gets, per commit and role, when each ends without a verdict. After the last one the card goes to the director's desk. The minimum is 1. An attempt cut short by a stop, a pause or an update is not counted. |
| `retry_minutes` | number | `5` | team | yes | Minutes after an attempt ended without a verdict before the next one may start. |

## [reviews.\<role\>]

One table per review role that Workcard runs by itself. A role with no table is recorded by a person
with `work review`.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `vendor` | string | not set | team | yes | The vendor that runs this role's reviews. When absent, Workcard does not run the role. |
| `fallback` | list of strings | not set | team | yes | Vendors tried, in order, when `vendor` built the commit, is over its usage limit, or ended its last attempt without a verdict. Cloud vendors stand in only when named here. |
| `prefer_other_vendor` | bool | not set | team | yes | `true`: when `vendor` belongs to the family that built the commit, another vendor reviews it if one can. When absent, `true` for the role `independent` and `false` for every other role. |
| `after` | list of strings | not set | team | yes | Roles that must pass on the commit before this role runs. When one of them finds a defect, this role does not run on that commit. |
| `blocks_lead` | bool | `false` | team | yes | `true`: the team's lead does not review or accept before this role has passed. When this role finds a defect, the lead does not review that commit. |
| `min_tier` | `"low"` \| `"medium"` \| `"high"` | not set | team | yes | The lowest risk tier this role reviews. On a commit below it the role is not required: it does not run, acceptance does not wait for it, and a role whose `after` names it does not wait for it either. When absent, the role reviews every tier. Not allowed on `[reviews.lead]`: the lead's reach is its team's `accept`. Allowed binary files count as medium risk only while some required role still reviews medium-risk work. `work stats --reviews` shows what a role catches per tier. |

## [merge]

Shown in use: [Enable the merge queue](../how-to/enable-the-merge-queue.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `queue` | bool | `false` | team | yes | Turns the merge queue on. |
| `push` | `"direct"` \| `"pr"` \| `"auto"` | `"auto"` | team | yes | How a merge reaches the base branch: a direct push, a merge of the card's pull request, or a direct push that falls back to the pull request when the branch is protected. |
| `accepted_by` | list of strings | `["lead", "director"]` | team | yes | Whose acceptances the queue merges: `"lead"`, `"director"` (any person) or both. |
| `fix_tasks` | bool | `true` | team | yes | File a merge fix when accepted work conflicts or fails its checks on the merged result. |
| `max_per_pass` | int | `5` | team | yes | The most merge attempts per repo in one worker pass. |
| `heavy_checks` | `"candidate"` \| `"always"` | `"candidate"` | team | yes | `"candidate"`: a Unity-heavy check that already passed on the accepted commit is not run again on the merged result. `"always"`: every check runs again. Any other value counts as `"always"`. |
| `max_rebases` | int | `3` | team | yes | How many times a merge fix is rebuilt on a moved base, or an accepted card rebuilt on a moved dependency, before it waits for a person. |
| `start_on_accepted` | bool | `true` | team | yes | A `depends_on` card starts on the base branch plus its dependency's accepted commit. `false`: it waits until the dependency is merged. |
| `resolve_derived` | bool | `true` | team | yes | A conflict only in `[defaults] derived` files is resolved by taking the incoming side and running the generate steps. |
| `path_checks` | list of tables | not set | team | yes | Extra checks on the merged result when the accepted commit changes matching files. See the note below. |
| `full_check` | string, table or list | not set | team | yes | The whole test suite, run on the merged base to detect a red main. See the note below. |
| `full_check_every` | int | `0` | team | yes | Run `full_check` after this many merges. `0`: never by count. |
| `full_check_at` | string | not set | team | yes | Run `full_check` once a day at this local time, `"HH:MM"`. |
| `full_check_hosts` | list of strings | not set | team | yes | Only these machines run `full_check`. When absent, any machine. |
| `hosts` | list of strings | not set | team | yes | Only these machines take the merge queue at all. When absent, any machine. |
| `on_red` | `"propose"` \| `"fix_card"` \| `"fix_first"` | not set | team | yes | What a failing `full_check` files. `"propose"`, and no value: a proposed "Main red" card for a person to split. `"fix_card"`: a scoped card, approved and ready, and other work continues. `"fix_first"`: the same card, and nothing else is claimed or merged in the repo until main is green, except its corrections, merge fixes and `hotfix` cards. |
| `fix_first_filter` | string | not set | team | yes | A command with `{class}` in it, used to build one filtered check per failing test class for the card that `on_red` files. When absent, Workcard narrows a plain `dotnet test` or `pytest` command itself. |
| `affected_tests` | string or table | not set | team | yes | A command that runs the tests a change reaches, on every card's merged result. `{base}` in it becomes the commit to compare with. See the note below. |
| `affected_tests_timeout_s` | int | `3600` | team | yes | The time limit for one run of `affected_tests`, in seconds. |
| `affected_tests_complete` | string | not set | team | yes | Text the command prints when it ran to its end. A failed run without it always stops the merge. |
| `test_scope` | list of strings | not set | team | yes | Globs of tests any card may update besides its scope. See the note below. |

**`affected_tests`.** A command with `{base}` in it, or a table with `cmd`, `target` or `os` (and
`timeout_s`, `report`, `unity`). Only a test that does not already fail on the base branch stops the
merge. How it judges a failure:
[Enable the merge queue](../how-to/enable-the-merge-queue.md#11-run-the-affected-tests-of-every-card).

**`test_scope`.** A card's agent may edit a matching test that its own change makes stale. The card's
`scope.forbid`, `[defaults] forbid`, every `high_risk` path, and build and agent files (such as
`*.csproj`, `package.json`, `*.ps1` and `CLAUDE.md`) stay closed. The paths never make cards wait for
each other. `*` also matches `/`, so `content/*.test.mjs` covers every folder below `content`.

**`path_checks` entries.** Each entry is a table with `paths` (a glob or a list of globs) and one of
`cmd`, `target` or `os`. Optional: `timeout_s` (default 3600) and `unity` (`true`: the check takes
the Unity slot). Any other key is refused.

```toml
[merge]
path_checks = [{ paths = ["server/content/**"], cmd = "pwsh build.ps1 content-check" }]
```

**`full_check` forms.** A string is a command, with a timeout of 7,200 seconds. A single word is a
target name when `[defaults] targets` is set, and a command otherwise. A table has the fields of a
check (`cmd`, `target` or `os`, plus `timeout_s`, default 900). A list holds any of these.

## [flow]

Finish work before starting new work. Shown in use:
[How a worker chooses a card](../explanation/scheduling.md#finish-before-starting). Every machine must run a
version that knows these settings: an older worker ignores them.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `max_open_jobs` | int | `0` | team | yes | The most jobs open at once across all machines. At the limit nothing starts a new job; cards of open jobs, `P0` and `hotfix: true` cards, and cards an open job waits for still run. `0`: no limit. |
| `one_pr_per_job` | bool | `false` | team | yes | An open job shows one pull request, that of its last correction or merge fix. The others are closed with a link to it; their branches stay. |

## [tests]

Affected-test selection. Any error in this table turns narrowing off for every card. Shown in use:
[Run fewer tests per card](../how-to/run-fewer-tests-per-card.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `narrow` | bool | `false` | team | yes | Whether cards narrow their checks by default. A card's `narrow_checks` wins. Narrowing only happens while the merge queue is on. |
| `full_on` | list of strings | not set | team | yes | Globs. A change to a matching file runs every check in full. |
| `ignore` | list of strings | not set | team | yes | Globs of files that reach no test, such as documentation. |
| `select` | list of tables | not set | team | yes | The `[[tests.select]]` entries below. |

No other key is allowed in `[tests]`.

### [[tests.select]]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `paths` | list of strings | not set | team | yes | Globs of the files this entry covers. Required. |
| `dotnet_filter` | string | not set | team | yes | A `dotnet test --filter` expression for those files. Letters, digits and `_ . ~ = ! & \| ( )` only. |
| `pytest` | list of strings | not set | team | yes | Relative test paths for those files. |
| `name` | string | not set | team | n/a | A label, used only in the message about a faulty entry. |

An entry needs `dotnet_filter`, `pytest` or both.

## [cards]

Rules applied when a card is filed.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `forbid_acceptance` | list of strings or tables | not set | team | yes | Checks that are refused when a card is filed or amended, such as an unfiltered full suite. See the note below and [Run fewer tests per card](../how-to/run-fewer-tests-per-card.md). |
| `overlap_warn` | int | `3` | team | n/a | Filing warns when a card's scope overlaps the scope of this many ready or claimed cards. `0` turns the warning off. See [Write a card](../how-to/write-a-card.md). |
| `max_questions` | int | `3` | team | yes | How many questions one card may stop on with `work ask`. Past it `work ask` is refused and the agent finishes with what it has. `0`: an agent cannot stop a card on a question. See [Answer a question from an agent](../how-to/answer-a-question.md). |
| `source_comment` | bool or table | `true` | team | yes | Whether, and in which words, the plain issue an epic was planned from (`work plan --from`) is told what became of it: once when the plan is filed, once when the work is done or cancelled. `false`: no comment. A table `{ planned = "...", done = "...", cancelled = "..." }` sets the text; `{epic}`, `{url}`, `{source}` and `{tree}` are filled in. See [Plan and approve work](../how-to/plan-and-approve-work.md#plan-from-a-plain-issue). |
| `max_correction_depth` | int | `4` | team | yes | How long a chain of automatic corrections may get. At the limit no further correction is filed and the card goes to the director's desk. `0`: no correction is filed automatically. See [Review and accept](../how-to/review-and-accept.md). |

No other key is allowed in `[cards]`.

**A `forbid_acceptance` rule.** A string is a command prefix. A table is
`{ cmd = "...", unless = ["..."] }`. The rule refuses a check when one of its commands (split at
`&&`, `||`, `;` and `|`) starts with the rule's words and has none of the `unless` options. `unless`
defaults to `["--filter"]`. Scheduled cards and the cards the merge queue files for a red main are
exempt.

```toml
[cards]
forbid_acceptance = ["dotnet test server", { cmd = "pytest", unless = ["-k", "--lf"] }]
```

## [notify]

Shown in use: [Get Discord notifications](../how-to/get-discord-notifications.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `discord_webhook_env` | string | not set | team | yes | Name of the environment variable that holds the Discord webhook URL on each machine. When absent, no notice is sent. The URL itself never goes in a settings file. |
| `events` | list of strings | `["blocked", "review", "approval", "backstop", "cap", "milestone", "mandate", "build", "quality", "digest", "owner", "stalled", "question"]` | team | yes | The kinds of notice to send. |
| `digest_at` | string | not set | team | yes | Local time, `"HH:MM"`, from which the daily digest is sent. When absent, no digest. |
| `discord_users` | table | not set | team | yes | Maps a GitHub login to a Discord user id (15 to 22 digits). A notice about a card that waits for a person mentions the people it waits for. |
| `stalled_after_minutes` | number | not set | team | yes | Send one `stalled` notice when no card has been able to move for this long. Must be above 0. When absent, none. |
| `worker_silent_minutes` | number | `30` | team | yes | Send one `stalled` notice when another machine's worker has not reported for this long. `0` or `false` turns it off. |

## [unity]

Shown in use: [Unity projects](../how-to/unity-projects.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `heavy_checks` | list of strings | not set | team | yes | Globs of check targets, commands or script names that start the Unity editor without showing it in the command. A matching check takes the machine's `unity` slot. |
| `library_cache` | string | not set | team | yes | Path of Unity's `Library` folder in the repo, relative to its root. When set, a run's first Unity-heavy work starts from this machine's cached copy. A card's `library_cache` wins. |
| `warm_worktrees` | int | `0` | both | yes | Number of reusable checkouts kept per repo, so `Library/` survives between runs. `0` turns it off. |
| `cache_server` | string | not set | team | yes | `"host:port"` of a Unity Accelerator, passed to Unity jobs and `work unity test`. |

## [update]

Shown in use: [Update Workcard](../how-to/update-workcard.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `source` | string | not set | both | yes | What `work update` installs, as a pip requirement, for example `"workcard[managed] @ git+https://github.com/acme/foreman"`. Automatic updates need a git URL. |
| `auto` | `"off"` \| `"idle"` \| `"drain"` | `"off"` | team | yes | Whether workers update themselves. `"idle"`: only when the worker has nothing to do. `"drain"`: the worker stops starting work, lets running work finish, then installs. |
| `stop_apps` | bool | `false` | team | yes | `false`: an automatic update waits until the apps that run `work mcp` are closed. `true`: it stops them. |
| `drain_minutes` | number | `90` | team | yes | How long a drain waits for running work. After that the worker claims again and drains again 30 minutes later. Must be above 0. |
| `quiet_hours` | list of strings | not set | team | yes | Local-time windows, `"HH:MM-HH:MM"`, in which no automatic update starts. A window may cross midnight. |
| `settle_minutes` | number | `20` | team | yes | How long the first updated machine must run healthy before the next one follows. |

A faulty `[update]` table turns automatic updates off; a running worker keeps the `[update]`
settings it had.

## [planner]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `rules_file` | string | not set | team | n/a | Path, in the code repo, of the team's own rules for writing cards. They are added to every planning prompt. At most 12,000 characters are read. See [Write a card](../how-to/write-a-card.md). |

## [forecast]

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `hours_per_day` | number | `8` | team | yes | Hours each agent slot is assumed to work per day in milestone forecasts. |

## [artifacts]

Where the files a run produces go: a job's output, and what an agent card's checks leave in the run's
artifacts folder (see [Publish what a check produces](../how-to/write-a-card.md#publish-what-a-check-produces)).
The table merges with the default key by key.

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `store` | `"none"` \| `"lan"` \| `"gh-release"` | `"none"` | team | yes | `"none"`: files stay on the worker and only their paths are reported. `"lan"`: copied to `path`. `"gh-release"`: uploaded to the release `fm-artifacts` of `repo`. |
| `path` | string | not set | both | yes | The shared folder for `store = "lan"`. Required for it. |
| `repo` | string | not set | team | yes | The `owner/repo` whose release holds the files for `store = "gh-release"`. Required for it. |
| `max_mb` | number | not set | team | yes | A file an agent card's checks produced that is larger than this many megabytes is not published. The result names it; the check does not fail because of it. Not set: no limit. Job files are not limited. |
| `max_run_mb` | number | not set | team | yes | The most megabytes one agent card run publishes. Files are taken in name order, and those past the limit are left out and named in the result. Not set: no limit. |
| `keep_days` | number | not set | team | yes | Days after a run that its stored files are removed, once the card is merged, done, cancelled or superseded. A card that is still open keeps its files. Applies to `lan` and `gh-release`; the worker does it every few hours, and `work gc` does it at once. Not set: files are kept for good. |

## [groups.\<name\>]

Shown in use: [Coordinate parallel work](../how-to/coordinate-parallel-work.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `shared` | bool | `false` | team | yes | `true`: cards in the group `<name>` may run at the same time. A group with no table lets one card run at a time. |

## [budgets.\<name\>]

A shared budget that cards reserve from with `reserves`. The short form `[budgets]` with
`<name> = <total>` is also read. Shown in use:
[Coordinate parallel work](../how-to/coordinate-parallel-work.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `total` | number | not set | team | yes | The whole budget. A card does not start while the reservations of live cards plus its own exceed it. When absent, the budget limits nothing. |
| `unit` | string | not set | team | yes | The word used for the unit in messages. When absent, the budget's name. |

## [[standing]]

One table per standing rule kept in `team.toml`. Rules added with `work rule add` are stored in the
control repo and not here. Shown in use:
[Coordinate parallel work](../how-to/coordinate-parallel-work.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `text` | string | not set | team | yes | The rule. Required. |
| `paths` | list of strings | not set | team | yes | Globs. The rule reaches only cards whose scope overlaps one of them. When empty, every card. |
| `teams` | list of strings | not set | team | yes | Team ids. The rule reaches only these teams' cards. When empty, every team. |
| `by` | string | `"team.toml"` | team | yes | Who made the rule, as `work rule list` shows it. |

## [[milestones]]

Shown in use: [Milestones, recipes and schedules](../how-to/milestones-recipes-schedules.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `name` | string | not set | team | yes | The milestone's name, as cards write it in `milestone`. Required. |
| `due` | string | not set | team | yes | Due date, `"YYYY-MM-DD"` (a TOML date also works). It wins over the due date of a GitHub milestone with the same name. |
| `freeze` | string | not set | team | yes | Freeze date, in the same form. From this date on, only P0 and `hotfix` cards of the milestone start. |

## [[schedules]]

One table per card that Workcard files by itself at a set time. The first worker to see the time
files the card and it is approved at once. Give `recipe` or `card`. Shown in use:
[Milestones, recipes and schedules](../how-to/milestones-recipes-schedules.md).

| Key | Type | Default | File | Reload | What it does |
|---|---|---|---|---|---|
| `name` | string | `"schedule"` | team | yes | The schedule's name. One card is filed per name and day. |
| `at` | string | `"00:00"` | team | yes | Local time, `"HH:MM"`, from which the card is filed. |
| `days` | string | `"daily"` | team | yes | `"daily"`, `"weekdays"`, `"weekends"`, or day names such as `"mon,wed,fri"`. |
| `repo` | string | not set | team | yes | The code repo to file in. Required when more than one repo is configured. |
| `recipe` | string | not set | team | yes | Name of the recipe to file. |
| `params` | table | not set | team | yes | Parameters for the recipe. |
| `card` | table | not set | team | yes | A whole card, with the fields of a card's YAML, filed when `recipe` is absent. |
| `title` | string | not set | team | yes | Title of the issue filed from `card`. When absent, the schedule's name and the date. |

## See also

- [Environment variables](environment-variables.md)
- [Card reference](card.md)
- [Command reference](cli.md)
- [Files](files.md)
- [Glossary](glossary.md)

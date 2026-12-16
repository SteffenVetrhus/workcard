# Run on cloud sessions

After this page, a worker hands cards to agent sessions that run in a vendor's cloud, so no machine of
yours runs the agent. One machine of yours still dispatches each card, waits for the result and runs the
checks itself.

## Before you start

- A machine with a running worker that stays on while its sessions run. It needs every tool the
  cards' checks and generate steps use, because it runs them.
- The code repo is on GitHub and the cloud service can reach it.
- You may change the team settings (`team.toml` in the control repo, opened with `work team edit`).

## 1. Choose a way

| Way | Adapter | Billed to | Runs unattended | Usage reported to Workcard |
|---|---|---|---|---|
| [A launcher command](#way-1-a-launcher-command) | `kind = "cloud"` with `command` and `args` | Whatever the command's own login bills. For `claude --cloud`, the claude.ai plan | Not with `claude --cloud` (see below) | No |
| [A Claude Code routine](#way-2-a-claude-code-routine-with-an-api-trigger) | `kind = "cloud"` with `routine` | The claude.ai plan | Yes | No |
| [Managed Agents](#way-3-claude-managed-agents) | `kind = "managed"` | An Anthropic API key | Yes | Tokens and dollars |

Configure one of them in step 2, then continue with step 3.

## 2. Configure the adapter

### Way 1: a launcher command

The worker runs a command that starts a session for the repository and branch of the current folder.
The command must return once the session exists.

```toml
[adapters.claude-cloud]
kind = "cloud"
command = "claude"
args = ["--cloud", "{instruction}"]
family = "claude"
poll_seconds = 30
```

> **Launcher caveat.** `claude --cloud` (observed with Claude Code CLI 2.1.318) refuses to run without
> an interactive terminal ("--cloud requires an interactive terminal") and needs a claude.ai login, so
> a worker cannot start it. Use a routine (way 2) for unattended work. The rest of the protocol does
> not depend on the launcher: any command that starts a session on the current repository and branch
> can be used in `args`.

| Key in `[adapters.<name>]` | Default | Meaning |
|---|---|---|
| `kind` | (required) | `"cloud"` |
| `command` | `"claude"` | The program to start. It must be on `PATH`. |
| `args` | `["--cloud", "{instruction}"]` | Its arguments. Placeholders: `{instruction}` (one sentence that tells the session to read `.foreman-task.md` and how to finish), `{branch}` (the handoff branch), `{repo}` (`owner/name`), `{run_id}`. |
| `family` | the file name of `command` without its extension | `"claude"` or `"codex"`: cards with that `requires.agent` may use the vendor. Any other value means only cards that name the vendor itself, or `any`. |
| `poll_seconds` | `30` | Seconds between looks at GitHub for the result. |
| `full_fetch_every` | `4` | Every this many polls the worker searches all branches, not only the handoff branch. |
| `caps` | `["git", "python", "node", "os-linux"]` | What the sandbox has (see [What a cloud session may take](#what-a-cloud-session-may-take)). A list here replaces the default. |
| `env_from` | none | Variables to pass to the command, as `{ CHILD_VARIABLE = "MACHINE_VARIABLE" }`. |
| `slot` | `cloud` pool | A slot pool of its own (see [Pay with API credits](pay-with-api-credits.md)). |

The command also receives `WORKCARD_RUN_ID`, `WORKCARD_HANDOFF`, `WORKCARD_REPO`, `WORKCARD_HOME` and
`WORKCARD_RUN_DIR` in its environment, and starts in the card's worktree on the handoff branch. If its
output contains a `https://claude.ai/code/...` link or a `session_...` id, Workcard records it as the
session.

The dispatching machine must have: the command on `PATH`, logged in.

### Way 2: a Claude Code routine with an API trigger

A routine is started by an HTTP call, so it needs no terminal and no CLI on the machine.

1. At <https://claude.ai/code/routines>, create a routine for the code repo. Saved prompt:
   *"You are a Workcard worker session. Follow the instructions in the routine fire payload exactly."*
2. Add an **API trigger** to the routine and copy its token. It is shown once.
3. On the dispatching machine, set the token as a user environment variable, for example
   `WORKCARD_ROUTINE_TOKEN`. It never goes into a settings file, and Workcard redacts it in logs. Only
   the worker reads it: local agents, checks and jobs on that machine are started without it.
4. In `team.toml`:

   ```toml
   [adapters.claude-routine]
   kind = "cloud"
   routine = "trig_..."
   token_env = "WORKCARD_ROUTINE_TOKEN"
   ```

| Key in `[adapters.<name>]` | Default | Meaning |
|---|---|---|
| `kind` | (required) | `"cloud"` |
| `routine` | (required) | The id of the API trigger. Setting it selects this way; `command` and `args` are then unused. |
| `token_env` | `"WORKCARD_ROUTINE_TOKEN"` | Name of the machine variable that holds the trigger token. |
| `family` | `"claude"` | As in way 1. |
| `full_fetch_every` | `1` | Routine sessions push to a branch of their own, so every poll searches all branches. |
| `api_base` | `"https://api.anthropic.com"` | Where the trigger is fired. |
| `api_version` | `"2026-10-21"` | Sent as the `anthropic-version` header. |
| `poll_seconds`, `caps`, `slot` | as in way 1 | |

Each run fires the trigger with a text made for that card: fetch and check out the handoff branch, read
the brief, push the result. A routine session starts on the default branch and may push to a
`claude/...` branch of its own. The worker searches every branch for the done marker and accepts only a
result that builds on the brief commit.

A fire that returns `429` is retried after the `Retry-After` time (5 minutes at most), and `502`,
`503`, `504` and network errors after a short wait: three tries in all. After that the run is blocked,
and the reason names the HTTP status. The service limits fires to 30 an hour per routine and 100 an
hour per account; create a second routine, as a second vendor, for more.

The dispatching machine must have: the token variable. No CLI is needed.

### Way 3: Claude Managed Agents

Anthropic runs the agent and its sandbox, and bills an API key. The session is created with the
repository mounted at the handoff branch.

1. Install the SDK into the Python environment that runs `work`, by installing Workcard with its
   `managed` extra (`pip install "workcard[managed]"`; see [Update Workcard](update-workcard.md) for
   keeping the extra across updates).
2. On the dispatching machine, set two user environment variables:
   - `WORKCARD_CLAUDE_API_KEY`: an Anthropic API key made for Workcard, with a spend limit in the
     Console.
   - `WORKCARD_MANAGED_GITHUB_TOKEN`: a fine-grained GitHub token for this code repo only, with
     Contents: read and write.
3. In `team.toml`:

   ```toml
   [adapters.claude-managed]
   kind = "managed"
   api_key_env = "WORKCARD_CLAUDE_API_KEY"
   github_token_env = "WORKCARD_MANAGED_GITHUB_TOKEN"
   model = "claude-opus-5-5"
   session_budget_usd = 5

   [monthly_usd]
   claude-managed = 190
   ```

| Key in `[adapters.<name>]` | Default | Meaning |
|---|---|---|
| `kind` | (required) | `"managed"` |
| `api_key_env` | `"WORKCARD_CLAUDE_API_KEY"` | Name of the machine variable that holds the API key. |
| `github_token_env` | `"WORKCARD_MANAGED_GITHUB_TOKEN"` | Name of the machine variable that holds the GitHub token. |
| `model` | `"claude-opus-5-5"` | The model of the agent Workcard creates. |
| `session_budget_usd` | `5` | A spend limit per session at list price, enforced by the platform. |
| `agent_id`, `environment_id` | created once | Use an agent and an environment you made yourself. |
| `poll_seconds` | `30` | Seconds between looks at the session's status and at GitHub. |
| `full_fetch_every` | `4` | As in way 1. |
| `caps`, `slot` | as in way 1 | |

A Managed Agents vendor always counts as family `claude`.

What this way adds to the other two:

- **Cost is measured.** At every poll the worker records the session's tokens and its list cost. The
  cost is summed per vendor for the month across machines, so a `[monthly_usd]` cap works and
  `work stats` shows it. `session_budget_usd` stops one runaway session. The Console spend limit stays
  the hard stop.
- **Status is watched.** A session that finishes its turn without the done marker, reaches its budget,
  runs out of retries, refuses or is terminated blocks the card at once, with that as the reason.
- **Tool calls that wait for approval are denied**, because nobody watches an unattended run.
- **The agent has no web access.** Workcard creates the agent with web fetch and web search off, and
  the environment with limited networking that allows package managers.
- **Leads and reviewers can run there.** A `managed` vendor can be a team's lead or a review role: it
  gets a read-only session on the repository. A `kind = "cloud"` vendor cannot.

Workcard creates the agent and the environment once and stores their ids in `managed-agents.json` in the
Workcard home. With both `agent_id` and `environment_id` set, nothing is stored. Sessions are left in
place for review in the Console; Workcard never archives or deletes them.

Workcard sends the GitHub token to the Managed Agents API as the repository's authorisation token.
According to the platform, its git proxy uses the token and the token does not enter the sandbox. The
repository is addressed as `https://github.com/<owner>/<name>`.

The dispatching machine must have: both variables and the `anthropic` package. No CLI is needed. Only
the worker reads the two variables: local agents, checks and jobs on that machine are started without
them.

## 3. Add the vendor on the dispatching machine

1. In `worker.toml` in the Workcard home, add the adapter's name to `vendors`:

   ```toml
   vendors = ["claude", "codex", "claude-routine"]
   ```

   `work setup` does not add it: it only adds the CLIs it detects, `claude` and `codex`. A later
   `work setup` keeps the entry.

2. Optional: set how many sessions the machine may wait for at once. Cloud runs take `cloud` slots,
   never the machine's `agent` slots.

   ```toml
   [slots]
   cloud = 4
   ```

   `4` is the default.

3. Restart the worker if you set a new environment variable, then check:

   ```bash
   work doctor -v
   ```

   A routine whose token is set, and a Managed Agents vendor whose SDK is missing, read:

   ```text
    [ok]   vendor claude-routine  routine trig_example (cloud, plan-billed)
    [FAIL] vendor claude-managed  the anthropic package is not installed
                             fix: pip install "workcard[managed]"
   ```

   A missing variable reads:

   ```text
    [FAIL] vendor claude-routine  env var WORKCARD_ROUTINE_TOKEN not set (value never shown)
                             fix: set the routine's API trigger token as a user environment variable, then restart the worker
   ```

A card reaches the vendor when its `requires.agent` is `any`, the vendor's family or the vendor's own
name, and the sandbox has what the card needs. To send cards there first, put the vendor first in
`prefer` in `team.toml`.

## How a cloud run works

```mermaid
sequenceDiagram
    participant W as Worker on your machine
    participant G as GitHub
    participant S as Cloud session
    W->>G: push the handoff branch with .foreman-task.md
    W->>S: start the session
    S->>G: push the work, last commit ends with Foreman-Done
    W->>G: fetch and find the marked commit
    W->>W: generate, commit once, run the checks
```

1. The worker claims the card and creates the handoff branch `fm/<owner>/<repo>/<n>/g<generation>-agent`.
   It commits the brief there as `.foreman-task.md` and pushes. The brief never goes through a command
   line, so its length is not limited.
2. The worker starts the session. When the start returns a session link or id, the worker posts it on
   the issue.
3. The session works and pushes. Its last commit message ends with a summary paragraph and the line
   `Foreman-Done: <run id>`. If it cannot finish, it pushes what it has and ends the message with the
   reason and `Foreman-Blocked: <run id>`.
4. The worker polls GitHub. It looks on the handoff branch, and at intervals on every branch, for a
   commit that carries a marker and builds on the brief commit.
5. On the done marker, the worker takes that tree without the brief, runs the generate steps, commits
   once and runs the checks itself, exactly as for a local agent. What the session says about its own
   checks is never evidence. The vendor's own trailers (`Co-Authored-By`, `Claude-Session`) are not
   carried into the worker's commit.
6. The card is blocked, and nothing is verified, when the session reports blocked, the start fails, or
   no done marker arrives in time. Partial work stays on the handoff branch.

The worker keeps the card's claim for the whole wait. If the machine sleeps or the worker stops for
longer than the claim lasts (top-level `lease_ttl_seconds`, default 600), the card returns to the queue
and starts again as a new generation.

## What a cloud session may take

A cloud sandbox is taken to have the capabilities `git`, `python`, `node` and `os-linux`, unless the
adapter says otherwise:

```toml
[adapters.claude-managed]
caps = ["git", "python", "node", "os-linux", "dotnet"]
```

A card is offered to a cloud vendor only when the sandbox has:

- every entry of the card's `requires.caps`, and
- what the card's checks start: `dotnet`, `docker`, `make`, `pwsh` (a check that starts `pwsh` or a
  `.ps1` script), `os-windows` (a check that starts `powershell` or `cmd`), and `unity` for a
  Unity-heavy check.

Other cards stay with local agents, which have the real tools. The reason reads
`<vendor>'s sandbox lacks <caps> (it declares <caps>; set [adapters.<vendor>] caps to change that)`.

The generate steps (the card's `generate`, or `[defaults] generate` in `team.toml`) do not count for
the sandbox, because the worker runs them on its own machine after the session returns. They do count
for the dispatching machine: it must have the tools of the checks and of the generate steps. If it does
not, the reason reads
`<vendor>'s run is verified on <host>, which lacks <caps> (needed by the card's checks or the generate steps)`.

One card can keep away from the cloud:

```yaml
requires:
  host: [WIN-1]
  exclude_vendors: [cloud]
```

- `requires.host` (names or globs) lets only those machines claim the card. A cloud vendor does not
  take a card with `requires.host`, unless `requires.agent` is that vendor's own name.
- `requires.exclude_vendors` lists vendors that never get the card. `cloud` stands for every cloud
  vendor, of either kind.

## Limits

| | `kind = "cloud"` (launcher or routine) | `kind = "managed"` |
|---|---|---|
| Time limit | Budget minutes x `backstop_factor`, plus `backstop_grace_seconds`. Then the worker stops waiting and the card is blocked. | The same, and a session that ends or fails earlier is noticed at once. |
| `backstop_factor = 0` | Does not disable the limit: a factor of 3 is used. | The same. |
| What happens to the session | Nothing. The worker stops waiting; the session may go on, and its later pushes stay on its branch. | The same. `session_budget_usd` limits what it can still spend. |
| Usage | Not reported. Tokens and cost are recorded as unknown, never as 0. | Tokens and list cost are recorded. |
| With a `[daily_tokens]` or `[monthly_usd]` cap on the vendor | The vendor is not used, because Workcard cannot measure it against the cap. | The vendor is used until the cap is reached. |
| Shown as | `plan` | Billed dollars |

`backstop_factor` (default `3.0`) and `backstop_grace_seconds` (default `300`) are top-level settings.
With the defaults, a card with a 20-minute budget waits 65 minutes.

Two more:

- **The checks still need a machine.** The dispatching machine runs them. With checks that run on any
  OS it can be a Linux machine. Cards that need the Unity editor stay on machines that have it, through
  `requires.caps`.
- **Load.** A busy CPU on the dispatching machine does not hold back cloud runs. Low memory or low disk
  space does, because each run needs a worktree and its checks there.

## See also

- [Pay with API credits](pay-with-api-credits.md): the API key, spending caps and slot pools.
- [How money is shown](../explanation/money.md): why a cloud session reads `plan` and Managed Agents
  read as dollars.
- [Add an agent CLI](add-an-agent-cli.md): the other adapter kinds, `prefer` and routing.
- [Verification](../explanation/verification.md): what the worker does with a result.
- [Configuration reference](../reference/configuration.md): every setting and its default.

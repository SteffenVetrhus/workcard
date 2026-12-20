# Environment variables

After this page you can look up every environment variable `work` reads, every variable Workcard sets
for the agents, checks and jobs it starts, and which secrets it removes from them. Settings files
are covered in the [configuration reference](configuration.md).

Every `WORKCARD_` variable on this page is also read under its first name, with `FOREMAN_` in place of
`WORKCARD_` (`FOREMAN_HOME`, `FOREMAN_USER`, `FOREMAN_CLAUDE_API_KEY`, ...), when the `WORKCARD_` one is not set. A
machine set up before the rename needs no change. Where Workcard sets a variable for a process it starts, it sets
both names.

## Variables `work` reads

| Variable | Read by / set for | What it does |
|---|---|---|
| `WORKCARD_HOME` | Every command and the worker | The [Workcard home](glossary.md). When absent, `~/.workcard`, or `~/.foreman` when only that one exists. `work --home <folder>` sets it for one command. When it is set while `work integrate` or `work setup` registers the MCP server with Claude Code or Codex, the registration carries the same value. |
| `WORKCARD_USER` | `work whoami` and the commands that check who you are | The GitHub login of the person at this machine, for the people rules (approve, retry, cancel, change settings). When absent, Workcard asks `gh api user` and remembers the answer for 12 hours. `work accept` ignores it on a GitHub queue and uses the logged-in GitHub account; on the offline file queue it uses `WORKCARD_USER`, else the operating-system user. |
| `WORKCARD_PLAIN`, `FM_PLAIN`, `NO_COLOR` | Every command | Set to any value: no colour, and ASCII symbols in place of Unicode ones. `work --plain` does the same for one command. The step lines of `work update --follow` on Linux and macOS obey `FM_PLAIN` and `NO_COLOR`, not `WORKCARD_PLAIN`. |
| `TERM` | Every command | `dumb` turns colour off, like `WORKCARD_PLAIN`. |
| `COLORTERM`, `WT_SESSION` | Every command | Used only to choose between 256 colours and full colour on a terminal. |
| `WORKCARD_WIDTH` | Commands that print rows | The width, in columns, that rows are cut to; the minimum is 20. When absent: the terminal's width less one on a terminal, and no limit when the output is piped. |
| `WORKCARD_VERBOSE` | Every command | Set to any value: progress notes such as `waiting for the control repo...` are also printed when the output is piped. `-v` on a command does the same. |
| `WORKCARD_NO_TOOL_DETECT` | The worker and every command that uses tools | Set to any value: Workcard uses only the `[tools]` table of `worker.toml` and does not look for installed Blender and Unity versions. |
| `VISUAL`, `EDITOR` | `work team edit` | The editor to open `team.toml` in: `VISUAL`, else `EDITOR`, else `notepad` on Windows and `nano` elsewhere. One program name or path, no arguments. See [Editing settings](configuration.md#editing-settings). |
| `CLAUDE_CONFIG_DIR` | `work integrate`, `work setup` | The Claude Code folder that receives the Workcard skill and slash commands. When absent, `~/.claude`. |
| `CODEX_HOME` | `work integrate`, `work setup`, `work doctor` | The Codex folder that receives the skill, the prompts and the MCP server entry in `config.toml`. When absent, `~/.codex`. `work doctor` reads `sandbox_mode` from the same `config.toml`. |
| `BLENDER` | The worker | When it is already set in the worker's environment, Workcard passes it on unchanged and does not set its own value (see the next table). |
| `ANTHROPIC_API_KEY` | `work doctor` | `work doctor` warns when it is set: Workcard removes it from subscription runs, but other tools on the machine would bill the API account. |
| `WORKCARD_RUN_DIR`, `WORKCARD_RUN_ID`, `WORKCARD_HANDOFF`, `WORKCARD_SESSION`, `WORKCARD_SESSION_ID` | `work mcp`, and the commands agents call inside a run | Run markers. `WORKCARD_RUN_DIR` tells `work budget`, `work checkpoint`, `work note` and `work done` which run they belong to. When any of the five is set, the MCP tool `foreman_verdict` treats the caller as an agent inside a run and never records a person's review. If one is set in your own shell by accident, unset it. |
| `ProgramFiles`, `ProgramFiles(x86)` | Tool detection on Windows | Where Workcard looks for Blender and Unity Hub editors. |
| `OneDrive`, `OneDriveCommercial`, `OneDriveConsumer` | `work setup`, `work doctor` | Used to tell whether the Workcard home is inside a synced folder. `work setup` refuses such a home, because sync tools corrupt git worktrees. |
| `APPDATA`, `LOCALAPPDATA` | `work doctor` on Windows | Used by the checks for the Codex sandbox and for copies of Workcard inside a packaged (MSIX) app's private storage. |
| `USERNAME`, `USERDOMAIN` | `work worker install` on Windows | The account the Task Scheduler task runs as. |
| `PATH` | The worker | Handed to the install script of an automatic update on Windows, and extended for agents (see the next table). |
| `PYTHONUTF8` | Python, on Windows | Not a Workcard variable. On Windows, `work` output that is piped or redirected is encoded in the system code page (cp1252 on most Western systems), and `work` prints `?` for a character that code page lacks. Set `PYTHONUTF8=1` to get UTF-8 output. |
| `INVOCATION_ID` | The worker on Linux | Set by systemd. When present, an automatic update starts its install script with `systemd-run`, outside the worker's service. |

`WORKCARD_UPDATING` and `WORKCARD_NO_VENDOR_CLI` are internal: the update script sets the first for
its own `work` commands, and the tests set the second. Do not set them.

### Variables named in settings

These hold secrets. A settings file holds only the name of the variable; you choose the name and set
the variable on each machine that needs it. A vendor whose variable is missing is unavailable on
that machine, and `work doctor` names the variable without showing its value.

| Variable | Read by / set for | What it does |
|---|---|---|
| The source names in `[adapters.<name>] env_from` | The worker, `work plan` | Each holds a secret that the vendor's agent process receives under another name, for example an API key passed on as `ANTHROPIC_API_KEY`. No default; the generated `team.toml` suggests `WORKCARD_CLAUDE_API_KEY`. |
| The name in `[adapters.<name>] api_key_env` | The worker (kind `managed`) | The API key for Managed Agents. Default name: `WORKCARD_CLAUDE_API_KEY`. |
| The name in `[adapters.<name>] github_token_env` | The worker (kind `managed`) | A GitHub token the managed session uses to read and push the repo. Default name: `WORKCARD_MANAGED_GITHUB_TOKEN`. |
| The name in `[adapters.<name>] token_env` | The worker (kind `cloud` with `routine`) | The routine's API trigger token. Default name: `WORKCARD_ROUTINE_TOKEN`. |
| The name in `[notify] discord_webhook_env` | The worker, `work notify test`, `work doctor` | The Discord webhook URL. No default; without the setting no notice is sent. It is read each time a notice is sent, and on Windows also from the User and then the Machine variables in the registry, so a variable set after the worker started works without a restart. |

The worker reads the other variables from its own process environment. After you set one, restart
the worker.

> **Windows.** A worker that Task Scheduler starts at logon keeps the environment of that logon. A
> variable you set afterwards reaches it only after you log off and on again.

## Variables Workcard sets

| Variable | Read by / set for | What it does |
|---|---|---|
| `WORKCARD_RUN_DIR` | Every agent session Workcard starts on a machine: builds, lead and role reviews, triage, the automatic director, and the command that starts a `cloud` session. Also a card's checks, generate steps and jobs | The run folder, which holds the run's `card.json` and its ledger. |
| `PATH` | The same sessions | The folder of the Python that runs Workcard is put first, so the agent can start `work`. |
| The target names in `env_from` | The vendor's agent sessions | Each is set from its source variable, for example `ANTHROPIC_API_KEY` from `WORKCARD_CLAUDE_API_KEY`. |
| `WORKCARD_RUN_MARK` | A card's build agent, its checks, generate steps and jobs | `<Workcard home>\|<run id>`. Every process a run starts inherits it, so the worker can find and stop what a run left behind. |
| `BLENDER` | A card's build agent, checks, generate steps and jobs | The path of Blender from `[tools]` or from detection, so a repository's scripts need not assume an install folder. Not set when the worker's environment already has it or no usable Blender is known. |
| `WORKCARD_UNITY_SLOT` | A Unity-heavy check or a Unity job | `1` while the worker holds the machine's Unity slot for it. `work unity test` inside such a check then runs at once and does not wait for the slot a second time. |
| `WORKCARD_CARD`, `WORKCARD_NUMBER`, `WORKCARD_REPO`, `WORKCARD_BRANCH`, `WORKCARD_GENERATION`, `WORKCARD_RUN_ID`, `WORKCARD_BASE_SHA`, `WORKCARD_TESTED_SHA` | A card's checks, generate steps and jobs, its build agent, and the command that starts a `cloud` session | The card's context. See [The card's context](#the-cards-context) for the values and for where each one is set. |
| `WORKCARD_HANDOFF` | The command that starts a `cloud` session | The name of the handoff branch the session works on. |
| `WORKCARD_HOME` | The command that starts a `cloud` session; the update script | The Workcard home of the worker. |
| `WORKCARD_SESSION`, `WORKCARD_SESSION_ID` | The worker's own record of a cloud run | The URL or id of the cloud session, kept by the worker once the session exists. Workcard does not pass them to another process. |
| `GIT_TERMINAL_PROMPT`, `GCM_INTERACTIVE`, `GH_PROMPT_DISABLED` | Workcard's own `git` and `gh` commands | Set to `0`, `never` and `1`, so git, the credential manager and `gh` never wait for a person. |

### The card's context

A check, a generate step, a job and the build agent can read which card they work for. A check that
writes a report per card, or tags an upload with the card number, reads these and does not guess from
the branch name.

| Variable | Value |
|---|---|
| `WORKCARD_CARD` | The card, as `owner/repo#n`. |
| `WORKCARD_NUMBER` | The card's number, `n`. |
| `WORKCARD_REPO` | The code repo, as `owner/repo`. |
| `WORKCARD_BRANCH` | The branch of this generation, `fm/<owner>/<repo>/<n>/g<generation>`. |
| `WORKCARD_GENERATION` | The generation of the card this run is. |
| `WORKCARD_RUN_ID` | The id of the run. |
| `WORKCARD_BASE_SHA` | The commit the run started from. |
| `WORKCARD_TESTED_SHA` | The commit being checked. |
| `WORKCARD_RUN_DIR` | The run folder. |

Checks run in four places, and not every variable exists in each. A variable that is not set is
absent, not empty.

| Where | Set | Not set |
|---|---|---|
| A card's run: the checks on the commit the worker made | All nine. | |
| A card's run: generate steps and jobs | All but one. | `WORKCARD_TESTED_SHA`: the commit does not exist yet. |
| The pre-flight: the checks and generate steps on the untouched base | All nine. `WORKCARD_TESTED_SHA` equals `WORKCARD_BASE_SHA`. | |
| The [merge queue](../how-to/enable-the-merge-queue.md): the card's checks on the merged result | `WORKCARD_CARD`, `WORKCARD_NUMBER`, `WORKCARD_REPO`, and for the checks `WORKCARD_TESTED_SHA`, the merged commit. | `WORKCARD_BRANCH`, `WORKCARD_GENERATION`, `WORKCARD_RUN_ID`, `WORKCARD_BASE_SHA`, `WORKCARD_RUN_DIR`: the merge queue has no run. |
| The build agent's session | All but one. | `WORKCARD_TESTED_SHA`. |

A check that also runs in the merge queue must not require the variables of a run. For example, a
check that writes into `WORKCARD_RUN_DIR` writes into a temporary folder when the variable is absent.

Workcard sets these after it has removed the secrets, and removes every one it does not set. A variable
of the same name on the machine never reaches a check. None of them is a secret.

## Variables Workcard removes

Names are compared without regard to case. The values of these variables are also replaced by `***`
in logs and comments.

| Variable | Read by / set for | What it does |
|---|---|---|
| `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` | Removed from agents, checks and jobs | The worker pushes and opens pull requests itself, so no run gets a GitHub token. |
| `ANTHROPIC_API_KEY` | Removed from agents, checks and jobs | It would switch `claude` from the subscription to API billing. An agent gets it only when its adapter's `env_from` sets it on purpose. |
| `OPENAI_API_KEY`, `CODEX_API_KEY` | Removed from checks and jobs, and from every agent that is not of kind `codex` | A `codex` agent keeps them, so Codex can run on an API key. Another agent gets one only when its adapter's `env_from` sets it. |
| Every source variable in any adapter's `env_from` | Removed from agents, checks and jobs | No vendor sees another vendor's key, and its own key reaches it only under the target name. |
| The `[notify] discord_webhook_env` variable | Removed from agents, checks and jobs | The webhook URL is a secret. |
| Every `token_env`, `api_key_env` and `github_token_env` variable | Removed from agents, checks and jobs | The worker reads them itself, to fire a routine or start a Managed Agents session; no agent process needs them. Also removed: `WORKCARD_CLAUDE_API_KEY` and `WORKCARD_MANAGED_GITHUB_TOKEN` when any adapter is of kind `managed`, and `WORKCARD_ROUTINE_TOKEN` when a `routine` adapter names no `token_env`. |

Checks, generate steps and jobs run code that an agent may have written, which is why they get none
of these. The same rule covers the checks the merge queue runs.

## See also

- [Configuration reference](configuration.md)
- [Command reference](cli.md)
- [Security](../explanation/security.md)
- [Pay with API credits](../how-to/pay-with-api-credits.md)
- [Get Discord notifications](../how-to/get-discord-notifications.md)

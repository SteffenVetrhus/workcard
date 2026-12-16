# Add an agent CLI

After this page, another agent CLI runs cards as a [vendor](../reference/glossary.md) beside Claude Code
and Codex, and you can decide which cards go to which vendor.

## Before you start

- The CLI is installed on at least one machine with a running worker, and it can run without asking
  questions: it takes one prompt, works in the current folder and exits.
- You know how the CLI takes its prompt (stdin, a file or an argument) and which flags make it run
  unattended.

## How each kind of vendor is started

A vendor is a name in `vendors` in a machine's `worker.toml`. Its adapter table, `[adapters.<name>]`
in `team.toml` or `worker.toml`, says what kind it is. `claude` and `codex` need no table. Every agent
starts in the card's worktree.

| Kind | Command the worker runs | Default `args` | The prompt | Usage Workcard reads | Budget warnings during the run |
|---|---|---|---|---|---|
| `claude` | `claude -p --output-format stream-json --verbose <args> --settings <file>` | `["--permission-mode", "acceptEdits"]` | stdin | Tool calls, tokens, dollars, files | Hooks that Workcard writes to `.claude/settings.local.json` in the worktree |
| `codex` | `codex exec --json <args> -` | `["--sandbox", "workspace-write"]` | stdin | Tool calls, tokens, files. No dollars | None reach the agent; they are recorded, and the agent can run `work budget` |
| `generic` | `<command> <args>` | `[]` | stdin, a file or an argument | Nothing. With `output = "stream-json"`: tokens, and tool calls and dollars when the CLI reports them | The agent can run `work budget` |
| `cloud`, `managed` | See [Run on cloud sessions](run-on-cloud-sessions.md) | | | | |

Keys every local adapter reads:

| Key in `[adapters.<name>]` | Meaning |
|---|---|
| `kind` | `claude`, `codex`, `generic`, `cloud` or `managed`. Default: the vendor's name, when that is one of the five. |
| `command` | The program. Default `claude` or `codex` for those kinds. A `generic` adapter must set it. |
| `args` | Arguments. A list here replaces the default list. |
| `env_from` | Secrets to pass, as `{ CHILD_VARIABLE = "MACHINE_VARIABLE" }` (see [Pay with API credits](pay-with-api-credits.md)). It is the only way a key reaches the agent: Workcard removes every other secret variable it knows of from the agent's environment (see [Security](../explanation/security.md#which-secrets-go-where)). |
| `slot` | A slot pool of its own (same page). |
| `allow` (`claude` only) | Command prefixes every run may use besides its own checks, for example `["dotnet test:*"]`. |
| `prompt`, `output` (`generic` only) | See below. |

A machine's `worker.toml` overrides `team.toml` key by key inside one adapter table.

## Add a CLI with a generic adapter

1. Find out how the CLI takes its prompt, and set `prompt` to match.

   | `prompt =` | The CLI gets | Placeholder in `args` |
   |---|---|---|
   | `"stdin"` (default) | the prompt on stdin | none |
   | `"file"` | the path of `PROMPT.md` in the run folder, which holds the prompt | `{prompt_file}` |
   | `"arg"` | the prompt text as one argument | `{prompt}` |

   When `args` does not contain the placeholder of the chosen mode, the value is appended as the last
   argument. Both placeholders work in any mode.

   Some CLIs take the prompt as an argument and never read stdin. With the default `prompt = "stdin"`,
   such a CLI closes its stdin without reading. The run does not crash: its output is still logged, and
   if it changed nothing the run ends as `blocked: tooling`, which does not count toward the card's
   attempts. The reason names the fix: set `prompt = "file"` or `prompt = "arg"`.

   Use `"file"` on Windows. Briefs are long, and the Windows command line stops near 32,000 characters.
   As a safeguard, a prompt longer than 20,000 characters is never put on a command line: Workcard
   writes it to `PROMPT.md` and passes one sentence in its place, which names the file and tells the
   agent to read all of it first.

2. If the CLI can print JSONL events, set `output = "stream-json"` and put the CLI's own flag for that
   output in `args`. Without it, Workcard only logs the output and the run's usage is unknown. With it,
   Workcard reads from the events:

   - **Tokens:** the `usage` or `stats` of the `result` event as the run's total. Before that event
     arrives, the `usage` of other events is kept as a running sum.
   - **Dollars:** `total_cost_usd` or `cost_usd` on the `result` event, when the CLI reports them.
   - **Tool calls:** `tool_use` and `tool_call` events, and `tool_use` blocks inside a message.
   - **The final answer:** the `result` event's `result`, `response` or `text`.
   - **The model:** from an `init` event.

   Two envelopes are read: `{"type": "result", ...}` and `{"event": "result", "result": {...}}`
   (the form Antigravity's `agy` prints). Lines that are not JSON and event shapes Workcard does not
   know are ignored, so a CLI that changes its events loses numbers, never a run.

3. On the machine that has the CLI, add the vendor to `worker.toml` in the Workcard home. Add its name
   to the existing `vendors` line:

   ```toml
   vendors = ["claude", "codex", "othercli"]
   ```

   and add the adapter table at the end of the file. This CLI takes its prompt after `-p` and never
   reads stdin, so the argument points at the prompt file:

   ```toml
   [adapters.othercli]
   kind = "generic"
   command = "othercli"
   prompt = "file"
   args = ["-p", "Your task is in the file {prompt_file}. Read all of it first, then do exactly what it says.",
           "--output-format", "stream-json"]
   output = "stream-json"
   ```

   `command` is a program on `PATH` or a full path. On Windows, write a path with forward slashes or
   in single quotes (`'C:\Tools\othercli\othercli.exe'`). Add the CLI's flag for running without
   permission prompts to `args`. Such a flag lets the agent run any command with your user's rights;
   the worker still runs the checks, commits and pushes itself. For short prompts, `prompt = "arg"`
   with `"-p", "{prompt}"` also works.

   The table can live in `team.toml` instead when several machines have the CLI.

4. The worker reads the change on its next pass, with no restart. Check the machine:

   ```bash
   work doctor
   ```

   A wrong command is reported as `vendor othercli` with `` `othercli` not on PATH ``. A name with
   no usable `kind` is reported with `unknown agent adapter 'othercli'`.

5. Send a card to it. A card reaches the vendor with `requires.agent: othercli`, or with `any`
   (the default), where `prefer` orders the choice.

> **A later `work setup` keeps this.** It leaves the `[adapters.othercli]` table and the entry in
> `vendors` as they are. It adds `claude` or `codex` to `vendors` when that CLI is installed and not
> listed. See [Run `work setup` again](add-a-machine.md#run-work-setup-again).

Limits of a generic vendor:

- It counts as reporting tokens only with `output = "stream-json"`. Without that setting a
  `[daily_tokens]` or `[monthly_usd]` cap keeps the vendor unused, because it cannot be measured
  against the cap.
- With `output = "stream-json"`, a `[monthly_usd]` cap works once one run of the vendor has reported
  dollars (a `total_cost_usd` or `cost_usd` above zero on its `result` event). The worker finds that
  in the spend records of the control repo, from any month and any machine. Until then the vendor
  takes no cards while the cap is set. A card that waits for it gets this reason, which `work why -v`
  prints in full:

  ```text
  othercli is not used: it has a [monthly_usd] cap in team.toml, and no run of othercli has reported a dollar figure yet, so Workcard cannot tell whether the cap would hold. Remove [monthly_usd] othercli (`work team edit`) until one card has run on othercli, then set it again; or cap [daily_tokens] othercli instead.
  ```

  `work doctor` shows where a vendor stands: its `billing` line says `reports a cost when its events
  carry one: none seen yet` or `...: seen`, and with a `[monthly_usd]` cap and none seen it warns
  that the vendor is not used, with the same two ways on.

  So let one card run on the vendor before you set the cap. A worker that has already refused the
  vendor looks at the records again within a minute. For a CLI that reports no dollars, or reports
  zero, cap `[daily_tokens]` instead. Workcard cannot tell a CLI that stopped reporting dollars from
  one that costs nothing: a run without a cost adds nothing to the month's sum, as for any vendor.
- Workcard shows it as `plan` usage unless `[billing]` says otherwise
  (see [How money is shown](../explanation/money.md)).

An adapter can also be written in Python: a class registered in the `workcard.adapters` entry-point
group under the vendor's name.

## Route cards to another vendor

Which vendors may take a card is decided by the card's `requires.agent` (default `any`):

| `requires.agent` | Vendors that may take the card |
|---|---|
| `any` | Every vendor on the machine. |
| `claude` or `codex` | Every vendor of that family: the kind of the adapter, so `claude-api` is `claude`. A cloud vendor with that `family` belongs too. |
| another name | The vendor with that name. |
| `human` | None. |

Among those, `prefer` in `team.toml` sets the order. A card that names one agent is never offered to
another vendor, even when `prefer` lists that vendor first.

To let cards that name an agent use spare capacity elsewhere, add a substitute in `team.toml`:

```toml
[routing]
keep_caps = ["unity", "blender"]

[routing.substitute]
claude = ["codex"]
```

- `[routing.substitute] <agent> = [...]`: cards that ask for `<agent>` may also run on the listed
  vendors (adapter names or families). Default: none.
- `[routing] keep_caps`: optional. A card that needs any of these capabilities, in `requires.caps` or
  through what its checks start, stays on the agent it names. Default: none.
- One card opts out with `requires.agent_strict: true`.

The substitute joins the candidates. `prefer` still picks the order, and spending caps, slots,
`requires.exclude_vendors` and the cloud sandbox rules still apply. When no substitute is usable, the
card gets exactly the vendors it had without one. `any` cards already take every vendor, and `human`
is never substituted. Workers read the change on their next pass, without a restart.

When an idle vendor is kept off a ready card by the card's agent, `work status` and `work why` say so:
`codex idle on WIN-1: card needs agent claude (no [routing] substitute).` The part in brackets is the
cause: no substitute is set, the idle vendor is not among the substitutes, the card has
`requires.agent_strict`, or `keep_caps` holds it.

## Codex on Windows: the sandbox and %APPDATA%

On Windows, `codex exec --sandbox workspace-write` (Workcard's default) and `read-only` (Codex's own
default when no `--sandbox` is given) deny every read and every program start under `%APPDATA%`. The
error is "Access is denied" (on a Norwegian system, "Ingen tilgang"). Two things a run needs live
there:

- The `work` that `uv` installed: `%APPDATA%\uv\tools\workcard`. The `~/.local/bin/fm.exe` shim starts
  that Python, so the agent cannot run `work`.
- NuGet's user settings, `%APPDATA%\NuGet\NuGet.Config`, so `dotnet restore` fails.

`work doctor` reports this as `vendor codex sandbox` on a machine where a `codex` vendor would hit it: as
a failure when the NuGet file exists, as a warning when only `work` is affected. It reads the `--sandbox`
flag in the adapter's `args` and, when there is none, `sandbox_mode` in Codex's own `config.toml`.

The fix, in `team.toml` for every machine or in the `worker.toml` of the Windows machine alone:

```toml
[adapters.codex]
args = ["--sandbox", "danger-full-access"]
```

The agent then runs with your user's rights. The worker still runs the checks, commits and pushes
itself, and the card's scope and forbid list still decide what may merge. Workcard's default stays
`workspace-write`, the narrower grant, because on other systems it works.

`work doctor` also warns when a `codex` adapter's `args` contain `--full-auto`: current Codex rejects it.
Use `["--sandbox", "workspace-write"]`.

## See also

- [Pay with API credits](pay-with-api-credits.md): `env_from`, `prefer`, spending caps and slot pools.
- [Run on cloud sessions](run-on-cloud-sessions.md): the `cloud` and `managed` kinds.
- [Card reference](../reference/card.md): `requires` and the other card fields.
- [Configuration reference](../reference/configuration.md): every setting and its default.
- [Troubleshoot](troubleshoot.md): a card that will not start, and tooling blocks.

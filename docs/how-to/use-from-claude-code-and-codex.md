# Use Workcard from Claude Code and Codex

After this page, you can plan, file and approve cards from a Claude Code or Codex session with slash
commands, share that setup with a team, and let an agent session watch the board for you.

## Before you start

- Workcard is installed and set up on this machine (see [Install](../tutorial/1-install.md)).
- The `claude` CLI, the `codex` CLI or both are on `PATH`.

## 1. Install the integration

`work setup` installs the integration for each of the two CLIs it finds on the machine, unless you pass
`--no-integrate`. To install it later, or again:

```bash
work integrate all
```

`work integrate claude` and `work integrate codex` install for one app. The files come from
`workcard/templates` in the installed package:

| Piece | Claude Code (CLI and desktop app) | Codex (CLI, IDE and app) |
|---|---|---|
| Skill `foreman`: how to break work down, and the card rules | `~/.claude/skills/foreman/SKILL.md` | `~/.codex/skills/foreman/SKILL.md` |
| Five commands: `work-breakdown`, `work-task`, `work-recipe`, `work-status`, `work-approve` | `~/.claude/commands/work-*.md` | `~/.codex/prompts/work-*.md` |
| MCP server `foreman`, which runs `work mcp` | registered at user scope with `claude mcp add-json` | `[mcp_servers.foreman]` in `~/.codex/config.toml` |

`CLAUDE_CONFIG_DIR` and `CODEX_HOME` replace `~/.claude` and `~/.codex` when they are set. The MCP
entry starts the Python that ran `work integrate`, with `-m workcard mcp`. If `WORKCARD_HOME` is set when
you install, the entry carries it.

The command prints one line per piece: `wrote <path>`, `registered MCP server 'foreman' (user scope)`,
or a `skip` line. When the `claude` CLI is not on `PATH`, the files are still copied and Workcard prints
the `claude mcp add-json` command to run by hand.

### What `--force` changes

```bash
work integrate all --force
```

| Piece | Without `--force` | With `--force` |
|---|---|---|
| Skill and command files | A file that exists and differs from Workcard's copy is skipped: `skip <path> (exists and differs; --force to overwrite)`. | Overwritten. |
| Claude Code MCP entry | Workcard tries to add it. If Claude Code refuses, the line reads `MCP registration skipped: <reason>`. | The existing `foreman` entry is removed, then added. |
| Codex MCP entry | An existing `[mcp_servers.foreman]` table is left alone: `skip <path> [mcp_servers.foreman] (exists; --force to replace)`. | The table is replaced. The rest of `config.toml` is kept. |

`work update` does not reinstall the integration. After an update that changed the skill or a command,
the installed copies differ from the new ones and are skipped, so run `work integrate all --force` to get
them. `--force` also overwrites your own edits to those files.

## 2. Use the slash commands

Type a command in a session. Each one is a prompt that tells the agent which Workcard tools to call.

| Command | Argument | What the agent does |
|---|---|---|
| `/work-breakdown` | `owner/repo#n`, or a description of the work | Checks the recipes first and files a matching recipe. Otherwise it splits the work into a tree of cards until every leaf is size S or M, shows the tree and the total budget, and waits for your approval. A description is first filed as an epic (or an L card). |
| `/work-task` | a description | Writes one card, validates it and files it as proposed. It shows you the card and approves it only after you say yes. For L or larger it offers `/work-breakdown`. |
| `/work-recipe` | a recipe name and its parameters | Picks the recipe, asks only for required parameters it cannot infer, files it, shows the tree and waits for your approval. |
| `/work-status` | optional `owner/repo` | Summarises what runs where, what waits for review, what is blocked and why, and the token spend against the caps. |
| `/work-approve` | `owner/repo#n` | Shows the tree under that card with sizes, dependencies and the total budget, asks you to confirm, then releases it. |

Every card filed through these commands starts as proposed (a card that was split becomes planned).
Nothing runs until it is approved.

## 3. Know what the MCP server offers

The slash commands work through the MCP server. A session can also call its tools directly, for
example to ask why a card is not moving. [MCP tools](../reference/mcp-tools.md) lists every tool with
its parameters. There is no tool for accepting work: `work accept` is a command a person runs.

An update stops the `work mcp` servers of open apps, and its report tells you how many. Restart those
sessions afterwards.

## 4. Share with a team: a Claude Code plugin

1. Build a plugin with a local marketplace:

   ```bash
   work integrate claude-plugin --out foreman-claude-plugin
   ```

   The folder (default `foreman-claude-plugin` in the current folder) holds a marketplace named
   `foreman-local` with one plugin, `foreman`: the skill, the five commands and an MCP entry.

2. Commit the folder to a repository your team has.
3. On each machine, install it with the two commands that step 1 printed:
   `claude plugin marketplace add <folder>` and `claude plugin install foreman@foreman-local`.

The plugin's MCP entry runs `work mcp`, so `work` must be on `PATH` on each machine. The files in the
folder are always overwritten when you build again.

## 5. Add the protocol to a code repo

In a clone of the code repo:

```bash
work integrate repo
```

`--out <folder>` names another clone. The command:

- adds a marked Workcard section to `AGENTS.md` that holds the working protocol every agent run gets
  (do only the card, stay in scope, mind the budget, run the checks, never commit or push);
- adds a marked section to `CLAUDE.md` that points to `AGENTS.md`, and imports it with `@AGENTS.md`
  unless the file already does.

It creates a file that is missing. In an existing file it changes only the text between its markers,
`<!-- foreman:begin ... -->` and `<!-- foreman:end -->`, and never your own instructions. Running it
again updates the section. Commit the two files.

For an issue form on GitHub, copy `workcard/templates/github/task.md` from the Workcard repository (or
from the installed package) to `.github/ISSUE_TEMPLATE/` in the code repo. An issue made from it starts
as `fm:proposed`.

## Operating the board from an agent session

A session with a shell can run every `work` command, so it can watch the board, review, retry and
report while you do something else. Three things make that work well.

### Decide which commands the session may run unasked

Claude Code asks for permission before it runs some shell commands. Teams that operate the board from
a session in its auto mode report that it asks before `work accept <n> --sha <sha> --override-defect` and
before `work cancel`. Those prompts come from Claude Code, not from Workcard. The operator removes them
with allow rules in their own Claude Code settings, `~/.claude/settings.json`, under
`permissions.allow`:

```json
{
  "permissions": {
    "allow": ["Bash(work accept:*)", "Bash(work cancel:*)"]
  }
}
```

The trade-off: Workcard cannot tell an agent session from you. A command the session runs is recorded
under your identity, the one `work whoami` prints. With `Bash(work accept:*)` or `Bash(work approve:*)`
allowed, the agent accepts or approves without asking you, and that is your sign-off. Allow the
commands that only read (`work status`, `work why`, `work events`) freely, and keep the prompt on the ones
you want to decide yourself.

On Windows, Workcard writes each rule of its own runs twice, as `Bash(...)` and as `PowerShell(...)`,
because Claude Code there runs commands through either tool and a rule for one does not cover the
other. Do the same in your own rules.

### Run a watchdog on board events

`work events` prints the board's state changes from the control repo. Without `--follow` it prints
today's events and exits:

```bash
work events --state verified blocked
```

```text
2026-11-28T11:03:20+00:00  demo/ashen-marsh#2       claimed -> verified c15df88ab74d  Zone validator (spawn points on navmesh)
2026-11-28T11:03:24+00:00  demo/ashen-marsh#4       claimed -> verified afd54e9b5da1  Quest: The Bog Witch
2026-11-28T11:03:24+00:00  demo/ashen-marsh#3       claimed -> verified 7b51cf57156e  Quest: The Drowned Lantern
2026-11-28T11:03:28+00:00  demo/ashen-marsh#6       claimed -> blocked  Playtest Ashen Marsh
```

With `--follow` it keeps running, shows only events from now on, and with `--exec` runs a command for
each one. That replaces polling `work status` in a loop.

| Flag | Meaning |
|---|---|
| `--follow`, `-f` | Keep watching. |
| `--state <state> ...` | Only events whose new state is one of these, for example `verified accepted blocked`. |
| `--repo <owner/name>` | Only one code repo. |
| `--since <time>` | Start from an ISO time or date instead of now (or, without `--follow`, instead of today). |
| `--exec "<command>"` | Run the command once per event, through the shell. |
| `--interval <seconds>` | Seconds between fetches of the control repo. Default 15. |
| `--json` | Print one JSON object per event instead of a line. |

Placeholders in `--exec`: `{key}` (`owner/repo#n`), `{state}`, `{from}` (the state before; empty for a
new card), `{sha}` (the commit, for verified, accepted and merged), `{title}` and `{at}` (the time).
Rules for the command:

- Each value arrives already quoted for a POSIX shell. Do not put quotes around a placeholder.
- Write a literal brace as `{{` or `}}`. A single brace that is not a placeholder ends `work events`
  with an error.
- The command runs to its end before the next event is handled. Its exit code is ignored.

> **Windows.** There the command runs through `cmd.exe`, which does not treat single quotes as quotes.
> A value that needed quoting, such as the key (it contains `#`), arrives with a `'` at each end.
> Start a script with its interpreter (`--exec "bash on-event.sh {key} {state}"`) and strip those
> quotes in the script.

The recipe has two small scripts. The first handles one event and remembers it:

```sh
#!/bin/sh
# on-event.sh <key> <state> <sha> <at>: called once per board event by `work events --exec`
key=$1 state=$2 sha=$3 at=$4
grep -qxF "$at $key $state" seen.log 2>/dev/null && exit 0   # replayed after a restart: already handled
case "$state" in
  verified) echo "REVIEW  $key at $sha" ;;
  blocked)  echo "BLOCKED $key"; work why "$key" || exit 1 ;;
esac
echo "$at $key $state" >> seen.log
```

The second keeps the stream running:

```sh
#!/bin/sh
# watch.sh: keep the event stream running; start it again whenever it ends
while true; do
  since=$(tail -n 1 seen.log 2>/dev/null | cut -d' ' -f1)
  [ -n "$since" ] || since=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
  work events --follow --since "$since" --state verified blocked --exec "./on-event.sh {key} {state} {sha} {at}"
  [ $? -eq 75 ] && echo "Workcard is updating on this machine; trying again in a minute"
  sleep 60
done
```

Start `./watch.sh` in the session's shell, in the background. When a card blocks and another is
verified, it prints:

```text
2026-11-28T11:19:36+00:00  demo/ashen-marsh#6       claimed -> blocked  Playtest Ashen Marsh
BLOCKED demo/ashen-marsh#6
#6  Playtest Ashen Marsh
  next move: you: its checks failed (work retry after fixing it)
  x blocked: see its last run comment (work retry after fixing it)
  label fm:blocked, control state blocked

Next: work retry 6 (once the cause is fixed)
2026-11-28T11:19:37+00:00  demo/ashen-marsh#5       claimed -> verified a247fd2d7b60  Marsh fog volumes
REVIEW  demo/ashen-marsh#5 at a247fd2d7b6067cbedb4d762dbe1c1b714df8b70
```

Replace the `echo` lines with what the session should do: start a review, post a message, write a file
the agent reads.

Why the loop is needed: while `work update` installs a new version on a machine, it stops the processes
that run from Workcard's install folder, the stream included, and every `work` command started in that
time leaves at once with exit code 75 and one line:

```text
Workcard is updating on this machine (since 11:19); try again in a minute.
```

The loop starts the stream again from the time of the last handled event. `work events` prints that
event once more, and `on-event.sh` skips it because it is in `seen.log`. A script that calls `work`
should treat exit code 75 the same way: wait a minute and try again. The lock that causes it is ignored
once it is 20 minutes old.

A session without a shell can read the same events with the MCP tool `foreman_events`.

### Read `work` output through a pipe

An agent reads `work` through a pipe, and Workcard prints differently there: no colour, ASCII symbols in
place of `●`, `·` and `≈`, and no cutting of long rows. `--plain` (or `WORKCARD_PLAIN=1`) gives the
plain symbols on a terminal too.

> **Windows.** Piped output is encoded in the Windows code page (cp1252 on a Western system), not in
> UTF-8. Workcard replaces a character the code page lacks with `?` and does not stop. The symbol `≈`
> in `work status --full` and non-Latin letters in card titles are affected. Set the environment variable
> `PYTHONUTF8=1` for the session to get UTF-8 output.

For data, prefer `work events --json`, which prints one JSON object per line:

```text
{"at": "2026-11-28T11:03:28+00:00", "event": "generation 1 submitted: blocked", "from": "claimed", "key": "demo/ashen-marsh#6", "sha": null, "state": "blocked", "title": "Playtest Ashen Marsh"}
```

## See also

- [MCP tools](../reference/mcp-tools.md): every tool the server offers.
- [Plan and approve work](plan-and-approve-work.md): what the slash commands do, step by step with `work`.
- [Review and accept](review-and-accept.md): what `work accept` records, and `--override-defect`.
- [Update Workcard](update-workcard.md): what an update stops and restarts.
- [CLI reference](../reference/cli.md): every command and flag.

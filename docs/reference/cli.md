# Command reference

Every `work` command and flag. The tables below are generated from the command-line parser, so they match what
`work --help` and `work <command> --help` print. The descriptions are the tool's own help text.

## Conventions

**Naming a card.** A command that takes a card accepts `owner/repo#n`. When one code repo is configured, `n` or
`#n` is enough. In PowerShell and bash an unquoted `#` starts a comment, so type the bare number.

**Output.** On a terminal, the commands people run use colour and a few symbols, align their columns and cut
each row to the window width. Times are local clock times and ages are words (`48 s`, `4 min`, `2 h`). Piped
output has no escape codes, uses ASCII symbols and is not cut to a width. Progress notes such as
`waiting for the control repo...` are left out of piped output unless you pass `-v` or set `WORKCARD_VERBOSE=1`.
`work doctor` wraps long text at the window width on a terminal and prints one line per check when piped.

To turn styling off on a terminal, use `work --plain` or set `WORKCARD_PLAIN=1`, `FM_PLAIN=1`, `NO_COLOR=1` or
`TERM=dumb`. To set a width, set `WORKCARD_WIDTH`, for example `WORKCARD_WIDTH=120`. See
[environment variables](environment-variables.md).

**Exit codes.**

| Code | Meaning |
|---|---|
| 0 | The command did what was asked. |
| 1 | It refused, found a problem or failed. `work doctor` exits 1 when a check fails. |
| 2 | The arguments did not parse. |
| 75 | An update is replacing Workcard on this machine. Nothing ran: try again in a minute. |

**Commands meant for agents.** The last group, "used by agents and tools", is what an agent, a lead or the
automatic director calls from inside a run. You do not normally type them. Inside a run they, `work unity test`
and `work measure` are the only commands that work: every other one is refused there with a line that starts
`refused:` and exit code 1. A person who gets that line is standing in a run's folder or has one of the run's
variables set; the line says which.

<!-- BEGIN GENERATED: commands. Edit tools/gen_docs.py, not this region. -->

## Global options

These go before the command: `work --plain status`.

| Option | What it does |
|---|---|
| `--home` | Workcard home for this command (default: WORKCARD_HOME, FOREMAN_HOME, ~/.workcard, or an existing ~/.foreman). |
| `--plain` | No colour and ASCII symbols (also WORKCARD_PLAIN=1 or NO_COLOR=1). |
| `--version` | Print the version and exit. |

## All commands

| Command | What it does |
|---|---|
| [`work status`](#work-status) | The machines: up or not, what each builds and why a slot is free; the board as counts |
| [`work board`](#work-board) | The cards, grouped by who acts next (same as work status --board) |
| [`work studio`](#work-studio) | The director's desk (what only the director signs off) and the teams; `apply` adopts team definitions; `preset` lists the packaged ways of running Workcard |
| [`work why`](#work-why) | Why a card is not running, from every machine's point of view |
| [`work tree`](#work-tree) | Show a card and all its descendants |
| [`work dashboard`](#work-dashboard) | Local web dashboard (127.0.0.1 only): see everything, accept, approve, plan |
| [`work events`](#work-events) | Board state changes as a stream: work events --follow --state verified |
| [`work limits`](#work-limits) | Vendors over their usage limit: work limits, work limits clear <vendor> |
| [`work locks`](#work-locks) | List held locks |
| [`work whoami`](#work-whoami) | The GitHub login Workcard sees here, with your role and teams |
| [`work do`](#work-do) | Say what you want done: an agent drafts the card, you say yes, a worker starts |
| [`work task`](#work-task) | Create or lint cards |
| [`work plan`](#work-plan) | Split any card into a tree of proposed children |
| [`work approve`](#work-approve) | Release every proposed S/M card under a parent to fm:ready, and say what each runs |
| [`work recipe`](#work-recipe) | Repeatable work (quest, creature, zone, nightly build) as card trees |
| [`work mandate`](#work-mandate) | Approve a whole milestone once, with limits (approve \| show \| revoke \| add-vendor \| remove-vendor) |
| [`work retry`](#work-retry) | Send a blocked card back to ready (a new generation will run it) |
| [`work answer`](#work-answer) | Answer the question a card stopped on; the card is ready again with the answer in its brief |
| [`work pin`](#work-pin) | Run a card only on these machines, without editing its text (its approval stands) |
| [`work cancel`](#work-cancel) | Cancel a card (it never satisfies a dependency; its holds are released) |
| [`work land`](#work-land) | Mark a card merged because a reviewed PR landed its work on the base branch |
| [`work mark-done`](#work-mark-done) | A card for a person (requires.agent: human) is done: close it and let its dependents start |
| [`work release`](#work-release) | force-release a lease (owner/repo#n) |
| [`work lock`](#work-lock) | Hold a file or glob so no card touches it (e.g. a scene open in your editor) |
| [`work unlock`](#work-unlock) | Release your lock (or all your locks in the repo) |
| [`work rule`](#work-rule) | Standing rules every unfinished card is held to: work rule add "no foot stripe" |
| [`work feedback`](#work-feedback) | Tell Workcard what to change in the current candidate (creates a correction) |
| [`work handoff`](#work-handoff) | Show the playable build(s) for a milestone |
| [`work stats`](#work-stats) | Pass rate and calibrated budgets from past runs |
| [`work baselines`](#work-baselines) | Known check failures recorded by baseline runs |
| [`work accept`](#work-accept) | Accept exactly the verified commit of a card (listed reviewers only) |
| [`work review`](#work-review) | Record a specialist review of the candidate's exact commit (a defect dispatches a correction) |
| [`work review-again`](#work-review-again) | Send a review that ended without a verdict (or ran out of attempts) again, without cancelling the card |
| [`work correct`](#work-correct) | File one correction from a reviewer's verdict.json or notes: work correct 707 --review r.md |
| [`work pause`](#work-pause) | Stop claiming new work on this machine, or with --all on every worker of the team |
| [`work resume`](#work-resume) | Claim again on this machine, or with --all lift the team-wide pause |
| [`work worker`](#work-worker) | Run the worker daemon |
| [`work update`](#work-update) | Reinstall Workcard here safely: pause, wait for claims, stop the service and the apps' work mcp servers, install, re-register, resume |
| [`work doctor`](#work-doctor) | Check this machine and say how to fix each problem |
| [`work gc`](#work-gc) | Free the disk now: remove the worktrees of finished cards and old failed runs |
| [`work setup`](#work-setup) | Set up this machine: config, control repo, labels, apps, background worker |
| [`work init`](#work-init) | (older name) non-interactive setup without apps or service |
| [`work team`](#work-team) | Shared settings for all machines (team.toml in the control repo) |
| [`work labels`](#work-labels) | Create fm:* labels on a repo |
| [`work integrate`](#work-integrate) | Install the skill, slash commands and MCP server into an agent app |
| [`work notify`](#work-notify) | work notify test: send one test message to the team's Discord webhook from here |
| [`work demo`](#work-demo) | The whole flow in a local sandbox (no GitHub, no tokens, ~1 min) |
| [`work unity`](#work-unity) | Unity helpers |
| [`work budget`](#work-budget) | [agent] show budget used in this run |
| [`work checkpoint`](#work-checkpoint) | [agent] record progress for handoff/resume |
| [`work note`](#work-note) | [agent] record out-of-scope findings for the issue |
| [`work done`](#work-done) | [agent] declare the card finished |
| [`work ask`](#work-ask) | [agent] end the run on a question only a person can answer; nothing is verified and the card waits |
| [`work verdict`](#work-verdict) | [team lead] judge the change under review: pass, pass-with-followup or defect |
| [`work triage`](#work-triage) | [team lead] diagnose a blocked card: retry, split, escalate or amend the card |
| [`work director`](#work-director) | [automatic director] decide a card on the director's desk: amend the card, retry it, send a review again, file a narrow correction, release its prerequisite, supersede it, or hand it to the director |
| [`work measure`](#work-measure) | Measure an image for an art review (needs workcard[art]); prints JSON |
| [`work hook`](#work-hook) | Vendor hook entry point (reads JSON on stdin) |
| [`work mcp`](#work-mcp) | Run the MCP server (stdio) used by the Claude Code and Codex apps |

## Everyday

### `work status`

The machines: up or not, what each builds and why a slot is free; the board as counts.

`work status [--repo <repo>] [--board] [--all] [--verbose] [--full]`

| Argument | Default | What it does |
|---|---|---|
| `--repo` |  | Only this code repo (`owner/name`) |
| `--board` |  | The cards instead of the machines |
| `--all` |  | With the cards: merged, done, cancelled and planned ones too |
| `-v`, `--verbose` |  | Each machine's vendors, slots, load, caps and install, the claims and the full spend |
| `--full` |  | The classic listing: workers, claims, spend and every card |

### `work board`

The cards, grouped by who acts next (same as work status --board).

`work board [--repo <repo>] [--board] [--all] [--verbose] [--full]`

| Argument | Default | What it does |
|---|---|---|
| `--repo` |  | Only this code repo (`owner/name`) |
| `--board` |  | The cards instead of the machines |
| `--all` |  | With the cards: merged, done, cancelled and planned ones too |
| `-v`, `--verbose` |  | Each machine's vendors, slots, load, caps and install, the claims and the full spend |
| `--full` |  | The classic listing: workers, claims, spend and every card |

### `work studio`

The director's desk (what only the director signs off) and the teams; `apply` adopts team definitions; `preset` lists the packaged ways of running Workcard.

`work studio [--preset <preset>] [--yes] [--goal <goal>] [--criteria <criteria>] [--teams <teams>] [--repo <repo>] [--from-dir <from_dir>] [--verbose] [{show|apply|plan|preset}] [<file>] [<name>]`

| Argument | Default | What it does |
|---|---|---|
| `sub` | `show` | `show` (the default) prints the desk and the teams. One of: `show`, `apply`, `plan`, `preset`. |
| `file` |  | apply: a file with [studio] and [teams.*]; plan: the milestone name; preset: list or show |
| `name` |  | Preset show: the preset's name |
| `--preset` |  | apply: overlay this packaged preset (work studio preset list) on team.toml |
| `--yes` |  | Apply without asking |
| `--goal` |  | plan: what the milestone delivers, in your words |
| `--criteria` |  | plan: an acceptance criterion (repeatable) |
| `--teams` |  | plan: which teams plan, in this order (default: all, team.toml order) |
| `--repo` |  | plan: the repo the milestone's issues go to (default: the first repo) |
| `--from-dir` |  | plan: use <team>.json breakdowns from this folder instead of the leads |
| `-v`, `--verbose` |  | show: every desk reason and review note in full |

### `work why`

Why a card is not running, from every machine's point of view.

`work why [--verbose] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `-v`, `--verbose` |  | Every line: each machine's idle note, reasons unmerged |

### `work tree`

Show a card and all its descendants.

`work tree <target>`

| Argument | Default | What it does |
|---|---|---|
| `target` | required | The parent card. `owner/repo#n`, or `n` or `#n` when one code repo is configured. |

### `work dashboard`

Local web dashboard (127.0.0.1 only): see everything, accept, approve, plan.

`work dashboard [--port <port>] [--repo <repo>] [--root <root>] [--refresh <refresh>] [--no-browser] [--read-only] [--allow-host <host[:port]>]`

| Argument | Default | What it does |
|---|---|---|
| `--port` | `8765` | The port to listen on, on 127.0.0.1 |
| `--repo` |  | Only this owner/name |
| `--root` |  | Feature progress for this issue number only |
| `--refresh` | `30` | Seconds between updates |
| `--no-browser` |  | Do not open a browser |
| `--read-only` |  | View only: no buttons |
| `--allow-host` |  | Also let a browser read the board (never act) when its address bar shows this host, e.g. one that reaches this machine through `tailscale serve` or `ssh -L`; the exact Host header, any case, so write the port as the browser does (myhost, or myhost:8765); repeat for more. Anyone who can reach that address can read the board; buttons stay on 127.0.0.1/localhost |

### `work events`

Board state changes as a stream: work events --follow --state verified.

`work events [--follow] [--state <state>] [--repo <repo>] [--since <since>] [--exec <exec_>] [--interval <interval>] [--json]`

| Argument | Default | What it does |
|---|---|---|
| `--follow`, `-f` |  | Keep watching (default: print today's and exit) |
| `--state` |  | Only these states, e.g. verified accepted blocked |
| `--repo` |  | Only this code repo (`owner/name`) |
| `--since` |  | ISO time or date to start from |
| `--exec` |  | Run per event; {key} {state} {sha} {title} {from} {at} are filled in, quoted for the shell; the same values are in WORKCARD_EVENT_KEY, ..._TITLE and so on |
| `--interval` | `15.0` | Seconds between control-repo fetches |
| `--json` |  | One JSON object per line |

### `work limits`

Vendors over their usage limit: work limits, work limits clear <vendor>.

`work limits [{list|clear}] [<vendor>]`

| Argument | Default | What it does |
|---|---|---|
| `action` |  | `list` (the default) or `clear`. One of: `list`, `clear`. |
| `vendor` |  | With `clear`: the vendor whose limit to remove |

### `work locks`

List held locks.

`work locks`

### `work whoami`

The GitHub login Workcard sees here, with your role and teams.

`work whoami`

## Cards

### `work do`

Say what you want done: an agent drafts the card, you say yes, a worker starts.

`work do [--repo <repo>] [--vendor <vendor>] [--cwd <cwd>] <text>`

| Argument | Default | What it does |
|---|---|---|
| `text` | required | What you want, in a sentence or two |
| `--repo` |  | The code repo, `owner/name`. Left out: the one this folder is a checkout of, else the only one configured. |
| `--vendor` |  | The vendor that drafts. Left out: the first vendor in `prefer`, else the first in `vendors`. |
| `--cwd` |  | The repo's checkout the vendor may read (default: this folder) |

### `work task`

Create or lint cards.

#### `work task new`

`work task new --title <title> --goal <goal> [--accept <accept>] [--size <size>] [--paths <paths>] [--forbid <forbid>] [--minutes <minutes>] [--tool-calls <tool_calls>] [--tokens <tokens>] [--files <files>] [--agent <agent>] [--caps <caps>] [--depends <depends>] [--serial] [--type <type>] [--runner <runner>] [--arg <arg>] [--state <state>] [--notes <notes>] <repo>`

| Argument | Default | What it does |
|---|---|---|
| `repo` | required | The code repo to file the card in, `owner/name` |
| `--title` | required | The issue title |
| `--goal` | required | The card's goal: one sentence a reviewer can verify |
| `--accept` |  | A check: a command that must pass (repeatable) |
| `--size` | `S` | The card's size. S and M cards run; L and epic cards are filed proposed, to be split. One of: `S`, `M`, `L`, `epic`. |
| `--paths` |  | Scope glob (repeatable; a,b,c is three paths) |
| `--forbid` |  | Forbidden glob (repeatable; a,b is two) |
| `--minutes` |  | budget: minutes (default: the size's default) |
| `--tool-calls` |  | budget: tool calls (default: the size's default) |
| `--tokens` |  | budget: tokens (default: the size's default) |
| `--files` |  | budget: files changed (default: the size's default) |
| `--agent` | `any` | `requires.agent`: `any`, a vendor name, or `human` |
| `--caps` |  | A cap the worker needs (repeatable; a,b is two caps) |
| `--depends` |  | Issue number it waits for (repeatable; 12,13 is two) |
| `--serial` |  | Not parallel_safe |
| `--type` | `agent` | `agent` for a card an agent works on, `job` for a runner. One of: `agent`, `job`. |
| `--runner` |  | With `--type job`: `shell`, `blender` or `unity` |
| `--arg` |  | Job arg key=value (repeatable) |
| `--state` |  | File it `proposed` or `ready`. Left out: `ready` for S and M, `proposed` for L and epic. One of: `proposed`, `ready`. |
| `--notes` |  | Free text placed under the card in the issue body |

#### `work task lint`

`work task lint [--file <file>] [--fix] [<target>]`

| Argument | Default | What it does |
|---|---|---|
| `target` |  | A filed card to lint: `owner/repo#n`, or `n` or `#n` when one code repo is configured. |
| `--file` |  | A Markdown file holding a card that is not filed yet |
| `--fix` |  | With --file: rewrite the quoting traps it reports |

### `work plan`

Split any card into a tree of proposed children.

`work plan [--from <issue>] [--into <repo>] [--again] [--no-plan] [--recursive] [--vendor <vendor>] [--from-file <from_file>] [--cwd <cwd>] [<target>]`

| Argument | Default | What it does |
|---|---|---|
| `target` |  | The card to split. `owner/repo#n`, or `n` or `#n` when one code repo is configured. |
| `--from` |  | Plan from a plain issue (`owner/repo#n`) and keep it as it is: a new epic is filed with the issue's text in its notes, and the issue is told what became of it |
| `--into` |  | With --from: the repo the epic and its cards are filed in (default: the issue's repo) |
| `--again` |  | With --from: file a new epic although the issue was planned before |
| `--no-plan` |  | With --from: file the epic and stop; plan it later |
| `--recursive` |  | Keep splitting until every leaf is S or M |
| `--vendor` |  | The vendor that plans. Left out: the first vendor in `prefer`, else the first in `vendors`. |
| `--from-file` |  | Use a JSON breakdown instead of asking an agent |
| `--cwd` |  | Repo checkout the planner may read |

### `work approve`

Release every proposed S/M card under a parent to fm:ready, and say what each runs.

`work approve [--yes] [--show] <target>`

| Argument | Default | What it does |
|---|---|---|
| `--yes`, `-y` |  | Also approve again the cards edited since their approval, without asking (each change is still printed) |
| `--show` |  | Change nothing: print what would be released and approved again |
| `target` | required | The card to release, or a parent card: every proposed S or M card under it is released. `owner/repo#n`, or `n` or `#n` when one code repo is configured. |

### `work recipe`

Repeatable work (quest, creature, zone, nightly build) as card trees.

#### `work recipe list`

Recipes available here (built-in and from the game repo).

`work recipe list [--repo <repo>]`

| Argument | Default | What it does |
|---|---|---|
| `--repo` |  | The code repo whose `.workcard/recipes/` to include |

#### `work recipe show`

A recipe's parameters.

`work recipe show [--repo <repo>] <name>`

| Argument | Default | What it does |
|---|---|---|
| `name` | required | The recipe name |
| `--repo` |  | The code repo whose `.workcard/recipes/` to include |

#### `work recipe new`

File a recipe: work recipe new quest --name "The Drowned Lantern" --zone "Ashen Marsh" [--approve].

`work recipe new [--repo <repo>] <name> [params ...]`

| Argument | Default | What it does |
|---|---|---|
| `name` | required | The recipe name, as `work recipe list` shows it |
| `--repo` |  | The code repo to file the cards in |
| `params` |  | --param value ... plus --milestone, --priority, --approve |

### `work mandate`

Approve a whole milestone once, with limits (approve | show | revoke | add-vendor | remove-vendor).

`work mandate [--criteria <criteria>] [--max-attempts <max_attempts>] [--max-usd <max_usd>] [--vendors <vendors>] [--no-auto-rebuild] [--max-corrections <max_corrections>] [--launch <launch>] [--walkthrough <walkthrough>] [--known-gap <known_gap>] [--require-review <require_review>] [--clear <setting>] {approve|show|revoke|add-vendor|remove-vendor} [<milestone>] [<vendor>]`

| Argument | Default | What it does |
|---|---|---|
| `action` | required | What to do with the mandate. `show` needs no milestone. One of: `approve`, `show`, `revoke`, `add-vendor`, `remove-vendor`. |
| `milestone` |  | Milestone name |
| `vendor` |  | add-vendor / remove-vendor: the agent to allow or remove |
| `--criteria` |  | An acceptance criterion for the director's review (repeatable) |
| `--max-attempts` |  | Runs allowed per card (default 3) |
| `--max-usd` |  | Reported model cost allowed for the milestone |
| `--vendors` |  | comma-separated agents allowed to run it (default: kept, else any; 'any' lifts a list) |
| `--no-auto-rebuild` |  | Only flag stale results, never rebuild them or retry failed checks |
| `--max-corrections` |  | Corrections allowed on the candidate (default 5) |
| `--launch` |  | How to launch the build (shown in the handoff) |
| `--walkthrough` |  | A step to click through, in order (repeatable) |
| `--known-gap` |  | A gap you already know about (repeatable) |
| `--require-review` |  | A specialist role that must pass the candidate before handoff (repeatable) |
| `--clear` |  | Reset a setting kept from the last approval (repeatable): max-usd, max-attempts, max-corrections, vendors, auto-rebuild, reviews, criteria, launch, walkthrough, known-gaps, handoff |

### `work retry`

Send a blocked card back to ready (a new generation will run it).

`work retry <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |

### `work answer`

Answer the question a card stopped on; the card is ready again with the answer in its brief.

`work answer [--option <n>] <key> [<text>]`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `text` |  | The answer in your own words |
| `--option` |  | Choose the question's option number N; text after the number is added to it as a remark |

### `work pin`

Run a card only on these machines, without editing its text (its approval stands).

`work pin [--host <name>] [--clear] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `--host` |  | A worker host name or glob (repeatable); replaces the card's requires.host while pinned |
| `--clear` |  | Remove the pin: the card's own requires.host applies again |

### `work cancel`

Cancel a card (it never satisfies a dependency; its holds are released).

`work cancel [--reason <reason>] [--drop-deps] [--keep] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `--reason` |  | why, recorded on the card |
| `--drop-deps` |  | Cards that depend on it: remove it from their depends_on and re-approve them |
| `--keep` |  | Cards that depend on it: leave them waiting (they never start) |

### `work land`

Mark a card merged because a reviewed PR landed its work on the base branch.

`work land --pr <pr> [--note <note>] [--force-unrelated] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `--pr` | required | The merged pull request: its number or URL |
| `--note` |  | A line for the issue comment |
| `--force-unrelated` |  | Land it although the PR does not name the card (head branch, title, body, commits) |

### `work mark-done`

A card for a person (requires.agent: human) is done: close it and let its dependents start.

`work mark-done [--note <note>] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | owner/repo#number |
| `--note` |  | What was done or found; goes into the issue comment |

### `work release`

force-release a lease (owner/repo#n).

`work release <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |

### `work lock`

Hold a file or glob so no card touches it (e.g. a scene open in your editor).

`work lock [--repo <repo>] [--for <duration>] [--reason <reason>] <pattern>`

| Argument | Default | What it does |
|---|---|---|
| `pattern` | required | A file path or glob, relative to the repo root |
| `--repo` |  | The code repo (`owner/name`). Needed when several are configured. |
| `--for` | `4h` | How long, e.g. 30m, 4h, 2d (default 4h) |
| `--reason` |  | Shown to anyone whose card waits for the lock |

### `work unlock`

Release your lock (or all your locks in the repo).

`work unlock [--repo <repo>] [<pattern>]`

| Argument | Default | What it does |
|---|---|---|
| `pattern` |  | The locked path or glob. Left out: every lock of yours in the repo. |
| `--repo` |  | The code repo (`owner/name`). Needed when several are configured. |

### `work rule`

Standing rules every unfinished card is held to: work rule add "no foot stripe".

`work rule [--paths <paths>] [--team <team>] [--quiet] {add|list|remove} [<text>]`

| Argument | Default | What it does |
|---|---|---|
| `sub` | required | Add a rule, list the rules, or remove one by its id. One of: `add`, `list`, `remove`. |
| `text` |  | add: the rule; remove: its id |
| `--paths` |  | Only cards whose scope overlaps these globs |
| `--team` |  | Only cards of these teams |
| `--quiet` |  | Do not comment on the cards it reaches |

### `work feedback`

Tell Workcard what to change in the current candidate (creates a correction).

`work feedback <milestone> <text>`

| Argument | Default | What it does |
|---|---|---|
| `milestone` | required | The milestone name |
| `text` | required | What you found, e.g. 'Mail steals focus' |

### `work handoff`

Show the playable build(s) for a milestone.

`work handoff [<milestone>]`

| Argument | Default | What it does |
|---|---|---|
| `milestone` |  | The milestone name. Left out: every milestone. The three latest handoffs are printed. |

### `work stats`

Pass rate and calibrated budgets from past runs.

`work stats [--by <by>] [--reviews]`

| Argument | Default | What it does |
|---|---|---|
| `--by` |  | Cost per feature, or cost and forecast per milestone. One of: `feature`, `milestone`. |
| `--reviews` |  | What each review role catches per risk tier, and what it costs; for a team with `trial`, what its lead would have accepted and what you decided |

### `work baselines`

Known check failures recorded by baseline runs.

`work baselines`

## Reviews

### `work accept`

Accept exactly the verified commit of a card (listed reviewers only).

`work accept --sha <sha> [--override-defect] [--dry-run] [--no-preview] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | owner/repo#n |
| `--sha` | required | The verified commit SHA, or its first 7+ characters (any other commit is refused) |
| `--override-defect` |  | Accept although a defect review is open on this exact commit (recorded on the acceptance) |
| `--dry-run` |  | Only show what the merge queue would meet; accept nothing |
| `--no-preview` |  | Skip the merge preview (shown when the merge queue is on) |

### `work review`

Record a specialist review of the candidate's exact commit (a defect dispatches a correction).

`work review --sha <sha> --role <role> --verdict <verdict> [--followup <followup>] [--note <note>] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `--sha` | required | The verified commit you reviewed, or its first 7+ characters |
| `--role` | required | What you reviewed, e.g. ui, gameplay, audio |
| `--verdict` | required | pass-with-followup: it passes (and may be accepted) with a finding left open, carried by the card named with --followup; the record and the dashboard show the override. One of: `pass`, `pass-with-followup`, `defect`. |
| `--followup` |  | pass-with-followup: the issue that carries the open finding, e.g. 812 |
| `--note` |  | What you found (becomes the correction's goal) |

### `work review-again`

Send a review that ended without a verdict (or ran out of attempts) again, without cancelling the card.

`work review-again [--role <role>] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `--role` |  | Only this review role (independent, lead, ...); default: every review of the commit that has no verdict |

### `work correct`

File one correction from a reviewer's verdict.json or notes: work correct 707 --review r.md.

`work correct [--review <review>] [--note <note>] [--role <role>] [--now] <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | The card: `owner/repo#n`, or `n` or `#n` when one code repo is configured |
| `--review` |  | verdict.json, or a text/markdown file with the findings |
| `--note` |  | The findings inline instead of a file |
| `--role` | `review` | The review role the findings come from (default: review) |
| `--now` |  | File now even if other required reviews are still out |

## This machine

### `work pause`

Stop claiming new work on this machine, or with --all on every worker of the team.

`work pause [--all] [--host <host>] [--reason <reason>]`

| Argument | Default | What it does |
|---|---|---|
| `--all` |  | The whole team: stored in the control repo, honoured by every worker |
| `--host` |  | Another machine, by its host name: stored in the control repo, honoured by that worker |
| `--reason` |  | Shown in work status and on the dashboard, e.g. 'play-testing on WIN' |

### `work resume`

Claim again on this machine, or with --all lift the team-wide pause.

`work resume [--all] [--host <host>]`

| Argument | Default | What it does |
|---|---|---|
| `--all` |  | The whole team: stored in the control repo, honoured by every worker |
| `--host` |  | Another machine, by its host name: stored in the control repo, honoured by that worker |

### `work worker`

Run the worker daemon.

#### `work worker start`

Run in this terminal.

`work worker start [--once] [--supervise]`

| Argument | Default | What it does |
|---|---|---|
| `--once` |  | One scheduling pass, wait for runs, exit |
| `--supervise` |  | Restart after a crash (used by the service) |

#### `work worker install`

Run in the background at login.

`work worker install [--dry-run]`

| Argument | Default | What it does |
|---|---|---|
| `--dry-run` |  | Show what would be installed |

#### `work worker uninstall`

Remove the background worker.

`work worker uninstall`

#### `work worker status`

Is it installed / paused.

`work worker status`

#### `work worker pause`

Stop claiming new cards (running ones finish).

`work worker pause`

#### `work worker resume`

Start claiming again.

`work worker resume`

### `work update`

Reinstall Workcard here safely: pause, wait for claims, stop the service and the apps' work mcp servers, install, re-register, resume.

`work update [--source <source>] [--now] [--wait-minutes <wait_minutes>] [--dry-run] [--follow] [--check]`

| Argument | Default | What it does |
|---|---|---|
| `--source` |  | What to install, e.g. "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard" (default: [update] source in team.toml) |
| `--now` |  | Do not wait for this machine's running claims |
| `--wait-minutes` | `60` | How long to wait for claims (default 60) |
| `--dry-run` |  | Show the steps and the script without doing anything |
| `--follow` |  | Stay in this terminal and show the install live (Ctrl+C is ignored until it finishes) |
| `--check` |  | Check this install (imports, commit) and clear UPDATE-FAILED |

### `work doctor`

Check this machine and say how to fix each problem.

`work doctor [--offline] [--brief] [--verbose] [--clear-suspect <host[:cap]>]`

| Argument | Default | What it does |
|---|---|---|
| `--offline` |  | Skip network checks |
| `--brief` |  | The counts and only the problems and warnings, similar ones grouped (shown after work update) |
| `-v`, `--verbose` |  | Every check, the passing ones too |
| `--clear-suspect` |  | Clear a host marked suspect (its checks failed where other hosts passed), for one capability or all |

### `work gc`

Free the disk now: remove the worktrees of finished cards and old failed runs.

`work gc [--dry-run]`

| Argument | Default | What it does |
|---|---|---|
| `-n`, `--dry-run` |  | List what would be removed and how much space it holds; remove nothing |

## Setup

### `work setup`

Set up this machine: config, control repo, labels, apps, background worker.

`work setup [--control <control>] [--create-control] [--repo <repo>] [--host <host>] [--yes] [--no-integrate] [--service] [--no-service] [--queue <queue>] [--queue-path <queue_path>] [--kind <kind>]`

| Argument | Default | What it does |
|---|---|---|
| `--control` |  | Control repo: owner/name (asks before creating one that is missing), git URL or local path |
| `--create-control` |  | Create the control repo as a private repository when it does not exist, without asking |
| `--repo` |  | owner/name of a code repo to serve (repeatable) |
| `--host` |  | Name for this machine (default: hostname) |
| `--yes`, `-y` |  | Accept all defaults, no questions; never creates a control repo (see --create-control) |
| `--no-integrate` |  | Skip installing into Claude Code / Codex |
| `--service` |  | Install the background worker without asking |
| `--no-service` |  | Do not install the background worker |
| `--queue` |  | Where cards are kept (default: what this machine's worker.toml says, else github). One of: `github`, `file`. |
| `--queue-path` |  | The folder for --queue file |
| `--kind` |  | For a new team.toml: `unity` protects scenes, prefabs and art from agent edits ([defaults] forbid), `other` protects nothing. Left out: decided from the checkout you run it in, else asked. One of: `unity`, `other`. |

### `work init`

(older name) non-interactive setup without apps or service.

`work init --control <control> [--create-control] [--repo <repo>] [--vendor <vendor>] [--host <host>] [--queue <queue>] [--queue-path <queue_path>] [--force]`

| Argument | Default | What it does |
|---|---|---|
| `--control` | required | The control repo: owner/name, a git URL or a local path |
| `--create-control` |  | Create the control repo as a private repository when it does not exist |
| `--repo` |  | owner/name of a code repo to serve (repeatable) |
| `--vendor` |  | ignored: vendors are detected |
| `--host` |  | Name for this machine (default: hostname) |
| `--queue` |  | Where cards are kept (default: what this machine's worker.toml says, else github). One of: `github`, `file`. |
| `--queue-path` |  | The folder for --queue file |
| `--force` |  | ignored: setup keeps an existing worker.toml |

### `work team`

Shared settings for all machines (team.toml in the control repo).

#### `work team show`

`work team show`

#### `work team edit`

`work team edit [--file <file>]`

| Argument | Default | What it does |
|---|---|---|
| `--file` |  | Replace team.toml with this file instead of opening an editor |

#### `work team set`

Set one key, e.g. work team set cards.max_correction_depth 3 or work team set prefer '["codex", "claude"]' (VALUE is TOML: '"propose"', 2, true, '["a", "b"]'); comments and layout are kept.

`work team set <key> <value>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | SECTION.KEY for a key inside a table (merge.max_rebases, teams.engine.accept), or one name for a top-level key (prefer, reviewers) |
| `value` | required | The value as TOML; a string needs its quotes: '"propose"' |

#### `work team get`

Print one key's value as TOML, e.g. work team get studio.lead_amends or work team get prefer.

`work team get <key>`

| Argument | Default | What it does |
|---|---|---|
| `key` | required | SECTION.KEY, or one name for a top-level key |

### `work labels`

Create fm:* labels on a repo.

`work labels <repo>`

| Argument | Default | What it does |
|---|---|---|
| `repo` | required | The code repo, `owner/name` |

### `work integrate`

Install the skill, slash commands and MCP server into an agent app.

`work integrate [--force] [--out <out>] {claude|codex|claude-plugin|all|repo}`

| Argument | Default | What it does |
|---|---|---|
| `target` | required | repo: add/update a marked Workcard section in AGENTS.md and CLAUDE.md (never overwrites). One of: `claude`, `codex`, `claude-plugin`, `all`, `repo`. |
| `--force` |  | Overwrite existing Workcard entries |
| `--out` |  | Output folder for claude-plugin; the code repo folder for repo (default: .) |

### `work notify`

work notify test: send one test message to the team's Discord webhook from here.

`work notify {test}`

| Argument | Default | What it does |
|---|---|---|
| `action` | required | `test` sends one test message. One of: `test`. |

### `work demo`

The whole flow in a local sandbox (no GitHub, no tokens, ~1 min).

`work demo [--keep] [{flow|milestone}]`

| Argument | Default | What it does |
|---|---|---|
| `scenario` | `flow` | 'milestone': approve a UI milestone once and get a playable build (two workers, a failed check, a stale build). One of: `flow`, `milestone`. |
| `--keep` |  | Keep the sandbox folder to look around |

### `work unity`

Unity helpers.

#### `work unity test`

Run Unity tests on a checkout; exit 1 on any failure (used by recipe checks).

`work unity test [--platform <platform>] [--filter <filter>] [--category <category>] [--project <project>] [--version <version>] [--out <out>] [--timeout <timeout>]`

| Argument | Default | What it does |
|---|---|---|
| `--platform` | `EditMode` | The Unity test platform. One of: `EditMode`, `PlayMode`. |
| `--filter` |  | Test name filter (Unity -testFilter) |
| `--category` |  | Test category (Unity -testCategory) |
| `--project` | `.` | Unity project folder (default: current folder) |
| `--version` |  | Editor version prefix, e.g. unity-6000.0, when several are installed |
| `--out` |  | Where to write results.xml and the log |
| `--timeout` | `1800` | Seconds before the run is stopped |

## Used by agents and tools

### `work budget`

[agent] show budget used in this run.

`work budget`

### `work checkpoint`

[agent] record progress for handoff/resume.

`work checkpoint <text>`

| Argument | Default | What it does |
|---|---|---|
| `text` | required | What is done, what is left and the next step, for whoever resumes the card |

### `work note`

[agent] record out-of-scope findings for the issue.

`work note <text>`

| Argument | Default | What it does |
|---|---|---|
| `text` | required | A finding outside the card's scope, recorded on the issue |

### `work done`

[agent] declare the card finished.

`work done --summary <summary>`

| Argument | Default | What it does |
|---|---|---|
| `--summary` | required | One paragraph: what changed and why |

### `work ask`

[agent] end the run on a question only a person can answer; nothing is verified and the card waits.

`work ask [--context <context>] [--option <text>] <question>`

| Argument | Default | What it does |
|---|---|---|
| `question` | required | The question, as one sentence a person can answer |
| `--context` |  | Where it came up and what you found: files, and what each reading would mean |
| `--option` |  | One possible answer; repeat for each (at most 6) |

### `work verdict`

[team lead] judge the change under review: pass, pass-with-followup or defect.

`work verdict [--followup <followup>] [--note <note>] [--defect <defect>] [--followup-note <followup_note>] {pass|pass-with-followup|defect}`

| Argument | Default | What it does |
|---|---|---|
| `result` | required | Pass or defect; pass-with-followup is a person's override (work review) and is refused in a run. One of: `pass`, `pass-with-followup`, `defect`. |
| `--followup` |  | pass-with-followup: the issue that carries the open finding, e.g. 812 |
| `--note` |  | What you verified, or the defect in one paragraph |
| `--defect` |  | One finding: "what\|where\|evidence" (repeatable) |
| `--followup-note` |  | Pass only: a follow-up that does not stop the card, "file:line: what and the corrected text" (repeatable); Workcard collects it on a Follow-ups card, no person needed |

### `work triage`

[team lead] diagnose a blocked card: retry, split, escalate or amend the card.

`work triage --note <note> [--replace-check <old> <new>] [--add-scope <path>] {retry|split|escalate|amend}`

| Argument | Default | What it does |
|---|---|---|
| `action` | required | The lead's decision. One of: `retry`, `split`, `escalate`, `amend`. |
| `--note` | required | retry: guidance for the next attempt; split: the smaller cards; escalate: why; amend: why the card was wrong |
| `--replace-check` |  | Amend only: replace the check whose command is exactly OLD with NEW (repeatable) |
| `--add-scope` |  | Amend only: add one literal file path inside the team's paths to scope.paths (repeatable) |

### `work director`

[automatic director] decide a card on the director's desk: amend the card, retry it, send a review again, file a narrow correction, release its prerequisite, supersede it, or hand it to the director.

`work director [--by <by>] --note <note> [--replace-check <old> <new>] [--add-scope <path>] [--team <team>] [--host <host>] [--role <role>] {amend|retry|review-again|correct|approve|supersede|owner} [<key>]`

| Argument | Default | What it does |
|---|---|---|
| `action` | required | The decision. One of: `amend`, `retry`, `review-again`, `correct`, `approve`, `supersede`, `owner`. |
| `key` |  | approve: the proposed card to release; supersede: the card on the desk |
| `--by` |  | Supersede only: the card that replaces the one on the desk |
| `--note` | required | amend: why the card was wrong; retry: guidance for the next attempt; review-again: why; correct: the one finding to fix; approve, supersede: why; owner: the decision the director must make, with two or three options, the recommended one first |
| `--replace-check` |  | Amend only: replace the check whose command is exactly OLD with NEW (repeatable) |
| `--add-scope` |  | Amend only: add one literal file path inside any team's paths to scope.paths (repeatable) |
| `--team` |  | Amend only: move the card to this team |
| `--host` |  | Amend only: set requires.host to these worker hosts (repeatable) |
| `--role` |  | review-again only: the review role to send again |

### `work measure`

Measure an image for an art review (needs workcard[art]); prints JSON.

`work measure [--region <region>] [--colour <colour>] [--tol <tol>] [--ref <ref>] [--axis <axis>] [--k <k>] {saturation|pixel_count|luma|palette|palette_distance|seam} <image>`

| Argument | Default | What it does |
|---|---|---|
| `metric` | required | What to measure. One of: `saturation`, `pixel_count`, `luma`, `palette`, `palette_distance`, `seam`. |
| `image` | required | The image file |
| `--region` |  | x,y,w,h in pixels (saturation, pixel_count, luma) |
| `--colour`, `--color` |  | pixel_count: target colour as #rrggbb |
| `--tol` | `16` | pixel_count: Euclidean RGB tolerance (default 16) |
| `--ref` |  | palette_distance: the reference image |
| `--axis` | `x` | seam: x = left/right edges, y = top/bottom. One of: `x`, `y`. |
| `--k` | `6` | palette, palette_distance: number of colours (default 6) |

### `work hook`

Vendor hook entry point (reads JSON on stdin).

`work hook <vendor> <event>`

| Argument | Default | What it does |
|---|---|---|
| `vendor` | required | The vendor whose hook is calling |
| `event` | required | The hook event name |

### `work mcp`

Run the MCP server (stdio) used by the Claude Code and Codex apps.

`work mcp`

<!-- END GENERATED -->

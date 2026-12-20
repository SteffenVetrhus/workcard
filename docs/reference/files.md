# Files and folders

After this page you can find any file Workcard writes: in the control repo, in the Workcard home,
inside a run's worktree, in a code repo, in git, and in the settings folders of Claude Code and
Codex.

Path conventions used below:

| Placeholder | Stands for | Example |
|---|---|---|
| `<owner>__<repo>` | A repository name with `/` replaced by two underscores | `acme__game` |
| `<n>` | The card's issue number | `42` |
| `<gen>` | The generation, counted from 1 | `2` |
| `<run id>` | UTC time, host name and four random characters | `20261128T110133-win-1-tqc1` |
| `<day>` | A date | `2026-11-28` |
| `<slug>` | A milestone name in lower case with other characters replaced | `vertical-slice` |

## The control repo

Every machine keeps a clone of the [control repo](glossary.md) at `control/` in its Workcard home.
Workers and `work` commands change it through commits that they push at once. Do not edit it by hand
while workers run, except `team.toml` through `work team edit`.

A control repo after the offline demo (`work demo`) holds this:

```bash
ls -A1 control
```

```text
.git
README.md
approved
claims
events
history
hostchecks
locks
metrics
runs
spend
tasks
workers
```

The other paths in the table appear when the feature that writes them is first used.

| Path | Holds | Written by |
|---|---|---|
| `team.toml` | The team settings. | `work setup` (creates it), `work team edit`, `work team set`, `work studio apply`. |
| `README.md` | A two-line notice. | The first machine to set up an empty control repo. |
| `tasks/<owner>__<repo>/<n>.json` | The authoritative record of one card: state, generation, holds, verified and accepted commits, reviews, risk, failures and the last 50 history entries. | Whatever changes the card's state: a worker or an `work` command. A card that was never claimed and never changed by a command has no record yet. |
| `claims/<owner>__<repo>/<n>.json` | The claim on a running card: worker, run id, generation, scope and expiry. Removed when the run ends. | The worker that claims the card; its heartbeat renews it. |
| `approved/<owner>__<repo>/<n>.json` | The approval of a card: the title and body that were approved, their hash, who approved it and when. | `work approve`, `work task new`, `work mandate approve`, `work correct`, `work recipe new` with `--approve`, a schedule, the merge queue, and a lead's or the automatic director's amendment. |
| `runs/<owner>__<repo>/<n>/<run id>/` | One run's record: `card.json`, `result.json`, `evidence.json`, `state.json`, `ledger.jsonl`, `checkpoint.md`, `notes.md`. `stale.json` marks a run that lost its claim before it finished. | The worker, at each heartbeat and when the run ends. |
| `runs/<owner>__<repo>/<n>/<run id>-<role>/lead.json` | The cost of one review, triage or director session. | The worker that ran the session. |
| `workers/<host>.json` | One machine's latest heartbeat: vendors, slots, capabilities, running cards, version, pause and update state. | That machine's worker. |
| `events/<day>.jsonl` | One line per state change. `work events` reads it. | Every state change, in the same commit. |
| `history/<day>.json` | Per milestone, the count of done and total cards on that day, for the burn-up chart. | The first worker to pass each day. |
| `spend/<day>/<host>.json` | Tokens and dollars used on that day, per vendor. | The worker, when a run or a review ends. |
| `metrics/<series>/<run id>.json` | The metric values one run reported and how each threshold came out. The series is the card's `series`, or its key. | The worker, when a run that reported metrics ends. |
| `locks/<id>.json` | A person's lock on a file or glob, with owner, reason and expiry. | `work lock`, `work unlock`. |
| `hostchecks/<tree>/<host>-<run id>.json` | Which checks passed or failed on one machine for one exact tree of code. | The worker, with each run; the merge queue. |
| `hostchecks/suspects.json` | The machines marked as [suspect hosts](glossary.md), per capability. | Workers; `work doctor --clear-suspect`. |
| `baselines/<owner>__<repo>/<check id>.json` | The known failing tests of one check on the base branch. `work baselines` lists them. | A run of a card with `baseline: true`. |
| `flakes/<owner>__<repo>.json` | Every test that failed once and passed on a rerun, with a count. | The worker and the merge queue. |
| `main/<owner>__<repo>.json` | The merge queue's record of the base branch: merges since the last full check, the last full check and its failing tests. | The merge queue. |
| `leases/merge/<owner>__<repo>.json` | Which machine runs the merge queue for a repo right now. | The merge queue. |
| `mandates/<slug>.json` | A milestone's mandate. | `work mandate`. |
| `mandate-alerts/<slug>/*.json` | A marker for each limit or warning already announced on the milestone's issue. | The first worker to announce it. |
| `handoffs/<slug>/<sha>.json` | One handoff per candidate commit. `work handoff` prints the three most recent. | The first worker to see the candidate ready. |
| `feedback/<slug>/*.json` | Each `work feedback` entry for a milestone. | `work feedback`. |
| `sources/<owner>__<repo>/<n>.json` | A plain issue that was planned from: the epic filed for it, earlier epics, and which comments the source has been sent. Keeps a source from being planned twice. | `work plan --from`, the MCP tool `foreman_plan_context`, the worker. |
| `followups/<scope>.json` | The follow-up notes collected for one Follow-ups card. | The worker, when a card with follow-up notes is accepted. |
| `limits/<vendor>.json` | A vendor's usage limit: the message and when it lifts. | The worker that hit the limit; `work limits clear <vendor>` removes it. |
| `notify/<id>.json` | One record per notice: its text, whether it was sent and how many posts were tried. | The first worker to see the event. |
| `schedules/<name>/<day>.json` | A marker that a `[[schedules]]` entry was filed that day. | The first worker to file it. |
| `standing.json` | The standing rules added with `work rule add`. | `work rule add`, `work rule remove`. |
| `paused.json` | The team-wide pause: who, when and why. Removed on resume. | `work pause --all`, `work resume --all`. |
| `paused-hosts/<host>.json` | A pause of one machine set from another. Removed on resume. | `work pause --host <name>`, `work resume --host <name>`. |

Inside the clone's `.git` folder, Workcard keeps three files of its own (`fm-dirty`, `fm-refreshed`,
`fm-rescued.json`) and the refs `refs/foreman/rescued/*`, which hold hand-made commits that
conflicted with the remote. They are local to one machine and never pushed.

## The Workcard home

The [Workcard home](glossary.md) is `~/.workcard`, or the folder named in `WORKCARD_HOME` or by
`work --home <folder>`. On a machine set up before the rename, when `~/.workcard` does not exist and `~/.foreman`
does, the home is `~/.foreman`; nothing is moved. One worker runs per home. A home after the offline demo holds this:

```bash
ls -A1 .
```

```text
control
empty-hooks
repos
repos-accept
worker.toml
worktrees
```

### Settings and state files

| Path | Holds | Written by |
|---|---|---|
| `worker.toml` | This machine's settings. | `work setup`, which creates it and keeps an existing one, adding only what it detects and the file lacks; you, in an editor. |
| `worker.toml.bak` | The `worker.toml` as it was before the last `work setup` that changed it. | `work setup`. |
| `worker.pid` | The process id of the running worker. A second worker on the same home refuses to start. | `work worker start`. |
| `worker.log` | Every line the worker prints. | `work worker start`. |
| `worker.service.log` | The background worker's output on macOS. | launchd, after `work worker install`. |
| `worker-task.xml` | The Task Scheduler definition on Windows. | `work worker install`. |
| `PAUSED` | A marker: this machine claims nothing new. Removed on resume. | `work pause`, `work worker pause`, `work update`, the automatic update. |
| `control.lock` | A lock that lets one process at a time use the `control/` clone. | Every `work` process. |
| `whoami.json` | Your GitHub login, cached for 12 hours. | Any command that needs to know who you are. |
| `notify-posted.json` | Notices posted from this machine and not yet recorded in the control repo. | The worker. |
| `managed-agents.json` | The agent and environment ids a `managed` adapter created. | The worker, on the first Managed Agents run. |
| `update.log` | The output of every update on this machine. | `work update`, the automatic update. |
| `update.ps1`, `update.sh` | The script the last update ran (PowerShell on Windows, shell elsewhere). | `work update`, the automatic update. |
| `update.lock` | A marker that an update is replacing Workcard. While it exists every `work` command exits with code 75. Ignored after 20 minutes. | The update script. |
| `UPDATE-FAILED` | Why the last update failed and where its log is. Removed by the next update that succeeds. | The update script. |
| `update-attempts.json` | The last 30 automatic updates this machine started and how each ended. | The automatic update. |
| `vendor-holds.json` | The vendors held on this machine after a run that did no work, each with its reason and end time. Delete it to lift every hold. | The worker. |

### Folders

| Path | Holds | Written by |
|---|---|---|
| `control/` | The clone of the control repo. | `work setup`; every `work` command. |
| `repos/<owner>__<repo>/` | The worker's clone of a code repo. Worktrees are created from it. Its `.git/info/exclude` lists `.foreman/` and `.claude/settings.local.json`. | The worker. |
| `worktrees/<owner>__<repo>/<n>-g<gen>/` | The worktree of one generation of one card. | The worker. See "Which worktrees are kept" below. |
| `warm/<owner>__<repo>/w<i>/` | Reused checkouts that keep Unity's `Library/` between runs. Only with `[unity] warm_worktrees`. | The worker. |
| `reviews/<owner>__<repo>/` | A detached checkout of the reviewed commit for each running review. Removed when the review ends. | The worker. |
| `repos-accept/<owner>__<repo>/` | A blob-less clone used only to create the accepted tag, with `<owner>__<repo>.lock` beside it. | `work accept`, the worker. |
| `merge/<owner>__<repo>/` | The merge queue's clone: merges and the checks on the merged result run here. | The merge queue. |
| `merge-dry/<owner>__<repo>/` | The clone for the merge preview that `work accept` prints. | `work accept`. |
| `plan/<owner>__<repo>/` | A clean checkout of the base branch that leads read while planning. | `work studio plan`. |
| `cache/` | The cached GitHub issue listing (`issues-<owner>__<repo>.json`), the rate-limit state (`rate-limit.json`) and `notice-*` markers. | Every `work` command that lists issues. |
| `queue/<owner>__<repo>/` | The file queue: `<n>.json` per card, `<n>.comments.json`, `prs.json`. Only with `[queue] backend = "file"`, and only when `[queue] path` is not set. | Every `work` command. |
| `unity-library/<owner>__<repo>/<path>/` | This machine's copy of Unity's `Library/` folder. Only with `[unity] library_cache` or a card's `library_cache`. | The worker, after a run whose Unity work passed. |
| `host-slots/unity/<i>.lock` | One lock file per Unity slot. A run, the merge queue and `work unity test` all take one. | Whatever starts the Unity editor. |
| `limited/<run id>/` | The run folder of a run that was given back because its vendor was over its usage limit. | The worker. |
| `agent-settings/<owner>__<repo>/<n>/<run id>/` | `claude-permissions.json`: the commands one Claude Code run may use. Kept outside the worktree so the agent cannot edit it. | The worker. |
| `empty-hooks/` | An empty git hooks folder, used so that Workcard's own commits and merges run no git hook. | The worker. |

### Which worktrees are kept

| Worktree | Kept |
|---|---|
| The generation that is running | Yes |
| The verified generation of an open card | Yes |
| A failed generation of an open card | By the top-level setting `keep_failed_worktrees`: `"latest"` (default, the newest per card), `"all"` or `"none"`. At most `max_failed_worktrees` (default 10) stay on a machine; the oldest go first. |
| Any generation of a card that is merged, done, cancelled or superseded | For `[defaults] gc_days` days after its last change (default 0: removed on the next clean-up). |
| A warm Unity checkout | Always |

## Inside a run's worktree

Each run has a run folder, `.foreman/`, at the root of its worktree. Git ignores it, so it is never
part of the change. The `work` commands an agent runs find it through the `WORKCARD_RUN_DIR` variable,
or by looking for `.foreman/card.json` above the current folder.

**How to tell that a session is a card run.** `WORKCARD_RUN_DIR` is set in the environment of every agent
session Workcard starts, and `WORKCARD_CARD` names the card in a build session (see
[The card's context](environment-variables.md#the-cards-context)). A cloud session has no such variables:
there the brief, `.foreman-task.md`, is at the root of the repository. These are stable, so a repo's own
instructions (`CLAUDE.md`, `AGENTS.md`) can rely on them. Do not go by the presence of a `.foreman/` or
`.workcard/` folder: a repo keeps its recipes in one of them.

Only what a run itself puts into `.foreman/` is exempt from the scope rules. A file the repository tracks
there, such as `.foreman/director.md` in a repo that has not moved it (see [In a code repo](#in-a-code-repo)),
is a file like any other: an edit outside the card's scope gets the scope warning. A new file in
`.foreman/` is never committed.

| Path | Holds | Written by |
|---|---|---|
| `.foreman/card.json` | The card as this run received it, with its key, run id, vendor, host, branch, generation and base commit. | The worker, at the start. |
| `.foreman/TASK.md` | The brief. | The worker. |
| `.foreman/PROMPT.md` | The brief again, for an adapter with `prompt = "file"` or a prompt too long for a command line. | The worker. |
| `.foreman/agent.log` | The agent's output, with secrets removed. | The worker. |
| `.foreman/job.log` | A job runner's output. | The worker. |
| `.foreman/state.json` | The running totals: tool calls, tokens, dollars, files changed and the budget warnings given. | The worker and the hooks it installs for the agent. |
| `.foreman/ledger.jsonl` | One line per recorded event, such as a tool call or a usage report. | The worker and the hooks it installs for the agent. |
| `.foreman/checkpoint.md` | Progress notes. A later generation of the card reads the latest. | `work checkpoint`. |
| `.foreman/notes.md` | Notes for the director. Posted on the issue when the run ends. | `work note`. |
| `.foreman/done.json` | The agent's summary. | `work done`. |
| `.foreman/metrics.json` | Numbers the run reported, as one JSON object. | Checks, scripts, `work unity test`, job runners. |
| `.foreman/artifacts/` | A job's output files, and on an agent card whatever its checks produce for the reviewer: the worker empties the folder before it verifies and publishes what is in it afterwards. Any `metrics*.json` at its top is read as metrics, kept, and not published. | Job runners, the Unity package, checks. |
| `.foreman/unity-test/` | The log and results of `work unity test` when it runs inside a run. | `work unity test`. |
| `.foreman/evidence.json` | The evidence: tested commit, each check's result, tool versions, artifact hashes. | The worker, after the checks. |
| `.foreman/result.json` | The run's outcome: state, checks, usage, cost, risk. | The worker, at the end. |
| `.foreman/STOP` | A request to wrap up, written when the run passes its backstop. | The worker. |
| `.foreman/evidence/` | Copies of the run's images and reports for a reviewer to open. | The worker, before a review. |
| `.foreman/review-<role>/` | One review session of that role. | The worker. |
| `.foreman/lead-review/` | The lead's review session. | The worker. |
| `.foreman/lead-triage/` | The lead's triage session. | The worker. |
| `.foreman/director/` | The automatic director's session. | The worker. |
| `.claude/settings.local.json` | The hooks that count a Claude Code run's tool calls. Git ignores it. | The worker, before a Claude Code run. |
| `.foreman-task.md` | The brief for a cloud session. See "Git names" below. | The worker. |

A session folder (`review-<role>`, `lead-review`, `lead-triage`, `director`) holds its own
`card.json`, `TASK.md`, `agent.log`, `state.json` and `ledger.jsonl`, plus:

| File | Holds | Written by |
|---|---|---|
| `verdict.json` | The review verdict and its note. | `work verdict`, or the worker from the session's output. |
| `triage.json` | The lead's triage decision. | `work triage`, or the worker from the session's output. |
| `director.json` | The automatic director's decision. | `work director`, or the worker from the session's output. |
| `TIMEOUT` | A marker that the session ran out of time. | The worker. |
| `EXIT` | The session's exit code. | The worker. |
| `result.json` | A marker that the session is over. | The worker. |

## In a code repo

Workcard reads these files from the code repo. It writes only `AGENTS.md` and `CLAUDE.md`, and only
when you run `work integrate repo`.

The repo's own files for Workcard live in `.workcard/`. They used to live in `.foreman/`, which is also
the folder every run works in, and git ignores that folder in a worker's clone: a card could not add a
recipe there. Recipes, `director.md` and `validation.json` are still read from `.foreman/` when
`.workcard/` has none, and `work doctor` names a repo that has not moved them. To move them:
`git mv .foreman/recipes .workcard/recipes`, and the same for the other files.

| Path | Holds | Read by |
|---|---|---|
| `.workcard/recipes/*.yml` | The repo's own [recipes](recipes-and-runners.md). Read from `.foreman/recipes/` while `.workcard/recipes/` holds none. | `work recipe`, schedules. |
| `.workcard/planner-rules.md` | Card-writing rules for this repo. Any path works: name it in `[planner] rules_file` in `team.toml`. Cut at 12,000 characters. | Every planning prompt, and the MCP tool `foreman_plan_context`. |
| A review bar file | What a review must hold work to. No fixed path: name it in `[reviews] bar_file`. Cut at 12,000 characters. | Every review Workcard starts. |
| `.workcard/director.md` | Standing rules for the automatic director. Read as committed at the run's base commit; `.foreman/director.md` is read when this file is not there. Cut at 24,000 characters. | The automatic director. |
| `.workcard/studio.toml` | A proposal for the `[studio]` and `[teams.*]` tables. Any path works. It takes effect only when someone runs `work studio apply <file>`. | `work studio apply`. |
| `.workcard/validation.json` | Asset budget and hygiene rules for the Unity package's `Foreman.Tools.Editor.Validate.Run`, relative to the Unity project. `.foreman/validation.json` is read when this file is not there. | The Unity package. |
| `.claude/skills/<name>/SKILL.md` | A procedure. Inlined into the brief of every card that names it in `skills`, or whose team does. Cut at 24,000 characters. | The worker. |
| `.claude/skills/<role>-review/SKILL.md` | The procedure for reviews of that role. | The worker. |
| `.claude/rules/*.md` | Repository rules with a `paths:` list in their front matter. A rule whose paths touch the card's scope is inlined into the brief. Each is cut at 6,000 characters. | The worker. |
| `.claude/agents` | Reviewer definitions. Review briefs tell the reviewer to apply the one that fits the work. | The reviewing agent. |
| `AGENTS.md`, `CLAUDE.md` | The repo's own instructions for agents. `work integrate repo` adds a marked Workcard section and never changes text outside the markers. | Agents; written by `work integrate repo`. |

## Git names

| Name | Where | What it is |
|---|---|---|
| `fm/<owner>/<repo>/<n>/g<gen>` | Branch in the code repo | One generation's work. The worker pushes exactly the tested commit to it. A branch is never reused or deleted by a later generation. |
| `fm/<owner>/<repo>/<n>/g<gen>-agent` | Branch in the code repo | The handoff branch for a cloud session: the run's base plus one commit that adds `.foreman-task.md`. The session pushes its result here. The worker removes the brief file before it commits the result. |
| `fm/accepted/<owner>/<repo>/<n>` | Tag in the code repo | The accepted commit of a card. Created before the acceptance is recorded. Moved only for a merge fix that the merge queue sent back for a new generation and that was accepted again. |
| `fm-artifacts` | Release tag in the `[artifacts] repo` repository | One rolling release that holds the artifacts of jobs and checks, with `[artifacts] store = "gh-release"`. Each asset is named `<owner>__<repo>-<n>-<run id>-<file>`. |
| `Foreman-Run: <run id>` | Commit message trailer | Marks the commit a run made. |
| `Foreman-Done: <run id>` | Commit message trailer | Marks the commit a cloud session pushed as its result. |
| `fm-merge`, `fm-dry`, `fm-main-check` | Local branches in the `merge/` and `merge-dry/` clones | Working branches of the merge queue. Never pushed. |

With `[artifacts] store = "lan"`, artifacts are copied to
`<[artifacts] path>/<owner>__<repo>-<n>-<run id>/`. With `store = "none"` (the default) they stay in
the worktree and the run reports their paths. A file a check left in a subfolder of the artifacts folder
keeps that subfolder under the shared folder; in a release asset's name `/` becomes `-`.
`[artifacts] keep_days` removes the stored files of finished cards.

## Outside the Workcard home

`work setup` installs the pieces below for each vendor CLI it finds on the machine. `work integrate`
installs them on request. Without `--force`, a skill or command file that exists and differs is
skipped, and so is an existing Codex MCP entry.

| Command | Writes |
|---|---|
| `work integrate claude` | `~/.claude/skills/foreman/SKILL.md`; `~/.claude/commands/work-approve.md`, `work-breakdown.md`, `work-recipe.md`, `work-status.md` and `work-task.md`; an MCP server named `foreman` at user scope, registered through `claude mcp add-json`. `CLAUDE_CONFIG_DIR` replaces `~/.claude`. |
| `work integrate codex` | `~/.codex/skills/foreman/SKILL.md`; the same five files under `~/.codex/prompts/`; a `[mcp_servers.foreman]` table in `~/.codex/config.toml`. `CODEX_HOME` replaces `~/.codex`. |
| `work integrate all` | Both of the above. |
| `work integrate claude-plugin --out <folder>` | A Claude Code plugin and a local marketplace in `<folder>` (default `foreman-claude-plugin`): `.claude-plugin/marketplace.json`, `foreman/.claude-plugin/plugin.json`, `foreman/.mcp.json`, `foreman/skills/foreman/SKILL.md` and `foreman/commands/work-*.md`. |
| `work integrate repo --out <repo folder>` | The marked Workcard section in that folder's `AGENTS.md` and `CLAUDE.md` (default: the current folder). |
| `work worker install` | Windows: a scheduled task named "Workcard Worker". macOS: `~/Library/LaunchAgents/com.workcard.worker.plist`. Linux: `~/.config/systemd/user/workcard-worker.service`. |

The skill, the MCP server, its `foreman_*` tools and the plugin keep the tool's first name, so permission rules
such as `mcp__foreman__foreman_done` stay valid. A machine set up before the rename has its worker registered as
"Foreman Worker", `com.foreman.worker` or `foreman-worker.service`: `work worker install`, which every update runs,
removes that registration and makes the one above. It also points an MCP server entry that still starts the old
install's Python at this one.

The MCP server entry for Claude Code and Codex starts `python -m workcard mcp` with the Python that
ran the command. When `WORKCARD_HOME` is set at install time, the entry carries it. The plugin's
`.mcp.json` starts `workcard mcp` instead, so `workcard` must be on `PATH` on each machine that installs it.

## See also

- [States, outcomes and event names](states.md): what the records on this page mean.
- [Configuration reference](configuration.md): `team.toml` and `worker.toml`.
- [Environment variables](environment-variables.md): `WORKCARD_HOME` and the variables a run receives.
- [The control repo](../explanation/control-repo.md): why state lives in git.
- [Recipes and job runners](recipes-and-runners.md): what job runners write into `artifacts/`.

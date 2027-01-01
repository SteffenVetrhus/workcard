# Troubleshoot

After this page you can find out why a card or a machine is not moving and what to type to get it
moving again. Find the heading that matches what you see.

Three commands answer most questions:

| Command | Shows |
|---|---|
| `work why <n>` | One card: who has the next move, and every reason it is not running |
| `work status` | The machines; `work status --board` lists the cards, `work status -v` adds detail per machine |
| `work doctor` | This machine's setup, with a fix for each problem |

Commands take the card number alone (`work why 42`). With several code repos configured, write
`acme/game#42`. The output below comes from the demo (`work demo`), whose one machine is called
`demo-laptop`, and is shown with `--plain`.

## A card is ready and nothing runs it

```bash
work why 5
```

```text
#5  Marsh fog volumes
  next move: nobody yet: no worker has taken it: demo-laptop: Waiting: locked by you@demo: Assets/Scenes/Marsh*. (as of just now)
  - demo-laptop: Waiting: locked by you@demo: Assets/Scenes/Marsh*.
  label fm:ready, control state not started

Next: work status (the machines)
```

The `next move:` line says who has to act. Each line below it is one finding: a reason recorded in
the control repo, or the reason one machine gave on its last pass for not starting the card.
`work why 5 -v` adds each machine's idle note and its slots.

| Reason | What to do |
|---|---|
| `locked by <owner>: <pattern>` | A person holds a [lock](../reference/glossary.md). `work locks` lists them; `work unlock <pattern>` releases one. |
| `waits for #12 to be accepted (it is verified)` | Accept or fix the dependency. |
| `<card> (verified) holds exclusive paths ...`, `group <name> is held by <card>` | The hold ends when that card merges or is cancelled. See [Coordinate parallel work](coordinate-parallel-work.md). |
| `scope overlaps <card>, running on <machine> until <time>` | Wait for that run, or narrow one card's scope. |
| `Pinned to WIN-2 (requires.host); this is WIN-1.` | Start a worker on that machine, or move the card with `work pin`. |
| `This machine lacks: unity-6000.` | That machine has no such capability. When every machine says so, add it to one. See [Add a machine](add-a-machine.md). |
| `All agent slots on this machine are busy.` | Wait, or raise `[slots]` in that machine's `worker.toml`. |
| `This machine is too busy to start this work: ...` | The machine is past `max_cpu_percent`, `min_free_ram_gb` or `min_free_disk_gb`. |
| `No agent matching 'codex' is available on this machine` | That machine does not have the vendor the card names. |
| `codex reached its daily token cap.` | A [spending cap](../reference/glossary.md) is used up. See [Money](../explanation/money.md). |
| `codex is over its usage limit until ...` | See [A vendor is over its usage limit](#a-vendor-is-over-its-usage-limit). |
| `Milestone <name> is frozen (only P0 or hotfix cards run).` | See [Milestones, recipes and schedules](milestones-recipes-schedules.md). |
| `Mandate limit: ...` | The mandate's attempts or spend are used up. See [Approve a milestone](approve-a-milestone.md). |
| ``Holding: main is red (<card>); fix first (`[merge] on_red`)`` | See [Enable the merge queue](enable-the-merge-queue.md). |
| `the whole team is paused by <login>` | `work resume --all` |
| `paused on WIN-1 (work worker resume there)` | Run `work worker resume` on that machine. |
| ``Labelled ready but the control repo says blocked (`work retry <key>` sends it back to ready)`` | The GitHub label lags the control repo, which decides. Run the `work retry` shown. |
| ``Labelled ready but the control repo says verified (nothing to retry: ...)`` | The same for any other state. A worker sets the label back on its next pass; `work why <key>` says what the card waits for. |
| `no worker is reporting` | See [A machine shows as silent](#a-machine-shows-as-silent-or-busy-when-it-is-off). |
| `nothing blocks it; the next worker pass should claim it` | Wait one pass. |

To see every machine at once:

```bash
work status
```

```text
Workcard   Sat 28 Nov 11:04   merge queue: 3

MACHINES
 *  demo-laptop  0/2 idle  workcard 0.1.0+unknown
     free slot: 1 ready, none fits (1 locked by a person)

BOARD    1 ready, 1 blocked
LIMITS   demo ok
SPEND    today 0 tokens, billed this month $0.00

More: work status --board (the cards), work studio (what waits for you), work why <n>, work status -v
```

A machine with a free slot says why it builds nothing: the number of ready cards and the kinds of
reason, most common first. `work status --board` prints the reason next to each ready card.
[Scheduling](../explanation/scheduling.md) explains how a worker chooses.

| Kind | The machine's reason |
|---|---|
| `locked by a person` | A person's lock covers the card's paths. `work locks` lists the locks. |
| `wait on cards` | The card waits for a dependency, or another card holds its group, its exclusive paths or files in its scope. |
| `pinned elsewhere` | `requires.host` or `work pin` names another machine. |
| `need tools` | The machine lacks a capability the card needs. |
| `need another agent` | The card names a vendor this machine does not have. |
| `wait for approval` | The card is not approved, or was edited after its approval. |
| `vendor limit` | The vendor is over its usage limit. |
| `budget` | A spending cap is used up. |
| `low disk` | Free disk space is under `min_free_disk_gb` (default `5`). |
| `low memory` | Free memory is under `min_free_ram_gb` (default `2`). |
| `machine too busy` | The processor load is over `max_cpu_percent` (default `90`). |

A reason that fits none of these is counted under its own first words, such as
`all agent slots on this machine are busy`.

## A card is blocked

```bash
work why 6
```

```text
#6  Playtest Ashen Marsh
  next move: you: its checks failed (work retry after fixing it)
  x blocked: see its last run comment (work retry after fixing it)
  label fm:blocked, control state blocked

Next: work retry 6 (once the cause is fixed)
```

`work why` prints the reason, each failing check with its exit code and the tests it named. The run
comment on the issue has the full check table.

| Reason starts with | Cause | Fix |
|---|---|---|
| (failing checks listed) | A check failed on the run's commit. | Fix the card or the code it depends on. |
| `no changes: nothing to review` | An agent run changed nothing. Only jobs and parent cards may end without a change. | Cancel the card, or fix it. |
| `invalid card:` | See [A ready card moved to blocked without running](#a-ready-card-moved-to-blocked-without-running). | Fix the card's text. |
| `pre-flight:` | A check fails on the untouched base commit. | Fix the base. The card goes back to ready by itself when the base branch moves. |
| `blocked: tooling:` | The machine or the agent CLI failed, not the change. | See [tooling blocks](#tooling-blocks). |
| `stopped: blocked 2 times in a row` | See [the same block twice](#the-same-block-twice). | Edit the card, or retry it. |

When the cause is fixed:

```bash
work retry 6
```

```text
back to ready; the next free worker starts a new generation
Next: work why 6 (where it stands)
```

`work retry`, like the dashboard's Retry, also clears old check failures, the count of tooling blocks
and a repeat stop. A blocked card runs again only after a retry, with these exceptions: Workcard
retries tooling blocks and pre-flight blocks itself, and a lead's
[triage](../reference/glossary.md) or a mandate may send a card back.

### Tooling blocks

A [tooling block](../reference/glossary.md) says nothing about the card. Its reason is one of:

| Reason | Cause |
|---|---|
| `blocked: tooling: the agent was refused <n> tool(s): ...` | The agent could not run commands it needed, so it could not build or test. |
| `blocked: tooling: the <vendor> agent exited with code <n> and changed nothing` | The agent CLI failed at once. |
| `blocked: tooling: the <vendor> agent cannot work on <machine>: Not logged in ...` | The agent's output says it is not logged in or has no valid key. |
| `blocked: tooling: the <vendor> agent started on <machine> and stopped without a single tool call or token` | The agent CLI ended without doing anything, whatever its exit code. Only for vendors that report tool calls and tokens (Claude Code, Codex). |
| `blocked: tooling: the <vendor> agent closed its stdin before taking the prompt` | The CLI does not read the prompt from stdin. |
| `blocked: tooling: the repository's setup step <command> failed on <machine>: ...` | A `setup` command under `[[repos]]` failed, or left a file that git does not ignore. The agent was not started. |
| `blocked: tooling: the run crashed on <machine>: ...` | A worker step raised an error, for example a GitHub or network failure. |

What Workcard does with it:

- The run does not count toward a mandate's `max_attempts`. When the agent made a commit, it is
  pushed to the card's branch so the work survives.
- A refused report tool (`foreman_done`, `foreman_note`) is not a tooling block when the run's
  checks passed.
- The card goes back to ready by itself `[defaults] tooling_retries` times in a row (default 2),
  each time after `[defaults] tooling_retry_minutes` (default 5). Both are in `team.toml`;
  `tooling_retries = 0` turns the retries off. The comment on the issue says
  `automatic retry 1 of 2, not counted toward max_attempts`. Any machine may take the retry.
- When the retries are used up, the block goes to the team's lead for triage, then to the director.
- Under a mandate, three tooling blocks in a row stop the card until a person runs `work retry`.

To fix the cause, allow what the agent needs (`[adapters.claude] allow` in `team.toml`) or repair
the machine, then run `work retry`. See [Add an agent CLI](add-an-agent-cli.md).

### The same block twice

A card that is blocked twice in a row for the same cause, while its approved text did not change, is
stopped. The cause is the reason class (`no-changes`, `checks`, `forbidden`, `binary`, `metrics`,
`evidence` or `scope`) together with the failing commands.

- No mandate retries it, no lead triages it and no worker claims it, whatever moves it back to
  ready.
- It shows on the director's desk as an escalation, the issue gets one comment that names the
  cause, and `work why` says
  `stopped: blocked 2 times in a row for the same cause (...) on the same card text`.
- Tooling blocks, pre-flight blocks and lost claims neither count nor break the streak. Any other
  outcome ends it.

Another run would block the same way, so change something first: edit the card and approve the edit
with `work approve`, or run `work retry` to send it again as it is.

## A ready card moved to blocked without running

A ready card that no worker can ever run, for example one with a `<sha>` placeholder in a check or
with invalid YAML, is moved to blocked with the error on the issue. Its reason reads
`invalid card: <error> (fix the card text, then work approve and work retry)`.

Fix the text of the issue, then approve the new text and retry:

```bash
work approve 42
work retry 42
```

A proposed card whose text does not parse is never released. `work approve`, on the card or on its
parent, releases the other cards, names the broken one with the line to fix, and exits with code 1:

```text
released to fm:ready: nothing
  #7: NOT RELEASED, the card does not parse: invalid YAML (mapping values are not allowed here); line 2: a colon and a space inside an unquoted value starts a new key; quote the value: write 'goal: "Add the hut: the one by the pier"' instead of 'goal: Add the hut: the one by the pier'
1 card(s) were NOT released because their text does not parse: #7. Fix the line named above in each, then run work approve again.
```

Until it is fixed, `work status` counts the card as waiting for you and `work status --board` lists it:

```text
...
WAITING FOR YOU (1)
  #7  ?  Bog witch hut  INVALID CARD: invalid YAML (mapping values are not allowed here); line 2: a colon and a space ; fix the issue body
...
```

`work task lint 7` prints the corrected line. See [Write a card](write-a-card.md).

## A card says NOT APPROVED or will not start

Editing a card after it was approved voids the approval. Workers refuse the card until the new text
is approved. Each view words it differently:

| Where | Text |
|---|---|
| `work status --board`, under `WAITING FOR YOU` | `ready but not approved (edited since approval?): needs work approve` |
| `work why 5` | `not approved at its current text (edited since?): work approve 5` |
| `work status --full` | `NEEDS YOU` and `NOT-APPROVED` on the card's line |
| `work retry` | `NOT APPROVED: the card changed since approval (or was never approved); run work approve <card>` |

```bash
work approve 5
```

```text
#5 Phase 1: summon bog wisps (fm:ready) was edited since it was approved:
    ...
Approve the text #5 has now? [y/N] y
re-approved after an edit: #5
```

It prints what changed and asks first; without a terminal it needs `--yes`. For a card that is
blocked, running or verified, a second line names the command that builds the new
text. See [Approve again after an edit](plan-and-approve-work.md#approve-again-after-an-edit).

Other lines under `WAITING FOR YOU` name cards that cannot start for another reason:

| Text | Meaning |
|---|---|
| `will not start: milestone '<name>': Mandate limit: ...` | The mandate's attempts or spend are used up. See [Approve a milestone](approve-a-milestone.md). |
| `will not start: milestone '<name>' is frozen (only P0 or hotfix cards run)` | The milestone has reached its freeze date. |
| `correction for #12: needs work approve` | A correction waits for release. See [Review and accept](review-and-accept.md). |

## A review never produces a verdict

Workcard sends a dispatched review again when it ends without a verdict: at most
`[reviews] max_attempts` times per commit and role (default 3), `[reviews] retry_minutes` apart
(default 5). The next attempt goes to another reviewer when one can run: the role's
`[reviews.<role>] fallback` vendors, then another local vendor. After the last attempt the card
waits for a person, or for the automatic director when one is set.

```bash
work why 42
```

Under `reviews still out:` it shows one line per role. After the last attempt the line reads
`<role> review: tried 3 times and stopped (...)`, with how each attempt ended and the two ways out:

| Ending | Meaning |
|---|---|
| `ended with no verdict` | The session finished and recorded nothing. |
| `ran out of time` | The session was stopped at twice `[studio] lead_minutes` (default 15). |
| `was void` | The reviewer changed the worktree or moved `HEAD`. |
| `failed to run` | The session could not start or raised an error. |
| `was interrupted`, `could not run on that machine`, `did not run: the vendor is over its usage limit` | Not counted as an attempt. |

To look further, go to the machine named in the line:

- `worker.log` in the Workcard home has one line per attempt:
  `<card>: the <role> review ended with no verdict (<vendor> wrote no verdict); attempt 2 of 3`.
- The attempts are recorded in the control repo, in `tasks/<owner>__<repo>/<n>.json` under
  `review_dispatch`: for each role the commit, the count and a `history` with the time, machine and
  ending of each attempt.
- The session of a dispatched role runs in `reviews/<owner>__<repo>/<n>-<role>/` in the Workcard
  home. Its brief (`TASK.md`), its output (`agent.log`) and `verdict.json` are in
  `.foreman/review-<role>/` there. The folder is removed when the attempt ends, so read it while the
  review runs.
- Run `work doctor` on that machine. It checks that each vendor's command starts and, on Windows, what
  the Codex sandbox cannot reach. See [Add an agent CLI](add-an-agent-cli.md).

Then send the review again, or record the verdict yourself:

```bash
work review-again 42 --role independent
```

```bash
work review 42 --sha 3f9c2ab --role independent --verdict pass --note "Read the diff and ran the checks"
```

`work review-again` works only on a verified card. It starts the review with no attempts used.

## Checks fail on one machine only

A [suspect host](../reference/glossary.md) is a machine whose checks fail on code that passes on
another machine. Workcard finds it by itself; there is nothing to configure.

- Each check result is recorded per tree (the code itself, `git rev-parse <commit>^{tree}`) under
  `hostchecks/<tree>/` in the control repo. A build's and a pre-flight's results are recorded with
  the run. The merge queue's are recorded only when a check failed, when another machine's failure
  on that tree is on record, or when this machine has strikes to clear.
- `passed`, `no_new_failures` and `flaky` count as passes; `failed` counts as a failure. A check
  that timed out or was stopped says nothing about the machine and is not recorded, although its
  status is `failed`. Nor is a check that did not run: one after the first failure, or one the
  merge queue skipped.
- A strike is one command that this machine failed and another machine passed on the same tree. The
  machine is marked suspect for the command's capability (`dotnet`, `python`, `os-windows`, `unity`
  and so on) once its strikes name two different cards within 72 hours. One flaky test must not take
  a machine out of service.
- A marked machine is offered no card that needs the capability, through `requires.caps` or through
  the program of a check or a `generate` step. Everything else still runs there.

Where it shows:

| Where | Text |
|---|---|
| `work why <n>` | `This machine is suspect for dotnet: ...` |
| `work status --full` | `SUSPECT for dotnet (work doctor)` on the machine's line |
| `work doctor` | A `suspect <machine>` warning with the cards and the command |

The mark clears itself when the machine next passes a check of that capability with the same
program and subcommand as a struck one (`dotnet test`), with nothing of that capability failing in
the same run. That pass usually comes from its merge queue. To clear it by hand after fixing the
machine:

```bash
work doctor --clear-suspect WIN-1:dotnet
```

`work doctor --clear-suspect WIN-1` clears every capability. Failures from before a clear are never
counted again. The marks are in `hostchecks/suspects.json` in the control repo.

## One vendor fails on one machine

When a vendor's CLI is broken on one machine (a bad login, an API error at start), its run ends at once
with one of the agent [tooling blocks](#tooling-blocks). The attempt is not counted, and the worker
holds that vendor on that machine: for 30 minutes after the first such run, then twice as long after
each further one in a row, up to 4 hours. While the hold lasts the machine offers the vendor no card;
its other vendors and the other machines take the retry. The owner gets one `owner` notice for the
first hold. A later run of the vendor there that does work lifts the hold.

`work doctor` on that machine shows a hold as a warning named `vendor <vendor> held`, with the reason
and when it ends, and `work status` lists the vendor as unavailable there. After you fix the vendor (for
Claude Code, run `claude` and `/login`), delete `vendor-holds.json` in the Workcard home to lift the hold
at once.

To move a card off the machine yourself, pin it to another one. A pin keeps the card's text and its approval.
If the card is blocked, retry it afterwards:

```bash
work pin 42 --host WIN-2
work retry 42
```

`work pin 42 --clear` removes the pin. To keep the card off the vendor on every machine, add the
vendor to the card instead; this is an edit, so approve the card again:

```yaml
requires:
  exclude_vendors: [codex]
```

Then repair the vendor on the broken machine: `work doctor` there checks that each vendor's command is
on `PATH` and that its environment variables are set.

## A vendor is over its usage limit

A vendor is one account, whichever machine starts it. When a session ends because the account is
over its usage limit, Workcard records that for every machine and routes work around it.

```bash
work limits
```

`work status` shows the vendor on its `LIMITS` line (`work status --full` prints a `LIMIT:` line), and
`work status -v` lists it as `unavailable` on each machine that has it.

What Workcard does while the limit lasts:

- **The run that met the limit is not counted.** A build goes back to ready with one comment
  (`` `codex` is over its usage limit until ...; this card was not attempted ``). A review, a lead's
  review or triage and an automatic director's turn are given back without using an attempt.
- **Builds** go to the next vendor in `prefer`. A card that names the limited vendor waits.
- **A dispatched review** uses its `[reviews.<role>] fallback` vendors, then any other local vendor
  of another family than the builder.
- **A lead** is replaced by the first usable `[studio] lead_fallback` vendor, and the comment says
  so (`Lead review by claude (codex is over its usage limit)`). The automatic director uses
  `[studio] director_fallback` the same way. When no listed vendor can run on the machine, another
  local vendor of a family that is not limited stands in, never a cloud session or a vendor billed
  per use.
- With no stand-in, the review is held, not counted, and sent again by itself when the limit lifts.

```toml
[limits]
default_wait_minutes = 60          # default 60

[studio]
lead_fallback = ["claude"]         # default: none
director_fallback = ["claude"]     # default: none
```

How the limit is found and kept:

- It is read from the vendor's own error only: an error event or failed result in the CLI's JSON
  output, an HTTP 429 with its retry time, or, for a CLI that prints no events, a refusal on its
  last line after a non-zero exit and no tool use. An agent that writes "usage limit" in its answer
  or in a file triggers nothing.
- The record is `limits/<vendor>.json` in the control repo: `vendor`, `until`, `message`, `seen_at`,
  `by_host`. `until` is the time the vendor named. When it named none, or one more than 31 days
  away, it is now plus `[limits] default_wait_minutes`. A record whose time has passed is ignored
  and removed.
- A worker reads `[limits]` when it starts. Restart the workers after changing it.
- A notice is sent only when the limit stops the whole board: the `stalled` notice then names the
  limit first.

When the account is topped up or reset early:

```bash
work limits clear codex
```

Every worker uses the vendor again on its next pass, and held reviews are sent by themselves.

## A machine shows as silent, or busy when it is off

`work status` shows what each worker last reported, not what the machine does now.

```text
Workcard   Sat 28 Nov 11:09   merge queue: 3

MACHINES
 o  demo-laptop  no heartbeat for 5 min (last heard 11:04)  workcard 0.1.0+unknown

BOARD    2 ready, 1 waiting for you
LIMITS   no vendor is up
...
```

- A worker announces when its next heartbeat is due. A busy worker reports every
  `heartbeat_seconds` (default 60); an idle one backs off to as much as
  `idle_heartbeat_max_seconds` (default 3,600). Both are top-level settings, in `team.toml` or, for
  one machine, in `worker.toml`. A machine counts as silent once its record is older than the
  announced interval plus a grace of two heartbeats, at least two minutes.
- Until then, a machine that was switched off still shows its last state, such as `2/2 building`.
  `work status -v` and `work status --full` keep printing a silent machine's last reported slots and the
  cards in them.
- Its claims expire after `lease_ttl_seconds` (default 600). Another worker then returns each card
  to ready with the comment `lease expired (worker went silent)`, and the next run resumes from the
  last checkpoint.
- With Discord notifications set up, a machine that stays silent for
  `[notify] worker_silent_minutes` (default 30; `0` or `false` for no notice) produces one notice.
- When every machine is silent, `work why` says `no worker is reporting`.

On the machine itself:

```bash
work worker status
```

```bash
work doctor
```

A machine that restarted with nobody logged on runs no worker until someone logs on. See
[Add a machine](add-a-machine.md) for the background worker.

## The board stopped

With `[notify] stalled_after_minutes` set in `team.toml` (off unless set), `work status` prints one
line when no card has moved for that many minutes. It starts with
`STALLED: no card can move; <n> open.`, gives up to three reasons with their cards, and may end with
`Unblocks the most: <card> (<n> card(s) wait behind it)`.

A stall means: no worker runs anything, at least one card is ready, blocked, verified or accepted,
and every ready card was refused by every worker that could take it. It is not reported while the
team is paused, while a worker is updating or when no worker is running. A vendor over its usage
limit is named first. A `stalled` notice with the same reasons is sent once the stall has lasted
that long; see [Get Discord notifications](get-discord-notifications.md).

```toml
[notify]
stalled_after_minutes = 45
```

Start with the card after `Unblocks the most` and run `work why` on it.

## `work` exits with code 75

The command prints `Workcard is updating on this machine (since <time>); try again in a minute.` and
does nothing else. An update is replacing Workcard's files on this machine and holds `update.lock` in
the Workcard home. Until it finishes, every `work` command, `work doctor` included, exits with code 75.
Scripts should treat 75 as "try again". A lock older than 20 minutes is ignored. See
[Update Workcard](update-workcard.md).

## Every `work` command ends with `worker.toml is not valid TOML`

`worker.toml` in the Workcard home does not parse. Every command on that machine prints one line and
exits with code 1:

```text
C:\Users\alice\.foreman\worker.toml is not valid TOML (Unescaped '\' in a string (at line 3, column 16)). Correct that line; work doctor checks the file.
```

Correct the line it names. On Windows the usual cause is a path with backslashes in a double-quoted
string: write it in single quotes, or with forward slashes. `work doctor` still runs: it reports the
file as a problem (`[FAIL] worker config`), runs the checks that do not depend on this machine's
settings (Python, git, the home folder, `work` on PATH), and says in one line (`other checks`)
that it skipped the rest: the control repo, repos, vendors, tools, team settings and the background worker.
A running worker keeps the settings it had until the file parses again. `work setup` does not overwrite
such a file.

## A `[[repos]]` entry has an unknown key

A `[[repos]]` table takes `name`, `url`, `base` and `setup`. Any other key, such as `branch`, is ignored, and
an entry without a `name` is left out, and so is an entry that is not a table, such as
`repos = ["acme/app"]` (write `[[repos]]` and, under it, `name = "owner/repo"`). `work doctor` warns
about each, with the file and the key:

```text
 [warn] config                 C:\Users\alice\.foreman\control\team.toml: [[repos]] acme/game has unknown key(s) branch; ignoring them (a repo takes name, url, base)
                          fix: work team edit
```

## `team.toml` does not parse

`team.toml` in the control repo is shared, so a version that is not valid TOML reaches every machine.

- A running worker keeps the team settings it already has, the last version that parsed, and logs
  the error once:
  `<path>/team.toml is not valid TOML (<error, with line and column>); keeping the settings already loaded`.
  Changes to its own `worker.toml` still apply, on top of those team settings. A worker that started
  while the file did not parse has no earlier version to keep, so it ignores `worker.toml` changes
  until the team file parses.
- With [Discord notices](get-discord-notifications.md) configured, one `owner` notice says
  `team.toml does not parse`.
- A command, and a worker that starts, read no team setting from the file: no `[[repos]]`, no
  `reviewers`, no caps.
- `work doctor` reports it as a problem (`[FAIL] config`) with the line and column.
- `work team set` and `work team get` print one line naming the file and the error, and exit 1.

Repair it from any machine with `work team edit`, or `work team edit --file <file>` with a corrected copy.
Running workers pick the repaired file up on their next pass.

## `work doctor` warns that `team.toml` sets a key that describes one machine

`host`, `caps`, `[control]` and `[queue]` describe one machine. Workcard ignores them in `team.toml`,
so a machine that relied on a `caps` list there no longer reports those capabilities. `work doctor`
warns about them until they are gone, and `work team edit` and `work team set` refuse to save a file
that has them, with a line such as `caps cannot be set in team.toml`. Remove them with
`work team edit`, and write each machine's own values in its `worker.toml`
([Add a machine](add-a-machine.md#change-slots-and-capabilities)).

## Check a machine with `work doctor`

```bash
work doctor --offline
```

```text
 [warn] team settings          no team.toml yet
                          fix: work setup creates it; edit with `work team edit`
 [warn] work on PATH             not found
                          fix: install with `uv tool install` or `pipx install` so apps and plugins can start `work mcp`
 [warn] background worker      not installed
                          fix: work worker install

8 checks passed  (work doctor -v lists them)
0 problem(s), 3 warning(s)
```

`work doctor` prints the warnings and problems, each with its fix, and exits with code 1 when at least
one check is a problem (`[FAIL]`). Warnings alone exit with 0.

| Flag | Effect |
|---|---|
| `--offline` | Skips the checks that need the network: the GitHub login, reaching the control repo, the `fm:` labels of each repo and the checks of the board's cards. |
| `-v` | Lists every check, the passing ones too. |
| `--brief` | The counts, then only the warnings and problems, similar ones grouped. |
| `--clear-suspect HOST[:CAP]` | Clears a suspect mark and runs no checks. |

What it checks:

| Area | Checks |
|---|---|
| Programs | Python 3.11 or later, git, the GitHub CLI and its login; on Windows `core.longpaths` |
| Workcard home | Not inside a OneDrive or Dropbox folder; a `worker.toml`; a second home left from an earlier setup; free disk space |
| Control repo | Configured, reachable and a real clone; hand edits that conflicted and were set aside |
| Team settings | Every problem `work team edit` would refuse; people settings; `[tests]` entries |
| Vendors | Each vendor's command on `PATH` and its environment variables; slot pools; billing; a set `ANTHROPIC_API_KEY` |
| Tools | Each `[tools]` path and where it came from |
| Install | `work` on `PATH`; on Windows a launcher that points into an app's private storage and the Codex sandbox |
| Worker | The background worker; a pause on this machine or on the team; Discord notices |
| Board | Suspect hosts, flaky tests, `[unity] heavy_checks` patterns that match nothing, ready cards that all overlap |
| Updates | The installed version, a failed update, automatic updates and each machine's update state |

## See also

- [States](../reference/states.md)
- [Scheduling](../explanation/scheduling.md)
- [Enable the merge queue](enable-the-merge-queue.md)
- [Update Workcard](update-workcard.md)
- [CLI reference](../reference/cli.md)

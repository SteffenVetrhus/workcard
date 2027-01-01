# States, outcomes and event names

After this page you can read any state, check outcome, block reason, review ending, risk level,
notice name or exit code that Workcard shows, and tell what moves a card on from it.

Commands take the card number alone (`work why 42`). With several repos configured, write
`owner/repo#n`.

## Card states

A card is in one state at a time. GitHub shows it as one label, `fm:<state>`.

| State | Label | Means | Entered by | Left by |
|---|---|---|---|---|
| `proposed` | `fm:proposed` | Filed, not approved. Nothing runs. | Filing a card: every card is filed with this label. | `work approve`, `work mandate approve`, or the automatic director releasing it (to `ready`); splitting it with `work plan` or a recipe (to `planned`); `work cancel`. |
| `planned` | `fm:planned` | A parent that was split into child cards. It runs nothing itself. | `work plan`, `work studio plan` or `work recipe new` filing children under it. | The worker, when every child is accepted, merged or done (to `done`). |
| `ready` | `fm:ready` | Approved and waiting for a worker. | `work approve`; `work mandate approve`; `work task new` for a size S or M card; `work recipe new` with `--approve`; a `[[schedules]]` entry; `work retry`; an automatic retry; a lead's or director's retry; an expired claim; `work release`; the merge queue sending accepted work back for a rebuild. | A worker's claim (to `claimed`); the worker, for a card that cannot run as written (to `blocked`); `work cancel`. |
| `claimed` | `fm:claimed` | A worker holds it and a run is in progress. Each claim starts a new generation. | A worker's claim. | The end of the run (to `verified`, `done` or `blocked`); the claim expiring after `lease_ttl_seconds` (default 600) without a heartbeat, a run given back uncounted, or `work release` (to `ready`); `work cancel`; `work land`. |
| `verified` | `fm:verified` | The worker committed the result and every check passed on that exact commit. Reviews and acceptance come next. | A run that passed and left a commit. | Acceptance (to `accepted`); its correction merging (to `merged` or `superseded`); `work retry` or the worker, when a commit it was built on moved (to `ready`); `work cancel`; `work land`. |
| `accepted` | `fm:accepted` | A person or a lead accepted the verified commit. Dependents may start. | `work accept`; the dashboard's Accept button; a listed reviewer's pull request approval of exactly the verified commit; a team lead, within the team's risk level. | Its commit reaching the base branch (to `merged`); a correction of it being accepted or merged, or its issue being closed before it merged (to `superseded`); the merge queue sending it back for a rebuild (to `ready`); `work cancel`, only after a failed merge. |
| `merged` | `fm:merged` | The commit is in the base branch. Final. | The merge queue; any worker that finds the accepted commit in the base branch; `work land`; closing the issue of a verified card whose commit is in the base branch. | Nothing. |
| `done` | `fm:done` | Finished with no commit to merge: a job, a baseline card, or a planned parent. Final. | A job or baseline run that passed and left no commit; a planned parent whose children are all delivered. | `work retry` on a finished job whose pinned inputs moved (to `ready`). Otherwise nothing. |
| `blocked` | `fm:blocked` | A run ended without a verified commit, or the card cannot run as written. It holds no paths and no groups. | A run that failed; a crash; a failed pre-flight; a card whose YAML does not parse. | `work retry`; an automatic retry; a lead's or director's retry (to `ready`); `work cancel`; `work land`. |
| `cancelled` | `fm:cancelled` | Stopped for good. It never satisfies a dependency. Final. | `work cancel`; the dashboard's Cancel button; closing the issue on GitHub; the merge queue, for a "Main red" card that nobody finished once the base branch is green again; `work studio plan`, for a team part with nothing to do. | Nothing. |
| `superseded` | `fm:superseded` | Replaced by a correction, or dropped after acceptance. Dependents count the correction that replaced it. Final. | A correction of it being accepted or merged; the automatic director retiring a blocked card for the card that replaces it; closing the issue of an accepted, unmerged card. | Nothing. |
| `review` | `fm:review` | The old name of `verified`. Workcard still reads it on old issues and never sets it. | Nothing. | The same routes as `verified`. |

- **Final states** are `merged`, `done`, `cancelled` and `superseded`. A final card releases its
  exclusive paths and groups and is never claimed again, with the one `done` exception in the table.
- **Where the state lives.** `proposed`, `planned` and a `ready` card that never ran exist only as
  the label. From the first claim on, the state is the record in the control repo
  (`tasks/<owner>__<repo>/<n>.json`, see [files](files.md)), and a worker sets the label back to
  match that record on its next pass.
- **A `fm:ready` label alone runs nothing.** A worker also needs the stored approval of the card's
  current text. Editing an approved card voids the approval until `work approve` runs again.
- **Cancelling.** `work cancel` works from `proposed`, `ready`, `claimed`, `verified` and `blocked`,
  and from `accepted` only after the merge queue failed to merge the card.
- **Only S and M cards are released.** `work approve` leaves an L or epic card `proposed` and prints
  `still too big, plan these first`.

```mermaid
stateDiagram-v2
    [*] --> proposed
    proposed --> ready: approve
    proposed --> planned: split into children
    planned --> done: all children delivered
    ready --> claimed: worker claims it
    claimed --> verified: checks pass on a commit
    claimed --> done: job passes
    claimed --> blocked: run fails
    blocked --> ready: retry
    verified --> accepted: accept
    accepted --> merged: commit reaches the base branch
    verified --> superseded: correction replaces it
    accepted --> superseded: correction replaces it
    merged --> [*]
    done --> [*]
    superseded --> [*]
```

`cancelled` is left out of the diagram: it is reachable from every state that has not delivered.

### Closing an issue on GitHub

A worker follows a closed issue on its next pass. It acts only on a card that has a record and is
not running on that machine.

| Card state when the issue is closed | Result |
|---|---|
| `verified`, and the verified commit is in the base branch | `merged` |
| `verified`, and the commit is not in the base branch | `cancelled` |
| `ready` or `blocked`, with a record | `cancelled` |
| `accepted`, and the accepted commit is in the base branch | `merged` |
| `accepted`, and the commit is not in the base branch | `superseded` |
| `claimed` | No change while the run lasts. The state the run ends in is then handled by the rows above. |
| `proposed`, `planned`, or `ready` and never claimed (no record) | No change. Workers skip closed issues. |
| `merged`, `done`, `cancelled`, `superseded` | No change. |

## What satisfies a dependency

A card waits until every card it names has reached the state in the second column. The third column
is the commit the new generation starts from. A cancelled card and a closed issue never satisfy a
dependency. A superseded card counts through the correction that replaced it.

| Card field | Releases the card when | The run starts from |
|---|---|---|
| `depends_on: [n]` | Each named card is `accepted` or `merged`. A job or a planned parent counts when `done`. | The head of the base branch. With the merge queue on, each dependency that is accepted and not yet merged has its accepted commit merged in first. |
| `base_from: n` | Card n is `accepted` or `merged`. | The accepted commit of card n. |
| `corrects: n` | Card n is `accepted` or `merged`. | The accepted commit of card n. |
| `after: [n]` | Each named card has a verified commit (`verified`, `accepted` or `merged`). A job or a planned parent counts when `done`. | The head of the base branch. The named commits are recorded and not included. |
| `build_on: n` | Card n has a verified commit. | The verified commit of card n. |
| `fixes: n` | Card n has a verified commit. | The verified commit of card n. The accepted commits of the cards in `depends_on` are merged in. |
| `integrates: [n]` | Each named card has a verified commit. | The head of the base branch, with each named verified commit merged in. A commit that does not merge cleanly is left for the agent to merge. |

- **Order of precedence for the start commit:** the card's `base` (an exact commit), then `build_on`
  or `fixes`, then `corrects` or `base_from`, then the head of the base branch.
- **`[merge] start_on_accepted`** (`team.toml` in the control repo, default `true`, used only when
  `[merge] queue = true`). A `depends_on` card starts on the base branch plus its dependency's
  accepted commit, before the merge queue has merged that dependency. The card waits for the merge
  when the setting is `false`, when the dependency's own merge failed, or when an earlier run found
  that the accepted commit does not merge cleanly onto the base branch. The merge queue never merges
  such a card before the work it was built on.
- **A moved input.** When an accepted commit a card was built on is replaced by a correction or
  cancelled, the card runs again by itself, at most `[merge] max_rebases` times (default 3). After
  that it waits for a person.

## Check outcomes

Checks run in order. Each one ends with one of these outcomes, shown in the run comment and stored
in the run's `result.json` and `evidence.json`.

| Outcome | Counts as passed | Means |
|---|---|---|
| `passed` | Yes | Exit code 0, the output does not say that zero tests ran, and any declared report is readable with no failures. |
| `no_new_failures` | Yes | The check failed, and every failing test in its report is a known failure on the [baseline](glossary.md). |
| `flaky` | Yes | The check failed and named its failing tests, then passed when the whole command ran again. The test names are recorded. |
| `failed` | No | Anything else: a non-zero exit, a timeout, a stopped run, a missing or unreadable declared report, or a test command that ran no tests. |
| `unrun` | No | An earlier check failed, so this one did not run. |
| `skipped` | Does not stop the merge | Merge queue only. A Unity-heavy check that already passed on the exact accepted commit is not run again on the merged result. It is recorded as `skipped (passed on candidate <sha>)` or `skipped (passed on an earlier merge attempt onto <sha>)`. |

- **Reruns.** `[defaults] rerun_failed` in `team.toml` sets how many times a failed check runs again
  (default 1, 0 turns reruns off). A check is not rerun after a timeout, when it named no failing
  test, when its first attempt created or changed files, or when its command narrows a second run
  (`pytest --lf`, `--ff`, `--sw`).
- **Skipping.** `[merge] heavy_checks = "candidate"` (the default) allows `skipped`. Any other
  value runs every check on every merge.

## Why a run is blocked

### Tooling blocks

A [tooling block](glossary.md) does not count toward a mandate's `max_attempts`. The reason on the
card starts with `blocked: tooling:` for every kind except `preflight`.

| Kind | Trigger | What clears it |
|---|---|---|
| `crash` | The run crashed on the machine, for example on a GitHub or network error. | Automatic retry. |
| `permission` | The agent was refused one or more tools or commands. | Automatic retry. To fix the cause, allow what the agent needs in `[adapters.claude] allow`. |
| `prompt-delivery` | The agent CLI closed its input before it took the prompt, and changed nothing. | Automatic retry. To fix the cause, set `prompt = "file"` or `prompt = "arg"` in `[adapters.<name>]`. |
| `agent-exit` | The agent exited with a non-zero code and changed nothing. | Automatic retry. To fix the cause, repair the agent CLI on that machine. |
| `preflight` | A check failed on the untouched base commit, before the agent started. | The card returns to `ready` when the base branch moves to another commit. A card meant to repair the base sets `preflight: false`. |

- **Automatic retry.** A worker sends the card back to `ready` `[defaults] tooling_retries` times in
  a row (default 2, 0 turns it off), each after `[defaults] tooling_retry_minutes` (default 5). The
  retry can start on any machine. After the last one, the team's lead triages the block, then the
  director decides.
- **`work retry`** clears any tooling block at once and resets the count.

### Questions

A build agent that runs `work ask` ends its run on a question. The card is `blocked` and its reason
starts with `question:`, but it is not a failure and not a tooling block: no check runs, the run does
not count toward a mandate's `max_attempts`, nothing retries it by itself, no lead triages it and the
automatic director is not asked. The issue carries the label `fm:question` next to `fm:blocked`.
`work answer` records a person's answer in the card's notes and sends the card to `ready`; `work retry`
sends it back without one. See [Answer a question from an agent](../how-to/answer-a-question.md).

### Block causes

A blocked run that is not a tooling block gets a cause. Workcard compares causes to stop a card that
keeps failing the same way.

| Cause | Trigger |
|---|---|
| `checks: <commands>` | One or more checks failed. The cause names the failing commands. |
| `no-changes` | The agent finished without a commit. |
| `scope` | Every file the agent changed was outside `scope.paths`, so the worker reverted all of it. |
| `forbidden: <files>` | The run changed files the card's own `scope.forbid` locks. |
| `binary: <files>` | The run changed files matched by `[defaults] forbid` that the card's `allow_binary` does not cover. |
| `metrics: <names>` | A metric in the card's `metrics` missed its threshold or was not reported. |
| `evidence` | After the checks, the worktree was not clean or `HEAD` was no longer the tested commit. |

Some blocks have neither a cause nor a tooling kind, for example a card whose YAML does not parse
(`invalid card: ...`) and a commit that passed its checks and could not be pushed.

What clears a block with a cause:

| Route | When |
|---|---|
| A mandate's retry | Under an active mandate, a card blocked by failing checks runs again while the mandate's attempts and spend allow. |
| The lead's triage | For an agent card of a team that has a lead, unless `[studio] triage = false`: the lead decides `retry`, `split`, `escalate` or `amend`. |
| The director | `work retry`, or an edit to the card followed by `work approve` and `work retry`. |

### Repeated blocks

A card blocked 2 times in a row for the same cause, on the same approved text, is stopped. No
mandate and no lead retries it, and it appears on the director's desk. Tooling blocks and blocks
without a cause neither count nor reset the count. Two things clear the stop: editing the card and
approving it again, or `work retry`.

## Review verdicts

| Verdict | Counts as a pass | Means |
|---|---|---|
| `pass` | Yes | The reviewed commit is good. It may carry follow-up notes, which stop nothing. |
| `pass-with-followup` | Yes | A person passes the commit with a finding left open. It must name the follow-up card: `--followup <issue number>`. |
| `defect` | No | The commit needs a correction. |

A verdict applies to one exact verified commit. A review of any other commit is refused.

## Review attempt endings

Workcard starts some reviews itself. A review that ends without a verdict is sent again, up to
`[reviews] max_attempts` times per commit and role (default 3). `work why <n>` shows how each attempt
ended.

| Ending | Text shown | Counts as an attempt |
|---|---|---|
| `no verdict` | ended with no verdict | Yes |
| `void` | was void (the reviewer changed the worktree or moved HEAD) | Yes |
| `timeout` | ran out of time | Yes |
| `error` | failed to run | Yes |
| `stale` | never reported (its worker went away; a stop cannot be told from a crash on another machine) | Yes |
| `interrupted` | was interrupted when the worker stopped or restarted (not counted) | No |
| `not run` | could not run on that machine (not counted) | No |
| `limit` | did not run: the vendor is over its usage limit (not counted) | No |

When the counted attempts are used up, the card waits for a person. Record a verdict with
`work review`, or send the review again with `work review-again`.

## Risk levels

The worker gives every verified change a level from its diff and its checks. The level decides
whether a team's lead may accept it (`[teams.<id>] accept` in `team.toml`). The level and its
reasons are stored in the card's record and shown on the dashboard.

| Level | Rule | Only the director may sign off |
|---|---|---|
| high | The change touches a path in `[studio] high_risk` or the team's `high_risk`. | Yes |
| high | It changes a binary file. The exception is a file the card's `allow_binary` covers on a team with `require_reviews`: that is medium. | Yes |
| high | The card has no checks, or every check is one that cannot fail on a wrong change. | Yes |
| high | It changes files outside the team's `paths`. `outside_paths` can lower this to medium or low. | No |
| high | More than 800 changed lines (`high_lines`). | No |
| high | More than 5 deleted files (`max_deletes`). | No |
| medium | More than 200 changed lines (`medium_lines`). | No |
| medium | More than 10 changed files (`medium_files`). | No |
| medium | Some, but not all, of its checks cannot fail on a wrong change. | No |
| medium | A check ended `no_new_failures`. | No |
| medium | A check ended `flaky`. | No |
| medium | Its new or changed tests pass without the change (only with `prove_tests`). | No |
| medium | The card has `integrates`, `fixes` or `corrects`. | No |
| medium | It changes binary files the card allows, on a team with `require_reviews`. | No |
| low | None of the above. | No |

- **The highest matching level wins.** One high rule makes the change high.
- **Checks that cannot fail on a wrong change:** `git diff --check`, `git status`, `git restore`,
  `true`, `:`, `exit 0`, `echo` and `ls`.
- **Generated files** (`[defaults] derived` in `team.toml`) are left out of the line, file, delete
  and binary rules and of the outside-paths rule. The high-risk path rule still applies to them.
- **Thresholds.** The names in brackets are keys of `[studio.risk]` (every team) and
  `[teams.<id>.risk]` (one team, which wins). `outside_paths` takes `"high"` (default), `"medium"`
  or `"low"`.
- **Director-only reasons.** A change with one of the three reasons marked "Yes" is never accepted
  by a lead, whatever the team's `accept` level.
- **`accept = "high"`** lets a lead accept high changes only when the team also has
  `require_reviews`. Without it, the lead's limit is medium.

## Notify event names

`[notify] events` in `team.toml` lists the notices to send. Leave it out to send all thirteen.

| Event | Sent when |
|---|---|
| `blocked` | A card is blocked. Sent once per blocked run. Not sent for a card that waits on a question. |
| `question` | A build agent stopped a card on a question (`work ask`), and the card waits for `work answer`. Sent once per question. |
| `review` | A verified card with an open pull request waits for a person. Not sent while its team's lead may decide it, or while a correction of it is in progress. |
| `approval` | A planned parent has proposed children that wait for `work approve`. |
| `backstop` | A card's latest run reached its backstop: it ran far past its time budget and was told to stop. |
| `cap` | A vendor reached 80% of its `daily_tokens` or `monthly_usd` spending cap. |
| `milestone` | A milestone's forecast is "at risk" or "late". Sent once a week per status. |
| `mandate` | A mandate's spend reached 80% of its limit, or the mandate reached a limit and stopped its milestone. |
| `build` | A milestone's candidate is ready for a person to try (a handoff was recorded). |
| `quality` | The latest run of a metric series failed one of its thresholds. |
| `digest` | Once a day at `[notify] digest_at`: the counts of running, ready, verified and blocked cards. |
| `owner` | The automatic director handed a card to the director. Also: a review found a defect and no correction was filed because the chain is at `[cards] max_correction_depth`; a proposed correction past that depth waits for `work approve`; a machine did not come back from an update within 30 minutes; a machine stopped updating itself after 3 failed automatic updates in 24 hours; `team.toml` in the control repo does not parse (once for each broken version of the file). |
| `stalled` | One of the four notices below. |

`stalled` is the event name of four different notices. `events = ["stalled"]` lets all four through.

| Notice | Sent when | Controlled by |
|---|---|---|
| Full stop | No worker runs anything, at least one card is open and no ready card can start, for the set number of minutes. | `[notify] stalled_after_minutes`. Off unless set. |
| Silent machine | Another machine's worker has not reported for the set number of minutes. | `[notify] worker_silent_minutes`. Default 30. `0` or `false` turns it off. |
| Red base branch | The full check fails, `[merge] on_red` is `"fix_first"` or `"fix_card"`, and Workcard cannot scope a fix card for the failure. | Sent only when `[notify] stalled_after_minutes` is set. |
| Idle alarm | An automatic director is configured, a machine has a free slot and nothing to start, and cards have waited on the director's desk for the set number of minutes. | `[studio] idle_alarm_minutes`. Default 30. `0` turns it off. At most once an hour. |

## Exit codes

| Code | Means |
|---|---|
| `0` | The command did what was asked. `work doctor` exits 0 when it found warnings and no problem. `work accept` exits 0 when the card is already accepted at that commit. |
| `1` | The command was refused or failed, and printed why. Examples: `work doctor` found a problem; `work task lint` found an invalid card; `work approve` met a card that does not parse; `work accept`, `work retry`, `work cancel` or `work land` was refused; `work unity test` had a failing test. |
| `2` | The command line was wrong: a missing argument or an unknown flag. |
| `75` | An update holds the lock on this machine (`update.lock` in the Workcard home). Every `work` command prints `Workcard is updating on this machine (since HH:MM); try again in a minute.` and exits at once. Wait and run the command again. A lock older than 20 minutes is ignored. |

## See also

- [Card reference](card.md): every card field.
- [Files and folders](files.md): where the records behind these states are kept.
- [Configuration reference](configuration.md): the settings named on this page.
- [Verification](../explanation/verification.md): how checks become evidence.
- [Reviews and corrections](../explanation/reviews-and-corrections.md): what follows a verdict.

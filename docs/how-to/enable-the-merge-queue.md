# Enable the merge queue

After this page, accepted work lands on the base branch without anyone merging by hand: each card is
merged one at a time and its checks run again on the merged result. You can also make the queue
detect a red base branch and choose what happens then.

## Before you start

- A worker runs on at least one machine, and work is accepted with `work accept` or by a team
  [lead](../reference/glossary.md).
- The worker's GitHub login may push to the base branch, or merge pull requests when the branch is
  protected.
- You may edit `team.toml` in the control repo (`work team edit`). Every setting on this page lives in
  its `[merge]` table unless it says otherwise.

Commands take the card number alone (`work why 42`). With several code repos configured, write
`acme/game#42`.

## 1. Turn it on

```bash
work team edit
```

```toml
[merge]
queue = true                         # default false
push = "auto"                        # default "auto"
accepted_by = ["lead", "director"]   # default: both
```

| Key | Values | What it does |
|---|---|---|
| `queue` | `true`, `false` | Turns the queue on. |
| `push` | `"direct"`, `"pr"`, `"auto"` | `direct` pushes the merge commit to the base branch. `pr` merges the card's pull request with `gh pr merge --merge --match-head-commit <accepted sha>`, opening one if there is none. `auto` pushes, and uses the pull request when the branch is protected. |
| `accepted_by` | `"lead"`, `"director"` | Whose acceptances the queue merges. `["director"]` leaves a lead's acceptances for a person to merge. An acceptance by any person counts as `director`. |

A running worker reads `[merge]` again on every pass, so no restart is needed. Its log
(`worker.log` in the Workcard home) says `settings changed: merge; new work uses them`. A merge or a
full check that is already running finishes on the settings it started with.

## 2. Accept a card and watch it land

Preview what the queue will meet, without accepting anything:

```bash
work accept 42 --sha 3f9c2ab --dry-run
```

The answer is one line that starts with `merge preview:`.

| Preview | Meaning |
|---|---|
| `already on the base branch` | The commit is in the base branch. The queue marks the card merged. |
| `merges cleanly onto <sha>` | No conflict. The checks still run on the merged result. |
| `conflicts only in generated files (...); the queue regenerates them` | See [derived files](#conflicts-in-generated-files). |
| `CONFLICTS with the base <sha> in: ...; the queue will file a merge fix` | See step 3. |

With the queue on, `work accept` prints the same preview before it accepts. `--no-preview` skips it.

```bash
work accept 42 --sha 3f9c2ab
```

The card now shows under `MERGE QUEUE` in `work status --board` until it lands:

```text
...
MERGE QUEUE (3)
  #2  S  Zone validator (spawn points on navmesh)  accepted; waits for the merge queue
  #3  S  Quest: The Drowned Lantern                accepted; waits for the merge queue
  #4  S  Quest: The Bog Witch                      accepted; waits for the merge queue
...
```

One worker at a time per code repo holds the merge lease in the control repo. It takes the accepted
cards in order of priority, then oldest acceptance, and for each one:

1. Fetches the base branch. If the accepted commit is already in it, the card is merged.
2. Merges the accepted commit into the base head with `--no-ff`, in its own clone under `merge/` in
   the Workcard home. The accepted commit stays in the base branch's ancestry.
3. Runs the card's `generate` steps and then its checks on the merged result. The tree must be
   unchanged afterwards, as for a run.
4. Pushes the merge commit, never forced. If the base branch moved in the meantime, it starts over
   on the new head.

The queue runs in the background of a worker's pass, so a long check does not stop the worker from
claiming cards. It takes at most `[merge] max_per_pass` cards per pass and repo (default 5). A
paused worker merges nothing.

## 3. Read what happens when a card does not merge

A conflict, a check that fails on the merged result, or a refused push is recorded on the card and
commented on the issue (`Workcard merge queue: not merged: ...`). The queue tries the card again when
the base branch moves.

```bash
work why 42
```

| Where | What you see |
|---|---|
| `work why 42` | `merge queue: <detail>`, and the merge fix or the card it waits for |
| `work status --board` | The card under `WAITING FOR YOU`: `the merge queue could not merge it: <detail>` |
| Dashboard | `Merging` with what happens next, or `Won't merge` when only a person can resolve it |

### Merge fixes

With `[merge] fix_tasks = true` (the default), a conflict or a failing merged check files one
[merge fix](../reference/glossary.md): a card titled `Merge fix: <title>` that integrates the
accepted commit onto the current base and must pass the same checks. It is size S, priority P1,
approved by the queue and ready at once. Its scope is the original card's scope plus the conflicting
files. When the merge fix is accepted and merged, the original lands with it.

- When another live merge fix is already resolving the same files, no second fix is filed. The card
  waits for that fix to land and is then retried.
- A merge fix that was cancelled or superseded does not block a new one.
- A merge fix whose own merge fails gets no fix of its own. It goes back to ready and runs a new
  generation on the current base. Its acceptance is dropped, so accept the new result as before; its
  accepted tag moves to the new commit.
- After `[merge] max_rebases` such reruns (default 3) that still do not merge, the merge fix waits
  for a person.

An accepted card that the queue failed to merge can be dropped with `work cancel`, for example when a
later commit already replaces it. Other accepted cards cannot be cancelled.

```bash
work cancel 42 --reason "replaced by 57"
```

### Conflicts in generated files

When every conflicting file matches `[defaults] derived` in `team.toml` (for example a
`manifest.json` that each content card regenerates) and a `generate` step would rebuild it, the
queue takes the incoming side and lets the `generate` steps rebuild the file. No merge fix is filed.
`[merge] resolve_derived = false` turns this off (default `true`).

## 4. Know when dependent cards start

A card with `depends_on` does not wait for its dependency to be merged. Once the dependency is
accepted, the card starts on the base branch plus the dependency's accepted commit.

- The queue never merges the dependent card before the work it was built on has landed.
- If the dependency changes afterwards (a correction replaces it, or it is cancelled), the dependent
  card goes back to ready by itself for a new generation, at most `[merge] max_rebases` times. After
  that it waits for a person.
- If the dependency's accepted commit does not merge cleanly onto the base, the run is given back
  uncounted and the card waits for the dependency to land.

The card waits for the merge in three cases: `[merge] start_on_accepted = false` (default `true`),
the dependency's own merge failed, or an earlier run found that the dependency does not merge
cleanly. `work why` then shows the worker's reason:
`Waiting for #12 to land on main (accepted; the merge queue has not merged it yet).`

A card that starts from an exact commit (`base`, `build_on`, `base_from`, `fixes`, `corrects`) gets
the commit it named and is not affected.

## 5. Let corrections land first

Nothing to set. While a [correction](../reference/glossary.md) of an accepted card is open, the
queue holds that card's merge, so the uncorrected original never lands before its fix.

- A correction is open while its issue is open and its state is not merged, done, cancelled or
  superseded.
- The held card is the one the correction names in `fixes`. If it has no `fixes`, it is the one in
  `corrects`. A card that sets both holds only the `fixes` card.
- When the correction merges, through the queue or by hand, the original is resolved by itself:
  merged when its commit landed with the correction, otherwise superseded by it.

## 6. Decide how often Unity-heavy checks run

A check is Unity-heavy when the card marks it `unity: true`, when its command starts the editor, or
when it matches `[unity] heavy_checks` in `team.toml`. Such a check can take a machine for most of
an hour.

```toml
[merge]
heavy_checks = "candidate"   # default; "always" runs every check on every merge
```

With `"candidate"`, the queue does not run a Unity-heavy check again on the merged result when it
already passed on the exact accepted commit:

- in the card's verification run, in full (a narrowed or flaky pass does not count), or
- on an earlier merge attempt of the same commit.

The merge record and the issue comment list it as `skipped (passed on candidate <sha>)` or
`skipped (passed on an earlier merge attempt onto <sha>)`, never as passed. Every other check, such
as `dotnet test`, runs on every merge. See [Unity projects](unity-projects.md).

## 7. Detect a red base branch

Each merge runs only that card's own checks, so a change that breaks a test elsewhere lands
unnoticed. Name the whole suite and when to run it on the base branch:

```toml
[merge]
full_check = "dotnet test server"   # default: none
full_check_every = 5                # after every 5 merges by the queue; default 0 (off)
full_check_at = "02:00"             # and/or once a day at this local time; default: none
```

| `full_check` form | Read as |
|---|---|
| A string with a space | A command, with a 7,200 s timeout |
| One word, and `[defaults] targets` is set | The name of a target |
| One word, and `[defaults] targets` is not set | A command |
| A table such as `{ cmd = "...", timeout_s = 3600 }` | A check; the timeout is 900 s when left out |
| A list | Several of the above, run in order |

`full_check_at` is the local time of the machine that runs the check. The check runs under the
repo's merge lease, so it never runs beside a merge. It also runs with `queue = false`; then only
`full_check_at` triggers it, because `full_check_every` counts merges made by the queue.

`work status` shows the result in its first line: `main: green (checked <time>)`,
`main: RED since <time> (<card>)` or `main: not checked yet`.

When the check fails, the queue files one **proposed** P0 card titled `Main red: <check>`. Its notes
list the failing tests grouped by class (or say that none could be read), every merge since the last
green run with its commit, and the end of the failing output.

- The queue does not approve or start this card. Its check is the whole suite and its scope is every
  merged card's scope, so the director splits it into cards scoped to the failing tests and then
  cancels it.
- While the card is open, a new failure is a comment on it, not a second card.
- When the check passes again, the card is told so. A card that is not started, ready or blocked is
  cancelled then. One that is running, verified or accepted is kept, and a later failure is
  commented on it.

State is kept in the control repo as `main/<owner>__<repo>.json`. Its `last_run` holds the result
and, for a red run, the names of up to 200 failing tests and their count.

## 8. Choose what a red base branch does

```toml
[merge]
on_red = "fix_card"   # "propose" (default), "fix_card" or "fix_first"
```

| `on_red` | The Main red card | Other work |
|---|---|---|
| `"propose"` | Proposed, with the whole suite as its check. Waits for the director to split it. | Continues |
| `"fix_card"` | Filed scoped, approved by the queue and ready at once | Continues |
| `"fix_first"` | Filed scoped, approved by the queue and ready at once | Held until the card lands or the full check passes |

A scoped card is P0 and is approved as `merge-queue:full-check:<repo>`. Its checks are one filtered
command per failing test class, never the whole suite:
`dotnet test server --filter "FullyQualifiedName~<class>"`, or `pytest <file or class>` for a pytest
suite.

With `fix_card`, the card's scope is the files of the failing tests, plus the scopes of the cards
merged since the last green run when there are at most five of them. When no failing test can be
found in the repository, the scope is every merged card's scope.

With `fix_first`, while the card is open:

- Workers start nothing else in the repository and the queue merges nothing else. `work why` on a
  waiting card shows ``Holding: main is red (<card>); fix first (`[merge] on_red`)``.
- Still allowed: the card itself, and corrections and merge fixes whose `fixes`, `corrects` or
  `integrates` chain leads to it. Cards with `hotfix: true` may start; they merge once the hold is
  over.
- Cards that are already running finish.
- A second red run comments on the open card and files no other.

Under both settings the card stays a proposal, and nothing is held, when the failure cannot be
scoped:

- the output names Docker, a port, a missing path or a command that was not found (the machine is at
  fault, not the code);
- no failing test could be read from the output (a build error, a crash or a timeout);
- too many tests fail to list them all;
- a failing test has no class or file to filter by;
- more than 8 test classes fail;
- no filtered command can be built from the suite's command, for example because it is a script or
  already has a `--filter`.

For the last case, give the filtered command yourself, with `{class}` standing for the class:

```toml
[merge]
fix_first_filter = "dotnet test server --filter FullyQualifiedName~{class}"
```

The proposed card's notes say why it was not released. With `[notify] stalled_after_minutes` set,
the director is notified at once with the reason. See
[Get Discord notifications](get-discord-notifications.md).

`work team edit` and `work doctor` name a misspelt `on_red`. A value they do not know behaves as
`"propose"`.

## 9. Choose which machines run it

```toml
[merge]
hosts = ["WIN-1"]              # default: any machine
full_check_hosts = ["WIN-1"]   # default: any machine that takes the queue
```

- `hosts`: only these machines take the merge queue, for merges and for the full check. The others
  still build, verify and review.
- `full_check_hosts`: only these machines run the full check. The others keep merging. Use it when
  one machine's environment fails the suite for its own reasons. If no listed machine is running,
  the full check does not run.

Use each machine's host name (`host` in its `worker.toml`), as `work status` shows it. Case is
ignored.

## 10. Add checks for risky paths

A card's own checks can pass while its change is wrong for the code now on the base branch, for
example a design file that content tests compare against. Name the paths and the check that guards
them:

```toml
[merge]
path_checks = [
  { paths = ["server/content/**", "docs/design/level-data/**"], cmd = "dotnet test server --filter Category=Content" },
]
```

When the accepted commit changes a file that matches `paths`, the queue runs the check on the merged
result after the card's own checks pass.

- An entry takes `paths` and one of `cmd`, `target` or `os`, plus optional `timeout_s` (default
  3,600) and `unity`.
- A failure refuses the merge like any failing merged check. The record says
  `[merge] path_checks: the card changes <file>`, and a merge fix is filed when `fix_tasks` is on.
- A check the card already ran on the merged result is not run twice.
- A path check is never skipped as "passed on candidate".
- `work team edit` refuses an entry without `paths`, without a command or with an unknown key, and
  `work doctor` names it.

## 11. Run the affected tests of every card

A card's checks may not run the test its change breaks. Give the queue one command that runs the tests
a change reaches, and it runs on every card's merged result:

```toml
[merge]
affected_tests = "pwsh build.ps1 test-changed -Base {base}"
affected_tests_timeout_s = 5400
affected_tests_complete = "test-changed: FAILED ("   # optional
```

`{base}` becomes the commit the card was merged onto, so the command sees exactly the card's change.
It must accept any commit there, and select tests from the files that differ between that commit and
the checkout.

- It runs last, when the card's own checks and the path checks passed. It is skipped when one of them
  was the same command without its `{base}` part.
- When tests fail, the queue runs the command on the base too, twice, with `{base}` set to the merged
  commit. A test that fails both times there does not stop the merge. A test that fails once there
  counts as new.
- A newly failing test gets one rerun on a clean checkout, unless `[defaults] rerun_failed = 0`. If it
  passes, it is recorded as flaky and the card merges.
- A failure stops the merge without a comparison when the output does not tell the whole story: no
  test is named, the run timed out, the code did not compile or a test program crashed, 200 or more
  tests failed, or the `affected_tests_complete` text is missing.
- A newly failing test is named in the merge failure, and the merge fix may edit its file.
- The card's own checks are judged as before. A check on the card that fails on the base still stops
  the merge.

A red result costs up to four runs of the command. The queue merges nothing else in that repo
meanwhile.

### Let a card update a test it makes stale

A card cannot repair a test outside its scope. Name the tests every card may update:

```toml
[merge]
test_scope = ["server/tests/**", "tools/unity-logic-tests/**", "server/content/*.test.mjs"]
```

The agent is told to update only a test that its own change makes stale. The reviewers are told which
of these files changed, and to fail the card if a check was weakened, skipped or deleted. The card's
forbidden paths, binaries, `high_risk` paths and build files stay closed. Two cards may change the
same test; then the second one meets a merge conflict and gets a merge fix.

## Settings on this page

All in `[merge]` in `team.toml`. The [configuration reference](../reference/configuration.md) has
the full list.

| Key | Default |
|---|---|
| `queue` | `false` |
| `push` | `"auto"` |
| `accepted_by` | `["lead", "director"]` |
| `fix_tasks` | `true` |
| `max_rebases` | `3` |
| `max_per_pass` | `5` |
| `resolve_derived` | `true` |
| `start_on_accepted` | `true` |
| `heavy_checks` | `"candidate"` |
| `full_check`, `full_check_at` | not set |
| `full_check_every` | `0` |
| `on_red` | not set (`"propose"`) |
| `fix_first_filter` | not set |
| `hosts`, `full_check_hosts` | not set (any machine) |
| `path_checks` | `[]` |
| `affected_tests`, `affected_tests_complete` | not set |
| `affected_tests_timeout_s` | `3600` |
| `test_scope` | not set |

## Team checks

The checks a team requires with [`[defaults] checks`](write-a-card.md#require-a-check-of-every-card-that-touches-some-paths)
run in the merge queue as well: those whose `when` matches a file the accepted commit changes, after
the card's own checks. Unlike `[merge] path_checks` they also run when the card itself is verified,
so a failure shows before the review and not after it.

## See also

- [Review and accept](review-and-accept.md)
- [Run fewer tests per card](run-fewer-tests-per-card.md)
- [Coordinate parallel work](coordinate-parallel-work.md)
- [Troubleshoot](troubleshoot.md)
- [Reviews and corrections](../explanation/reviews-and-corrections.md)

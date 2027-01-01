# What verified means

After this page you can say what a `verified` card has proved, read the evidence behind it, and name
the cases where verified is weaker than it looks. The page has no steps to follow. To write checks
that verify well, see [Write a card](../how-to/write-a-card.md).

## The worker commits and checks

Verified means that every [check](../reference/glossary.md) of the card passed on one exact commit,
on the machine that ran it, when the worker ran them.

The agent's word is not part of it. Agents are told not to commit, push or open pull requests. When
the agent exits, the worker:

1. runs the card's `generate` steps, if any;
2. commits whatever is in the worktree, once;
3. runs the checks on that commit, in order, and stops at the first one that fails;
4. confirms that the checks changed nothing: the worktree is clean and HEAD is still the commit it
   tested;
5. pushes exactly that commit, unless the card's `publish` is `none`, and records the result.

A cloud session may lack the tools the checks need. It is told that missing tools there are not a
failure, because the worker runs the checks on its own machine afterwards.

A card becomes verified only if all of this holds as well:

- the run changed something. An agent run that leaves no change is blocked, never verified;
- an agent run changed no file the team forbids, such as a scene or a texture, unless the card
  allows it in `allow_binary`;
- an agent run changed no file its own card locks with `scope.forbid`;
- every threshold in the card's `metrics` is met, and a metric the run did not report counts as
  missed;
- the push of the tested commit succeeded.

A job that leaves no commit ends in `done` instead.

## How one check is judged

Each check ends with one of five outcomes. Three count as passed.

| Outcome | When | Passed |
|---|---|---|
| `passed` | Exit code 0, no failing test, no sign that a test command ran zero tests, and a declared report is complete. | yes |
| `no_new_failures` | The check failed, and every failing test in its report is a known failure in the baseline. | yes |
| `flaky` | The check failed and named its failing tests, then passed when the whole command ran again. | yes |
| `failed` | Anything else, including a timeout. | no |
| `unrun` | An earlier check or a generate step failed, so this one never ran. | no |

```mermaid
flowchart TD
  run["Run the check"] --> ok{"Exit 0, report complete,<br/>no failing test,<br/>not zero tests"}
  ok -- yes --> passed
  ok -- no --> known{"Every failing test<br/>is in the baseline"}
  known -- yes --> nnf["no_new_failures"]
  known -- no --> again{"Failing tests are named<br/>and a rerun is allowed"}
  again -- no --> failed
  again -- yes --> rerun["Run the whole command again"]
  rerun -- passes --> flaky
  rerun -- fails --> failed
```

A check has 900 seconds unless the card sets `timeout_s`. On a timeout the worker kills the check's
whole process tree.

### A declared report must be complete

A check can name the JUnit, NUnit 3 or TRX file its command writes (`report:` on the check). The
worker then reads the counts and the failing test IDs from it, and holds the report to a standard:

- It must be written by this run. A report left from earlier is deleted before the check starts.
- It must be readable, in a recognised format, and complete. A report with aborted, inconclusive or
  unfinished tests fails.
- Its summary counts must agree with its individual test cases. A report with a summary and no test
  cases is incomplete, unless it states a total of zero.

A missing or broken report fails the check even when the command exits 0, and a report that lists a
failing test fails the check whatever the exit code. Counts that cannot be established are recorded
as null, never as zero. Unity test jobs are held to the same standard, and also fail when the report
holds no test.

### A check that ran no tests fails

`dotnet test --filter` with a name that matches nothing exits 0. So does a test runner pointed at an
empty file. The worker reads the runner's own words for it and fails the check, so a renamed test or
a typo in a filter cannot verify a card. It recognises `No test matches the given testcase filter`,
`No test is available in`, `Total: 0`, `tests 0` from `node --test`, `no tests ran`,
`collected 0 items`, `Ran 0 tests`, and a declared report with a total of zero.

### One rerun, and what flaky means

One flaky test must not block a card, and must not pass unnoticed either. When a check fails and its
output or report names the failing tests, the worker runs the whole command once more, exactly as
written. It recognises the failure lines of dotnet test, xunit, pytest, `node --test`, jest, TAP, go
and cargo.

The rerun is never narrowed to the failed tests. A test that fails only because another test leaked
state passes alone, and a module that fails to load is never named.

- If the rerun passes, the check is `flaky`. The card verifies. The run comment and the risk reasons
  say `passed after a rerun: flaky <tests>`, and the tests are counted in
  `flakes/<owner>__<repo>.json` in the control repo. `work status --full` lists the tests that flake
  most, and `work doctor` warns about each one seen twice or more, so that someone files a card to fix
  it.
- If the rerun fails, the card is blocked. The failure record, shown by `work why`, in the blocked
  comment and in the lead's triage brief, carries each check's exit code and failing tests.

There is no rerun in these cases:

| Case | Reason |
|---|---|
| The check timed out, was stopped, or its report could not be read | These are not flakes. |
| The failure names no test, or the command ran no tests | A rerun would prove nothing. |
| The first attempt changed or left a file in the worktree, or created a file that git ignores | A test that writes its own expected file when it fails would pass the rerun and fail on every clean checkout. |
| The command is `pytest` with `--lf`, `--ff` or `--sw` | The second run would be a narrower selection. |
| Less than 5 seconds of the check's timeout are left | The rerun gets only what is left of the timeout. |

`[defaults] rerun_failed` in `team.toml` sets the number of reruns. The default is `1`; `0` blocks
on the first failure.

## Known failures and baselines

A card with `baseline: true` records what already fails. It runs its checks on the untouched base,
for example from a schedule, and stores the failing test IDs of each command in the control repo
under `baselines/`. Such a card ends in `done`. If its run changed a file it is blocked and records
nothing. `work baselines` lists what is stored: the repo, the command, the number of known failures
and the commit.

From then on, a check with the same command that fails only on tests in that list ends as
`no_new_failures`. This needs a declared report: failures read from the output are never compared
with a baseline, and a flaky check never defines one.

> **Weakness.** `no_new_failures` compares the names of the failing tests with the stored baseline
> for that command, and nothing else. It does not prove that the run covered the same tests, ran in
> the same environment, or that the baseline is recent or came from the commit you expect. Workcard
> marks such a result: the change is rated at least medium risk, with the reason "a check passed
> only against known failures (baseline)".

## Pre-flight: checking the base first

A check that already fails before any change wastes a whole run. With `[defaults] preflight = true`
in `team.toml`, or `preflight: true` on a card, the worker first runs the generate steps and the
checks on the untouched starting commit, inside `[defaults] preflight_seconds` (default 180).
Pre-flight is off by default.

A check that fails there blocks the card at once and names the check, before the agent uses a token.
The block does not count as an attempt, and the card returns to ready by itself when the base branch
moves to another commit.

Pre-flight proves less than a real run, on purpose:

- A check that needs the Unity slot is skipped.
- A check that names a file which does not exist yet is skipped: the card is meant to create it.
- A check that times out, or does not fit in the time left, is inconclusive. The real run decides.
- Known failures from a baseline count as passing, as they do in the real run.

Corrections, integrators, baseline cards and jobs never pre-flight. A card whose purpose is to fix a
red base sets `preflight: false`.

## Do the new tests fail without the change

The agent that writes the code writes its tests too, in the same session. A test that passes
whatever the code does would verify the card. With `[defaults] prove_tests = true` in `team.toml`, or
`prove_tests: true` on a card, the worker looks at that once the commit is verified:

1. it keeps the tests the card added or changed, and puts every other file the card changed back to
   the commit the agent started from;
2. it runs the card's test checks again, and stops at the first that fails;
3. it puts the worktree back to the tested commit.

| Result | Meaning | What follows |
|---|---|---|
| `fails` | A check failed. The tests notice that the change is missing. | The failing tests are named. When the runner named none, the old code may simply not build with the new tests, and the reviewers are told that this proves little. |
| `passes` | Every test check still passed. | The change is at least medium risk, and the reviewers are asked why. |
| `unclear` | A check timed out or ran no tests, or the second run could not be made. | The reviewers are told. |
| `skipped` | The card changed only tests, or no check runs tests without the Unity slot. | Nothing. |

It never blocks a card, because `passes` can be right: tests written around a refactoring pass before
and after it. The result is in the run comment, in `work why`, in `evidence.json` and in the brief of
the lead and of every reviewer. Integrators, baseline runs and jobs are left out.

> **Weakness.** One failing test is enough for `fails`. When a check declares a report, the new tests
> that passed on the old code are named beside it; without a report they are not. And a test that
> fails without the change can still check the wrong thing.

The second run costs about as much time as the card's test checks. Each check gets three times what
it took on the verified commit, at least a minute and never more than its own timeout. Which files are
tests goes by folder and file name; `[defaults] test_files` sets your own globs. Tests that live in the
same file as the code are not seen.

## The evidence

Every run writes `evidence.json`. The worker stores it in the control repo under
`runs/<owner>__<repo>/<n>/<run id>/`, next to the run's `result.json`, ledger, card and checkpoint.
This is the start of one from the demo:

```text
{
  "tested_sha": "e6893aca9cc0891b24492e719200e79f9ec9bc23",
  "base_sha": "463fdaa9284ac8bdcf78f1712b0eae92f847e76d",
  "at": "2026-11-28T11:02:08+00:00",
  "valid": true,
  "invalid_reason": null,
  "stages": [
    {
...
      "status": "passed",
      "exit_code": 0,
      "duration_s": 0.03,
...
```

It records:

- the tested commit and the commit the run started from;
- for each check: the command, the outcome, the raw exit code, whether it timed out, how long it
  took, how often it was rerun, the total, passed, failed and skipped counts, and the failing test
  IDs;
- the environment: OS, machine name, and the versions of Python, git, node, Blender and Unity found
  there;
- the sha256 of each artifact a job produced.

The evidence is valid only if nothing changed after testing. If a check moved HEAD or left a changed
or new file behind, the evidence is marked invalid and the card is blocked. Files that git ignores
and declared reports do not count. A check should therefore write only to ignored folders.

Acceptance is tied to the same commit: a reviewer accepts the SHA in the evidence, not the branch.
See [Review and accept work](../how-to/review-and-accept.md).

## What verified does not prove

- **That the checks test the goal.** A check that cannot fail verifies anything. `work task lint`
  warns about the obvious cases, and a change whose checks cannot fail on a wrong change is rated
  high risk. `prove_tests` catches new tests that pass without the change. Judging the checks is a
  reviewer's work.
- **That nothing else broke.** Only the card's own checks ran, and a team can let a card run only
  the tests its changes reach ([Run fewer tests per card](../how-to/run-fewer-tests-per-card.md)).
  Running the whole suite is left to the merge queue's full check, where one is set.
- **That it works elsewhere.** The checks ran on one machine, whose OS and tool versions are in the
  evidence.
- **That it merges.** The commit was tested on the commit it started from. With the merge queue on,
  the checks run again on the merged result
  ([Enable the merge queue](../how-to/enable-the-merge-queue.md)).
- **That known failures are harmless.** See the weakness of `no_new_failures` above.
- **That a flaky test is harmless.** A `flaky` check passed one time in two.
- **That anyone looked at it.** Verified means ready for review, not done.

## See also

- [Why cards are quantified](why-quantify.md)
- [Reviews and corrections](reviews-and-corrections.md)
- [Write a card](../how-to/write-a-card.md)
- [States](../reference/states.md)
- [Files](../reference/files.md)

# Write a card

After this page you can write one [card](../reference/glossary.md) that a worker can run and verify,
find its mistakes before they cost a run, and file it.

## Before you start

- Workcard is set up on this machine. See [Install](../tutorial/1-install.md).
- You know one command that fails today and passes when the work is done.

## A complete card

A card is a GitHub issue. Its body holds a YAML block after the marker `<!-- fm:task -->`. Text
after the block is given to the agent as notes.

````markdown
<!-- fm:task -->
```yaml
type: agent
goal: "The Drowned Lantern quest pays its reward once per character"
acceptance:
  - "dotnet test server/tests/Game.Quests.Tests --filter FullyQualifiedName~DrownedLanternRewardTests"
  - "git ls-files --error-unmatch server/tests/Game.Quests.Tests/DrownedLanternRewardTests.cs"
scope:
  paths:
    - "server/src/Game.Quests/DrownedLantern/**"
    - "server/tests/Game.Quests.Tests/DrownedLanternRewardTests.cs"
  forbid:
    - "server/src/Game.Contracts/**"
budget: { minutes: 20, tool_calls: 40, tokens: 200k, files: 4 }
size: S
milestone: "Vertical slice"
team: content
```

The reward is granted in `DrownedLanternQuest.Complete`. A character that repeats the quest gets
nothing the second time.
````

Save it as `card.md` and follow the steps. The [card reference](../reference/card.md) lists every
field; this page covers the ones you need most.

A card for a web app has the same shape. Its checks are the repo's own commands:

```yaml
type: agent
goal: "The order history page lists a customer's orders, newest first"
acceptance:
  - "pnpm --filter @app/web test order-history"
  - "pnpm --filter @app/web build"
scope:
  paths:
    - "apps/web/src/screens/order-history/**"
budget: { minutes: 20, tool_calls: 40, tokens: 200k, files: 4 }
size: S
```

## Steps

### 1. Write the goal and the checks

`goal` is one sentence that names an outcome a reviewer can verify. Put it in double quotes: an
unquoted value that contains a colon and a space is invalid YAML (step 4 catches it).

`acceptance` lists the [checks](../reference/glossary.md). After the agent exits, the worker commits
the result and runs each check itself, in order, from the root of the repository. A check passes
when it exits 0. An agent card of size S or M needs at least one.

- Write a check that can fail. A command that ends in `|| true` or `exit 0` proves nothing.
- Write an exact command. A placeholder such as `<sha>` is refused.
- Start checks with tools every machine has. `grep`, `sed`, `cat`, `find` and similar may be missing
  on a Windows machine; use `git grep -q <text> -- <file>` or `git ls-files <pattern>`.
- Pair a test filter with a check that the test file exists, as in the example. A filter that
  matches no test fails the check, and the second check also catches a renamed file.
- A check stops after 900 seconds. For a longer one write `{cmd: "make smoke", timeout_s: 1800}`.
- If the command writes a JUnit, TRX or NUnit file, name it with `report:` so the evidence lists
  each failing test: `{cmd: "pytest --junitxml=out/tests.xml", report: "out/tests.xml"}`.
- A check must leave the worktree as it found it. Apart from the declared report, a file it writes
  must be in a folder that git ignores; otherwise the evidence is invalid and the card is blocked.

[What verified means](../explanation/verification.md) explains how the worker judges a check.

### 2. Set the scope

`scope.paths` lists the files the card may change, as globs. `scope.forbid` lists files it must not
change.

- Write one path per list entry. Globs have no `{a,b}` form, and a comma inside an entry makes it
  match nothing.
- Keep it narrow. Two agent cards whose scopes overlap never run at the same time in one repo, and a
  glob reserves everything under the folder before its first wildcard. Without `scope`, a card
  reserves the whole repository (`**`).
- Include the test file your check runs. A card cannot make a test pass that it may not edit.
- The team's `[defaults] forbid` list in `team.toml` (scenes, prefabs, textures and other files that
  do not merge) is added to every card. A card that must change such a file lists it in
  `allow_binary`. Moving or renaming one counts as changing it, so list the old path too.

During a run, an edit outside the scope is recorded as a warning, which a Claude Code agent sees at
once. Before the commit the worker reverts files outside the scope that the agent did not edit
itself, such as files rewritten by an editor or an importer. It does so for vendors that report the
files they edit: Claude Code and Codex. If nothing is left, the card is blocked with "the card's
scope matched none of the N file(s) the agent changed".

### 3. Set the size and the budget

Only cards of size `S` or `M` run. An `L` or `epic` card is split first: see
[Plan and approve work](plan-and-approve-work.md).

`budget` sets what the run may use. `work task new` fills in these defaults for the size:

| Size | Minutes | Tool calls | Tokens | Files |
|---|---|---|---|---|
| `S` | 20 | 40 | 200,000 | 4 |
| `M` | 60 | 120 | 800,000 | 12 |

A card written by hand without `budget` gets 30 minutes, 80 tool calls, 400,000 tokens and 10 files,
whatever its size. Tokens may be written as `200k` or `1.5M`. The budget warns the agent and does
not stop it; see [Why cards are quantified](../explanation/why-quantify.md).

### 4. Lint the card

Run this before you file. It needs no network and changes nothing.

```bash
work task lint --file card.md
```

```text
OK: agent size S
```

Invalid YAML is reported with the line and the corrected line. The two usual traps are a colon and a
space in an unquoted value, and a single quote inside a single-quoted value (`can't` must be
`can''t`):

```text
INVALID: invalid YAML (mapping values are not allowed here); line 2: a colon and a space inside an unquoted value starts a new key; quote the value: write 'goal: "Fix the lantern: it must not pay twice"' instead of 'goal: Fix the lantern: it must not pay twice'
these lines would fix it:
  line 2: goal: "Fix the lantern: it must not pay twice"
  line 4: - 'python tools/check_reward.py --case "can''t repeat"'
```

`--fix` rewrites those lines in the file. It still exits with an error, so run the lint once more.

```bash
work task lint --file card.md --fix
```

A card that parses can still carry warnings, one per line after `OK`. They do not stop filing; each
names a trap that wastes a run. See [Warnings](#warnings).

### 5. File the card

Use one of three ways.

**With `work do`.** Say what you want, inside a checkout of the repo, and skip steps 1 to 4:

```bash
work do "fix the flaky login test"
```

An agent reads the repository without changing it and drafts the card: goal, checks, scope, size and budget.
The command prints all of it and asks. Read the checks: they will run on your machines.

- `y` files the card. Size S or M is approved with it, so a worker may start at once. Size L or larger is filed
  proposed, to be split with `work plan`.
- `n`, or Enter, files nothing.
- Anything else is taken as what to change (`also cover logout`), and you get a new draft.

The first vendor in `prefer` drafts; `--vendor` picks another. Without a terminal to ask you on, the card is
filed proposed and waits for `work approve`. The draft costs one short agent session, which no budget limits.

**With `work task new`.** Pass the fields as flags. Repeat `--accept`, `--paths`, `--forbid`, `--caps`
and `--depends` for several values.

```bash
work task new acme/game --title "Drowned Lantern pays its reward once" --goal "The Drowned Lantern quest pays its reward once per character" --accept "dotnet test server/tests/Game.Quests.Tests --filter FullyQualifiedName~DrownedLanternRewardTests" --accept "git ls-files --error-unmatch server/tests/Game.Quests.Tests/DrownedLanternRewardTests.cs" --paths "server/src/Game.Quests/DrownedLantern/**" --paths server/tests/Game.Quests.Tests/DrownedLanternRewardTests.cs --forbid "server/src/Game.Contracts/**" --size S
```

```text
created acme/game#1 [S] fm:ready
  warning: no `team`: the card lands on the director's desk unless a lane label or its paths place it
```

`work task new` files a card of size S or M approved and `fm:ready`: a worker may start it at once. It
files the card `fm:proposed` instead when:

- the size is `L` or `epic`;
- you pass `--state proposed`;
- people are configured and you may not release that team's cards. The output then says
  `not released:` and why. See [Set up a team of people](set-up-a-team-of-people.md).

The flags cover the title, goal, checks, scope, size, budget (`--minutes`, `--tool-calls`,
`--tokens`, `--files`), `--agent`, `--caps`, `--depends`, `--serial`, job cards
(`--type job --runner <name> --arg key=value`) and `--notes`. The
[command reference](../reference/cli.md) has the full list. Fields without a flag, such as
`milestone`, `team`, `groups` or `publish`, go into the issue body: file with `--state proposed`,
edit the issue, then approve it.

**By hand.** Create an issue whose body is your `card.md` and give it the label `fm:proposed`.
Without that label `work approve` releases nothing. `work labels acme/game` creates the `fm:*` labels in
a repository once.

```bash
gh issue create --repo acme/game --title "Drowned Lantern pays its reward once" --body-file card.md --label fm:proposed
```

Lint the issue, then approve it. With one repo configured the number alone is enough; with several,
write `acme/game#42`.

```bash
work task lint 42
work approve 42
```

`workcard/templates/github/task.md` in the Workcard source is an issue template with the marker and a
starting card. Copy it to `.github/ISSUE_TEMPLATE/` in your code repo to get it in GitHub's "New
issue" page.

Put the milestone in the card (`milestone:`), as in the example. A milestone assigned only on GitHub
is used by mandates and milestone views when the card has no `milestone:` line, but a milestone
freeze reads the card line only, and `work task lint --file` cannot see it.

> **Editing a card voids its approval.** The approval covers the exact title and body. After any
> edit, by anyone, the card shows as "ready but not approved" and no worker takes it. Run
> `work approve <n>` again. See
> [Approve again after an edit](plan-and-approve-work.md#approve-again-after-an-edit). Workcard's
> own rewrites record the new text as approved in the same step, where a rule allows it: see
> [What records an approval](../explanation/security.md#what-records-an-approval).

### 6. See where it stands

```bash
work why 42
```

`work why` says what the card waits for: an approval, a dependency, a lock, a free machine.

## What filing refuses

| Refused | The message contains |
|---|---|
| A goal shorter than 8 characters | `goal must be a concrete one-sentence outcome` |
| An agent card of size S or M with no check | `agent tasks need at least one runnable acceptance command` |
| A check with a placeholder such as `<sha>` | `a check is an exact command` |
| A `base` that is not a full commit SHA | `base must be a full 40-character commit SHA` |
| A job card without a `job` section, or with arguments its runner does not take | `job tasks need` or `does not take` |
| A comma inside a scope path, a forbid glob, an exclusive path or a capability | `contains a comma: it is read as ONE value` |
| A scope path that matches no file and whose top folder is missing on the base branch but close to the name of one that exists, such as `sever/src/**` beside `server/` or `assets/` beside `Assets/` | `matches no file or folder`, then `did you mean` with the path it probably meant |
| A check the team forbids with `[cards] forbid_acceptance` in `team.toml`, such as an unfiltered full suite | `runs the full suite` |

The first five apply to every card: `work approve` does not release a card that does not parse, and a
worker blocks one that stopped parsing after its release. The last three are applied when a tool
files the card: `work task new`, `work plan`, `/work-breakdown`, recipes and the MCP tools. Those tools
also split comma-joined values, so `--paths a,b,c` is three paths. For an issue written by hand,
only `work task lint <n>` reports the last three; `work approve` does not repeat them.

The scope-path check reads a clone of the code repo on the filing machine (the worker's or the merge
queue's) and is skipped when there is none. A card may create a new top-level folder: a path under a
folder that does not exist yet is filed with a warning. Only a folder name close to an existing one
is refused, because it is most likely mistyped and the worker would revert every change the agent
makes as out of scope.

## Warnings

`work task lint`, `work task new` and every plan print these. `foreman_validate_card` and
`foreman_create_task` return them.

| Warning about | What to do |
|---|---|
| A check that ends in `exit 0` or `\|\| true` | Remove it: the check can never fail. |
| A check with parentheses | The agent's tool rules cannot allow it, so only the worker runs it. Keep it only as a final check. |
| `dotnet test --filter` with no check that the test file exists | Add `git ls-files --error-unmatch <file>` or `test -f <file>`. |
| A check that starts with a Unix-only tool | Use git or a project script, or give the check an `os:` form. |
| A check that runs a test file outside `scope.paths` | Add the file to the scope, or drop the check. |
| A check that runs a test file inside `scope.forbid` | Nothing, when the test must not change ([Lock the tests](#lock-the-tests-a-card-must-pass)). Otherwise take it out of `scope.forbid`. |
| `scope.paths` of `**`, or a glob whose fixed part is one top-level folder, such as `server/**` | Narrow it to the files the card changes. |
| A scope path under a top-level folder that is not on the base branch: `the card creates a new top-level folder` (only on a machine with a clone of the code repo) | Nothing, when the card is meant to create the folder. Fix the path when it is mistyped. |
| A scene, prefab, texture or similar file in the scope without `allow_binary` | Add it to `allow_binary`, or the run is blocked for review. |
| `parallel_safe: false` | Prefer an exact scope, `exclusive` or `groups`; see [Coordinate parallel work](coordinate-parallel-work.md). |
| No `team` | Add `team:`. Without it the card lands on the director's desk unless a lane label or its paths place it. |
| `after:` without `build_on` or `depends_on` | See [Choose the starting commit](#choose-the-starting-commit). |
| A correction whose goal names a file outside its scope | Add the file to `scope.paths`. |
| The scope overlaps 3 or more ready or claimed cards (filing only) | Narrow it. `[cards] overlap_warn` in `team.toml` sets the count; `0` turns it off. |
| No milestone, or, when linting an issue, a milestone that is frozen or capped | Add `milestone:`, or see [Approve a milestone](approve-a-milestone.md). |

## Checks that differ per OS

A check can name a target that each machine resolves, or carry one command per OS:

```yaml
acceptance:
  - target: unity-check
  - os: { windows: "powershell.exe -NoProfile -File build.ps1 smoke", posix: "make smoke" }
```

```toml
# team.toml
[defaults]
targets = { windows = "powershell.exe -NoProfile -File build.ps1 {target}", posix = "make {target}" }
```

In a JavaScript repo the package manager is the same on every OS, and one line makes `target: check`
run `pnpm check` everywhere. `work setup` writes this line, commented out, for the package manager it
finds:

```toml
[defaults]
targets = { windows = "pnpm {target}", posix = "pnpm {target}" }
```

The OS keys are `windows`, `linux`, `darwin` and `posix` (Linux and macOS). Each worker runs the
command for its own OS. A machine with no command for one of the card's checks does not take the
card, and `work why <n>` shows `No command for <os> in: ...` for that machine. A Linux machine can
therefore take every card that does not need Windows.

## Lock the tests a card must pass

An agent that may edit a test can make it pass by loosening it. When the tests are already there and
say what the card must do, name them in `scope.forbid`:

```yaml
goal: "Price rounding follows the ledger's rules"
acceptance:
  - "pytest tests/pricing"
scope:
  paths: ["src/pricing/**"]
  forbid: ["tests/**"]
```

- **A run that changes a locked file is blocked**, whatever its checks say. Changing, adding, moving
  and deleting all count. The worker judges the commit, so an edit made through the shell counts too.
- The blocked reason names the files, and the next attempt is told.
- A locked file that a tool rewrote and the agent did not edit is put back, like any file outside the
  scope. This needs a vendor that reports its edits; with another one the run is blocked.
- Files in `allow_binary` and `[defaults] derived` are exempt. Work merged in from other cards does
  not count.
- Corrections and merge fixes take over the lock. To let one change a test, take the file out of
  `scope.forbid` and approve the edit.
- The lock covers the files you name. A change to a test runner's settings elsewhere can still switch
  a test off, so lock those files too (`conftest.py`, `pyproject.toml`) where that matters.

A card that writes its own tests cannot lock them. For those, see
[Do the new tests fail without the change](../explanation/verification.md#do-the-new-tests-fail-without-the-change).

## Require a check of every card that touches some paths

A team can require checks that no card has to name. List them in `team.toml`:

```toml
# team.toml
[defaults]
checks = [
  { cmd = "pnpm check" },
  { cmd = "pnpm --filter @app/web build", when = ["apps/**", "packages/**"] },
  { cmd = "pnpm drives", timeout_s = 3600, when = ["apps/**", "packages/**"] },
]
```

An entry is a command, or a table with the fields of a check plus `when`. An entry without `when`
runs for every card.

- **What the card changed decides.** When the worker verifies a run's commit, a team check runs if
  one of the files the commit changed matches `when`. A card scoped to `**` that changed only
  `docs/` skips the browser suite, and a card that left its scope does not escape it.
- **Before there is a commit, the scope decides.** Which machine can take the card, the pre-flight
  and the list of checks the agent is told to run itself go by the card's `scope.paths`.
- **They add to the card's checks and run after them.** A card cannot switch one off. A team check
  whose command is one of the card's own runs once.
- **You see them before you approve.** `work task lint` and `work approve` list the team checks that
  match the card's scope, after its own:

```text
OK: agent size S
  team check: pnpm check (every card)
  team check: pnpm drives (when it changes apps/**, packages/**)
```

- **The merge queue runs them too**, for the files the accepted commit changes, on the merged result.
  A command that `[merge] path_checks` also names runs once.
- **Agent cards only.** A job card and a `baseline: true` card get none.
- `[cards] forbid_acceptance` does not apply to them. In a run's result each stage that came from
  the team says so (`source: team`).

`work team edit` and `work doctor` refuse an entry they cannot read, so a required check never
silently fails to run.

## Choose how the result is published

`publish` on a card, or `[defaults] publish` in `team.toml`, decides what the worker does with a
verified commit. The default is `draft_pr`.

| Value | The worker |
|---|---|
| `none` | pushes nothing |
| `push` | pushes the tested commit to the run's branch |
| `draft_pr` | pushes and opens a draft pull request |
| `pr` | pushes and opens a pull request that is ready for review |

Publishing never merges. One machine opens the pull request of a run: the worker that verified it.
Another worker opens it only if that worker has not done so within 10 minutes. A pull request
replaced by a newer run of the card, or belonging to a cancelled or superseded card, is closed with
a comment. Branches are kept.

## Install dependencies in every checkout

A run works in a new git worktree, which holds only the files git tracks: no `node_modules`, no `.venv`. Name
the command that installs them once per repo, in `team.toml`, instead of in every check:

```toml
[[repos]]
name = "acme/web"
base = "main"
setup = ["pnpm install --frozen-lockfile"]
```

Workcard runs the commands, in order, before it uses a checkout: in a run's worktree before the agent starts, in
a reviewer's checkout, and in the merge queue's clone before the checks on the merged result. `work setup` writes
the line itself when it runs inside the repo's checkout and finds `pnpm-lock.yaml`, `package-lock.json`,
`yarn.lock` or `uv.lock` at its root.

- What the commands write must be in a folder that git ignores. A tracked file they change, such as a lock file,
  is put back. A new file that git does not ignore fails the setup.
- They run without the secrets in the worker's environment, like checks. A private registry needs its login in a
  file on the machine, such as `~/.npmrc`.
- When a command fails, the agent is not started and no tokens are spent. The card is blocked as a
  [tooling block](troubleshoot.md#tooling-blocks), does not use up an attempt, and is retried by itself.
- A review goes on without it. The merge queue tries again, and when the base branch cannot be set up either, it
  blames no card and waits 10 minutes.

## Regenerate files before the commit

`generate` lists commands that run after the agent exits and before the worker commits, so generated
files are part of the tested commit. A failing generate step blocks the run and leaves the checks
unrun.

```yaml
generate: ["make contracts", "make content"]
```

Set it for every card with `[defaults] generate` in `team.toml`. A step with `when` runs only if the
card's scope, or what the run changed, touches those globs. A step without `when` always runs.

```toml
# team.toml
[defaults]
generate = [
  { cmd = "make content", when = ["server/content/**"] },
  { cmd = "make contracts", when = ["server/src/Game.Contracts/**", "server/content/**"] },
]
derived = ["server/content/*.json", "**/link.xml"]
```

`[defaults] derived` lists the generated files. A derived path reserves nothing when a card is
claimed, so two cards that regenerate the same file can run together. Edits there are not reported
as out of scope, and the block on binary files does not apply to them.

## Publish what a check produces

A check can produce evidence a reviewer needs to see: a recording of the app being clicked through, a
screenshot per step, a report. Have the check write those files into the run's artifacts folder,
`artifacts/` under the folder `WORKCARD_RUN_DIR` names. Workcard publishes what is there after the
checks have run, and links it in the issue comment, the pull request and the run's evidence record.

```yaml
acceptance:
  - pnpm check
  - cmd: pnpm walkthrough:card      # writes into $WORKCARD_RUN_DIR/artifacts/
    timeout_s: 1800
```

- **The folder is emptied before the checks run.** What the agent's own session or the pre-flight
  left there is gone, so every file is of the commit being checked. `WORKCARD_TESTED_SHA` names that
  commit (see [The card's context](../reference/environment-variables.md#the-cards-context)).
- **Nothing in it is committed** or counted against the card's scope or its file budget. A file a
  check leaves anywhere else in the worktree makes the evidence invalid and blocks the card.
- **Files are published whether the checks pass or fail.** A check that must produce a file should
  exit with an error when it did not.
- **A file in a subfolder keeps its path**, so `step1/shot.png` and `step2/shot.png` are two files.
- **`metrics*.json` at the top of the folder is not published.** It is read as
  [quality-gate numbers](../reference/card.md), as before.
- **Where the files go** is `[artifacts] store` in `team.toml`. With the default, `"none"`, the result
  only names paths on the worker: set `"lan"` or `"gh-release"` when the reviewer sits at another
  machine. `max_mb` and `max_run_mb` limit what is published, and `keep_days` removes the files of
  finished cards (see the [configuration reference](../reference/configuration.md#artifacts)).
- **The merge queue runs the card's checks again and publishes nothing.** It has no run, so
  `WORKCARD_RUN_DIR` is not set there. A check that also runs in the merge queue writes into a
  temporary folder when the variable is absent.

## Choose the starting commit

A card starts from the head of its repo's base branch, recorded when it is claimed. These fields
change when the card is released and where it starts. Issue numbers may be written `12` or `"#12"`.

| Field | The card waits until | It starts from |
|---|---|---|
| none | it is approved | the head of the base branch |
| `base: <40-character sha>` | it is approved | that commit |
| `depends_on: [12]` | #12 is accepted or merged | the head of the base branch |
| `base_from: 12` | #12 is accepted or merged | #12's accepted commit |
| `after: [12]` | #12 has a verified commit | the head of the base branch |
| `build_on: 12` | #12 has a verified commit | #12's verified commit |

- `after` only orders the cards. The base branch need not hold #12's changes when this card starts.
  A card that needs #12's code uses `build_on` or `depends_on`.
- With `depends_on` and no merge queue, the base branch holds #12's changes only after its pull
  request is merged. `base_from` does not depend on that.
- With the merge queue on, a `depends_on` card starts from the base branch plus the accepted commit
  of a dependency that is not merged yet. See [Enable the merge queue](enable-the-merge-queue.md).
- A job or a planned parent satisfies `depends_on` when it is done. A cancelled card never does.

A fix to verified or accepted work is a correction, with `fixes` or `corrects`. See
[Reviews and corrections](../explanation/reviews-and-corrections.md).

## What the agent is told

The [brief](../reference/glossary.md) for a run holds the working protocol, the card, the notes
after the YAML block, the failure of the previous run if there was one, and the last checkpoint. Two
things are added from the code repo, read at the commit the run starts from:

- **Skills.** `skills: [add-quest]` on the card, or else the skills of the card's team, name folders
  under `.claude/skills/`. Each `SKILL.md` is copied into the brief, up to 24,000 characters. A
  skill that is not in the repo is named in the brief as missing.
- **Repository rules.** Each `.claude/rules/*.md` file whose front-matter `paths:` touch the card's
  scope is copied into the brief after the skills, up to 6,000 characters per file. Codex and cloud
  sessions then read what Claude Code loads by path on its own. A rule file without `paths:` is not
  copied.

[Standing rules](coordinate-parallel-work.md#hold-every-card-to-a-decision) that reach the card are
added too.

The protocol tells the agent not to guess at a decision that is not its own: it runs `work ask`, the
run ends without anything being verified, and the card waits for your answer. See
[Answer a question from an agent](answer-a-question.md).

## See also

- [Card reference](../reference/card.md)
- [Plan and approve work](plan-and-approve-work.md)
- [Coordinate parallel work](coordinate-parallel-work.md)
- [What verified means](../explanation/verification.md)
- [Troubleshoot](troubleshoot.md)

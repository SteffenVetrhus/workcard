# Your first card

After this page you have set Workcard up for one of your own repositories, filed one card, watched a worker run
and verify it, and accepted the result. Allow about half an hour, most of it the agent working.

The output shown on this page was captured from Workcard's offline sandbox, where the repository is called
`demo/ashen-marsh`, the machine `laptop` and the vendor `demo`. Your names, card numbers and commit ids differ.
The wording is what you will see.

## Before you start

- `work` is [installed](1-install.md) and you are signed in with `gh auth login`.
- You have a GitHub repository you can push to. This page calls it `acme/game`.
- `claude` or `codex` is installed and signed in on this machine.
- The repository has a command that can check a small change, such as one test file.

## 1. Set up the machine

Name a control repo and your code repo. The control repo is a private repository where Workcard keeps its
state. It is created if it does not exist.

```bash
work setup --control acme/workcard-control --repo acme/game
```

`work setup` works through these steps and says what it did at each one:

1. Asks before creating `acme/workcard-control` as a private repository. With `--yes` it asks nothing and
   creates nothing; add `--create-control` to create the repository without the question.
2. Detects your agent CLIs, Blender, Unity editors and an NVIDIA GPU.
3. Writes this machine's settings to `worker.toml` in the Workcard home (`~/.workcard`).
4. Clones the control repo and creates the shared settings file, `team.toml`, in it, with your GitHub login
   as its reviewer. Run from inside your code repo's checkout, it also writes which files agents may never
   edit (`[defaults] forbid`): the scenes, prefabs and art of a Unity project when it finds one, and nothing
   otherwise. Outside a checkout it asks; `--kind unity` or `--kind other` answers on the command line.
5. Creates the `fm:*` labels on `acme/game`.
6. Installs the `foreman` skill, the `/work-*` commands and the MCP server into each agent CLI it found.
7. Asks `Run the worker in the background at login? [Y/n]`. Answer `n` for now, so that you can watch the
   worker in a terminal in step 4.
8. Runs the checks of `work doctor` and prints the result.

If a check fails, the line says how to fix it. Run the checks again at any time:

```bash
work doctor
```

## 2. Check that you are a reviewer

Only people listed under `reviewers` in `team.toml` may accept work. When `work setup` created `team.toml`, it
put your GitHub login there and said so:

```text
  alice is its reviewer: the one who may accept work with work accept (change `reviewers` with work team edit)
```

Check who Workcard thinks you are. The first line must name the same login:

```bash
work whoami
```

You only need to edit the file in two cases: setup said ``no login found for its `reviewers` ``, or the control
repo already had a `team.toml` that does not list you. `work setup` never changes the `reviewers` of an
existing `team.toml`. Open it:

```bash
work team edit
```

Put your GitHub login in the `reviewers` line. If there is none, add it near the top, above the first line
that starts with `[`:

```toml
reviewers = ["alice"]
```

Save and close the editor. Workcard validates the file and pushes it to the control repo.

With nobody in `reviewers`, `work accept` in step 6 refuses with `no reviewers configured`.

## 3. File a card

A card states a goal, a check that proves the goal is met, the files that may change and a budget. Pick a small
change your repository can check with one command. For a Python repository:

```bash
work task new acme/game --title "Add slugify" --goal "slugify('Ashen Marsh') returns 'ashen-marsh'; add the function and a test" --accept "pytest tests/test_slug.py" --paths src/slug.py --paths tests/test_slug.py --size S
```

For a web app in a pnpm monorepo, the same card names the package's own test command:

```bash
work task new acme/app --title "Format prices" --goal "formatPrice(1999, 'NOK') returns 'kr 19,99'; add the function and a test" --accept "pnpm --filter @app/web test format-price" --paths apps/web/src/lib/format-price.ts --paths apps/web/src/lib/format-price.test.ts --size S
```

- `--accept` is the check. Use a command that fails today and passes when the work is done.
- `--paths` is the scope. The worker reverts changes outside it. A path under a top-level folder that the
  repository does not have yet is accepted with a warning, because the card may create that folder. It is
  refused when the folder's name is close to an existing one, such as `test/test_slug.py` in a repository
  with `tests/`.
- `--size S` gives the card the default budget for a small card: 20 minutes, 40 tool calls, 200,000 tokens,
  4 files.

```text
created demo/ashen-marsh#7 [S] fm:ready
  warning: no `team`: the card lands on the director's desk unless a lane label or its paths place it
```

The card is a GitHub issue with the label `fm:ready`. Because you typed the command yourself, a card of size S
or M is approved at once. The warning is harmless here: with no teams configured, every card comes to you.

> **The short way.** From now on, `work do "add slugify"` inside your checkout does this step for you: an agent
> drafts the card, you read it and answer `y`. Write this first one by hand to see what a card holds.

> **Editing a card.** Approval covers the exact text of the issue. If you edit the issue afterwards, workers
> refuse it until you run `work approve <n>` again.

## 4. Start the worker

In a second terminal:

```bash
work worker start
```

The worker claims the card, starts the agent in a fresh git worktree, and waits for it to finish:

```text
2026-11-28T11:06:18+00:00 [laptop] worker up: caps=['git', 'make', 'node', 'os-linux', 'python'] vendors=['demo'] slots={'agent': 2, 'job': 2, 'cpu_heavy': 1, 'gpu': 1, 'cloud': 4, 'unity': 1}
2026-11-28T11:06:19+00:00 [laptop] claimed demo/ashen-marsh#7 generation 1 -> demo (agent slot) run 20261128T110619-laptop-ik1e
2026-11-28T11:06:21+00:00 [laptop] finished demo/ashen-marsh#7 g1: PASS -> verified (minutes 0.0/20.0 (0%) | tool_calls unknown | tokens unknown | files unknown)
```

When the agent exits, the worker commits what the agent left in the worktree, runs the check itself and, if it
passes, pushes the branch and opens a draft pull request. The agent never commits or pushes.

Leave this terminal open. Stop the worker with Ctrl+C when you are done.

## 5. See where the card is

```bash
work status --board
```

```text
Workcard   Sat 28 Nov 11:06   merge queue: 3

WAITING FOR YOU (2)
  #5  S  Marsh fog volumes  verified: review it and accept or send it back
  #7  S  Add zone notes     verified: review it and accept or send it back
...
```

Ask about one card:

```bash
work why 7
```

```text
#7  Add zone notes
  next move: you: no team owns it
  > verified at 1d440aca7f5b; director decides: no team owns it
  label fm:verified, control state verified
```

"Verified" means the check passed on that exact commit, `1d440aca7f5b`. The issue on GitHub has a comment with
the check results.

If the card is `blocked` instead, `work why` gives the failing check and the next command. See
[Troubleshoot](../how-to/troubleshoot.md).

## 6. Accept the commit

Read the pull request. If the change is right, accept exactly the commit that was verified:

```bash
work accept 7 --sha 1d440aca7f5b
```

```text
accepted #7 at 1d440aca7f5b8c9601794bf93254f87f09476c9f (tag fm/accepted/demo/ashen-marsh/7)
```

Workcard tags the commit and marks the card accepted. It refuses any other commit, and anyone not in
`reviewers`.

## 7. Merge

Merge the pull request on GitHub as you normally would. Workcard never merges unless you turn on the
[merge queue](../how-to/enable-the-merge-queue.md). On its next pass the worker sees the accepted commit in the
base branch and marks the card merged.

Until then `work status` and `work why` describe the card as waiting for "the merge queue", also when the queue is
off. It is waiting for your merge.

## 8. Run the worker in the background

Stop the worker in the second terminal, then register it to start at login:

```bash
work worker install
```

## What to do next

- From Claude Code or Codex, type `/work-breakdown` followed by a description of a larger piece of work. The agent
  proposes a tree of cards and waits for your approval:
  [Plan and approve work](../how-to/plan-and-approve-work.md).
- Have another agent review every result: [Work alone with a reviewing agent](../how-to/work-alone.md).
- Add a second machine with one command: [Add a machine](../how-to/add-a-machine.md).
- Learn what makes a card good: [Write a card](../how-to/write-a-card.md).
- Read how the pieces fit: [How Workcard works](../explanation/how-workcard-works.md).

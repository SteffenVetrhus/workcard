# Why cards are quantified

After this page you can explain why Workcard wants a goal, a check, a scope and a budget on every
card before anything runs, and predict what happens when a run goes past its budget. The page has no
steps to follow. To write a card, see [Write a card](../how-to/write-a-card.md).

## Four things, fixed before the work starts

A long, open-ended agent session has no stated end. It spends tokens on work nobody asked for, and
"done" is the agent's own opinion. Workcard's answer is to fix four things on every
[card](../reference/glossary.md) before a worker may take it. Each one gives Workcard something it
can act on without a person watching.

| On the card | Without it | What Workcard does with it |
|---|---|---|
| A goal (`goal`) | The agent decides what the work is. | Gives it to the agent with the instruction to do only what the goal and the checks require. |
| A check (`acceptance`) | "Done" cannot be tested. | Runs it itself on the committed result. Only a passing check makes a card verified. |
| A scope (`scope`) | The agent drifts into nearby code, and two agents edit the same file. | Reserves the files against other running cards, warns the agent when it edits outside them, and reverts files outside them that the agent did not edit itself. |
| A budget (`budget`) and a size (`size`) | A run has no natural end. | Warns the agent as it uses the budget up, stops a run that goes far past its time, and records what was used. |

The rules are enforced where a card is written, not after a run has failed. A goal shorter than 8
characters is refused, an agent card of size S or M without a check is refused, and `work task lint`
warns about a check that cannot fail or a scope that reserves the whole repository.

## Why only S and M cards run

A card has a size: `S`, `M`, `L` or `epic`. A worker takes only `S` and `M` cards. `work approve` does
not release a larger one, and a worker that meets one answers "Size L must be decomposed first
(`work plan`)". It must be split into smaller cards before any of it runs
([Plan and approve work](../how-to/plan-and-approve-work.md)).

Small cards are what make the other three parts work:

- **A check can cover it.** One command can prove a narrow outcome. No single command proves "the
  boss fight works".
- **A failure is cheap.** A run that goes wrong costs one small budget, not an afternoon.
- **Cards can run side by side.** Narrow scopes rarely overlap, so several machines work at once.
- **A person can review it.** By default Workcard rates a change above 200 lines as medium risk and
  above 800 as high risk.

These are the starting budgets for each size. Those of `L` and `epic` are estimates for planning;
such a card never runs.

| Size | Minutes | Tool calls | Tokens | Files |
|---|---|---|---|---|
| `S` | 20 | 40 | 200,000 | 4 |
| `M` | 60 | 120 | 800,000 | 12 |
| `L` | 180 | 400 | 3,000,000 | 40 |
| `epic` | 600 | 1,500 | 10,000,000 | 200 |

`work task new` uses these numbers. The planner uses calibrated ones: once 5 passing agent runs of a
size are recorded on one setup, the budget for that size is the 75th percentile of what those runs used,
plus 20%. A setup is a vendor with the model and effort level its runs used, and only each vendor's latest
setup counts: a new model or effort level spends tokens differently, and runs on an older one would set
budgets too small. Runs recorded before results carried the model stop counting once that vendor's new
runs record one. When more than one vendor has enough runs, each number is the largest of theirs, since
any of them may run the card. `work stats` prints the budgets in use, how many runs stand behind each,
and the setups they came from:

```text
4 runs recorded; pass rate 75%
  S     default    n=3    minutes=20 tool_calls=40 tokens=200,000 files=4
  M     default    n=0    minutes=60 tool_calls=120 tokens=800,000 files=12
  L     default    n=0    minutes=180 tool_calls=400 tokens=3,000,000 files=40
  epic  default    n=0    minutes=600 tool_calls=1500 tokens=10,000,000 files=200
...
```

## What the budget does during a run

The budget is soft. It warns; it does not stop the run. Stopping at 100% would throw away work that
is one test run from finished, and the check decides whether a run succeeded, not the meter. A run
that goes over budget and passes its checks is verified like any other, and the run comment shows
what it used next to the budget.

The worker keeps a ledger for each run and measures four things against the budget: minutes, tool
calls, tokens and files changed. Each of them warns once at 50%, at 80% and at 100%. A warning
starts with `[workcard] budget <percent>% used on <metric> (<used>/<budget>).` and goes on:

| At | The agent is told |
|---|---|
| 50% | ``Check you are on the shortest path to the acceptance checks.`` |
| 80% | ``Start wrapping up: finish the smallest useful increment, run the acceptance commands, and `work checkpoint` anything left.`` |
| 100% | ``Budget exceeded. Do not expand scope: run acceptance now, record what remains with `work checkpoint`, then `work done`.`` |

An edit outside the card's scope warns the same way, once per file: revert it unless the checks
strictly require it, and say why in the checkpoint.

A stuck agent is told so too. When it makes the exact same tool call a third time with no file edited
in between (the same `dotnet test` with nothing changed), or keeps getting exactly the same output
back from it, it is warned with `[workcard] repeat: you made this exact call <n> times ...`: read the
output and change approach, or checkpoint and finish. The warning comes again at every fifth repeat.
Workcard's own `work` commands and MCP tools never count. Like the budget warnings it never stops the
run; the idea comes from Hermes Agent's tool-call loop guardrail.

How a warning reaches the agent depends on the vendor. A Claude Code agent gets it in its session,
right after the tool call that crossed the line. Codex cannot receive a message in the middle of a
run, so the warning is written to the ledger, and the agent is told to look at `work budget`, which
prints the usage, says when to wrap up, and repeats the latest repeat warning.

## The backstop

One limit is hard. A run that goes far past its time budget is stopped, in two stages.

1. At `backstop_factor` times the card's `budget.minutes`, the worker asks the agent to wrap up.
   From then on a Claude Code agent is refused every tool except Workcard's own commands, with the
   message `runaway backstop: this task is far past its time budget`, and `work budget` answers
   `BACKSTOP: checkpoint and finish now.` The agent is meant to write a checkpoint and end.
2. `backstop_grace_seconds` later, the worker kills the agent's whole process tree.

| Setting | Default | Meaning |
|---|---|---|
| `backstop_factor` | `3.0` | Multiple of `budget.minutes` at which the run is asked to stop. `0` turns the backstop off. |
| `backstop_grace_seconds` | `300` | Seconds between the request and the kill. |

Both are top-level keys, in `team.toml` in the control repo or in `worker.toml` in the Workcard home,
and a machine's own value wins. With the defaults, an `S` card with 20 minutes is asked to stop
after 60 minutes and killed after 65.

Only time triggers the backstop. Tokens, tool calls and files only warn.

A stopped run is not thrown away. The worker commits what the agent left and runs the checks as
usual, so the card ends verified if they pass and blocked if they do not. Either way the run comment
says "Runaway backstop triggered: consider splitting this task", the dashboard labels the card
Backstop, and a `backstop` notice goes to Discord where notices are set up. The agent's checkpoint
is given to the next run of the card.

A cloud session cannot be asked to wrap up. The worker stops waiting for it after the same time,
factor times minutes plus the grace period, and for a cloud session a factor of `0` counts as 3. See
[Run on cloud sessions](../how-to/run-on-cloud-sessions.md).

## Honest usage numbers

A budget is only useful if the numbers measured against it are true. Not every vendor reports
everything, so Workcard records a number it cannot measure as unknown, never as 0.

| Adapter kind | Tool calls | Tokens | Dollars | Files changed |
|---|---|---|---|---|
| `claude` | yes | yes | yes | yes |
| `codex` | yes | yes | no | yes |
| `generic` | with `output = "stream-json"`, if reported | with `output = "stream-json"` | with `output = "stream-json"`, if reported | no |
| `cloud` | no | no | no | no |
| `managed` | no | yes | yes | no |

Minutes are always measured, by the worker's own clock.

An unknown number is shown as `unknown` in the run comment and in `work budget`. It cannot trigger a
warning, and it is left out of calibration, so a vendor that reports nothing never passes for a
cheap one in `work stats` or in the budgets the planner uses. [Money](money.md) explains what the
dollar figures mean for each kind of billing.

## See also

- [What verified means](verification.md)
- [How Workcard works](how-workcard-works.md)
- [Write a card](../how-to/write-a-card.md)
- [Plan and approve work](../how-to/plan-and-approve-work.md)
- [Configuration reference](../reference/configuration.md)

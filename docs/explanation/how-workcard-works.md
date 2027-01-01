# How Workcard works

This page explains the parts of Workcard and how a card moves through them, so that the commands and settings
elsewhere make sense. It has no steps to follow. To get something running, start with the
[tutorial](../tutorial/1-install.md).

## The idea

A long, open-ended agent session spends tokens on work nobody asked for, and nobody can tell when it is done.
Workcard turns work into cards. A card is small and states, before anything runs, what the outcome is, which
command proves it, which files may change and how much time and how many tokens it may use. Large work is split
into cards first, a person approves the plan, and workers on your machines run the cards in parallel.
[Why cards are quantified](why-quantify.md) gives the reasoning.

## Four parts, no server

```mermaid
flowchart LR
  you([You]) -- "file and approve cards" --> queue[("Queue<br/>GitHub Issues")]
  queue -- "cards" --> w1["Worker<br/>machine 1"]
  queue -- "cards" --> w2["Worker<br/>machine 2"]
  w1 <-- "claims, state" --> control[("Control repo<br/>private git repo")]
  w2 <-- "claims, state" --> control
  w1 -- "branch, draft PR,<br/>issue comment" --> results["Results<br/>on GitHub"]
  w2 -- "branch, draft PR,<br/>issue comment" --> results
  results -- "review, accept, merge" --> you
```

| Part | Where it lives | What it holds |
|---|---|---|
| Queue | GitHub Issues in your code repo | One issue per card. The card is a YAML block in the issue body; its state shows as an `fm:*` label. |
| Control repo | A private git repository | The authoritative state of every card: claims, worker records, approvals, run records, spend, and the shared settings in `team.toml`. |
| Workers | One `work` process per machine | Each claims the cards its machine can run and gives every run its own git worktree. |
| Results | Pull requests and issue comments | A branch `fm/<owner>/<repo>/<n>/g<generation>` per attempt, the check results, usage against the budget and artifacts. |

Git and GitHub are the only shared infrastructure. Machines never talk to each other. Each one fetches the
control repo, changes it and pushes; a push that is rejected because another machine pushed first is retried on
the new state. That is how two machines never run the same card.
[The control repo](control-repo.md) describes the mechanism.

The control repo is the truth, and GitHub is a view of it. A label, a comment or a pull request is written only
after the change it reports has been committed to the control repo. Changing a label by hand changes nothing.

## The life of a card

```mermaid
stateDiagram-v2
  [*] --> proposed: filed
  proposed --> ready: approved
  ready --> claimed: a worker takes it
  claimed --> verified: checks pass on one commit
  claimed --> blocked: checks fail, or the run stops
  blocked --> ready: retry
  verified --> accepted: a person or a lead accepts that commit
  accepted --> merged: the commit is in the base branch
  merged --> [*]
```

- **Proposed.** The card exists and nothing will run it. Cards an agent files through the MCP tools always
  start here.
- **Ready.** Someone with write access to the control repo approved the card's exact text. See
  [Security model](security.md) for why approval is tied to the text.
- **Claimed.** One worker holds the card and is running it.
- **Verified.** The checks passed on a recorded commit. It means "ready for review", not "done".
- **Accepted.** A reviewer accepted that exact commit. Workcard tags the commit `fm/accepted/<owner>/<repo>/<n>`
  first; if the tag cannot be created, nothing is accepted.
- **Merged.** The accepted commit is in the base branch, established from git history, never from a label.

A card can also be **blocked** (a run ended without a verified commit), **cancelled**, or **superseded**
(replaced by a correction). A card that was split is **planned** and becomes **done** when all its children are
accepted, merged or done. Job cards also end in **done**. [States](../reference/states.md) has the full table,
including what each dependency field waits for.

## What happens in one run

```mermaid
sequenceDiagram
  participant W as Worker
  participant C as Control repo
  participant A as Agent
  participant G as GitHub
  W->>C: claim the card (a new generation)
  W->>W: create a worktree at the starting commit
  W->>A: start with the brief
  A-->>W: edits files, then exits
  W->>W: run generate steps, commit once
  W->>W: run every check on that commit
  W->>C: record the evidence and the new state
  W->>G: push the branch, open a draft PR, comment
```

Three rules in this sequence matter more than the rest.

**The worker commits and checks, not the agent.** Agents are told not to commit, push or open pull requests.
Whatever the agent leaves in the worktree is committed once, and the worker runs the checks on that commit
itself. An agent's claim that the tests pass is never evidence.
[What verified means](verification.md) covers the details.

**Every claim is a new generation.** Each attempt has its own branch and worktree. Recording a result is a
control-repo change that only the current generation can make. A worker that lost its claim, because the
machine slept or the network dropped, has its result set aside and changes nothing on GitHub.

**Only approved text runs.** A check is a shell command, so a card is code. A worker runs a card only if its
current text matches what was approved.

## Where people decide

Workcard automates the middle and leaves the ends to people.

| Decision | Who | Command |
|---|---|---|
| What to build | You | `work do`, `/work-breakdown` in an agent app, or `work task new` |
| Whether a plan may run | You | `work approve`, or `work mandate approve` for a whole milestone |
| Whether a result is right | A listed reviewer, or a team's lead within its risk level | `work accept --sha` |
| Whether it lands | You, or the merge queue if you turn it on | a normal merge |

You can hand more of this to agents as you come to trust it: team leads that accept low-risk work
([Set up a studio](../how-to/set-up-a-studio.md)), a mandate that approves a milestone once
([Approve a milestone](../how-to/approve-a-milestone.md)), and a queue that merges accepted work
([Enable the merge queue](../how-to/enable-the-merge-queue.md)). Each is off until you turn it on.

## See also

- [The control repo](control-repo.md)
- [How a worker chooses a card](scheduling.md)
- [What verified means](verification.md)
- [Security model](security.md)
- [Glossary](../reference/glossary.md)

# Plan and approve work

After this page you can turn a piece of work that is too large for one card into a tree of small
cards, review the tree, and release it to the workers.

## Before you start

- Workcard is set up on this machine. See [Install](../tutorial/1-install.md).
- To plan in Claude Code or Codex, the Workcard integration is installed there. See
  [Use Workcard from Claude Code and Codex](use-from-claude-code-and-codex.md).
- You are in a checkout of the code repo. The planner reads it.

## How a plan is shaped

Any card can be split into a tree. Only the leaves run.

- A leaf has size `S` or `M` and at least one check.
- A child of an `L` or `epic` card is strictly smaller than its parent. An `S` or `M` card splits
  into `S` and `M` cards.
- A tree is at most 4 levels deep.
- A child takes its parent's `milestone`, `priority`, `team` and `skills` unless it sets its own,
  and it waits for everything its parent `depends_on`.
- A split parent gets the state `planned`. It runs nothing, and becomes `done` when all its children
  are accepted, merged or done.

Children are filed `proposed`. Nothing runs until a person approves.

## Steps

### 1. File the parent

```bash
work task new acme/game --title "Bog Witch boss encounter" --goal "Players can fight the Bog Witch at the end of the Ashen Marsh" --size epic
```

```text
created acme/game#2 [epic] fm:proposed
  warning: scope.paths is `**`: it reserves the whole repository, so nothing else runs meanwhile
  warning: no `team`: the card lands on the director's desk unless a lane label or its paths place it
```

An existing issue with a card in its body works as well. The scope warning does not matter for a
parent: a parent never runs. For an issue someone wrote in plain words, see
[Plan from a plain issue](#plan-from-a-plain-issue).

### 2. Break it down

Choose one of three ways. In each, the whole breakdown is validated before anything is filed, and a
breakdown with one invalid child files nothing. The rules of
[Write a card](write-a-card.md#what-filing-refuses) apply to every child.

**In Claude Code or Codex.** Type the slash command with the issue, or with a description of the
work, and the agent files the parent for you:

```text
/work-breakdown acme/game#2
```

The agent in the chat reads the repository, files the parts that match a recipe as recipes, writes
the breakdown, files it, and shows you the tree and the total budget. It asks before it approves
anything.

**With a headless agent.** `work plan` asks an agent for the breakdown and files what it returns.
Claude Code runs in plan mode and Codex in a read-only sandbox; an agent of another kind is only
told not to change files.

```bash
work plan 2 --recursive
```

| Flag | Effect |
|---|---|
| `--recursive` | Plans each `L` or `epic` child in turn, until every leaf is `S` or `M`. |
| `--vendor <name>` | The vendor that plans. Default: the first entry of `prefer`, or else of `vendors`. |
| `--cwd <path>` | The checkout the planner reads. Default: the current folder. |
| `--from-file <file>` | Files your own breakdown and starts no agent. |

Planning uses that vendor's tokens. A planning call on this machine is stopped after 30 minutes.

**From a file.** Write the breakdown as a JSON list and file it. Each entry takes `title`, `notes`
and the fields of a card. `depends_on_local` names earlier entries of the same list by position,
from 0. An `L` or `epic` entry may carry its own `children`.

```json
[
  {"title": "Bog Witch stat validator",
   "goal": "tools/validate_boss.py fails when a boss file has a phase with no health threshold",
   "size": "S",
   "acceptance": ["python tools/validate_boss.py server/content/bosses/bog_witch.json"],
   "scope": {"paths": ["tools/validate_boss.py", "server/content/bosses/bog_witch.json"]}},
  {"title": "Bog Witch fight phases",
   "goal": "The Bog Witch fight has two phases that change at 60% health",
   "size": "L",
   "scope": {"paths": ["server/src/Game.Sim/Bosses/BogWitch/**"]},
   "depends_on_local": [0],
   "children": [
     {"title": "Phase 1: summon bog wisps",
      "goal": "In phase 1 the Bog Witch summons two bog wisps every 20 seconds",
      "size": "S",
      "acceptance": ["dotnet test server/tests/Game.Sim.Tests --filter FullyQualifiedName~BogWitchPhaseOneTests",
                     "git ls-files --error-unmatch server/tests/Game.Sim.Tests/BogWitchPhaseOneTests.cs"],
      "scope": {"paths": ["server/src/Game.Sim/Bosses/BogWitch/PhaseOne.cs",
                          "server/tests/Game.Sim.Tests/BogWitchPhaseOneTests.cs"]}},
     {"title": "Phase 2: fog and the lantern",
      "goal": "In phase 2 fog hides the Bog Witch until a player lights the drowned lantern",
      "size": "M",
      "acceptance": ["dotnet test server/tests/Game.Sim.Tests --filter FullyQualifiedName~BogWitchPhaseTwoTests",
                     "git ls-files --error-unmatch server/tests/Game.Sim.Tests/BogWitchPhaseTwoTests.cs"],
      "scope": {"paths": ["server/src/Game.Sim/Bosses/BogWitch/PhaseTwo.cs",
                          "server/tests/Game.Sim.Tests/BogWitchPhaseTwoTests.cs"]},
      "depends_on_local": [0]}
   ]},
  {"title": "Bog Witch arena",
   "goal": "The Bog Witch arena is laid out, lit and has its spawn points",
   "size": "L",
   "scope": {"paths": ["Assets/Scenes/BogWitchArena/**"]}}
]
```

```bash
work plan 2 --from-file plan.json
```

```text
acme/game#2 split into:
- #3 [S] Bog Witch stat validator
    ⚠ no `team`: the card lands on the director's desk unless a lane label or its paths place it
- #4 [L] Bog Witch fight phases (after #3)
    ⚠ no `team`: the card lands on the director's desk unless a lane label or its paths place it
  - #5 [S] Phase 1: summon bog wisps (after #3)
      ⚠ no `team`: the card lands on the director's desk unless a lane label or its paths place it
  - #6 [M] Phase 2: fog and the lantern (after #3, #5)
      ⚠ no `team`: the card lands on the director's desk unless a lane label or its paths place it
- #7 [L] Bog Witch arena — needs planning
    ⚠ no `team`: the card lands on the director's desk unless a lane label or its paths place it
review them (work tree acme/game#2), then: work approve acme/game#2
```

The `⚠` lines are the [warnings](write-a-card.md#warnings) of each card. The plan is also posted as
a comment on the parent issue. A card that already has children cannot be planned again: edit or
close its children. A card that is running, verified, accepted, merged or done cannot be split.

### 3. Review the tree

```bash
work tree 2
```

```text
5 card(s) under #2: 4 proposed, 1 planned

#2      epic  planned   Bog Witch boss encounter
  #3    S     proposed  Bog Witch stat validator
  #4    L     planned   Bog Witch fight phases
    #5  S     proposed  Phase 1: summon bog wisps
    #6  M     proposed  Phase 2: fog and the lantern
  #7    L     proposed  Bog Witch arena

Next: work approve 2, work why <n> for one card
```

Open each child issue and read its goal, checks and scope. Edit, close or add children now: a
proposed card has no approval to lose.

### 4. Approve

```bash
work approve 2
```

```text
released to fm:ready: #3, #5, #6
  #3 [S] Phase 1: summon bog wisps
      check: dotnet test server --filter Wisps
      may change: server/src/Wisps/**
  ...
  #2: edited, but fm:planned: a planned parent runs nothing itself (work plan)
  #4: edited, but fm:planned: a planned parent runs nothing itself (work plan)
still too big, plan these first: #7
Next: work status --board (released cards wait under READY until a worker takes them)
```

Under each released card are the commands it lets a worker run (its job, its `generate` steps and its
checks) and the paths an agent may change. They are read from the card as a worker reads it, so they
are what runs. If a line is not what you read in the issue, cancel the card with `work cancel <n>`.
`work approve 2 --show` prints the same without releasing anything.

`work approve` releases every proposed `S` or `M` card under the issue you name, at any depth, and
records an [approval](../reference/glossary.md) of each card's exact text. Named on a card without
children, it releases that card. It takes one issue per call. In the apps, say yes in the chat or
run `/work-approve acme/game#2`.

You can approve a card straight after you file it. The list of issues that Workcard keeps can be a
few seconds behind GitHub, so `work approve` and `work tree` read the issue you name directly when the
list does not have it yet. A number that is not an issue ends the command with
`no issue acme/game#999`.

The same lag can hide children filed a moment ago under a parent that is already listed. `work approve`
reads a fresh listing for each command, so nothing on your machine is stale; GitHub itself can answer
a few seconds late. Naming a size `L` or `epic` card that shows no children, `work approve` prints
`no children listed yet for #2; if you filed them a moment ago, run this again`. Run it again after a
few seconds and it releases the children. The only listing a machine reuses is when GitHub's REST budget
is nearly spent (see [Scheduling](../explanation/scheduling.md)): then a listing up to two minutes old is used.

Workers start a released card as soon as its dependencies allow. Here #5 waits for #3, and #6 for #3
and #5.

What the other lines mean:

| Line | Meaning |
|---|---|
| `edited, but fm:planned: a planned parent runs nothing itself` | Printed for each split parent in the tree. Nothing to do. |
| `still too big, plan these first: #7` | An `L` or `epic` card with no children. Go to step 5. |
| `already fm:<state>: only a proposed card is released` | The card was released earlier. Shown only when the call released nothing. |
| `NOT RELEASED, the card does not parse: ...` | The card's YAML or fields are invalid. The line names the fix. The command ends with an error; fix the card and approve again. |
| `a correction past [cards] max_correction_depth is released only by approving it itself` | Approve that card by its own number. |
| `a Follow-ups card is released only by a person approving the card itself` | Set its scope and checks, then approve it by its own number. |
| `WARNING: #n will not start: ...` | The milestone's mandate allows none of the vendors the card can run on. See [Approve a milestone](approve-a-milestone.md). |
| `refused: ...` | People are configured and you may not release these cards. Nothing was released. See [Set up a team of people](set-up-a-team-of-people.md). |

To approve every card of a milestone at once, and the corrections that follow, use a mandate:
[Approve a milestone](approve-a-milestone.md).

### 5. Plan what is still too big

Repeat steps 2 to 4 for each card named in `still too big`:

```bash
work plan 7
work approve 7
```

### 6. Watch the cards

```bash
work status --board
```

Released cards are listed under READY until a worker takes them. `work why <n>` says what one card
waits for: every machine's reason, the card that holds its files, a budget, a limit.

## Approve again after an edit

> **Editing a card voids its approval.** An approval covers the exact title and body of the issue.
> After any edit, by anyone, workers refuse the card until it is approved again.

`work status --board` lists such a card under WAITING FOR YOU:

```text
...
WAITING FOR YOU (1)
  #5  S  Phase 1: summon bog wisps  ready but not approved (edited since approval?): needs work approve
...
```

Approve it by its number, or approve its parent. `work approve` first prints what changed since the
approval and everything the card runs now:

```bash
work approve 5
```

```text
#5 Phase 1: summon bog wisps (fm:ready) was edited since it was approved:
    @@ -6,2 +6,4 @@
     - cmd: dotnet test server --filter Wisps
    +  timeout_s: 900
    +- cmd: dotnet test server --filter Spawns
       timeout_s: 900
  it now runs:
      check: dotnet test server --filter Wisps
      check: dotnet test server --filter Spawns
      may change: server/src/Wisps/**
Approve the text #5 has now? [y/N] y
re-approved after an edit: #5
```

On a terminal it asks, and only `y` or `yes` approves. Where there is no terminal (a script, a
scheduled job) it approves nothing and ends with `NOT approved again: #5 ...` and exit code 1; pass
`--yes` once you have read the change. This holds for every edited card under the issue you name:
approving a parent never approves an edited child unseen. For an approval recorded before the text
was kept in the control repo, the change cannot be shown, and the line says so: read the whole card.

`work approve` records the new text for a card that is ready, blocked, claimed or verified. It does
not change the card's state, so what happens next depends on that state. For a card that is blocked,
running or verified, `work approve` prints a second line with the command to use, for example:

```text
  #5 is verified: its commit was built from the old text. Build the new text on it with a correction (work correct acme/game#5 --note "<what the new text asks for>"), or cancel it (work cancel acme/game#5) and file a new card
```

| State when you approve again | What runs the new text |
|---|---|
| ready | The next claim. Nothing else to do. |
| blocked | `work retry <n>`. |
| claimed (running) | The run in progress keeps the text it started with. Let it finish, or give the run up with `work release <n>`: the card goes back to ready and the next run builds the new text. |
| verified | The verified commit was built from the old text. File a correction with `work correct <n> --note "<what the new text asks for>"`, or cancel the card with `work cancel <n>` and file a new one. `work retry <n>` restarts a verified card only when a commit it was built on has changed. See [Review and accept work](review-and-accept.md). |
| accepted, merged or done | Not approved again. Change the work with a correction. |

To move a card to another machine without touching its text, use
[`work pin`](coordinate-parallel-work.md#run-a-card-on-chosen-machines): a pin keeps the approval.

## Plan from a plain issue

Someone who is not a developer files an issue in plain words, with a screenshot. You want a plan from
it, and you want their issue to stay theirs: no YAML block above their text, no `fm:*` labels.

```bash
work plan --from acme/app#412 --into acme/app-cards
```

```text
acme/app#412 is planned from as acme/app-cards#7 (it is not edited)
```

`work plan --from` files a new epic and plans it like any other card. In Claude Code or Codex,
`/work-breakdown acme/app#412` does the same for an issue that is not a card.

- **The source is never edited.** The epic is a new issue with `source: acme/app#412` on its card.
  `--into` names the repo it and its cards are filed in; without it they go into the source's repo.
- **The author's words are in the epic's notes**: the title, the text and the comments, oldest
  first, each with its author. The planner reads them, and you see them when you approve. It is a
  copy as of that moment.
- **Only some comments are copied**: those of the source's author, and those of owners, members and
  collaborators of the source's repo. The others are counted in one line. On a public repo anyone
  can comment, and that text would otherwise reach the planning prompt. HTML comments in the source
  are shown as text, so nothing in the copy is hidden from you.
- **The work happens in the source's repo.** With `--into` another repo, the epic's `repo` is the
  source's repo, and every child the plan files gets it.
- **A source is planned once.** A second `work plan --from` for the same issue is refused and names
  the epic. `--again` files a new epic from the source as it is now.
- **The author hears twice**, as comments on the source: when the plan is filed (with the tree, and
  that nothing runs until it is approved), and when the work is done or the epic is cancelled.
  `[cards] source_comment = false` in `team.toml` turns that off, and a table sets the words:

```toml
[cards]
source_comment = { planned = "Takk! Planlagt som {epic}: {url}", done = "Ferdig: {epic}" }
```

`work plan --from acme/app#412 --no-plan` files the epic and stops, so you can plan it later with
`work plan`. `work status` and `work why` name the source next to the epic.

## Add your own planning rules

The planner follows built-in rules: leaves are `S` or `M` with a runnable check, scopes are narrow
and disjoint, validators come first, heavy deterministic work is a job. Add the rules of your
repository in a file in the code repo and name it in `team.toml`:

```toml
[planner]
rules_file = ".workcard/planner-rules.md"
```

The file is appended to the built-in rules in `work plan` and `/work-breakdown`. It is read from the
folder the planner runs in, which is `--cwd` or the current folder for `work plan`, and the folder the
app is open in for `/work-breakdown`. Text past 12,000 characters is cut. There is no default file.

## See also

- [Write a card](write-a-card.md)
- [Approve a milestone](approve-a-milestone.md)
- [Coordinate parallel work](coordinate-parallel-work.md)
- [Milestones, recipes and schedules](milestones-recipes-schedules.md)
- [Command reference](../reference/cli.md)

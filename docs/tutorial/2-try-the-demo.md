# Try the demo

After this page you have watched Workcard take a piece of work from a plan to accepted results, and you can name
each step. The demo runs in a throwaway folder with local git repositories and a stand-in agent: no GitHub, no
tokens, nothing to clean up.

## Before you start

`work` is [installed](1-install.md). You do not need `work setup`, a GitHub repository or an agent CLI.

## Run it

```bash
work demo
```

It takes about 15 seconds and prints this (the folder name and the commit ids differ on every run):

```text
Workcard demo in /tmp/foreman-demo-xvhjhbn3
(stand-in agent, local repos: no tokens, nothing sent to GitHub)

1. You describe the work as an epic (in the app: /work-breakdown ...)
2. An agent breaks it into small tasks, each with a check that proves it is done
     #1 [epic] fm:planned Ashen Marsh zone
       #2 [S] fm:proposed Zone validator (spawn points on navmesh)
       #3 [S] fm:proposed Quest: The Drowned Lantern
       #4 [S] fm:proposed Quest: The Bog Witch
3. You review and approve the plan (work approve)
4. Workers pick up what is unblocked: only the validator, the quests wait for it
     #1 [epic] fm:planned Ashen Marsh zone
       #2 [S] fm:verified Zone validator (spawn points on navmesh)
       #3 [S] fm:ready Quest: The Drowned Lantern
       #4 [S] fm:ready Quest: The Bog Witch
5. Its checks passed on an exact commit (verified, draft PR). You accept that exact commit;
   only then are the quests unblocked, and they run in parallel
     work accept demo/ashen-marsh#2 --sha ed17aa50f609  -> accepted, tagged fm/accepted/2
     #1 [epic] fm:planned Ashen Marsh zone
       #2 [S] fm:accepted Zone validator (spawn points on navmesh)
       #3 [S] fm:verified Quest: The Drowned Lantern
       #4 [S] fm:verified Quest: The Bog Witch
6. You accept the quests too; the epic completes itself (merging the PRs stays with you)
     work accept demo/ashen-marsh#3 --sha f5be6703bb60  -> accepted, tagged fm/accepted/3
     work accept demo/ashen-marsh#4 --sha dc2647c0a6dd  -> accepted, tagged fm/accepted/4
     #1 [epic] fm:done Ashen Marsh zone
       #2 [S] fm:accepted Zone validator (spawn points on navmesh)
       #3 [S] fm:accepted Quest: The Drowned Lantern
       #4 [S] fm:accepted Quest: The Bog Witch
7. You lock the marsh scene while you light it; a task that needs it waits, nothing else does
8. A nightly playtest reports its frame time; the budget is a quality gate
     #5 ready: waiting for your lock on Assets/Scenes/Marsh*
     #6 blocked: frame_ms_p95 19.4 against a budget of 16.6 (recorded as a FAIL), kept as a trend for the dashboard

3 pull requests opened, 3/4 runs passed their checks, every run recorded in the control repo (14s).
Repeatable work like quests or creatures needs no planning at all: work recipe list
Look around: work demo --keep, then point work dashboard at it. Next: work setup, then /work-breakdown in the apps.
```

## What happened

Each numbered step is something Workcard does on a real project.

| Step | What you saw | Where to read more |
|---|---|---|
| 1, 2 | Work is described once and split into [cards](../reference/glossary.md#work). The parent is `planned`; each child is small (`S`) and carries a check. | [Plan and approve work](../how-to/plan-and-approve-work.md) |
| 3 | Nothing runs until a person approves the plan. Approved cards become `ready`. | [Security model](../explanation/security.md) |
| 4 | A worker runs the one card with no unmet dependency. The two quests wait for the validator. | [How a worker chooses a card](../explanation/scheduling.md) |
| 5 | The worker committed the result and re-ran the check itself: the card is `verified` on one exact commit. A person accepts that commit, and only then do the quests start. They run at the same time because their scopes do not overlap. | [What verified means](../explanation/verification.md) |
| 6 | When every child is accepted, the parent becomes `done` by itself. Merging the pull requests is left to you. | [Review and accept work](../how-to/review-and-accept.md) |
| 7 | A person holds a file with a lock. The card that needs it waits; nothing else does. | [Coordinate parallel work](../how-to/coordinate-parallel-work.md) |
| 8 | A job card reports a measured number. It misses the card's limit, so the card is `blocked`. | [Unity projects](../how-to/unity-projects.md#8-fail-a-card-on-numbers) |

Two details in the output are simplified. The demo prints the tag as `fm/accepted/2`; on a real project the tag
is `fm/accepted/<owner>/<repo>/<n>`. And the demo approves and accepts for you; on a real project those are
commands you type.

## A second demo: a whole milestone

```bash
work demo milestone
```

This one takes about 40 seconds. Two workers build two screens from one milestone approval. An integrator card
merges their exact commits, fails a real check, is retried and passes. A packaging job builds that commit and
Workcard records it as a build to try. Then one screen is revised, the build goes stale and is rebuilt. Read
[Approve a milestone](../how-to/approve-a-milestone.md) for what each of those steps means.

## Keep the sandbox

```bash
work demo --keep
```

With `--keep` the folder named on the first line is left in place. It holds `control.git` (the control repo),
`game.git` (the code repo), `issues/` (the cards, as files) and one folder per worker with its clone and
worktrees. Looking through `control.git` is a quick way to see what Workcard records: see
[files and layout](../reference/files.md).

## Next

[Your first card](3-first-card.md): the same flow on your own repository.

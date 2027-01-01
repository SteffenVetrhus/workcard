# Workcard documentation

Find the page for what you want to do. New to Workcard? Start with the tutorial; it takes you from an empty
machine to a first accepted card.

## Tutorial

Follow these three pages in order.

1. [Install](tutorial/1-install.md): get `work` on one machine
2. [Try the demo](tutorial/2-try-the-demo.md): watch the whole flow in a local sandbox
3. [Your first card](tutorial/3-first-card.md): set up a repository, run one card, accept it

## How-to guides

Each guide does one job and assumes you have finished the tutorial.

**Cards and reviews**

- [Write a card](how-to/write-a-card.md)
- [Plan and approve work](how-to/plan-and-approve-work.md)
- [Review and accept work](how-to/review-and-accept.md)
- [Answer a question from an agent](how-to/answer-a-question.md)
- [Approve a milestone](how-to/approve-a-milestone.md)
- [Coordinate parallel work](how-to/coordinate-parallel-work.md): groups, locks, pins, standing rules, shared budgets
- [Milestones, recipes and schedules](how-to/milestones-recipes-schedules.md)

**People and agents**

- [Work alone with a reviewing agent](how-to/work-alone.md): one review per result, and a trial before an agent accepts
- [Set up a studio](how-to/set-up-a-studio.md): teams with agent leads and an automatic director
- [Set up a team of people](how-to/set-up-a-team-of-people.md): several people who accept work by hand
- [Use Workcard from Claude Code and Codex](how-to/use-from-claude-code-and-codex.md)

**Machines and vendors**

- [Add a machine](how-to/add-a-machine.md)
- [Update Workcard](how-to/update-workcard.md)
- [Pay with API credits](how-to/pay-with-api-credits.md)
- [Run on cloud sessions](how-to/run-on-cloud-sessions.md)
- [Add an agent CLI](how-to/add-an-agent-cli.md)
- [Tune the control repo](how-to/tune-the-control-repo.md)

**Landing work**

- [Enable the merge queue](how-to/enable-the-merge-queue.md)
- [Run fewer tests per card](how-to/run-fewer-tests-per-card.md)

**Seeing what is going on**

- [Troubleshoot](how-to/troubleshoot.md): why a card is not running, why a machine is silent
- [Use the dashboard](how-to/use-the-dashboard.md)
- [Get Discord notifications](how-to/get-discord-notifications.md)

**Game projects**

- [Unity projects](how-to/unity-projects.md)
- [Measure art in reviews](how-to/measure-art.md)

## Reference

Look up an exact name, type or default.

- [Commands](reference/cli.md): every command and flag
- [Card fields](reference/card.md): every field of a card
- [Configuration](reference/configuration.md): every key of `team.toml` and `worker.toml`
- [States](reference/states.md): card states, check outcomes, block causes, notice events
- [Files and layout](reference/files.md): the control repo, the Workcard home, branches and tags
- [Environment variables](reference/environment-variables.md)
- [Recipes and runners](reference/recipes-and-runners.md)
- [MCP tools](reference/mcp-tools.md)
- [Glossary](reference/glossary.md)

## Explanation

Understand how Workcard works and why.

- [How Workcard works](explanation/how-workcard-works.md): the parts and the life of a card
- [Why cards are quantified](explanation/why-quantify.md)
- [What verified means](explanation/verification.md)
- [Reviews and corrections](explanation/reviews-and-corrections.md)
- [How a worker chooses a card](explanation/scheduling.md)
- [The control repo](explanation/control-repo.md)
- [Security model](explanation/security.md)
- [How money is shown](explanation/money.md)
- [Architecture](explanation/architecture.md): the code's layers and the worker package, for contributors

## Day to day

The commands you will use most. `<n>` is a card number; with several code repos configured, write
`owner/repo#n`.

| You want to | Command |
|---|---|
| See each machine: what it runs and why a free slot is idle | `work status` |
| See the cards, grouped by who acts next | `work status --board` |
| Find out why one card is not running | `work why <n>` |
| Release a plan | `work approve <n>` |
| Accept a verified commit | `work accept <n> --sha <sha>` |
| Send a blocked card back to ready | `work retry <n>` |
| Drop a card | `work cancel <n>` |
| Record that an outside pull request landed a card's work | `work land <n> --pr <number>` |
| Stop this machine taking new work, and start again | `work pause`, `work resume` |
| Stop another machine, or every machine | `work pause --host <name>`, `work pause --all` |
| Check this machine | `work doctor` |
| See everything in a browser | `work dashboard` |
| Change a shared setting | `work team edit` |
| Hold every unfinished card to a new rule | `work rule add "<rule>"` |
| React to cards changing state | `work events --follow --state verified` |

## More

- [Release notes](releases/README.md)
- [Contributing](../CONTRIBUTING.md)

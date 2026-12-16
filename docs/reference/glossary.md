# Glossary

Each Workcard term is defined once here, and the rest of the documentation uses that word and no other.
Where older text, a command name or a setting uses a different word for the same thing, the entry says so.

## Work

- **Card.** One unit of work: a GitHub issue whose body holds a YAML block with a goal, checks, a scope and a budget.
  Command names and older text also say "task" (`work task new` files a card). See the
  [card reference](card.md).
- **Check.** A command that must pass before a card counts as verified. The YAML key is `acceptance`.
- **Scope.** The files a card may change (`scope.paths`) and must not change (`scope.forbid`).
- **Budget.** The limits a card sets for its own run: minutes, tool calls, tokens and files changed.
- **Size.** `S`, `M`, `L` or `epic`. Only S and M cards run. L and epic cards are split into smaller cards first.
- **Job.** A card with `type: job`. A runner (`shell`, `blender` or `unity`) executes it; no agent is involved.
- **Recipe.** A template that files a whole tree of cards for repeatable work, such as a quest or a nightly build.
- **Correction.** A card that fixes the verified or accepted work of another card. It names that card with `fixes` or
  `corrects`.
- **Job.** Two meanings. A card of `type: job` is a build, render or playtest. In `[flow]` settings, a job is
  a root card plus all its corrections and merge fixes. It is open from its first claim until its root merges or is cancelled.
- **Merge fix.** A correction the merge queue files when accepted work does not merge or fails its checks after merging.
  The setting is `[merge] fix_tasks`.
- **Milestone.** A named set of cards with an optional due date and freeze date.
- **Lane.** A milestone name that groups ongoing work and never finishes, such as "Upkeep".

## State

- **State.** Where a card is in its life: proposed, planned, ready, claimed, verified, accepted, merged, done, blocked,
  cancelled or superseded. See [states](states.md).
- **Approval.** Permission for a card to run. Approving a card stores a hash of its title and body in the control repo. If
  the text changes afterwards, the card needs approval again. Approval comes before the work; acceptance comes
  after it.
- **Mandate.** One approval for every card of a milestone, with limits on attempts, spend and vendors.
- **Verified.** The worker committed the result and ran every check itself, and they passed on that exact commit.
- **Acceptance.** A person or a lead accepting one exact verified commit. `work accept` records it.
- **Blocked.** A run ended without a verified commit. The card waits for a retry, a correction to the card, or a decision.
- **Tooling block.** A block caused by the machine or the agent CLI and not by the change: a refused command, a crash, an agent
  that exited without changing anything.
- **Pre-flight.** Running a card's checks on the untouched base before the agent starts, to catch a check that already fails.
- **Baseline.** The failing tests recorded from a run on the base branch, so that later runs fail only on new failures.
- **Flaky.** A check that failed once and passed when the same command was run again. It counts as passed and is recorded.
- **Evidence.** The record of one verification: the tested commit, each check's result, tool versions and artifact hashes.

## Running work

- **work.** The short form of the `workcard` command. Both run the same program; these pages write `work`. The
  tool was called Foreman, and its command was `fm`: `fm` is still installed so older machines can update, says the
  new name when a person types it, and will be removed in a later release. Some identifiers on repositories and
  machines keep the first name (see [files](files.md)).

- **Machine.** A computer that runs Workcard. Settings call it a `host`.
- **Worker.** The `work` process on a machine that claims cards and runs them. There is one worker per Workcard home.
- **Workcard home.** The folder that holds a machine's settings, worktrees and caches: `~/.workcard`, or the folder named in
  `WORKCARD_HOME`.
- **Control repo.** The private git repository that holds the authoritative state of every card: claims, worker records,
  approvals, run records, spend and the team settings (`team.toml`). GitHub labels, comments and pull requests
  are written from it, never read back as the truth.
- **Queue.** Where the cards live. Normally GitHub Issues; a folder of JSON files for offline use.
- **Vendor.** A configured agent backend that a worker can start, named in `vendors`: for example `claude`, `codex` or
  `claude-api`.
- **Adapter.** The settings table behind a vendor, `[adapters.<name>]`, and its kind: `claude`, `codex`, `generic`, `cloud`
  or `managed`.
- **Agent.** The AI process that works on one card during one run.
- **Brief.** The instructions Workcard gives the agent for one run: the card, the team's skills, matching repository rules,
  standing rules and the last failure.
- **Claim.** A worker's hold on a card while it runs it, also called a lease. The worker's heartbeat renews it; an expired
  claim returns the card to the queue.
- **Generation.** One attempt at a card. Every claim starts a new generation with its own branch and worktree.
- **Run.** The execution of one generation: the agent's session, the commit and the checks.
- **Heartbeat.** The commit a worker makes to its record in the control repo to show it is alive and to renew its claims.
- **Slot.** Room for one piece of work on a machine. Slots come in kinds: `agent`, `job`, `cpu_heavy`, `gpu`, `cloud`,
  `unity` and `review`.
- **Pool.** A set of agent slots reserved for one vendor, named with `[adapters.<name>] slot`.
- **Capability.** Something a machine has that a card may need, such as `unity-6000`, `blender` or `gpu`. The setting and the
  card field are both called `caps`.
- **Spending cap.** A limit on a vendor's use across all machines: `daily_tokens` or `monthly_usd`.
- **Backstop.** The point at which Workcard stops a run that has gone far over its time budget.
- **Suspect host.** A machine whose checks fail on code that passes on another machine. It is offered no cards that need the
  failing capability until it passes again.

## Keeping parallel work apart

- **Group.** A named set of cards of which only one may be active at a time, across all machines (`groups` on a card).
- **Exclusive path.** A file or glob a card reserves from claim until it is merged (`exclusive` on a card).
- **Lock.** A hold a person places on a file or glob with `work lock`, so that no card touches it.
- **Pin.** A restriction of one card to named machines, set with `work pin` without editing the card.
- **Shared budget.** A team-wide quantity that cards reserve from, such as a triangle count (`[budgets.<name>]`).
- **Standing rule.** A rule that every unfinished card's runs and reviews are held to, added with `work rule add` or `[[standing]]`.

## Review and sign-off

- **Review.** A judgement of one exact verified commit by a named role, ending in a verdict.
- **Role.** The name a review is recorded under, such as `independent`, `visual` or `lead`.
- **Verdict.** The result of a review: `pass`, `defect`, or `pass-with-followup` (a person's override that passes a commit
  with a finding left open).
- **Round.** All the reviews required for one verified commit. One correction is filed per round.
- **Follow-up note.** A finding on a passing review that does not stop the card. Workcard collects these on a Follow-ups card.
- **Studio.** A way of running Workcard with teams, each with its own area of the code and its own lead (`[studio]` and
  `[teams.<id>]` in `team.toml`).
- **Team.** A named area of the code with a mission, paths, skills and a lead.
- **Lead.** The vendor that acts for a team: it reviews the team's verified cards, accepts them within the team's risk
  level, diagnoses blocked cards and plans the team's part of a milestone.
- **Director.** The person, or people, named in `[studio] director`, who sign off what no lead may. Older text says "you" or
  "the owner". `work director owner` and the `owner` notice both mean "hand this to the director".
- **Automatic director.** An agent session that decides cards on the director's desk when `[studio] director_agent` is set. It cannot
  accept, merge or cancel.
- **Coordinator.** A person named in `[studio] coordinators` who may release, retry and cancel any card and accept none.
- **Team owner.** A person named in `[teams.<id>] owners` who may accept and release that team's cards.
- **Desk.** The list of cards that wait for the director, shown by `work studio` and the dashboard.
- **Risk.** The level (`low`, `medium` or `high`) Workcard gives a verified change from its diff and its checks. It
  decides whether a lead may accept it.
- **Triage.** A lead's diagnosis of a blocked card, ending in retry, split, escalate or amend.

## Delivery

- **Merge queue.** The part of a worker that merges accepted work into the base branch, one card at a time, after re-running
  its checks on the merged result.
- **Integrator.** A card that merges the verified commits of other cards into one result (`integrates`).
- **Candidate.** A milestone's current build: its integrator plus the corrections built on it.
- **Handoff.** The record Workcard writes when a candidate is ready for a person to try: the commit, the artifact, how to
  launch it and what to click through. `work handoff` prints it.

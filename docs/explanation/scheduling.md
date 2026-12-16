# How a worker chooses a card

After this page you can predict which machine and which vendor will take a ready card, and read the
reason Workcard gives when a card with a free slot in front of it does not start.

There is no central scheduler. Every [worker](../reference/glossary.md) looks at the board on its own,
every `poll_seconds` (default 30), and tries to start what it can. The control repo settles who wins
when two workers want the same card ([How the control repo works](control-repo.md)).

## One pass

On each pass a worker reads the control repo and the list of issues, sorts the ready cards and tries
them one by one. The order is:

1. priority, `P0` first (a card without `priority` counts as `P2`);
2. the number of cards that wait on it, most first;
3. the issue number, oldest first.

With `[flow] max_open_jobs` the order is different: see [Finish before starting](#finish-before-starting).

A paused machine, a paused team, and a machine that is draining for or installing an update start
nothing on that pass.

For each ready card the worker asks the questions below, in this order. The first "no" is the reason
the card waits, and the worker publishes it.

```mermaid
flowchart TD
    A["Ready card, highest priority first"] --> B{"Valid card, size S or M, approved text?"}
    B -->|no| W["Waits. work why shows the reason"]
    B -->|yes| C{"Milestone, mandate and red-main rules allow a run?"}
    C -->|no| W
    C -->|yes| D{"This machine: host pin, capabilities, not suspect?"}
    D -->|no| W
    D -->|yes| E{"A vendor that fits, with headroom, a free slot and room under its caps?"}
    E -->|no| W
    E -->|yes| F{"Dependencies accepted, merged or verified as the card asks?"}
    F -->|no| W
    F -->|yes| G{"Claim: no lock, held group, exclusive path or overlapping scope?"}
    G -->|refused| W
    G -->|claimed| H["A new generation starts"]
```

The last question is asked inside one control-repo transaction, on the latest state, so the answer
holds across all machines. Everything before it is this machine's own view.

`work why <n>` prints each machine's answer for one card (`owner/repo#n` when several repos are
configured). This is a card that waits for a person's lock:

```text
#5  Marsh fog volumes
  next move: nobody yet: no worker has taken it: demo-laptop: Waiting: locked by you@demo: Assets/Scenes/Marsh*. (as of just now)
  - demo-laptop: Waiting: locked by you@demo: Assets/Scenes/Marsh*.
  label fm:ready, control state not started
```

## Is the card allowed to run at all

- **Valid, small and approved.** A card that does not parse is moved to blocked. Size `L` and `epic`
  cards wait to be split. A card whose text is not the approved text waits for `work approve`
  ([Security model](security.md)).
- **Frozen milestone.** From a milestone's freeze date on, only `P0` cards and cards with
  `hotfix: true` start.
- **Mandate.** A card under a milestone mandate stops when the mandate's limits on attempts or spend
  are reached, and only the vendors the mandate allows are offered it.
- **Red main.** With `[merge] on_red = "fix_first"`, while the base branch is red only the card that
  fixes it, its corrections and `hotfix: true` cards start in that code repo.
- **Repeated block.** A card that blocked several times in a row for the same cause on the same text is
  not started again until its text changes or a person retries it.

## Finish before starting

Without limits every correction and merge fix is a new card beside new work. The base branch moves while the
fix waits, so the fix conflicts and needs another fix. `[flow] max_open_jobs` in `team.toml` (default `0`, no
limit) makes the team finish first.

A job is a root card plus all its corrections and merge fixes. It is open from its first claim until its root
merges or is cancelled. A blocked card that waits for a person keeps its job open. A card split back into a
plan does not count, and neither do cards of `type: job`.

- **At the limit** no worker starts a new job. Cards of open jobs, `P0` and `hotfix: true` cards, and cards an
  open job waits for (also through other cards, or as children of a plan it waits for) still run. The count is
  checked inside the claim transaction, so machines that claim at once cannot pass it together. Those
  exceptions can take the count above the limit.
- **Order.** Cards of open jobs come first, the job closest to merging ahead of the others (accepted, verified,
  running, the rest). Then `P0` and hotfix cards, then cards an open job waits for, then new jobs. Inside each
  step the usual order holds, and it covers all repos.
- **Same files.** While a card of an open job could start, a new job that overlaps its scope, exclusive paths
  or groups waits for it. Running work is never stopped. A card that cannot start (not approved, waiting for
  another card, stopped) holds nobody back.

`work status` shows `jobs N/limit`. The idle reason and `work why` say
`work-in-progress limit: finish #x first`, where `#x` is the job closest to merging.

With `one_pr_per_job = true` a job shows one pull request: that of its last correction or merge fix. The older
ones are closed with a link to it. Each card keeps its own branch, because reviews, acceptances and the merge
queue are tied to exact commits on it, and a cancelled correction must leave no commits on its root's branch.
If that correction is cancelled, the earlier pull request is reopened.

## Is this the right machine

- **Host.** `requires.host` on a card names the machines that may take it (names or globs, compared
  without case). `work pin <n> --host WIN-2` does the same without editing the card: the pin is stored in
  the card's record in the control repo, replaces the card's own `requires.host` while it is set, shows
  in `work why`, and is removed with `work pin <n> --clear`. Editing `requires.host` on an approved card
  changes its text and needs `work approve` again; a pin does not. A running card takes a pin from its
  next claim. With people configured, whoever may approve or retry the card may pin it.
- **Capabilities.** Every name in `requires.caps` must be met by a
  [capability](../reference/glossary.md) of the machine. A requirement matches a capability exactly, or
  as a prefix that ends at `-` or `.`: `blender` is met by `blender-4.2`, `unity-6000` by
  `unity-6000.0.23f1`, and `blender-4.2` needs a 4.2 version. `windows`, `linux` and `macos` mean the
  machine's operating system. When several versions are installed, the run uses the one the card asked
  for.
- **Capabilities come and go.** The worker detects its capabilities again every 5 minutes. `docker`
  counts only while `docker info` answers, so a crashed daemon stops Docker cards from being claimed
  here and failed.
- **A check with no command for this system.** A card whose check has commands per operating system,
  and none for this one, is left to other machines.
- **Suspect machine.** A machine whose checks fail on code that passes elsewhere is offered no card
  that needs the failing capability until it passes again or a person clears it with
  `work doctor --clear-suspect <host>:<capability>`.

## Which vendor

A [vendor](../reference/glossary.md) fits a card when the card's `requires.agent` is `any` (the
default), names that vendor, or names its family (`claude-api` belongs to `claude`). A card with
`requires.agent: human` is never taken by a worker. It waits for a person, who ends it with `work mark-done <key>` or the dashboard's
"For you to do yourself" button (Mark done, or Accept for a play-check). It then counts as done for the cards that depend on it.

A card that names one agent is not offered to another, even when `prefer` lists the other first. To
let such cards use spare capacity elsewhere, `team.toml` can name substitutes:

```toml
[routing]
keep_caps = ["unity", "blender"]   # cards that need one of these stay on the agent they name

[routing.substitute]
claude = ["codex"]                 # cards that ask for claude may also run on codex
```

A substitute only adds candidates. A card opts out with `requires.agent_strict: true`. When an idle
vendor is kept off a card by the card's agent, the reason says so, for example
`codex idle on WIN-1: card needs agent claude (no [routing] substitute)`.

From the vendors that fit, the worker removes, in this order:

1. vendors that are over the vendor's own usage limit. If every fitting vendor is, the card waits: it
   is not rerouted;
2. vendors the card excludes with `requires.exclude_vendors` (a vendor name, or `cloud` for every
   cloud session);
3. cloud vendors, when the card is pinned to a host and does not name that vendor, when the cloud
   sandbox lacks what the card's `requires.caps` and its checks need (`[adapters.<name>] caps`;
   default `git`, `python`, `node`, `os-linux`), or when this machine, which verifies the result,
   lacks what the checks and generate steps need;
4. vendors this machine has no headroom for (see below);
5. vendors whose slot pool is full.

Then it picks one:

- With `prefer` set in `team.toml`, the first vendor in that order that is under its
  [spending caps](../reference/glossary.md) (`[daily_tokens]`, `[monthly_usd]`). If the first one is
  over a cap and `fallback_to_subscription = false`, the card waits and no other vendor is tried.
- Without `prefer`, the vendor that has used the smallest share of its daily token cap.

A vendor that has a cap but cannot report that kind of usage is not used at all. A generic CLI with
`output = "stream-json"` counts as reporting dollars once one of its runs has reported some
([What counts against a spending cap](money.md#what-counts-against-a-spending-cap)).

## Slots and pools

A [slot](../reference/glossary.md) is room for one piece of work on one machine. `[slots]` in
`worker.toml` sets how many of each kind a machine has
([where to change them](../how-to/add-a-machine.md#change-slots-and-capabilities)).

| Slot | Default | Taken by |
|---|---|---|
| `agent` | 2 | An agent run on this machine, and a review. |
| `cloud` | 4 | A cloud session. It runs elsewhere, so it does not use an `agent` slot. |
| `job` | 2 | A shell job, unless its `job.args.slot` names another kind. |
| `cpu_heavy` | 1 | A Unity job. A Blender job that does not require `gpu`. |
| `gpu` | 1 | A Blender job whose card requires `gpu`. |
| `unity` | 1 | A check that starts the Unity editor. The worker's runs, its merge queue and a manual `work unity test` all wait for the same slots. |
| `review` | not set | With `review = N`, a review moves to a review slot when one is free and gives its `agent` slot back. |

A vendor can have a [pool](../reference/glossary.md) of its own, so that its runs never wait behind
other vendors for the `agent` slots:

```toml
# team.toml or worker.toml
[adapters.claude-api]
slot = "api"

# worker.toml on each machine that should run it
[slots]
api = 2
```

A machine that sets no size for the pool runs no card of that vendor, and `work doctor` warns. A pool
name starts with a lower-case letter, has at most 32 characters, and cannot be `job`, `cpu_heavy`,
`gpu`, `unity` or `review`.

## Headroom

Three floors decide whether a machine starts more work. They are top-level keys in `worker.toml` (or
in `team.toml` for every machine) and are read when the worker starts.

| Key | Default | Below or above it |
|---|---|---|
| `max_cpu_percent` | 90 | No local agent run, job or merge-queue check starts. |
| `min_free_ram_gb` | 2 | Nothing starts, cloud sessions included. |
| `min_free_disk_gb` | 5 | Nothing starts, cloud sessions included: every run needs a worktree here. Measured on the drive that holds the Workcard home. |

A cloud session ignores the CPU ceiling, because it runs elsewhere. So under CPU load a card that may
use either kind of vendor goes to the cloud one, exactly as when the `agent` slots are full; spending
caps still apply. Reconciling labels, publishing results and sending notices go on whatever the load.
`work status` shows `idle: too busy to start local work` for a machine that is over the CPU ceiling with
nothing of its own running.

## Dependencies

- `depends_on`, `base_from` and `corrects` wait until the named card is accepted or merged. A job, or a
  parent that was split, counts when it is done.
- `after`, `build_on`, `fixes` and `integrates` wait only for a verified commit of the named card.
- A cancelled card never satisfies a dependency. A superseded card counts through its correction.
- With the merge queue on, a card whose dependency is accepted but not yet merged starts from the base
  branch plus that accepted commit. It waits for the merge only when `[merge] start_on_accepted = false`,
  when the dependency's own merge failed, or when an earlier run found that the dependency does not
  merge cleanly ([Enable the merge queue](../how-to/enable-the-merge-queue.md)).

## Keeping parallel runs apart

Cards run at the same time when they cannot touch the same files. The claim refuses a card when:

- **Scope.** Its `scope.paths` may overlap the scope of an agent run in the same code repo. The test
  is cautious: two patterns overlap when one's fixed leading folders are a prefix of the other's,
  compared by whole path segments, so `src/**` and `src2/**` do not. Two patterns that fix different
  file extensions (`Art/**/*.png` and `Art/**/*.md`) do not overlap, and neither do two that fix
  different name starts in the same folder (`docs/handoff/741-*` and `docs/handoff/rock-3-*`). Paths
  listed in `[defaults] derived` (generated files) do not reserve anything, and neither do `[merge] test_scope` paths
  (unless the card's own scope names them). A job reserves only its `exclusive` paths.
- **Not parallel-safe.** A card with `parallel_safe: false` runs alone among the agent runs of its
  repo.
- **Group.** Another card holds one of its `groups`. Groups count across all machines and repos; a
  group marked `shared = true` under `[groups.<name>]` is not exclusive.
- **Exclusive path.** Another card holds an `exclusive` path that this card would write.
- **Lock.** A person holds a lock on a path it would write (`work lock`).
- **Shared budget.** The amount it reserves does not fit next to what other cards hold.

A card holds its exclusive paths and groups from the claim until it is merged, done, cancelled or
superseded, with two exceptions: a blocked card holds nothing, and a verified or accepted card that
waits for a person keeps only its exclusive paths. A correction or a merge fix never waits on the card
it fixes. [Coordinate parallel work](../how-to/coordinate-parallel-work.md) shows how to use these.

## Worktrees and disk

Every generation gets its own worktree under `worktrees` in the Workcard home. The worker removes them
at most every 2 minutes, and at once when the disk is under its floor:

- The worktrees of a merged, done, cancelled or superseded card go. With `[defaults] gc_days` in
  `team.toml` (default 0) they go only once they are that many days old.
- Of an open card, the running generation and the verified one stay.
- Of an open card's failed runs, `keep_failed_worktrees` decides: `"latest"` (the default) keeps the
  latest one, `"all"` or `true` keeps every one, `"none"` or `false` keeps none.
- At most `max_failed_worktrees` (default 10) failed worktrees stay on the machine. The oldest go
  first.

`work doctor` warns when free space is under twice `min_free_disk_gb`, and the dashboard shows a machine
that is under it.

`work gc` runs the same pass on demand, ignoring `gc_days`; `work gc --dry-run` lists what it would remove and how much
space that is. A folder with no `.foreman/card.json` (a run that died while setting up) goes once it has been idle for an hour.

## The list of issues

Reading the board must not use up GitHub's rate limit, because one account serves every machine.
Workers, `work status` and the dashboard list issues through a cache in `cache` in the Workcard home,
shared by every process on the machine. A listing first asks GitHub whether the most recently updated
issue changed; an unchanged answer costs nothing. Otherwise it fetches only the issues updated since
the last listing, and it rebuilds the whole list every 6 hours.

`work status` reuses a listing this machine's worker made in the last 90 seconds without asking GitHub.
The dashboard does the same for a listing no older than its refresh interval (30 seconds by default).
When less than a tenth of a GitHub budget is left, a machine reads the board at most every 120 seconds
and says so once. So an edit on GitHub reaches a worker on its next pass, and in a lean hour up to two
minutes later.

## What stopping a run does

A run is stopped by `work release`, by `work cancel`, when its claim is taken over, when the worker
abandons its work, and at the [backstop](../reference/glossary.md). Stopping kills the run's whole
process tree in whatever stage it is: the agent, a job, a generate step or a check.

- On Windows each command runs in a job object. A descendant is found even after the process between
  it and the worker has exited (a shell, `Start-Process`, a launcher), and the job also ends with the
  worker.
- On Linux and macOS each command runs in its own process group, which is killed as a whole.
- A command that finishes by itself leaves what it started alone, such as a build server or a
  licensing client. Only a stop or a timeout kills.
- Every process a run starts carries the run's mark in its environment (`WORKCARD_RUN_MARK`). When a
  run crashes or is stopped, whatever its finished commands left running, a Unity editor for example,
  is killed too. A worker that starts kills what earlier runs of its Workcard home left behind.

## See also

- [How the control repo works](control-repo.md): claims, leases and generations.
- [Coordinate parallel work](../how-to/coordinate-parallel-work.md): groups, exclusive paths and locks in practice.
- [Add a machine](../how-to/add-a-machine.md): slots, capabilities, pausing.
- [Card reference](../reference/card.md): `requires`, `scope`, `groups`, `exclusive`.
- [Troubleshoot](../how-to/troubleshoot.md)

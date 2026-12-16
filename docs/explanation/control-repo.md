# How the control repo works

After this page you know how several machines agree on who runs which card with nothing but a private
git repository between them, why a worker that fell behind cannot disturb newer work, and why Workcard
kept git for this job after measuring what it costs.

To change the settings named here, see [Tune the control repo](../how-to/tune-the-control-repo.md).

## What it holds

The [control repo](../reference/glossary.md) is the team's shared memory. Every machine has a clone in
`control` in its Workcard home. The explanation below needs these parts of it:

| Path | Holds |
|---|---|
| `team.toml` | The team's settings. |
| `tasks/<owner>__<repo>/<n>.json` | One record per card: its state, generation, verified and accepted commits, and its history. |
| `claims/<owner>__<repo>/<n>.json` | The claim on a card that is running: which worker, which run, until when. |
| `workers/<host>.json` | One record per worker: what it runs, why it is idle, its version, its last heartbeat. |
| `approved/<owner>__<repo>/<n>.json` | The card text that was approved, and its hash. |
| `runs/<owner>__<repo>/<n>/<run id>/` | What each run left: evidence, ledger, checkpoint, result. |
| `leases/` | Short holds that are not on a card, such as the merge queue's hold on a repository. |

The full layout is in [Files](../reference/files.md). GitHub labels, comments and pull requests are
written from these records and are never read back as the truth.

## Every write is a transaction

A worker never edits the shared state in place. Each change runs the same five steps:

```mermaid
flowchart TD
    A[fetch] --> B[reset the clone to origin]
    B --> C[change the files]
    C --> D[commit]
    D --> E{push}
    E -->|accepted| F[done]
    E -->|rejected, someone pushed first| A
```

The push is the whole trick. Git accepts a push only when it adds to what the remote already has. If
another machine pushed in the meantime, the push is rejected, and the worker starts again from the new
state. A rejected push is a compare-and-swap: the change is applied only if nothing changed underneath
it. This needs no server of Workcard's own and no clock that the machines share.

Three details make it safe:

- **The decision is made again on every try.** The "change the files" step is a function that reads the
  fresh state and may answer "no". A claim that was possible a second ago is refused on the retry when
  another machine got there first.
- **A try that fails leaves nothing behind.** The next transaction resets the clone to origin first.
- **It gives up loudly.** A transaction is tried up to 12 times with a short random wait between tries,
  then fails with `control repo push kept failing`.

Commits made by a transaction are titled `[<host>] <what>`, for example `[WIN-1] claim acme/game#42`.
On one machine, the worker, its threads and any `work` command you type share one clone; a lock file
(`control.lock` in the Workcard home) lets one of them write at a time, and the renewal of claims goes
first.

## Claims and leases

Starting a card is one transaction. It writes the claim file and moves the card's record to `claimed`,
and it refuses when, on the latest state:

- another live run holds the card;
- the card's record is not ready;
- a person's lock, another card's exclusive paths, or the scope of a run in the same code repo overlaps
  what this card may write;
- one of the card's groups is held by another card;
- a shared budget has no room for what the card reserves.

Two machines that try to claim the same card both commit locally. One push wins. The other is
rejected, fetches, sees the winner's claim and refuses with "already claimed". That is why two machines
never run the same card.

A claim is a lease: it carries `expires_at`, set to now plus `lease_ttl_seconds` (default 600, a
top-level key in `team.toml` or `worker.toml`). The worker's heartbeat extends it. If the worker goes
silent (sleep, a lost network, a crash), nothing extends the lease:

- A claim counts as expired 120 seconds after `expires_at`. The margin covers clocks that drift.
- The next worker that sees an expired claim replaces it, in one transaction, with a marker that lasts
  two minutes. Exactly one worker wins that transaction, so exactly one relabels the issue and comments
  that the card was requeued. The card goes back to ready and the next run resumes from the last
  checkpoint.
- A worker that could not push a heartbeat for a whole `lease_ttl_seconds` assumes its claims are lost
  and stops its own runs. A failed heartbeat is retried every 15 seconds before that.
- A worker that starts finds the claims an earlier process on the same Workcard home left behind and
  requeues them at once, without waiting for them to expire.

## Generations: why a stale worker cannot interfere

Every claim starts a new [generation](../reference/glossary.md) of the card: generation 1, then 2 after
a retry, and so on. Each generation has its own branch, `fm/<owner>/<repo>/<n>/g<generation>`, and its
own worktree, `worktrees/<owner>__<repo>/<n>-g<generation>` in the Workcard home. A worker never reuses
or deletes another generation's branch or worktree.

Handing in a result is a transaction too, and only the current generation can win it. The result
counts only when the run still holds the claim, for that generation, and the lease has not expired.

Take a machine that goes to sleep in the middle of a run. Its lease expires, another machine claims the
card as generation 2 and finishes it. When the first machine wakes up:

1. Its heartbeat finds that the claim is no longer its own, and the worker stops the run and every
   process it started.
2. If the run had already finished and tries to hand in its result, the transaction sees generation 2
   in the record. The result is stored under `runs/` with a `stale.json` beside it, and nothing else
   changes.
3. Before any write to GitHub, a worker checks again that it still holds the claim. A run that lost its
   claim changes no labels, comments or pull requests.

The late result is kept for reading and can do no harm.

## Heartbeats

A heartbeat is one transaction that does three things: it extends the leases of the worker's runs,
copies each run's ledger and checkpoint into `runs/`, and rewrites the worker's record.

How often a worker commits one depends on what it is doing:

| The worker | Commits a heartbeat |
|---|---|
| Holds a claim, runs a review or a triage, or runs a merge pass | Every `heartbeat_seconds` (default 60). Never slower: this is what renews the lease. |
| Is idle and its record says what it said last time | After a gap that doubles each time: 60, 120, 240 seconds and so on, up to `idle_heartbeat_max_seconds` (default 3600). |
| Has a changed record | Once the last heartbeat is `heartbeat_change_seconds` old (default 60), with the latest state. A burst of claims, reviews and finished runs is one commit, not one each. |
| Changed something other machines act on | At once: a pause, an update state, a new version or install commit. Also the first heartbeat, the last one before it stops, and the retry after a failed push. |

Two rules keep the idle case quiet. The numbers that move on their own (CPU, free memory, the minutes
in a reason text) are left out when the worker compares its record with the last one, so an idle
machine under changing load still counts as unchanged. And an idle worker still reads the control repo
every `poll_seconds`; only its own commits back off.

No scheduling decision reads another machine's worker record to learn what it runs. Claims are settled
by the claim files and the merge queue by its lease. The record is for people, for the forecast and for
taking turns at updates.

### How silence is judged

Each record carries `heartbeat_interval_s`: the gap the worker announced when it wrote the record. A
reader calls a worker silent when the record is older than that interval plus a grace period of twice
`heartbeat_seconds`, at least two minutes. So an idle worker that reports once an hour is up, and
a worker that reported a minute's interval and has been quiet for five is not. A record that announces
no interval is silent after three heartbeats.

`work status`, `work why`, the dashboard, the forecast and the update turn-taking all use this one rule. A
worker that stops announces the short interval in its last record, so a machine that was shut down does
not look up for an hour.

Silence is only a display. It requeues nothing: cards come back through their leases. A worker that
dies in the middle of a long idle gap is shown as up until that gap and the grace have passed, and that
is harmless, because an idle worker holds no claim.

## Reading without waiting

`work status`, `work why`, `work tree`, `work locks`, `work events`, `work stats`, `work doctor` and the listing forms
of `work limits` and `work studio` only read. They never wait for the clone's lock and never run git while
the worker holds it:

- If anything on the machine brought the clone up to date in the last 120 seconds (the worker does on
  every pass), they read it as it is.
- Otherwise they refresh it only if the lock is free at that moment.
- Otherwise they read the files as they are and say how old they are, for example
  `foreman: control data from 4 min ago (the clone is in use by ...); not refreshed`.

The reason: a command that only reads must never cost a running card its lease by competing with the
worker for the clone.

So what a reading command shows can be up to 120 seconds old. That also holds on a machine without a
worker: a read that refreshes the clone counts as bringing it up to date, and the reads of the next 120
seconds use it as it is. The MCP server's `foreman_status`, `foreman_why`, `foreman_tree`,
`foreman_events` and `foreman_task_result` follow the same rule. A command that changes something
always refreshes first.

## Two repairs the clone makes by itself

**A stale `index.lock`.** A git process that dies in the middle of a command leaves `.git/index.lock`,
and every later git call in the clone fails. Before a transaction, Workcard removes a lock that is older
than `[defaults] stale_lock_minutes` (in `team.toml`; default 2) when no running git process could own
it. A lock left by Workcard's own git, killed at its two-minute timeout, is removed at once. The default
is far below the ten minutes of a lease on purpose: while the lock is there, no heartbeat goes out, and
a lock that outlives the lease costs the machine its running cards.

**A hand edit.** A commit or an edit you make by hand in the clone is not thrown away by the next reset.
Workcard saves it under `refs/foreman/rescued/`, replays it on top of origin and pushes it with the next
transaction. An edit that conflicts with origin, or that would leave `team.toml` unreadable, stays saved
and `work doctor` names it. Use `work team edit` all the same: it validates the file and confirms the push.

## What the measurements showed

The design was measured on a two-machine team with the default timings (`poll_seconds = 30`,
`heartbeat_seconds = 60`, `lease_ttl_seconds = 600`) and the merge queue on.

**First measurement.** 26,770 commits in five days, about 300 an hour on a busy day. After 31,688
commits the repository's `.git` was 56 MB (167,000 objects, 21 MB packed).

| Commit subject | Commits | Share | What it is |
|---|---:|---:|---|
| `heartbeat` | 7,984 | 30% | 4,145 from idle workers, 3,837 while a run was held |
| `lease merge/<repo>` | 7,357 | 27% | The merge queue taking its lease at the start of every pass |
| `drop lease merge/<repo>` | 7,341 | 27% | The merge queue dropping it, usually with nothing merged |
| `renew lease merge/<repo>` | 205 | 1% | Renewals between merges: real work |
| everything else | 3,883 | 15% | Claim, base, submit, approve, accept, review, publish, merge, requeue |

So 85% of the commits said only "I am alive" or "there is nothing to merge". In 24 hours each worker
made about 1,100 lease pairs and 1,270 heartbeats against 550 to 840 commits of real state changes.
Real changes ran at about 60 an hour across both workers. The noise cost push races, slower fetches for
every `work` command, load on GitHub and a history nobody could read.

Two changes followed. The merge queue now takes its lease only when an accepted card waits to be
merged, which it can tell from the clone alone; that removed about 14,700 of the 26,770 commits. And an
idle worker stopped rewriting an unchanged record on every heartbeat.

**Second measurement.** Over 22 days: 51,877 commits, 63% of them heartbeats. The second change had not
worked, for two reasons. The record carried the time of the worker's last pass over the ready cards,
which moved on every poll, so no idle record ever compared equal to the one before. And a fixed idle
interval still meant a commit every two minutes, per worker, all night. The doubling gap and the
comparison that ignores moving numbers, both described above, replaced it. One idle worker now makes
seven heartbeats in its first 63 minutes and one an hour after that.

**Third measurement.** With `heartbeat_seconds = 240` and three busy machines, one machine made 21
heartbeat commits in 13 minutes, in bursts a few seconds apart; heartbeats were 48 of the last 100
commits. Each burst followed an event (a claim, a review, a run ending) that had already written its
own commit, so the heartbeat repeated what the repository said. Replaying those 21 moments through the
rule "push a changed record at most once per window" gives 11 pushes with a 60-second window, 8 with
120 and 5 with 240. That rule is `heartbeat_change_seconds`.

## Why git was kept

The control repo has one job: make machines agree on who runs what.

- A rejected push is a compare-and-swap that needs no server of Workcard's own. A team needs a private
  repository and nothing else.
- It survives a machine that sleeps. Nothing has to notice the sleep: the lease runs out.
- It leaves an audit trail. Every decision is a commit with a host name on it, and a record you can
  read with ordinary tools.
- The measured problem was not git. It was liveness written on a timer, and that is gone.

Two further steps were considered and not taken:

- **One commit per worker pass.** The remaining writes are each a compare-and-swap on their own record
  (claim, base, submit, accept). Merging them would widen the race window and hide which step lost.
- **Live state on a separate ref.** Leases and worker records could live outside the main history. It
  would need every machine to understand two places, and a second thing to back up and debug, for a
  gain that is now mostly the heartbeat of a running card, which is real work.

What is left grows with real work. When the history itself gets large, compact it:
[Tune the control repo](../how-to/tune-the-control-repo.md#compact-old-history).

## See also

- [Tune the control repo](../how-to/tune-the-control-repo.md): the settings and the compaction procedure.
- [How Workcard works](how-workcard-works.md)
- [How a worker chooses a card](scheduling.md): what a claim checks, from the worker's side.
- [States](../reference/states.md)
- [Files](../reference/files.md): the full layout of the control repo.

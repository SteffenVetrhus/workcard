# Tune the control repo

After this page you can see how many commits your team writes to the control repo, reduce the ones
that only say "I am alive", and shrink a history that has grown large.

Why each commit exists is explained in [How the control repo works](../explanation/control-repo.md).
Read it first if a setting below is unclear.

## Before you start

- You can edit `team.toml` in the control repo with `work team edit`. With people configured, only the
  director may.
- For the compaction procedure you may force-push to the control repo's branch on GitHub.

## Measure first

1. Open the dashboard and look at the **Control repo traffic** panel on the Overview tab. It shows the
   commits of the last 7 days, split into heartbeats and everything else.

   ```bash
   work dashboard
   ```

2. Or count in the clone that every Workcard home holds (`control` in the Workcard home; the branch is
   `main` unless `[control] branch` in `worker.toml` says otherwise):

   ```bash
   git -C ~/.workcard/control rev-list --count --since="1 hour ago" origin/main
   git -C ~/.workcard/control rev-list --count --since="1 hour ago" --grep="heartbeat" origin/main
   ```

   The first number is every commit of the last hour, the second the heartbeats among them.

What to expect: every state change of a card is one commit (claim, base, submit, approve, accept,
review, publish, merge), and that part is the work itself. On a two-machine team it was measured at
about 60 commits an hour on a busy day. The merge queue adds one commit to take its lease, one per
merged card and one to drop it, and only on a pass that has something to merge. Heartbeats come on top,
and they are what you can tune.

## Reduce heartbeat commits

1. Choose the values. All five keys are top-level keys, in `team.toml` for every machine or in one
   machine's `worker.toml` (the machine's value wins).

   | Key | Default | What it sets | Applied |
   |---|---|---|---|
   | `heartbeat_seconds` | 60 | How often a worker that holds work commits a heartbeat and renews its leases. | When the worker starts |
   | `heartbeat_change_seconds` | 60 | The shortest gap between two heartbeats caused only by a changed record. Never above `heartbeat_seconds`. `0` pushes every change at once. | On the next pass |
   | `idle_heartbeat_max_seconds` | 3600 | The longest gap between heartbeats of an idle worker. Never below `heartbeat_seconds`. | On the next pass |
   | `lease_ttl_seconds` | 600 | How long a claim lasts when nothing renews it. | When the worker starts |
   | `poll_seconds` | 30 | How often a worker looks for work. A look reads the control repo and commits nothing. | When the worker starts |

   Heartbeats per worker per hour that follow from these rules:

   | Settings | Worker that holds work | Idle worker |
   |---|---|---|
   | Defaults | 60 | 7 in the first 63 minutes, then 1 |
   | `heartbeat_seconds = 120`, `heartbeat_change_seconds = 120` | 30 | 1 |
   | `heartbeat_seconds = 240`, `heartbeat_change_seconds = 240` | 15 | 1 |
   | `heartbeat_seconds = 240`, `heartbeat_change_seconds = 60` | 15 to 60, depending on how often its record changes | 1 |

   A pause, an update state and a new version are always pushed at once, whatever the settings.

2. Keep the lease safe. A heartbeat is what renews a claim, so leave room for at least two heartbeats
   inside one lease. With the default `lease_ttl_seconds = 600`, `heartbeat_seconds = 240` is the upper
   end: one missed heartbeat still leaves time for a retry, and a failed push is retried every 15
   seconds. If you raise `lease_ttl_seconds` instead, a card on a machine that died waits that much
   longer before another machine takes it.

3. Know what you give up. The dashboard's live numbers for a running card (minutes, tool calls,
   tokens) are copied with each heartbeat, so they update every `heartbeat_seconds`. A change to what a
   worker runs or why it is idle shows up to `heartbeat_change_seconds` late on other machines.

4. Set each key:

   ```bash
   work team set heartbeat_seconds 120
   work team set heartbeat_change_seconds 120
   ```

   Or edit the file with `work team edit`, and put top-level keys above the first `[table]` line:

   ```toml
   heartbeat_seconds = 120
   heartbeat_change_seconds = 120
   ```

5. Restart the workers when the command says so. For a key that is read at start it prints:

   ```text
   except heartbeat_seconds: those are read at start, so restart the workers for them
   ```

   [Stop a worker safely](add-a-machine.md#stop-a-worker-safely) has the stop and start commands for
   each system.

6. Measure again after an hour.

`heartbeat_idle_seconds`, which older setups may still have in `team.toml`, no longer changes how often
a worker commits. Delete the line.

## Compact old history

> **Warning.** This is a manual procedure. Workcard does not automate it and never force-pushes the
> control repo. It rewrites the repository's history, so every machine must take part. Plan a window
> in which nothing runs.

The state of the team is the files at the tip of the branch. Workcard does not read old commits, so
history older than a few weeks can be collapsed into one commit without losing state. The dashboard's
traffic panel counts commits of the last 7 days, so keep at least that much.

1. Pause the team, then wait until `work status` shows no run on any machine:

   ```bash
   work pause --all --reason "control repo compaction"
   ```

2. Stop the worker on every machine ([Stop a worker safely](add-a-machine.md#stop-a-worker-safely)) and
   close every dashboard. From here to step 6, run no `work` command on any machine, and do not use the
   Workcard tools in an app session. A paused worker still commits heartbeats, and a commit pushed
   during the rewrite would make step 4 fail.

3. On one machine, in a fresh clone outside every Workcard home, tag the old tip, cut the history 14
   days back and replay the newer commits on a new first commit. The commands are for a POSIX shell
   (Git Bash on Windows):

   ```bash
   git clone https://github.com/acme/workcard-control.git compact
   cd compact
   TAG=archive/$(date +%F)
   git tag "$TAG" origin/main
   git push origin "$TAG"
   CUT=$(git rev-list -1 --before="14 days ago" origin/main)
   git checkout --orphan compact "$CUT"
   git commit -m "state as of 14 days ago (earlier history: tag $TAG)"
   git rebase --onto compact "$CUT" main
   git diff --quiet "$TAG" main && echo "same files as before"
   ```

   The control repo's history is a straight line, so the rebase needs no decisions, but it replays one
   commit at a time and takes a while on a busy repo. Go on only when the last command prints
   `same files as before`.

4. Force-push the branch once. `--force-with-lease` refuses if anyone pushed since step 3:

   ```bash
   git push --force-with-lease=main:"$TAG" origin main
   ```

5. On every machine, before anything else touches the clone, make it match the new history:

   ```bash
   git -C ~/.workcard/control fetch origin
   git -C ~/.workcard/control reset --hard origin/main
   ```

   Use the machine's own Workcard home in the path. Do not skip this step on any machine. A clone that
   still holds the old history treats the other machines' old commits as hand edits, tries to replay
   them on top of the new history, and pushes what applies. An edit of your own that is not pushed is
   lost by the reset, so check `git -C ~/.workcard/control status` first.

   To free the disk space as well, move the `control` folder away instead. The worker clones the
   control repo again when it starts.

6. Start the workers and resume the team:

   ```bash
   work resume --all
   ```

7. Check with `work status` and `work doctor` on each machine.

The old history stays reachable through the archive tag. When nobody needs it any more, delete the tag
(`git push origin --delete <tag>`); GitHub then removes the old objects on its own schedule.

## See also

- [How the control repo works](../explanation/control-repo.md): transactions, leases, heartbeats, the
  measurements.
- [Add a machine](add-a-machine.md): stop, start and pause a worker.
- [Use the dashboard](use-the-dashboard.md)
- [Configuration reference](../reference/configuration.md)

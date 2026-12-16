# Update Workcard

After this page you can update Workcard on one machine with `work update`, read what it did and repair a
failed update. You can also switch on automatic updates, so that every worker installs a new commit by
itself, one machine at a time.

## Before you start

- `uv` or `pipx` is on the PATH. `work update` installs with `uv tool install --force --reinstall --refresh`
  when `uv` is there, and with `pipx install --force` otherwise.
- You know the install source: the same `git+https://...` address you installed Workcard from.

> **Windows.** Run `work update` from your own PowerShell window, never from a session inside an MSIX app
> such as Claude Desktop. An install started there lands in the app's private storage and breaks `work`
> everywhere else. `work update` refuses to run inside such an app, and a worker running inside one never
> updates itself.

## Update one machine by hand

1. Store the source once in `team.toml` in the control repo (`work team edit`), so that no machine needs
   an argument. Use the address of your own fork if you install from one:

   ```toml
   [update]
   source = "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"
   ```

   A ref after `@` at the end of the address (`.../foreman@stable`) makes that branch or tag the target.
   Without one the target is the remote's `HEAD`. To use a different source once, pass it on the command
   line:

   ```bash
   work update --source "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"
   ```

2. Run the update and watch it:

   ```bash
   work update --follow
   ```

   Workcard prints eight numbered steps, for example `[3/8] ok    Background worker stopped`. `work update`
   does the first three itself. A script (`update.ps1` or `update.sh` in the Workcard home) does the rest
   after `work` has exited, because a running `work` holds the folder that the installer replaces.

   | Step | What happens |
   |---|---|
   | 1 Pause the worker | Writes `PAUSED` in the Workcard home. The worker claims nothing new. |
   | 2 Wait for running work | Waits until this machine holds no claim, for at most `--wait-minutes` (default 60). `--now` skips the wait. |
   | 3 Stop the background worker | Ends the worker's task or service. |
   | 4 Stop helper processes | Writes the update lock, waits for `work` to exit, then stops every process that runs from the tool folder: the worker, the `work mcp` servers of open apps, `fm.exe` launchers. Waits up to 60 seconds for them to go. |
   | 5 Install | Runs the installer, up to three times, 5 seconds apart. Before each further try it stops the processes that hold the tool folder again. |
   | 6 Check the new install | Runs `work update --check` from the new install: the key modules import, and the installed commit is the one the source pointed at when the update started. |
   | 7 Start the worker again | Removes the update lock, runs `work worker install`, removes `PAUSED`. |
   | 8 Health check | Runs `work doctor`. |

   Without `--follow`, `work update` returns after step 3 and steps 4 to 8 run in the background. With
   `--follow` they are shown in the same window and Ctrl+C is ignored until they finish, so the worker
   is never left paused and unregistered.

   > **Windows.** With `--follow`, `work` still exits first, so your prompt comes back before the install
   > is done. The script keeps writing into the same window. Wait for the box at the end.

3. Read the result. All progress, and all of the installer's own output, goes to `update.log` in the
   Workcard home. With `--follow` a box at the end says how it went:

   | Box or line | Meaning | What to do |
   |---|---|---|
   | `UPDATE COMPLETE` | The new version is installed and the worker runs on it. The box shows the old and the new version, the worker and the health check counts. | Follow the `Next` lines, if any. If `work mcp` servers of open apps were stopped, restart those app sessions: they have lost the Workcard tools. |
   | `Already up to date:` | The commit that was installed is the one that was there before. | Nothing. |
   | `UPDATE NOT STARTED` | Work was still running after `--wait-minutes`. Nothing was installed and the machine stays paused. | Wait and run `work update` again, or requeue the run with `work release <key>` and run `work update --now`. To claim work again without updating, run `work worker resume`. |
   | `UPDATE FAILED` | The install or its check failed. The previous version was installed again and the worker runs on it. When no previous commit could be installed, the worker was started on whatever is installed. | Read the last lines of the output, or `update.log`. Fix the cause and run `work update --follow` again. |
   | `NO WORKING FOREMAN` | Neither the new version nor the previous one could be installed, and `work` does not start. No worker runs. | Close everything that uses Workcard on the machine. Install again by hand with `uv tool install --force --reinstall` and your source. Then run `work update --check` and `work worker install`. |

4. Check the machine:

   ```bash
   work doctor
   ```

### Options

| Option | Effect |
|---|---|
| `--source <spec>` | What to install. Default: `[update] source` in `team.toml`, or in `worker.toml` in the Workcard home. |
| `--now` | Do not wait for this machine's running claims. The worker is stopped under them, and the worker that starts after the install requeues those cards at once. |
| `--wait-minutes <n>` | How long to wait for running claims. Default 60. |
| `--follow` | Show steps 4 to 8 in this terminal. |
| `--dry-run` | Print the steps and the script. Change nothing. |
| `--check` | Check the install that is on disk (the key modules import) and remove `UPDATE-FAILED` when it passes. Use it after you reinstalled by hand. |

### The update lock and exit code 75

The script writes `update.lock` in the Workcard home before it stops anything, and removes it when the
tool folder is whole again: after the check passed, after a rollback, or after a failure. While the lock
exists, every other `work` command on that machine exits at once with code 75 and this line:

```text
Workcard is updating on this machine (since HH:MM); try again in a minute.
```

That includes `work status` and `work doctor`: any `work` process would hold the folder the installer is
replacing. A script that calls `work` in a loop should treat 75 as "try again later". A lock older than 20
minutes is ignored, so a script that died cannot lock the machine out.

### What a failed update leaves behind

A failure writes `UPDATE-FAILED` in the Workcard home. Its first line is the reason; the file also names
the log, the fix and the commit the update was heading for. Until the file is gone:

- `work status` on that machine prints `UPDATE FAILED on this machine: <reason>  (work update again)`;
- `work status` on every machine shows `UPDATE FAILED: <reason>` on that machine's line;
- `work doctor` on that machine fails its `update` check.

The file is removed by a successful update, by `work update --check` when the check passes, and by the
worker itself when it finds that the installed commit is the one the failed update was heading for, or
the one the source points at now. A machine you repaired by hand stops reporting the failure without
another step.

The script removes `PAUSED` on every path it takes. Only `UPDATE NOT STARTED` leaves the machine
paused, because the script never ran.

## Let machines update themselves

Automatic updates are off by default. Switched on, each worker compares its installed commit with the
commit the source points at, and installs it with the same script `work update` uses. Nobody types
`work update` on each machine after a merge.

1. Register each worker from a normal PowerShell or terminal first (`work worker install`). See
   [Limitation: a task registered by an administrator](#limitation-a-task-registered-by-an-administrator).

2. Try it on one machine, with a person present. Put the table in that machine's `worker.toml`. It
   replaces the whole `[update]` table from `team.toml` on that machine, so repeat the source:

   ```toml
   [update]
   source = "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"
   auto = "drain"
   stop_apps = true
   ```

3. Merge something into Workcard's source. From another machine, watch the first one:

   ```bash
   work status -v
   ```

   Its `install` line reads `DRAINING for the update to <commit>`, then `UPDATING to <commit>`, then
   `on target <commit>`. `update.log` on the machine shows the install.

4. When that machine has come back on the new commit by itself, move the settings to `team.toml`
   (`work team edit`) and remove them from the machine's `worker.toml`. Running workers pick the change up
   on their next pass.

### Settings

All keys live in `[update]`, in `team.toml` for the team or in `worker.toml` for one machine.

| Key | Default | Meaning |
|---|---|---|
| `source` | none | What to install. Automatic updates need a `git+` address: without one there is no commit to compare with. |
| `auto` | `"off"` | `"off"`, `"idle"` or `"drain"`. See [Choose a mode](#choose-a-mode). |
| `stop_apps` | `false` | `true`: stop the `work mcp` servers of open apps for the install, as `work update` does. `false`: wait until none runs. |
| `drain_minutes` | `90` | How long a draining worker waits for its running work before it gives up for now. Above 0. |
| `quiet_hours` | `[]` | Local-time windows in which no automatic update starts, as `"HH:MM-HH:MM"`. `"23:00-02:00"` crosses midnight. |
| `settle_minutes` | `20` | How long the first updated machine must run healthy before the next one follows. 0 or more. |

`work team edit` refuses a bad value. A running worker that reads a bad `[update]` table keeps the
settings it had, writes one line to `worker.log`, and `work doctor` names the problem.

### Choose a mode

| | `auto = "idle"` | `auto = "drain"` |
|---|---|---|
| Starts when | The worker has nothing to do: no run or review, no claim, no merge pass or full check. | The worker is behind the target and it is this machine's turn. |
| Running work | Is never waited for, because there is none. | Finishes normally. Nothing new starts meanwhile: no claim, no review or lead session, no merge pass. |
| Cost | On a board with a full queue that moment may never come, and the machine stays on the old version. | Slots that become free stay empty until the machine's longest run has ended. With frequent releases that happens for every release, on every machine in turn. |

A drain is not a pause: there is no `PAUSED` file and nothing to resume. The other machines keep working
and wait their turn, and the full-stop notice (`[notify] stalled_after_minutes`) does not count a
draining machine as a stop. If work is still running after `drain_minutes`, the worker gives up for now,
claims again, and starts the next drain 30 minutes later.

To limit what a drain costs:

- Set `quiet_hours` to the hours in which the team works, for example `quiet_hours = ["08:00-20:00"]`.
  No drain starts in a window, and a drain that is under way ends when a window begins.
- Lower `drain_minutes`, so a machine with one long run goes back to claiming sooner.
- Point `source` at a branch or tag that moves only when you release (`...foreman@stable`), so that not
  every merge is a target.

In both modes all of this must hold too: neither the machine nor the team is paused, the time is outside
`quiet_hours`, the installed commit differs from the target, and the retry rules below allow it.

**The target.** The worker asks `git ls-remote` for the source's ref at most once every 30 minutes, and
at once when another worker's record names a commit it has not heard of. A source that is not a git
address, or a lookup that fails, means nothing happens (one log line). An install that records no commit
(not installed from git) is never updated automatically.

### Open apps

Editors and desktop apps run `work mcp` servers from the tool folder, and the installer cannot replace a
folder with a running program in it.

- `stop_apps = false`: the automatic update waits while such a server runs. `work status -v` shows
  `auto-update waits: ... stop_apps is off`. The other machines go on without this one. A machine whose
  apps are always open is never updated.
- `stop_apps = true`: the update stops those servers. Open app sessions lose the Workcard tools until
  the app starts its server again (a new session, or the app's reconnect). Nothing else in the session
  is touched.

### One machine at a time

Every worker publishes its commit, its start time and its update state in its record in the control
repo. A worker starts to drain or to install only when all of these hold:

- no other worker is draining or updating;
- no worker reports a failed update to the target commit, and none failed to come back from one;
- either no other live worker is on the target yet and this machine's host name sorts first among the
  live workers that are behind, or another worker has run on the target, with heartbeats and without a
  failed update, for `settle_minutes` since it started.

Before it starts, the worker writes its record in one control-repo transaction that checks the rule
again on the latest state, so two machines cannot both go. Workers that will not update (automatic
updates off, paused, waiting for open apps, held after failures) do not hold the others back.

### Retries, rollback and a machine that does not come back

- **Retries.** The installer runs up to three times (step 5 above). The rollback's installer does too.
- **Rollback.** When the installer fails three times, or the new install does not pass its check, the
  script installs the commit that was there before, checks it, and only then starts the worker on it.
  `UPDATE-FAILED` names both commits.
- **When the rollback fails too**, the script asks whether anything installed still starts
  (`work --version`). If it does, the worker is started on it. If not, `UPDATE-FAILED` says
  `This machine has NO working Workcard` with the command to install it by hand, and no worker starts.
- **A machine that does not come back.** That machine cannot report anything, so the others do. A
  worker that sees a record say "updating" for more than 30 minutes, with no heartbeat since, posts one
  `owner` notice that names the machine (see
  [Get Discord notifications](get-discord-notifications.md)). No other worker updates itself to that
  commit until the machine is heard from again or the source moves on.
- **One try per commit.** A failed automatic update to a commit is not tried again for that commit on
  that machine. The tries are kept in `update-attempts.json` in the Workcard home, so deleting
  `UPDATE-FAILED` does not allow a second try. A newer commit is a new attempt.
- **Three failures.** After three failed automatic updates in 24 hours a machine stops trying, keeps
  working on the version it has, and posts one `owner` notice. `work update` typed by a person is never
  held by any of these rules.

After a successful update the worker starts on the new commit, heartbeats and claims again. The
`PAUSED` file the automatic update writes for the install is removed by the script on every path, and a
worker that finds one with no install running removes it itself. A `PAUSED` written by a person is
never touched.

### What `work status` and `work doctor` show

| Where | What it shows |
|---|---|
| `work status`, each machine's line | The version, with `(behind: <version> is out)` when a live machine runs a newer one. After the slot count: `draining for the update to <commit> since <time>; nothing new starts`, `updating to <commit> since <time>`, or `UPDATE FAILED: <reason>`. |
| `work status -v`, the `install` line | The install commit and start time, then `on target <commit>` or `behind <commit> (auto-update waits: <why>)`, `DRAINING for the update to <commit> since <time>`, `UPDATING to <commit> since <time>`, `did not come back from an update to <commit>`, and the mode (`auto-update drain`). |
| `work doctor`, `update when idle` | Which mode is on, or why updates cannot work: the source is not a git address, the install records no commit, three failures in 24 hours, a machine that did not come back. |
| `work doctor`, `update <host>` | One line per machine with the same words as `work status -v`. |
| `worker.log` | `drain: ...` lines, and `drain: updating <old> -> <new>` when the install starts. |

The reason after `auto-update waits:` is in words: draining and how much is running, waiting for the
first updated machine to settle, another machine goes first, apps open and `stop_apps` is off, quiet
hours, already tried, failed 3 times in 24 hours.

### Limitation: a task registered by an administrator

> **Windows.** Task Scheduler refuses to replace or delete a task that was registered from an
> administrator window when asked from a normal session ("Access denied"). The update still installs and
> starts the existing task, but the task's definition is not rewritten, and `work doctor` has no check for
> this. Register the worker from a normal PowerShell (`work worker install`) before you set `auto`.

The automatic update has to outlive the worker it stops. On Windows the script is started outside the
worker's Task Scheduler job, through WMI when the job refuses that. Under systemd it is started in its
own scope when `systemd-run` is available.

## A machine set up before the rename

Workcard was called Foreman, and its package was `foreman`. A machine installed then has the uv or pipx tool
`foreman`, and its first update to the new name is run by the old install script, which installs `[update] source`
exactly as written. uv and pipx refuse a source whose package name does not match: an update from
`foreman[managed] @ git+...` fails with "Package metadata name `workcard` does not match given name `foreman`",
rolls back and leaves `UPDATE-FAILED`. The machine keeps working on the old version.

So the source must name the new package before that first update:

1. Change `[update] source` in `team.toml` (`work team edit`, or `fm team edit` on a machine that still runs the old
   version) to the new package name, keeping your address and ref:

   ```toml
   [update]
   source = "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"
   ```

2. Run `fm update --follow` on each machine (the old version has no `work` yet), or let the automatic update run. A
   machine that already tried with the old name and shows `UPDATE FAILED` needs `fm update` once by hand: it does
   not try the same commit again by itself.

What that first update does, with no further step from you:

- uv or pipx installs the `workcard` tool beside the `foreman` one, with the commands `workcard`, `work` and, for
  now, `fm`, which the old install script still calls. The new install passes
  its check and the worker is registered again under the new name ("Workcard Worker", `com.workcard.worker` or
  `workcard-worker.service`); the old registration is removed.
- An MCP server entry in Claude Code or Codex that still starts the old tool folder's Python is pointed at the new
  one. The server keeps its name, `foreman`.
- The home stays where it is: `~/.foreman` is used as long as `~/.workcard` does not exist.

The next update removes the old `foreman` tool once the new install has passed its check, and puts the launchers
back (uv removes the `fm` launcher the two tools shared). Until then `uv tool list` shows both.

After the new code is installed, an `[update] source` that still says `foreman` works too: the installer reads it as
`workcard`. Changing it is for the machines that still run the old code.

## The version number

`work --version` prints the version and, when the install was made from git, the first seven characters
of the install commit in brackets. Updates compare the commit, not the version.

- The last number is the count of commits at the installed commit (`git rev-list --count HEAD`), worked
  out when the package is built. It goes up with every merge and nobody types it.
- The first two numbers come from `BASE` in `workcard/version.py`. Change `BASE` for a real release.
- A build that cannot count commits (no git, a shallow clone, an archive without history) still installs
  and shows `0.1.0+unknown`.
- An editable install (`pip install -e .`) keeps the number from the day it was installed.

## See also

- [Add a machine](add-a-machine.md): register, pause and stop a worker.
- [Troubleshoot](troubleshoot.md)
- [Configuration reference](../reference/configuration.md): every `[update]` key.
- [CLI reference](../reference/cli.md): `work update` and `work doctor`.
- [Files](../reference/files.md): `update.log`, `update.lock`, `UPDATE-FAILED` and the rest of the Workcard home.

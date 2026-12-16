# Add a machine

After this page a second (or tenth) machine has joined your team: it reads the same control repo, runs a
[worker](../reference/glossary.md) in the background and claims cards. You can also pause it, change
what it runs at once, and stop it safely.

## Before you start

- The team already has a [control repo](../reference/glossary.md), for example `acme/workcard-control`.
  [Install](../tutorial/1-install.md) creates it on the first machine.
- On the new machine: git, the GitHub CLI logged in (`gh auth login`, then `gh auth setup-git`), at least
  one agent CLI (`claude` or `codex`), and Workcard itself (`work --version` answers).
- The GitHub account on the new machine can read and push to the control repo and the code repos.
- The Workcard home (`~/.workcard`, or the folder named in `WORKCARD_HOME`) is outside OneDrive, Dropbox,
  Google Drive and iCloud Drive. Sync tools corrupt git worktrees, and `work setup` stops when the home is
  inside one of them.

## Join the team

1. On the new machine, point `work setup` at the existing control repo:

   ```bash
   work setup --control acme/workcard-control
   ```

   It does this, in order:

   | Step | What happens |
   |---|---|
   | Control repo | `owner/name` becomes `https://github.com/owner/name.git`; a git URL or a local path is used as given. |
   | Detect | Looks for `claude` and `codex` on the PATH, Blender, Unity editors and an NVIDIA GPU, and prints what it found. |
   | `worker.toml` | Writes this machine's settings to the Workcard home. An existing file is kept: see [Run `work setup` again](#run-work-setup-again). |
   | Clone | Clones the control repo into `control` in the Workcard home. |
   | Team settings | Reads `team.toml` from the control repo and prints `team settings found; using them`. The code repos come from it, so you pass no `--repo`. |
   | Labels | Makes sure the `fm:*` labels exist on each code repo. |
   | Apps | Installs the skill, the slash commands and the MCP server into each agent CLI it found. |
   | Worker | Asks `Run the worker in the background at login?` and registers it when you answer yes. |
   | Health check | Runs the checks of `work doctor`. The command exits with 1 when a check fails. |

   | Flag | Effect |
   |---|---|
   | `--host <name>` | The name this machine reports under. Default: the name from the existing `worker.toml`, else the hostname. |
   | `--yes`, `-y` | Accept every default and ask nothing. This also registers the background worker. It never creates a control repo. |
   | `--create-control` | Create the control repo as a private repository when it does not exist, without asking. For the first machine of a new team only. |
   | `--service` / `--no-service` | Register the background worker, or do not, without asking. |
   | `--no-integrate` | Skip the install into Claude Code and Codex. |

   Each machine needs its own name: a worker's record in the control repo is `workers/<host>.json`.

   > **Warning.** If `work setup` says `Control repo acme/workcard-control does not exist. Create it as a
   > PRIVATE repo?`, answer `n`. On a machine that joins a team the repo must already exist: the name
   > is misspelt, or this GitHub account cannot see it. With `--yes` the question is not asked and
   > nothing is created: `work setup` says `control repo acme/workcard-control does not exist, or this
   > GitHub login cannot see it`, changes nothing and exits with 1. Do not pass `--create-control` on
   > a machine that joins a team.

2. Check the machine:

   ```bash
   work doctor
   ```

   Fix every line marked `[FAIL]`; each one names its fix. `work doctor -v` also lists the checks that
   passed.

3. If you did not let `work setup` register the worker, do it now:

   ```bash
   work worker install
   ```

   > **Windows.** Run this from your own PowerShell window, not from a session inside an MSIX app such as
   > Claude Desktop, and not from an administrator window. A task that points at a Python in an app's
   > private storage cannot start outside the app, and Task Scheduler refuses to replace a task made by
   > another session.

4. From any machine, confirm that the new one reports:

   ```bash
   work status
   ```

   The new machine appears under `MACHINES` once its worker has written its first heartbeat.

If a step stops half-way, Workcard says so and does not guess:

- `work setup` fails when `control` in the Workcard home exists but is not a git clone. Move the folder
  away and run `work setup` again.
- `work worker install` refuses a Workcard home with no `worker.toml`, and names the folder that has one.
- `work doctor` fails its `worker config` check when `WORKCARD_HOME` points at an empty folder while
  `~/.workcard` or a `~/fm-*` folder holds this machine's settings.

## What the background worker is

`work worker install` registers a service that starts at login and runs
`python -m workcard --home <Workcard home> worker start --supervise`. `--supervise` starts the worker
again 30 seconds after a crash. The worker writes `worker.log` in the Workcard home. There is one worker
per Workcard home: a second one refuses to start.

| System | What is registered | Restart |
|---|---|---|
| Windows | The Task Scheduler task `Workcard Worker`, defined in `worker-task.xml` in the Workcard home. It starts at logon of this user, has no window, keeps running on battery and has no time limit. | Task Scheduler starts a failed task again after 5 minutes, up to 100 times. |
| Linux | `~/.config/systemd/user/workcard-worker.service`, enabled with `systemctl --user enable --now`. | `Restart=on-failure`, after 30 seconds. |
| macOS | `~/Library/LaunchAgents/com.workcard.worker.plist`, loaded with `launchctl load -w`. Its own output goes to `worker.service.log` in the Workcard home. | `KeepAlive`. |

| Command | Effect |
|---|---|
| `work worker install` | Register and start the service. `--dry-run` prints the files and commands and does nothing. |
| `work worker status` | Whether the service is registered, and whether this machine is paused. |
| `work worker uninstall` | Remove the registration. |
| `work worker start` | Run the worker in this terminal. `--once` makes one scheduling pass, waits for its runs and exits. |

> **Windows.** The task starts at logon, not at boot. A machine that must come back by itself after a
> restart needs automatic logon for the account. If Task Scheduler refuses the XML definition,
> `work worker install` registers a plain task that stops when the machine is unplugged and says so;
> `work doctor` then warns with `worker on battery`.

## Pause and resume

A paused worker finishes the runs it has and claims nothing new: no cards, no reviews, no merges.

| Scope | Pause | Resume | Where it is stored |
|---|---|---|---|
| The machine you sit at | `work worker pause` or `work pause` | `work worker resume` or `work resume` | The file `PAUSED` in the Workcard home |
| Another machine | `work pause --host WIN-2 --reason "dotnet broken"` | `work resume --host WIN-2` | `paused-hosts/<host>.json` in the control repo |
| The whole team | `work pause --all --reason "play-testing on WIN-1"` | `work resume --all` | `paused.json` in the control repo |

```bash
work worker pause
```

```text
paused: running tasks finish, nothing new is claimed (work worker resume)
```

- `--reason` is recorded with `--host` and `--all` only. `work status` and the dashboard show it, with who
  paused and since when. `work why <n>` names a paused machine too.
- A pause set with `--host` takes effect on that worker's next pass. If no worker of that name has
  reported yet, the pause waits for it and `work pause --host` says so. Host names compare without case.
- A machine paused at its own keyboard is not resumed by `work resume --host`; run `work worker resume`
  there.
- With people configured (see [Set up a team of people](set-up-a-team-of-people.md)), only the director
  or a coordinator may pause or resume another machine. `work pause --all` is not restricted.

## Change slots and capabilities

[Slots](../reference/glossary.md) and capabilities belong to one machine. Edit `worker.toml` in that
machine's Workcard home with a text editor. `work setup` writes a file like this:

```toml
host = "WIN-2"
vendors = ["claude", "codex"]
caps = ["blender-4.2", "unity-6000.0.23f1", "gpu"]

[slots]
agent = 2
job = 2
cpu_heavy = 1
gpu = 1
unity = 1

# [tools], [control] and [queue] follow
```

| What you change | When it applies |
|---|---|
| `[slots]` | On the worker's next pass. A run that holds a slot keeps it; new claims count the new size. |
| `vendors` and `[adapters.<name>]` | On the worker's next pass. |
| `caps`, `host`, `[tools]` | When the worker starts. Stop it and start it again (see [Stop a worker safely](#stop-a-worker-safely)). |

A `[slots]` table in `team.toml` is read first and applies to every machine, and each machine's
`worker.toml` then overrides it key by key. Because `work setup` writes `agent`, `job`, `cpu_heavy`, `gpu`
and `unity` into every `worker.toml`, a `team.toml` value for those five has no effect on such a machine.
Change them in `worker.toml`. Keys that `worker.toml` does not set (`cloud`, `review`, a vendor's own
pool) can come from `team.toml`.

`host`, `caps`, `[control]` and `[queue]` have no team default. Workcard ignores them in `team.toml`,
`work doctor` reports them there, and `work team edit` refuses to save them.

`caps` holds what `work setup` found (Blender and Unity versions, `gpu`) and the names you add yourself,
such as `"fast-ssd"`. A name in `caps` is reported whether or not the tool is still installed. The
worker also detects capabilities by itself, and those need no entry and no restart: the operating
system, tools on the PATH (`python`, `node`, `dotnet`, `git`, `make`, `pwsh`, `docker`), and the Blender
and Unity versions installed now. It looks again every 5 minutes.

### Run `work setup` again

`work setup` keeps an existing `worker.toml`: your `[slots]` values, `[tools]` lines, `[adapters.<name>]`
tables, extra vendors and comments stay where they are. It changes only this, and prints one line for
each change:

| Change | When |
|---|---|
| `[control] url` | It differs from the control repo named with `--control`. |
| `[queue] backend` | `--queue` is given and differs. Without `--queue`, the backend already in the file stays (a new machine gets `github`). |
| `[queue] path` | `--queue-path` names another path. |
| `host` | `--host` names another host. |
| An entry added to `vendors` | `claude` or `codex` is installed and not in the list. |
| A line added to `[tools]` | A Blender or Unity version is installed and has no entry. An existing entry keeps its path. |
| An entry added to `caps` | A detected Blender or Unity version, or `gpu`, is not in the list. |

It never removes or reorders anything, so take a vendor or a capability out by hand again if you
removed it on purpose. Before it changes the file, it copies it to `worker.toml.bak` (one copy; the
next change overwrites it). When nothing needs to change, it prints `kept <path> as it is`.

- A value it cannot place safely, such as a `vendors` list written over several lines with comments
  inside, is left alone. `work setup` prints `not changed in <path>` and the line to add by hand.
- A `worker.toml` that is not valid TOML is never overwritten. `work setup` prints the error with its
  line and column, and exits with 1. Correct the line, or move the file away to get a new one.

## Give machines friendlier names

Add a table to `team.toml` (`work team edit`) that maps host names to the names you want to read:

```toml
[studio.machine_names]
WIN-1 = "Build box"
WIN-2 = "Art desk"
```

`work status` then prints `Build box (WIN-1)`. The host name itself does not change, so `requires.host`,
`work pin --host` and `work pause --host` still take `WIN-1`.

## Stop a worker safely

1. Pause the machine, so that nothing new starts:

   ```bash
   work worker pause
   ```

2. Wait until `work status` shows no run on it.

3. Stop the service:

   | System | Stop | Start again |
   |---|---|---|
   | Windows | `schtasks /End /TN "Workcard Worker"` | `schtasks /Run /TN "Workcard Worker"` |
   | Linux | `systemctl --user stop workcard-worker.service` | `systemctl --user start workcard-worker.service` |
   | macOS | `launchctl unload -w ~/Library/LaunchAgents/com.workcard.worker.plist` | `launchctl load -w ~/Library/LaunchAgents/com.workcard.worker.plist` |

   A worker that runs in a terminal stops on Ctrl+C: it waits for its running cards first. A second
   Ctrl+C abandons them.

4. After you start the worker again, lift the pause with `work worker resume`.

Stopping a worker that still runs a card ends that run. Its processes are killed, at the latest when a
worker next starts on the same Workcard home. The card's claim expires and the card is requeued; a
worker that starts again on the same Workcard home requeues it at once.

> **Windows.** If you stop the worker's process by hand, do not filter on the tool folder.
> `uv tool install` makes `uv\tools\workcard\Scripts\python.exe` a launcher. The process that does the
> work runs from the base Python, with a path outside the tool folder, so a `Stop-Process` filter on
> `uv\tools\workcard` misses it. Match the command line (`-m workcard`, or `-m foreman` on a machine set up before the rename, with `worker start`), or read the
> process id from `worker.pid` in the Workcard home (the number before the colon).

## See also

- [Install](../tutorial/1-install.md): the first machine.
- [Update Workcard](update-workcard.md)
- [How a worker chooses a card](../explanation/scheduling.md): slots, pools and capabilities.
- [Configuration reference](../reference/configuration.md): every key of `worker.toml`.
- [Troubleshoot](troubleshoot.md)

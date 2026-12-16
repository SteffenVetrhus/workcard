# Run Workcard on a Unity project

After this page, agents cannot change scenes, prefabs or art unless a card allows it, a file you have
open in the editor is held for you, each machine runs one Unity editor at a time, and a card can fail
on test counts, log errors or frame time.

## Before you start

- Workcard runs on at least one machine with a Unity editor installed through Unity Hub
  ([Add a machine](add-a-machine.md)).
- Git ignores the project's `Library/` folder (needed for step 7).

## 1. Check that each machine sees its editor

```bash
work doctor -v
```

With `-v`, `work doctor` prints one `tool <name>` line per editor and Blender it knows, with the path
and where the path comes from: `(from worker.toml)` or `(from detected)`. Without `-v` it prints a
tool line only when a `[tools]` path is missing.

Workcard looks in these folders:

| Tool | Windows | macOS | Linux |
|---|---|---|---|
| Unity | `%ProgramFiles%\Unity\Hub\Editor\<version>` | `/Applications/Unity/Hub/Editor/<version>` | `~/Unity/Hub/Editor/<version>` |
| Blender | `%ProgramFiles%\Blender Foundation` and `%ProgramFiles(x86)%\Blender Foundation` | `/Applications` | `/opt`, `/usr/local`, `~/Applications` |

On Windows Workcard also finds a Blender outside those folders: where the installer recorded it, in a
folder with "blender" in its name up to two levels deep on any fixed drive (so
`E:\Blender\Blender 5.2` is found), and in a Steam library. If nothing else is found, a `blender` on
the `PATH` is used.

Each tool found gives the machine a [capability](../reference/glossary.md) of the same name:
`unity-6000.0.23f1` (the Hub folder name) and `unity` (the newest editor), `blender-5.2` and
`blender`. A running worker looks again every five minutes, so a tool installed later counts with no
restart. Its log then says `capabilities changed: +blender-5.2`.

For an editor somewhere else, add it to `[tools]` in `worker.toml` (in the Workcard home):

```toml
[tools]
"unity-6000.0.23f1" = 'D:\Editors\6000.0.23f1\Editor\Unity.exe'
unity = 'D:\Editors\6000.0.23f1\Editor\Unity.exe'
```

- Quote a key that contains dots. Without the quotes TOML reads the dots as nested tables.
- An entry in `worker.toml` wins over a detected tool of the same name. An entry whose path no
  longer exists gives way to a detected one.
- `work setup` writes what it finds into `[tools]`. Running it again keeps your own entries and adds a
  line only for a detected version that has none.
- Checks, jobs and the agent's session get the Blender path in the environment variable `BLENDER`,
  unless the machine already sets it. There is no such variable for Unity.
- Set `WORKCARD_NO_TOOL_DETECT=1` to use `[tools]` only.

> **Windows.** Write a path in single quotes, as above, or with forward slashes
> (`"D:/Editors/6000.0.23f1/Editor/Unity.exe"`, which is what `work setup` writes). A double-quoted
> string with backslashes is not valid TOML. With a `worker.toml` that does not parse, `work` commands on
> that machine end with one line that names the file, the line and the column, and a running worker
> keeps the settings it had.

## 2. Pin the editor version a card needs

`unity` is the newest editor on the machine, which may not be the version the project uses. Name the
version in the card's `requires.caps`:

```yaml
requires: {caps: ["unity-6000.0"]}
```

A requirement matches a capability exactly or as a prefix that ends at `-` or `.`, so `unity-6000.0`
is met by `unity-6000.0.23f1` and `unity` by any editor. Only machines with a matching editor claim
the card, and a Unity job on the card runs that editor. A check that calls `work unity test` does not
read the card: give it `--version unity-6000.0` (step 6).

When several installed editors match, the newest one runs. Versions are compared as numbers, so
`6000.0.23f1` is newer than `6000.0.9f1`. For the same numbers the order is alpha (`a2`), beta
(`b3`), final (`f1`), patch (`p1`). Blender versions are compared the same way: `blender-4.10` is
newer than `blender-4.9`.

## 3. Know which files agents may not change

`[defaults] forbid` in `team.toml` (in the control repo) lists globs that agent cards must not change.
The default:

```text
**/*.unity   **/*.prefab   **/*.mat     **/*.controller   **/*.anim   **/*.overrideController
**/*.blend   **/*.fbx      **/*.psd     **/*.png          **/*.tga    **/*.exr
**/*.wav     **/*.lighting
```

ScriptableObject data (`.asset`) is not on the list. A run that changes a listed file ends
[blocked](../reference/glossary.md) for a person to look at, and the comment on the issue names the
files under "Changed files that must not be edited by agents (scenes/prefabs/art)". Job cards are not
checked.

Setting `forbid` replaces the whole list, so copy the entries you want to keep. An empty list turns
the check off.

A card that has to change such a file lists it in `allow_binary`, and usually in `exclusive` too, so
that no other card touches it from claim until merge:

```yaml
goal: The marsh scene has a baked lightmap and the lighting test passes
acceptance:
  - "work unity test --platform EditMode --filter Zones.AshenMarsh.Lighting --version unity-6000.0"
scope:
  paths: ["Assets/Game/Scenes/AshenMarsh.unity", "Assets/Game/Scenes/AshenMarsh/**"]
size: M
requires: {caps: ["unity-6000.0"]}
allow_binary: ["Assets/Game/Scenes/AshenMarsh.unity", "Assets/Game/Scenes/AshenMarsh/**"]
exclusive: ["Assets/Game/Scenes/AshenMarsh.unity"]
```

`work task lint` warns about a scope path with one of these extensions that `allow_binary` does not
cover. See [Write a card](write-a-card.md).

## 4. Hold a file while you work in the editor

```bash
work lock Assets/Scenes/Marsh.unity --for 4h
```

```text
locked Assets/Scenes/Marsh.unity until 2026-11-28T15:05:52+00:00
```

Until the lock ends, no machine claims an agent card whose `scope.paths` or `exclusive` overlaps the
path, or a job card whose `exclusive` does. The lock is refused while a running card works there.
Without `--for` it lasts four hours. With several repos configured, add `--repo owner/name`.
[Coordinate parallel work](coordinate-parallel-work.md) covers `work locks`, `work unlock` and the other
ways to keep cards apart.

## 5. Keep one Unity editor per machine

`[slots] unity` in `worker.toml` (default 1) is how many Unity editors Workcard runs on that machine at
once. These all share the slot: Unity job cards, shell jobs and checks that start the editor, the
merge queue's checks, and an `work unity test` you run by hand. A check waits for the slot after the
agent has finished. The wait counts against neither the check's timeout nor its duration, and the
card's claim stays alive.

A check or shell job is Unity-heavy, and takes the slot, when one of these holds:

| Rule | Example |
|---|---|
| Its command contains `-batchmode`, `unity.exe`, `work unity test` or `foreman unity test` (any case) | `work unity test --platform PlayMode` |
| Its command contains the path of a `worker.toml` `[tools]` entry whose name starts with `unity` | `/opt/unity/Editor/Unity -quit -executeMethod ...` |
| It matches a glob in `[unity] heavy_checks` in `team.toml` | see below |
| The card says so on the check | `{cmd: "python tools/bake.py", unity: true}` |

A build script hides the editor from the first two rules, so name those checks for the whole team:

```toml
[unity]
heavy_checks = ["smoke", "art-import", "cold-launch*"]
```

Each glob is matched against the check's target, its whole command, and every script or program name
in it, with and without the extension: `cold-launch*` matches
`powershell -File tools/cold-launch.ps1`. Running workers pick the change up without a restart.
`work doctor` warns about a pattern that matches no check of any open card.

`unity: false` on a check opts it out, and `unity: true` or `false` always overrides the other rules.
A name alone does not count: a check target called `unity-check` that only runs `dotnet` does not take
the slot.

An agent that starts Unity itself while it works is outside the limit. Tell agents to run
`work unity test`, which takes the slot, and leave builds to the card's checks.

The merge queue does not run a Unity-heavy check again on the merged result when it already passed on
the accepted commit (`[merge] heavy_checks`, default `"candidate"`). See
[Enable the merge queue](enable-the-merge-queue.md).

## 6. Run Unity tests as a check

```bash
work unity test --platform EditMode --filter Quests.DrownedLantern
```

The command starts the editor in batch mode with `-runTests`, waits for the Unity slot if needed, and
prints one summary line and any `[foreman]` notes. It exits 0 only when Unity exits 0, the NUnit
results file is valid, at least one test ran, none failed, and the Editor log shows no licence
problem. Otherwise it exits 1.

| Flag | Default | Meaning |
|---|---|---|
| `--platform` | `EditMode` | `EditMode` or `PlayMode` |
| `--filter` | none | Test name filter (Unity `-testFilter`) |
| `--category` | none | Test category (Unity `-testCategory`) |
| `--project` | `.` | The Unity project folder |
| `--version` | none | Editor version prefix such as `unity-6000.0`, when several are installed. The newest match runs. |
| `--out` | see below | Where `results.xml`, `unity.log` and `run.log` go |
| `--timeout` | `1800` | Seconds before the editor is stopped |

Inside a card's run the output folder is `.foreman/unity-test/` in the worktree, and the counts are
added to the run's metrics (step 8). Outside a run it is `Temp/foreman-unity-test/` in the project,
and nothing is recorded.

## 7. Stop every run from importing the whole project

All three settings live in `[unity]` in `team.toml`.

| Setting | Default | What it does |
|---|---|---|
| `library_cache` | not set | Path of `Library/` in the repo, such as `"unity/Library"`. A run's first Unity-heavy check or Unity job starts from this machine's copy, and a run whose Unity work passed refreshes the copy. |
| `warm_worktrees` | `0` | Keeps this many reusable checkouts per repo and machine under `warm/` in the Workcard home. A run takes a free one; it is cleaned first, except for folders named `Library`. |
| `cache_server` | not set | `"host:port"` of a Unity Accelerator. Unity job cards and `work unity test` pass it to the editor with upload and download on. |

More on the Library cache:

- The copy lives under `unity-library/` in the Workcard home: one extra Library per repo and machine.
- A card can name its own path with `library_cache: "game/Library"`.
- `library_cache: false` on a card asks for a cold build: anything at the team's path is removed, and
  the cache is neither read nor written. Use it for a final run, so that a cache cannot hide an import
  problem.
- A path that git tracks, that git does not ignore, or that leaves the repo is refused, because a
  Library must not make the source tree dirty.
- A copy is made in a temporary folder and renamed into place, so a half-written copy is never used.
- Hits, misses and refusals go to the worker log (`Unity Library cache hit: ...`). Any failure means
  the build runs without the cache.
- The merge queue's checks do not use the cache.

## 8. Fail a card on numbers

Add `metrics` to a card. Each entry is a metric name and a rule: one of `<=`, `>=`, `<`, `>`, `==`
and a number.

```yaml
metrics: {tests_failed: "<= 0", log_errors: "<= 0", frame_ms_p95: "<= 16.6"}
```

`frame_ms_p95` in this example comes from the Unity package (step 9). After the checks, the worker
reads numbers from two places in the worktree:

- `.foreman/metrics.json`
- `.foreman/artifacts/metrics*.json`

Each file is one flat JSON object. Only numbers count, and a later file overrides an earlier one. Any
check or script can write these files. A rule that fails blocks the card, and so does a rule whose
metric the run did not report.

A Unity job card and `work unity test` add these themselves:

| Metric | From |
|---|---|
| `tests_total`, `tests_passed`, `tests_failed`, `tests_skipped` | The NUnit results file |
| `log_errors` | Lines in the Editor log that name an exception (`...Exception:`), a compiler error (`error CS` and four digits), `Shader error`, `Assertion failed` or `Compilation failed` |
| `exit_code` | The editor's exit code |

A Unity job or `work unity test` also fails when the Editor log shows a licence problem. Its output then
says "Unity licence problem on this machine: activate the editor licence (Unity Hub) and run fm
doctor".

Each run with metrics is also stored as one point of a trend in the control repo, under
`metrics/<series>/`. The series is the card's `series` field, or its issue key. The dashboard's Build &
QA tab draws the trends, and a failed gate sends the `quality` notice.

## 9. Add the Unity package for builds, bakes, screenshots and frame time

In Unity, open Package Manager, choose "Add package from git URL", and give the Workcard repository's
URL followed by `?path=/unity/com.foreman.tools`. The package needs Unity 2021.3 or newer.

Each entry point runs with `-executeMethod` from a Unity job card. This is the job of the built-in
`nightly-build` recipe:

```yaml
type: job
requires: {caps: [unity]}
job:
  runner: unity
  args:
    mode: build
    method: Foreman.Tools.Editor.Build.Player
    extra: ["-foremanTarget StandaloneWindows64"]
metrics: {build_size_mb: "<= 4000", log_errors: "<= 0"}
```

| Entry point | Arguments | Writes to the output folder |
|---|---|---|
| `Foreman.Tools.Editor.Build.Player` | `-foremanTarget <BuildTarget>` (default: the active target) | The player under `build/<target>/`; `metrics.build.json` with `build_size_mb`, `build_errors`, `build_warnings`, `build_seconds` |
| `Foreman.Tools.Editor.Bake.Lightmaps` | `-foremanScene <scene path>` (required) | Saves the baked scene; `metrics.bake.json` with `bake_ok`, `bake_seconds` |
| `Foreman.Tools.Editor.Capture.Screenshots` | `-foremanScene`, `-foremanCameras A,B` (default: every camera), `-foremanWidth`, `-foremanHeight` (default 1280 by 720) | `shot_<camera>.png`; `metrics.capture.json` with `screenshots` |
| `Foreman.Tools.Editor.Validate.Run` | Rules in `.foreman/validation.json` in the Unity project folder | `validation.json`; `metrics.validation.json` with `validation_errors` |

Each entry point exits with 1 on failure (a failed build or bake, no camera captured, any validation
problem), which fails the job.

Two helpers are for tests. `Validate.Collect()` returns the asset problems as a list, so
`Assert.IsEmpty(Validate.Collect())` makes them an EditMode test. `PerfRecorder` measures a PlayMode
run and its `Write()` saves `metrics.perf.json` with `frame_ms_p50`, `frame_ms_p95`, `frame_ms_p99`,
`frame_ms_max`, `frames_sampled` and `memory_mb_peak`.

The output folder is the editor's `-foremanOut` argument. Which folder that is decides whether the
numbers reach the card's `metrics` rules:

| How the editor was started | Output folder | Package metrics gated |
|---|---|---|
| Unity job card (`type: job`, `runner: unity`) | `.foreman/artifacts/` | Yes |
| `work unity test` as a check | `.foreman/unity-test/`, or `--out` | No: only the metrics in step 8 are |
| Any other command line, without `-foremanOut` | `Temp/Foreman/` in the working folder | No |

So gate frame time from a Unity job card that runs the PlayMode tests. The `playtest-bot` recipe files
such a card. Do not pass `nographics` on a screenshot job: capturing needs a GPU. The job arguments are
listed in [Recipes and job runners](../reference/recipes-and-runners.md).

## See also

- [Coordinate parallel work](coordinate-parallel-work.md)
- [Milestones, recipes and schedules](milestones-recipes-schedules.md)
- [Card reference](../reference/card.md)
- [Configuration reference](../reference/configuration.md)

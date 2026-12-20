# Workcard Tools (Unity package)

Batch-mode entry points and test helpers that report numbers Workcard can gate a card on. The package needs
Unity 2021.3 or newer. For how it fits into a project, see
[Unity projects](../../docs/how-to/unity-projects.md).

The package name `com.foreman.tools`, the `Foreman.Tools` namespaces and the `-foreman...` arguments keep the tool's
first name, so a project that already uses the package needs no change.

**Install:** in Unity, go to Package Manager > Add package from git URL:

```text
https://github.com/SteffenVetrhus/workcard.git?path=/unity/com.foreman.tools
```

## Entry points

Run each with Unity's `-executeMethod`. All arguments are optional unless marked.

| Entry point | Arguments | Writes |
|---|---|---|
| `Foreman.Tools.Editor.Build.Player` | `-foremanTarget StandaloneWindows64` (default: the active build target) | the build, plus `build_size_mb`, `build_errors`, `build_warnings`, `build_seconds` |
| `Foreman.Tools.Editor.Bake.Lightmaps` | `-foremanScene <scene path>` (required) | the baked scene, plus `bake_ok`, `bake_seconds` |
| `Foreman.Tools.Editor.Capture.Screenshots` | `-foremanScene`, `-foremanCameras A,B` (default: every camera), `-foremanWidth` / `-foremanHeight` (default 1280 x 720) | `shot_*.png`, `screenshots`. Exits 1 when no camera rendered |
| `Foreman.Tools.Editor.Validate.Run` | rules in `.workcard/validation.json`, relative to the Unity project (`.foreman/validation.json` is read when that file is not there) | `validation.json`, `validation_errors` |

## Where the output goes

Everything is written to the folder given with `-foremanOut`, or to `Temp/Foreman` in the project when the
argument is absent.

- **In a Unity job card** (`type: job`, `runner: unity`), Workcard's runner passes `-foremanOut <the run's
  artifacts folder>`. Workcard reads the numbers from there, so a card can set limits on them.
- **Under `work unity test`**, the output folder is one Workcard does not read metrics from. The runner still adds
  `tests_*` counts from the test results and `log_errors` from the Editor log, but numbers written by this
  package in such a run are not gated.

## In tests

- `Validate.Collect()` returns the asset problems, so `Assert.IsEmpty(Validate.Collect())` turns them into an
  EditMode test.
- `PerfRecorder` measures a PlayMode playtest:

```csharp
var perf = new PerfRecorder();
yield return perf.Record(30f);   // or perf.Sample() every frame while a bot walks the route
perf.Write();                    // frame_ms_p50/p95/p99/max, memory_mb_peak, frames_sampled
```

`Write()` puts the numbers in `metrics.perf.json` in the output folder.

A card sets limits on these values with `metrics: { frame_ms_p95: "<= 16.6", log_errors: "<= 0" }`.

Screenshots need a GPU, so do not pass `-nographics` for capture jobs.

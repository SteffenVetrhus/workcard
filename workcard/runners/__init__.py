"""Deterministic job runners (no LLM). Each declares which resource slot it occupies so the worker
can keep, say, one GPU render at a time while agents keep coding.

Add a runner by subclassing Runner and registering it under the `workcard.runners` entry point
(the old group, `foreman.runners`, is still read).
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .. import names
from ..util import run_process, tail


@dataclass
class JobContext:
    worktree: Path
    out_dir: Path
    args: dict
    tools: dict
    log_path: Path
    timeout_s: float | None = None
    caps: list[str] = field(default_factory=list)
    env: dict | None = None          # scrubbed environment from the worker (no API keys/tokens)
    settings: dict = field(default_factory=dict)   # team settings for this runner, e.g. [unity]
    scope: object = None             # util.ProcessScope: lets the worker stop this job's whole process tree


@dataclass
class JobResult:
    ok: bool
    output: str
    artifacts: list[Path] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


class Runner:
    name = "base"

    def slot(self, card) -> str:
        return "job"

    def command(self, ctx: JobContext) -> list[str] | str:
        raise NotImplementedError

    def ok(self, returncode: int) -> bool:
        return returncode == 0

    def collect(self, ctx: JobContext) -> list[Path]:
        return sorted(p for p in ctx.out_dir.rglob("*") if p.is_file())

    def run(self, ctx: JobContext) -> JobResult:
        ctx.out_dir.mkdir(parents=True, exist_ok=True)
        self.prepare(ctx)
        cmd = self.command(ctx)
        timed_out = False
        try:
            rc, out, err, timed_out = run_process(cmd, cwd=ctx.worktree, env=ctx.env, timeout=ctx.timeout_s,
                                                  **({"scope": ctx.scope} if ctx.scope is not None else {}))
            out += err
            if timed_out:
                out += "\n[workcard] job timed out; process tree killed"
        except FileNotFoundError as e:
            out, rc = f"[workcard] executable not found: {e}", -1
        ctx.log_path.write_text(out, encoding="utf-8")
        ok, out, values = self.post(ctx, rc, out)
        values.update({"exit_code": rc, "timed_out": timed_out})
        return JobResult(ok and not timed_out, tail(out, 60), self.collect(ctx), values)

    def prepare(self, ctx: JobContext) -> None:
        """Remove stale declared outputs before execution when a runner requires them."""

    def post(self, ctx: JobContext, rc: int, output: str) -> tuple[bool, str, dict]:
        """Interpret the run: (ok, output, metrics). Runners override this to read their reports."""
        return self.ok(rc), output, {}


class ShellRunner(Runner):
    """args: cmd (string), artifacts (globs relative to the worktree, optional), slot (optional)."""
    name = "shell"

    def slot(self, card):
        return card.job.args.get("slot", "job")

    def command(self, ctx):
        if not ctx.args.get("cmd"):
            raise ValueError("this shell job has no args.cmd to run (fix the card: one exact command)")
        return ctx.args["cmd"]

    def collect(self, ctx):
        found = super().collect(ctx)
        for pattern in ctx.args.get("artifacts", []):
            found += [p for p in ctx.worktree.glob(pattern) if p.is_file()]
        return found


class BlenderRunner(Runner):
    """args: file, frames ("1" or "1-240"), output (default artifacts/frame_####), engine, format,
    device (CUDA|OPTIX|HIP|METAL|CPU)."""
    name = "blender"

    def slot(self, card):
        return "gpu" if "gpu" in card.requires.caps else "cpu_heavy"

    def command(self, ctx):
        a = ctx.args
        cmd = [ctx.tools.get("blender", "blender"), "-b", a["file"]]
        if a.get("engine"):
            cmd += ["-E", a["engine"]]
        cmd += ["-o", str(ctx.out_dir / a.get("output", "frame_####"))]
        if a.get("format"):
            cmd += ["-F", a["format"]]
        frames = str(a.get("frames", "1"))
        if "-" in frames:
            start, end = frames.split("-", 1)
            cmd += ["-s", start, "-e", end, "-a"]
        else:
            cmd += ["-f", frames]
        if a.get("device"):
            cmd += ["--", "--cycles-device", a["device"]]
        return cmd


class UnityRunner(Runner):
    """args: mode (tests|build), platform (PlayMode|EditMode), filter, category, method (for build),
    project (path relative to the worktree, default "."), nographics (bool), extra (list of args).
    Team setting [unity] cache_server = "host:port" uses a Unity Accelerator.

    Reports tests_total/passed/failed/skipped from the NUnit XML and log_errors from the Editor log,
    and passes -foremanOut <artifacts> so the Unity package can write screenshots and metrics there."""
    name = "unity"

    def slot(self, card):
        return "cpu_heavy"

    def command(self, ctx):
        a = ctx.args
        cmd = [ctx.tools.get("unity", "Unity"), "-batchmode", "-projectPath",
               str((ctx.worktree / a.get("project", ".")).resolve()),
               "-logFile", str(ctx.out_dir / "unity.log")]
        if a.get("nographics"):
            cmd.append("-nographics")
        if a.get("mode", "tests") == "tests":
            cmd += ["-runTests", "-testPlatform", a.get("platform", "PlayMode"),
                    "-testResults", str(ctx.out_dir / "results.xml")]
            if a.get("filter"):
                cmd += ["-testFilter", a["filter"]]
            if a.get("category"):
                cmd += ["-testCategory", a["category"]]
        else:
            cmd += ["-executeMethod", a["method"], "-quit"]
        if ctx.settings.get("cache_server"):
            cmd += ["-enableCacheServer", "-cacheServerEndpoint", str(ctx.settings["cache_server"]),
                    "-cacheServerEnableDownload", "true", "-cacheServerEnableUpload", "true"]
        cmd += ["-foremanOut", str(ctx.out_dir)]
        for extra in a.get("extra", []):
            cmd += shlex.split(extra)
        return cmd

    def prepare(self, ctx):
        if ctx.args.get("mode", "tests") == "tests":
            (ctx.out_dir / "results.xml").unlink(missing_ok=True)

    def post(self, ctx, rc, output):
        from .. import metrics, testreports
        values, notes = {"exit_code": rc}, []
        report_ok = True
        if ctx.args.get("mode", "tests") == "tests":
            report = testreports.parse(ctx.out_dir / "results.xml")
            report_ok = bool(report and report["format"] == "nunit" and report["valid"]
                             and report["failed_count"] == 0 and report["total"])
            values.update({f"tests_{name}": report[key] if report else None
                           for name, key in (("total", "total"), ("passed", "passed"),
                                             ("failed", "failed_count"), ("skipped", "skipped"))})
            values["report_valid"] = bool(report and report["format"] == "nunit" and report["valid"])
            values["report_error"] = (report["error"] if report else "no test results: missing or unreadable report")
            if not report_ok:
                notes.append("[workcard] " + (values["report_error"] or "test report contains failures, no tests or an unsupported format"))
            notes += [f"[workcard] failed: {name}" for name in (report["failed"] if report else [])[:20]]
        errors, samples, licence = metrics.scan_log(ctx.out_dir / "unity.log")
        values["log_errors"] = errors
        notes += [f"[workcard] log error: {line[:200]}" for line in samples]
        if licence:
            notes.insert(0, "[workcard] Unity licence problem on this machine: activate the editor licence "
                            "(Unity Hub) and run work doctor")
        ok = rc == 0 and not licence and report_ok
        return ok, output + ("\n" + "\n".join(notes) if notes else ""), values


BUILTIN: dict[str, type[Runner]] = {"shell": ShellRunner, "blender": BlenderRunner, "unity": UnityRunner}


def get_runner(name: str) -> Runner:
    cls = BUILTIN.get(name)
    if cls is None:
        for ep in names.entry_points("runners"):
            if ep.name == name:
                cls = ep.load()
                break
    if cls is None:
        raise KeyError(f"unknown job runner {name!r}")
    return cls()

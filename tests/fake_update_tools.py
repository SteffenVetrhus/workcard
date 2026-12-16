"""Stand-ins for what the install script calls (tests/test_update_automatic.py): the installer, `work`, and the
commands that stop and start the background worker. Run as `python fake_update_tools.py <role> <state dir> [args]`.

The "tool folder" is one file, <state>/installed, holding the commit that is installed (no file: no Workcard at all,
as on 2026-11-26 when uv removed the old copy and could not write the new one). <state>/plan.json says how each call of
the installer ends, per commit: 0 installs; a number is that exit code with nothing changed; "wipe" removes the
installed copy and fails; "held" does the same and leaves a process running out of the tool folder, and the installer
keeps failing while that process lives; "wrong" installs another commit than asked. Every call is noted in
<state>/calls.log."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def note(state: Path, line: str) -> None:
    with open(state / "calls.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def installed(state: Path) -> str | None:
    try:
        return (state / "installed").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def alive(pid: int) -> bool:
    import psutil
    try:
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def install(state: Path, commit: str) -> int:
    plan_file = state / "plan.json"
    plan = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.exists() else {}
    steps = plan.get(commit) or []
    step = steps.pop(0) if steps else 0
    plan[commit] = steps
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    home = os.environ.get("FOREMAN_HOME", "")
    locked = bool(home) and os.path.exists(os.path.join(home, "update.lock"))
    seen = ""
    if (state / "sentinel.txt").exists():        # is a folder of the worker's PATH on the PATH this installer got?
        want = (state / "sentinel.txt").read_text(encoding="utf-8").strip().lower()
        seen = f" path={'yes' if want in os.environ.get('PATH', '').lower() else 'no'}"
    note(state, f"install {commit[:7]} step={step} lock={'yes' if locked else 'no'}{seen}")
    denied = "error: failed to remove directory `uv\\tools\\foreman\\Scripts`: access denied (os error 5)"
    holder = state / "holder.pid"
    if holder.exists() and alive(int(holder.read_text())):
        print(denied)
        return 2
    if step == "held":
        # "a script kept starting new work commands": something runs out of the tool folder again
        tool = (state / "tool.txt").read_text(encoding="utf-8").strip()
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", os.path.join(tool, "Scripts", "fm.exe")],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, creationflags=flags)
        holder.write_text(str(p.pid), encoding="utf-8")
        time.sleep(0.5)
        step = "wipe"
    if step == "wipe":
        (state / "installed").unlink(missing_ok=True)
        print(denied)
        return 2
    if step == "wrong":
        (state / "installed").write_text("f" * 40, encoding="utf-8")
        return 0
    if step:
        print(f"error: the installer failed ({step})")
        return int(step)
    (state / "installed").write_text(commit, encoding="utf-8")
    return 0


def fm(state: Path, args: list[str]) -> int:
    home = Path(os.environ.get("FOREMAN_HOME", "."))
    if (home / "update.lock").exists() and not os.environ.get("FOREMAN_UPDATING"):
        print("Workcard is updating on this machine; try again in a minute.", file=sys.stderr)
        note(state, "workcard " + " ".join(args) + " -> 75 (locked)")
        return 75
    have = installed(state)
    note(state, "workcard " + " ".join(args) + f" on={(have or 'nothing')[:7]}")
    if have is None:
        print("ModuleNotFoundError: No module named 'foreman'", file=sys.stderr)
        return 1
    if args[:1] == ["--version"]:
        print(f"workcard 0.1.0 ({have[:7]})")
        return 0
    if args[:2] == ["update", "--check"]:
        expect = args[args.index("--expect-commit") + 1] if "--expect-commit" in args else None
        marker = home / "UPDATE-FAILED"
        if expect and expect != have:
            marker.write_text(f"work update failed: installed commit {have[:7]} is not the expected {expect[:7]}\n", encoding="utf-8")
            print("install check FAILED")
            return 1
        marker.unlink(missing_ok=True)
        print("install check ok")
        return 0
    if args[:2] == ["worker", "install"]:
        locked = (home / "update.lock").exists()
        note(state, f"WORKER STARTED on {have[:7]} lock={'yes' if locked else 'no'}")
    return 0


def main() -> int:
    role, state, rest = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
    if role == "install":
        return install(state, rest[0])
    if role == "workcard":                      # the command the install script runs
        return fm(state, rest)
    if role == "stop":
        note(state, "stop")
        if len(rest) == 1:                       # the survival test: say "stop me now" and give the test time to do it
            Path(rest[0]).write_text("stop", encoding="utf-8")
            time.sleep(4)
        return 0
    if role == "start":
        have = installed(state)
        note(state, f"WORKER STARTED on {(have or 'nothing')[:7]} (start)")
        return 0
    if role == "worker":
        # the background worker, as far as the update is concerned: it starts the install script the way the real
        # one does (update.launch, from_worker) and then lives on until something ends it
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from workcard import update
        real = update.launch_outside_job

        def outside(path, run_=None):
            # noted before the call: the script it starts can reach its stop step, and the test end this worker's
            # job, before WMI reports back (2026-12-12: the line after the call was lost that way on a CI runner)
            note(state, "launching through WMI")
            ok = real(path, run_)
            note(state, f"launched through WMI ok={ok}")
            return ok
        update.launch_outside_job = outside
        while not (state / "go").exists():
            time.sleep(0.1)
        update.launch(Path(rest[0]), False, from_worker=True)
        note(state, "launched")
        time.sleep(120)
        return 0
    return 64


if __name__ == "__main__":
    sys.exit(main())

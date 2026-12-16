"""Small shared helpers: time, file locks, subprocess, glob matching."""
from __future__ import annotations

import fnmatch
import heapq
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def today() -> str:
    return now().strftime("%Y-%m-%d")


def pid_alive(pid: int) -> bool:
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        return True                      # cannot tell: assume alive, never break a live lock


def _lock_holder(path: Path) -> tuple[int | None, str]:
    try:
        token = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None, ""
    pid = token.split(":", 1)[0]
    return (int(pid) if pid.isdigit() else None), token


_HELD: set[str] = set()                 # tokens of file locks this process currently holds
_HELD_MU = threading.Lock()


def _unlink(path: Path, patience: float = 0.0) -> bool:
    """Delete, retrying while Windows reports the file busy (another process briefly has it open,
    e.g. reading the holder token). Returns whether the file is gone."""
    deadline = time.monotonic() + patience
    while True:
        try:
            path.unlink(missing_ok=True)
            return True
        except PermissionError:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.02)


class LockBusy(TimeoutError):
    """A file lock stayed held past the timeout. `pid` is the holder, `who` says what that process is."""

    def __init__(self, path: Path, pid: int | None, waited: float):
        self.path, self.pid, self.waited, self.who = Path(path), pid, waited, describe_pid(pid)
        super().__init__(f"could not acquire lock {path} (held by pid {pid}, {self.who}) after {waited:.0f} s")


def describe_pid(pid: int | None) -> str:
    """What a lock holder is, as a person reads it: `the worker`, `the dashboard`, `another work command (work accept)`."""
    if pid is None:
        return "an unknown process"
    if pid == os.getpid():
        return "this command"
    try:
        import psutil
        args = [str(a) for a in psutil.Process(pid).cmdline()]
    except Exception:
        return f"process {pid}"
    words = [os.path.basename(a).lower() for a in args]
    if "worker" in words:
        return f"the worker (pid {pid})"
    if "dashboard" in words or "serve" in words:
        return f"the dashboard (pid {pid})"
    names = ("workcard", "foreman")             # the package, and its first name (`python -m foreman` still runs)
    fm = next((i for i, w in enumerate(words) if w in ("work", "work.exe", "fm", "fm.exe", *names, *(n + ".exe" for n in names))
               or w == "-m" and i + 1 < len(words) and words[i + 1] in names), None)
    if fm is not None:
        rest = [w for w in words[fm + 1:] if w not in names and not w.startswith("-")][:1]
        return f"another work command (pid {pid}{', fm ' + rest[0] if rest else ''})"
    return f"process {pid} ({words[0] if words else '?'})"


PRIORITY_YIELD_S = 10.0     # how long a process taking a lock steps aside for a person's command that waits for it


def _priority_waiter(marker: Path, token: str) -> bool:
    """A live other process (a person's `work` command) has waited for this lock and asked to go next."""
    pid, held = _lock_holder(marker)
    if not held or held == token or pid is None or pid == os.getpid():
        return False
    try:
        if time.time() - marker.stat().st_mtime > PRIORITY_YIELD_S:
            return False
    except OSError:
        return False
    return pid_alive(pid)


@contextmanager
def file_lock(path: Path, timeout: float = 60.0, stale_after: float = 6 * 3600, on_wait=None,
              notice_after: float = 2.0, notice_every: float = 15.0, priority: bool = False):
    """Cross-process lock using O_EXCL. A lock is only broken when its holder is gone: another
    process that no longer runs, or this process without holding it (a release that failed); or
    after `stale_after` as a last resort. We only ever delete a lock we hold or that is stale.

    On Windows a lock file can be momentarily busy (open by a reader, or pending deletion); that
    is treated as "held, try again", never as an error.

    `on_wait(pid, waited_s)` is called once the wait passes `notice_after` seconds and then every `notice_every`, so
    a person's command never waits in silence. `priority`: after that first notice, leave a `<lock>.next` marker;
    every other process steps aside for it (at most PRIORITY_YIELD_S), so a busy worker that takes the lock again
    and again cannot starve a person's command until it times out. A timeout raises LockBusy, naming the holder."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}:{uuid.uuid4().hex}"
    marker = path.with_name(path.name + ".next")
    started = time.monotonic()
    deadline = started + timeout
    next_notice = started + notice_after
    marked = False
    try:
        while True:
            if not marked and _priority_waiter(marker, token):
                if time.monotonic() > deadline:
                    raise LockBusy(path, _lock_holder(marker)[0], time.monotonic() - started)
                time.sleep(0.05)                       # a person's command waited for this lock: it goes first
                continue
            with _HELD_MU:                 # registered BEFORE the file exists: a thread that reads our token
                _HELD.add(token)           # must never mistake a lock being taken for an orphaned one
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, token.encode())
                os.close(fd)
                break
            except (FileExistsError, PermissionError):
                with _HELD_MU:
                    _HELD.discard(token)
                pid, held = _lock_holder(path)
                try:
                    age = time.time() - path.stat().st_mtime
                except OSError:
                    time.sleep(0.02)
                    continue
                with _HELD_MU:
                    ours_but_orphaned = pid == os.getpid() and held and held not in _HELD
                if (pid is not None and pid != os.getpid() and not pid_alive(pid)) or ours_but_orphaned or age > stale_after:
                    if _lock_holder(path)[1] == held:
                        _unlink(path)
                    continue
                t = time.monotonic()
                if t > deadline:
                    raise LockBusy(path, pid, t - started)
                if t >= next_notice:
                    next_notice = t + notice_every
                    if priority and not marked and pid != os.getpid() and not _priority_waiter(marker, token):
                        try:
                            marker.write_text(token, encoding="utf-8")
                            marked = True
                        except OSError:
                            pass
                    if on_wait is not None:
                        try:
                            on_wait(pid, t - started)
                        except Exception:
                            pass
                time.sleep(0.05)
    finally:
        if marked and _lock_holder(marker)[1] == token:
            _unlink(marker, patience=1)
    try:
        yield
    finally:
        # Delete first, unregister after: while the file names our token, the token is registered,
        # so no other thread can mistake a lock that is still held (or being released) for an orphan.
        if _lock_holder(path)[1] == token:
            _unlink(path, patience=10)          # if this still fails, waiters see it as orphaned
        with _HELD_MU:
            _HELD.discard(token)


@contextmanager
def slow_step(say, text: str, after: float = 2.0):
    """Tell a person what a step waits for (`say(text)`) once it has taken `after` seconds, so a command never sits
    silent on a slow network call. Quick steps print nothing. `say=None` is silent."""
    if say is None:
        yield
        return
    timer = threading.Timer(after, lambda: _say_safely(say, text))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _say_safely(say, text: str) -> None:
    try:
        say(text)
    except Exception:
        pass


class QueueLock:
    """Orders the threads of one process in front of a shared file lock, so they queue instead of polling
    against each other and timing out. Lower priority numbers go first; equal priorities are first come,
    first served. Waiting here has no timeout: every holder's git calls have their own."""

    def __init__(self):
        self._cv = threading.Condition()
        self._waiting: list[tuple[int, int]] = []
        self._held = False
        self._seq = itertools.count()

    @contextmanager
    def hold(self, priority: int = 1):
        me = (priority, next(self._seq))
        with self._cv:
            heapq.heappush(self._waiting, me)
            while self._held or self._waiting[0] != me:
                self._cv.wait()
            heapq.heappop(self._waiting)
            self._held = True
        try:
            yield
        finally:
            with self._cv:
                self._held = False
                self._cv.notify_all()


_QUEUES: dict[str, QueueLock] = {}
_QUEUES_MU = threading.Lock()


def queue_lock(path: Path) -> QueueLock:
    """The one QueueLock of this process for a lock file."""
    with _QUEUES_MU:
        return _QUEUES.setdefault(os.path.abspath(str(path)), QueueLock())


class InstanceLock:
    """Held for a whole process lifetime (e.g. one worker per FOREMAN_HOME)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.token = f"{os.getpid()}:{uuid.uuid4().hex}"

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, self.token.encode())
                os.close(fd)
                return
            except FileExistsError:
                pid, _ = _lock_holder(self.path)
                if pid is not None and pid_alive(pid) and pid != os.getpid():
                    raise RuntimeError(f"another worker (pid {pid}) is already running with this home")
                _unlink(self.path, patience=2)
        raise RuntimeError(f"could not take {self.path}")

    def release(self) -> None:
        if _lock_holder(self.path)[1] == self.token:
            _unlink(self.path, patience=5)


# Never let git or the credential manager wait for a human in a headless daemon.
NON_INTERACTIVE = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GH_PROMPT_DISABLED": "1"}


class CommandError(subprocess.CalledProcessError):
    def __str__(self):
        detail = (self.stderr or self.stdout or "").strip()
        return f"`{' '.join(map(str, self.cmd[:3]))}` exited {self.returncode}" + (f": {tail(detail, 8)}" if detail else "")


def kill_tree(proc) -> None:
    """Kill a process and the descendants that can still be found through it. Prefer a ProcessTree: Windows
    keeps no link to a descendant once the process in between has exited."""
    try:
        import psutil
        parent = psutil.Process(proc.pid)
        for child in parent.children(recursive=True):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        parent.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


RUN_MARK_ENV = "WORKCARD_RUN_MARK"    # set on every process a run starts: "<home>|<run id>" (and FOREMAN_RUN_MARK)


def run_mark(home, run_id: str) -> str:
    return f"{Path(home).resolve()}|{run_id}"


def kill_marked(match, skip=lambda mark: False) -> list[str]:
    """Kill every process whose environment carries a run mark that `match(mark)` accepts (and `skip` does not), with
    its descendants. A process inherits the mark from whatever started it, so this finds what a run left behind even
    after the process in between exited: a Unity editor of a crashed run kept a laptop at 100% CPU with no claim.
    Returns "name (pid)" of each killed process."""
    try:
        import psutil
    except ImportError:
        return []
    me, killed = os.getpid(), []
    for p in psutil.process_iter(["name"]):
        if p.pid == me:
            continue
        try:
            env = p.environ()
            mark = env.get(RUN_MARK_ENV) or env.get("FOREMAN_RUN_MARK")    # a process started before the rename
        except (psutil.Error, OSError):
            continue
        if not mark or not match(mark) or skip(mark):
            continue
        try:
            for child in p.children(recursive=True):
                try:
                    child.kill()
                except psutil.Error:
                    pass
            p.kill()
            killed.append(f"{p.info.get('name') or '?'} ({p.pid})")
        except psutil.Error:
            continue
    return killed


class RunStopped(Exception):
    """The run was stopped (released, cancelled, lease lost) while it was waiting to start something."""


class _WindowsJob:
    """A Windows job object: every process started inside it stays inside, whatever exits in between, and one
    call ends them all. While armed, the job also dies with this process, so a crashed worker leaves no builds
    behind. Raises OSError when the job cannot be made; the caller then falls back to walking the tree."""
    KILL_ON_JOB_CLOSE = 0x2000
    EXTENDED_LIMIT_INFORMATION = 9
    SET_QUOTA, TERMINATE = 0x0100, 0x0001

    def __init__(self, pid: int):
        import ctypes
        from ctypes import wintypes as w

        class Basic(ctypes.Structure):
            _fields_ = [("user_time", ctypes.c_int64), ("job_user_time", ctypes.c_int64), ("flags", w.DWORD),
                        ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t), ("processes", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

        self._ctypes, self._extended = ctypes, Extended
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = w.HANDLE
        k.CreateJobObjectW.argtypes = (w.LPVOID, w.LPCWSTR)
        k.OpenProcess.restype = w.HANDLE
        k.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        k.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
        k.SetInformationJobObject.argtypes = (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
        k.TerminateJobObject.argtypes = (w.HANDLE, w.UINT)
        k.CloseHandle.argtypes = (w.HANDLE,)
        self._k = k
        self.handle = k.CreateJobObjectW(None, None)      # not inheritable: children must not keep it open
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self._set_flags(self.KILL_ON_JOB_CLOSE)
            process = k.OpenProcess(self.SET_QUOTA | self.TERMINATE, False, pid)
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not k.AssignProcessToJobObject(self.handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                k.CloseHandle(process)
        except OSError:
            k.CloseHandle(self.handle)
            self.handle = None
            raise

    def _set_flags(self, flags: int) -> None:
        info = self._extended()
        info.basic.flags = flags
        if not self._k.SetInformationJobObject(self.handle, self.EXTENDED_LIMIT_INFORMATION,
                                               self._ctypes.byref(info), self._ctypes.sizeof(info)):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def terminate(self) -> None:
        if self.handle:
            self._k.TerminateJobObject(self.handle, 1)

    def close(self, leave_running: bool = False) -> None:
        """Let go of the job. With leave_running, whatever is still in it keeps running."""
        if not self.handle:
            return
        if leave_running:
            try:
                self._set_flags(0)
            except OSError:
                pass
        self._k.CloseHandle(self.handle)
        self.handle = None


class ProcessTree:
    """One launched process and everything it starts. On Windows a job object keeps track, so a descendant is
    found even after the process in between exited (a shell, `Start-Process`, a launcher); on POSIX the
    process group does the same (popen_flags gives each command its own session)."""

    def __init__(self, proc):
        self.proc = proc
        self.job = None
        if os.name == "nt":
            try:
                self.job = _WindowsJob(proc.pid)
            except OSError:
                self.job = None                 # kill() still walks the tree

    def kill(self) -> None:
        found = []
        try:
            import psutil
            found = psutil.Process(self.proc.pid).children(recursive=True)
        except Exception:
            pass
        if self.job:
            try:
                self.job.terminate()
            except OSError:
                pass
        elif os.name != "nt":
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (OSError, AttributeError):
                pass
        for p in found:
            try:
                p.kill()
            except Exception:
                pass
        kill_tree(self.proc)

    def close(self) -> None:
        """The command finished by itself. Anything it left running is left alone (a build server, the licensing
        client): only a stop or a timeout kills, and those already ran kill()."""
        if self.job:
            self.job.close(leave_running=True)


class ProcessScope:
    """Every process running for one task run, so stopping the run reaches whatever stage it is in: the agent,
    a job, a generate step or an acceptance check. Once stopped, a process that still starts is killed at once."""

    def __init__(self):
        self._mu = threading.Lock()
        self._trees: list[ProcessTree] = []
        self.stopped = False

    def adopt(self, proc) -> ProcessTree:
        tree = ProcessTree(proc)
        with self._mu:
            self._trees.append(tree)
            stopped = self.stopped
        if stopped:
            tree.kill()
        return tree

    def forget(self, tree: ProcessTree) -> None:
        with self._mu:
            if tree in self._trees:
                self._trees.remove(tree)
        tree.close()

    def kill_all(self) -> None:
        with self._mu:
            trees = list(self._trees)
        for t in trees:
            t.kill()

    def stop(self) -> None:
        with self._mu:
            self.stopped = True
        self.kill_all()


def popen_flags() -> dict:
    """Own process group (so a timeout can kill the tree) and, on Windows, no console window:
    a background worker must not flash a window for every git or agent process."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


STOPPED_NOTE = "[workcard] the run was stopped; its process tree was killed\n"


def run_process(cmd, cwd=None, env: dict | None = None, timeout: float | None = None,
                input: str | None = None, scope: ProcessScope | None = None) -> tuple[int | None, str, str, bool]:
    """Run a command (str = through the shell) with output in temp files, stdin closed, and the
    whole process tree killed on timeout. Returns (returncode, stdout, stderr, timed_out).
    With a scope, stopping the scope kills the command's whole tree too; the returncode is then None."""
    if scope is not None and scope.stopped:
        return None, "", STOPPED_NOTE, False
    shell = isinstance(cmd, str)
    if not shell:
        cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=out, stderr=err,
                                stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                                **popen_flags())
        tree = scope.adopt(proc) if scope is not None else None
        if input is not None:
            try:
                proc.stdin.write(input.encode("utf-8"))
                proc.stdin.close()
            except OSError:
                pass
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            tree.kill() if tree is not None else kill_tree(proc)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        finally:
            if tree is not None:
                scope.forget(tree)
        out.seek(0)
        err.seek(0)
        decode = lambda f: f.read().decode("utf-8", errors="replace")
        stdout, stderr = decode(out), decode(err)
        if scope is not None and scope.stopped and not timed_out:
            return None, stdout, stderr + STOPPED_NOTE, False
        return (None if timed_out else proc.returncode), stdout, stderr, timed_out


def run(cmd: list[str], cwd: Path | str | None = None, check: bool = True,
        input: str | None = None, env: dict | None = None, timeout: float | None = None
        ) -> subprocess.CompletedProcess:
    env = {**(env if env is not None else os.environ), **NON_INTERACTIVE}
    rc, out, err, timed_out = run_process(list(cmd), cwd=cwd, env=env, timeout=timeout, input=input)
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, out, err)
    if check and rc != 0:
        raise CommandError(rc, cmd, out, err)
    return subprocess.CompletedProcess(cmd, rc, out, err)


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _spellings(pattern: str) -> set[str]:
    """A glob and what it also means with each `**/` standing for no folder at all: `**/Migrations/**` is also
    `Migrations/**`, and `a/**/b` is also `a/b`. fnmatch needs the slash a `**/` carries, so without these a `**/x`
    pattern missed `x` at the top of the repository (2026-12-13: `high_risk = ["**/Migrations/**"]` did not cover
    `Migrations/001.sql`, and a lead could add that path to a card's scope)."""
    out, todo = set(), [pattern.replace("\\", "/")]
    while todo:
        p = todo.pop()
        if p in out:
            continue
        out.add(p)
        if p.startswith("**/"):
            todo.append(p[3:])
        i = p.find("/**/")
        while i >= 0:
            todo.append(p[:i] + "/" + p[i + 4:])
            i = p.find("/**/", i + 1)
    return out


def match_any(rel_path: str, patterns: list[str]) -> bool:
    rel_path = rel_path.replace("\\", "/")
    while rel_path.startswith("./"):
        rel_path = rel_path[2:]
    return any(fnmatch.fnmatch(rel_path, p) or fnmatch.fnmatch(rel_path, p.rstrip("/*") + "/*")
               or rel_path == p.rstrip("/*") for pattern in patterns for p in _spellings(pattern))


def static_prefix(pattern: str) -> str:
    """'src/auth/**' -> 'src/auth/'. Used to decide whether two scopes might overlap."""
    out = []
    for part in pattern.replace("\\", "/").split("/"):
        if any(c in part for c in "*?["):
            break
        out.append(part)
    return "/".join(out)



def _literal_start(pattern: str) -> str:
    """The characters every path matching `pattern` starts with: 'docs/handoff/env-kit/741-*' -> 'docs/handoff/env-kit/741-'."""
    out = []
    for c in pattern.replace("\\", "/"):
        if c in "*?[":
            break
        out.append(c)
    return "".join(out)


_EXT = re.compile(r"[^/*?\[\]]*\*[^/*?\[\]]*\.([A-Za-z0-9_]+)")


def _extension(pattern: str) -> str | None:
    """The file extension every path matching `pattern` must have, or None when it is open: `**/*.png` -> png,
    `Tex_*.tga` -> tga; `a/**`, `*.p?g` and a literal `a/b.md` -> None (a literal can name a folder)."""
    last = pattern.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    m = _EXT.fullmatch(last)
    return m.group(1).lower() if m else None


def scopes_overlap(a: list[str], b: list[str]) -> bool:
    """Conservative: two patterns may overlap when one's literal path prefix is a prefix of the other's,
    compared by whole path segments (so `src/**` and `src2/**`, or `UI/**` and `UIKit/**`, do not), unless both
    fix a different file extension (`Art/**/*.png` and `Art/**/*.md` cannot share a file)."""
    for pa in a:
        for pb in b:
            ea, eb = _extension(pa), _extension(pb)
            if ea and eb and ea != eb:
                continue
            x, y = static_prefix(pa).split("/"), static_prefix(pb).split("/")
            if x == [""] or y == [""]:
                return True
            n = min(len(x), len(y))
            if x[:n] == y[:n]:
                # 2026-11-08: ...but a wildcard inside the LAST segment still fixes a literal start: `docs/handoff/env-kit/741-*`
                # and `docs/handoff/env-kit/rock-3-*` share a directory yet no file, and every art card's per-card handoff
                # glob held the whole board behind whichever art card was running. Two patterns whose literal starts do not
                # begin one another cannot match the same path.
                la, lb = _literal_start(pa), _literal_start(pb)
                if la.startswith(lb) or lb.startswith(la):
                    return True
    return False


def tail(text: str, lines: int = 40) -> str:
    return "\n".join(text.splitlines()[-lines:])


# Lines that say what failed, in the test runners and compilers Workcard drives (pytest, NUnit/Unity, dotnet, jest,
# node, Python tracebacks, C# compilers). A warning is not a failure.
FAILURE_MARK = re.compile(
    r"(\bFAIL(ED|URE)?\b|\bfailed\b|\bError\b|\berror (CS|TS|MSB)\d+|\bAssert(ion)?(Error|Exception)?\b|Traceback|"
    r"Exception:|\bExpected\b|\bBut was\b|✖|✗|^E\s{2,}|Failed\s*:|Failed tests?:|panicked at)", re.M)
NOT_FAILURE = re.compile(r"\b(0 failed|failed: 0|Failed: 0|0 errors?|warning)\b", re.I)


def excerpt(text: str, lines: int = 40, context: int = 2) -> str:
    """The lines that explain a failure, within `lines`: windows around failure markers first, then the last few
    lines (the runner's summary), with `… N lines …` where output was left out. Plain tail when nothing matches.
    2026-11-08: Unity and dotnet print the failing test early and pages of warnings after it, so a tail kept the
    warnings and lost the failure."""
    rows = text.splitlines()
    if len(rows) <= lines:
        return "\n".join(rows)
    hits = [i for i, l in enumerate(rows) if FAILURE_MARK.search(l) and not NOT_FAILURE.search(l)]
    if not hits:
        return "\n".join(rows[-lines:])
    keep_tail = max(4, lines // 4)
    budget = lines - keep_tail
    keep: set[int] = set()
    for i in hits:
        window = set(range(max(0, i - context), min(len(rows), i + context + 1)))
        if len(keep | window) > budget:
            break
        keep |= window
    keep |= set(range(len(rows) - keep_tail, len(rows)))
    out, prev = [], -1
    for i in sorted(keep):
        if i > prev + 1:
            out.append(f"… {i - prev - 1} lines …")
        out.append(rows[i])
        prev = i
    return "\n".join(out)

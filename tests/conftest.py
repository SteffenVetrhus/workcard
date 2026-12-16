import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from workcard.config import Config, RepoCfg

FAKE_AGENT = str(Path(__file__).with_name("fake_agent.py"))


def git_bash() -> str | None:
    """A bash that reads Windows paths: Git's own bash on Windows, never the WSL launcher (System32\\bash.exe, which
    a bare "bash" finds first there); plain bash elsewhere. None when there is none."""
    import shutil
    if sys.platform != "win32":
        return shutil.which("bash")
    git_exe = shutil.which("git")
    if not git_exe:
        return None
    for up in (1, 2):                     # Git\cmd\git.exe or Git\mingw64\bin\git.exe -> Git\usr\bin\bash.exe
        cand = Path(git_exe).resolve().parents[up] / "usr" / "bin" / "bash.exe"
        if cand.exists():
            return str(cand)
    return None


def record_sleeps(monkeypatch) -> list:
    """time.sleep calls of this test, recorded instead of slept: those of the calling thread and of every thread
    started from now on (a worker's run thread, for one). Threads already running, such as a dashboard or worker an
    earlier test left in this process, sleep for real: patching sleep for every thread recorded their naps too
    (2026-12-12: an extra 0.05 s from a file-lock wait failed a rate-limit test on CI) and made them spin."""
    import threading
    import time
    real, slept = time.sleep, []
    me = threading.current_thread()
    before = {t for t in threading.enumerate() if t is not me}       # the thread objects, not their reusable idents

    def sleep(seconds):
        if threading.current_thread() in before:
            real(seconds)
        else:
            slept.append(seconds)
    monkeypatch.setattr(time, "sleep", sleep)
    return slept


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def bare_repo(path: Path, seed: dict | None = None) -> str:
    git("init", "-q", "--bare", "-b", "main", str(path))
    if seed is not None:
        work = path.with_name(path.name + "-seed")
        git("clone", "-q", str(path), str(work))
        for name, text in seed.items():
            (work / name).write_text(text)
        git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed", cwd=work)
        git("push", "-q", "origin", "HEAD:main", cwd=work)
    return str(path)


# 2026-11-09: slow integration runs left fake agents, workers and their children running (about 60 python.exe after a
# few `--slow` runs), and the laptop's Workcard worker stopped taking work for lack of RAM. Every process a test session
# starts inherits this marker; when the session ends, whatever still carries it is stopped. The marker is unique per
# session, so another session's tests (or a real Workcard) are never touched. xdist workers inherit the controller's.
SESSION_MARK = "FOREMAN_TEST_SESSION"


def pytest_configure(config):
    # Issue 108: the tool table now includes what is installed on this machine. The suite must not depend on whether
    # the machine running it has Blender or Unity; the tests of detection itself turn it back on.
    # The tests set the variables by their first names (FOREMAN_HOME, FOREMAN_USER, ...), which the tool still reads,
    # but a WORKCARD_ one is read first: one left in the shell (a real WORKCARD_HOME) must never reach a test.
    for key in [k for k in os.environ if k.startswith("WORKCARD_")]:
        del os.environ[key]
    os.environ.setdefault("WORKCARD_NO_TOOL_DETECT", "1")      # detect.NO_DETECT_ENV
    # The controller always takes a fresh mark: a session started from inside another marked process (a test that runs
    # pytest) must never share, and so kill, the outer session's processes. xdist workers keep the controller's.
    if not hasattr(config, "workerinput"):
        os.environ[SESSION_MARK] = uuid.uuid4().hex


def leftover_processes(mark: str) -> list:
    import psutil
    me = psutil.Process()
    spare = {me.pid} | {a.pid for a in me.parents()}        # never this process or anything that started it
    out = []
    for p in psutil.process_iter(["pid"]):
        if p.info["pid"] in spare:
            continue
        try:
            if p.environ().get(SESSION_MARK) == mark:
                out.append(p)
        except (psutil.Error, OSError):
            continue
    return out


@pytest.fixture(autouse=True)
def _no_real_registry_webhook(monkeypatch):
    """2026-11-26: the webhook variable is now also read from the Windows registry (notify._registry_env), and this
    machine's registry holds the team's real one. No test may find it: a test that needs a registry value sets its
    own stand-in over this."""
    import workcard.notify
    monkeypatch.setattr(workcard.notify, "_registry_env", lambda name: None)


@pytest.fixture(autouse=True)
def _no_real_github_login(monkeypatch):
    """2026-11-27: people.whoami asks `gh api user` who is at this machine, and this machine is logged in as the real
    owner. No test may find that login (or a FOREMAN_USER from the shell): a test that needs a person sets
    FOREMAN_USER itself, or replaces people._gh_login."""
    import workcard.people
    monkeypatch.setattr(workcard.people, "_gh_login", lambda: None)
    monkeypatch.delenv("FOREMAN_USER", raising=False)
    workcard.people._memo.clear()


def pytest_unconfigure(config):
    if hasattr(config, "workerinput"):          # an xdist worker: the controller cleans up once every worker is done
        return
    mark = os.environ.get(SESSION_MARK)
    if not mark:
        return
    import psutil
    left = leftover_processes(mark)
    for p in left:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(left, timeout=10)
    if left:
        print(f"conftest: stopped {len(left)} process(es) the tests left running")


def pytest_addoption(parser):
    parser.addoption("--slow", action="store_true",
                     help="also run the multi-laptop integration tests (real git; minutes on Windows)")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--slow"):
        return
    skip = pytest.mark.skip(reason="integration test: run with --slow")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)


class Env:
    """A control repo, a code repo and a file queue shared by any number of simulated laptops.
    The git repos are created on first use: every git process costs ~0.5s on Windows."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.qdir = tmp_path / "queue"
        self._control = self._code = None

    @property
    def control(self) -> str:
        self._control = self._control or bare_repo(self.tmp / "control.git")
        return self._control

    @property
    def code(self) -> str:
        self._code = self._code or bare_repo(self.tmp / "app.git", {"README.md": "app\n"})
        return self._code

    def make_cfg(self, host: str, **kw) -> Config:
        cfg = Config(home=self.tmp / host, host=host, vendors=["fake"],
                     adapters={"fake": {"kind": "generic", "command": sys.executable, "args": [FAKE_AGENT]}},
                     control_url=self.control, queue_backend="file", queue_path=str(self.qdir),
                     repos=[RepoCfg("acme/app", url=self.code)], poll_seconds=0, heartbeat_seconds=60,
                     max_cpu_percent=101, min_free_ram_gb=0, keep_failed_worktrees=False)
        for k, v in kw.items():
            setattr(cfg, k, v)
        return cfg

    def __getitem__(self, name):
        return getattr(self, name)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)

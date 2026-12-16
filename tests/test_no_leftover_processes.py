"""The session marker reaches child processes, and a process carrying it is found for clean-up."""
import os
import subprocess
import sys
import time

import pytest

from tests.conftest import SESSION_MARK, leftover_processes


def test_children_carry_the_session_mark_and_are_found():
    mark = os.environ[SESSION_MARK]
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        for _ in range(50):
            if any(x.pid == p.pid for x in leftover_processes(mark)):
                break
            time.sleep(0.1)
        assert any(x.pid == p.pid for x in leftover_processes(mark))
    finally:
        p.kill()
        p.wait()


def test_a_process_from_another_session_is_left_alone():
    env = {**os.environ, SESSION_MARK: "someone-else"}
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)
    try:
        time.sleep(1)
        assert not any(x.pid == p.pid for x in leftover_processes(os.environ[SESSION_MARK]))
    finally:
        p.kill()
        p.wait()


def test_nested_probe_prints_its_mark():
    """Helper for the nested-session test below; only runs when that test starts it."""
    if not os.environ.get("FM_NESTED_PROBE"):
        pytest.skip("started only by test_a_nested_session_never_kills_the_outer_one")
    print("INNER", os.environ[SESSION_MARK])


def test_a_nested_session_never_kills_the_outer_one():
    """A pytest run started from inside this session gets its own mark, and its clean-up spares this session."""
    outer = os.environ[SESSION_MARK]
    sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:xdist", "-p", "no:cacheprovider",
                              "tests/test_no_leftover_processes.py::test_nested_probe_prints_its_mark"],
                             cwd=root, capture_output=True, text=True, timeout=120,
                             env={**os.environ, "FM_NESTED_PROBE": "1"})
        assert "1 passed" in out.stdout, out.stdout + out.stderr
        assert "INNER " in out.stdout and outer not in out.stdout      # the inner session minted its own mark
        assert sibling.poll() is None                                  # and left the outer session's process alone
    finally:
        sibling.kill()
        sibling.wait()

"""Stand-in for `claude --cloud`: like a cloud session, it clones the current directory's remote at the
current branch, does the task in its own checkout, pushes, and the starting command returns at once.

Behaviour from the brief's goal: "write <path>" writes the file; "stall" pushes work but no done line;
"give up" pushes with the blocked line; "elsewhere" pushes to a branch of its own instead."""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def git(*a, cwd):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


here = Path.cwd()
branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=here)
remote = git("remote", "get-url", "origin", cwd=here)
work = Path(tempfile.mkdtemp()) / "session"
git("clone", "-q", "-b", branch, remote, str(work), cwd=here)
brief = (work / ".foreman-task.md").read_text(encoding="utf-8")
run_id = re.search(r"Foreman-Done: (\S+)`", brief).group(1)
goal = re.search(r'"goal": "([^"]+)"', brief) or re.search(r"goal: (.+)", brief)
goal = goal.group(1) if goal else ""
print("Created cloud session: https://claude.ai/code/session_FAKE123", flush=True)
if m := re.search(r"write (\S+)", goal):
    (work / m.group(1)).parent.mkdir(parents=True, exist_ok=True)
    (work / m.group(1)).write_text("from the cloud\n")
cfg = ["-c", "user.name=cloud", "-c", "user.email=cloud@example.com"]
git(*cfg, "add", "-A", cwd=work)
if "stall" in goal:
    msg = "work in progress"
elif "give up" in goal:
    msg = f"partial work\n\nThe engine API is missing.\n\nForeman-Blocked: {run_id}"
else:
    msg = f"did the task\n\nWrote the file the goal asked for.\n\nForeman-Done: {run_id}"
git(*cfg, "commit", "-q", "--allow-empty", "-m", msg, cwd=work)
target = os.environ.get("FAKE_CLOUD_TARGET") or ("claude/own-branch-x1" if "elsewhere" in goal else branch)
git("push", "-q", "origin", f"HEAD:refs/heads/{target}", cwd=work)
sys.exit(int(os.environ.get("FAKE_CLOUD_EXIT", "0")))

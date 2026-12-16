"""Stand-in for a vendor CLI in tests: reads the prompt on stdin, obeys simple goal verbs.

Options (adapter args): --started <file> touches a file once running; --hold <file> waits until
that file exists before finishing (simulates an agent still working while its worker is offline);
--tag <text> is written into the produced file so tests can tell runs apart."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.stdin.read()
card = json.loads(Path(os.environ["FOREMAN_RUN_DIR"], "card.json").read_text())["card"]
goal = card["goal"]
opts = dict(zip(sys.argv[1::2], sys.argv[2::2]))


def fm(*args):
    subprocess.run([sys.executable, "-m", "workcard", *args], check=True)


if opts.get("--started"):
    Path(opts["--started"]).write_text(os.getcwd())
if opts.get("--hold"):
    deadline = time.time() + 600
    while not Path(opts["--hold"]).exists() and time.time() < deadline:
        time.sleep(0.2)
if m := re.search(r"sleep (\d+)", goal):
    time.sleep(int(m.group(1)))
if m := re.search(r"write (\S+)", goal):
    Path(m.group(1)).parent.mkdir(parents=True, exist_ok=True)
    Path(m.group(1)).write_text(f"ok {opts.get('--tag', '')}\n")
if "refused" in goal:                     # what Claude Code reports when the allowlist refused its commands
    print(json.dumps({"type": "result", "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "dotnet build"}}]}))
fm("note", "found something out of scope")
fm("checkpoint", "wrote the file")
fm("done", "--summary", f"did: {goal}")

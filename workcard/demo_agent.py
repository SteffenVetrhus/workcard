"""Stand-in agent used by `work demo`: follows the protocol without calling any model.
It reads the prompt on stdin and handles goals of the form "write <path>"."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.stdin.read()
card = json.loads(Path(os.environ.get("WORKCARD_RUN_DIR") or os.environ["FOREMAN_RUN_DIR"], "card.json").read_text())["card"]
m = re.search(r"write (\S+)", card["goal"])
if m:
    Path(m.group(1)).parent.mkdir(parents=True, exist_ok=True)
    Path(m.group(1)).write_text(f"done by the demo agent: {card['goal']}\n")


def fm(*args):
    subprocess.run([sys.executable, "-m", "workcard", *args], check=True, capture_output=True)


fm("checkpoint", "work complete")
fm("done", "--summary", f"Demo agent completed: {card['goal']}")

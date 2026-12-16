"""Stand-in pieces for `work demo milestone`: an agent, a check and a packaging step. No model involved.

    python demo_ui.py agent     reads the prompt on stdin and does the card's work
    python demo_ui.py check     the integrator's acceptance check
    python demo_ui.py package   the packaging job: writes a "build" artifact naming the exact commit
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def fm(*args):
    subprocess.run([sys.executable, "-m", "workcard", *args], check=True, capture_output=True)


def agent():
    prompt = sys.stdin.read()
    card = json.loads(Path(os.environ.get("WORKCARD_RUN_DIR") or os.environ["FOREMAN_RUN_DIR"], "card.json").read_text())["card"]
    goal = card["goal"]
    ui = Path("ui")
    ui.mkdir(exist_ok=True)
    if goal.startswith("integrate"):
        screens = sorted(p.stem for p in ui.glob("*.txt") if p.name != "index.txt")
        # The first attempt has a real defect that the check catches. A later attempt has been shown
        # exactly what failed ("Previous attempt failed" in its prompt) and fixes only that.
        focus = "ok" if "Previous attempt failed" in prompt else "stolen by Mail"
        (ui / "index.txt").write_text("screens: " + ", ".join(screens) + f"\nfocus: {focus}\n")
    else:
        m = re.search(r"write (\S+)", goal)
        if m:
            Path(m.group(1)).parent.mkdir(parents=True, exist_ok=True)
            Path(m.group(1)).write_text(f"done by the demo agent: {goal}\n")
    fm("checkpoint", "work complete")
    fm("done", "--summary", f"Demo agent completed: {goal}")


def check():
    index = Path("ui/index.txt")
    text = index.read_text() if index.exists() else ""
    problems = [f"ui/index.txt does not list {s}" for s in ("character_select", "settings") if s not in text]
    if "focus: ok" not in text:
        line = next((l for l in text.splitlines() if l.startswith("focus")), "no focus line")
        problems.append(f"Mail steals focus ({line})")
    print("\n".join(problems) or "ui/index.txt lists both screens and focus is correct")
    sys.exit(1 if problems else 0)


def package():
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    files = sorted(str(p).replace("\\", "/") for p in Path("ui").glob("*.txt"))
    out = Path(".foreman/artifacts")
    out.mkdir(parents=True, exist_ok=True)
    (out / "northwind-demo-build.txt").write_text(f"Northwind demo build\ncommit {sha}\n" + "\n".join(files) + "\n")


if __name__ == "__main__":
    {"agent": agent, "check": check, "package": package}[sys.argv[1]]()

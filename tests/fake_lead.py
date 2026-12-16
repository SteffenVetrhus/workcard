"""Stand-in team lead: reads its review brief on stdin and gives the verdict named in FAKE_LEAD
(pass | defect | edit: changes a file, which voids the review | silent: no verdict)."""
import os
import subprocess
import sys
from pathlib import Path

brief = sys.stdin.read()
mode = os.environ.get("FAKE_LEAD", "pass")
Path(os.environ["FOREMAN_RUN_DIR"], "brief.txt").write_text(brief, encoding="utf-8")
if mode == "edit":
    Path("tampered.txt").write_text("a lead must not edit\n")
if mode in ("pass", "edit"):
    subprocess.run([sys.executable, "-m", "workcard", "verdict", "pass", "--note", "Does what the goal says; checks cover it."], check=True)
elif mode == "defect":
    subprocess.run([sys.executable, "-m", "workcard", "verdict", "defect", "--note", "The quest giver has no dialogue line."], check=True)

"""Stand-in team lead for triage and review: FAKE_TRIAGE = retry | split | escalate | edit | amend; reviews pass.
For amend, FAKE_AMEND holds the extra options as a JSON list (["--replace-check", "old", "new", "--add-scope", "p"])."""
import json
import os
import subprocess
import sys
from pathlib import Path

brief = sys.stdin.read()
Path(os.environ["FOREMAN_RUN_DIR"], "brief.txt").write_text(brief, encoding="utf-8")
fm = [sys.executable, "-m", "workcard"]
if "work triage" in brief:
    mode = os.environ.get("FAKE_TRIAGE", "retry")
    if mode == "edit":
        Path("tampered.txt").write_text("x\n")
        mode = "retry"
    extra = json.loads(os.environ.get("FAKE_AMEND") or "[]") if mode == "amend" else []
    subprocess.run(fm + ["triage", mode, "--note", f"LEAD-{mode.upper()}: the check expects quests/b.txt, write that file.",
                         *extra], check=True)
else:
    subprocess.run(fm + ["verdict", "pass", "--note", "fine"], check=True)

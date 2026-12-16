"""Stand-in automatic director: reads its brief on stdin and decides as FAKE_DIRECTOR says, a JSON list of the
arguments of `work director` (["retry", "--note", "..."]). FAKE_DIRECTOR=edit changes a file (a void turn) and then
retries; FAKE_DIRECTOR=silent decides nothing. Every brief is counted in <run dir>/../director-briefs.txt."""
import json
import os
import subprocess
import sys
from pathlib import Path

brief = sys.stdin.read()
Path(os.environ["FOREMAN_RUN_DIR"], "brief.txt").write_text(brief, encoding="utf-8")
mode = os.environ.get("FAKE_DIRECTOR", "silent")
if mode == "edit":
    Path("tampered.txt").write_text("a director must not edit\n")
    mode = json.dumps(["retry", "--note", "DIRECTOR-RETRY after an edit"])
if mode != "silent":
    subprocess.run([sys.executable, "-m", "workcard", "director", *json.loads(mode)], check=True)

"""2026-11-09: inside Codex's workspace-write sandbox `work` cannot start (the uv trampoline fails, and the tool's own
python.exe under %APPDATA% is refused), so every Codex independent review ended with "gave no verdict". A Codex
reviewer now writes the verdict file itself, writing it does not void the review, and a verdict it only printed is
recovered from its JSONL event stream."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from workcard import studio
from workcard.adapters.claude import ClaudeAdapter
from workcard.adapters.codex import CodexAdapter
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue, Issue
from workcard.taskspec import TaskCard
from workcard.util import read_json
from workcard.worker import Worker, lead_prompt, review_prompt, triage_prompt, verdict_from_output
from tests.test_studio_assets import LocalControl


def _ev(item: dict) -> str:
    return json.dumps({"type": "item.completed", "item": item})


def test_a_verdict_in_a_codex_final_message_is_recorded_from_the_jsonl_stream(tmp_path):
    note = 'x \\"quoted\\" y'                     # the agent escaped the quotes inside its note, as a shell needs
    log = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        _ev({"id": "i0", "type": "command_execution", "command": "work verdict defect --note \"x\"",
             "aggregated_output": "error: uv trampoline failed to canonicalize script path", "exit_code": 1}),
        _ev({"id": "i1", "type": "agent_message",
             "text": f'The quest has no dialogue line.\n\n`work verdict defect --note "{note}"`'}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
    ]) + "\n"
    (tmp_path / "agent.log").write_text(log, encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v and v["verdict"] == "defect" and v["note"] == 'x "quoted" y' and v["from"] == "output"


def test_a_verdict_codex_only_ran_as_a_wrapped_command_is_recorded(tmp_path):
    cmd = """"C:\\\\WINDOWS\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe" -Command 'work verdict pass --note "tests bite"'"""
    (tmp_path / "agent.log").write_text(_ev({"type": "command_execution", "command": cmd, "exit_code": 1}) + "\n",
                                        encoding="utf-8")
    verdict_from_output(tmp_path)
    v = read_json(tmp_path / "verdict.json")
    assert v and v["verdict"] == "pass" and v["note"] == "tests bite"


def test_a_verdict_file_written_in_utf16_is_read_and_normalised(tmp_path):
    (tmp_path / "verdict.json").write_bytes(json.dumps({"verdict": "pass", "note": "ok"}).encode("utf-16"))
    (tmp_path / "agent.log").write_text("", encoding="utf-8")
    verdict_from_output(tmp_path)
    assert read_json(tmp_path / "verdict.json") == {"verdict": "pass", "note": "ok"}


# -- the review itself, end to end in a real git checkout -----------------------------------------------------------
def _git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def review(tmp_path):
    """A fresh checkout whose .git/info/exclude does not list .foreman/ (a review checkout on a machine that never
    built this repo), a worker, and a review of its HEAD by a stub session."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git("init", "-q", "-b", "main", cwd=wt)
    (wt / "README.md").write_text("app\n")
    _git("add", "-A", cwd=wt)
    _git("commit", "-q", "-m", "base", cwd=wt)
    base = _git("rev-parse", "HEAD", cwd=wt)
    (wt / "README.md").write_text("app v2\n")
    _git("commit", "-q", "-am", "change", cwd=wt)
    sha = _git("rev-parse", "HEAD", cwd=wt)
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file",
                 queue_path=str(tmp_path / "q"), adapters={"fake": {"kind": "generic", "command": sys.executable}},
                 repos=[RepoCfg("acme/app")], reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0,
                 min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lambda m: None)
    seen = {"prompts": [], "reviews": [], "comments": []}

    def session(adapter, issue, card, team, wt_, run_dir, prompt, role, run_id, sha_, vendor=None):
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "TASK.md").write_text(prompt, encoding="utf-8")         # as the real session does
        seen["prompts"].append(prompt)
        if getattr(adapter, "name", "") == "codex":                        # the sandboxed reviewer writes it itself
            (run_dir / "verdict.json").write_text(json.dumps({"verdict": "pass", "note": "tests bite"}), encoding="utf-8")
        return {}

    w._lead_session = session
    w.control.add_review = lambda key, s, who, role, verdict, note: (seen["reviews"].append((who, verdict, note)) or True, "ok")
    w._comment = lambda repo, n, text: seen["comments"].append(text)
    w._settle_round = lambda *a: None
    team = studio.Team(id="engine", title="Engine", require_reviews=["independent"], lead="fake")
    issue = Issue("acme/app", 1, "t", "", ["fm:verified"])
    card = TaskCard(goal="prove the thing works end to end", acceptance=["true"])
    result = {"tested_sha": sha, "base_sha": base, "run_id": "r", "stages": [], "risk": {"tier": "low", "reasons": []}}
    return w, wt, team, issue, card, result, seen


def test_a_codex_reviewer_that_wrote_its_verdict_file_is_recorded_and_not_void(review):
    w, wt, team, issue, card, result, seen = review
    v = w._role_review_in("independent", issue, card, team, wt, result, "codex", CodexAdapter())
    assert not any("void" in c for c in seen["comments"]), seen["comments"]
    assert v and v["verdict"] == "pass"
    assert seen["reviews"] == [("independent:codex", "pass", "tests bite")]


def test_a_review_that_edits_a_real_file_is_still_void(review):
    w, wt, team, issue, card, result, seen = review
    (wt / "README.md").write_text("tampered\n")
    assert w._role_review_in("independent", issue, card, team, wt, result, "codex", CodexAdapter()) is None
    assert any("void" in c for c in seen["comments"]) and not seen["reviews"]


def test_the_codex_and_the_claude_brief_both_name_the_verdict_file(review):
    w, wt, team, issue, card, result, seen = review
    w._role_review_in("independent", issue, card, team, wt, result, "codex", CodexAdapter())
    w._role_review_in("independent", issue, card, team, wt, result, "claude", ClaudeAdapter())
    codex, claude = seen["prompts"]
    path = str((wt / ".foreman" / "review-independent" / "verdict.json").resolve())
    assert path in codex and '"verdict": "pass"' in codex and "work verdict pass --note" in codex
    # 2026-11-26: the Claude brief used to be left without the file ("claude wrote no verdict", #1707 seven times):
    # the file is the one way to record that no permission rule can refuse, so every local vendor is given it
    assert path in claude and '"verdict": "pass"' in claude and "work verdict pass --note" in claude
    diff = subprocess.run(["git", "diff", "--stat", "--patch", f"{result['base_sha']}..{result['tested_sha']}"], cwd=wt,
                          capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    assert claude == review_prompt(w.cfg, "independent", "claude", team, issue, card, result, diff, "",
                                   record_file=Path(path))


def test_the_lead_and_triage_briefs_name_their_files_when_given_one(tmp_path):
    cfg = Config(home=tmp_path / "home")
    team = studio.Team(id="engine", title="Engine", lead="codex")
    issue = Issue("acme/app", 1, "t", "", [])
    card = TaskCard(goal="prove the thing works end to end", acceptance=["true"], scope={"paths": ["a/**"]})
    result = {"tested_sha": "b" * 40, "base_sha": "a" * 40, "run_id": "r", "stages": [], "risk": {"tier": "low", "reasons": []}}
    vf, tf = tmp_path / "lead-review" / "verdict.json", tmp_path / "lead-triage" / "triage.json"
    assert str(vf) in lead_prompt(cfg, team, issue, card, result, "d", "", record_file=vf)
    assert "verdict.json" not in lead_prompt(cfg, team, issue, card, result, "d", "")
    t = triage_prompt(cfg, team, issue, card, result, {}, "d", "", "", 1, record_file=tf)
    assert str(tf) in t and '"action": "retry"' in t
    assert "triage.json" not in triage_prompt(cfg, team, issue, card, result, {}, "d", "", "", 1)

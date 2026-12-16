"""2026-11-08 director session: tooling blocks that were Workcard's fault.

1. The agent ran `python -I tools/...` and `python -I -m unittest ...` (the forms the card's own acceptance commands use)
   and was refused: the allow list had only `python tools/:*`. Three refusals blocked the card for tooling.
2. The blocked reason quoted raw result JSON ("canonicalModel...") instead of the refused tools.
3. A refused foreman_done / foreman_note counted as a tooling refusal even when the run's checks passed.
"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath, PureWindowsPath

from workcard import verify
from workcard.adapters.claude import ClaudeAdapter, rule_path
from workcard.taskspec import TaskCard
from tests.test_northwind_lessons import world  # noqa: F401  (fixture)

CARD = {"acceptance": [{"cmd": "python -I tools/check_quests.py --strict"},
                       {"cmd": "python -I -m unittest discover -s tools/tests"}],
        "generate": [{"cmd": "python tools/gen_content.py"}]}


def allows(rules, cmd, tool="Bash"):
    """Claude Code's matching for these rules: an exact rule, or a `prefix:*` rule the command starts with."""
    for r in rules:
        if not (r.startswith(tool + "(") and r.endswith(")")):
            continue
        rule = r[len(tool) + 1:-1]
        if rule == cmd:
            return True
        if rule.endswith(":*"):
            p = rule[:-2]
            if cmd == p or cmd.startswith(p + " ") or (p.endswith("/") and cmd.startswith(p)):
                return True
    return False


# -- 1. allow entries from the card's own commands, interpreter flags normalised -------------------------------------
def test_the_cards_own_python_commands_allow_their_script_and_module_with_any_arguments():
    rules = ClaudeAdapter.allowed_tools(CARD, windows=False)
    assert "Bash(python -I tools/check_quests.py:*)" in rules       # the script, with other arguments
    assert "Bash(python tools/check_quests.py:*)" in rules          # ... and without -I
    assert "Bash(python -I -m unittest:*)" in rules                 # one test of the suite the card checks with
    assert "Bash(py -3 -I -m unittest:*)" in rules                  # the Windows launcher
    assert "Bash(python -I tools/gen_content.py:*)" in rules        # generate commands too
    assert allows(rules, "python -I tools/check_quests.py --strict")      # the exact command, under its prefix rule
    assert "Bash(python -I tools/check_quests.py --strict)" not in rules     # redundant with the prefix rule: dropped
    assert not any("python -I tools/:*" in r for r in rules)        # nothing broader than the card's own scripts


def test_a_team_allow_entry_covers_the_python_flag_forms():
    rules = ClaudeAdapter.allowed_tools({"acceptance": []}, ["python tools/:*"], windows=True)
    for form in ("python tools/:*", "python -I tools/:*", "python3 -I tools/:*", "py -3 tools/:*", "py -3 -I tools/:*"):
        assert f"Bash({form})" in rules and f"PowerShell({form})" in rules
    assert not any("unittest" in r for r in rules)                  # a team entry is normalised, never widened


def test_only_python_commands_are_normalised_and_shell_chains_get_no_prefix_rule():
    from workcard.adapters.claude import python_body
    assert python_body("python -I -m unittest discover") == "-m unittest discover"
    assert python_body("py -3.12 -B tools/x.py") == "tools/x.py"
    assert python_body("C:/Py/python.exe -I tools/x.py") == "tools/x.py"
    assert python_body("pythonista tools/x.py") is None and python_body("dotnet test") is None
    rules = ClaudeAdapter.allowed_tools({"acceptance": ["dotnet test server", "python tools/a.py && rm -rf x"]},
                                        windows=False)
    assert "Bash(dotnet test server)" in rules and "Bash(dotnet test server:*)" not in rules
    assert not any(r.endswith("tools/a.py:*)") for r in rules)      # a chained command is allowed only as written


# -- 2. the blocked reason names what was refused ------------------------------------------------------------------
RESULT = {"type": "result", "subtype": "success", "modelUsage": {"claude-opus": {"canonicalModel": "claude-opus-5-5"}},
          "permission_denials": [
              {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "python -I tools/check_quests.py"}},
              {"tool_name": "Bash", "tool_use_id": "t2", "tool_input": {"command": "python -I tools/check_quests.py"}},
              {"tool_name": "PowerShell", "tool_use_id": "t3", "tool_input": {"command": "python -I -m unittest x"}},
              {"tool_name": "mcp__foreman__foreman_done", "tool_use_id": "t4", "tool_input": {"summary": "done"}}]}
TRANSCRIPT = "\n".join([
    json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content":
                "Claude requested permissions to use Bash, but you haven't granted it yet."}]}}),
    json.dumps(RESULT)])


def test_refused_tools_are_named_and_deduplicated():
    assert verify.refused_tools(TRANSCRIPT) == ["Bash(python -I tools/check_quests.py)",
                                                "PowerShell(python -I -m unittest x)", "mcp__foreman__foreman_done"]
    assert verify.refused_tools("Claude requested permissions to use mcp__foreman__foreman_note, but you haven't "
                                "granted it yet.") == ["mcp__foreman__foreman_note"]
    assert verify.refused_tools('{"type":"result","permission_denials":[]}') == []


def _blocked(world, tmp_path, text):
    from workcard.worker import Running
    cfg, q, ctl, w = world
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    (run_dir / "agent.log").write_text(text, encoding="utf-8")
    card = TaskCard(goal="quest checks here", acceptance=["python -I tools/check_quests.py"])
    r = Running("acme/app#1", "r1", "claude", "agent", "acme/app", ["**"], True)
    return w, card, r, run_dir


def test_the_blocked_reason_and_comment_name_the_refused_tools_not_raw_json(world, tmp_path):
    w, card, r, run_dir = _blocked(world, tmp_path, TRANSCRIPT)
    t = w._tooling_cause(card, r, run_dir, "blocked", True, False)
    assert "canonicalModel" not in t["reason"] and "permission_denials" not in t["reason"]
    assert "Bash(python -I tools/check_quests.py), PowerShell(python -I -m unittest x)" in t["reason"]
    assert t["reason"].count("check_quests.py") == 1                 # deduplicated
    assert t["refusals"][-1] == "mcp__foreman__foreman_done"         # checks failed: the report refusal still counts
    result = {"run_id": "r1", "generation": 1, "state": "blocked", "host": "lap1", "vendor": "claude", "size": "S",
              "tested_sha": "a" * 40, "base_sha": "b" * 40, "agent_summary": "", "stages": [], "evidence_valid": True,
              "usage": {}, "budget": {}, "backstop": False, "artifacts": [], "code_repo": "acme/app", "tooling": t}
    comment = w._report(None, None, result, False)
    assert "Bash(python -I tools/check_quests.py)" in comment and "canonicalModel" not in comment


# -- 3. a refused report tool is no tooling refusal when the checks passed ----------------------------------------
def test_a_refused_report_tool_alone_is_no_tooling_block_when_the_checks_passed(world, tmp_path):
    only_report = json.dumps({"type": "result", "permission_denials": [
        {"tool_name": "mcp__foreman__foreman_done", "tool_input": {}},
        {"tool_name": "mcp__foreman__foreman_note", "tool_input": {}}]})
    w, card, r, run_dir = _blocked(world, tmp_path, only_report)
    assert w._tooling_cause(card, r, run_dir, "blocked", True, False, checks_passed=True) is None
    assert w._tooling_cause(card, r, run_dir, "blocked", True, False, checks_passed=False)["kind"] == "permission"
    w, card, r, run_dir = _blocked(world, tmp_path, TRANSCRIPT)       # a refused command still counts
    t = w._tooling_cause(card, r, run_dir, "blocked", True, False, checks_passed=True)
    assert t["refusals"] == ["Bash(python -I tools/check_quests.py)", "PowerShell(python -I -m unittest x)"]


# -- review of #52: the exact command is always kept, installers never widen, the rules leave the command line -----
EXACT = [".venv/Scripts/python -m pytest -q", "C:/Py/python.exe -I tools/x.py", "py -3.12 tools/x.py",
         "python -B tools/x.py", "python -u tools/x.py", "Python tools/x.py", "python -m pip install -e .",
         "python -X utf8 tools/x.py", "python tools/a.py && python tools/b.py"]


def test_every_card_command_stays_allowed_exactly_as_written():
    for windows in (False, True):
        rules = ClaudeAdapter.allowed_tools({"acceptance": EXACT}, windows=windows)
        for cmd in EXACT:
            assert allows(rules, cmd), cmd
            if windows:
                assert allows(rules, cmd, "PowerShell"), cmd
    rules = ClaudeAdapter.allowed_tools({"acceptance": [".venv/Scripts/python -B -m pytest tests/a.py"]}, windows=False)
    assert allows(rules, ".venv/Scripts/python -B -m pytest tests/b.py -k x")       # its own interpreter and flags
    assert allows(rules, "python -I -m pytest tests/b.py")                           # and the common spellings
    rules = ClaudeAdapter.allowed_tools({"acceptance": ["py -3.12 tools/x.py"]}, windows=False)
    assert allows(rules, "py -3.12 tools/x.py --v") and allows(rules, "py -3 -I tools/x.py")


def test_installers_and_argument_flags_never_get_a_prefix_rule():
    rules = ClaudeAdapter.allowed_tools({"acceptance": ["python -m pip install -e .", "python -I tools/install.py",
                                                        "python -X utf8 tools/x.py", "python -m venv .v"]},
                                        windows=False)
    assert not any("pip:*" in r or "install" in r and r.endswith(":*)") for r in rules)
    assert not allows(rules, "python -m pip install requests")
    assert not any("venv:*" in r or "-X" in r and r.endswith(":*)") for r in rules)
    assert allows(rules, "python -m pip install -e .") and allows(rules, "python -X utf8 tools/x.py")


class _Ledger:
    card = {"acceptance": [f"python -I tools/check_{i:02}_with_a_long_descriptive_name.py --strict --zone emberfall"
                           for i in range(40)]}


def test_the_allow_rules_go_in_a_settings_file_outside_the_worktree(tmp_path):
    from workcard.adapters.base import RunContext
    wt = tmp_path / "home" / "worktrees" / "acme__app" / "7-g1"
    run_dir = wt / ".foreman"                                       # the worker's layout: the run dir is in the worktree
    private = tmp_path / "home" / "agent-settings" / "acme__app" / "7" / "r1"
    ctx = RunContext("acme/app#7", wt, run_dir, "", _Ledger(), run_dir / "agent.log", private_dir=private)
    a = ClaudeAdapter({"allow": ["python tools/:*", "git status:*"]})
    cmd = a.build_command(ctx)
    assert "--allowedTools" not in cmd and cmd[-2] == "--settings"
    assert sum(len(x) + 1 for x in cmd) < 8191                       # fits even an npm claude.cmd
    path = Path(cmd[-1])
    assert path.is_file() and not path.resolve().is_relative_to(wt.resolve())   # acceptEdits cannot reach it
    assert path.resolve().is_relative_to(private.resolve())
    assert not list(wt.rglob("*.json"))                              # nothing written into the worktree
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["permissions"]["allow"] == ClaudeAdapter.allowed_tools(_Ledger.card, a.allow)
    deny = written["permissions"]["deny"]
    assert deny == [f"Edit({rule_path(path)})"] and deny[0].startswith("Edit(//")


def test_without_a_private_dir_the_settings_still_never_land_in_the_worktree(tmp_path):
    import shutil
    from workcard.adapters.base import RunContext
    wt = tmp_path / "wt"
    ctx = RunContext("acme/app#7", wt, wt / ".foreman", "", _Ledger(), wt / ".foreman" / "agent.log")
    path = Path(ClaudeAdapter().build_command(ctx)[-1])
    try:
        assert path.is_file() and not path.resolve().is_relative_to(wt.resolve())
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


def test_rule_paths_use_claude_codes_absolute_form():
    assert rule_path(PureWindowsPath("C:/Users/Sam/home/x.json")) == "//c/Users/Sam/home/x.json"
    assert rule_path(PurePosixPath("/home/me/x.json")) == "//home/me/x.json"


def test_the_worker_gives_each_run_a_private_dir_outside_its_worktree(world):  # noqa: F811
    cfg, q, ctl, w = world
    d = w._private_dir("acme/app#7", "r1")
    assert d.is_relative_to(cfg.home) and not d.is_relative_to(cfg.home / "worktrees")
    assert not d.is_relative_to(cfg.home / "warm")


def test_a_refusal_that_names_no_tool_points_at_the_log_not_at_raw_json():
    line = json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
                       "tool_use_id": "toolu_01", "content": "This command requires approval"}]}})
    assert verify.refused_tools(line) == ["a command needed approval (see agent.log)"]
    assert verify.refused_tools("sandbox denied the write to C:/x") == ["a command needed approval (see agent.log)"]

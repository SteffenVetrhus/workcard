"""The round after a week of real runs on two laptops: an install that can be repeated without breaking `work`, homes
that cannot be mistaken for each other, agents that may debug, checks that ran no tests, cards that cannot run,
a pre-flight on the base, generate steps that run only when they matter, card-writing lint, repo rules in the
brief, and a review role Workcard dispatches itself."""
import subprocess
import sys
from pathlib import Path

import pytest

from workcard import doctor, planner, protocol, service, update, verify
from workcard.adapters.claude import FOREMAN_MCP_TOOLS, ClaudeAdapter
from workcard.config import Config, RepoCfg
from workcard.control import ControlRepo
from workcard.queue import FileQueue, Issue
from workcard.taskspec import Acceptance, TaskCard, lint
from workcard.worker import PreflightFailed, Running, Worker, scoped_rules
from tests.test_studio_assets import LocalControl

PY = sys.executable.replace("\\", "/")
K = "acme/app#1"


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True)


def repo_with_commit(path: Path, files: dict | None = None) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=path)
    for name, text in (files or {"README.md": "app\n"}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "base", cwd=path)
    return git("rev-parse", "HEAD", cwd=path).stdout.strip()


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0)
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


# -- 1. the control folder must be a clone, and the install must not register a worker with no config -------------
def test_a_plain_control_folder_is_refused_not_adopted(tmp_path):
    cfg = Config(home=tmp_path / "home", control_url="https://example.invalid/x.git")
    cfg.control_dir.mkdir(parents=True)
    (cfg.control_dir / "team.toml").write_text("prefer = ['claude']\n")
    with pytest.raises(RuntimeError, match="not a git clone"):
        ControlRepo(cfg).ensure()
    results = {c.name: c for c in doctor.checks(cfg, network=False)}
    assert results["control repo"].status == doctor.FAIL and "plain folder" in results["control repo"].detail


def test_other_homes_and_the_doctor_name_the_machines_real_home(tmp_path):
    user = tmp_path / "Users" / "sam"
    (user / "fm-northwind").mkdir(parents=True)
    (user / "fm-northwind" / "worker.toml").write_text('host = "lap1"\n')
    (user / ".foreman").mkdir()                                  # a leftover without a config does not count
    empty = user / "fm"
    assert doctor.other_homes(empty, user_home=str(user)) == [user / "fm-northwind"]
    cfg = Config(home=empty)                                     # FOREMAN_HOME pointed at an empty folder
    results = {c.name: c for c in doctor.checks(cfg, network=False)}
    assert results["worker config"].status == doctor.FAIL
    # the doctor looks under the real user profile; the unit above proves the search, this proves the wording path
    assert "worker.toml" in results["worker config"].detail


def test_worker_install_refuses_a_home_without_a_config(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    lines = service.install(dry_run=True)
    assert lines[0].startswith("refused:") and "worker.toml" in lines[0]
    home.mkdir()
    (home / "worker.toml").write_text('host = "lap1"\n')
    assert not service.install(dry_run=True)[0].startswith("refused:")


# -- 2. work update: the whole dance, in order, with the install done after `work` itself has exited -----------------
@pytest.mark.parametrize("system", ["Windows", "Linux"])
def test_update_script_waits_for_this_process_then_installs_and_reregisters(tmp_path, system):
    path, text = update.script(tmp_path, 4242, ["uv", "tool", "install", "--force", "--reinstall", "--refresh",
                                                 "foreman[managed] @ git+https://x/y"], system)
    assert path.parent == tmp_path and path.suffix == (".ps1" if system == "Windows" else ".sh")
    assert "4242" in text and "-m foreman" in text                 # waits for the caller, stops the apps' work mcp servers
    assert "uv tool install" in text and "foreman[managed] @ git+https://x/y" in text
    assert text.index("uv tool install") < text.index("work worker install") < text.rindex("work doctor")
    assert "PAUSED" in text and "FAILED" in text                   # resumes only after a successful install


def test_update_needs_a_source_and_dry_run_changes_nothing(tmp_path):
    cfg = Config(home=tmp_path / "home")
    cfg.home.mkdir()
    with pytest.raises(SystemExit, match="--source"):
        update.update(cfg, None, dry_run=True)
    out = []
    cfg.update = {"source": "foreman @ git+https://x/y"}
    assert update.update(cfg, None, dry_run=True, say=out.append) == 0
    assert any("work worker install" in line for line in out) and not (cfg.home / "PAUSED").exists()


def test_update_pauses_waits_for_local_claims_then_stops_the_service_and_launches_the_script(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": "foreman @ git+https://x/y"})
    cfg.home.mkdir()
    claims = [[{"key": K, "worker": "lap1"}], []]                 # busy on the first look, free on the second

    class Ctl:
        root = tmp_path / "home" / "control"

        def refresh(self):
            pass

        def _active_claims(self, root):
            return claims.pop(0)
    ran, launched = [], []
    monkeypatch.setattr(update, "run", lambda cmd, **kw: ran.append(cmd) or type("P", (), {"returncode": 0, "stdout": "", "stderr": ""}))
    monkeypatch.setattr(update.subprocess, "Popen", lambda *a, **kw: launched.append(a[0]))
    # update.subprocess is the global module: on Windows service.registered() asks Task Scheduler through it, so stub
    # that query too (elsewhere registered() only looks for files)
    monkeypatch.setattr(service, "task_registered", lambda name=service.TASK_NAME: False)
    monkeypatch.setattr(update.shutil if hasattr(update, "shutil") else __import__("shutil"), "which", lambda n: "/usr/bin/" + n)
    out = []
    assert update.update(cfg, Ctl(), say=out.append, sleep=lambda s: None) == 0
    assert (cfg.home / "PAUSED").exists()                        # paused before anything else
    assert any("waiting for acme/app#1" in line for line in out)
    assert ran and ran[0][0] in ("schtasks", "launchctl", "systemctl")
    assert launched and Path(launched[0][-1]).exists()


# -- 3. agents may debug: a team allow list, both tools on Windows, and an honest protocol -------------------------
def test_allow_list_and_powershell_twins():
    rules = ClaudeAdapter.allowed_tools({"acceptance": [{"cmd": "dotnet test server --filter X"}]},
                                        ["dotnet test:*", "git status:*", "rm -rf (nope)"], windows=True)
    assert "Bash(dotnet test:*)" in rules and "PowerShell(dotnet test:*)" in rules
    assert "PowerShell(dotnet test server --filter X)" in rules and "Bash(fm done:*)" in rules
    assert not any("rm -rf" in r for r in rules)                   # parentheses would break the rule syntax
    assert all(r.startswith("Bash(") or r in FOREMAN_MCP_TOOLS
               for r in ClaudeAdapter.allowed_tools({"acceptance": []}, ["git log:*"], windows=False))
    a = ClaudeAdapter({"allow": ["git diff:*"]})
    assert a.allow == ["git diff:*"]


def test_protocol_tells_agents_the_worker_commits_and_cloud_sessions_about_missing_tools():
    assert "Do not commit, push" in protocol.PROTOCOL and "Committing is optional" not in protocol.PROTOCOL
    meta = {"key": K, "title": "t", "card": {"goal": "g", "acceptance": [{"cmd": "make test"}]}}
    local, remote = protocol.build_prompt(meta), protocol.build_prompt(meta, remote=True)
    assert "Run the acceptance commands yourself before finishing" in local
    assert "Missing tools here are not a failure" in remote and "yourself before finishing" not in remote
    assert local.count("\n4. ") == 1 and remote.count("\n4. ") == 1


# -- 4. a check that ran no tests proves nothing ------------------------------------------------------------------
def test_a_filter_that_matches_no_test_fails_the_check(tmp_path):
    acc = [Acceptance(cmd=f'"{PY}" -c "print(\'No test matches the given testcase filter FullyQualifiedName~Nope in x.dll\')"'),
           Acceptance(cmd=f'"{PY}" -c "print(\'Passed!  - Failed: 0, Passed: 3, Skipped: 0, Total: 3\')"')]
    stages = verify.run_stages(acc, tmp_path, None, {})
    assert stages[0]["status"] == "failed" and "ran no tests" in stages[0]["tail"]
    assert stages[1]["status"] == "unrun"
    ok = verify.run_stages([acc[1]], tmp_path, None, {})
    assert ok[0]["status"] == "passed"
    assert verify.ran_no_tests("", {"total": 0}) and not verify.ran_no_tests("Total: 12", {"total": 12})
    assert verify.ran_no_tests("ℹ tests 0\n", None) and verify.ran_no_tests("collected 0 items", None)


# -- 5. a card that can never run leaves fm:ready ---------------------------------------------------------------
def test_an_invalid_ready_card_is_labelled_blocked_with_the_error(world):
    cfg, q, ctl, w = world
    body = "<!-- fm:task -->\n```yaml\ntype: agent\ngoal: Prove the packaged capture exists\nacceptance:\n- cmd: Test-Path unity/Logs/<sha>/x.png\n```\n"
    n = q.create("acme/app", "bad card", body, ["fm:ready"])
    from workcard import state
    rec = state.read(ctl.root, f"acme/app#{n}")
    rec["state"] = "ready"
    state.write(ctl.root, rec)
    assert w._try_start(q.get("acme/app", n), ({}, {})) is False
    assert "fm:blocked" in q.get("acme/app", n).labels
    assert state.read(ctl.root, f"acme/app#{n}")["state"] == "blocked"
    assert any("cannot run as written" in c for c in q.comments("acme/app", n))
    # once: the next pass does not comment again
    w._try_start(q.get("acme/app", n), ({}, {}))
    assert sum("cannot run as written" in c for c in q.comments("acme/app", n)) == 1


# -- 6. generate steps run when their inputs are touched ----------------------------------------------------------
def test_generate_steps_with_when_run_only_for_touched_paths(world):
    cfg, q, ctl, w = world
    cfg.defaults["generate"] = [{"cmd": "make content", "when": ["server/content/**"]},
                                {"cmd": "make contracts", "when": ["server/src/Northwind.Contracts/**", "server/content/**"]},
                                {"cmd": "make always"}]
    card = TaskCard(goal="fix one test", acceptance=["true"], scope={"paths": ["server/tests/Northwind.Tests/FooTests.cs"]})
    assert [s.cmd for s in w.generate_steps(card)] == ["make content", "make contracts", "make always"]   # no paths: all
    assert [s.cmd for s in w.generate_steps(card, list(card.scope.paths))] == ["make always"]
    assert [s.cmd for s in w.generate_steps(card, [*card.scope.paths, "server/content/classes/x.mjs"])] == \
        ["make content", "make contracts", "make always"]
    contracts = TaskCard(goal="bump the protocol", acceptance=["true"], scope={"paths": ["server/src/Northwind.Contracts/Sim/**"]})
    assert [s.cmd for s in w.generate_steps(contracts, list(contracts.scope.paths))] == ["make contracts", "make always"]


# -- 7. pre-flight: a check that fails on the base blocks the card before the agent spends anything ---------------
def test_preflight_policy(world):
    cfg, q, ctl, w = world
    assert not w.preflight_enabled(TaskCard(goal="prove the thing works end to end", acceptance=["true"]))
    cfg.defaults["preflight"] = True
    assert w.preflight_enabled(TaskCard(goal="prove the thing works end to end", acceptance=["true"]))
    assert not w.preflight_enabled(TaskCard(goal="prove the thing works end to end", acceptance=["true"], preflight=False))
    assert not w.preflight_enabled(TaskCard(goal="prove the thing works end to end", acceptance=["true"], fixes=3))
    assert not w.preflight_enabled(TaskCard(goal="prove the thing works end to end", acceptance=["true"], baseline=True))
    cfg.defaults["preflight"] = False
    assert w.preflight_enabled(TaskCard(goal="prove the thing works end to end", acceptance=["true"], preflight=True))


def test_preflight_blocks_on_a_base_failure_and_restores_the_tree(world, tmp_path):
    cfg, q, ctl, w = world
    wt = tmp_path / "wt"
    base = repo_with_commit(wt)
    issue = Issue("acme/app", 1, "t", "", ["fm:ready"])
    r = Running(K, "run1", "fake", "agent", "acme/app", ["**"], True)
    good = TaskCard(goal="prove the thing works end to end", acceptance=[f'"{PY}" -c "open(\'made.txt\', \'w\').write(\'x\')"'])
    stages = w._preflight(issue, good, r, wt, base)
    assert [s["status"] for s in stages] == ["passed"] and stages[0]["phase"] == "preflight"
    assert not (wt / "made.txt").exists()                            # the base is untouched afterwards
    bad = TaskCard(goal="prove the thing works end to end", acceptance=[f'"{PY}" -c "print(\'boom\'); raise SystemExit(3)"', "true"])
    with pytest.raises(PreflightFailed) as e:
        w._preflight(issue, bad, r, wt, base)
    assert "boom" in e.value.stage["tail"] and len(e.value.stages) == 1
    assert git("status", "--porcelain", cwd=wt).stdout == ""


def test_preflight_skips_unity_checks_and_stops_at_the_time_cap(world, tmp_path):
    cfg, q, ctl, w = world
    wt = tmp_path / "wt"
    base = repo_with_commit(wt)
    cfg.defaults["preflight_seconds"] = 0.5
    issue = Issue("acme/app", 1, "t", "", ["fm:ready"])
    r = Running(K, "run1", "fake", "agent", "acme/app", ["**"], True)
    card = TaskCard(goal="prove the thing works end to end", acceptance=[{"cmd": f'"{PY}" -c "raise SystemExit(1)"', "unity": True},
                                          f'"{PY}" -c "import time; time.sleep(5)"',
                                          f'"{PY}" -c "raise SystemExit(1)"'])
    stages = w._preflight(issue, card, r, wt, base)                 # no exception: inconclusive, the real run decides
    assert all(s["cmd"] != card.acceptance[0].cmd for s in stages)
    assert len(stages) <= 1 and (not stages or stages[0].get("timed_out"))


# -- 8. card lint and the team's own planning rules ---------------------------------------------------------------
def test_lint_names_the_traps_that_wasted_runs():
    card = TaskCard(goal="measure broadside", acceptance=['powershell -Command "./build.ps1 balance; exit 0"',
                                                           "powershell.exe -NoProfile -Command exit ([int](-not (Test-Path x)))"],
                    scope={"paths": ["tools/test-local-qa*.ps1", "unity/Assets/Resources/StripSafe/x.mat"]},
                    parallel_safe=False)
    w = lint(card)
    text = "\n".join(w)
    assert "exit 0" in text and "parentheses" in text
    unpaired = TaskCard(goal="prove the note pass", acceptance=["dotnet test server --filter FullyQualifiedName~GlassStepsNoteTests"], team="engine")
    assert any("filters tests by name" in x for x in lint(unpaired))
    paired = TaskCard(goal="prove the note pass", team="engine", acceptance=["dotnet test server --filter FullyQualifiedName~GlassStepsNoteTests",
                                                                       "test -f server/tests/Northwind.Tests/GlassStepsNoteTests.cs"])
    assert not any("filters tests by name" in x for x in lint(paired))
    assert "static prefix `tools`" in text and "allow_binary" in text and "parallel_safe: false" in text
    assert "no `team`" in text
    clean = TaskCard(goal="add the quest log view", acceptance=["dotnet test tools/unity-logic-tests", "test -f tools/unity-logic-tests/QuestLogTests.cs"],
                     scope={"paths": ["unity/Assets/Scripts/UI/Quest/QuestLogView.cs"]}, team="client")
    assert lint(clean) == []


def test_planner_inlines_the_repo_rules_file_and_renders_warnings(tmp_path):
    (tmp_path / ".foreman").mkdir()
    (tmp_path / ".foreman" / "planner-rules.md").write_text("- Use `target:` instead of powershell.exe wrappers.\n")
    cfg = Config(home=tmp_path / "home", planner={"rules_file": ".foreman/planner-rules.md"})
    rules = planner.rules_with(cfg, tmp_path)
    assert rules.startswith(planner.RULES) and "target:` instead of powershell" in rules
    assert "was not found" in planner.rules_with(cfg, tmp_path / "elsewhere")
    assert planner.rules_with(Config(home=tmp_path / "h2"), tmp_path) == planner.RULES
    nodes = planner.validate_tree([{"title": "x", "goal": "do the thing properly", "size": "S",
                                    "acceptance": ["make test; exit 0"], "scope": {"paths": ["src/**"]}}],
                                  TaskCard(goal="parent of all things", size="L", acceptance=["true"]))
    assert nodes[0].warnings and any("exit 0" in w for w in nodes[0].warnings)
    assert any("⚠" in line for line in planner.render_nodes(nodes))


# -- 9. the repo's scoped rules reach every vendor -----------------------------------------------------------------
def test_scoped_rules_matching_the_cards_scope_are_inlined(tmp_path):
    rules = tmp_path / ".claude" / "rules"
    rules.mkdir(parents=True)
    (rules / "unity.md").write_text('---\npaths:\n  - "unity/Assets/**/*.cs"\n---\n\n# Unity rules\n\nNever hand-edit link.xml.\n')
    (rules / "realm.md").write_text('---\npaths:\n  - "server/src/Northwind.Realm/**/*.cs"\n---\n\n# Realm rules\n\nrealm_id everywhere.\n')
    (rules / "global.md").write_text("# No front matter\n\napplies everywhere, so not repeated\n")
    got = scoped_rules(tmp_path, ["unity/Assets/Scripts/Net/ZoneClient.cs", "tools/unity-logic-tests/**"])
    assert [n for n, _ in got] == ["unity"] and "link.xml" in got[0][1]
    got = scoped_rules(tmp_path, ["server/src/Northwind.Realm/Services/**"])
    assert [n for n, _ in got] == ["realm"]
    assert scoped_rules(tmp_path, ["docs/handoff/x.md"]) == []
    cfg = Config(home=tmp_path / "home")
    w = Worker(cfg, queue=FileQueue(str(tmp_path / "q")), control=LocalControl(cfg), log=lambda m: None)
    text = w._rules_text(TaskCard(goal="prove the thing works end to end", acceptance=["true"], scope={"paths": ["unity/Assets/Scripts/UI/X.cs"]}), tmp_path)
    assert text.startswith("## Repository rules for your scope") and "### unity" in text


# -- 10. a required review role Workcard runs itself ----------------------------------------------------------------
def test_role_review_needs_a_vendor_binding_and_its_brief_is_read_only(world):
    cfg, q, ctl, w = world
    from workcard import studio
    from workcard.worker import review_prompt
    team = studio.Team(id="engine", title="Engine", require_reviews=["independent"], lead="fake")
    issue = Issue("acme/app", 1, "t", "", ["fm:verified"])
    card = TaskCard(goal="prove the thing works end to end", acceptance=["true"])
    result = {"tested_sha": "b" * 40, "base_sha": "a" * 40, "run_id": "r", "stages": [], "risk": {"tier": "low", "reasons": []}}
    assert w._role_review("independent", issue, card, team, Path("."), result) is None   # not bound: a person does it
    text = review_prompt(cfg, "independent", "claude-managed", team, issue, card, result, "diff", "## Procedure")
    assert "**independent** reviewer" in text and "may not edit" in text and "work verdict pass" in text
    assert "## Procedure" in text and "b" * 12 in text


def test_the_runs_own_report_tools_are_always_allowed_unwrapped():
    """2026-11-08: mcp__foreman__foreman_done and _note were refused (only Bash(...) rules existed), and three refusals
    blocked the run for tooling; #727 was blocked four times by it."""
    for windows in (True, False):
        rules = ClaudeAdapter.allowed_tools({"acceptance": []}, [], windows=windows)
        for tool in ("mcp__foreman__foreman_done", "mcp__foreman__foreman_note"):
            assert tool in rules                                   # bare name: an MCP tool, not a Bash command
            assert f"Bash({tool})" not in rules and f"PowerShell({tool})" not in rules

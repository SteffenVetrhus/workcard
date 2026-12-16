"""Generated outputs and OS-neutral checks.

`generate` runs after the agent and before the commit, so generated files belong to the tested commit
and a check that regenerates them leaves the worktree clean. `derived` paths (team setting) are not
owned by any task. A check can name a `target` or per-OS commands; each machine runs its own."""
import sys
import threading

import pytest

from workcard import approval
from workcard.queue import FileQueue
from workcard.taskspec import Acceptance, CardError, TaskCard, parse_card, platform_key, render_body
from workcard.worker import Worker
from tests.conftest import git
from tests.test_safety import offline_worker

PY = sys.executable.replace("\\", "/")
TARGETS = {"windows": "powershell.exe -File build.ps1 {target}", "posix": "make {target}"}
# writes gen/all.txt from every file under src/ (stands in for `make content`, `make contracts`, ...)
REGEN = (f'"{PY}" -c "import pathlib as p; s=sorted(p.Path(\'src\').rglob(\'*.txt\')); '
         f'p.Path(\'gen\').mkdir(exist_ok=True); '
         f'p.Path(\'gen/all.txt\').write_text(\'\'.join(f.read_text() for f in s))"')
HAS_GEN = f'"{PY}" -c "import os,sys; sys.exit(not os.path.exists(\'gen/all.txt\'))"'


# -- cards ---------------------------------------------------------------------------------------------
def test_a_check_resolves_per_os_from_cmd_target_or_os_overrides():
    plain = Acceptance(cmd="pytest -q")
    assert plain.resolve("windows") == plain.resolve("linux") == "pytest -q"
    tgt = Acceptance(target="unity-check")
    assert tgt.resolve("windows", TARGETS) == "powershell.exe -File build.ps1 unity-check"
    assert tgt.resolve("linux", TARGETS) == tgt.resolve("darwin", TARGETS) == "make unity-check"
    assert tgt.resolve("linux", {"windows": "x {target}"}) is None             # no posix template
    both = Acceptance(os={"windows": "build.ps1 verify", "posix": "make verify"})
    assert both.resolve("windows") == "build.ps1 verify" and both.resolve("darwin") == "make verify"
    mixed = Acceptance(cmd="make test", os={"windows": "build.ps1 test"})
    assert mixed.resolve("windows") == "build.ps1 test" and mixed.resolve("linux") == "make test"
    assert Acceptance(os={"windows": "w"}).resolve("linux") is None
    assert tgt.label == "target unity-check" and plain.label == "pytest -q"


def test_bad_checks_are_refused_at_parse_time():
    for bad in ({}, {"os": {"amiga": "x"}}, {"target": "unity check; rm -rf /"}):
        with pytest.raises(ValueError):
            Acceptance(**bad)
    with pytest.raises(CardError):
        parse_card("<!-- fm:task -->\n```yaml\ngoal: build the quest log\nacceptance:\n- os: {beos: x}\n```")


def test_cards_round_trip_with_targets_and_generate():
    card = TaskCard(goal="add the quest log view", acceptance=[{"target": "unity-check"}, "make routes"],
                    generate=["make contracts"])
    again = parse_card(render_body(card))
    assert again.acceptance[0].target == "unity-check" and again.acceptance[1].cmd == "make routes"
    assert again.generate[0].cmd == "make contracts"
    assert "generate" not in TaskCard(goal="add the quest log view", acceptance=["x"]).to_yaml()


def test_scopes_overlap_compares_whole_path_segments():
    from workcard.util import scopes_overlap
    assert not scopes_overlap(["src/**"], ["src2/**"]) and not scopes_overlap(["Assets/UI/**"], ["Assets/UIKit/**"])
    assert scopes_overlap(["src/**"], ["src/a/b.txt"]) and scopes_overlap(["Assets/UI*"], ["Assets/UIKit/x.cs"])
    assert scopes_overlap(["**/*.cs"], ["docs/x.md"]) and scopes_overlap(["a/b.txt"], ["a/b.txt"])
    assert not scopes_overlap(["a/b.txt"], ["a/c.txt"])


def test_platform_key():
    assert platform_key("win32") == "windows" and platform_key("darwin") == "darwin"
    assert platform_key("linux") == "linux"


# -- matching and scopes (no git) ---------------------------------------------------------------------
def worker(tmp_path, platform="linux", **defaults):
    w, _ = offline_worker(tmp_path)
    w.cfg.defaults = {**w.cfg.defaults, **defaults}
    type(w).platform = property(lambda self: platform)      # noqa: B023  (per-test class patch, reset below)
    return w


@pytest.fixture(autouse=True)
def _reset_platform():
    yield
    Worker.platform = property(lambda self: platform_key())


def test_a_machine_without_a_command_for_every_check_does_not_take_the_card(tmp_path):
    card = TaskCard(goal="add the quest log view", acceptance=[{"target": "unity-check"}])
    w = worker(tmp_path, "linux")
    assert w.match(card, {}) is None and "No command for linux" in w._match_reason
    w.cfg.defaults["targets"] = TARGETS
    assert w.match(card, {}) == ("fake", "agent")
    win_only = TaskCard(goal="add the quest log view", acceptance=[{"os": {"windows": "build.ps1 smoke"}}])
    assert w.match(win_only, {}) is None
    gen_win_only = TaskCard(goal="add the quest log view", acceptance=["make test"],
                            generate=[{"os": {"windows": "build.ps1 contracts"}}])
    assert w.match(gen_win_only, {}) is None and "build.ps1 contracts" in w._match_reason


def test_agents_see_this_machines_commands_and_the_derived_paths(tmp_path):
    w = worker(tmp_path, "linux", targets=TARGETS, derived=["server/content/*.json"], generate=["make content"])
    card = TaskCard(goal="add the quest log view", acceptance=[{"target": "unity-check"}])
    eff = w.effective_card(card)
    assert eff["acceptance"] == [{"cmd": "make unity-check", "timeout_s": 900}]
    assert eff["generate"] == [{"cmd": "make content", "timeout_s": 900}]
    assert eff["scope"]["derived"] == ["server/content/*.json"]
    from workcard.adapters.claude import ClaudeAdapter
    allowed = ClaudeAdapter.allowed_tools(eff)                # least privilege uses the resolved commands
    assert "Bash(make unity-check)" in allowed and "Bash(make content)" in allowed


def test_generated_outputs_do_not_reserve_files(tmp_path):
    w = worker(tmp_path, derived=["server/content/*.json", "**/link.xml"])
    a = TaskCard(goal="add the Gunner's Path", acceptance=["x"],
                 scope={"paths": ["server/content/classes/gunner.mjs", "server/content/*.json"]})
    b = TaskCard(goal="add the Duelist's Path", acceptance=["x"],
                 scope={"paths": ["server/content/classes/duelist.mjs", "server/content/spells.json"]})
    assert w.claim_scope(a) == ["server/content/classes/gunner.mjs"]
    assert w.claim_scope(b) == ["server/content/classes/duelist.mjs"]
    only = TaskCard(goal="regenerate the content", acceptance=["x"], scope={"paths": ["server/content/*.json"]})
    assert w.claim_scope(only) == ["server/content/*.json"]          # nothing else: keep it as declared
    from workcard.util import scopes_overlap
    assert scopes_overlap(a.scope.paths, b.scope.paths) and not scopes_overlap(w.claim_scope(a), w.claim_scope(b))


def test_edits_to_derived_paths_are_not_reported_out_of_scope(tmp_path):
    from workcard.ledger import Ledger
    led = Ledger.create(tmp_path / "run", {"scope": {"paths": ["src/**"], "derived": ["gen/**"]}}, {"key": "k"})
    st = led.state()
    assert led._scope_msgs(st, "gen/all.txt") == []
    assert "outside the task scope" in led._scope_msgs(st, "docs/x.md")[0]


# -- end to end (real git) ----------------------------------------------------------------------------
def run_once(env, q, **defaults):
    cfg = env["make_cfg"]("lap1")
    cfg.defaults = {**cfg.defaults, **defaults}
    w = Worker(cfg, queue=q, log=lambda m: None)
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join()
    return w


def code_file(env, sha, path):
    clone = env.tmp / f"look-{sha[:8]}"
    if not clone.exists():
        git("clone", "-q", env["code"], str(clone))
    git("fetch", "-q", "origin", sha, cwd=clone)
    return git("show", f"{sha}:{path}", cwd=clone).stdout


def card(**kw):
    kw.setdefault("goal", "write src/quest.txt")
    kw.setdefault("scope", {"paths": ["src/**"]})
    kw.setdefault("acceptance", [REGEN, HAS_GEN])         # the check regenerates, as `make verify` does
    kw.setdefault("publish", "push")
    return render_body(TaskCard(**kw))


@pytest.mark.slow
def test_without_generate_a_regenerating_check_invalidates_the_evidence(env):
    q = FileQueue(env["qdir"])
    q.create("acme/app", "quest", card(), ["fm:ready"])
    w = run_once(env, q)
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "blocked"
    assert "worktree changed" in (w.control.task_run("acme/app#1")[2].get("evidence_invalid_reason") or "")


@pytest.mark.slow
def test_generate_puts_generated_files_in_the_tested_commit(env):
    q = FileQueue(env["qdir"])
    q.create("acme/app", "quest", card(generate=[REGEN]), ["fm:ready"])
    w = run_once(env, q, derived=["gen/**"])
    rec = w.control.task("acme/app#1")
    assert rec["state"] == "verified", w.control.task_run("acme/app#1")[2]
    sha = rec["verified"]["sha"]
    assert code_file(env, sha, "gen/all.txt") == code_file(env, sha, "src/quest.txt")
    _, _, result, evidence = w.control.task_run("acme/app#1")
    assert [s.get("phase") for s in result["stages"]] == ["generate", None, None] and evidence["valid"]


@pytest.mark.slow
def test_team_generate_applies_and_a_failing_generate_blocks_with_checks_unrun(env):
    q = FileQueue(env["qdir"])
    q.create("acme/app", "quest", card(), ["fm:ready"])
    q.create("acme/app", "other", card(goal="write src2/x.txt", scope={"paths": ["src2/**"]},
                                       generate=[f'"{PY}" -c "import sys; sys.exit(3)"']), ["fm:ready"])
    w = run_once(env, q, generate=[REGEN])
    assert w.control.task("acme/app#1")["state"] == "verified"           # the team's generate ran
    rec = w.control.task("acme/app#2")
    assert rec["state"] == "blocked"
    stages = w.control.task_run("acme/app#2")[2]["stages"]
    assert stages[0]["phase"] == "generate" and stages[0]["status"] == "failed"
    assert [s["status"] for s in stages[1:]] == ["unrun", "unrun"]


def test_a_defaults_table_keeps_the_binary_safe_forbid_list(tmp_path, monkeypatch):
    from workcard import config
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "team.toml").write_text('[defaults]\nderived = ["server/content/*.json"]\ngenerate = ["make content"]\n')
    (tmp_path / "worker.toml").write_text('host = "lap1"\n')
    cfg = config.load()
    assert cfg.defaults["derived"] == ["server/content/*.json"] and "**/*.prefab" in cfg.defaults["forbid"]
    (tmp_path / "control" / "team.toml").write_text('[defaults]\nforbid = ["**/*.unity"]\n')
    assert config.load().defaults["forbid"] == ["**/*.unity"]          # an explicit list still wins


def test_plain_os_names_and_common_tools_are_capabilities(tmp_path, monkeypatch):
    from workcard import resources
    from workcard.config import Config
    assert resources.has_caps(["os-windows", "python"], ["windows"]) and resources.has_caps(["os-darwin"], ["macos"])
    assert not resources.has_caps(["os-linux"], ["windows"])
    found = {"docker": "/usr/bin/docker", "dotnet": "/usr/bin/dotnet"}
    monkeypatch.setattr(resources.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(resources, "docker_up", lambda: True)          # docker counts only while its daemon answers
    caps = resources.detect_caps(Config(home=tmp_path))
    assert {"docker", "dotnet"} <= set(caps) and "make" not in caps


def test_planners_are_told_which_capabilities_exist(tmp_path):
    from workcard import planner
    from tests.test_studio_assets import LocalControl
    from workcard.config import Config
    from workcard.util import write_json
    cfg = Config(home=tmp_path / "home", host="lap1")
    (cfg.control_dir / "workers").mkdir(parents=True)
    write_json(cfg.control_dir / "workers" / "lap1.json", {"host": "lap1", "caps": ["os-windows", "docker", "unity-6000.6.1f1"]})
    write_json(cfg.control_dir / "workers" / "lap2.json", {"host": "lap2", "caps": ["os-linux", "dotnet"]})
    ctl = LocalControl(cfg)
    assert planner.known_caps(ctl) == ["docker", "dotnet", "os-linux", "os-windows", "unity-6000.6.1f1"]
    assert "{caps}" in planner.PLAN_PROMPT


def test_scopes_overlap_sees_the_literal_start_of_a_wildcard_in_the_last_segment():
    """2026-11-08: per-card handoff globs under one directory serialised the whole art lane."""
    from workcard.util import scopes_overlap
    assert not scopes_overlap(["docs/handoff/env-kit/741-*"], ["docs/handoff/env-kit/rock-3-*"])
    assert not scopes_overlap(["docs/handoff/env-kit/rock-3-*", "tools/a.py"], ["docs/handoff/env-kit/seawall-4-*", "tools/b.py"])
    assert scopes_overlap(["docs/handoff/env-kit/*"], ["docs/handoff/env-kit/rock-3-*"])          # one is open: may overlap
    assert scopes_overlap(["docs/handoff/env-kit/rock-*"], ["docs/handoff/env-kit/rock-3-*"])      # one literal start begins the other
    assert scopes_overlap(["docs/handoff/env-kit/rock-3-a.md"], ["docs/handoff/env-kit/rock-3-*"])
    assert scopes_overlap(["docs/handoff/**"], ["docs/handoff/env-kit/rock-3-*"])
    assert scopes_overlap(["Assets/UI*"], ["Assets/UIKit/x.cs"]) and scopes_overlap(["src/**"], ["src/a/b.txt"])

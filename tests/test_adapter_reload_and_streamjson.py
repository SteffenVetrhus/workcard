"""2026-11-09: Codex's Windows sandbox cannot reach %APPDATA% (fm, NuGet) and `work doctor` now says so; adapters and
vendors added in worker.toml or team.toml load without a worker restart (running runs keep theirs); generic CLIs
that print stream-json report tokens and their final result."""
import json
import sys
from pathlib import Path

import pytest

from workcard import config, doctor
from workcard.adapters import get_adapter
from workcard.adapters.base import GenericAdapter, RunContext
from workcard.ledger import Ledger
from workcard.queue import FileQueue
from workcard.worker import Running, Worker
from tests.test_studio_assets import LocalControl

PY = sys.executable.replace("\\", "/")


# -- 1. work doctor: codex sandbox vs %APPDATA% ---------------------------------------------------------------------
def _codex_cfg(args=None):
    adapters = {"codex": {"args": args}} if args is not None else {}
    return config.Config(home=Path("."), vendors=["claude", "codex"], adapters=adapters)


@pytest.fixture(autouse=True)
def _own_codex_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))      # never this machine's ~/.codex/config.toml


@pytest.fixture
def appdata(tmp_path):
    root = tmp_path / "Roaming"
    (root / "NuGet").mkdir(parents=True)
    (root / "NuGet" / "NuGet.Config").write_text("<configuration/>")
    fm = root / "uv" / "tools" / "foreman" / "Scripts" / "python.exe"
    return root, [str(tmp_path / ".local" / "bin" / "fm.exe"), str(fm)]


def test_doctor_explains_that_workspace_write_cannot_reach_appdata(appdata):
    root, fm = appdata
    out = doctor.codex_sandbox_checks(_codex_cfg(), appdata=str(root), fm_paths=fm)      # default args: workspace-write
    assert [c.name for c in out] == ["vendor codex sandbox"] and out[0].status == doctor.FAIL
    c = out[0]
    assert "--sandbox workspace-write" in c.detail and "%APPDATA%" in c.detail and "Ingen tilgang" in c.detail
    assert "NuGet.Config" in c.detail and "dotnet restore" in c.detail and "uv" in c.detail
    assert '[adapters.codex] args = ["--sandbox", "danger-full-access"]' in c.fix and "team.toml" in c.fix


def test_doctor_codex_sandbox_variants(appdata, tmp_path):
    root, fm = appdata
    assert doctor.codex_sandbox_checks(_codex_cfg(["--sandbox", "danger-full-access"]), appdata=str(root), fm_paths=fm) == []
    assert doctor.codex_sandbox_checks(_codex_cfg(["--dangerously-bypass-approvals-and-sandbox"]), appdata=str(root),
                                       fm_paths=fm) == []
    no_flag = doctor.codex_sandbox_checks(_codex_cfg(["--model", "gpt-5"]), appdata=str(root), fm_paths=fm)
    assert no_flag and "no --sandbox flag" in no_flag[0].detail and "read-only" in no_flag[0].detail
    # only work under %APPDATA% (no NuGet config): a warning, since reviews already write a verdict file instead of fm
    only_fm = doctor.codex_sandbox_checks(_codex_cfg(), appdata=str(root), fm_paths=fm, nuget_config=tmp_path / "none")
    assert only_fm[0].status == doctor.WARN and "`work`" in only_fm[0].detail
    # nothing under %APPDATA%: nothing to say; a vendor that is not codex: nothing either
    assert doctor.codex_sandbox_checks(_codex_cfg(), appdata=str(root), fm_paths=[str(tmp_path / "bin" / "fm.exe")],
                                       nuget_config=tmp_path / "none") == []
    claude_only = config.Config(home=Path("."), vendors=["claude"])
    assert doctor.codex_sandbox_checks(claude_only, appdata=str(root), fm_paths=fm) == []
    renamed = config.Config(home=Path("."), vendors=["codex-b"], adapters={"codex-b": {"kind": "codex"}})
    assert doctor.codex_sandbox_checks(renamed, appdata=str(root), fm_paths=fm)[0].name == "vendor codex-b sandbox"


def test_codex_sandbox_parsing():
    assert doctor.codex_sandbox(["--sandbox", "workspace-write"]) == "workspace-write"
    assert doctor.codex_sandbox(["--sandbox=danger-full-access"]) == "danger-full-access"
    assert doctor.codex_sandbox(["-s", "danger-full-access"]) == "danger-full-access"
    assert doctor.codex_sandbox(["-c", 'sandbox_mode="danger-full-access"']) == "danger-full-access"
    assert doctor.codex_sandbox([]) == "read-only"


# -- 2. vendors and adapters reload from worker.toml ---------------------------------------------------------------
def _home(tmp_path, monkeypatch, vendors, extra=""):
    home = tmp_path / "home"
    (home / "control").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    (home / "worker.toml").write_text(
        f'vendors = {json.dumps(vendors)}\n[queue]\nbackend = "file"\npath = "{(tmp_path / "q").as_posix()}"\n'
        f'[adapters.fake]\nkind = "generic"\ncommand = "{PY}"\n' + extra, encoding="utf-8")
    return home


AGY = f'[adapters.antigravity]\nkind = "generic"\ncommand = "{PY}"\nargs = ["-p", "--model", "gemini-3.8-flash-high"]\n'


def test_a_vendor_added_in_worker_toml_loads_on_the_next_tick(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, ["fake"])
    logs = []
    cfg = config.load()
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=logs.append)
    assert list(w.adapters) == ["fake"]
    _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY)
    config.reload_shared(cfg)
    w._sync_adapters()
    assert set(w.adapters) == {"fake", "antigravity"}
    assert w.adapters["antigravity"].args == ["-p", "--model", "gemini-3.8-flash-high"]
    assert any("added antigravity" in m for m in logs)
    # taken out again: no new work for it
    _home(tmp_path, monkeypatch, ["fake"], AGY)
    config.reload_shared(cfg)
    w._sync_adapters()
    assert list(w.adapters) == ["fake"]


def test_a_running_run_keeps_its_adapter_and_the_vendor_rebuilds_after(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY)
    cfg = config.load()
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lambda m: None)
    old = w.adapters["antigravity"]
    r = Running("acme/app#1", "run1", "antigravity", "agent", "acme/app", [], False, adapter=old)
    w.running[r.key] = r
    _home(tmp_path, monkeypatch, ["fake"], AGY.replace("gemini-3.8-flash-high", "gemini-4"))
    config.reload_shared(cfg)
    w._sync_adapters()
    assert "antigravity" not in w.adapters                     # removed: takes no new work, even while one runs
    assert w._adapter_of(r) is old                             # the run still has the adapter it started with
    _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY.replace("gemini-3.8-flash-high", "gemini-4"))
    config.reload_shared(cfg)
    w._sync_adapters()
    assert w.adapters["antigravity"].args[-1] == "gemini-4"   # back, with the new settings (the run pins the old one)
    _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY.replace("gemini-3.8-flash-high", "gemini-5"))
    config.reload_shared(cfg)
    r.adapter = None                                           # a vendor busy with a run waits for it to finish ...
    current = w.adapters["antigravity"]
    w._sync_adapters()
    assert w.adapters["antigravity"] is current and w._adapter_of(r) is current
    w.running.clear()                                          # ... and the next tick after it rebuilds the vendor
    w._sync_adapters()
    assert w.adapters["antigravity"].args[-1] == "gemini-5"


def test_vendors_need_no_restart_and_a_broken_worker_toml_keeps_the_old_settings(tmp_path, monkeypatch):
    assert config.needs_restart({"vendors": ["claude"]}, {"vendors": ["claude", "codex"]}) == []
    home = _home(tmp_path, monkeypatch, ["fake"])
    cfg = config.load()
    (home / "worker.toml").write_text('vendors = ["fake", \n', encoding="utf-8")   # half saved
    config.reload_shared(cfg)
    assert cfg.vendors == ["fake"] and any("could not be read" in m for m in cfg.warnings)


# -- 3. generic stream-json --------------------------------------------------------------------------------------
def _ctx(tmp_path, measures=("tokens",)):
    led = Ledger.create(tmp_path / "run", {"scope": {}}, {"key": "k"}, measures=set(measures))
    return RunContext("k", tmp_path, tmp_path / "run", "", led, tmp_path / "run" / "agent.log")


def _events(led):
    return [json.loads(l) for l in (led.dir / "ledger.jsonl").read_text().splitlines()]


GEMINI_LIKE = [
    {"type": "init", "session_id": "s1", "model": "gemini-3.8-flash-high"},
    {"type": "message", "role": "assistant", "content": "Looking", "delta": True},
    {"type": "tool_use", "tool_name": "run_shell_command", "tool_id": "t1", "parameters": {"command": "ls"}},
    {"type": "tool_result", "tool_id": "t1", "status": "success"},
    {"weird": ["shape"]}, [1, 2], "a string",
    {"type": "result", "status": "success", "response": "Done: the quest log opens.",
     "stats": {"total_tokens": 1234, "input_tokens": 1000, "output_tokens": 234, "tool_calls": 1}},
]


def test_generic_stream_json_reads_tokens_tools_and_the_result(tmp_path):
    a = get_adapter("antigravity", {"kind": "generic", "command": "agy", "output": "stream-json"})
    assert isinstance(a, GenericAdapter) and "tokens" in a.measures
    ctx = _ctx(tmp_path, a.measures)
    for ev in GEMINI_LIKE:
        a.on_line(json.dumps(ev) + "\n", ctx)
    a.on_line("not json at all\n", ctx)
    st = ctx.ledger.state()
    assert st["tokens"] == 1234 and st["tool_calls"] == 1
    results = [e for e in _events(ctx.ledger) if e["kind"] == "result"]
    assert results and results[0]["text"] == "Done: the quest log opens." and results[0]["is_error"] is False


def test_generic_stream_json_claude_shape_and_running_sum(tmp_path):
    a = GenericAdapter({"command": "x", "output": "stream-json"})
    ctx = _ctx(tmp_path)
    msg = {"id": "m1", "usage": {"input_tokens": 100, "output_tokens": 20},
           "content": [{"type": "text", "text": "hi"}, {"type": "tool_use", "name": "Bash"}]}
    for ev in ({"type": "assistant", "message": msg}, {"type": "assistant", "message": msg},     # same message twice
               {"type": "assistant", "message": {**msg, "id": "m2", "content": []}}):
        a.on_line(json.dumps(ev), ctx)
    assert ctx.ledger.state()["tokens"] == 240 and ctx.ledger.state()["tool_calls"] == 2
    a.on_line(json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.5,
                          "usage": {"input_tokens": 300, "output_tokens": 40, "cache_creation_input_tokens": 10}}), ctx)
    st = ctx.ledger.state()
    assert st["tokens"] == 350 and st["usd"] == 0.5


def test_generic_text_output_parses_nothing_and_a_bad_output_is_refused(tmp_path):
    a = GenericAdapter({"command": "x"})
    assert a.measures == ()
    ctx = _ctx(tmp_path, ())
    a.on_line(json.dumps(GEMINI_LIKE[-1]), ctx)
    assert ctx.ledger.state()["tokens"] is None
    with pytest.raises(ValueError):
        GenericAdapter({"command": "x", "output": "jsonl-ish"})


def test_two_runs_of_one_generic_vendor_keep_separate_sums(tmp_path):
    a = GenericAdapter({"command": "x", "output": "stream-json"})
    c1, c2 = _ctx(tmp_path / "a"), _ctx(tmp_path / "b")
    a.on_line(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}), c1)
    a.on_line(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 0}}), c2)
    assert c1.ledger.state()["tokens"] == 15 and c2.ledger.state()["tokens"] == 7


def test_generic_stream_json_end_to_end_through_launch(tmp_path):
    script = tmp_path / "agy.py"
    script.write_text("import json, sys\nsys.stdin.read()\n"
                      + "".join(f"print(json.dumps({ev!r}))\n" for ev in GEMINI_LIKE if isinstance(ev, dict)))
    a = GenericAdapter({"command": sys.executable, "args": [str(script)], "output": "stream-json"})
    (tmp_path / "wt").mkdir()
    ctx = _ctx(tmp_path, a.measures)
    ctx.worktree = tmp_path / "wt"
    ctx.prompt = "do the card"
    a.consume(a.launch(ctx), ctx)
    assert ctx.ledger.state()["tokens"] == 1234
    assert "quest log opens" in ctx.log_path.read_text()


# -- review round 1 (PR #53): a reload keeps the old settings; the parser never raises; quieter, sharper checks ------
@pytest.mark.parametrize("cut", ["empty", "blank", "missing", "multibyte"])
def test_a_cut_off_worker_toml_keeps_the_old_vendors_and_warns(tmp_path, monkeypatch, cut):
    home = _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY)
    cfg = config.load()
    path = home / "worker.toml"
    if cut == "empty":
        path.write_text("", encoding="utf-8")
    elif cut == "blank":
        path.write_text("\n  \n", encoding="utf-8")
    elif cut == "missing":
        path.unlink()
    else:
        path.write_bytes('vendors = ["fake", "antigrå'.encode("utf-8")[:-1])     # a write cut inside a character
    config.reload_shared(cfg)
    assert cfg.vendors == ["fake", "antigravity"] and "antigravity" in cfg.adapters
    assert any("keeping the settings already loaded" in m for m in cfg.warnings)
    _home(tmp_path, monkeypatch, ["fake"])                                         # whole again: it applies
    config.reload_shared(cfg)
    assert cfg.vendors == ["fake"]


@pytest.mark.parametrize("line", [
    {"message": {"id": ["x"], "usage": {"input_tokens": 5}}},
    {"message": {"id": {"a": 1}, "usage": {"input_tokens": 5}}},
    {"usage": {"input_tokens": 1e400}},
    {"type": "result", "usage": {"input_tokens": float("nan")}, "total_cost_usd": float("inf")},
    {"type": "result", "stats": {"total_tokens": -5}, "num_turns": [1]},
    {"message": {"id": "m", "usage": {"input_tokens": "lots"}, "content": [None, 3, {"type": "tool_use", "name": {}}]}},
])
def test_the_stream_json_parser_never_raises(tmp_path, line):
    a = GenericAdapter({"command": "x", "output": "stream-json"})
    ctx = _ctx(tmp_path)
    a.on_line(json.dumps(line).replace("Infinity", "1e400"), ctx)
    a.on_line("[" * 100000, ctx)                          # nested junk
    a.on_line("9" * 6000, ctx)                             # a huge integer literal
    a.on_line(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3}}), ctx)
    if line.get("type") != "result":                       # after the final event nothing more counts
        assert ctx.ledger.state()["tokens"] >= 3           # and it still counts what follows


@pytest.mark.parametrize("usd", [True, float("nan"), float("inf"), "0.5", -1])
def test_only_finite_numbers_are_dollars(tmp_path, usd):
    a = GenericAdapter({"command": "x", "output": "stream-json"})
    ctx = _ctx(tmp_path)
    a.on_line(json.dumps({"type": "result", "usage": {"input_tokens": 4}, "total_cost_usd": usd, "num_turns": True}), ctx)
    usage = [e for e in _events(ctx.ledger) if e["kind"] == "usage"]
    assert ctx.ledger.state()["usd"] is None and usage[0]["usd"] is None and usage[0]["num_turns"] is None


def test_a_parser_error_is_logged_and_the_drain_goes_on(tmp_path):
    class Broken(GenericAdapter):
        def on_line(self, line, ctx):
            raise RuntimeError("boom")
    script = tmp_path / "talk.py"
    script.write_text("import sys\nsys.stdin.read()\nfor i in range(3):\n    print(f'line {i}')\n")
    a = Broken({"command": sys.executable, "args": [str(script)]})
    a.name = "agy"
    (tmp_path / "wt").mkdir()
    ctx = _ctx(tmp_path)
    ctx.worktree = tmp_path / "wt"
    proc = a.launch(ctx)
    a.consume(proc, ctx)
    log = ctx.log_path.read_text()
    assert "line 0" in log and "line 2" in log and proc.returncode == 0
    assert log.count("could not parse the output (RuntimeError: boom)") == 1


def test_a_deferred_change_is_logged_once_and_rebuilds_nothing_else(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY)
    cfg = config.load()
    logs = []
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=logs.append)
    r = Running("acme/app#1", "run1", "antigravity", "agent", "acme/app", [], False, adapter=w.adapters["antigravity"])
    w.running[r.key] = r
    fake = w.adapters["fake"]
    _home(tmp_path, monkeypatch, ["fake", "antigravity"], AGY.replace("gemini-3.8-flash-high", "gemini-4"))
    config.reload_shared(cfg)
    logs.clear()
    w._sync_adapters()
    fake = w.adapters["fake"]
    for _ in range(3):
        w._sync_adapters()
    assert len([m for m in logs if "adapter settings changed" in m]) == 1
    assert w.adapters["fake"] is fake                      # an unchanged vendor is not rebuilt each tick
    w.running.clear()
    w._sync_adapters()
    assert w.adapters["antigravity"].args[-1] == "gemini-4" and w.adapters["fake"] is not None


def test_doctor_reads_config_equals_and_the_codex_config(appdata, tmp_path):
    root, fm = appdata
    assert doctor.codex_sandbox(["--config=sandbox_mode=danger-full-access"]) == "danger-full-access"
    assert doctor.codex_sandbox(["-c", "sandbox_mode = 'danger-full-access'"]) == "danger-full-access"
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text('model = "gpt-5"\nsandbox_mode = "danger-full-access"\n', encoding="utf-8")
    assert doctor.codex_sandbox_checks(_codex_cfg(["--model", "gpt-5"]), appdata=str(root), fm_paths=fm) == []
    flag_wins = doctor.codex_sandbox_checks(_codex_cfg(), appdata=str(root), fm_paths=fm)    # --sandbox workspace-write
    assert flag_wins and "--sandbox workspace-write" in flag_wins[0].detail
    (home / "config.toml").write_text('sandbox_mode = "workspace-write"\n', encoding="utf-8")
    named = doctor.codex_sandbox_checks(_codex_cfg(["--model", "gpt-5"]), appdata=str(root), fm_paths=fm)
    assert named and 'sandbox_mode = "workspace-write"' in named[0].detail


# -- #895: agy -p takes its prompt as an argument and never reads stdin ---------------------------------------------
def _run_ctx(tmp_path, prompt="do card #895"):
    (tmp_path / "wt").mkdir(exist_ok=True)
    ctx = _ctx(tmp_path)
    ctx.worktree, ctx.prompt = tmp_path / "wt", prompt
    return ctx


def test_prompt_file_and_arg_placeholders(tmp_path):
    ctx = _run_ctx(tmp_path, "build {prompt} the quest log")
    f = GenericAdapter({"command": "agy", "prompt": "file", "args": ["-p", "Read {prompt_file} and do it."]})
    cmd = f.build_command(ctx)
    path = ctx.run_dir / "PROMPT.md"
    assert cmd == ["agy", "-p", f"Read {path} and do it."] and path.read_text(encoding="utf-8") == ctx.prompt
    assert GenericAdapter({"command": "agy", "prompt": "file", "args": ["-p"]}).build_command(ctx) == ["agy", "-p", str(path)]
    a = GenericAdapter({"command": "agy", "prompt": "arg", "args": ["-p", "{prompt}", "--model", "m"]})
    assert a.build_command(ctx) == ["agy", "-p", "build {prompt} the quest log", "--model", "m"]   # substituted once
    assert GenericAdapter({"command": "agy", "prompt": "arg", "args": ["-p"]}).build_command(ctx)[-1] == ctx.prompt
    assert GenericAdapter({"command": "agy"}).prompt_mode == "stdin"
    with pytest.raises(ValueError):
        GenericAdapter({"command": "agy", "prompt": "clipboard"})


def test_prompt_file_end_to_end_gives_no_stdin(tmp_path):
    script = tmp_path / "agy.py"
    script.write_text("import sys\nprint('stdin:', repr(sys.stdin.read()))\n"
                      "print('prompt:', open(sys.argv[2], encoding='utf-8').read())\n")
    a = GenericAdapter({"command": sys.executable, "prompt": "file", "args": [str(script), "-p", "{prompt_file}"]})
    ctx = _run_ctx(tmp_path)
    proc = a.launch(ctx)
    a.consume(proc, ctx)
    log = ctx.log_path.read_text()
    assert "stdin: ''" in log and "prompt: do card #895" in log and proc.returncode == 0


CLOSES_STDIN = "import os, sys, time\nos.close(0)\ntime.sleep(0.5)\nprint('Error: no prompt given')\n"


def test_a_cli_that_closes_stdin_does_not_crash_the_run(tmp_path):
    script = tmp_path / "agy.py"
    script.write_text(CLOSES_STDIN)
    a = GenericAdapter({"command": sys.executable, "args": [str(script)]})
    a.name = "antigravity"
    ctx = _run_ctx(tmp_path, "x" * 2_000_000)            # far more than a pipe buffer: the write must fail
    proc = a.launch(ctx)
    a.consume(proc, ctx)
    log = ctx.log_path.read_text()
    assert "Error: no prompt given" in log and ctx.parse.get("stdin_closed")
    assert 'prompt = "file"' in log


def test_the_worker_blocks_a_run_whose_agent_never_took_the_prompt_as_tooling(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from workcard.taskspec import TaskCard
    script = tmp_path / "agy.py"
    script.write_text(CLOSES_STDIN)
    _home(tmp_path, monkeypatch, ["antigravity"],
          f'[adapters.antigravity]\nkind = "generic"\ncommand = "{PY}"\nargs = ["{script.as_posix()}"]\n')
    cfg = config.load()
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lambda m: None)
    r = Running("acme/app#895", "run1", "antigravity", "agent", "acme/app", [], False, adapter=w.adapters["antigravity"])
    card = TaskCard(goal="open the quest log", acceptance=["true"])
    ctx = _run_ctx(tmp_path)
    w._run_agent(SimpleNamespace(key=r.key), card, r, ctx.worktree, ctx.run_dir, ctx.ledger, "y" * 2_000_000)
    assert r.agent_exit and r.agent_exit["stdin_closed"] and r.agent_exit["code"] == 0
    cause = w._tooling_cause(card, r, ctx.run_dir, "blocked", False, True)
    assert cause["kind"] == "prompt-delivery"
    assert "Error: no prompt given" in cause["reason"] and 'prompt = "file"' in cause["reason"]
    assert "[adapters.antigravity]" in cause["reason"]


# -- agy's real stream-json (one real run, 2026-11-09: `agy -p ... --output-format stream-json`) -------------------
AGY_EVENTS = Path(__file__).parent / "fixtures" / "agy-stream-json.jsonl"


def test_agy_stream_json_records_usage_turns_result_and_model(tmp_path):
    a = get_adapter("antigravity", {"kind": "generic", "command": "agy", "output": "stream-json", "prompt": "file"})
    ctx = _ctx(tmp_path, a.measures)
    lines = AGY_EVENTS.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    for line in lines:
        a.on_line(line + "\n", ctx)
    st, events = ctx.ledger.state(), _events(ctx.ledger)
    assert st["tokens"] == 7116                                   # the step's usage and the result total: not 14232
    usage = [e for e in events if e["kind"] == "usage"]
    assert len(usage) == 1 and usage[0]["tokens_total"] == 7116 and usage[0]["num_turns"] == 1
    result = [e for e in events if e["kind"] == "result"]
    assert len(result) == 1 and result[0]["text"] == "PONG\n" and result[0]["is_error"] is False
    assert [e["model"] for e in events if e["kind"] == "model"] == ["gemini-3.8-flash-high"]


def test_agy_steps_count_once_and_sum_before_the_result(tmp_path):
    a = GenericAdapter({"command": "agy", "output": "stream-json"})
    ctx = _ctx(tmp_path)
    step = lambda i, n: json.dumps({"event": "step_update", "step_update": {
        "conversation_id": "c", "step_index": i, "state": "DONE", "usage": {"total_tokens": n}}})
    for line in (step(1, 100), step(1, 100), step(2, 50), step(1, 120)):   # resent and grown: 120 + 50
        a.on_line(line, ctx)
    assert ctx.ledger.state()["tokens"] == 170
    a.on_line(json.dumps({"event": "result", "result": {"status": "ERROR", "response": "gave up", "usage": {"total_tokens": 200}}}), ctx)
    st = ctx.ledger.state()
    result = [e for e in _events(ctx.ledger) if e["kind"] == "result"]
    assert st["tokens"] == 200 and result[0]["is_error"] is True

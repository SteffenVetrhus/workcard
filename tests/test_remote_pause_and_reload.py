"""Workcard #67 (2026-11-27): a host kept running the whole-suite full check for hours after team.toml set
`full_check_every = 0`, and there was no way to stop one machine from another.

What was true: `[merge]`, `[notify]`, `[studio]` and `[teams]` were already re-read on every tick (config.RELOADABLE,
and the merge queue, notifier and studio read `worker.cfg` each time they run), but `[slots]` was read only at start,
and no settings change left a line in the log, so nobody could tell whether a worker had the new settings. Now
`[slots]` reloads too and the tick logs one line naming what changed. `work pause --host NAME` / `work resume --host NAME`
store a pause for one machine in the control repo; that worker claims nothing on its next tick and finishes what it
runs, and its heartbeat and `work status` say who paused it. With people configured only the director or a coordinator
may do it. `[merge] hosts` names the machines that may take the merge queue at all."""
import sys

import pytest

from workcard import cli, config, hostpause, mergeq, studio
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.util import iso, read_json, write_json
from workcard.worker import Worker
from tests.test_notify_path import ADDRESS, VAR, web  # noqa: F401  (fixture)
from tests.test_studio_assets import LocalControl

TEAM = """[merge]
queue = true
full_check = "dotnet test server"
full_check_every = 5
[notify]
digest_at = "08:00"
[studio]
name = "Studio"
[teams.engine]
name = "Engine"
lead = "codex"
"""
MACHINE = """host = "WIN"
vendors = ["fake"]
[slots]
agent = 2
[adapters.fake]
kind = "generic"
command = "{py}"
[queue]
backend = "file"
path = "{q}"
"""


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FOREMAN_HOME", str(home))
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (home / "control" / d).mkdir(parents=True, exist_ok=True)
    (home / "control" / "team.toml").write_text(TEAM, encoding="utf-8")
    py, q = sys.executable.replace("\\", "/"), str(tmp_path / "q").replace("\\", "/")
    (home / "worker.toml").write_text(MACHINE.format(py=py, q=q), encoding="utf-8")
    cfg = config.load()
    lines = []
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lines.append)
    return cfg, w, lines, home, py, q


def test_merge_slots_notify_studio_and_teams_reach_a_running_worker_with_one_log_line(loaded):
    cfg, w, lines, home, py, q = loaded
    assert w._reload_settings() == [] and not any("settings changed" in l for l in lines)
    (home / "control" / "team.toml").write_text(TEAM.replace("full_check_every = 5", "full_check_every = 0")
                                                .replace('"08:00"', '"09:00"').replace('"Studio"', '"Northwind"')
                                                .replace('lead = "codex"', 'lead = "claude"'), encoding="utf-8")
    (home / "worker.toml").write_text(MACHINE.format(py=py, q=q).replace("agent = 2", "agent = 4\napi = 2"),
                                      encoding="utf-8")
    changed = w._reload_settings()
    assert set(changed) == {"merge", "notify", "studio", "teams", "slots"}
    assert mergeq.settings(cfg)["full_check_every"] == 0
    assert cfg.slots["agent"] == 4 and cfg.slots["api"] == 2
    assert cfg.notify["digest_at"] == "09:00" and cfg.studio["name"] == "Northwind"
    assert studio.teams(cfg)["engine"].lead == "claude"
    (said,) = [l for l in lines if "settings changed" in l]
    assert "merge" in said and "slots" in said and "new work uses them" in said
    assert w._reload_settings() == []                                  # said once, not on every tick


# 2026-11-28: a team.toml that did not parse was read as "no team settings", so a reload emptied repos, merge and
# prefer on every running worker, with no line in the log
def test_a_team_file_that_does_not_parse_keeps_a_running_workers_settings_and_is_said_once(loaded):
    cfg, w, lines, home, py, q = loaded
    team = home / "control" / "team.toml"
    merge, teams = dict(cfg.merge), dict(cfg.teams)
    team.write_text(TEAM.replace("queue = true", "queue = tru"), encoding="utf-8")       # a typo in a pushed edit
    assert w._reload_settings() == [] and w._reload_settings() == []
    assert cfg.merge == merge and cfg.teams == teams and cfg.studio["name"] == "Studio" and cfg.slots["agent"] == 2
    said = [l for l in lines if "team.toml is not valid TOML" in l]
    assert len(said) == 1 and "line 2" in said[0] and "keeping the settings already loaded" in said[0]
    assert len([x for x in cfg.warnings if "team.toml is not valid TOML" in x]) == 1
    team.write_text(TEAM + "[cards\n", encoding="utf-8")                                 # another error: said again, once
    assert w._reload_settings() == [] and w._reload_settings() == []
    assert len([l for l in lines if "team.toml is not valid TOML" in l]) == 2 and cfg.merge == merge
    team.write_text(TEAM.replace("full_check_every = 5", "full_check_every = 0"), encoding="utf-8")   # repaired
    assert w._reload_settings() == ["merge"] and mergeq.settings(cfg)["full_check_every"] == 0


def test_a_team_file_that_does_not_parse_is_one_owner_notice(loaded, web, monkeypatch):
    cfg, w, lines, home, py, q = loaded
    team = home / "control" / "team.toml"
    team.write_text(TEAM.replace('digest_at = "08:00"', f'discord_webhook_env = "{VAR}"'), encoding="utf-8")
    monkeypatch.setenv(VAR, ADDRESS)
    w._reload_settings()
    assert web.posts == []
    team.write_text(TEAM.replace("queue = true", "queue = tru"), encoding="utf-8")
    w._reload_settings()
    w._reload_settings()
    other = Worker(config.load(home / "worker.toml"), queue=w.queue, control=w.control, log=lambda m: None)
    other.cfg.notify = dict(cfg.notify)                    # another machine that was running before the edit
    other._reload_settings()
    assert len(web.posts) == 1 and "team.toml does not parse" in web.posts[0] and "work team edit" in web.posts[0]
    assert str(home) not in web.posts[0]                   # the parser's message, not this machine's path
    (rec,) = [read_json(p) for p in (home / "control" / "notify").glob("*.json")]
    assert rec["kind"] == "owner" and rec["sent"] is True


def test_merge_hosts_restricts_who_takes_the_merge_queue(loaded):
    cfg, w, lines, home, py, q = loaded
    assert mergeq.queue_here(cfg) and mergeq.full_check_here(cfg)       # not set: any machine, as before
    cfg.merge = {**cfg.merge, "hosts": ["lap1"]}
    assert not mergeq.queue_here(cfg) and not mergeq.full_check_here(cfg)
    started = []
    mergeq_cls = mergeq.MergeQueue
    try:
        mergeq.MergeQueue = lambda worker: started.append(worker) or (_ for _ in ()).throw(AssertionError("merged"))
        w._run_merge_queue(once=True)
        assert started == []                                          # WIN is not in [merge] hosts
    finally:
        mergeq.MergeQueue = mergeq_cls
    cfg.merge = {**cfg.merge, "hosts": ["win"]}                        # case is ignored
    assert mergeq.queue_here(cfg)
    assert mergeq.merge_problems({"hosts": "WIN"}) and mergeq.merge_problems({"hosts": []})
    assert mergeq.merge_problems({"hosts": ["WIN"]}) == []
    assert any("[merge] hosts must be a list" in p for p in studio.problems({"merge": {"hosts": "WIN"}}))


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="WIN", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def heartbeat_info(w):
    seen = {}
    w.control.heartbeat = lambda runs, info: seen.update(info) or set()
    w._last_hb_write -= 61
    w._last_hb_state = None
    w.heartbeat()
    return seen


def test_a_remote_pause_stops_only_the_named_worker_and_shows_in_its_heartbeat_and_status(world):
    from workcard.board import status_lines
    cfg, q, ctl, w = world
    hostpause.pause(ctl, "lap1", "me", "not this one")
    assert not w.paused and w.host_pause is None                       # another machine's pause
    w.tick(once=True)
    assert "Paused from" not in w._idle
    hostpause.pause(ctl, "win", "me", "dotnet test fails here")        # names compare without case
    assert w.paused and not w.paused_here
    assert w.tick(once=True) == 0 and "Paused from the control repo, paused by me" in w._idle
    assert "dotnet test fails here" in w._idle and "work resume --host WIN" in w._idle
    info = heartbeat_info(w)
    assert info["paused"] is True and info["host_paused"]["reason"] == "dotnet test fails here"
    assert info["paused_reason"].startswith("paused by me since")
    write_json(cfg.control_dir / "workers" / "WIN.json", {**info, "heartbeat": iso()})
    lines = status_lines(cfg, q, ctl)
    assert any("WIN" in l and "PAUSED from the control repo, paused by me" in l and "work resume --host WIN" in l
               for l in lines), lines
    assert any(l.strip().startswith("lap1") and "not picked up yet" in l for l in lines)   # no such worker yet
    assert hostpause.resume(ctl, "WIN", "me") and not hostpause.resume(ctl, "WIN", "me")
    assert not w.paused and heartbeat_info(w)["host_paused"] is None


def test_fm_pause_host_is_open_without_people_and_follows_the_release_rule_with_them(world, monkeypatch, capsys):
    cfg, q, ctl, w = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setenv("FOREMAN_USER", "erin")
    cli.main(["pause", "--host", "WIN", "--reason", "play-testing"])
    assert hostpause.get(ctl.root, "WIN")["by"] == "erin" and "WIN paused by erin" in capsys.readouterr().out
    cli.main(["resume", "--host", "WIN"])
    assert hostpause.get(ctl.root, "WIN") is None
    cfg.studio = {"director": "alice", "coordinators": ["carol"]}      # people configured from here on
    cfg.teams = {"engine": {"name": "Engine", "lead": "codex", "owners": ["erin"]}}
    with pytest.raises(SystemExit) as e:                               # a team owner is not enough
        cli.main(["pause", "--host", "WIN"])
    assert "only the director (alice) or a coordinator (carol) may pause or resume the worker on WIN" in str(e.value.code)
    assert hostpause.get(ctl.root, "WIN") is None
    monkeypatch.setenv("FOREMAN_USER", "carol")
    cli.main(["pause", "--host", "WIN"])
    assert hostpause.get(ctl.root, "WIN")["by"] == "carol"
    monkeypatch.setenv("FOREMAN_USER", "erin")
    with pytest.raises(SystemExit):
        cli.main(["resume", "--host", "WIN"])
    monkeypatch.setenv("FOREMAN_USER", "alice")
    cli.main(["resume", "--host", "WIN"])
    assert hostpause.get(ctl.root, "WIN") is None


# 2026-11-28: while team.toml did not parse a reload returned early, so an edit to worker.toml (removing a vendor that
# misbehaves) waited for the team file to be repaired
def test_worker_toml_changes_apply_while_the_team_file_does_not_parse(loaded):
    cfg, w, lines, home, py, q = loaded
    team = home / "control" / "team.toml"
    team.write_text('prefer = ["fake", "codex"]\n[[repos]]\nname = "acme/app"\n' + TEAM, encoding="utf-8")
    assert w._reload_settings() and [r.name for r in cfg.repos] == ["acme/app"]
    merge, prefer = dict(cfg.merge), list(cfg.prefer)
    assert prefer == ["fake", "codex"] and cfg.vendors == ["fake"]
    team.write_text('prefer = ["fake"\n' + TEAM, encoding="utf-8")                 # a typo in a pushed edit
    (home / "worker.toml").write_text(MACHINE.format(py=py, q=q).replace('["fake"]', '["fake", "claude"]'), encoding="utf-8")
    w._reload_settings()
    assert cfg.vendors == ["fake", "claude"]                                         # the machine file's new value
    assert [r.name for r in cfg.repos] == ["acme/app"] and cfg.merge == merge and cfg.prefer == prefer   # the team's last good
    assert len([l for l in lines if "team.toml is not valid TOML" in l]) == 1
    (home / "worker.toml").write_text(MACHINE.format(py=py, q=q), encoding="utf-8")   # and again: the vendor is removed
    w._reload_settings()
    assert cfg.vendors == ["fake"] and cfg.prefer == prefer and cfg.merge == merge
    team.write_text(TEAM, encoding="utf-8")                                           # repaired: the file is read again
    w._reload_settings()
    assert cfg.repos == [] and cfg.prefer == []

"""2026-11-26, the notice path (audit findings 1 and 10): in four days no Discord message had ever been delivered and
nothing said so. The webhook variable was set after the worker's logon, so the worker never saw it; a failed post was
never tried again; "the director could not decide" told nobody; a machine that went silent told nobody; a dead
supervisor stayed dead until the next logon. No test here talks to a real webhook or reads the real registry."""
import json
import sys
import urllib.error
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from workcard import cli, config, doctor, notify, service
from workcard.config import Config, RepoCfg
from workcard.notify import Notifier
from workcard.queue import FileQueue
from workcard.util import iso, now, read_json, write_json
from workcard.worker import Worker
from tests.test_auto_director import amend, escalate, file_blocked, make_world
from tests.test_studio_assets import LocalControl

VAR = "FM_TEST_NOTICE_HOOK"
ADDRESS = "https://discord.invalid/api/webhooks/1/SECRET-TOKEN-0099"
REAL_REGISTRY_ENV = notify._registry_env          # conftest replaces it for every test; this is the real one
EVENT = ("stalled", "stalled:test:1", "⏸️ **Workcard has stopped** (test event)")


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b""


@pytest.fixture
def web(monkeypatch):
    w = NS(posts=[], urls=[], fail=None)

    def urlopen(req, timeout=None):
        if w.fail is not None:
            raise w.fail
        w.urls.append(req.full_url)
        w.posts.append(json.loads(req.data)["content"])
        return _Resp()
    monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv(VAR, raising=False)
    return w


@pytest.fixture
def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 adapters={"fake": {"kind": "generic", "command": sys.executable}}, repos=[RepoCfg("acme/app")],
                 reviewers=["me"], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0,
                 notify={"discord_webhook_env": VAR})
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl = LocalControl(cfg)
    log = []
    return NS(cfg=cfg, ctl=ctl, log=log, n=Notifier(cfg, ctl, log.append))


def records(ctl):
    return [read_json(p) for p in sorted((ctl.root / "notify").glob("*.json"))]


def http_error(code):
    return urllib.error.HTTPError(ADDRESS, code, "nope", {}, None)


# -- 1. the variable is read when a notice is sent, from the registry too --------------------------------------------
def test_a_variable_set_after_the_worker_started_is_found_in_the_registry(world, web, monkeypatch):
    assert not world.n.enabled and world.n.url is None
    monkeypatch.setattr(notify, "_registry_env", lambda name: ADDRESS if name == VAR else None)
    assert world.n.enabled                                 # the same Notifier object: nothing was cached at its start
    assert world.n.deliver([EVENT]) == [EVENT[2]]
    assert web.urls == [ADDRESS] and notify.webhook_url(world.cfg) == (ADDRESS, "registry")
    monkeypatch.setenv(VAR, "https://discord.invalid/api/webhooks/2/FROM-PROCESS")
    assert notify.webhook_url(world.cfg)[1] == "process"   # what the process has wins


def test_the_registry_is_read_user_first_then_machine(monkeypatch):
    asked = []
    values = {("HKCU", "Environment", VAR): "  ", ("HKLM", notify._REGISTRY_ENV[1][1], VAR): ADDRESS}

    class Key:
        def __init__(self, hive, sub):
            self.at = (hive, sub)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def query(key, name):
        asked.append(key.at[0])
        if (*key.at, name) not in values:
            raise FileNotFoundError(name)
        return values[(*key.at, name)], 1
    fake = NS(HKEY_CURRENT_USER="HKCU", HKEY_LOCAL_MACHINE="HKLM", OpenKey=Key, QueryValueEx=query)
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(notify, "_WINDOWS", True)
    assert REAL_REGISTRY_ENV(VAR) == ADDRESS and asked == ["HKCU", "HKLM"]        # an empty User value is no value
    values[("HKCU", "Environment", VAR)] = "https://discord.invalid/user"
    assert REAL_REGISTRY_ENV(VAR) == "https://discord.invalid/user"
    assert REAL_REGISTRY_ENV("FM_TEST_NOT_THERE") is None
    monkeypatch.setattr(notify, "_WINDOWS", False)
    assert REAL_REGISTRY_ENV(VAR) is None                                        # other systems have no registry


# -- 2. a notice that cannot be sent is never silent -----------------------------------------------------------------
def test_a_missing_variable_is_logged_with_its_name_and_the_notice_is_kept(world, web, monkeypatch):
    assert world.n.deliver([EVENT]) == [] and web.posts == []
    (line,) = world.log
    assert VAR in line and "is not set" in line and "kept for a later try" in line
    (rec,) = records(world.ctl)
    assert rec["sent"] is False and rec["tries"] == 0 and rec["id"] == EVENT[1]
    assert world.n.retry_pending() == []                                          # still no variable: nothing to do
    monkeypatch.setattr(notify, "_registry_env", lambda name: ADDRESS)            # the owner sets it; no restart
    other = Notifier(Config(**{**world.cfg.__dict__, "host": "lap2"}), world.ctl)
    assert other.retry_pending() == [EVENT[2]] and web.posts == [EVENT[2]]        # any machine with the variable sends it
    assert world.n.retry_pending() == [] and world.n.deliver([EVENT]) == [] and len(web.posts) == 1
    assert records(world.ctl)[0]["sent"] is True and "text" not in records(world.ctl)[0]


def test_a_value_that_is_no_address_is_a_reason_too(world, web, monkeypatch):
    monkeypatch.setenv(VAR, "not-an-address")
    assert not world.n.enabled and "is not an http(s) address" in world.n.problem()
    assert "not-an-address" not in world.n.problem()
    world.cfg.notify = {}
    assert world.n.problem() is None and world.n.deliver([EVENT]) == []           # notices off on purpose: no word
    assert records(world.ctl) == [] and world.log == []


@pytest.mark.parametrize("error, reason", [
    (http_error(404), "HTTP 404"),
    (urllib.error.URLError(TimeoutError(f"timed out reaching {ADDRESS}")), "URLError: TimeoutError"),
    (ConnectionResetError(f"reset by {ADDRESS}"), "ConnectionResetError"),
])
def test_a_failed_post_is_logged_with_its_reason_and_never_the_address(world, web, monkeypatch, error, reason):
    monkeypatch.setenv(VAR, ADDRESS)
    web.fail = error
    assert world.n.deliver([EVENT]) == []
    (line,) = world.log
    assert f"discord post failed ({reason})" in line and "tried again later" in line
    assert "SECRET-TOKEN" not in line and "discord.invalid" not in line
    (rec,) = records(world.ctl)
    assert rec["sent"] is False and rec["error"] == reason and "SECRET-TOKEN" not in json.dumps(rec)


# -- 3. a failed post is retried, bounded, persisted, never doubled --------------------------------------------------
def test_a_failed_post_is_tried_again_on_a_later_pass_and_sent_once(world, web, monkeypatch):
    monkeypatch.setenv(VAR, ADDRESS)
    web.fail = http_error(503)
    assert world.n.deliver([EVENT]) == []
    web.fail = None
    assert world.n.retry_pending() == [] and web.posts == []                      # not yet: one minute after the first
    later = now() + timedelta(seconds=61)
    restarted = Notifier(world.cfg, LocalControl(world.cfg), world.log.append)    # a new process reads the same record
    assert restarted.retry_pending(later) == [EVENT[2]] and web.posts == [EVENT[2]]
    (rec,) = records(world.ctl)
    assert rec["sent"] is True and rec["tries"] == 2
    far = later + timedelta(hours=5)
    assert restarted.retry_pending(far) == [] and world.n.retry_pending(far) == []
    assert world.n.deliver([EVENT]) == [] and len(web.posts) == 1                 # and the scan does not send it again


def test_the_wait_between_tries_grows_and_the_tries_end(world, web, monkeypatch):
    assert [notify.retry_gap_s(n) for n in (1, 2, 3, 6, 7, 19)] == [60, 120, 240, 1800, 1800, 1800]
    monkeypatch.setenv(VAR, ADDRESS)
    web.fail = http_error(500)
    world.n.deliver([EVENT])
    at = now()
    for expected in range(2, notify.MAX_TRIES + 1):
        at += timedelta(seconds=1801)
        assert world.n.retry_pending(at) == []
        assert records(world.ctl)[0]["tries"] == expected
    web.fail = None                                                               # too late: the tries are used up
    at += timedelta(seconds=1801)
    assert world.n.retry_pending(at) == [] and web.posts == []
    assert records(world.ctl)[0]["gave_up"] and any("notice dropped after 20 failed posts" in l for l in world.log)
    assert world.n.retry_pending(at + timedelta(days=1)) == [] and web.posts == []


def test_a_second_worker_does_not_post_what_another_is_posting(world, web, monkeypatch):
    monkeypatch.setenv(VAR, ADDRESS)
    web.fail = http_error(500)
    world.n.deliver([EVENT])                                                      # lap1 claimed it and failed just now
    web.fail = None
    other = Notifier(Config(**{**world.cfg.__dict__, "host": "lap2"}), world.ctl)
    assert other.retry_pending() == [] and web.posts == []                        # inside lap1's wait: not lap2's turn
    assert other.retry_pending(now() + timedelta(seconds=61)) == [EVENT[2]]
    assert world.n.retry_pending(now() + timedelta(seconds=200)) == [] and len(web.posts) == 1


def test_a_post_that_went_out_but_could_not_be_recorded_is_not_posted_again(world, web, monkeypatch):
    monkeypatch.setenv(VAR, ADDRESS)
    real = world.ctl.transact

    def flaky(mutate, message, attempts=1):
        if message == "notify sent":
            raise RuntimeError("push rejected")
        return real(mutate, message)
    world.ctl.transact = flaky
    assert world.n.deliver([EVENT]) == [EVENT[2]] and len(web.posts) == 1
    assert records(world.ctl)[0]["sent"] is False                                 # the record never heard of the success
    assert any("could not record 1 sent notice(s)" in l for l in world.log)
    world.ctl.transact = real
    restarted = Notifier(world.cfg, world.ctl)                                    # the note is on disk, not in memory
    assert restarted.retry_pending(now() + timedelta(hours=1)) == [] and len(web.posts) == 1
    assert records(world.ctl)[0]["sent"] is True
    assert not (world.cfg.home / "notify-posted.json").exists()


def test_a_record_from_before_this_change_counts_as_sent(world, web, monkeypatch):
    monkeypatch.setenv(VAR, ADDRESS)
    write_json(world.ctl.root / "notify" / notify._record_name(EVENT[1]), {"id": EVENT[1], "at": iso()})
    assert world.n.retry_pending(now() + timedelta(days=1)) == [] and world.n.deliver([EVENT]) == []
    assert web.posts == []


# -- 2 and 3 in the worker: one log line per change, the heartbeat carries the reason --------------------------------
def test_the_worker_says_once_that_it_cannot_send_and_its_record_carries_the_reason(world, web, monkeypatch):
    world.cfg.heartbeat_change_seconds = 0                                        # a changed record is pushed at once
    q = FileQueue(world.cfg.queue_path)
    w = Worker(world.cfg, queue=q, control=world.ctl, log=world.log.append)
    w._notify([], ({}, {}))
    w._notify([], ({}, {}))
    said = [l for l in world.log if "notices cannot be sent from this machine" in l]
    assert len(said) == 1 and VAR in said[0]
    w.heartbeat()
    (mine,) = [r for r in world.ctl.workers() if r["host"] == "lap1"]
    assert VAR in mine["notify_problem"]
    monkeypatch.setattr(notify, "_registry_env", lambda name: ADDRESS)
    world.n.deliver([])                                                           # nothing queued
    write_json(world.ctl.root / "notify" / "kept.json", {"id": "x", "sent": False, "tries": 0, "text": "kept notice"})
    w._notify([], ({}, {}))
    assert web.posts == ["kept notice"]                                           # the pass retries what was kept
    assert sum("notices can be sent from this machine again" in l for l in world.log) == 1
    w.heartbeat()
    (mine,) = [r for r in world.ctl.workers() if r["host"] == "lap1"]
    assert mine["notify_problem"] is None


# -- 4. "the director could not decide" is an owner notice ------------------------------------------------------------
def test_a_director_that_could_not_decide_sends_the_owner_notice(tmp_path, web, monkeypatch):
    monkeypatch.setenv(VAR, ADDRESS)
    dw = make_world(tmp_path)
    dw.cfg.notify = {"discord_webhook_env": VAR}
    issue = file_blocked(dw)
    escalate(dw, issue, boss=amend(host=["mac9"], scope=["server/quests.cs"]))
    assert dw.ctl.task(issue.key)["director"][-1]["action"] == "undecided"
    (text,) = web.posts
    assert text.startswith("🧭 **Needs the owner** acme/app#1 The Drowned Lantern: the automatic director could not decide")
    assert "is not a known worker host" in text and "it waits for you" in text
    dw.cfg.notify = {"discord_webhook_env": VAR, "events": ["blocked"]}           # a team that filters `owner` out
    issue2 = file_blocked(dw)
    escalate(dw, issue2, boss=amend(host=["mac9"], scope=["server/quests.cs"]))
    assert len(web.posts) == 1


# -- 5. a machine that went silent ---------------------------------------------------------------------------------
def beat(host, minutes_ago, interval=None, **more):
    rec = {"host": host, "heartbeat": iso(now() - timedelta(minutes=minutes_ago)), **more}
    if interval:
        rec["heartbeat_interval_s"] = interval
    return rec


def test_a_silent_machine_is_an_event_after_the_threshold_and_past_its_announced_interval(world):
    cfg = world.cfg
    quiet = lambda *ws, **kw: [e[1].split(":")[2] for e in notify.silent_events(cfg, list(ws), "lap1", **kw)]
    assert notify.silent_minutes(cfg) == 30                                       # the default
    assert quiet(beat("win", 29, 60)) == [] and quiet(beat("win", 31, 60)) == ["win"]
    assert quiet(beat("lap1", 90, 60)) == []                                      # never about itself
    assert quiet(beat("win", 45, 3600)) == []                                     # idle: it said "in an hour", not silent
    assert quiet(beat("win", 63, 3600)) == ["win"]
    assert quiet(beat("old", 60 * 24 * 4, 60)) == []                              # retired days ago: nobody's news
    assert quiet({"host": "win"}) == [] and quiet(None, {}) == []
    cfg.notify["worker_silent_minutes"] = 120
    assert quiet(beat("win", 90, 60)) == [] and quiet(beat("win", 121, 60)) == ["win"]
    for off in (0, False):
        cfg.notify["worker_silent_minutes"] = off
        assert notify.silent_minutes(cfg) is None and quiet(beat("win", 500, 60)) == []
    kind, eid, text = notify.silent_events(Config(home=cfg.home, notify={}), [beat("win", 40, 60, running=["acme/app#7"])], "lap1")[0]
    assert kind == "stalled" and "**win has gone silent**" in text and "40 minutes ago" in text and "#7" in text


def test_the_silent_setting_is_checked_with_team_toml():
    assert notify.notify_problems({"worker_silent_minutes": 45}) == []
    assert notify.notify_problems({"worker_silent_minutes": False}) == notify.notify_problems({"worker_silent_minutes": 0}) == []
    for bad in ("30", -5, True):
        (said,) = notify.notify_problems({"worker_silent_minutes": bad})
        assert "worker_silent_minutes" in said
    assert len(notify.notify_problems({"worker_silent_minutes": "x", "stalled_after_minutes": -1})) == 2


def test_a_live_worker_tells_once_per_silence_and_no_other_worker_repeats_it(world, web, monkeypatch):
    monkeypatch.setenv(VAR, ADDRESS)
    q = FileQueue(world.cfg.queue_path)
    w = Worker(world.cfg, queue=q, control=world.ctl, log=world.log.append)
    path = world.ctl.root / "workers" / "win.json"
    write_json(path, beat("win", 10, 60))
    w._notify([], ({}, {}))
    assert web.posts == []                                                        # ten minutes: a short break
    write_json(path, beat("win", 40, 60))
    w._notify([], ({}, {}))
    w._notify([], ({}, {}))
    (text,) = web.posts
    assert "win has gone silent" in text
    other = Worker(Config(**{**world.cfg.__dict__, "host": "lap2", "home": world.cfg.home}), queue=q, control=world.ctl,
                   log=lambda m: None)
    other._notify([], ({}, {}))
    assert len(web.posts) == 1                                                    # once between the machines
    write_json(path, beat("win", 0, 60))                                          # it came back ...
    w._notify([], ({}, {}))
    assert len(web.posts) == 1
    write_json(path, beat("win", 35, 60))                                         # ... and went silent again
    w._notify([], ({}, {}))
    assert len(web.posts) == 2
    world.cfg.notify["events"] = ["owner"]                                        # `stalled` filtered out: not sent
    write_json(path, beat("win", 36, 60))
    w._notify([], ({}, {}))
    assert len(web.posts) == 2


# -- 6. the scheduled task ---------------------------------------------------------------------------------------------
NS_TASK = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
OLD_TASK = ('<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Settings><Enabled>true</Enabled>'
            '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false'
            '</StopIfGoingOnBatteries></Settings></Task>')


def test_the_task_is_started_again_when_it_fails_and_still_starts_at_logon_only():
    from xml.etree import ElementTree
    xml = service.task_xml(r"C:\py\pythonw.exe", "-m foreman worker start --supervise", r"LAPTOP\sam")
    root = ElementTree.fromstring(xml.encode("utf-16"))
    restart = root.find(f"{NS_TASK}Settings/{NS_TASK}RestartOnFailure")
    assert restart.findtext(f"{NS_TASK}Interval") == "PT5M" and int(restart.findtext(f"{NS_TASK}Count")) >= 10
    assert [e.tag for e in root.find(f"{NS_TASK}Settings")][-1] == f"{NS_TASK}RestartOnFailure"   # the schema's order
    assert [t.tag for t in root.find(f"{NS_TASK}Triggers")] == [f"{NS_TASK}LogonTrigger"]
    assert root.findtext(f"{NS_TASK}Principals/{NS_TASK}Principal/{NS_TASK}LogonType") == "InteractiveToken"
    assert "Password" not in xml                                                  # nothing that stores credentials
    assert service.restarts_on_failure(xml) and not service.restarts_on_failure(OLD_TASK)
    assert service.restarts_on_failure("not xml at all")                          # unreadable: no false alarm
    assert "boot" in service.task_xml.__doc__ and "password" in service.task_xml.__doc__


def test_doctor_tells_an_existing_install_to_register_the_task_again(tmp_path, monkeypatch):
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    registered = {"xml": OLD_TASK}

    def fake_run(cmd, **kw):
        return NS(returncode=0, stderr="", stdout=registered["xml"] if "/XML" in cmd else "Status: Running\n")
    monkeypatch.setattr(service, "run", fake_run)
    assert service.status()["no_restart"] is True
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    found = {c.name: c for c in doctor.checks(config.load(), network=False)}
    assert found["worker restart"].status == doctor.WARN and "work worker install" in found["worker restart"].fix
    registered["xml"] = service.task_xml("pythonw.exe", "-m foreman", "u")
    assert service.status()["no_restart"] is False
    assert "worker restart" not in {c.name for c in doctor.checks(config.load(), network=False)}


def test_doctor_says_whether_this_machine_can_send_a_notice(world, monkeypatch):
    monkeypatch.delenv(VAR, raising=False)
    (c,) = doctor.notify_checks(world.cfg)
    assert c.status == doctor.WARN and VAR in c.detail and "work notify test" in c.fix
    monkeypatch.setattr(notify, "_registry_env", lambda name: ADDRESS)
    (c,) = doctor.notify_checks(world.cfg)
    assert c.status == doctor.OK and "registry" in c.detail and "SECRET-TOKEN" not in c.detail + c.fix
    world.cfg.notify = {}
    assert doctor.notify_checks(world.cfg) == []


# -- 7. work notify test -------------------------------------------------------------------------------------------------
def test_fm_notify_test_sends_one_labelled_message_or_says_why_not(world, web, monkeypatch, capsys):
    monkeypatch.setattr(config, "load", lambda *a, **k: world.cfg)
    with pytest.raises(SystemExit) as stop:
        cli.main(["notify", "test"])
    assert "not sent" in str(stop.value) and VAR in str(stop.value) and web.posts == []
    monkeypatch.setenv(VAR, ADDRESS)
    cli.main(["notify", "test"])
    (text,) = web.posts
    assert "test message from lap1" in text and "only a test" in text and "Nothing has stopped" in text
    out = capsys.readouterr().out
    assert out.startswith("sent: test message sent from lap1") and "SECRET-TOKEN" not in out
    assert not (world.ctl.root / "notify").exists()                               # outside the once-only record
    cli.main(["notify", "test"])
    assert len(web.posts) == 2                                                    # so it can be repeated
    web.fail = http_error(401)
    with pytest.raises(SystemExit) as stop:
        cli.main(["notify", "test"])
    assert "HTTP 401" in str(stop.value) and "SECRET-TOKEN" not in str(stop.value)
    world.cfg.notify = {}
    with pytest.raises(SystemExit) as stop:
        cli.main(["notify", "test"])
    assert "no [notify] discord_webhook_env" in str(stop.value)

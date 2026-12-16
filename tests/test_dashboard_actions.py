"""Director actions from the dashboard: same rules as the work commands, only from this machine's own page."""
import getpass
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from workcard import state
from workcard.config import Config, RepoCfg
from workcard.dashboard import make_server
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso, write_json
from tests.test_studio_assets import LocalControl

K = "o/game#1"


@pytest.fixture
def studio(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", host="lap1", repos=[RepoCfg("o/game")], queue_backend="file",
                 queue_path=str(tmp_path / "q"), reviewers=[getpass.getuser()],
                 teams={"quests": {"title": "Quests & World", "paths": ["quests/**"], "lead": "claude", "accept": "medium"}})
    for d in ("claims", "locks", "tasks", "runs"):
        (cfg.control_dir / d).mkdir(parents=True)
    monkeypatch.setattr("workcard.accept.tag_accepted", lambda *a, **k: None)
    return cfg, FileQueue(cfg.queue_path), LocalControl(cfg)


def browser(srv):
    """An opener that keeps cookies and has opened the link `work dashboard` prints, as the person's browser has."""
    import http.cookiejar
    b = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    b.open(srv.open_url).read()
    return b


def serve(cfg, q, ctl, **kw):
    srv = make_server(cfg, q, ctl, port=0, **kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    page = browser(srv).open(f"http://127.0.0.1:{port}/").read().decode()
    m = re.search(r'const ACTION_TOKEN = "([^"]*)"', page)
    return srv, port, m.group(1)


def post(port, body, token, origin=None, host=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/action", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Foreman-Token": token,
                                          **({"Origin": origin} if origin else {}), **({"Host": host} if host else {})})
    try:
        r = urllib.request.urlopen(req)
        return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, (json.loads(e.read() or b"{}") if e.code != 405 else {})


def verified(ctl, q, key=K, title="quest"):
    q.create("o/game", title, render_body(TaskCard(goal="write the lantern quest", acceptance=["x"],
                                                   scope={"paths": ["quests/**"]})), ["fm:verified"])
    assert ctl.claim(key, "r1", "claude") == 1
    ctl.submit(key, "r1", 1, None, "verified", {"verified": {"sha": "a" * 40, "branch": state.branch(key, 1)}})


def test_actions_need_this_pages_token_and_origin(studio):
    cfg, q, ctl = studio
    verified(ctl, q)
    srv, port, token = serve(cfg, q, ctl)
    try:
        assert len(token) > 20
        assert post(port, {"action": "cancel", "key": K}, "wrong")[0] == 403
        assert post(port, {"action": "cancel", "key": K}, token, origin="https://evil.example")[0] == 403
        assert ctl.task(K)["state"] == "verified"
        code, out = post(port, {"action": "cancel", "key": K}, token, origin=f"http://127.0.0.1:{port}")
        assert code == 200 and out["ok"] and ctl.task(K)["state"] == "cancelled" and q.get("o/game", 1).state == "cancelled"
    finally:
        srv.shutdown()


def test_a_persons_card_is_marked_done_from_the_dashboard_and_satisfies_its_dependents(studio):
    """#117: the "For you to do yourself" rows get a Mark done button (Accept for a play-check)."""
    cfg, q, ctl = studio
    play = TaskCard(goal="the owner has played main and says how it feels", acceptance=["x"], requires={"agent": "human"})
    n = q.create("o/game", "Owner play-check: raid button", render_body(play), ["fm:proposed"])
    after = TaskCard(goal="build the raid after the play-check passes", acceptance=["x"], depends_on=[n])
    agent_card = q.create("o/game", "Raid", render_body(after), ["fm:proposed"])
    human_key, agent_key = f"o/game#{n}", f"o/game#{agent_card}"
    srv, port, token = serve(cfg, q, ctl)
    try:
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state?wait=60").read())["studio"]
        (row,) = st["yours"]
        assert row["key"] == human_key and row["waiting_since"]                    # since the issue was opened
        origin = f"http://127.0.0.1:{port}"
        code, out = post(port, {"action": "mark_done", "key": agent_key}, token, origin=origin)
        assert code == 200 and not out["ok"] and "built by an agent" in out["message"]
        code, out = post(port, {"action": "mark_done", "key": human_key, "note": "felt fine"}, token, origin=origin)
        assert code == 200 and out["ok"], out
        rec = ctl.task(human_key)
        assert rec["state"] == "done" and rec["kind"] == "human" and rec["completed"]["note"] == "felt fine"
        assert state.satisfied(rec) and q.get("o/game", n).closed and q.get("o/game", n).state == "done"
        code, out = post(port, {"action": "mark_done", "key": human_key}, token, origin=origin)
        assert not out["ok"] and "already" in out["message"]
    finally:
        srv.shutdown()


def test_the_page_can_say_the_server_is_gone_in_wall_mode_and_fullscreen(studio):
    """2026-11-30: a stopped `work dashboard` looked like a quiet board on a wall screen: the sidebar dot is hidden in wall
    mode and element fullscreen shows nothing outside the graph box. One pill is at page level (wall mode), one inside the
    graph box (fullscreen); both follow `net.failures`, and the tab title says so."""
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl, read_only=True)
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
        assert page.count('class="offline') == 2 and 'id="offline"' in page
        box = page[page.index('id="lv-graph-box"'):]
        assert 'class="offline in-box"' in box[:600]                      # inside the element that goes fullscreen
        assert "function setOffline()" in page and "net.failures > 0" in page and "⚠ Offline · " in page
        assert ".lv-graph:fullscreen .offline.in-box" in page and "body.wall .offline.in-box" in page
    finally:
        srv.shutdown()


def test_read_only_dashboard_has_no_actions(studio):
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl, read_only=True)
    try:
        assert token == "" and post(port, {"action": "cancel", "key": K}, "")[0] == 405
    finally:
        srv.shutdown()


# -- 2026-11-28: the read routes check Host as the action endpoint does (no DNS rebinding) ----------------------------
def get(port, path, host=None, origin=None):
    """(status, body) of one GET that carries exactly this Host header (default: the one a browser sends for the page)."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        c.request("GET", path, headers={"Host": f"127.0.0.1:{port}" if host is None else host,
                                        **({"Origin": origin} if origin else {})})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def read_routes(cfg, ctl, q, port) -> list[str]:
    """Every GET route with something to serve: the page twice, the three JSON routes, and one image."""
    verified(ctl, q)
    shot = cfg.home / "artifacts" / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    write_json(cfg.control_dir / "runs" / "o__game" / "1" / "r9" / "result.json",
               {"key": K, "run_id": "r9", "ok": True, "finished_at": iso(), "artifacts": [str(shot)]})
    code, body = get(port, "/api/state?fresh=1&wait=60")
    (image,) = [g["src"] for g in json.loads(body)["assets"]["gallery"]]
    assert code == 200 and image.startswith("/artifact/")
    return ["/", "/task?key=o/game%231", "/api/state", "/api/task?key=o/game%231", "/api/jobs", image]


@pytest.mark.parametrize("read_only", [False, True])
def test_every_read_route_answers_only_this_machines_own_host(studio, read_only):
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl, read_only=read_only)
    try:
        for path in read_routes(cfg, ctl, q, port):
            for host in (f"127.0.0.1:{port}", f"localhost:{port}"):       # exactly what the action endpoint accepts
                code, body = get(port, path, host)
                assert code == 200 and b"not allowed" not in body, (path, host)
            # another site's name pointed at this machine, with and without the port; the wrong port; no Host at all
            for host in (f"evil.example:{port}", "evil.example", f"127.0.0.1:{port + 1}", "127.0.0.1", "localhost", ""):
                code, body = get(port, path, host)
                assert code == 403 and json.loads(body)["ok"] is False, (path, host)
                assert f"http://127.0.0.1:{port}/" in json.loads(body)["message"]      # says where the page is
                assert b"quest" not in body and (not token or token.encode() not in body)   # no board data, no token
    finally:
        srv.shutdown()


def test_the_json_routes_also_refuse_another_sites_origin(studio):
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl)
    try:
        page, task, state_, task_json, jobs, image = read_routes(cfg, ctl, q, port)
        for path in (state_, task_json, jobs):
            for origin in ("https://evil.example", f"http://evil.example:{port}", "null"):
                code, body = get(port, path, origin=origin)
                assert code == 403 and b"quest" not in body, (path, origin)
            for origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):   # the page's own requests
                assert get(port, path, origin=origin)[0] == 200, (path, origin)
        for path in (page, task, image):                # a browser asks for a page or an image without an Origin: the
            assert get(port, path, origin="https://evil.example")[0] == 200     # Host decides, as before for these
    finally:
        srv.shutdown()


def test_the_action_endpoint_checks_host_origin_and_token_as_before(studio):
    cfg, q, ctl = studio
    verified(ctl, q)
    srv, port, token = serve(cfg, q, ctl)
    try:
        cancel = {"action": "cancel", "key": K}
        refused = {"ok": False, "message": "not allowed"}
        assert post(port, cancel, token, host=f"evil.example:{port}") == (403, refused)
        assert post(port, cancel, token, host="evil.example") == (403, refused)
        assert post(port, cancel, token, origin="null") == (403, refused)
        assert post(port, cancel, "") == (403, refused) and post(port, cancel, token + "x") == (403, refused)
        assert ctl.task(K)["state"] == "verified"
        code, out = post(port, cancel, token, origin=f"http://localhost:{port}", host=f"localhost:{port}")
        assert code == 200 and out["ok"] and ctl.task(K)["state"] == "cancelled"
    finally:
        srv.shutdown()


def test_a_dashboard_on_port_80_accepts_a_host_without_the_port(studio):
    """A browser leaves the default port out of the Host header, so on port 80 the bare names are this machine too."""
    cfg, q, ctl = studio
    srv = make_server(cfg, q, ctl, port=0, read_only=True)
    try:
        def local(port, host):
            return srv.RequestHandlerClass._local(SimpleNamespace(server=SimpleNamespace(server_address=("127.0.0.1", port)),
                                                                  headers={"Host": host}))
        assert local(80, "127.0.0.1") and local(80, "localhost") and local(80, "127.0.0.1:80")
        assert not local(80, "evil.example") and not local(8765, "127.0.0.1") and not local(8765, "localhost")
    finally:
        srv.server_close()


# -- 2026-11-28: `--allow-host` lets an owner read the board through a tunnel, never act --------------------------------
def test_an_allowed_host_reads_every_get_route_but_never_acts(studio):
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl, allow_hosts=["Box.Example.ts.net", "localhost:9000"])
    try:
        assert token
        for path in read_routes(cfg, ctl, q, port):
            for host in ("box.example.ts.net", "BOX.example.TS.net", "localhost:9000"):
                code, body = get(port, path, host)
                assert code == 200 and b"not allowed" not in body, (path, host)
            for host in ("box.example.ts.net:8765", "evil.example", "localhost", "localhost:9001", ""):   # exact, no wildcard
                assert get(port, path, host)[0] == 403, (path, host)
        for path in ("/api/state", "/api/jobs"):                    # the page there fetches its JSON from itself
            assert get(port, path, "box.example.ts.net", origin="https://box.example.ts.net")[0] == 200
            assert get(port, path, "box.example.ts.net", origin="https://evil.example")[0] == 403
        cancel = {"action": "cancel", "key": K}
        refused = (403, {"ok": False, "message": "not allowed"})
        for host in ("box.example.ts.net", "localhost:9000"):
            assert post(port, cancel, token, host=host) == refused
            assert post(port, cancel, token, host=host, origin=f"https://{host}") == refused
        assert ctl.task(K)["state"] == "verified"
        assert post(port, cancel, token)[0] == 200                  # this machine's own page still acts
    finally:
        srv.shutdown()


def test_the_page_under_an_allowed_host_is_the_view_only_one(studio):
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl, allow_hosts=["box.example.ts.net"])
    try:
        assert token
        mine = browser(srv)
        for path in ("/", "/task?key=o/game%231"):
            here = mine.open(f"http://127.0.0.1:{port}{path}").read()
            _, there = get(port, path, "box.example.ts.net")
            assert f'const ACTION_TOKEN = "{token}";'.encode() in here
            assert b'const ACTION_TOKEN = "";' in there and token.encode() not in there
    finally:
        srv.shutdown()


@pytest.mark.parametrize("bad", ["", " ", "*", "*.example.ts.net", "box.*", "my host", "box ", "http://box", "box/x", "box:", "a@b", "box:8765:1"])
def test_allow_host_refuses_values_that_would_defeat_the_check(studio, bad):
    cfg, q, ctl = studio
    with pytest.raises(ValueError, match="--allow-host"):
        make_server(cfg, q, ctl, port=0, allow_hosts=["ok.example", bad])


def test_fm_dashboard_prints_one_line_for_a_bad_allow_host(tmp_path):
    import os
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "workcard", "dashboard", "--allow-host", "*", "--no-browser"],
                       capture_output=True, text=True, timeout=120, env={**os.environ, "FOREMAN_HOME": str(tmp_path)})
    assert r.returncode != 0 and "--allow-host '*'" in r.stderr and "Traceback" not in r.stderr


def test_accept_and_retry_follow_the_same_rules_as_the_commands(studio):
    cfg, q, ctl = studio
    verified(ctl, q)
    srv, port, token = serve(cfg, q, ctl)
    try:
        code, out = post(port, {"action": "accept", "key": K, "sha": "b" * 40}, token)
        assert not out["ok"] and "exact full SHA" in out["message"]                # wrong commit refused
        code, out = post(port, {"action": "accept", "key": K, "sha": "a" * 40}, token)
        assert out["ok"] and ctl.task(K)["state"] == "accepted"
        code, out = post(port, {"action": "retry", "key": K}, token)
        assert not out["ok"] and "only blocked" in out["message"]
        q.create("o/game", "blocked one", render_body(TaskCard(goal="write the lantern quest", acceptance=["x"])), ["fm:blocked"])
        assert ctl.claim("o/game#2", "r2", "claude") == 1
        ctl.submit("o/game#2", "r2", 1, None, "blocked", {"blocked_reason": "checks"})
        code, out = post(port, {"action": "retry", "key": "o/game#2"}, token)
        assert out["ok"] and ctl.task("o/game#2")["state"] == "ready"
    finally:
        srv.shutdown()


def test_plans_waiting_are_listed_and_approved_with_limits(studio):
    cfg, q, ctl = studio
    leaf = TaskCard(goal="write the lantern quest", acceptance=["x"], milestone="Probe", team="quests")
    q.create("o/game", "Milestone: Probe", render_body(TaskCard(goal="Probe: polish quests", size="epic", milestone="Probe")),
             ["fm:planned"])
    q.create("o/game", "lantern", render_body(leaf), ["fm:proposed"])
    q.create("o/game", "tracker", render_body(leaf), ["fm:proposed"])
    srv, port, token = serve(cfg, q, ctl)
    try:
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())
        (plan,) = st["studio"]["plans"]
        assert plan["milestone"] == "Probe" and plan["tasks"] == 2 and plan["teams"] == {"Quests & World": 2}
        assert plan["root"] == "o/game#1"
        code, out = post(port, {"action": "approve_milestone", "milestone": "Probe", "max_usd": "12", "max_attempts": "2"}, token)
        assert out["ok"] and "2 task(s) released" in out["message"], out
        (m,) = ctl.mandates()
        assert m["policy"]["max_usd"] == 12 and m["policy"]["max_attempts"] == 2
        assert q.get("o/game", 2).state == "ready"
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())
        assert st["studio"]["plans"] == []                                 # approved: no longer waiting
    finally:
        srv.shutdown()


def test_planning_runs_as_a_background_job(studio, monkeypatch):
    cfg, q, ctl = studio
    seen = {}

    def fake_plan(cfg_, queue, control, repo, milestone, goal, criteria, teams, log):
        seen.update(repo=repo, milestone=milestone, criteria=criteria, teams=teams)
        log("Quests & World: 3 task(s) under o/game#2")
        return {"root": "o/game#1"}
    monkeypatch.setattr("workcard.actions.plan_milestone", fake_plan)
    srv, port, token = serve(cfg, q, ctl)
    try:
        code, out = post(port, {"action": "plan_milestone", "milestone": "Probe", "goal": "Polish the quest text",
                                "criteria": ["short lines", " "], "teams": ["quests"]}, token)
        assert code == 202 and out["ok"] and out["job"]
        for _ in range(50):
            jobs = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs").read())
            if jobs and jobs[0]["state"] != "running":
                break
            time.sleep(0.05)
        assert jobs[0]["state"] == "done" and "3 task(s)" in jobs[0]["log"][-1]
        assert seen == {"repo": "o/game", "milestone": "Probe", "criteria": ["short lines"], "teams": ["quests"]}
        code, out = post(port, {"action": "plan_milestone", "milestone": "", "goal": "x"}, token)
        assert code == 400
    finally:
        srv.shutdown()


def test_cloud_sessions_are_listed_with_links_and_costs(studio):
    import json as _json
    from workcard.dashboard import session_url
    from workcard.util import iso, write_json
    cfg, q, ctl = studio
    cfg.adapters = {"claude-managed": {"kind": "managed"}}
    cfg.monthly_usd = {"claude-managed": 190}
    verified(ctl, q)
    d = ctl.root / "runs" / "o__game" / "1" / "r1"
    d.mkdir(parents=True, exist_ok=True)
    (d / "ledger.jsonl").write_text(_json.dumps({"kind": "cloud_session", "session": "sesn_01ABC"}) + "\n")
    write_json(d / "result.json", {"key": K, "run_id": "r1", "vendor": "claude-managed", "state": "verified", "ok": True,
                                   "cost_usd": 0.42, "finished_at": iso()})
    srv, port, token = serve(cfg, q, ctl)
    try:
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())
        c = st["cloud"]
        assert c["vendors"][0]["vendor"] == "claude-managed" and c["vendors"][0]["cap"] == 190
        (r,) = c["recent"]
        assert r["usd"] == 0.42 and r["url"].endswith("/sessions/sesn_01ABC")
    finally:
        srv.shutdown()
    from datetime import timedelta
    from workcard.dashboard import CLOUD_RECENT_DAYS, build_state
    from workcard.util import now
    old = iso(now() - timedelta(days=CLOUD_RECENT_DAYS + 1))        # a session from weeks ago is history, not listed
    write_json(d / "result.json", {"key": K, "run_id": "r1", "vendor": "claude-managed", "state": "verified", "ok": True,
                                   "cost_usd": 0.42, "finished_at": old})
    assert build_state(cfg, q, ctl)["cloud"]["recent"] == []
    assert session_url("session_01X") == "https://claude.ai/code/session_01X" and session_url(None) is None
    assert session_url("https://claude.ai/code/session_9") == "https://claude.ai/code/session_9"


def test_cards_the_director_cannot_start_are_not_offered_as_plans(studio):
    """2026-11-26: collecting cards and a person's own tasks sat under "Plans waiting for you" with an approve button
    that did nothing (or would have handed a play-check to an agent). Only startable plans are plans."""
    from workcard import followups
    cfg, q, ctl = studio
    leaf = TaskCard(goal="write the lantern quest", acceptance=["x"], milestone="Probe", team="quests")
    q.create("o/game", "lantern", render_body(leaf), ["fm:proposed"])
    notes = TaskCard(goal="Work through the follow-up notes listed below", acceptance=["x"], milestone="Upkeep")
    q.create("o/game", "Follow-ups: Upkeep", render_body(notes, followups.MARK + "\n- [ ] a.cs:1: tidy\n- [ ] b.cs:2: tidy"),
             ["fm:proposed"])
    play = TaskCard(goal="the owner has played main", acceptance=["x"], milestone="Waiting for your play test",
                    requires={"agent": "human"})
    q.create("o/game", "Owner play-check: raid button", render_body(play), ["fm:proposed"])
    srv, port, token = serve(cfg, q, ctl)
    try:
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())["studio"]
        assert [p["milestone"] for p in st["plans"]] == ["Probe"]
        assert st["notes_to_plan"] == {"cards": 1, "notes": 2}
        assert [(y["key"], y["title"], y["kind"], y["goal"]) for y in st["yours"]] == [
            ("o/game#3", "Owner play-check: raid button", "play", "the owner has played main")]
    finally:
        srv.shutdown()


# -- 2026-12-13: who gets the page that carries the action token --------------------------------------------------------
def test_only_the_browser_that_opened_the_printed_link_gets_the_buttons(studio):
    """The page, token included, went to anything that asked 127.0.0.1 for it: every local process, and every other
    account on the machine, could read the token and accept, cancel or approve as the person at the keyboard."""
    cfg, q, ctl = studio
    verified(ctl, q)
    srv, port, token = serve(cfg, q, ctl)
    at = f"http://127.0.0.1:{port}"
    try:
        assert token and srv.open_url.startswith(f"{at}/?key=")
        for path in ("/", "/task?key=o/game%231"):
            plain = urllib.request.urlopen(at + path).read().decode()          # any local process: no cookie
            assert 'const ACTION_TOKEN = "";' in plain and token not in plain
            assert "open the link work dashboard printed" in plain
        assert token not in urllib.request.urlopen(f"{at}/?key=not-the-key").read().decode()
        assert token not in urllib.request.urlopen(f"{at}/?key=%C3%A9").read().decode()      # not ASCII: no match, no error
        assert json.loads(urllib.request.urlopen(f"{at}/api/state?wait=60").read())["tasks"]  # reading stays open, as documented
        assert post(port, {"action": "cancel", "key": K}, "")[0] == 403 and ctl.task(K)["state"] == "verified"
        assert post(port, {"action": "cancel", "key": K}, "\u00e9")[0] == 403               # a header that is not ASCII
        # the link: one redirect to the plain address, a cookie only this browser holds, and the key gone from the URL
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        c.request("GET", srv.open_url[len(at):], headers={"Host": f"127.0.0.1:{port}"})
        r = c.getresponse()
        cookie = r.getheader("Set-Cookie")
        assert r.status == 303 and r.getheader("Location") == "/" and "HttpOnly" in cookie and "SameSite=Strict" in cookie
        c.close()
        _, other_host = get(port, srv.open_url[len(at):], "evil.example")          # the key under another name: refused
        assert token.encode() not in other_host
        assert post(port, {"action": "cancel", "key": K}, token)[0] == 200         # the person's own page acts
    finally:
        srv.shutdown()


def test_a_read_only_dashboard_prints_the_plain_address(studio):
    cfg, q, ctl = studio
    srv, port, token = serve(cfg, q, ctl, read_only=True)
    try:
        assert srv.open_url == f"http://127.0.0.1:{port}/" and token == ""
    finally:
        srv.shutdown()


def test_a_refused_request_is_read_before_it_is_answered_and_only_post_acts(studio):
    """A refusal sent with the body unread made the system reset the connection, so the client saw the reset and not
    the 403 (2026-12-16, macOS). The body is large here, so an unread one would not fit in a socket buffer."""
    cfg, q, ctl = studio
    verified(ctl, q)
    srv, port, token = serve(cfg, q, ctl)
    big = {"action": "cancel", "key": K, "pad": "x" * 60_000}
    try:
        for _ in range(5):
            assert post(port, big, "wrong")[0] == 403
        for method in ("PUT", "PATCH", "DELETE"):                # with the right token too: nothing but POST acts
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/action", data=json.dumps(big).encode(), method=method,
                                         headers={"Content-Type": "application/json", "X-Foreman-Token": token})
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            assert e.value.code == 405
        assert ctl.task(K)["state"] == "verified"
    finally:
        srv.shutdown()

"""2026-11-09: `work accept` on a card a lead already accepted said "accepted, not verified"; `work cancel` / `work accept`
sat silent behind a busy worker's hold on the control repo; and the director's accept of #741 over a supervisor's
"changes required" (with a follow-up card) was recorded as a plain `pass`."""
import argparse
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from workcard import accept, actions, cli, mandate, runtools, state, util
from workcard.control import ControlBusy, ControlRepo
from workcard.dashboard import _desk_row
from workcard.util import LockBusy, file_lock, read_json, slow_step
from tests.test_codex_verdict_file import review  # noqa: F401  (fixture)
from tests.test_gap_fixes import K, SHA, add, set_rec, world  # noqa: F401  (fixture)

AT = "2026-11-09T10:42:00+00:00"


def accepted_by_lead(ctl, key=K):
    set_rec(ctl, key, state="accepted", generation=1, verified={"sha": SHA, "branch": "b", "run_id": "r"},
            accepted={"sha": SHA, "by": "lead:art", "at": AT})


def no_side_effects(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("an already accepted card must do nothing else")
    monkeypatch.setattr(accept, "tag_accepted", boom)
    monkeypatch.setattr(accept, "identity", boom)


# -- 1. an accepted card says who accepted it and when -------------------------------------------------------------
def test_accepting_a_card_the_lead_already_accepted_says_who_and_when(world, monkeypatch):
    cfg, q, ctl, _ = world
    add(q, state_="accepted")
    accepted_by_lead(ctl)
    no_side_effects(monkeypatch)
    before = list(q.comments("acme/app", 1))
    ok, msg = accept.accept(cfg, q, ctl, K, SHA[:7], "me")
    assert ok, msg
    assert f"already accepted by lead:art at {state.when(AT)} (sha {SHA[:7]})" in msg
    assert "not verified" not in msg
    assert q.comments("acme/app", 1) == before and ctl.task(K)["accepted"]["by"] == "lead:art"


def test_fm_accept_on_an_accepted_card_exits_0_without_asking_github(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="accepted")
    accepted_by_lead(ctl)
    no_side_effects(monkeypatch)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.cmd_accept(argparse.Namespace(key=K, sha=SHA, dry_run=False, no_preview=False, override_defect=False))
    assert e.value.code == 0
    assert "already accepted by lead:art" in capsys.readouterr().out


def test_an_accept_that_loses_the_race_to_the_lead_reports_the_lead(world):
    """The lead accepts between your refresh and your transaction: the transaction itself answers who won."""
    cfg, q, ctl, _ = world
    accepted_by_lead(ctl)
    out = {}
    ok, msg = ctl.accept(K, SHA, "me", out=out)
    assert ok and out["already"] and "already accepted by lead:art" in msg
    assert ctl.task(K)["accepted"]["by"] == "lead:art"


def test_accepting_another_sha_on_an_accepted_card_is_refused_and_names_the_accepted_one(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="accepted")
    accepted_by_lead(ctl)
    no_side_effects(monkeypatch)
    other = "b" * 40
    want = f"already accepted by lead:art at {state.when(AT)} (sha {SHA[:7]})"
    ok, msg = accept.accept(cfg, q, ctl, K, other, "me")
    assert not ok and "refused" in msg and want in msg and other[:12] in msg
    ok, msg = actions.accept(cfg, q, ctl, K, other)
    assert not ok and want in msg
    out = {}
    ok, msg = ctl.accept(K, other, "me", out=out)
    assert not ok and not out.get("already") and want in msg
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.cmd_accept(argparse.Namespace(key=K, sha=other, dry_run=False, no_preview=False, override_defect=False))
    assert e.value.code == 1 and want in capsys.readouterr().out
    assert ctl.task(K)["accepted"] == {"sha": SHA, "by": "lead:art", "at": AT}


def test_the_dashboard_accept_of_an_accepted_card_says_who(world, monkeypatch):
    cfg, q, ctl, _ = world
    accepted_by_lead(ctl)
    no_side_effects(monkeypatch)
    ok, msg = actions.accept(cfg, q, ctl, K, SHA)
    assert ok and "already accepted by lead:art" in msg


# -- 2. a waiting command says what it waits for ---------------------------------------------------------------
@pytest.fixture
def busy_worker(tmp_path):
    """A live process named like a worker that holds the control clone's lock."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "worker"])
    lock = tmp_path / "home" / "control.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(f"{p.pid}:held-by-the-worker", encoding="utf-8")
    yield p, lock
    p.kill()
    p.wait()


def test_a_command_behind_a_busy_worker_says_so_and_then_gives_up_with_a_reason(busy_worker, monkeypatch, tmp_path):
    from workcard import control as control_mod
    from workcard.config import Config
    p, lock = busy_worker
    monkeypatch.setattr(control_mod, "LOCK_TIMEOUT_S", 3)
    ctl = ControlRepo(Config(home=tmp_path / "home", host="lap1"))
    said = []
    ctl.say = said.append
    started = time.monotonic()
    with pytest.raises(ControlBusy) as e:
        with ctl._locked():
            pass
    assert time.monotonic() - started < 10
    assert said and said[0].startswith("waiting for the control repo, held by the worker")
    assert f"pid {p.pid}" in said[0]
    assert "the worker" in str(e.value) and "nothing was changed" in str(e.value)
    assert isinstance(e.value, TimeoutError)                  # callers that catch a lock timeout still do


def test_a_persons_command_that_waited_goes_next(busy_worker, monkeypatch, tmp_path):
    """Another process that finds a waiting person's marker steps aside instead of taking the lock again."""
    p, _ = busy_worker
    lock = tmp_path / "free.lock"
    (tmp_path / "free.lock.next").write_text(f"{p.pid}:a-person-waits", encoding="utf-8")
    with pytest.raises(LockBusy):
        with file_lock(lock, timeout=0.5):
            pass
    monkeypatch.setattr(util, "PRIORITY_YIELD_S", 0.0)          # an old marker no longer holds anyone up
    with file_lock(lock, timeout=0.5):
        pass


def test_a_slow_step_is_announced_and_a_quick_one_is_not():
    said = []
    with slow_step(said.append, "updating the GitHub issue...", after=0.05):
        time.sleep(0.3)
    with slow_step(said.append, "quick", after=1.0):
        pass
    time.sleep(0.05)
    assert said == ["updating the GitHub issue..."]


class CountingControl(ControlRepo):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls = []

    def ensure(self):
        pass

    def _git(self, *args, check=True, timeout=0):
        self.calls.append(args[0])
        return SimpleNamespace(returncode=0, stdout="h h" if args[0] == "rev-parse" else "", stderr="")


def test_a_commands_transaction_reuses_the_fetch_its_refresh_just_made(tmp_path):
    from workcard.config import Config
    cfg = Config(home=tmp_path / "home", host="lap1")
    (cfg.control_dir / ".git").mkdir(parents=True)
    ctl = CountingControl(cfg)
    ctl.fetch_reuse_s = 20
    ctl.refresh()
    ctl.transact(lambda root: True, "noop")
    assert ctl.calls.count("fetch") == 1
    worker = CountingControl(cfg)                            # a worker (no reuse) fetches for every transaction
    worker.refresh()
    worker.transact(lambda root: True, "noop")
    assert worker.calls.count("fetch") == 2


def test_fm_says_a_busy_control_repo_instead_of_a_traceback(monkeypatch):
    busy = ControlBusy(LockBusy("control.lock", 1234, 60), 60)
    monkeypatch.setattr(cli, "cmd_baselines", lambda a: (_ for _ in ()).throw(busy))
    monkeypatch.setattr(cli, "_normalize_keys", lambda a: None)
    with pytest.raises(SystemExit) as e:
        cli.main(["baselines"])
    assert "the control repo stayed busy for 60 s" in str(e.value.code)


# -- 3. pass-with-followup ---------------------------------------------------------------------------------------
def verified(ctl, reviews=()):
    set_rec(ctl, K, state="verified", generation=1, verified={"sha": SHA, "branch": "b", "run_id": "r"},
            reviews=list(reviews))


def test_pass_with_followup_needs_its_follow_up_card(world):
    cfg, q, ctl, _ = world
    verified(ctl)
    ok, msg = ctl.add_review(K, SHA, "director", "visual", "pass-with-followup", "accepted with the seam open")
    assert not ok and "--followup" in msg and not ctl.task(K).get("reviews")
    ok, msg = ctl.add_review(K, SHA, "director", "visual", "pass-with-followup", "seam open", followup="812")
    assert ok and "passed with follow-up #812" in msg
    r = ctl.task(K)["reviews"][-1]
    assert r["verdict"] == "pass-with-followup" and r["followup"] == "#812"


def test_the_741_override_is_accepted_and_the_audit_trail_shows_it(world, monkeypatch):
    """A supervisor's "changes required" stands; the director passes it with a follow-up card. It is accepted with
    no --override-defect, and the acceptance, its comment, `work why` and the dashboard all name the follow-up."""
    from workcard.why import explain
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    follow = add(q, "the seam on the dock planks")
    verified(ctl, [{"role": "visual", "verdict": "defect", "by": "game-design-supervisor", "sha": SHA,
                    "note": "changes required: the seam", "at": "t"}])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    cli.cmd_review(argparse.Namespace(key=K, sha=SHA, role="visual", verdict="pass-with-followup",
                                      followup=str(follow), note="accepted; the seam goes to the follow-up"))
    rec = ctl.task(K)
    assert state.open_defects(rec) == []
    lines = "\n".join(explain(cfg, q, ctl, K))
    assert f"visual review by me: passed with follow-up #{follow}" in lines
    desk = _desk_row(q.get("acme/app", 1), rec, {"why": ""}, None)
    assert any(f"passed with follow-up #{follow}" in r for r in desk["reasons"])

    ok, msg = accept.accept(cfg, q, ctl, K, SHA, "me")
    assert ok and f"passed with follow-up #{follow}" in msg
    acc = ctl.task(K)["accepted"]
    assert acc["followups"] == [{"role": "visual", "by": "me", "followup": f"#{follow}"}]
    assert any(f"passed with follow-up #{follow}" in c for c in q.comments("acme/app", 1))
    assert f"passed with follow-up #{follow}" in "\n".join(explain(cfg, q, ctl, K))


def test_fm_review_refuses_a_follow_up_that_does_not_exist_or_is_the_card_itself(world, monkeypatch):
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified(ctl)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    for bad in (None, "999", "1", "soon"):
        with pytest.raises(SystemExit) as e:
            cli.cmd_review(argparse.Namespace(key=K, sha=SHA, role="visual", verdict="pass-with-followup",
                                              followup=bad, note="x"))
        assert "refused" in str(e.value.code)
    assert not ctl.task(K).get("reviews")


def test_the_commands_and_the_mcp_tool_offer_the_verdict():
    from workcard.mcp_server import TOOLS
    p = cli.build_parser()
    a = p.parse_args(["review", K, "--sha", SHA, "--role", "visual", "--verdict", "pass-with-followup",
                      "--followup", "812"])
    assert a.verdict == "pass-with-followup" and a.followup == "812"
    a = p.parse_args(["verdict", "pass-with-followup", "--followup", "812", "--note", "ok"])
    assert a.result == "pass-with-followup" and a.followup == "812"
    schema = next(t for t in TOOLS if t[0] == "foreman_verdict")[2]
    assert "pass-with-followup" in schema["properties"]["verdict"]["enum"] and "followup" in schema["properties"]


def test_a_reviewer_in_a_run_cannot_pass_with_a_follow_up(tmp_path, monkeypatch):
    """pass-with-followup records a person's override: inside a run it is refused, with or without a follow-up."""
    class Led:
        dir = tmp_path

        def record(self, *a, **k):
            pass
    monkeypatch.setattr(runtools, "ledger", lambda cwd=None: Led())
    for followup in (None, "#812", "#1"):
        with pytest.raises(runtools.NotInRun) as e:
            runtools.verdict("pass-with-followup", "ok, the seam goes to a follow-up", followup=followup)
        assert "person" in str(e.value)
    assert not (tmp_path / "verdict.json").exists()


def test_pass_with_followup_counts_as_a_pass_for_ordered_reviews_and_the_lead(world):
    cfg, q, ctl, _ = world
    cfg.reviews = {"visual": {"after": ["mechanical"]}}
    assert mandate.role_ready(cfg, "visual", {"mechanical": {"verdict": "pass-with-followup", "followup": "#9"}})
    assert not mandate.role_ready(cfg, "visual", {"mechanical": {"verdict": "defect"}})
    assert state.passed("pass-with-followup") and not state.passed("defect")


def _agent_writes(followup, defects=()):
    def session(adapter, issue, card, team, wt_, run_dir, prompt, role, run_id, sha_, vendor=None):
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "verdict.json").write_text(json.dumps({"verdict": "pass-with-followup", "followup": followup,
                                                          "note": "the seam is still there", "defects": list(defects)}),
                                              encoding="utf-8")
        return {}
    return session


@pytest.mark.parametrize("followup", ["1", "812", None])     # the card itself, another card, none
def test_an_automated_reviewers_pass_with_followup_is_recorded_as_a_defect(review, followup):
    from workcard.adapters.codex import CodexAdapter
    w, wt, team, issue, card, result, seen = review
    recorded = []
    w._lead_session = _agent_writes(followup)
    w.control.add_review = lambda key, s, who, role, verdict, note, **kw: (recorded.append((verdict, note, kw)) or True, "ok")
    v = w._role_review_in("independent", issue, card, team, wt, result, "codex", CodexAdapter())
    assert v and v["verdict"] == "defect"
    ((verdict, note, kw),) = recorded
    assert verdict == "defect" and kw == {} and "only a person may record" in note and "the seam is still there" in note
    assert not any("passed with follow-up" in c for c in seen["comments"])


def test_a_leads_pass_with_followup_is_recorded_as_a_defect_and_goes_to_correction(review):
    w, wt, team, issue, card, result, seen = review
    recorded, defects = [], []
    w._lead_session = _agent_writes("1")
    w.control.add_review = lambda key, s, who, role, verdict, note, **kw: (recorded.append((role, verdict, kw)) or True, "ok")
    w._lead_defect = lambda issue, card, team, note, sha: defects.append(note)
    v = w._lead_review(issue, card, team, wt, result)
    assert v and v["verdict"] == "defect"
    assert recorded == [("lead", "defect", {})] and defects and "only a person may record" in defects[0]


def outside_any_run(monkeypatch, tmp_path):
    for name in ("FOREMAN_RUN_DIR", "FOREMAN_RUN_ID", "FOREMAN_SESSION", "FOREMAN_SESSION_ID", "FOREMAN_HANDOFF"):
        monkeypatch.delenv(name, raising=False)
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def test_mcp_refuses_a_pass_with_followup_that_lists_defects_or_names_the_card_itself(world, monkeypatch, tmp_path):
    from workcard import mcp_server
    cfg, q, ctl, _ = world
    outside_any_run(monkeypatch, tmp_path / "person")
    add(q, state_="verified")
    follow = add(q, "the follow-up")
    verified(ctl)
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.approval.approver", lambda c: "owner")
    base = {"repo": "acme/app", "number": 1, "role": "visual", "verdict": "pass-with-followup", "note": "x"}
    for extra in ({"followup": "1"}, {"followup": "999"}, {},
                  {"followup": str(follow), "defects": [{"what": "the seam"}]}):
        with pytest.raises(mcp_server.ToolError):
            mcp_server.call("foreman_verdict", {**base, **extra})
    assert not ctl.task(K).get("reviews")
    assert "passed with follow-up" in mcp_server.call("foreman_verdict", {**base, "followup": str(follow)})


@pytest.mark.parametrize("how", ["env", "cwd", "env-without-folder"])
def test_mcp_verdict_inside_a_run_is_the_runs_verdict_never_a_persons_review(world, monkeypatch, tmp_path, how):
    """A Codex reviewer has the whole foreman MCP server. Inside its run, foreman_verdict with a number must not record
    a review under the person's identity (`mcp:<approver>`): it is the run's own verdict, pass-with-followup refused."""
    from workcard import mcp_server
    from workcard.ledger import Ledger
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    follow = add(q, "the follow-up")
    verified(ctl)
    outside_any_run(monkeypatch, tmp_path / "elsewhere")
    wt = tmp_path / "wt"
    run_dir = wt / ".foreman" / "review-independent"
    Ledger.create(run_dir, {"goal": "g"}, {"key": K, "run_id": "r-independent", "role": "independent"})
    if how == "env":
        monkeypatch.setenv("FOREMAN_RUN_DIR", str(run_dir))
    elif how == "cwd":
        (wt / "src").mkdir(parents=True)
        monkeypatch.chdir(wt / "src")                # the vendor started the server in the agent's folder, no env
    else:
        monkeypatch.setenv("FOREMAN_RUN_ID", "r-independent")
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.approval.approver", lambda c: "owner")
    base = {"repo": "acme/app", "number": 1, "role": "independent", "note": "x"}
    for verdict in ("pass-with-followup", "pass"):
        try:
            out = mcp_server.call("foreman_verdict", {**base, "verdict": verdict, "followup": str(follow)})
        except mcp_server.ToolError as e:
            out = f"refused: {e}"
        if verdict == "pass-with-followup" or how == "env-without-folder":
            assert out.startswith("refused"), out
    with pytest.raises(mcp_server.ToolError):            # another card than the run's own
        mcp_server.call("foreman_verdict", {**base, "number": follow, "verdict": "pass"})
    assert not ctl.task(K).get("reviews")                 # nothing recorded as mcp:owner
    if how != "env-without-folder":
        assert read_json(run_dir / "verdict.json")["verdict"] == "pass"     # the run's verdict file, for the worker


def test_a_kept_worktrees_finished_run_folder_is_not_a_run_and_a_person_is_told_what_to_unset(world, monkeypatch,
                                                                                                 tmp_path):
    """Reviewer notes on #57: a person whose MCP server starts in a kept worktree is not mistaken for that ended run,
    and a refusal tells a person which variable to unset."""
    from workcard import mcp_server
    from workcard.ledger import Ledger
    from workcard.util import write_json
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    follow = add(q, "the follow-up")
    verified(ctl)
    outside_any_run(monkeypatch, tmp_path / "elsewhere")
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.approval.approver", lambda c: "owner")
    wt = tmp_path / "kept"
    finished = wt / ".foreman"
    Ledger.create(finished, {"goal": "g"}, {"key": K, "run_id": "build"})
    write_json(finished / "result.json", {"ok": True})                                     # the build finished
    assert not runtools.run_live(finished)
    monkeypatch.chdir(wt)
    run, marker = runtools.run_context()
    assert run is None and marker                                   # an ended run's folder: refused, never a person
    with pytest.raises(mcp_server.ToolError) as e:
        mcp_server.call("foreman_verdict", {"repo": "acme/app", "number": 1, "role": "visual", "note": "x",
                                            "verdict": "pass"})
    assert "run it from outside that folder" in str(e.value) and not ctl.task(K).get("reviews")
    monkeypatch.chdir(tmp_path / "elsewhere")                      # the same person outside the worktree
    out = mcp_server.call("foreman_verdict", {"repo": "acme/app", "number": 1, "role": "visual", "note": "x",
                                              "verdict": "pass-with-followup", "followup": str(follow)})
    assert "passed with follow-up" in out and ctl.task(K)["reviews"][-1]["by"] == "mcp:owner"

    ended = tmp_path / "gone" / ".foreman"
    Ledger.create(ended, {"goal": "g"}, {"key": K, "run_id": "old"})
    write_json(ended / "result.json", {"ok": True})
    monkeypatch.setenv("FOREMAN_RUN_DIR", str(ended))           # an agent whose run ended, or a person's stale shell
    with pytest.raises(mcp_server.ToolError) as e:
        mcp_server.call("foreman_verdict", {"repo": "acme/app", "number": 1, "role": "visual", "note": "x",
                                            "verdict": "pass"})
    assert "if you are a person, unset FOREMAN_RUN_DIR" in str(e.value)
    assert len(ctl.task(K)["reviews"]) == 1


def test_a_run_past_any_time_window_is_still_live(tmp_path):
    """Final review of #57: with the backstop off (backstop_factor = 0) a run may go on for hours; a fixed time window
    let such an agent reach the person path. Only a result.json ends a run folder."""
    from workcard.ledger import Ledger
    from workcard.util import write_json
    d = tmp_path / ".foreman"
    Ledger.create(d, {"goal": "g", "budget": {"minutes": 10}}, {"key": K, "run_id": "long"})
    st = read_json(d / "state.json")
    write_json(d / "state.json", {**st, "started_at": "2026-11-01T10:00:00+00:00"})        # days ago, still running
    assert runtools.run_live(d)
    assert runtools.run_context(tmp_path)[0] == d
    write_json(d / "result.json", {"ok": True})
    assert not runtools.run_live(d)


def test_an_ended_review_folder_refuses_a_person_and_records_nothing(world, monkeypatch, tmp_path):
    """Final review of #57: a person in a kept worktree naming that worktree's own card had the verdict written into
    the old review folder (nobody reads it) and was told it was recorded. The worker marks the folder ended; an
    ended folder refuses with the hint, and nothing is written."""
    from workcard import mcp_server
    from workcard.ledger import Ledger
    from workcard.util import write_json
    cfg, q, ctl, _ = world
    add(q, state_="verified")
    verified(ctl)
    outside_any_run(monkeypatch, tmp_path / "elsewhere")
    monkeypatch.setattr(mcp_server, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr("workcard.approval.approver", lambda c: "owner")
    d = tmp_path / "kept" / ".foreman" / "review-independent"
    Ledger.create(d, {"goal": "g"}, {"key": K, "run_id": "old-review-independent"})
    write_json(d / "result.json", {"ended": "2026-11-09T10:00:00+00:00"})   # what _lead_session writes at the end
    monkeypatch.chdir(tmp_path / "kept")
    with pytest.raises(mcp_server.ToolError) as e:
        mcp_server.call("foreman_verdict", {"repo": "acme/app", "number": 1, "role": "independent", "note": "x",
                                            "verdict": "pass"})
    assert "run it from outside that folder" in str(e.value)
    assert not (d / "verdict.json").exists() and not ctl.task(K).get("reviews")


# -- 2026-11-28: a command printed in a message runs as written ----------------------------------------------------------
# The correction-cap message printed `work accept <n> --override-defect` with no `--sha`, which `work accept` requires, and
# three messages told the user to `work retry` a verified or running card, which `work retry` refuses.
def printed_commands(text):
    """Every `work <command> ...` in a message, each parsed by the real parser (a command that cannot run fails here)."""
    import re
    import shlex
    from workcard.console import command_words
    cmds = "|".join(command_words())            # "work" is also a word ("accept the work as it is"): commands only
    found = [m.group(0).strip() for m in re.finditer(rf"\bwork (?:{cmds})\b [^`();\n]*", text)]
    for cmd in found:
        try:
            cli.build_parser().parse_args(shlex.split(cmd)[1:])
        except SystemExit:
            raise AssertionError(f"the message prints a command that does not run as written: {cmd!r}\n{text}")
    return found


def test_the_correction_cap_message_gives_the_accept_command_with_its_sha(world):
    from tests.test_correction_depth import chain, defect_on
    cfg, q, ctl, w = world
    head = chain(q, ctl, 4)
    _, why = defect_on(world, head)
    n = head.split("#")[1]
    assert mandate.at_cap(why)
    cmds = printed_commands(why)
    assert f"work accept {head} --sha {SHA} --override-defect" in cmds and len(cmds) == 3   # accept, correct, cancel
    assert f"work correct {head} --note" in why and f"work cancel {head}" in why              # the full key: a bare number fails with several repos
    w._settle_round(q.get("acme/app", int(n)), SHA, "lead")                  # what the worker posts on the issue
    (comment,) = [c for c in q.comments("acme/app", int(n)) if "no correction task was filed" in c]
    assert f"work accept {head} --sha {SHA} --override-defect" in printed_commands(comment)


def approved_then_edited(q, ctl, state_):
    from workcard import approval
    n = add(q, state_=state_)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    set_rec(ctl, K, state=state_, generation=1)
    i = q.get("acme/app", n)
    i.body = i.body.replace("build the quest log", "build the quest log, with tabs")
    q._save(i)
    return i


@pytest.mark.parametrize("state_, offered", [("ready", None), ("blocked", "retry"), ("claimed", "release"),
                                             ("verified", "correct")])
def test_fm_approve_after_an_edit_names_what_builds_the_new_text_in_that_state(world, monkeypatch, capsys, state_, offered):
    cfg, q, ctl, _ = world
    approved_then_edited(q, ctl, state_)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=K, yes=True))
    out = capsys.readouterr().out
    assert "re-approved after an edit: #1" in out
    cmds = printed_commands(out)
    assert ("work retry" in out) is (state_ == "blocked")              # work retry refuses a verified or running card
    assert [c.split()[1] for c in cmds][:1] == ([offered] if offered else [])
    assert all(K in c for c in cmds)


@pytest.mark.parametrize("rec_state", ["blocked", "verified", "accepted"])
def test_a_ready_label_the_control_repo_does_not_agree_with_offers_fm_retry_only_for_a_blocked_card(world, rec_state):
    from workcard import approval
    cfg, q, ctl, w = world
    n = add(q)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    set_rec(ctl, K, state=rec_state, generation=1)
    w._why_now = {}
    assert not w._try_start(q.get("acme/app", n), ({}, {}))
    why = w._why_now[K]
    assert f"the control repo says {rec_state}" in why
    cmds = printed_commands(why)
    assert cmds == ([f"work retry {K}"] if rec_state == "blocked" else [f"work why {K}"])


@pytest.mark.parametrize("outcome, offered", [("verified", ["correct"]), ("blocked", ["approve", "retry"]), ("done", [])])
def test_the_report_of_a_run_whose_card_was_edited_names_a_command_that_runs(world, outcome, offered):
    cfg, q, ctl, w = world
    n = add(q)
    result = {"run_id": "r1", "generation": 1, "state": outcome, "host": "lap1", "vendor": "fake", "size": "S",
              "tested_sha": SHA, "base_sha": SHA, "agent_summary": "", "stages": [], "evidence_valid": True,
              "usage": {}, "budget": {}, "backstop": False, "artifacts": [], "code_repo": "acme/app",
              "card": {"version": 1, "changed": True}}
    text = w._report(q.get("acme/app", n), None, result, False)
    (line,) = [l for l in text.splitlines() if "edited while this run was building" in l]
    cmds = printed_commands(line)
    assert [c.split()[1] for c in cmds] == offered and all(K in c for c in cmds)
    assert ("work retry" in line) is (outcome == "blocked")


def test_the_accept_refusal_and_the_worker_log_name_the_card_and_the_sha(world, monkeypatch):
    from workcard import accept
    from tests.test_gap_fixes import add, verified_with_review
    cfg, q, ctl, w = world
    add(q, state_="verified")
    verified_with_review(ctl)
    monkeypatch.setattr(accept, "tag_accepted", lambda *a, **k: None)
    ok, msg = accept.accept(cfg, q, ctl, K, SHA, "me")
    assert not ok and f"work accept {K} --sha {SHA} --override-defect" in printed_commands(msg)
    import inspect
    from workcard import worker
    source = "".join(inspect.getsource(c) for c in worker.Worker.__mro__ if c.__module__.startswith("workcard.worker"))
    assert "`work accept {rec['key']} --sha {v['sha']} --override-defect`" in source   # the PR-approval log line

"""2026-11-27, the owner on `work` output: "make it look awesome in the console, and see if there is any non-relevant stuff
being printed. `work status`: I expect this to show the actual status of the machines, not all the cards; it is too much."

Measured that day: `work status` printed 101 lines (three machine lines each a screen wide, then ~90 cards with merged and
cancelled ones), `work studio` 112 (whole review notes and PowerShell traces in the desk), `work doctor` 58 (almost all
`[ok]`). Now `work status` is the machines and counts, `--board` the open cards grouped by who acts next, `work studio`
entries are three lines, `work doctor` collapses the passing checks, and every row fits the window. Piped output (what
agents and scripts read) has no escape codes and ASCII symbols; a console that cannot encode a symbol gets ASCII too.
"""
import argparse
import io
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from workcard import cli, console as con, doctor, ui
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import iso
from tests.test_studio_assets import LocalControl

REPO = "acme/app"
ESC = "\x1b["


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """`work --plain` and `-v` set WORKCARD_PLAIN / WORKCARD_VERBOSE (and their first names, FOREMAN_...) for the
    process; give every test a clean one back."""
    for var in ("NO_COLOR", "FM_PLAIN", *(k for v in (con.PLAIN_ENV, con.WIDTH_ENV, con.VERBOSE_ENV)
                                          for k in (v, v.replace("WORKCARD_", "FOREMAN_")))):
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Three machines (one building #1, one stale, one paused on an older version) and cards in every state."""
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg(REPO)], heartbeat_seconds=60)
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    body = render_body(TaskCard(goal="do the thing", acceptance=["true"]))
    cards = [("claimed", "Build the harbour gate"), ("ready", "Paint the ferry sign"), ("merged", "Old merged card"),
             ("cancelled", "Old cancelled card"), ("blocked", "A blocked card"), ("proposed", "A proposed card")]
    for state, title in cards:
        n = q.create(REPO, title, body, [f"fm:{state}"])
        if state in ("merged", "cancelled"):
            q.close_issue(REPO, n)
    now = datetime.now(timezone.utc)
    hb = lambda host, **kw: (ctl.root / "workers" / f"{host}.json").write_text(json.dumps({
        "host": host, "heartbeat": iso(), "heartbeat_interval_s": 60, "vendors": ["codex", "claude"], "caps": ["dotnet", "git"],
        "slots": {"agent": 2}, "slot_users": [], "running": [], "load": {"cpu_percent": 5}, "version": "0.1.20",
        "commit": "abc1234", "why": {}, "idle": "", **kw}), encoding="utf-8")
    hb("lap1", slot_users=[{"key": f"{REPO}#1", "kind": "build", "slot": "agent", "vendor": "codex"}], running=[f"{REPO}#1"],
       why={f"{REPO}#2": "Pinned to lap9 (requires.host); this is lap1."})
    hb("lap2", heartbeat=iso(now - timedelta(hours=3)))
    hb("lap3", paused=True, paused_reason="play-testing", version="0.1.9", commit="def5678")
    (ctl.root / "claims" / "c1.json").write_text(json.dumps({"key": f"{REPO}#1", "worker": "lap1", "vendor": "codex",
                                                             "run_id": "r1", "claimed_at": iso(now - timedelta(minutes=14)),
                                                             "expires_at": iso(now + timedelta(minutes=5))}), encoding="utf-8")
    import workcard.config as config_mod
    import workcard.control as control_mod
    import workcard.queue as queue_mod
    monkeypatch.setattr(config_mod, "load", lambda **kw: cfg)       # work doctor loads with strict=False
    monkeypatch.setattr(queue_mod, "make_queue", lambda c, **kw: q)
    monkeypatch.setattr(control_mod, "ControlRepo", lambda c: ctl)
    monkeypatch.setattr(cli, "_ctx", lambda interactive=True: (cfg, q, ctl))
    from workcard import approval
    approval.record(ctl, [q.get(REPO, 2)], "owner")      # the ready card is approved: it waits on no person
    return cfg, q, ctl


def run(argv, capsys) -> str:
    try:
        cli.main(argv)
    except SystemExit as e:
        if e.code not in (0, None):
            raise
    return capsys.readouterr().out


def tty(monkeypatch, encoding="utf-8"):
    """Make stdout a coloured terminal with this encoding."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding)
    stream.isatty = lambda: True
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(ui, "_tty", lambda: True)
    monkeypatch.setattr(ui, "_vt", True)
    monkeypatch.setenv("TERM", "xterm-256color")
    return stream


# -- work status: the machines --------------------------------------------------------------------------------------------
def test_default_status_shows_the_machines_and_counts_and_no_card_lines(world, capsys):
    out = run(["status"], capsys)
    lines = out.splitlines()
    assert "MACHINES" in lines and len(lines) < 25, out
    board = next(l for l in lines if l.startswith("BOARD"))
    assert "1 building" in board and "1 ready" in board and "1 blocked" in board
    assert "#1" in out                                      # what lap1 builds, under its machine
    for card in ("#2", "#3", "#4", "#5", "#6", "Paint the ferry sign", "Old merged card", "A proposed card"):
        assert card not in out, card                        # no per-card board lines in the default view
    assert "work status --board" in lines[-1]                 # where the cards went


def test_each_machine_shows_its_state_stale_paused_and_behind(world, capsys):
    out = run(["status"], capsys)
    lap1 = next(l for l in out.splitlines() if "lap1" in l)
    lap2 = next(l for l in out.splitlines() if "lap2" in l)
    lap3 = next(l for l in out.splitlines() if "lap3" in l)
    assert "1/2 building" in lap1 and "behind" not in lap1
    assert "no heartbeat for 3 h" in lap2                   # a stale heartbeat is its own state, in words
    assert "PAUSED: play-testing" in lap3 and "workcard 0.1.9 (behind: 0.1.20 is out)" in lap3
    assert "14 min" in out and "Build the harbour gate" in out      # the running card with its age
    assert "free slot: 1 ready, none fits (1 pinned elsewhere)" in out
    assert "caps" not in out and "dotnet" not in out        # caps and vendors moved to -v
    verbose = run(["status", "-v"], capsys)
    assert "caps dotnet,git" in verbose and "vendors codex, claude" in verbose and "CLAIMS" in verbose


def test_friendly_machine_names_from_the_studio_settings(world, capsys):
    cfg, _, _ = world
    cfg.studio = {"machine_names": {"LAP1": "MSI"}}
    assert "MSI (lap1)" in run(["status"], capsys)


# -- work status --board ----------------------------------------------------------------------------------------------------
def test_board_lists_open_cards_by_group_and_hides_merged_and_cancelled_without_all(world, capsys):
    out = run(["status", "--board"], capsys)
    assert out.index("BLOCKED (1)") < out.index("BUILDING (1)") < out.index("READY (1)") < out.index("PROPOSED (1)")
    assert "#2" in out and "Paint the ferry sign" in out and "Pinned to lap9" in out     # the reason it is not moving
    assert "Old merged card" not in out and "Old cancelled card" not in out
    assert "2 merged, done, cancelled or planned card(s) hidden" in out
    everything = run(["status", "--board", "--all"], capsys)
    assert "Old merged card" in everything and "Old cancelled card" in everything
    assert run(["board"], capsys) == out                    # `work board` is the same view


def test_the_classic_listing_is_still_there(world, capsys):
    out = run(["status", "--full"], capsys)
    assert "WORKERS" in out and "CLAIMS" in out and "fm:ready" in out


# -- what reaches a pipe --------------------------------------------------------------------------------------------------
def test_piped_output_has_no_escape_codes_and_ascii_symbols(world, capsys):
    for argv in (["status"], ["status", "-v"], ["status", "--board", "--all"]):
        out = run(argv, capsys)
        assert ESC not in out and "●" not in out and "·" not in out, argv
        assert all(ord(ch) < 128 for ch in out), argv


def test_a_terminal_gets_colour_and_symbols_and_plain_turns_them_off(world, monkeypatch):
    stream = tty(monkeypatch)
    cli.main(["status"])
    stream.flush()
    text = stream.buffer.getvalue().decode("utf-8")
    assert ESC in text and "●" in text                    # proves the pipe test above can fail
    stream = tty(monkeypatch)
    cli.main(["status", "--plain"])
    stream.flush()
    assert ESC not in stream.buffer.getvalue().decode("utf-8")


def test_a_stream_that_cannot_encode_the_symbols_gets_ascii(monkeypatch):
    tty(monkeypatch, encoding="cp1252")              # the Windows console of 2026-11-24: no ●, but … and · exist in it
    assert con.sym("up") == "*" and con.sym("ellipsis") == "…" and con.sep() == " · "
    tty(monkeypatch, encoding="ascii")
    assert con.sym("up") == "*" and con.sym("ellipsis") == "..." and con.sep() == ", " and con.sym("approx") == "~"
    tty(monkeypatch, encoding="utf-8")
    assert con.sym("up") == "●" and con.sep() == " · "


# -- widths -----------------------------------------------------------------------------------------------------------------
def test_rows_never_exceed_the_given_width(world, capsys, monkeypatch):
    monkeypatch.setenv(con.WIDTH_ENV, "40")
    for argv in (["status"], ["status", "-v"], ["status", "--board", "--all"]):
        for line in run(argv, capsys).splitlines():
            assert con.visible(line) <= 40, (argv, line)


def test_fit_cuts_by_visible_width_and_keeps_colour_escapes_whole():
    painted = "\x1b[1mabcdefghij\x1b[0m klmnop"
    cut = con.fit(painted, 8)
    assert cut == "\x1b[1mabcde...\x1b[0m" and con.visible(cut) == 8          # the open colour is closed after the cut
    assert con.fit("short", 8) == "short" and con.fit("x" * 20, None) == "x" * 20
    assert con.fit("first line\nsecond line", 80) == "first line"               # a row never wraps
    assert con.visible("日本") == 4 and con.visible(con.fit("日本語のテキスト", 7)) <= 7
    assert con.columns([["a", "bb", "c"], ["ccc", "d", ""]]) == ["a    bb  c", "ccc  d"]


def test_ages_and_clock_times_in_words():
    assert [con.ago(s) for s in (48, 240, 7300, 3 * 86400)] == ["48 s", "4 min", "2 h", "3 d"]
    tz = timezone(timedelta(hours=1))
    at = datetime(2026, 11, 27, 9, 30, tzinfo=timezone.utc)
    assert con.clock("2026-11-27T09:12:00+00:00", at, tz) == "10:12"
    assert con.clock("2026-11-26T09:12:00+00:00", at, tz) == "Thu 26 Nov 10:12"


def test_keys_are_short_with_one_repo_and_commands_name_the_bare_number():
    one, two = [REPO], [REPO, "acme/other"]
    assert con.short_key(f"{REPO}#12", one) == "#12" and con.short_key(f"{REPO}#12", two) == f"{REPO}#12"
    text = f"see {REPO}#12, then work accept {REPO}#12 --sha abc and work studio apply"
    assert con.short_keys(text, one) == "see #12, then work accept 12 --sha abc and work studio apply"
    assert con.short_keys(text, two) == text


# -- work doctor ---------------------------------------------------------------------------------------------------------------
def test_doctor_collapses_the_passing_checks_and_still_exits_non_zero(world, capsys, monkeypatch):
    results = [doctor.Check(f"check {i}", doctor.OK, "fine") for i in range(3)] + [
        doctor.Check("gh login", doctor.FAIL, "not logged in", "gh auth login"), doctor.Check("disk", doctor.WARN, "low")]
    monkeypatch.setattr(doctor, "checks", lambda cfg, network=True: results)
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor"])
    out = capsys.readouterr().out
    assert e.value.code == 1
    assert "3 checks passed" in out and "check 0" not in out and "check 2" not in out
    assert "not logged in" in out and "gh auth login" in out and "low" in out       # problems and warnings in full
    with pytest.raises(SystemExit):
        cli.main(["doctor", "-v"])
    assert "check 0" in capsys.readouterr().out
    monkeypatch.setattr(doctor, "checks", lambda cfg, network=True: results[:3])
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor"])
    assert e.value.code == 0 and "All good." in capsys.readouterr().out


# -- work studio -----------------------------------------------------------------------------------------------------------------
def test_studio_desk_entries_stay_within_three_lines_by_default(world, capsys):
    cfg, _, _ = world
    note = "independent: Journey.cs:959 still walks to Fotis\n\n1. WHERE: Views 35 and 125\n   WRONG: plastic\nAt build.ps1:1029 char:38"
    st = {"name": "Studio", "director": "me", "pool": {"usd_month": 1.0}, "unassigned": 0, "teams": [],
          "waiting_on_correction": [],
          "desk": [{"key": f"{REPO}#7", "title": "A boat", "team": "Quests", "risk": "medium", "why": note,
                    "reasons": [f"OPEN DEFECT: {note}", "234 changed lines"], "accept": f"work accept {REPO}#7 --sha abc"},
                   {"key": f"{REPO}#8", "title": "Conflicts", "team": None, "risk": None, "why": "re-running on main as #9",
                    "reasons": ["blender-run: Blender not found\nAt E:\\build.ps1:1029 char:38\n+ ~~~~"], "accept": None}]}
    cli._print_studio(cfg, st)
    out = capsys.readouterr().out
    desk = out.split("YOUR DESK (2)\n")[1].split("\n\n")[0].splitlines()
    assert desk == ["  [MEDIUM] #7 A boat  (Quests)", "           independent: Journey.cs:959 still walks to Fotis",
                    "           work accept 7 --sha abc",
                    "  [?     ] #8 Conflicts", "           re-running on main as #9", "           work why 8"], desk
    assert "WRONG" not in out and "char:38" not in out and "234 changed lines" not in out
    cli._print_studio(cfg, st, verbose=True)
    assert "234 changed lines" in capsys.readouterr().out


# -- the rest -------------------------------------------------------------------------------------------------------------------
def test_progress_notes_are_dropped_when_piped_unless_verbose(monkeypatch):
    piped = io.StringIO()
    monkeypatch.delenv(con.VERBOSE_ENV, raising=False)
    con.progress("waiting for the control repo, held by lap2...", piped)
    assert piped.getvalue() == ""
    monkeypatch.setenv(con.VERBOSE_ENV, "1")
    con.progress("waiting for the control repo, held by lap2...", piped)
    assert "waiting for the control repo" in piped.getvalue()


def test_help_groups_the_commands_and_parsing_is_unchanged(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    assert out.index("everyday:") < out.index("  status ") < out.index("used by agents and tools:") < out.index("  verdict ")
    names = {c.dest for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction) for c in a._choices_actions}
    grouped = {n for _, g in cli.COMMAND_GROUPS for n in g}
    assert names <= grouped, names - grouped                 # every command is under a heading
    a = cli.build_parser().parse_args(["status", "--board", "--all"])
    assert a.cmd == "status" and a.board and a.all


def test_fm_locks_lists_without_a_repo_flag(world, capsys):
    assert run(["locks"], capsys).strip() == "no locks held"     # it crashed: Namespace has no attribute 'repo'


def test_fm_why_answers_first_merges_the_machines_and_ends_with_the_next_command():
    cfg = Config(home=None, repos=[RepoCfg(REPO)])
    d = {"title": "Character screen", "label": "label fm:ready, control state not started", "state": "ready",
         "issue_state": "ready", "hosts": ["lap1", "lap2", "lap3"], "extra": [],
         "move": {"who": "nobody yet", "why": "it cannot start: waits for #1698 to be accepted"},
         "findings": [("✖", "waits for #1698 to be accepted (it is not started)"),
                      ("·", "lap1: Waiting for #1698 to be accepted or merged. (as of 2 min ago)"),
                      ("·", "lap2: Waiting for #1698 to be accepted or merged. (as of 1 min ago)"),
                      ("·", "lap3: Waiting for #1698 to be accepted or merged. (as of 4 min ago)"),
                      ("·", "lap1 idle: 14 ready task(s) not started. First: Pinned to lap9")]}
    out = cli.why_lines(cfg, f"{REPO}#1813", d, w=None)
    assert out[0] == "#1813  Character screen" and out[1].startswith("  next move: nobody yet: it cannot start")
    assert "  - every machine: Waiting for #1698 to be accepted or merged." in out
    assert not any("idle" in l for l in out) and out[-1] == "Next: work why 1698"
    assert sum("Waiting for #1698" in l for l in cli.why_lines(cfg, f"{REPO}#1813", d, verbose=True, w=None)) == 3

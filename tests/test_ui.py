"""Console styling: decorated on a real terminal, byte-identical plain text everywhere else."""
import pytest

from workcard import ui
from workcard.doctor import FAIL, OK, WARN, Check, render
from workcard.update import script


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(ui, "_tty", lambda: True)
    monkeypatch.setattr(ui, "_vt", True)
    for var in ("NO_COLOR", "FM_PLAIN", "TERM"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


def test_plain_when_not_a_terminal(capsys):
    assert not ui.enabled()
    assert ui.ok("done") == "done" and ui.warn("w") == "w" and ui.fail("f") == "f" and ui.step("s") == "s"
    assert ui.paint("x", "ok") == "x"
    assert ui.panel(["a", "b"], "t") == "a\nb"
    ui.banner("update")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("var,value", [("NO_COLOR", "1"), ("FM_PLAIN", "1"), ("TERM", "dumb")])
def test_escape_hatches_win_over_a_terminal(tty, monkeypatch, var, value):
    assert ui.enabled()
    monkeypatch.setenv(var, value)
    assert not ui.enabled()
    assert ui.ok("done") == "done"


def test_decorated_on_a_terminal(tty, monkeypatch):
    monkeypatch.setattr(ui, "unicode_ok", lambda: True)
    assert "\x1b[" in ui.ok("done") and "✔" in ui.ok("done") and ui.ok("done").endswith("done")
    box = ui.panel(["hello"], "title")
    assert box.splitlines()[0].count("╭") == 1 and "hello" in box


def test_ascii_glyphs_without_utf8(tty, monkeypatch):
    monkeypatch.setattr(ui, "unicode_ok", lambda: False)
    text = ui.ok("done") + ui.panel(["x"]) + ui.step("s")
    assert all(ord(ch) < 128 for ch in text)


def test_banner_prints_gradient_logo(tty, monkeypatch, capsys):
    monkeypatch.setattr(ui, "width", lambda: 100)
    ui.banner("update")
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.setattr(ui, "unicode_ok", lambda: False)
    out = capsys.readouterr().out
    ui.banner("update")
    out = capsys.readouterr().out
    assert out.count("\x1b[38;5;") == len(ui.LOGO) and "update" in out and ui.TAGLINE in out


def test_block_logo_rows_line_up():
    assert len(ui.BLOCK_LOGO) == 6 and len({len(l) for l in ui.BLOCK_LOGO}) == 1


def test_truecolor_banner_sweeps_blocks(tty, monkeypatch, capsys):
    monkeypatch.setattr(ui, "unicode_ok", lambda: True)
    monkeypatch.setattr(ui, "width", lambda: 100)
    monkeypatch.setenv("COLORTERM", "truecolor")
    ui.banner("status")
    out = capsys.readouterr().out
    assert "█" in out and "\x1b[38;2;" in out and "status" in out


BOARD = ["WORKERS",
         "  MAC                  up        3s ago  vendors=claude running=1 cpu=12% caps=unity",
         "  WIN                  SILENT  900s ago  vendors=codex running=0 cpu=None% caps=",
         "CLAIMS",
         "SPEND TODAY  claude: 90,000/100,000",
         "SPEND MONTH  nothing yet",
         "BOARD o/game",
         "  #7     fm:ready     [S   ] code  claude  Build the thing",
         "  #8     fm:blocked   [M   ] code  claude  NOT-APPROVED  Other thing"]


def test_board_plain_is_byte_identical():
    assert ui.board(BOARD) == "\n".join(BOARD)


def test_board_decorates_on_a_terminal(tty, monkeypatch):
    monkeypatch.setattr(ui, "unicode_ok", lambda: True)
    monkeypatch.setenv("COLORTERM", "truecolor")
    out = ui.board(BOARD)
    assert "TALLY" in out and "█" in out and "fm:ready" not in out and " ready " in out
    assert "░" in out                                   # the spend meter
    assert "\x1b[31;1mSILENT" in out and "\x1b[33;1mNOT-APPROVED" in out


def test_bare_fm_is_a_usage_error_when_plain():
    from workcard.cli import main
    with pytest.raises(SystemExit) as e:
        main([])
    assert e.value.code == 2


def test_bare_fm_shows_splash_on_a_terminal(tty, monkeypatch, capsys):
    from workcard.cli import main
    monkeypatch.setattr(ui, "width", lambda: 100)
    main([])
    out = capsys.readouterr().out
    assert "START HERE" in out and "work demo" in out


def test_version_flag(capsys):
    from workcard.cli import main
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.startswith("workcard ")


def test_banner_falls_back_when_narrow(tty, monkeypatch, capsys):
    monkeypatch.setattr(ui, "width", lambda: 20)
    ui.banner("update")
    assert "|" not in capsys.readouterr().out


def test_spinner_says_once_when_plain():
    said = []
    with ui.spinner("waiting for x", said.append):
        pass
    assert said == ["waiting for x"]


def test_spinner_animates_then_clears(tty, monkeypatch, capsys):
    import time
    said = []
    with ui.spinner("waiting", said.append):
        time.sleep(0.25)
    out = capsys.readouterr().out
    assert "\r\x1b[2K" in out and "waiting" in out and len(said) == 1


def test_doctor_render_is_unchanged_when_plain():
    results = [Check("git", OK, "fine"), Check("gh", WARN, "old", "upgrade"), Check("net", FAIL, "down", "retry")]
    text = render(results)
    assert "\x1b" not in text and "[ok]" in text and "fix: retry" in text and "1 problem(s), 1 warning(s)" in text


def test_doctor_render_is_colored_on_a_terminal(tty):
    text = render([Check("git", OK, "fine"), Check("net", FAIL, "down", "retry")])
    assert "\x1b[32;1m[ok]" in text and "\x1b[31;1m[FAIL]" in text


def test_narrate_highlights_steps(tty):
    out = ui.narrate("1. do it\n     detail\nplain")
    assert out.splitlines()[0].startswith("\x1b[") and "\x1b[2m     detail" in out and out.endswith("plain")


# (2026-11-26: under bash the installer runs inside try_install, which sends each try's output to the log)
@pytest.mark.parametrize("system,needle,to_log", [("Linux", "tee -a", '"$@" >> "$log" 2>&1'),
                                                  ("Windows", "Tee-Object", "& uv tool install x 2>&1 | Out-File -Append -Encoding utf8 $log")])
def test_follow_script_keeps_the_installers_output_in_the_log(tmp_path, system, needle, to_log):
    # 2026-11-25: --follow streamed the installer's raw output into the window; it shows one line per step now
    live = script(tmp_path, 123, ["uv", "tool", "install", "x"], system, follow=True)[1]
    quiet = script(tmp_path, 123, ["uv", "tool", "install", "x"], system)[1]
    assert needle not in live and needle not in quiet
    assert to_log in live and to_log in quiet


def test_follow_script_on_posix_does_not_wait_for_a_pid(tmp_path):
    live = script(tmp_path, 123, ["uv", "x"], "Linux", follow=True)[1]
    assert "kill -0" not in live and "trap '' INT" in live
    assert "kill -0 123" in script(tmp_path, 123, ["uv", "x"], "Linux")[1]


def test_follow_script_is_valid_bash(tmp_path):
    # 2026-12-12, first Windows CI run: the script went through write_text (\n became \r\n, which bash rejects) and a bare
    # "bash" (Windows finds the WSL launcher in System32 first). The bytes go to Git's bash on stdin instead.
    import subprocess
    from tests.conftest import git_bash
    bash = git_bash()
    if bash is None:
        pytest.skip("needs bash (Git Bash on Windows)")
    text = script(tmp_path, 1, ["uv", "tool", "install", "a b"], "Linux", follow=True)[1]
    r = subprocess.run([bash, "-n"], input=text.encode(), capture_output=True)
    assert r.returncode == 0, r.stderr.decode(errors="replace")

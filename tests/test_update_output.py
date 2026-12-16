"""2026-11-25, the owner after `work update --follow` in a Windows console: "the information should break and be
readable; now everything is in one line and it's hard to see what the next steps are". The hand-over was one
300-character sentence, the installer's raw output scrolled past, `work doctor` printed thirteen warnings of several
hundred characters each on one line, and nothing at the end said whether the update had worked."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from workcard import detect, doctor, ui, update
from workcard.config import Config
from workcard.doctor import FAIL, OK, WARN, Check

INSTALL = ["uv", "tool", "install", "--force", "--reinstall", "--refresh", "foreman[managed] @ git+https://x/y"]
ROLLBACK = ["uv", "tool", "install", "--force", "--reinstall", "--refresh", "foreman[managed] @ git+https://x/y@0123456789"]
TOOL = r"C:\Users\x\AppData\Roaming\uv\tools\foreman"
OLD, NEW = "0123456789", "abc1234def"
ESC = re.compile(r"\x1b\[[0-9;]*m")
LONG = ("acme/the-game#1328 claims '**', which overlaps 9 other open card(s) (#1263, #1303, #1304, #1310, "
        "#1311, #1312, ...): they cannot run while it does")
FIX = "narrow it to the files the card really writes, or give it its own folder"


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(ui, "_tty", lambda: True)
    monkeypatch.setattr(ui, "_vt", True)
    for var in ("NO_COLOR", "FM_PLAIN", "COLORTERM", "WT_SESSION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(ui, "width", lambda: 80)


def script(system, follow=True, rollback=True):
    return update.script(Path("C:/x"), 4242, INSTALL, system, follow=follow, expect=NEW, previous=OLD, tool=TOOL,
                         rollback=ROLLBACK if rollback else None, old_version="0.1.0")[1]


# -- wrapping ---------------------------------------------------------------------------------------------------------
def test_long_text_wraps_at_the_width_with_a_hanging_indent():
    lines = ui.wrap(LONG, 60, first=" [warn] wide scope  ", hang=" " * 20)
    assert len(lines) > 2 and all(len(l) <= 60 for l in lines)
    assert lines[0].startswith(" [warn] wide scope  acme/the-game")
    assert all(l.startswith(" " * 20) and l[20] != " " for l in lines[1:])        # under the text, not at column 0
    assert " ".join(l.strip() for l in lines).endswith(LONG)                      # every word, in order
    assert ui.wrap(LONG, None, first="> ") == ["> " + LONG] and ui.wrap("a\nb", None, hang="  ") == ["a", "  b"]


def test_a_narrow_window_and_a_word_longer_than_the_line():
    lines = ui.wrap("see https://host.test/" + "x" * 70 + " for more", 30, hang="    ")
    assert all(len(l) <= 30 for l in lines) and "".join(l.strip() for l in lines).count("x") == 70
    assert lines[0] == "see" and lines[-1].endswith("x for more") and len(lines) == 5
    assert all(len(l) <= 40 for l in ui.wrap(LONG, 5, hang=" " * 28))               # an absurd width still leaves room


def test_colour_escapes_take_no_room_and_are_never_cut(tty):
    text = ui.paint("[warn]", "warn") + " " + ui.paint(LONG, "err") + " and then some plain words to finish the line"
    lines = ui.wrap(text, 50, hang="    ")
    assert len(lines) > 3 and all(ui.visible(l) <= 50 for l in lines)
    for line in lines:
        assert not re.search(r"\x1b(?!\[[0-9;]*m)", line)                         # no escape was cut in two
        assert not ESC.sub("", line).count("\x1b")
    assert ESC.sub("", " ".join(l.strip() for l in lines)) == ESC.sub("", text)
    red = [l for l in lines if "\x1b[31;1m" in l]
    assert len(red) > 2 and all(ESC.findall(l)[-1] == "\x1b[0m" for l in red)     # closed at the break...
    assert all(l.endswith("\x1b[0m") for l in red[:-1])
    assert all(l.startswith("    \x1b[31;1m") for l in red[1:])                   # ...and opened again on the next line


# -- work doctor: wrapped; work doctor --brief: the counts and what is not ok ---------------------------------------------------
RESULTS = ([Check("git", OK, "fine"), Check("gh CLI", OK, "fine")]
           + [Check("wide scope", WARN, LONG.replace("#1328", f"#{n}"), FIX) for n in (1328, 1330, 1331, 1340)]
           + [Check("heavy_checks", WARN, "pattern 'cold-launch*' matches no check", "work team edit"),
              Check("update", FAIL, "work update failed 2026-11-25: install exited 2", "read update.log, then work update again")])


def test_the_doctor_wraps_long_text_under_itself_and_says_the_same():
    wide = doctor.render(RESULTS, None)
    assert wide == doctor.render(RESULTS) and max(map(len, wide.splitlines())) > 150      # piped: as it always was
    assert f" [warn] {'wide scope':<22} {LONG}\n   {'':<22} fix: {FIX}" in wide
    text = doctor.render(RESULTS, 80)
    lines = text.splitlines()
    assert all(len(l) <= 80 for l in lines)
    first = lines.index(next(l for l in lines if l.startswith(" [warn] wide scope")))
    assert lines[first + 1].startswith(" " * 31) and lines[first + 1][31] != " "
    assert re.sub(r"\s+", " ", text) == re.sub(r"\s+", " ", wide)                         # the same words, only wrapped


def test_the_brief_doctor_shows_the_counts_and_only_what_is_not_ok_grouped():
    text = doctor.render_brief(RESULTS, 80)
    lines = text.splitlines()
    assert lines[0].strip() == "2 ok, 5 warnings, 1 problem"
    assert all(len(l) <= 80 for l in lines) and all(ord(ch) < 128 for ch in text) and "\x1b" not in text
    assert "git" not in text and "fine" not in text                                # nothing that is ok
    assert text.index("[FAIL] update") < text.index("[warn] wide scope (4)") < text.index("[warn] heavy_checks")
    assert text.count("claims '**'") == 2 and "#1328" in text and "#1330" in text and "#1331" not in text
    assert "and 2 more: work doctor" in text and text.count("fix: narrow it") == 1   # one fix for the group
    fix = next(l for l in lines if "fix: narrow" in l)
    assert lines[lines.index(fix) + 1].startswith(" " * 14)                        # the fix continues under itself
    assert lines[-1].strip() == "Full list: work doctor"
    assert doctor.render_brief([Check("git", OK, "fine")], 80).strip() == "1 ok, 0 warnings, 0 problems"


def test_the_brief_doctor_is_coloured_on_a_terminal_and_fm_doctor_brief_prints_it(tty, monkeypatch, capsys):
    text = doctor.render_brief(RESULTS)
    assert "\x1b[31;1m[FAIL]" in text and "\x1b[33;1m5 warnings" in text
    assert all(ui.visible(l) <= 79 for l in text.splitlines())
    from workcard import cli, config
    monkeypatch.setattr(config, "load", lambda **kw: None)       # work doctor loads with strict=False
    monkeypatch.setattr(doctor, "checks", lambda cfg, network=True: RESULTS)
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor", "--brief"])
    out = capsys.readouterr().out
    assert e.value.code == 1 and "wide scope (4)" in ESC.sub("", out) and ui.TAGLINE not in out   # same exit code, no banner


# -- the result panel -------------------------------------------------------------------------------------------------------
def boxed(text, w):
    lines = text.splitlines()
    assert {ui.visible(l) for l in lines} == {w}, text
    return lines


@pytest.mark.parametrize("fancy", [False, True])
def test_a_successful_update_ends_in_a_panel_with_both_versions_and_what_to_do(fancy, request, monkeypatch):
    if fancy:
        request.getfixturevalue("tty")
        monkeypatch.setattr(ui, "unicode_ok", lambda: True)
    text = update.result_panel("updated", w=79, old="workcard 0.1.0 (0123456)", new="workcard 0.2.0 (abc1234)",
                               worker="registered and resumed: task 'Workcard Worker' (Running)", health="28 ok, 3 warnings, 0 problems",
                               next_steps=["Restart the Claude app sessions that use Workcard tools: 3 work mcp servers were stopped"])
    lines = boxed(text, 79)
    plain = ESC.sub("", text)
    arrow, corner = ("→", "╭── UPDATE COMPLETE ─") if fancy else ("->", "+-- UPDATE COMPLETE -")
    assert plain.startswith(corner) and f"workcard 0.1.0 (0123456)  {arrow}  workcard 0.2.0 (abc1234)" in plain
    assert "registered and resumed: task 'Workcard Worker' (Running)" in plain and "28 ok, 3 warnings, 0 problems" in plain
    assert "Next" in plain and "  1. Restart the Claude app sessions that use Workcard tools" in plain
    assert ("\x1b[32;1m" in lines[0]) is fancy and (fancy or all(ord(ch) < 128 for ch in text))
    assert "Nothing to do." in update.result_panel("updated", w=79, old="a", new="b", worker="w", health="h")


@pytest.mark.parametrize("fancy", [False, True])
def test_a_failed_update_says_what_failed_what_is_installed_now_and_what_to_run(fancy, request, monkeypatch):
    if fancy:
        request.getfixturevalue("tty")
        monkeypatch.setattr(ui, "unicode_ok", lambda: True)
    log = Path("C:/x/update.log")
    back = update.result_panel("rolled_back", w=79, old="workcard 0.1.0 (0123456)", log=log,
                               why="the new install did not pass its check (exit 1)")
    plain = ESC.sub("", back)
    boxed(back, 79)
    assert "UPDATE FAILED" in plain.splitlines()[0] and plain[0] == ("╭" if fancy else "+")
    assert "What failed  the new install did not pass its check (exit 1)" in plain
    flat = " ".join(plain.replace("|", " ").replace("│", " ").split())        # a row may wrap at 79 columns
    assert "the previous version, workcard 0.1.0 (0123456), was installed again" in flat
    assert str(log) in plain and "  2. Run it again: work update --follow" in plain
    assert ("\x1b[31;1m" in back) is fancy                                           # the failure colour
    gone = ESC.sub("", update.result_panel("failed", w=79, log=log, why="install exited 2"))
    boxed(gone, 79)
    assert "What failed  install exited 2" in gone and "started again on whatever is installed" in gone
    assert "previous version" not in gone and str(log) in gone and "Run it again: work update --follow" in gone
    assert fancy or all(ord(ch) < 128 for ch in back + gone)


def test_already_up_to_date_is_one_line():
    text = update.result_panel("current", w=79, new="workcard 0.1.0 (abc1234)", health="28 ok, 0 warnings, 0 problems",
                               worker="registered and resumed: task 'Workcard Worker' (Running)")
    assert text.count("\n") == 0 and "Already up to date: workcard 0.1.0 (abc1234)" in text and "+--" not in text
    more = update.result_panel("current", w=79, new="workcard 0.1.0 (abc1234)", worker="not registered (not installed): work worker install",
                               next_steps=["Restart the Claude app sessions"])
    assert more.splitlines()[1:] == ["  Next 1. Worker not registered (not installed): work worker install",
                                     "  Next 2. Restart the Claude app sessions"]


def test_the_report_after_an_install_shows_the_health_in_brief_and_the_panel():
    said = []
    results = RESULTS + [Check("background worker", OK, "task 'Workcard Worker' (Running)")]
    assert update.report("0.1.0", OLD, apps_stopped=3, say=said.append, results=results, w=80,
                         info={"version": "0.2.0", "commit": NEW}) == 0
    text = "\n".join(said)
    assert all(len(l) <= 80 for l in text.splitlines())
    assert text.index("[8/8] FAIL  Health check") < text.index("3 ok, 5 warnings, 1 problem") < text.index("UPDATE COMPLETE")
    assert "workcard 0.1.0 (0123456)  ->  workcard 0.2.0 (abc1234)" in text and "task 'Workcard Worker' (Running)" in text
    assert "  1. Restart the Claude app sessions that use Workcard tools: 3 work mcp" in text
    assert "  2. Fix `update`: read update.log, then work update again" in text      # the first failing check, with its fix
    said.clear()
    update.report("0.1.0", NEW, say=said.append, results=[Check("git", OK, "fine")], w=80, info={"version": "0.1.0", "commit": NEW})
    assert "UPDATE COMPLETE" not in "\n".join(said) and said[-1].startswith("  Already up to date: workcard 0.1.0 (abc1234)")


# -- work update itself: one short line per step --------------------------------------------------------------------------
def run_update(tmp_path, monkeypatch, claims=(), **kw):
    cfg = Config(home=tmp_path / "home", host="lap1", update={"source": "foreman @ git+https://x/y@main"})
    cfg.home.mkdir()

    class Ctl:
        root = tmp_path / "home" / "control"

        def refresh(self):
            pass

        def _active_claims(self, root):
            return [{"key": k, "worker": "lap1"} for k in claims]
    monkeypatch.setattr(update, "run", lambda cmd, **k: type("P", (), {"returncode": 0, "stdout": f"{NEW}\trefs/heads/main\n", "stderr": ""})())
    monkeypatch.setattr(update, "launch", lambda *a, **k: None)
    monkeypatch.setattr(update, "install_info", lambda: {"version": "0.1.0", "commit": OLD})
    monkeypatch.setattr(detect, "in_packaged_app", lambda: False)
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(ui, "wrap_width", lambda: 79)
    said = []
    return cfg, update.update(cfg, Ctl(), say=said.append, sleep=lambda s: None, **kw), said


def test_fm_update_says_each_step_on_a_short_line_and_what_comes_next(tmp_path, monkeypatch):
    cfg, rc, said = run_update(tmp_path, monkeypatch)
    lines = "\n".join(said).splitlines()
    assert rc == 0 and all(len(l) <= 79 for l in lines)
    assert [l[:12].strip() for l in lines if l.startswith("  [")] == [f"[{n}/8] {'ok' if n < 4 else ''}".strip() for n in range(1, 9)]
    assert "" in said[:5] and any("expecting commit abc1234" in l for l in lines)   # groups, and the target
    text = "\n".join(lines)
    assert "workcard 0.1.0 (0123456)" in text and str(cfg.home / "update.log") in re.sub(r"\n\s*", "", text)   # a long path wraps
    assert text.index("[8/8]") < text.index("  Next") < text.index("1. Watch the log") < text.index("2. Run work doctor")
    assert "previous version is installed again" in text
    assert "--old-version 0.1.0 --old-commit 0123456789" not in next(cfg.home.glob("update.*")).read_text()   # not --follow


def test_work_that_does_not_finish_ends_in_a_panel_and_the_machine_stays_paused(tmp_path, monkeypatch):
    cfg, rc, said = run_update(tmp_path, monkeypatch, claims=["acme/app#12"], wait_minutes=0)
    text = "\n".join(said)
    assert rc == 1 and (cfg.home / "PAUSED").exists() and not list(cfg.home.glob("update.*"))
    assert "[2/8] FAIL  still running after 0 min: acme/app#12" in text and "+-- UPDATE NOT STARTED" in text
    assert "this machine stays paused" in text and "work update --now" in text and "work worker resume" in text


# -- the install script -------------------------------------------------------------------------------------------------------
def test_the_follow_script_shows_steps_keeps_raw_output_out_of_the_window_and_ends_with_the_report():
    for system in ("Windows", "Linux"):
        text = script(system)
        assert "Out-Host" not in text and "Tee-Object" not in text and "tee -a" not in text   # nothing raw to the window
        order = [text.index(s) for s in ("Step 4 'ok'", "Step 5 'work'", "Step 5 'ok'", "Step 6 'ok'", "Step 7 'ok'",
                                         "workcard update --report --old-version 0.1.0 --old-commit 0123456789 --apps-stopped")] \
            if system == "Windows" else [text.index(s) for s in ("step 4 ok", "step 5 work", "step 5 ok", "step 6 ok", "step 7 ok",
                                                                 "workcard update --report --old-version 0.1.0 --old-commit 0123456789 --apps-stopped")]
        assert order == sorted(order)
        fail = text[text.index("function Fail" if system == "Windows" else "fail() {"):text.index("== work update started")]
        for needle in ("UPDATE FAILED", "What failed", "the worker was started again on whatever is installed",
                       "update.log", "Run it again: work update --follow",
                       "the previous version, workcard 0.1.0 (0123456), was installed again"):
            assert needle in fail, needle
        assert text.index("== doctor output shown on the terminal") < text.index("work update finished $(")
    assert "workcard doctor 2>&1 | Out-File -Append -Encoding utf8 $log" in script("Windows", follow=False)


@pytest.mark.parametrize("system", ["Windows", "Linux"])
def test_the_script_the_worker_starts_for_itself_prints_nothing(system):
    text = script(system, follow=False)
    assert "Write-Host" not in text and "printf '  " not in text and "--report" not in text
    assert ("function Step($k, $state, $m) {" if system == "Windows" else "step() { echo") in text    # steps: the log only


def test_no_printed_line_of_the_powershell_script_depends_on_a_backslash_n():
    """In a PowerShell double-quoted string `\\n` is a backslash and an n, not a line break; and a Write-Host with
    -NoNewline must be followed by one that ends the line."""
    for follow in (False, True):
        lines = script("Windows", follow=follow).splitlines()
        for line in lines:
            for quoted in re.findall(r'"(?:[^"`]|`.)*"', line):
                assert "\\n" not in quoted and "\\r" not in quoted and "`r" not in quoted, line
        for i, line in enumerate(lines):
            if "-NoNewline" in line:
                closing = next(l for l in lines[i + 1:] if "Write-Host" in l)
                assert "-NoNewline" in closing or closing.strip().startswith("Write-Host"), line
        assert not any("-NoNewline" in l and "Write-Host" in lines[i + 1] and "-NoNewline" not in lines[i + 1]
                       and not lines[i + 1].strip().startswith("Write-Host") for i, l in enumerate(lines[:-1]))
    assert all(ord(ch) < 128 for ch in update.PS_FOLLOW + update.PS_QUIET)            # PowerShell 5.1 reads ANSI


POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
BASH = shutil.which("bash")


@pytest.mark.skipif(not POWERSHELL, reason="needs Windows PowerShell")
def test_every_rendered_powershell_script_parses(tmp_path):
    """Parsed, never run: the parser reports syntax errors without executing a line."""
    names = []
    for follow in (False, True):
        for rollback in (False, True):
            f = tmp_path / f"u{int(follow)}{int(rollback)}.ps1"
            f.write_text(script("Windows", follow=follow, rollback=rollback), encoding="utf-8")
            names.append(str(f))
    check = tmp_path / "parse.ps1"
    check.write_text("$bad = 0\nforeach ($f in $args) {\n  $t = $null; $e = $null\n"
                     "  [void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$e)\n"
                     "  foreach ($x in $e) { Write-Output \"$f $($x.Extent.StartLineNumber): $($x.Message)\"; $bad++ }\n}\nexit $bad\n",
                     encoding="utf-8")
    r = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(check), *names],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not BASH, reason="needs bash")
@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
def test_every_rendered_bash_script_passes_bash_n(tmp_path, follow, rollback):
    f = tmp_path / "u.sh"
    f.write_text(script("Linux", follow=follow, rollback=rollback), encoding="utf-8", newline="\n")
    r = subprocess.run([BASH, "-n", str(f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


# The script's drawing helpers on their own (they only write to the window and to a log in tmp_path): no step of an
# update runs here.
@pytest.mark.skipif(not POWERSHELL, reason="needs Windows PowerShell")
def test_the_powershell_helpers_draw_what_the_python_renderer_draws(tmp_path):
    PANEL = update._panel_code("rolled_back", "Windows", old="workcard 0.1.0 (0123456)", log=Path("C:/x/update.log"), follow=True)
    log = tmp_path / "update.log"
    f = tmp_path / "draw.ps1"
    f.write_text(f"$log = {update._ps_quote(log)}\n" + update._fill(update.PS_FOLLOW) + "$W = 79\n"
                 "'uv : Resolved 30 packages', 'At C:\\x\\update.ps1:50 char:1', '+ & uv tool install', '    + CategoryInfo : x', "
                 "'error: failed to remove directory', '' | Out-File -Append -Encoding utf8 $log\n"
                 "$from = 0\nGrab\nStep 5 'fail' ('install exited 2 ' + ('word ' * 30))\nTail\n"
                 "$why = 'the new install did not pass its check (exit 1)'\n" + PANEL.replace("\n  Done", "") + "\n", encoding="utf-8")
    r = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                       capture_output=True, text=True, timeout=120)
    out = r.stdout.splitlines()
    assert r.returncode == 0 and not r.stderr.strip(), r.stderr
    assert all(len(l) <= 79 for l in out)
    assert out[0].startswith("  [5/8] FAIL  install exited 2 word") and out[1].startswith(" " * 14 + "word")
    assert "  The last lines of the output (all of it is in update.log):" in out
    assert "    | uv : Resolved 30 packages" in out and "    | error: failed to remove directory" in out
    assert not any("CategoryInfo" in l or "char:1" in l for l in out)             # the error-record frame is left out
    box = out[next(i for i, l in enumerate(out) if l.startswith("+--")):]
    assert "\n".join(box) == update.result_panel("rolled_back", w=79, old="workcard 0.1.0 (0123456)", log=Path("C:/x/update.log"),
                                                 why="the new install did not pass its check (exit 1)")
    assert "[5/8] fail install exited 2" in log.read_text(encoding="utf-8-sig")      # the step is in the log too


@pytest.mark.skipif(not BASH, reason="needs bash")
def test_the_bash_helpers_draw_steps_the_tail_and_a_closed_box(tmp_path):
    log = tmp_path / "update.log"
    log.write_text("before\n", encoding="utf-8")
    f = tmp_path / "draw.sh"
    panel = update._panel_code("failed", "Linux", old="", log=Path("/home/x/.foreman/update.log"), follow=True)
    f.write_text("log=$1\nc=; g=; r=; y=; d=; z=\n" + update._fill(update.SH_FOLLOW) + "W=79\nfrom=$(lines)\n"
                 "echo 'error: failed to remove directory' >> \"$log\"\ngrab\n"
                 "step 5 fail \"install exited 2 $(printf 'word %.0s' $(seq 30))\"\nshow_tail\n"
                 "draw() {\n" + panel + "\n}\ndraw 'install exited 2'\n", encoding="utf-8", newline="\n")
    r = subprocess.run([BASH, str(f), log.as_posix()], capture_output=True, text=True, timeout=60)
    out = r.stdout.splitlines()
    assert r.returncode == 0 and not r.stderr.strip(), r.stderr
    assert all(len(l) <= 79 for l in out)
    assert out[0].startswith("  [5/8] FAIL  install exited 2 word") and out[1].startswith(" " * 14 + "word")
    assert "    | error: failed to remove directory" in out and not any("before" in l for l in out)
    box = out[next(i for i, l in enumerate(out) if l.startswith("+--")):]
    assert {len(l) for l in box} == {79} and box[0].startswith("+-- UPDATE FAILED -") and box[-1] == "+" + "-" * 77 + "+"
    assert any(l.startswith("| What failed  install exited 2") for l in box)
    assert "[5/8] fail install exited 2" in log.read_text(encoding="utf-8")

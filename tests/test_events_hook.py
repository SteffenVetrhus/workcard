"""`work events --exec`: the event's values reach the hook quoted for the shell that runs it.

2026-12-13 (security review): the values were quoted with shlex.quote on every system. cmd.exe does not treat single
quotes as quotes, so on Windows a card titled `Fix x & calc` ran `calc` on whichever machine followed the events.
"""
import os
import shlex
import sys

import pytest

from workcard.events import hook_command, run_hook

NASTY = 'Fix x & calc | more > out < in ^ %PATH% !x! "q" `id` $(id); rm -rf ~\nsecond line'
EV = {"key": "acme/app#1", "state": "verified", "sha": "abc123", "title": NASTY, "from": "claimed", "at": "2026-12-13T10:00:00"}


def test_on_windows_a_value_keeps_nothing_cmd_acts_on():
    line, env = hook_command("notify {key} {title}", EV, windows=True)
    assert line.startswith('notify "acme/app#1" "Fix x   calc')
    title = line[len('notify "acme/app#1" '):]
    assert title.startswith('"') and title.endswith('"') and not set(title[1:-1]) & set('&|<>^%!"`\r\n')
    assert env["WORKCARD_EVENT_TITLE"] == NASTY and env["WORKCARD_EVENT_KEY"] == "acme/app#1"    # the exact text, for a hook


def test_on_posix_a_value_is_one_shell_word():
    line, _ = hook_command("notify {key} {title}", EV, windows=False)
    assert shlex.split(line) == ["notify", "acme/app#1", NASTY]


def test_other_braces_are_left_alone_and_doubled_ones_still_mean_one():
    assert hook_command("awk '{print $1}' {key}", EV, windows=False)[0] == "awk '{print $1}' 'acme/app#1'"
    assert hook_command("echo {{literal}} {state}", EV, windows=False)[0] == "echo {literal} verified"
    assert hook_command("echo {missing} {from} {at}", EV, windows=False)[0] == "echo {missing} claimed 2026-12-13T10:00:00"


@pytest.mark.skipif(os.name == "nt", reason="a POSIX shell")
def test_the_hook_runs_with_the_value_as_data_and_sees_the_variables(tmp_path):
    out = tmp_path / "out.txt"
    script = tmp_path / "hook.py"
    script.write_text("import os, sys\nopen(sys.argv[1], 'w').write(sys.argv[2] + '|' + os.environ['WORKCARD_EVENT_STATE'])\n")
    assert run_hook(f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {shlex.quote(str(out))} {{title}}", EV) == 0
    assert out.read_text() == NASTY + "|verified"
    assert not (tmp_path / "in").exists()

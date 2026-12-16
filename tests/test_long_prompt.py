"""2026-11-26: a look review's brief passed the Windows command-line limit on a machine whose adapter put the prompt in
an argument; every attempt died with WinError 206 and the card waited for a person. A long prompt goes by file."""
from pathlib import Path
from types import SimpleNamespace

from workcard.adapters.base import LONG_PROMPT_CHARS, PROMPT_FILE, GenericAdapter


def _ctx(tmp_path, prompt):
    return SimpleNamespace(run_dir=tmp_path, prompt=prompt)


def test_a_short_prompt_still_goes_on_the_command_line(tmp_path):
    a = GenericAdapter({"command": "agy", "prompt": "arg", "args": ["-p", "{prompt}", "--json"]})
    assert a.build_command(_ctx(tmp_path, "do the thing")) == ["agy", "-p", "do the thing", "--json"]
    assert not (Path(tmp_path) / PROMPT_FILE).exists()


def test_a_long_prompt_in_a_placeholder_goes_by_file(tmp_path):
    long = "x" * (LONG_PROMPT_CHARS + 1)
    a = GenericAdapter({"command": "agy", "prompt": "arg", "args": ["-p", "{prompt}", "--json"]})
    cmd = a.build_command(_ctx(tmp_path, long))
    path = Path(tmp_path) / PROMPT_FILE
    assert path.read_text(encoding="utf-8") == long
    assert long not in cmd and str(path) in cmd[2] and cmd[2].startswith("Your task is in the file")
    assert sum(len(c) for c in cmd) < 2000 and cmd[0] == "agy" and cmd[-1] == "--json"


def test_a_long_prompt_appended_as_the_last_argument_goes_by_file(tmp_path):
    long = "y" * (LONG_PROMPT_CHARS + 500)
    a = GenericAdapter({"command": "agy", "prompt": "arg", "args": ["--yolo"]})
    cmd = a.build_command(_ctx(tmp_path, long))
    assert long not in cmd and cmd[-1].startswith("Your task is in the file") and len(cmd) == 3
    assert (Path(tmp_path) / PROMPT_FILE).read_text(encoding="utf-8") == long


def test_a_placeholder_under_any_mode_is_covered_and_stdin_is_untouched(tmp_path):
    long = "z" * (LONG_PROMPT_CHARS + 1)
    stdin = GenericAdapter({"command": "agy", "args": ["-p", "{prompt}"]})          # default mode, but args quote the text
    assert long not in stdin.build_command(_ctx(tmp_path, long))
    plain = GenericAdapter({"command": "agy", "args": ["--json"]})                 # prompt on stdin: no file, no change
    other = tmp_path / "other"
    assert plain.build_command(_ctx(other, long)) == ["agy", "--json"] and not (other / PROMPT_FILE).exists()

"""`work status` crashed with UnicodeEncodeError when its output was piped on Windows (found 2026-11-24)."""
import io
import sys

from workcard import cli


def test_a_cp1252_pipe_gets_a_replacement_not_a_traceback(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    cli._tolerant_streams()
    print("claude: ≈$793.42 sub")
    sys.stdout.flush()
    assert raw.getvalue().strip() == b"claude: ?$793.42 sub"

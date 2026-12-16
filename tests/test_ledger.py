import json

from workcard.adapters.base import RunContext
from workcard.adapters.codex import CodexAdapter
from workcard.ledger import Ledger, claude_transcript_tokens

CARD = {"budget": {"tool_calls": 10, "tokens": 1000, "minutes": 60, "files": 5},
        "scope": {"paths": ["src/**"], "forbid": ["src/secrets/**"]}}


def test_thresholds_fire_once(tmp_path):
    led = Ledger.create(tmp_path, CARD, {"key": "a/b#1"})
    fired = [m for _ in range(12) for m in led.record("tool", tool="Bash")]
    assert [m.split("%")[0].rsplit(" ", 1)[-1] for m in fired] == ["50", "80", "100"]
    assert led.summary()["used"]["tool_calls"] == 12


def test_scope_warnings(tmp_path):
    led = Ledger.create(tmp_path, CARD, {"key": "a/b#1"})
    assert led.record("tool", files=["src/ok.py"]) == []
    out = led.record("tool", files=["docs/x.md"])
    assert "outside the task scope" in out[0]
    assert "FORBIDDEN" in led.record("tool", files=["src/secrets/k.py"])[0]
    assert led.record("tool", files=["docs/x.md"]) == []          # warned once per file


def test_claude_transcript_dedupes_streamed_ids(tmp_path):
    t = tmp_path / "t.jsonl"
    u = {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 10}
    lines = [{"message": {"id": "m1", "usage": u}}, {"message": {"id": "m1", "usage": u}},
             {"message": {"id": "m2", "usage": u}}]
    t.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    st = {}
    assert claude_transcript_tokens(t, st) == 320
    with open(t, "a") as f:
        f.write(json.dumps({"message": {"id": "m3", "usage": u}}) + "\n")
    assert claude_transcript_tokens(t, st) == 480


def test_codex_stream_parsing(tmp_path):
    led = Ledger.create(tmp_path / ".foreman", CARD, {"key": "a/b#1"})
    ctx = RunContext("a/b#1", tmp_path, led.dir, "", led, tmp_path / "log")
    a = CodexAdapter()
    for ev in [{"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
               {"type": "item.completed", "item": {"type": "file_change",
                                                    "changes": [{"path": str(tmp_path / "docs" / "x.md")}]}},
               {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
               {"type": "turn.completed", "usage": {"input_tokens": 900, "cached_input_tokens": 400,
                                                    "output_tokens": 100}}]:
        a.on_line(json.dumps(ev), ctx)
    used = led.summary()["used"]
    assert used["tool_calls"] == 2 and used["tokens"] == 600 and used["files"] == 1
    warns = [json.loads(l)["msg"] for l in (led.dir / "ledger.jsonl").read_text().splitlines()
             if json.loads(l)["kind"] == "warn"]
    assert any("docs/x.md" in w for w in warns) and any("50%" in w for w in warns)

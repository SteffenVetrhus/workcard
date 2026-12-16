"""2026-11-28: tools/status_snapshot.py turns a control repository checkout into one small snapshot document.

The owner wanted a status page he can open from anywhere that shows hourly snapshots, not a live view. A cloud routine
has a checkout of the control repository but no `work`, so the snapshot is built by a standalone script from the files
alone: workers/ (heartbeats), tasks/ (card records) and events/ (state changes).
"""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("status_snapshot", Path(__file__).parent.parent / "tools" / "status_snapshot.py")
snap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snap)

AT = datetime(2026, 11, 28, 10, 5, tzinfo=timezone.utc)
K = "acme/app#"


def ago(minutes):
    return (AT - timedelta(minutes=minutes)).isoformat()


def control(tmp_path):
    for d in ("workers", "tasks/acme__app", "events"):
        (tmp_path / d).mkdir(parents=True)
    put = lambda rel, data: (tmp_path / rel).write_text(json.dumps(data), encoding="utf-8")
    put("workers/WIN1.json", {"host": "WIN1", "heartbeat": ago(2), "version": "0.1.9", "commit": "abcdef0123", "running": [K + "7"],
                               "slot_users": [{"key": K + "7", "kind": "build", "vendor": "codex"}, {"key": K + "8", "kind": "lead review", "vendor": "claude"}],
                               "slots": {"agent": 2}, "idle": "2 ready task(s) not started.", "load": {"cpu_percent": 12.5},
                               "why": {K + "20": "Waiting for #7 to be accepted or merged.", K + "21": "Pinned to LAP1 (requires.host); this is WIN1."},
                               "updating": {"phase": "draining", "to": "1234567890", "since": "2026-11-28T09:13:28+00:00"}})
    put("workers/LAP1.json", {"host": "LAP1", "heartbeat": ago(600), "version": "0.1.8", "running": [], "why": {K + "20": "x", K + "21": "y", K + "22": "z"}})
    put("workers/broken.json", ["not a worker"])
    rec = lambda n, state, **kw: put(f"tasks/acme__app/{n}.json", {"key": K + str(n), "state": state, "title": f"Card {n}", "generation": 1,
                                                                   "team": "quests", "history": [{"at": ago(90), "state": state}], **kw})
    rec(7, "claimed", worker="WIN1")
    rec(8, "verified", verified={"sha": "s1"}, risk={"tier": "high"},
        reviews=[{"sha": "s1", "role": "lead", "verdict": "defect", "correction": K + "9"}, {"sha": "old", "role": "look", "verdict": "pass"}],
        review_dispatch={"independent": {"sha": "s1", "attempts": 2}})
    rec(9, "blocked", blocked_reason="checks failed", triage=[{"action": "escalate", "generation": 1, "note": "LEAD asks"}],
        director=[{"action": "owner", "generation": 1, "note": "DIRECTOR hands it over"}])
    rec(10, "blocked", blocked_reason="older run", triage=[{"action": "escalate", "generation": 0, "note": "stale"}],
        history=[{"at": ago(900), "state": "blocked"}, {"at": ago(300), "state": "blocked"}])
    rec(11, "merged")
    lines = [{"at": ago(30), "key": K + "11", "state": "merged", "title": "Card 11"}, {"at": ago(70), "key": K + "12", "state": "merged", "title": "Card 12"},
             {"at": ago(20), "key": K + "9", "state": "blocked", "title": "Card 9"}, {"at": ago(3000), "key": K + "1", "state": "merged", "title": "long ago"},
             {"at": ago(10), "key": K + "7", "title": "no state: not a change"}]
    (tmp_path / "events" / "2026-11-28.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n", encoding="utf-8")
    return tmp_path


def test_the_snapshot_counts_the_open_cards_and_the_machines(tmp_path):
    s = snap.snapshot(control(tmp_path), AT, {"win1": "MSI"})
    assert s["hour"] == "2026-11-28T10" and s["at"].startswith("2026-11-28T10:05")
    assert s["counts"] == {"building": 1, "in_review": 1, "blocked": 2, "merge_queue": 0, "ready_not_started": 2, "merged_24h": 2,
                           "machines_up": 1, "machines": 2, "idle_machines": 0}            # the silent laptop's 3 ready do not count
    json.dumps(s)                                                                          # it is plain JSON


def test_a_machine_row_says_what_it_runs_and_why_it_starts_nothing_else(tmp_path):
    lap, win = snap.snapshot(control(tmp_path), AT, {"win1": "MSI"})["machines"]
    assert (win["name"], win["up"], win["heartbeat_min"], win["commit"]) == ("MSI", True, 2, "abcdef0")
    assert win["running"] == [{"n": 7, "title": "Card 7", "kind": "build", "agent": "codex"},
                              {"n": 8, "title": "Card 8", "kind": "lead review", "agent": "claude"}]
    assert win["reasons"] == [{"kind": "wait on other cards", "count": 1}, {"kind": "pinned to another machine", "count": 1}]
    assert win["updating"] == "draining for the update to 1234567 since 09:13 UTC" and win["cpu"] == 12.5
    assert (lap["name"], lap["up"], lap["heartbeat_min"]) == ("LAP1", False, 600)


def test_blocked_and_review_rows_say_whose_move_it_is(tmp_path):
    s = snap.snapshot(control(tmp_path), AT)
    old, new = s["blocked"]                                                    # longest blocked first
    assert (old["n"], old["min"], old["lead"], old["director"]) == (10, 900, "", "")       # an escalation of an earlier run is over
    assert (new["n"], new["why"], new["lead"], new["director"], new["note"]) == (9, "checks failed", "escalate", "owner", "DIRECTOR hands it over")
    (r,) = s["in_review"]
    assert r["reviews"] == "lead: defect → #9; independent: attempt 2" and r["risk"] == "high"


def test_recent_changes_and_the_hourly_merges_cover_24_hours(tmp_path):
    s = snap.snapshot(control(tmp_path), AT)
    assert [(e["n"], e["state"]) for e in s["recent"]] == [(9, "blocked"), (11, "merged"), (12, "merged")]
    assert len(s["per_hour"]) == 24 and s["per_hour"][-1] == {"h": "2026-11-28T10", "merged": 0, "verified": 0, "blocked": 0}
    assert [h["merged"] for h in s["per_hour"][-3:]] == [1, 1, 0] and s["per_hour"][-2]["blocked"] == 1


def test_the_command_writes_the_file_and_refuses_a_folder_that_is_no_control_repository(tmp_path, capsys):
    out = tmp_path / "out.json"
    assert snap.main([str(control(tmp_path / "c")), "--out", str(out), "--names", "WIN1=MSI, LAP1=Ryzen"]) == 0
    assert [m["name"] for m in json.loads(out.read_text(encoding="utf-8"))["machines"]] == ["Ryzen", "MSI"]
    assert snap.main([str(tmp_path / "nothing")]) == 2 and "is not a Workcard control repository" in capsys.readouterr().err

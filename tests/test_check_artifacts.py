"""What an agent card's checks leave in the run's artifacts folder is published with the result (issue 2).

Until now only a job card's files were published. A check that records a walkthrough video writes it into
`$WORKCARD_RUN_DIR/artifacts/`; the worker empties that folder before it verifies, so nothing the agent's own session
or the pre-flight left there stands in for the tested commit, and publishes what is in it afterwards."""
import calendar
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from workcard import approval, artifacts, verify
from workcard.config import Config
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.util import read_json
from workcard.worker import Worker

PY = sys.executable.replace("\\", "/")


def cfg_with(tmp_path, **settings) -> Config:
    return Config(home=tmp_path / "home", host="lap1", artifacts={"store": "none", **settings})


def tree(folder: Path, files: dict) -> Path:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return folder


# -- the folder ------------------------------------------------------------------------------------------------------
def test_fresh_empties_the_folder_and_keeps_the_quality_gate_numbers(tmp_path):
    folder = tree(tmp_path / "artifacts", {"stale.webm": "old", "steps/1.png": "old", "metrics.perf.json": "{}",
                                           "steps/metrics.json": "{}"})
    artifacts.fresh(folder)
    assert sorted(p.name for p in folder.iterdir()) == ["metrics.perf.json"]         # read by metrics.py, as before
    artifacts.fresh(tmp_path / "new" / "artifacts")                                  # made for the checks to write into
    assert (tmp_path / "new" / "artifacts").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege on Windows")
def test_a_link_in_the_folders_place_is_removed_and_never_followed(tmp_path):
    elsewhere = tree(tmp_path / "elsewhere", {"secret.txt": "keep me"})
    (tmp_path / "run").mkdir()
    folder = tmp_path / "run" / "artifacts"
    folder.symlink_to(elsewhere, target_is_directory=True)
    assert artifacts.collect(folder) == []                                           # nothing is read through it
    artifacts.fresh(folder)
    assert folder.is_dir() and not folder.is_symlink() and (elsewhere / "secret.txt").read_text() == "keep me"
    (folder / "leak.txt").symlink_to(elsewhere / "secret.txt")
    (folder / "sub").symlink_to(elsewhere, target_is_directory=True)
    tree(folder, {"walkthrough.webm": "v"})
    assert [name for _, name in artifacts.collect(folder)] == ["walkthrough.webm"]


def test_collect_names_a_file_by_its_path_below_the_folder(tmp_path):
    folder = tree(tmp_path / "artifacts", {"walkthrough.webm": "v", "step2/shot.png": "b", "step1/shot.png": "a",
                                           "metrics.perf.json": "{}", "step1/metrics.json": "{}"})
    found = artifacts.collect(folder)
    assert [name for _, name in found] == ["step1/metrics.json", "step1/shot.png", "step2/shot.png", "walkthrough.webm"]
    assert all(path == folder / name for path, name in found)
    assert artifacts.collect(tmp_path / "missing") == []


def test_the_size_caps_leave_files_out_and_say_why(tmp_path):
    folder = tmp_path / "artifacts"
    folder.mkdir()
    for name, size in (("a.webm", 400_000), ("big.webm", 3_000_000), ("c.png", 400_000), ("d.png", 400_000)):
        (folder / name).write_bytes(b"x" * size)
    found = artifacts.collect(folder)
    assert artifacts.select(cfg_with(tmp_path), found) == (found, [])                # not set: no limit
    kept, skipped = artifacts.select(cfg_with(tmp_path, max_mb=1, max_run_mb=1), found)
    assert [n for _, n in kept] == ["a.webm", "c.png"]
    assert skipped == [{"name": "big.webm", "mb": 3.0, "why": "over [artifacts] max_mb = 1"},
                       {"name": "d.png", "mb": 0.4, "why": "the run is over [artifacts] max_run_mb = 1"}]


# -- the stores ------------------------------------------------------------------------------------------------------
def test_the_shared_folder_keeps_a_files_subfolder(tmp_path):
    folder = tree(tmp_path / "artifacts", {"walkthrough.webm": "v", "step1/shot.png": "a", "step2/shot.png": "b"})
    found = artifacts.collect(folder)
    cfg = cfg_with(tmp_path, store="lan", path=str(tmp_path / "nas"))
    refs = artifacts.put(cfg, "acme/app#7", "20261220T101500-lap1-ab12", [p for p, _ in found], names=[n for _, n in found])
    dest = tmp_path / "nas" / "acme__app-7-20261220T101500-lap1-ab12"
    assert refs == [str(dest / "step1" / "shot.png"), str(dest / "step2" / "shot.png"), str(dest / "walkthrough.webm")]
    assert (dest / "step1" / "shot.png").read_text() == "a" and (dest / "step2" / "shot.png").read_text() == "b"
    # a job's files go by their own names, as before
    assert artifacts.put(cfg, "acme/app#8", "r", [folder / "walkthrough.webm"]) == [str(tmp_path / "nas" / "acme__app-8-r" / "walkthrough.webm")]
    assert artifacts.put(cfg_with(tmp_path), "acme/app#7", "r", [folder / "walkthrough.webm"]) == [str(folder / "walkthrough.webm")]


def test_a_release_asset_is_named_with_the_subfolder_and_the_copy_is_removed(tmp_path, monkeypatch):
    folder = tree(tmp_path / "artifacts", {"step1/shot.png": "a"})
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "release", "upload"]:
            assert Path(cmd[4]).read_text() == "a"                   # the asset exists while it is uploaded
        return Done()
    monkeypatch.setattr(artifacts, "run", fake_run)
    cfg = cfg_with(tmp_path, store="gh-release", repo="acme/control")
    refs = artifacts.put(cfg, "acme/app#7", "r1", [folder / "step1" / "shot.png"], names=["step1/shot.png"])
    assert refs == ["https://github.com/acme/control/releases/download/fm-artifacts/acme__app-7-r1-step1-shot.png"]
    assert [p.name for p in (folder / "step1").iterdir()] == ["shot.png"]      # nothing left next to the original
    assert calls[-1][:4] == ["gh", "release", "upload", "fm-artifacts"]


def test_the_evidence_record_names_and_hashes_each_artifact_and_lists_what_was_left_out(tmp_path):
    folder = tree(tmp_path / "artifacts", {"step1/shot.png": "a"})
    ev = verify.evidence("t" * 40, "b" * 40, [], {}, [folder / "step1" / "shot.png"], True, names=["step1/shot.png"],
                         skipped=[{"name": "big.webm", "mb": 3.0, "why": "over [artifacts] max_mb = 1"}])
    assert ev["artifacts"] == [{"name": "step1/shot.png", "sha256": verify.sha256(folder / "step1" / "shot.png")}]
    assert ev["artifacts_skipped"][0]["name"] == "big.webm"
    plain = verify.evidence("t" * 40, "b" * 40, [], {}, [folder / "step1" / "shot.png"], True)
    assert plain["artifacts"][0]["name"] == "shot.png" and "artifacts_skipped" not in plain


# -- retention -------------------------------------------------------------------------------------------------------
NOW = calendar.timegm(time.strptime("20261220T120000", "%Y%m%dT%H%M%S"))
STATES = {"acme/app#1": "merged", "acme/app#2": "verified", "acme/app#3": "cancelled", "acme/app#4": "merged"}
STORED = ("acme__app-1-20261101T090000-lap1-aaaa",        # merged, 49 days: goes
          "acme__app-2-20261101T090000-lap1-bbbb",        # still on its way: a reviewer may need it
          "acme__app-3-20261102T090000-lap1-cccc",        # cancelled, old: goes
          "acme__app-4-20261215T090000-lap1-dddd",        # merged five days ago: not yet
          "acme__app-9-20261101T090000-lap1-eeee",        # a card nobody knows: kept
          "holiday-photos")                               # not ours


def test_keep_days_removes_the_files_of_finished_cards_from_the_shared_folder(tmp_path):
    nas = tmp_path / "nas"
    for name in STORED:
        tree(nas / name, {"walkthrough.webm": "v"})
    cfg = cfg_with(tmp_path, store="lan", path=str(nas))
    assert artifacts.expire(cfg, STATES.get, now=NOW) == []                             # not set: kept for good
    cfg.artifacts["keep_days"] = 30
    would = artifacts.expire(cfg, STATES.get, now=NOW, dry_run=True)
    assert [Path(p).name for p in would] == [STORED[0], STORED[2]] and all((nas / n).exists() for n in STORED)
    gone = artifacts.expire(cfg, STATES.get, now=NOW)
    assert [Path(p).name for p in gone] == [STORED[0], STORED[2]]
    assert sorted(p.name for p in nas.iterdir()) == sorted(n for n in STORED if n not in (STORED[0], STORED[2]))


def test_keep_days_deletes_the_assets_of_finished_cards_from_the_release(tmp_path, monkeypatch):
    import json
    deleted = []

    class Out:
        def __init__(self, stdout="", returncode=0):
            self.stdout, self.returncode, self.stderr = stdout, returncode, ""

    def fake_run(cmd, **kw):
        if cmd[:3] == ["gh", "release", "view"]:
            return Out(json.dumps({"assets": [{"name": n + "-walkthrough.webm"} for n in STORED]}))
        assert cmd[:3] == ["gh", "release", "delete-asset"] and cmd[-1] == "--yes"
        deleted.append(cmd[4])
        return Out()
    monkeypatch.setattr(artifacts, "run", fake_run)
    cfg = cfg_with(tmp_path, store="gh-release", repo="acme/control", keep_days=30)
    gone = artifacts.expire(cfg, STATES.get, now=NOW)
    assert gone == deleted == [STORED[0] + "-walkthrough.webm", STORED[2] + "-walkthrough.webm"]


def test_retention_never_raises(tmp_path):
    cfg = cfg_with(tmp_path, store="lan", path=str(tmp_path / "missing"), keep_days=1)
    assert artifacts.expire(cfg, STATES.get, now=NOW) == []
    nas = tree(tmp_path / "nas" / STORED[0], {"a": "b"}).parent

    def broken(key):
        raise RuntimeError("the control repo is away")
    assert artifacts.expire(cfg_with(tmp_path, store="lan", path=str(nas), keep_days=1), broken, now=NOW) == []
    assert (nas / STORED[0]).exists()


# -- end to end (real git) -------------------------------------------------------------------------------------------
# the agent: writes the card's file, and leaves a recording of its own in the artifacts folder before it finishes
AGENT = """import json, os, subprocess, sys
from pathlib import Path
sys.stdin.read()
run_dir = Path(os.environ["WORKCARD_RUN_DIR"])
Path("src").mkdir(exist_ok=True)
Path("src/screen.txt").write_text("the new screen\\n")
(run_dir / "artifacts").mkdir(exist_ok=True)
(run_dir / "artifacts" / "from-the-agent.webm").write_text("recorded before the commit existed")
subprocess.run([sys.executable, "-m", "workcard", "done", "--summary", "built the screen"], check=True)
"""
# the check: records the walkthrough of the commit it runs on; `fail` as its argument makes it fail afterwards
RECORDER = """import os, sys
from pathlib import Path
out = Path(os.environ["WORKCARD_RUN_DIR"]) / "artifacts"
(out / "steps").mkdir(parents=True, exist_ok=True)
sha = os.environ.get("WORKCARD_TESTED_SHA", "none")
(out / "walkthrough.webm").write_text("walkthrough of " + sha)
(out / "steps" / "1.png").write_text("step 1")
(out / "huge.bin").write_bytes(b"x" * 300000)
sys.exit(1 if sys.argv[1:] == ["fail"] else 0)
"""


def run_card(env, check_arg="", preflight=True, **settings):
    for name, text in (("agent.py", AGENT), ("recorder.py", RECORDER)):
        (env.tmp / name).write_text(text)
    cfg = env["make_cfg"]("lap1", adapters={"fake": {"kind": "generic", "command": sys.executable,
                                                     "args": [str(env.tmp / "agent.py")]}})
    cfg.artifacts = {"store": "lan", "path": str(env.tmp / "nas"), "max_mb": 0.1, **settings}
    cfg.defaults = {**cfg.defaults, "preflight": preflight}   # the pre-flight runs the recorder on the base as well
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    card = TaskCard(goal="build the screen", scope={"paths": ["src/**"]}, publish="push",
                    acceptance=[f'"{PY}" "{(env.tmp / "recorder.py").as_posix()}" {check_arg}'.strip()])
    w.queue.create("acme/app", "screen", render_body(card), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    return w, w.control.task("acme/app#1"), w.control.task_run("acme/app#1")[2]


@pytest.mark.slow
def test_a_checks_recording_is_published_with_the_verified_result(env):
    w, rec, result = run_card(env)
    assert rec["state"] == "verified", rec
    dest = env.tmp / "nas" / f"acme__app-1-{result['run_id']}"
    assert result["artifacts"] == [str(dest / "steps" / "1.png"), str(dest / "walkthrough.webm")]
    # of the tested commit: not the pre-flight's recording of the base, and not what the agent left there itself
    assert (dest / "walkthrough.webm").read_text() == "walkthrough of " + result["tested_sha"]
    assert sorted(p.name for p in dest.iterdir()) == ["steps", "walkthrough.webm"]
    assert result["artifacts_skipped"] == [{"name": "huge.bin", "mb": 0.3, "why": "over [artifacts] max_mb = 0.1"}]
    comment = next(c for c in w.queue.comments("acme/app", 1) if "**Artifacts:**" in c)
    assert f"- {dest / 'walkthrough.webm'}" in comment and "Not published" in comment and "`huge.bin` (0.3 MB)" in comment
    evidence = read_json(w.control.root / "runs" / "acme__app" / "1" / result["run_id"] / "evidence.json")
    assert [a["name"] for a in evidence["artifacts"]] == ["steps/1.png", "walkthrough.webm"]
    assert evidence["artifacts_skipped"][0]["name"] == "huge.bin" and evidence["valid"]


@pytest.mark.slow
def test_the_recording_of_a_failing_check_is_published_too(env):
    w, rec, result = run_card(env, "fail", preflight=False)       # a pre-flight would block it before the agent ran
    assert rec["state"] == "blocked", rec
    dest = env.tmp / "nas" / f"acme__app-1-{result['run_id']}"
    assert result["artifacts"] == [str(dest / "steps" / "1.png"), str(dest / "walkthrough.webm")]
    assert (dest / "walkthrough.webm").read_text() == "walkthrough of " + result["tested_sha"]


@pytest.mark.slow
def test_a_store_that_cannot_be_reached_does_not_cost_the_card_its_result(env):
    blocker = env.tmp / "nas"
    blocker.write_text("a file where the shared folder should be")
    w, rec, result = run_card(env)
    assert rec["state"] == "verified", rec
    assert result["artifacts"] == [] and {s["name"] for s in result["artifacts_skipped"]} == {"huge.bin", "steps/1.png", "walkthrough.webm"}
    assert any("could not be published" in s["why"] for s in result["artifacts_skipped"])

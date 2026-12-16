"""2026-11-27 (issue 108): Blender and Unity installed after `work setup` are found without anyone editing worker.toml.

`work setup` wrote the tools it found into `[tools]` of worker.toml, and after that a worker only checked the paths
already listed there. WIN-1 got Blender after its setup, reported no `blender` capability, and five Blender
art cards stood unclaimed over a weekend with nobody at the machine. And Northwind's `build.ps1 blender-run` assumed
one install folder unless `$env:BLENDER` said otherwise, so a Blender anywhere else failed every Blender check.

Now the tool table is worker.toml's `[tools]` plus what is installed now (detect.tools):
- the capability refresh every few minutes picks a new install up, with the usual "capabilities changed" log line;
- an entry in worker.toml wins; one whose path is gone gives way to a detected tool of the same name;
- checks and jobs get `BLENDER` set to the path, unless the environment already sets it;
- `work doctor` says per tool whether its path is from worker.toml or detected.
The rest of the suite runs with detection off (conftest), so it does not depend on the machine's own installs.
"""
import pytest

from workcard import detect, doctor, resources
from workcard.taskspec import TaskCard
from tests.test_safety import offline_worker


@pytest.fixture
def installs(tmp_path, monkeypatch):
    """A machine with Blender 5.2 and one Unity editor installed in the usual places, and detection on."""
    b = tmp_path / "pf" / "Blender Foundation" / "Blender 5.2"
    b.mkdir(parents=True)
    (b / "blender.exe").write_text("")
    u = tmp_path / "pf" / "Unity" / "Hub" / "Editor" / "6000.6.1f1" / "Editor"
    u.mkdir(parents=True)
    (u / "Unity.exe").write_text("")
    monkeypatch.delenv(detect.NO_DETECT_ENV, raising=False)
    monkeypatch.delenv("BLENDER", raising=False)
    monkeypatch.setattr(detect, "blender_roots", lambda: [b.parent])
    monkeypatch.setattr(detect, "blender_elsewhere", lambda: [])            # not this machine's own drives
    monkeypatch.setattr(detect, "unity_roots", lambda: [u.parent.parent])
    monkeypatch.setattr(detect.shutil, "which", lambda name: None)
    return {"blender": str(b / "blender.exe"), "unity": str(u / "Unity.exe")}


def test_a_worker_with_an_empty_tool_table_reports_what_is_installed(tmp_path, installs):
    w, _ = offline_worker(tmp_path / "w", tools={})
    caps = resources.detect_caps(w.cfg)
    assert {"blender", "blender-5.2", "unity", "unity-6000.6.1f1"} <= set(caps)
    assert resources.has_caps(caps, ["blender-5.2"]) and resources.has_caps(caps, ["unity-6000"])


def test_with_detection_off_only_worker_toml_counts(tmp_path, installs, monkeypatch):
    monkeypatch.setenv(detect.NO_DETECT_ENV, "1")
    w, _ = offline_worker(tmp_path / "w", tools={})
    assert not {"blender", "unity"} & set(resources.detect_caps(w.cfg))
    assert detect.tools(w.cfg) == {}


def test_a_tool_installed_while_the_worker_runs_shows_at_the_next_refresh_and_is_logged_once(tmp_path, installs, monkeypatch):
    w, _ = offline_worker(tmp_path / "w", tools={})
    lines = []
    w.log = lines.append
    monkeypatch.setattr(detect, "blender_roots", lambda: [])                # not installed yet
    w._refresh_caps(force=True)
    assert "blender" not in w.caps
    lines.clear()
    monkeypatch.setattr(detect, "blender_roots", lambda: [tmp_path / "pf" / "Blender Foundation"])
    w._refresh_caps(force=True)
    assert "blender" in w.caps and "blender-5.2" in w.caps
    changed = [x for x in lines if x.startswith("capabilities changed")]
    assert len(changed) == 1 and "+blender-5.2" in changed[0] and "+blender" in changed[0]
    w._refresh_caps(force=True)
    assert len([x for x in lines if x.startswith("capabilities changed")]) == 1          # no change, no second line


def test_worker_toml_wins_and_a_stale_entry_gives_way(tmp_path, installs):
    mine = tmp_path / "custom" / "blender.exe"
    mine.parent.mkdir()
    mine.write_text("")
    w, _ = offline_worker(tmp_path / "w", tools={"blender": str(mine), "unity": str(tmp_path / "gone" / "Unity.exe"),
                                                 "houdini": str(tmp_path / "gone" / "houdini.exe")})
    src = detect.tool_sources(w.cfg)
    assert src["blender"] == (str(mine), detect.FROM_FILE)                  # a live entry wins over the detected one
    assert src["blender-5.2"] == (installs["blender"], detect.FROM_DETECTION)
    assert src["unity"] == (installs["unity"], detect.FROM_DETECTION)       # its path is gone: the installed one is used
    assert src["houdini"][1] == detect.FROM_FILE                            # gone and nothing found: still listed
    caps = resources.detect_caps(w.cfg)
    assert "unity" in caps and "houdini" not in caps


def test_checks_and_jobs_get_the_blender_path(tmp_path, installs, monkeypatch):
    w, _ = offline_worker(tmp_path / "w", tools={})
    assert w.scrubbed_env()["BLENDER"] == installs["blender"]
    card = TaskCard(type="job", goal="bake the harbour props", requires={"caps": ["blender-5.2"]},
                    job={"runner": "blender", "args": {"file": "props.blend"}})
    assert w._tools_for(card)["blender"] == installs["blender"]
    monkeypatch.setenv("BLENDER", "D:/my/blender.exe")                      # the machine's own setting is left alone
    assert w.scrubbed_env()["BLENDER"] == "D:/my/blender.exe"


def test_no_blender_no_variable(tmp_path, installs, monkeypatch):
    monkeypatch.setattr(detect, "blender_roots", lambda: [])
    w, _ = offline_worker(tmp_path / "w", tools={"blender": str(tmp_path / "gone" / "blender.exe")})
    assert "BLENDER" not in w.scrubbed_env()


def test_the_path_from_worker_toml_is_handed_to_checks_too(tmp_path, installs, monkeypatch):
    mine = tmp_path / "custom" / "blender.exe"
    mine.parent.mkdir()
    mine.write_text("")
    monkeypatch.setenv(detect.NO_DETECT_ENV, "1")
    w, _ = offline_worker(tmp_path / "w", tools={"blender": str(mine)})
    assert w.scrubbed_env()["BLENDER"] == str(mine)


def test_fm_doctor_names_where_each_tool_path_is_from(tmp_path, installs):
    mine = tmp_path / "custom" / "blender.exe"
    mine.parent.mkdir()
    mine.write_text("")
    w, _ = offline_worker(tmp_path / "w", tools={"blender": str(mine), "houdini": str(tmp_path / "gone" / "h.exe")})
    rows = {c.name: (c.status, c.detail) for c in doctor.checks(w.cfg, network=False) if c.name.startswith("tool ")}
    assert rows["tool blender"] == (doctor.OK, f"{mine} (from worker.toml)")
    assert rows["tool blender-5.2"] == (doctor.OK, f"{installs['blender']} (from detected)")
    assert rows["tool unity"][0] == doctor.OK and rows["tool unity"][1].endswith("(from detected)")
    assert rows["tool houdini"][0] == doctor.FAIL and "(from worker.toml)" in rows["tool houdini"][1]

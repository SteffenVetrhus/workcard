"""2026-11-28 (finding #37): with several Unity editors installed, `work unity test --version` and a job's tool table
took the last matching name in text order, so `6000.0.9f1` won over `6000.0.23f1` (and `blender-4.9` over
`blender-4.10`). Both now ask detect.newest, which compares the numbers as numbers and Unity's suffix as alpha, beta,
final, patch."""
import argparse

import pytest

from workcard import cli, detect, resources
from workcard.taskspec import TaskCard
from tests.test_safety import offline_worker

EDITORS = {"unity-6000.0.9f1": "U9", "unity-6000.0.23f1": "U23"}
BLENDERS = {"blender-4.9": "B9", "blender-4.10": "B10"}


def test_the_newest_name_is_chosen_by_version_not_as_text():
    assert sorted(EDITORS)[-1] == "unity-6000.0.9f1" and sorted(BLENDERS)[-1] == "blender-4.9"     # the old choice
    assert detect.newest(EDITORS) == "unity-6000.0.23f1"
    assert detect.newest(BLENDERS) == "blender-4.10"
    assert detect.newest(["unity", "unity-2022.3.40f1"]) == "unity-2022.3.40f1"    # a plain name is older than any version
    assert detect.newest([]) is None
    stages = ["unity-6000.0.23p1", "unity-6000.0.23a2", "unity-6000.0.23f1", "unity-6000.0.23b3"]
    assert sorted(stages, key=lambda k: detect._version_key(k.partition("-")[2])) == [
        "unity-6000.0.23a2", "unity-6000.0.23b3", "unity-6000.0.23f1", "unity-6000.0.23p1"]
    assert detect.newest(["unity-6000.0.23b9", "unity-6000.0.23f1"]) == "unity-6000.0.23f1"   # a final over any beta
    assert detect.newest(["unity-6000.0.23f1", "unity-6000.1.0a2"]) == "unity-6000.1.0a2"     # the numbers come first


def test_a_job_gets_the_newest_editor_the_card_asks_for(tmp_path):
    w, _ = offline_worker(tmp_path, tools={**EDITORS, **BLENDERS, "unity-2022.3.40f1": "U22"})
    unity = TaskCard(type="job", goal="play test the marsh zone", requires={"caps": ["unity-6000.0"]},
                     job={"runner": "unity", "args": {}})
    assert w._tools_for(unity)["unity"] == "U23"
    blender = TaskCard(type="job", goal="bake the harbour props", requires={"caps": ["blender-4"]},
                       job={"runner": "blender", "args": {"file": "props.blend"}})
    assert w._tools_for(blender)["blender"] == "B10"
    plain = TaskCard(type="job", goal="bake the harbour props", requires={"caps": ["blender"]},
                     job={"runner": "blender", "args": {"file": "props.blend"}})
    assert w._tools_for(plain)["blender"] == "B10"


def test_fm_unity_test_runs_the_newest_editor_of_the_version_asked_for(tmp_path, monkeypatch):
    from workcard.runners import JobResult, UnityRunner
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "worker.toml").write_text(
        '[tools]\n"unity-6000.0.9f1" = "U9"\n"unity-6000.0.23f1" = "U23"\n"unity-2022.3.40f1" = "U22"\n')
    used = []

    def run(self, ctx):
        used.append(ctx.tools["unity"])
        return JobResult(True, "", [], {})
    monkeypatch.setattr(UnityRunner, "run", run)
    monkeypatch.setenv(resources.SLOT_HELD_ENV, "1")
    for version in ("unity-6000.0", "unity-6000", "unity-2022"):
        with pytest.raises(SystemExit):
            cli.cmd_unity_test(argparse.Namespace(project=str(tmp_path), out=str(tmp_path / "o"), version=version,
                                                  platform="EditMode", filter=None, category=None, timeout=60))
    assert used == ["U23", "U23", "U22"]


def test_detection_names_the_final_editor_over_a_beta_and_blender_4_10_over_4_9(tmp_path):
    hub = tmp_path / "Hub" / "Editor"
    for version in ("6000.0.9f1", "6000.0.23b3", "6000.0.23f1"):
        (hub / version / "Editor").mkdir(parents=True)
        (hub / version / "Editor" / "Unity").write_text("")
    found = detect.find_unity([hub])
    assert found["unity"] == found["unity-6000.0.23f1"]
    pf = tmp_path / "Blender Foundation"
    for version in ("4.9", "4.10"):
        (pf / f"Blender {version}").mkdir(parents=True)
        (pf / f"Blender {version}" / "blender").write_text("")
    found = detect.find_blender([pf])
    assert found["blender"] == found["blender-4.10"]

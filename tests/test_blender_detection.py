"""2026-11-28: a Blender outside the usual install folders is found (follow-up to issue 108).

Issue 108 made a worker look again for tools installed after `work setup`, but only in `Program Files\\Blender
Foundation` and on the PATH. WIN-1 has its Blender on the E: drive, so it still reported no `blender`
capability and its art cards stayed unclaimed with nobody at the machine. On Windows the search now also reads the
folder Blender's installer recorded and looks two folders deep on every fixed drive for a folder with "blender" in
its name, plus Steam's library folders.
"""
import pytest

from workcard import detect, resources
from tests.test_safety import offline_worker


def blender(folder, inner=None):
    """A Blender install in `folder`, with the version folder Blender ships beside the program when `inner` is given."""
    folder.mkdir(parents=True)
    (folder / "blender.exe").write_text("")
    if inner:
        (folder / inner).mkdir()
    return str(folder / "blender.exe")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A Windows machine with nothing in the usual folders: an empty C: and E: drive, and detection on."""
    c, e = tmp_path / "c", tmp_path / "e"
    for d in (c / "Program Files" / "Blender Foundation", c / "Windows" / "blender-9.9", e):
        d.mkdir(parents=True)
    (c / "Windows" / "blender-9.9" / "blender.exe").write_text("")          # system folders are not searched
    monkeypatch.delenv(detect.NO_DETECT_ENV, raising=False)
    monkeypatch.delenv("BLENDER", raising=False)
    monkeypatch.setattr(detect.platform, "system", lambda: "Windows")
    monkeypatch.setattr(detect, "blender_roots", lambda: [c / "Program Files" / "Blender Foundation"])
    monkeypatch.setattr(detect, "unity_roots", lambda: [])
    monkeypatch.setattr(detect, "fixed_drives", lambda: [c, e])
    monkeypatch.setattr(detect, "registry_blender_dirs", lambda: [])
    monkeypatch.setattr(detect.shutil, "which", lambda name: None)
    monkeypatch.setattr(detect, "ELSEWHERE_TTL", 0.0)                       # every look is a fresh one
    return c, e


def test_nothing_installed_nothing_found(machine):
    assert detect.find_blender() == {}


@pytest.mark.parametrize("where, inner", [
    (("Blender 5.2",), None),                                   # E:\Blender 5.2
    (("Blender",), "5.2"),                                      # E:\Blender, version from the folder beside the program
    (("Tools", "blender-5.2.0-windows-x64"), None),             # an unpacked download one level down
    (("Blender Foundation", "Blender 5.2"), None),              # the installer's layout moved to another drive
    (("Programs", "Blender Foundation", "Blender 5.2"), None),
    (("SteamLibrary", "steamapps", "common", "Blender"), "5.2"),
])
def test_a_blender_on_another_drive_is_found_with_its_version(machine, where, inner):
    c, e = machine
    exe = blender(e.joinpath(*where), inner)
    assert detect.find_blender() == {"blender-5.2": exe, "blender": exe}


def test_the_worker_on_that_machine_reports_the_capability_and_hands_the_path_to_checks(tmp_path, machine):
    c, e = machine
    exe = blender(e / "Blender" / "Blender 5.2")
    w, _ = offline_worker(tmp_path / "w", tools={})
    caps = resources.detect_caps(w.cfg)
    assert resources.has_caps(caps, ["blender-5.2"]) and "blender" in caps
    assert w.scrubbed_env()["BLENDER"] == exe


def test_the_folder_the_installer_recorded_is_used(machine, monkeypatch):
    c, e = machine
    exe = blender(e / "apps" / "3d" / "b" / "current", "5.2")               # too deep and unnamed for the drive search
    assert detect.find_blender() == {}
    monkeypatch.setattr(detect, "registry_blender_dirs", lambda: [e / "apps" / "3d" / "b" / "current"])
    assert detect.find_blender() == {"blender-5.2": exe, "blender": exe}


def test_the_usual_folder_wins_for_the_same_version_and_the_newest_is_blender(machine):
    c, e = machine
    usual = blender(c / "Program Files" / "Blender Foundation" / "Blender 5.2")
    blender(e / "Blender 5.2")
    newer = blender(e / "Blender 6.0")
    assert detect.find_blender() == {"blender-5.2": usual, "blender-6.0": newer, "blender": newer}


def test_a_blender_with_no_version_anywhere_still_gives_the_plain_capability(machine):
    c, e = machine
    exe = blender(e / "Blender")
    assert detect.find_blender() == {"blender": exe}


def test_a_folder_named_blender_without_the_program_is_not_a_blender(machine):
    c, e = machine
    (e / "Blender projects" / "harbour").mkdir(parents=True)
    assert detect.find_blender() == {}


def test_the_search_is_kept_for_two_minutes_and_explicit_roots_skip_it(machine, monkeypatch):
    c, e = machine
    monkeypatch.setattr(detect, "ELSEWHERE_TTL", 120.0)
    monkeypatch.setitem(detect._elsewhere, "at", 0.0)
    looks = []
    monkeypatch.setattr(detect, "fixed_drives", lambda: looks.append(1) or [c, e])
    blender(e / "Blender 5.2")
    assert "blender-5.2" in detect.find_blender() and "blender-5.2" in detect.find_blender()
    assert len(looks) == 1
    assert detect.find_blender(roots=[]) == {} and len(looks) == 1
    monkeypatch.setitem(detect._elsewhere, "at", 0.0)

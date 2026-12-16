"""Workcard #86 (2026-11-27): a card asking for `requires.agent: claude-cloud` with no caps never started: "claude-cloud's
sandbox lacks os-windows (it declares git, node, os-linux, python)". `Worker.implied_caps` added the capabilities of the
card's checks and of the team's generate steps (`powershell.exe ... build.ps1 content` implies os-windows), and
`_vendor_may_run` held the cloud sandbox to that whole list. The generate steps run on the worker after the session
returns, never in the sandbox, so the sandbox is now judged on `requires.caps` and the card's checks (which the agent
runs while it works); the machine that verifies still needs the full list, generate steps included."""
import sys

import pytest

from workcard.adapters.cloud import CloudAdapter
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

GENERATE = ["powershell.exe -NoProfile -ExecutionPolicy Bypass -File build.ps1 content"]
DOCS = TaskCard(goal="write the setup guide", acceptance=["git diff --check"], requires={"agent": "claude-cloud"},
                scope={"paths": ["docs/setup.md"]})


@pytest.fixture
def cloud(tmp_path):
    cfg = Config(home=tmp_path / "home", host="WIN", vendors=[], queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg("acme/app")], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
    cfg.defaults = {**cfg.defaults, "generate": list(GENERATE)}
    for d in ("claims", "locks", "tasks", "approved", "workers"):
        (cfg.control_dir / d).mkdir(parents=True, exist_ok=True)
    w = Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lambda m: None)
    a = CloudAdapter({"command": sys.executable, "family": "claude"})          # default caps: git, node, os-linux, python
    a.name = "claude-cloud"
    w.adapters = {"claude-cloud": a}
    w.caps = ["git", "os-windows", "python", "node"]                         # the verifying machine: Windows
    return w


def test_a_docs_card_runs_in_the_cloud_although_the_team_generate_step_is_powershell(cloud):
    assert "os-windows" in cloud.implied_caps(DOCS)                           # the full list keeps the generate step
    assert "os-windows" not in cloud.implied_caps(DOCS, generate=False)
    assert cloud.match(DOCS, {}) == ("claude-cloud", "cloud")


def test_a_card_that_itself_requires_windows_is_still_refused_for_the_linux_sandbox(cloud):
    card = TaskCard(goal="write the setup guide", acceptance=["git diff --check"],
                    requires={"agent": "claude-cloud", "caps": ["os-windows"]}, scope={"paths": ["docs/setup.md"]})
    assert cloud.match(card, {}) is None
    assert "claude-cloud's sandbox lacks os-windows" in cloud._match_reason


def test_a_check_the_agent_runs_in_the_sandbox_still_counts(cloud):
    card = TaskCard(goal="fix the engine test", acceptance=["dotnet test server"], requires={"agent": "claude-cloud"},
                    scope={"paths": ["server/x.cs"]})
    cloud.caps = [*cloud.caps, "dotnet"]
    assert cloud.match(card, {}) is None
    assert "claude-cloud's sandbox lacks dotnet" in cloud._match_reason


def test_the_verifying_machine_must_have_what_the_generate_steps_need(cloud):
    cloud.caps = ["git", "os-linux", "python"]                               # a Linux dispatcher cannot run PowerShell
    assert cloud.match(DOCS, {}) is None
    assert "claude-cloud's run is verified on WIN, which lacks os-windows" in cloud._match_reason

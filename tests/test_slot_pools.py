"""Workcard #102 (owner approved 2026-11-27): an API-billed vendor (`claude-api`: kind claude, its key from `env_from`)
took a slot from the same `agent` pool as the subscription vendors. On a machine with `agent = 2` an API card waited
behind codex and claude builds, and the owner's API credits went unused. `[adapters.<name>] slot = "api"` now runs the
vendor in its own pool, sized per machine by `[slots] api = N` in worker.toml. A pool with no size on a machine is 0
there: that machine runs none of that vendor's cards, says so as the card's reason, and `work doctor` warns. Scope
conflicts still span every pool: two runs in different pools must never edit overlapping files."""
import sys

import pytest

from workcard import config, doctor, studio, why
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue, Issue
from workcard.taskspec import TaskCard
from workcard.worker import Running, Worker
from tests.test_studio_assets import LocalControl

ADAPTERS = {"claude": {"kind": "claude", "command": sys.executable},
            "codex": {"kind": "codex", "command": sys.executable},
            "claude-api": {"kind": "claude", "command": sys.executable, "slot": "api"}}
API_CARD = TaskCard(goal="write the quest text", acceptance=["true"], requires={"agent": "claude-api"},
                    scope={"paths": ["docs/quests/a.md"]})
CODEX_CARD = TaskCard(goal="fix the parser", acceptance=["true"], requires={"agent": "codex"},
                      scope={"paths": ["src/parser.py"]})


@pytest.fixture
def make(tmp_path):
    def build(slots=None, adapters=ADAPTERS):
        cfg = Config(home=tmp_path / "home", host="WIN", vendors=list(adapters), queue_backend="file",
                     queue_path=str(tmp_path / "q"), adapters={k: dict(v) for k, v in adapters.items()},
                     repos=[RepoCfg("acme/app")], max_cpu_percent=101, min_free_ram_gb=0, min_free_disk_gb=0)
        cfg.slots = {"agent": 2, "job": 2, "cloud": 4, "unity": 1, **(slots or {})}
        for d in ("claims", "locks", "tasks", "approved", "workers"):
            (cfg.control_dir / d).mkdir(parents=True, exist_ok=True)
        return Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=lambda m: None)
    return build


def busy(w, key, vendor="codex", slot="agent", scope=("src/other.py",)):
    w.running[key] = Running(key, f"run-{key[-2:]}", vendor, slot, "acme/app", list(scope), True)


def test_an_api_card_is_claimed_while_both_agent_slots_are_busy(make):
    w = make({"api": 2})
    busy(w, "acme/app#1")
    busy(w, "acme/app#2", vendor="claude")
    assert not w._slot_free("agent")
    assert w.match(API_CARD, {}, {}) == ("claude-api", "api")
    busy(w, "acme/app#3", vendor="claude-api", slot="api")
    busy(w, "acme/app#4", vendor="claude-api", slot="api")
    assert w.match(API_CARD, {}, {}) is None                          # its own pool is full now
    assert "All api slots on this machine are busy (claude-api)." in w._match_reason


def test_without_the_setting_the_api_vendor_shares_the_agent_pool_as_before(make):
    plain = {**ADAPTERS, "claude-api": {"kind": "claude", "command": sys.executable}}
    w = make({"api": 2}, adapters=plain)
    assert w.match(API_CARD, {}, {}) == ("claude-api", "agent")
    busy(w, "acme/app#1")
    busy(w, "acme/app#2")
    assert w.match(API_CARD, {}, {}) is None
    assert w._match_reason.startswith("All agent slots on this machine are busy.")


def test_a_codex_card_is_never_claimed_into_the_api_pool(make):
    w = make({"api": 2})
    busy(w, "acme/app#1")
    busy(w, "acme/app#2", vendor="claude")
    assert w._slot_free("api")
    assert w.match(CODEX_CARD, {}, {}) is None                        # api slots are free, but they are not codex's
    # the reason names the idle api vendor as kept off by the card's agent, and the full agent pool
    assert w._match_reason == ("claude-api idle on WIN: card needs agent codex (no [routing] substitute). "
                               "All agent slots on this machine are busy.")
    w.running.pop("acme/app#2")
    assert w.match(CODEX_CARD, {}, {}) == ("codex", "agent")


def test_a_pool_with_no_size_on_this_machine_runs_none_of_its_cards_and_says_why(make):
    w = make()                                                        # no [slots] api here
    assert w.match(API_CARD, {}, {}) is None
    assert "claude-api run(s) in the `api` slot pool, and this machine has no api slots" in w._match_reason
    assert "[slots] api = N in worker.toml" in w._match_reason
    (c,) = [c for c in doctor.pool_checks(w.cfg) if c.name == "vendor claude-api slot"]
    assert c.status == doctor.WARN and "[slots] api" in c.fix
    w.cfg.slots["api"] = 1
    (c,) = [c for c in doctor.pool_checks(w.cfg) if c.name == "vendor claude-api slot"]
    assert c.status == doctor.OK


def test_overlapping_scopes_conflict_across_the_agent_and_api_pools(make):
    w = make({"api": 2})
    issue = Issue("acme/app", 9, "t", "")
    busy(w, "acme/app#1", scope=("docs/quests/**",))                  # a codex build in the agent pool
    assert w._conflicts(issue, API_CARD)                              # the api card would edit the same files
    w.running.clear()
    busy(w, "acme/app#5", vendor="claude-api", slot="api", scope=("src/**",))
    assert w._conflicts(issue, CODEX_CARD)                            # and the other way round
    busy_other = TaskCard(goal="tidy the build tools", acceptance=["true"], requires={"agent": "codex"}, scope={"paths": ["tools/x.py"]})
    assert not w._conflicts(issue, busy_other)                        # disjoint scopes still run side by side


def test_the_heartbeat_dashboard_and_capacity_show_the_pool(make):
    w = make({"api": 2})
    busy(w, "acme/app#77", vendor="claude-api", slot="api")
    seen = {}
    w.control.heartbeat = lambda runs, info: seen.update(info) or set()
    w._last_hb_write -= 61
    w.heartbeat()
    assert seen["pools"] == {"agent": ["claude", "codex"], "api": ["claude-api"]}
    seen["heartbeat"] = "2026-11-27T10:00:00Z"
    assert why.slots_line(seen) == "0 / 2; api slots 1 / 2: #77 build (claude-api)"
    assert why.agent_capacity(seen) == 4                              # 2 agent + 2 api (cloud is not counted)
    assert why.agent_capacity({"slots": {"agent": 2, "api": 2}}) == 2   # a worker too old to publish pools
    from workcard.dashboard import _own_pools
    assert _own_pools(seen, seen["slot_users"]) == [{"name": "api", "total": 2, "vendors": ["claude-api"], "used": 1}]


def test_a_misspelt_or_reserved_pool_is_refused_and_falls_back_to_the_agent_pool():
    bad = {"adapters": {"claude-api": {"kind": "claude", "slot": "review"}, "x": {"slot": "API Pool"}}}
    found = studio.problems(bad)
    assert any("[adapters.claude-api] slot = 'review' is another kind of slot" in p for p in found)
    assert any("[adapters.x] slot = 'API Pool' must be a pool name" in p for p in found)
    assert studio.problems({"adapters": {"claude-api": {"slot": "api"}}}) == []
    assert config.adapter_pool({"slot": "review"}) == "agent"
    assert config.adapter_pool({"slot": "api"}, remote=True) == "api"
    assert config.adapter_pool({}, remote=True) == "cloud"

"""Billing to API credits: key injection/stripping, dollar tracking, monthly caps, vendor preference.
Only dummy values are used; assertions compare without printing env contents."""
import json
import sys

import pytest

from workcard.adapters import get_adapter
from workcard.adapters.base import RunContext
from workcard.config import Config, RepoCfg
from workcard.control import ControlRepo
from workcard.ledger import Ledger
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard
from workcard.util import write_json
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

DUMMY = "dummy-not-a-real-key-0000"
API = {"kind": "claude", "command": sys.executable, "env_from": {"ANTHROPIC_API_KEY": "FOREMAN_CLAUDE_API_KEY"}}
SUB = {"kind": "claude", "command": sys.executable}
CODEX = {"kind": "codex", "command": sys.executable}


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setenv("FOREMAN_CLAUDE_API_KEY", DUMMY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stray-global-value")


def test_api_adapter_gets_key_subscription_adapter_does_not(keyed):
    api, sub = get_adapter("claude-api", API), get_adapter("claude", SUB)
    sub.strip_names = {"FOREMAN_CLAUDE_API_KEY"}
    api_env, sub_env = api.child_env(), sub.child_env()
    assert (api_env.get("ANTHROPIC_API_KEY") == DUMMY) is True
    assert "FOREMAN_CLAUDE_API_KEY" not in api_env            # the source var itself is not passed on
    assert "ANTHROPIC_API_KEY" not in sub_env                 # a stray global key never bills credits
    assert "FOREMAN_CLAUDE_API_KEY" not in sub_env
    assert api.family == sub.family == "claude"


def test_missing_key_makes_vendor_unavailable(monkeypatch):
    monkeypatch.delenv("FOREMAN_CLAUDE_API_KEY", raising=False)
    api = get_adapter("claude-api", API)
    assert not api.available() and api.missing_env() == ["FOREMAN_CLAUDE_API_KEY"]


def test_key_is_redacted_from_run_logs(keyed, tmp_path):
    api = get_adapter("claude-api", API)
    led = Ledger.create(tmp_path / ".foreman", {"budget": {}}, {"key": "a/b#1"})
    ctx = RunContext("a/b#1", tmp_path, led.dir, "", led, tmp_path / "agent.log")

    class Proc:
        stdout = iter([f"oops {DUMMY} leaked\n",
                       json.dumps({"type": "result", "usage": {"input_tokens": 10, "output_tokens": 5},
                                   "total_cost_usd": 0.42}) + "\n"])

        def wait(self):
            return 0
    api.consume(Proc(), ctx)
    log = (tmp_path / "agent.log").read_text()
    assert DUMMY not in log and "oops *** leaked" in log
    assert led.summary()["used"]["usd"] == 0.42 and led.summary()["used"]["tokens"] == 15


def _worker(env, **kw):
    kw.setdefault("vendors", ["claude-api", "claude", "codex"])
    cfg = env["make_cfg"]("lap1", adapters={"claude-api": API, "claude": SUB, "codex": CODEX}, **kw)
    return Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)


CARD_ANY = TaskCard(goal="add a quest giver", acceptance=["true"])
CARD_CLAUDE = TaskCard(goal="add a quest giver", acceptance=["true"], requires={"agent": "claude"})
CARD_CODEX = TaskCard(goal="add a quest giver", acceptance=["true"], requires={"agent": "codex"})


def test_prefer_order(env, keyed):
    w = _worker(env, prefer=["claude-api", "claude", "codex"])
    assert w.match(CARD_ANY, {}, {}) == ("claude-api", "agent")
    assert w.match(CARD_CLAUDE, {}, {}) == ("claude-api", "agent")    # claude family includes claude-api
    assert w.match(CARD_CODEX, {}, {}) == ("codex", "agent")


@pytest.mark.slow
@pytest.mark.parametrize("fallback,expected", [(True, "claude"), (False, None)])
def test_monthly_cap_and_fallback(env, keyed, tmp_path, fallback, expected):
    w = _worker(env, prefer=["claude-api", "claude"], monthly_usd={"claude-api": 190},
                fallback_to_subscription=fallback)
    ctl = ControlRepo(w.cfg)
    ctl.claim("acme/app#90", "r1", "claude-api")
    ctl.release("acme/app#90", "r1", None, ("claude-api", 1000, 120.5))
    ctl.claim("acme/app#91", "r2", "claude-api")
    ctl.release("acme/app#91", "r2", None, ("claude-api", 1000, 70.0))
    ctl.refresh()
    month = ctl.spend_usd_month()
    assert month == {"claude-api": 190.5} and ctl.spend() == {"claude-api": 2000}
    got = w.match(CARD_ANY, ctl.spend(), month)
    assert (got[0] if got else None) == expected


@pytest.mark.slow
def test_monthly_cap_blocks_claiming_end_to_end(env, keyed):
    from workcard.taskspec import render_body
    w = _worker(env, vendors=["claude-api"], prefer=["claude-api"], monthly_usd={"claude-api": 5},
                fallback_to_subscription=False)
    from workcard import approval
    q = w.queue
    q.create("acme/app", "t", render_body(CARD_ANY), ["fm:ready"])
    ctl = ControlRepo(w.cfg)
    approval.record(ctl, [q.get("acme/app", 1)], "test")     # approved, so only the cap can stop it
    ctl.claim("acme/app#77", "r", "claude-api")
    ctl.release("acme/app#77", "r", None, ("claude-api", 10, 6.0))
    w.serve(once=True)
    assert q.get("acme/app", 1).state == "ready"
    assert not [c for c in q.comments("acme/app", 1) if "claimed" in c]


def test_match_explains_why_nothing_can_take_a_card(env, keyed):
    w = _worker(env, prefer=["claude-api", "claude", "codex"], monthly_usd={"claude-api": 10}, fallback_to_subscription=False)
    assert w.match(CARD_ANY, {}, {"claude-api": 10}) is None
    assert "claude-api reached its monthly dollar cap" in w._match_reason
    human = TaskCard(goal="paint the portrait", acceptance=["true"], requires={"agent": "human"})
    assert w.match(human, {}, {}) is None and "human" in w._match_reason
    gpu = TaskCard(goal="bake lightmaps", acceptance=["true"], requires={"caps": ["no-such-cap"]})
    assert w.match(gpu, {}, {}) is None and "lacks: no-such-cap" in w._match_reason


def test_idle_reason_names_unavailable_agents(env, monkeypatch):
    monkeypatch.delenv("FOREMAN_CLAUDE_API_KEY", raising=False)
    w = _worker(env, vendors=["claude-api"])
    assert "FOREMAN_CLAUDE_API_KEY" in w.unavailable["claude-api"]
    assert w._idle_reason(0, {}).startswith("No agent is usable on this machine")
    assert "1 ready task(s) not started" in w._idle_reason(0, {"a/b#1": "All agent slots on this machine are busy."})


# -- 2026-11-28: a generic stream-json vendor under a monthly_usd cap ------------------------------------------------
# Such a CLI records dollars when its `result` event carries them, and nothing promises that it does. Under a dollar cap
# it is used once a spend record shows that a run of it reported dollars; before that it is not used, and says why.
OTHERCLI = {"kind": "generic", "command": sys.executable, "output": "stream-json"}


def _generic(tmp_path, adapters=None, **kw):
    """A worker over a control folder on disk (real spend records, no git) with the vendor `othercli`; and its log."""
    adapters = adapters or {"othercli": OTHERCLI}
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=list(adapters), adapters=adapters, queue_backend="file",
                 queue_path=str(tmp_path / "q"), repos=[RepoCfg("acme/app")], max_cpu_percent=101, min_free_ram_gb=0, **kw)
    log = []
    return Worker(cfg, queue=FileQueue(cfg.queue_path), control=LocalControl(cfg), log=log.append), log


def _match(w):
    """What the worker's pass does: today's tokens and the month's dollars from the control repo, then match."""
    return w.match(CARD_ANY, w.control.spend(), w.control.spend_usd_month())


def test_a_generic_stream_json_vendor_is_not_used_under_a_dollar_cap_before_it_has_reported_dollars(tmp_path):
    w, log = _generic(tmp_path, monthly_usd={"othercli": 20})
    assert get_adapter("othercli", OTHERCLI).measures == ("tokens",)       # dollars are never promised
    assert _match(w) is None
    assert w._match_reason == (
        "othercli is not used: it has a [monthly_usd] cap in team.toml, and no run of othercli has reported a dollar "
        "figure yet, so Workcard cannot tell whether the cap would hold. Remove [monthly_usd] othercli (`work team edit`) "
        "until one card has run on othercli, then set it again; or cap [daily_tokens] othercli instead.")
    assert _match(w) is None and len([m for m in log if "no run of othercli has reported" in m]) == 1   # logged once
    w.control.add_spend(("othercli", 5000, 0.0))                           # a run that reported tokens and no dollars
    w.control.add_spend(("claude", 5000, 3.0))                             # another vendor's dollars are not evidence
    w2, _ = _generic(tmp_path, monthly_usd={"othercli": 20})
    assert w2.control.spend() == {"othercli": 5000, "claude": 5000} and _match(w2) is None
    assert "no run of othercli has reported a dollar figure" in w2._match_reason


def test_a_generic_stream_json_vendor_runs_under_a_dollar_cap_once_a_run_has_reported_dollars(tmp_path):
    w, log = _generic(tmp_path, monthly_usd={"othercli": 20})
    w.control.add_spend(("othercli", 5000, 1.25))
    assert w.control.spend_usd_month() == {"othercli": 1.25}
    assert _match(w) == ("othercli", "agent") and log == []
    w.control.add_spend(("othercli", 9000, 18.75))                         # at the cap: stopped like any measured vendor
    assert _match(w) is None and w._match_reason == "othercli reached its monthly dollar cap."


def test_dollars_reported_in_an_earlier_month_count_as_evidence(tmp_path):
    """The month's total starts at 0 on the first day: the vendor stays usable, held to the cap from its first run."""
    w, log = _generic(tmp_path, monthly_usd={"othercli": 20})
    write_json(w.cfg.control_dir / "spend" / "2026-01-15" / "lap2.json", {"othercli": {"tokens": 10, "usd": 0.4},
                                                                         "codex": 700})        # an early bare count
    assert w.control.spend_usd_month() == {} and w.control.spend_usd_reported("othercli")
    assert not w.control.spend_usd_reported("codex") and not w.control.spend_usd_reported("claude")
    assert _match(w) == ("othercli", "agent") and log == []


def test_the_spend_records_are_read_once_a_minute_and_a_yes_is_kept(tmp_path, monkeypatch):
    w, _ = _generic(tmp_path, monthly_usd={"othercli": 20})
    reads = []
    real = w.control.spend_usd_reported
    monkeypatch.setattr(w.control, "spend_usd_reported", lambda v: reads.append(v) or real(v))

    def later(seconds):                                                    # as if the last look was that long ago
        at, seen = w._usd_seen["othercli"]
        w._usd_seen["othercli"] = (at - seconds, seen)

    assert [w.match(CARD_ANY, {}, {}) for _ in range(5)] == [None] * 5 and reads == ["othercli"]
    write_json(w.cfg.control_dir / "spend" / "2026-01-15" / "lap2.json", {"othercli": {"tokens": 10, "usd": 0.4}})
    later(30)
    assert w.match(CARD_ANY, {}, {}) is None and reads == ["othercli"]          # within the minute: the old answer
    later(31)
    assert w.match(CARD_ANY, {}, {}) == ("othercli", "agent") and reads == ["othercli"] * 2
    later(600)
    assert w.match(CARD_ANY, {}, {}) == ("othercli", "agent") and reads == ["othercli"] * 2   # a yes is not looked up again


def test_what_a_generic_run_reports_reaches_the_spend_records(tmp_path):
    """The chain the evidence rests on: the `result` event's cost is in the run's ledger, and the run's spend carries it."""
    from types import SimpleNamespace
    w, _ = _generic(tmp_path, monthly_usd={"othercli": 20})
    a = w.adapters["othercli"]
    led = Ledger.create(tmp_path / "run", {}, {"key": "k"}, measures=set(a.measures))
    ctx = RunContext("k", tmp_path, tmp_path / "run", "", led, tmp_path / "run" / "agent.log")
    assert led.summary()["used"]["usd"] is None                            # unknown until reported, never 0
    a.on_line(json.dumps({"type": "result", "result": "done", "total_cost_usd": 0.42,
                          "usage": {"input_tokens": 300, "output_tokens": 50}}), ctx)
    spend = w._spend(SimpleNamespace(vendor="othercli"), led)
    assert spend == ("othercli", 350, 0.42)
    w.control.add_spend(spend)
    assert w.control.spend_usd_reported("othercli") and _match(w) == ("othercli", "agent")


def test_other_caps_and_other_vendors_are_judged_as_before(tmp_path):
    card = CARD_ANY
    w, log = _generic(tmp_path, daily_tokens={"othercli": 1000})           # a token cap: tokens are always measured
    assert w.match(card, {"othercli": 999}, {}) == ("othercli", "agent")
    assert w.match(card, {"othercli": 1000}, {}) is None and w._match_reason == "othercli reached its daily token cap."
    w, log = _generic(tmp_path, monthly_usd={"othercli": 0})               # no cap at all
    assert w.match(card, {}, {}) == ("othercli", "agent") and log == []
    # a generic CLI whose output is only logged, and Codex, report no dollars at all: a dollar cap keeps them unused
    for name, adapter in (("plaincli", {"kind": "generic", "command": sys.executable}), ("codex", CODEX)):
        w, log = _generic(tmp_path / name, adapters={name: adapter}, monthly_usd={name: 20})
        w.control.add_spend((name, 5000, 1.25))                            # even with dollars on record
        assert _match(w) is None and w._match_reason == ""
        assert [m.split("] ", 1)[1] for m in log] == [f"skip *: vendor {name} has a cap but cannot report that usage; not using it"]

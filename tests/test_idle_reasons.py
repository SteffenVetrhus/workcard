"""2026-11-28 (finding #17): the idle line of `work status` counts each ready card's reason by kind, and a wait on a
person's lock was counted as "wait on cards". A machine short of disk was counted as "machine too busy" while it sat
idle. Each has its own kind now. The reason texts here are the ones the worker itself publishes."""
from workcard import approval
from workcard.resources import has_headroom
from workcard.statusview import free_slot_reason, reason_kind
from workcard.taskspec import parse_card
from tests.test_gap_fixes import K, add, world  # noqa: F401  (fixture)


def not_started(w, q, n=1):
    """The reason the worker publishes for not starting card `n` on this pass."""
    w._why_now = {}
    assert not w._try_start(q.get("acme/app", n), ({}, {}))
    return w._why_now[f"acme/app#{n}"]


def ready(q, ctl, title="a card", **card):
    n = add(q, title, **card)
    approval.record(ctl, [q.get("acme/app", n)], "owner")
    return n


def test_a_wait_on_a_persons_lock_is_its_own_kind(world):
    cfg, q, ctl, w = world
    ready(q, ctl, "Marsh fog volumes", scope={"paths": ["Assets/Scenes/Marsh/fog.unity"]})
    assert ctl.lock("acme/app", "Assets/Scenes/Marsh*", "alice")[0]
    reason = not_started(w, q)
    assert reason == "Waiting: locked by alice: Assets/Scenes/Marsh*."
    assert reason_kind(reason) == "locked by a person"
    assert free_slot_reason({"why": {K: reason}}, {K}) == "1 ready, none fits (1 locked by a person)"
    # and a reason with the word "blocked" in it is no lock (Worker._try_start, a label that lags the control repo)
    drift = "Labelled ready but the control repo says blocked (`work retry`)."
    assert reason_kind(drift) == "labelled ready but the control repo says"


def test_the_other_waits_keep_their_kind(world):
    cfg, q, ctl, w = world
    first = ready(q, ctl, "the dependency")
    second = ready(q, ctl, "waits for it", depends_on=[first])
    reason = not_started(w, q, second)
    assert reason == f"Waiting for #{first} to be accepted or merged." and reason_kind(reason) == "wait on cards"
    # the other refusals of a claim (control.claim): a card holds what this one needs
    for refusal in ("group art is held by acme/app#5 (verified)", "exclusive paths held by acme/app#5 (verified)",
                    "another correction of acme/app#5 is already in progress"):
        assert reason_kind(f"Waiting: {refusal}.") == "wait on cards"


def test_low_disk_and_low_memory_are_not_called_a_busy_machine(world):
    cfg, q, ctl, w = world
    ready(q, ctl)
    card = parse_card(q.get("acme/app", 1).body)
    cfg.min_free_disk_gb, cfg.min_free_ram_gb, cfg.max_cpu_percent = 10, 2, 90
    calm = {"cpu_percent": 5.0, "free_ram_gb": 16.0, "free_disk_gb": 40.0}
    kinds = {}
    for name, snapshot in (("disk", {**calm, "free_disk_gb": 3.2}), ("ram", {**calm, "free_ram_gb": 1.2}),
                           ("cpu", {**calm, "cpu_percent": 97.0})):
        ok, why = has_headroom(cfg, snapshot)
        assert not ok
        w._no_room = {"local": why, "cloud": ""}
        assert w.match(card, {}, {}) is None
        assert w._match_reason.startswith("This machine is too busy to start this work: ")
        kinds[name] = reason_kind(w._match_reason)
    assert kinds == {"disk": "low disk", "ram": "low memory", "cpu": "machine too busy"}
    job = "This machine is too busy to start local work: free disk 3.2GB < 10GB (min_free_disk_gb; failed worktrees are collected first)."
    assert reason_kind(job) == "low disk"                              # what a job card says (Worker.match)
    idle = {"why": {"acme/app#1": w._match_reason, "acme/app#2": job, "acme/app#3": job}}
    assert free_slot_reason(idle, {"acme/app#1", "acme/app#2", "acme/app#3"}) == "3 ready, none fits (2 low disk, 1 machine too busy)"

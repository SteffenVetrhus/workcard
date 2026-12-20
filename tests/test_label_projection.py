"""A reconcile pass must not put an old label back on a card another machine has moved on.

2026-12-20: `test_two_laptops_split_work_without_duplicates` failed about one run in eight. A pass reads every record
and every issue when it starts and projects the records onto the labels when it ends. In between, another machine
finished a card: the record read earlier said `claimed`, that machine had already written `fm:verified`, and the pass
wrote `fm:claimed` over it. The label stayed wrong until the next pass. The projection now reads the state again."""
from workcard import state
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.test_studio_assets import LocalControl

K = "acme/app#1"


def world(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap2", queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg("acme/app")], vendors=[], adapters={})
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    q.create("acme/app", "quest", render_body(TaskCard(goal="add a quest giver", acceptance=["true"])), ["fm:ready"])
    w = Worker(cfg, queue=q, control=ctl, log=lambda m: None)
    w._follow_github_closes = lambda *a, **k: None
    return w, q, ctl


def set_record(ctl, new_state):
    rec = state.read(ctl.root, K)
    rec.update(state=new_state, generation=1)
    state.write(ctl.root, rec)


def test_a_card_another_machine_verified_during_the_pass_keeps_its_label(tmp_path):
    w, q, ctl = world(tmp_path)
    set_record(ctl, "claimed")                       # lap1 claimed it; this machine listed the issue while it said ready
    listed = q.list("acme/app")

    def lap1_finishes(*a, **k):                      # ... and verifies it while this pass is under way
        set_record(ctl, "verified")
        q.set_state("acme/app", 1, "verified")
    w._close_stale_prs = lap1_finishes
    w.reconcile_states("acme/app", listed)
    assert q.get("acme/app", 1).state == "verified"


def test_a_label_that_is_behind_its_record_is_still_brought_up_to_date(tmp_path):
    w, q, ctl = world(tmp_path)
    set_record(ctl, "blocked")                       # the record moved and the label write was lost
    w.reconcile_states("acme/app", q.list("acme/app"))
    assert q.get("acme/app", 1).state == "blocked"


def test_a_control_repo_that_cannot_be_read_projects_nothing(tmp_path):
    w, q, ctl = world(tmp_path)
    set_record(ctl, "blocked")
    logged = []
    w.log = logged.append
    ctl.refresh = lambda: (_ for _ in ()).throw(RuntimeError("offline"))
    w.reconcile_states("acme/app", q.list("acme/app"))
    assert q.get("acme/app", 1).state == "ready" and any("not projected this pass" in m for m in logged)

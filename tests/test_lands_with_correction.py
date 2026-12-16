"""2026-11-09: a verified card whose review found a defect gets a correction (`fixes:`). Once the correction was
accepted, the original still read "verified, OPEN DEFECT" on the board, `work status`, the studio desk and the dashboard
until the merge queue landed the correction: twelve cards "ready for review" while nothing needed the director.
Every place that counts or lists what needs review now asks state.correction_wait."""
import sys


from workcard import state, studio
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from tests.test_studio_assets import LocalControl

SHA = "0123456789abcdef0123456789abcdef01234567"
FIX = "89abcdef0123456789abcdef0123456789abcdef"
TEAMS = {"quests": {"title": "Quests & World", "lanes": ["content"], "paths": ["quests/**"], "lead": "lead",
                    "accept": "medium"}}


def make_world(tmp_path, teams=None, merge_queue=True):
    cfg = Config(home=tmp_path / "home", host="lap1", vendors=["fake"], queue_backend="file",
                 queue_path=str(tmp_path / "q"), adapters={"fake": {"kind": "generic", "command": sys.executable}},
                 repos=[RepoCfg("acme/app")], reviewers=["me"], teams=teams or {}, merge={"queue": merge_queue},
                 studio={"director": "me"} if teams else {})
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    return cfg, FileQueue(cfg.queue_path), LocalControl(cfg)


def put(ctl, key, st, **extra):
    rec = state.read(ctl.root, key)
    rec.update(state=st, generation=1, **extra)
    state.write(ctl.root, rec)


def defect(correction, sha=SHA):
    return [{"role": "independent", "by": "codex", "sha": sha, "verdict": "defect", "note": "the button misses",
             "correction": correction}]


def world_with_correction(tmp_path, correction_state, teams=None, chain=False, merge_queue=True):
    """#1 verified with a defect; #2 fixes #1 (and with `chain`, #2 has a defect too and #3 fixes #2)."""
    cfg, q, ctl = make_world(tmp_path, teams, merge_queue)
    team = {"team": "quests"} if teams else {}
    q.create("acme/app", "Invite button", render_body(TaskCard(goal="add the invite button", acceptance=["true"],
                                                               **team)), ["fm:verified"])
    put(ctl, "acme/app#1", "verified", verified={"sha": SHA}, reviews=defect("acme/app#2"),
        risk={"tier": "low", "reasons": []}, **team)
    second = "verified" if chain else correction_state
    q.create("acme/app", "Fix the review defect on #1",
             render_body(TaskCard(goal="fix the invite button", acceptance=["true"], fixes=1, **team)),
             [f"fm:{second}"])
    put(ctl, "acme/app#2", second, fixes="acme/app#1", risk={"tier": "low", "reasons": []},
        **({"verified": {"sha": FIX}, "reviews": defect("acme/app#3", FIX)} if chain else
           {"accepted": {"sha": FIX, "by": "me"}} if correction_state in ("accepted", "merged") else
           {"verified": {"sha": FIX}} if correction_state == "verified" else {}), **team)
    if chain:
        q.create("acme/app", "Fix the review defect on #2",
                 render_body(TaskCard(goal="fix it again", acceptance=["true"], fixes=2, **team)),
                 [f"fm:{correction_state}"])
        if correction_state != "ready":                           # a ready correction has no record yet
            put(ctl, "acme/app#3", correction_state, fixes="acme/app#2",
                **({"accepted": {"sha": "f" * 40, "by": "me"}} if correction_state in ("accepted", "merged") else {}),
                **team)
    return cfg, q, ctl


# -- the shared rule ----------------------------------------------------------------------------------------------
def test_correction_wait_follows_the_chain_and_tells_landing_from_in_progress():
    recs = {"o/r#1": {"key": "o/r#1", "state": "verified", "reviews": defect("o/r#2")},
            "o/r#2": {"key": "o/r#2", "state": "verified", "fixes": "o/r#1", "reviews": defect("o/r#3")},
            "o/r#3": {"key": "o/r#3", "state": "accepted", "fixes": "o/r#2"}}
    corr = state.corrections_of(recs.values())
    w = state.correction_wait("o/r#1", corr, recs.get)
    assert w["key"] == "o/r#3" and w["lands"] and w["label"] == "lands with #3 (accepted, in merge queue)"
    recs["o/r#3"]["state"] = "claimed"
    w = state.correction_wait("o/r#1", corr, recs.get)
    assert w["key"] == "o/r#3" and not w["lands"] and w["label"].startswith("correction #3 in progress")
    recs["o/r#3"]["state"] = "cancelled"                          # the chain's live end is #2 again
    assert state.correction_wait("o/r#1", corr, recs.get)["key"] == "o/r#2"
    recs["o/r#2"]["state"] = "cancelled"
    assert state.correction_wait("o/r#1", corr, recs.get) is None
    # a card's `fixes:` names the correction before it is ever claimed
    card = TaskCard(goal="fix the invite button", acceptance=["true"], fixes=1)
    w = state.correction_wait("o/r#1", state.corrections_of([], {"o/r#9": card}), lambda k: {})
    assert w["key"] == "o/r#9" and w["label"] == "correction #9 in progress (not started)"


def test_the_studio_decision_hands_the_original_to_its_correction():
    cfg = Config(home=__import__("pathlib").Path("/tmp/x"), teams=TEAMS, merge={"queue": True})
    recs = {"o/r#1": {"key": "o/r#1", "state": "verified", "team": "quests", "verified": {"sha": SHA},
                      "risk": {"tier": "low"}, "reviews": defect("o/r#2")},
            "o/r#2": {"key": "o/r#2", "state": "accepted", "fixes": "o/r#1"}}
    assert studio.decision(cfg, recs["o/r#1"], recs.get)["owner"] == "director"     # without corrections: as before
    d = studio.decision(cfg, recs["o/r#1"], recs.get, state.corrections_of(recs.values()))
    assert d["owner"] == "correction" and d["why"] == "lands with #2 (accepted, in merge queue)"


# -- the dashboard and the studio desk ------------------------------------------------------------------------------
def test_an_original_whose_correction_is_accepted_needs_no_review_on_the_dashboard(tmp_path):
    from workcard.dashboard import build_state
    cfg, q, ctl = world_with_correction(tmp_path, "accepted")
    st = build_state(cfg, q, ctl)
    assert st["needs_you"]["review_count"] == 0
    (w,) = st["needs_you"]["waiting_on_correction"]
    assert w["key"] == "acme/app#1" and w["lands"]
    row = next(t for t in st["tasks"] if t["key"] == "acme/app#1")
    assert not row["owner"].startswith("you")                 # the "needs you" list takes only owner "you…" rows
    assert "lands with #2 (accepted, in merge queue)" in row["next"] and "OPEN DEFECT" not in row["next"].upper()


def test_an_original_whose_correction_is_in_progress_waits_on_it_not_on_you(tmp_path):
    from workcard.dashboard import build_state
    cfg, q, ctl = world_with_correction(tmp_path, "verified")
    st = build_state(cfg, q, ctl)
    assert st["needs_you"]["review_count"] == 1                # the correction itself, not the original
    row = next(t for t in st["tasks"] if t["key"] == "acme/app#1")
    assert not row["owner"].startswith("you") and "correction #2 in progress" in row["next"]
    fix = next(t for t in st["tasks"] if t["key"] == "acme/app#2")
    assert fix["owner"].startswith("you")


def test_the_studio_desk_leaves_out_an_original_that_lands_with_its_correction_of_a_correction(tmp_path):
    from workcard.dashboard import build_state
    cfg, q, ctl = world_with_correction(tmp_path, "accepted", teams=TEAMS, chain=True)
    s = build_state(cfg, q, ctl)
    desk = [d["key"] for d in s["studio"]["desk"]]
    assert "acme/app#1" not in desk and "acme/app#2" not in desk
    assert s["needs_you"]["director"] == len(desk) == 0
    waiting = {w["key"]: w for w in s["studio"]["waiting_on_correction"]}
    assert waiting["acme/app#1"]["why"] == "lands with #3 (accepted, in merge queue)"
    assert waiting["acme/app#2"]["why"] == "lands with #3 (accepted, in merge queue)"
    (team,) = s["studio"]["teams"]
    assert team["counts"]["with_director"] == 0 and team["counts"]["with_correction"] == 2


def test_fm_studio_prints_the_waiting_originals_apart_from_the_desk(tmp_path, monkeypatch, capsys):
    from workcard import cli
    cfg, q, ctl = world_with_correction(tmp_path, "ready", teams=TEAMS)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_studio(__import__("types").SimpleNamespace(sub=None))
    out = capsys.readouterr().out
    assert "YOUR DESK (0)" in out and "WAITING ON CORRECTIONS (1" in out
    assert "correction #2 in progress (ready)" in out


# -- work status and work why ------------------------------------------------------------------------------------------
def test_fm_status_shows_the_original_landing_with_its_correction_and_does_not_count_it(tmp_path):
    from workcard.board import status_lines
    cfg, q, ctl = world_with_correction(tmp_path, "accepted")
    lines = status_lines(cfg, q, ctl)
    (orig,) = [l for l in lines if l.lstrip().startswith("#1 ")]
    assert "lands with #2 (accepted, in merge queue)" in orig
    (review,) = [l for l in lines if l.startswith("REVIEW")]
    assert "0 need review" in review and "1 wait on their correction" in review


def test_fm_why_says_the_original_needs_no_review(tmp_path):
    from workcard.why import explain
    cfg, q, ctl = world_with_correction(tmp_path, "accepted")
    out = "\n".join(explain(cfg, q, ctl, "acme/app#1"))
    assert "no review needed here: lands with #2 (accepted, in merge queue)" in out


# -- review of PR #47 -------------------------------------------------------------------------------------------------
def test_a_merged_correction_does_not_hide_an_original_that_is_still_open(tmp_path):
    """(1a) Once the correction MERGED, an original still verified was never resolved: it needs a person."""
    from workcard.board import status_lines
    from workcard.dashboard import build_state
    cfg, q, ctl = world_with_correction(tmp_path, "merged")
    st = build_state(cfg, q, ctl)
    assert st["needs_you"]["review_count"] == 1 and st["needs_you"]["waiting_on_correction"] == []
    row = next(t for t in st["tasks"] if t["key"] == "acme/app#1")
    assert row["owner"].startswith("you") and "correction #2 merged but #1 still open: close/resolve it" in row["next"]
    lines = status_lines(cfg, q, ctl)
    assert "correction #2 merged but #1 still open" in next(l for l in lines if l.lstrip().startswith("#1 "))
    assert next(l for l in lines if l.startswith("REVIEW")).startswith("REVIEW       1 need review")


def test_a_merged_correction_of_a_correction_puts_the_open_original_on_the_desk(tmp_path):
    from workcard.dashboard import build_state
    cfg, q, ctl = world_with_correction(tmp_path, "merged", teams=TEAMS, chain=True)
    s = build_state(cfg, q, ctl)
    desk = {d["key"]: d for d in s["studio"]["desk"]}
    assert desk["acme/app#1"]["why"] == "correction #3 merged but #1 still open: close/resolve it"
    assert s["needs_you"]["director"] == len(desk) == 2 and s["studio"]["waiting_on_correction"] == []


def test_the_wording_says_waiting_to_merge_when_the_merge_queue_is_off(tmp_path):
    """(3)"""
    from workcard.dashboard import build_state
    cfg, q, ctl = world_with_correction(tmp_path, "accepted", merge_queue=False)
    row = next(t for t in build_state(cfg, q, ctl)["tasks"] if t["key"] == "acme/app#1")
    assert "lands with #2 (accepted, waiting to merge)" in row["next"] and "merge queue" not in row["next"]


def test_a_card_that_sets_both_fixes_and_corrects_corrects_both():
    """(4)"""
    card = TaskCard(goal="fix the invite button", acceptance=["true"], fixes=1, corrects=2)
    assert state.corrections_of([], {"o/r#9": card}) == {"o/r#1": ["o/r#9"], "o/r#2": ["o/r#9"]}
    assert state.correction_targets("o/r#9", card, {"fixes": "o/r#1", "corrects": "o/r#3"}) == \
        ["o/r#1", "o/r#2", "o/r#3"]


def test_fm_status_counts_review_with_the_dashboard_rule_under_a_studio(tmp_path):
    """(2) A low-risk verified card its team lead may accept is not on the director's desk; work status agrees."""
    from workcard.board import status_lines
    from workcard.dashboard import build_state
    cfg, q, ctl = make_world(tmp_path, TEAMS)
    q.create("acme/app", "Lantern quest", render_body(TaskCard(goal="add the lantern quest", acceptance=["true"],
                                                               team="quests")), ["fm:verified"])
    put(ctl, "acme/app#1", "verified", verified={"sha": SHA}, risk={"tier": "low", "reasons": []}, team="quests")
    s = build_state(cfg, q, ctl)
    assert s["needs_you"]["director"] == 0
    (line,) = [l for l in status_lines(cfg, q, ctl) if l.startswith("REVIEW")]
    assert line == "REVIEW       0 need review, 1 with a team lead"


def test_fm_status_counts_review_with_the_dashboard_rule_under_a_mandate(tmp_path):
    """(2) A verified part of a mandated milestone feeds the candidate: neither the dashboard nor work status counts it.
    The record's state decides, not a lagging label."""
    from workcard import mandate
    from workcard.board import status_lines
    from workcard.dashboard import build_state
    cfg, q, ctl = make_world(tmp_path)
    mk = lambda goal: render_body(TaskCard(goal=goal, acceptance=["true"], milestone="Select"))
    q.create("acme/app", "Character screen", mk("build the character screen"), ["fm:ready"])
    q.create("acme/app", "Settings screen", mk("build the settings screen"), ["fm:ready"])
    mandate.approve(q, ctl, cfg, "Select", "me")
    put(ctl, "acme/app#1", "verified", verified={"sha": SHA})
    q.set_state("acme/app", 1, "verified")
    q.create("acme/app", "Loose card", render_body(TaskCard(goal="write the loose card", acceptance=["true"])),
             ["fm:ready"])
    put(ctl, "acme/app#3", "verified", verified={"sha": FIX})                # its label still says ready
    assert build_state(cfg, q, ctl)["needs_you"]["review_count"] == 1
    (line,) = [l for l in status_lines(cfg, q, ctl) if l.startswith("REVIEW")]
    assert line == "REVIEW       1 need review, 1 feed a mandate's candidate"


def chain_worker(tmp_path):
    """A <- B <- C: #1 verified, #2 fixes #1 (verified), #3 fixes #2 and has merged."""
    from workcard.worker import Worker
    cfg, q, ctl = make_world(tmp_path)
    q.create("acme/app", "A", render_body(TaskCard(goal="add the invite button", acceptance=["true"])), ["fm:verified"])
    q.create("acme/app", "B", render_body(TaskCard(goal="fix the invite button", acceptance=["true"], fixes=1)),
             ["fm:verified"])
    q.create("acme/app", "C", render_body(TaskCard(goal="fix the invite button again", acceptance=["true"], fixes=2)),
             ["fm:merged"])
    put(ctl, "acme/app#1", "verified", verified={"sha": SHA})
    put(ctl, "acme/app#2", "verified", verified={"sha": FIX}, fixes="acme/app#1")
    put(ctl, "acme/app#3", "merged", accepted={"sha": "f" * 40, "by": "me"}, fixes="acme/app#2")
    return cfg, q, ctl, Worker(cfg, queue=q, control=ctl, log=lambda m: None)


def test_resolve_corrected_follows_the_whole_chain(tmp_path):
    """(1b) C merging resolves B and A, not only B."""
    cfg, q, ctl, w = chain_worker(tmp_path)
    c = TaskCard(goal="fix the invite button again", acceptance=["true"], fixes=2)
    assert w.resolve_corrected(ctl.task("acme/app#3"), c) == "superseded"
    assert ctl.task("acme/app#2")["state"] == "superseded" and ctl.task("acme/app#1")["state"] == "superseded"
    assert ctl.task("acme/app#1")["superseded_by"] == "acme/app#3" and q.get("acme/app", 1).state == "superseded"
    assert w.resolve_corrected(ctl.task("acme/app#3"), c) is None              # idempotent: nothing left


def test_the_reconciler_retries_a_resolve_that_did_not_happen_at_merge_time(tmp_path):
    """(1b) B was resolved when C merged, A was not (the old one-level resolve, or a failed one): the next reconcile
    pass resolves A."""
    cfg, q, ctl, w = chain_worker(tmp_path)
    put(ctl, "acme/app#2", "superseded", superseded_by="acme/app#3", fixes="acme/app#1")
    q.set_state("acme/app", 2, "superseded")
    w.reconcile_states("acme/app", q.list("acme/app"))
    assert ctl.task("acme/app#1")["state"] == "superseded" and ctl.task("acme/app#1")["superseded_by"] == "acme/app#3"
    w.reconcile_states("acme/app", q.list("acme/app"))                          # and again: nothing changes
    assert ctl.task("acme/app#1")["state"] == "superseded"

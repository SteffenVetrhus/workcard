"""The board stalls of 2026-11-08: each test pins one of them (see docs/design/board-stalls-2026-11-08.md)."""
import argparse
import json

import pytest

from workcard import accept, approval, cli, mandate
from workcard.taskspec import TaskCard, body_notes, parse_card, render_body
from tests.test_gap_fixes import K, SHA, add, set_rec, world  # noqa: F401  (fixture)


def mandated(cfg, q, ctl, n_cards=1):
    root = add(q, "candidate", state_="verified", milestone="Select")
    q._save(type(q.get("acme/app", root))(**{**q.get("acme/app", root).__dict__,
                                             "body": render_body(TaskCard(goal="the candidate build", acceptance=["true"],
                                                                          milestone="Select", integrates=[2]))}))
    for _ in range(n_cards):
        add(q, "piece", state_="verified", milestone="Select", team="art")
    for i in q.list("acme/app"):                   # they are verified, so they ran, so each was approved at this text
        approval.record(ctl, [i], "owner")
    mandate.approve(q, ctl, cfg, "Select", "owner")


def team(cfg, roles=("mechanical", "visual"), lead=""):
    cfg.teams = {"art": {"require_reviews": list(roles), "lead": lead, "accept": "low" if lead else "none"}}


def review(ctl, key, role, verdict, note=""):
    rec = ctl.task(key)
    rec.setdefault("reviews", [])
    ok, _ = ctl.add_review(key, SHA, f"{role}:x", role, verdict, note)
    assert ok


PIECE = "acme/app#2"


def verified(ctl, key=PIECE):
    set_rec(ctl, key, state="verified", generation=1, team="art", risk={"tier": "low"},
            verified={"sha": SHA, "branch": "b", "run_id": "r", "at": "2026-11-08T10:00:00+00:00"})


def corrections(q):
    return [i for i in q.list("acme/app") if (c := parse_card(i.body)).fixes is not None or c.corrects is not None]


# -- 8. corrections wait for every required review, then carry all of them ----------------------------------------
def test_the_first_defect_waits_for_the_other_reviews(world):
    cfg, q, ctl, _ = world
    team(cfg)
    mandated(cfg, q, ctl)
    verified(ctl)
    review(ctl, PIECE, "mechanical", "defect", "the foot stripe is back on the boots.")
    new, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert new is None and mandate.is_waiting(why) and "visual" in why
    assert not corrections(q)
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    new, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert new and not why
    (fix,) = corrections(q)
    card = parse_card(fix.body)
    assert "foot stripe" in card.done_when and "tiling joints" in card.done_when      # both findings, in full
    assert card.goal.startswith("Fix 2 review defects on #2")
    assert mandate.settle(q, ctl, cfg, PIECE, SHA)[0] == new and len(corrections(q)) == 1   # idempotent


def test_a_pass_that_closes_the_round_files_the_earlier_defect(world):
    cfg, q, ctl, _ = world
    team(cfg)
    mandated(cfg, q, ctl)
    verified(ctl)
    review(ctl, PIECE, "mechanical", "defect", "wrong saturation")
    assert mandate.settle(q, ctl, cfg, PIECE, SHA)[0] is None
    review(ctl, PIECE, "visual", "pass")
    new, _ = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert new and len(corrections(q)) == 1


def test_the_round_times_out_and_files_with_what_it_has(world):
    cfg, q, ctl, _ = world
    team(cfg)
    mandated(cfg, q, ctl)
    verified(ctl)
    review(ctl, PIECE, "mechanical", "defect", "wrong saturation")
    new, _ = mandate.settle(q, ctl, cfg, PIECE, SHA, force=True)
    assert new


# -- 7. the goal is short; the full findings are what the next reviewer judges ---------------------------------------
def test_a_long_review_note_is_kept_whole(world):
    cfg, q, ctl, _ = world
    team(cfg, roles=("visual",))
    mandated(cfg, q, ctl)
    verified(ctl)
    note = "The harbour is oversaturated. " + "Detail that matters. " * 60 + "THE LAST POINT."
    review(ctl, PIECE, "visual", "defect", note)
    new, _ = mandate.settle(q, ctl, cfg, PIECE, SHA)
    card = parse_card(corrections(q)[0].body)
    assert "THE LAST POINT." in card.done_when and len(card.goal) < 200
    assert card.goal == "Fix the review defect on #2: The harbour is oversaturated."


# -- 2. a cancelled correction does not block the next one ------------------------------------------------------------
def test_a_cancelled_correction_does_not_block_refiling(world):
    cfg, q, ctl, _ = world
    team(cfg, roles=("visual",))
    mandated(cfg, q, ctl)
    verified(ctl)
    m = mandate.active(ctl.mandates())["Select"]
    first, _ = mandate.correct(q, ctl, cfg, m, PIECE, "first try", "visual")
    assert first
    assert mandate.correct(q, ctl, cfg, m, PIECE, "again", "visual")[1].endswith(f"open correction: {first}")
    set_rec(ctl, first, state="cancelled")                       # work cancel relabels; the issue stays open
    second, why = mandate.correct(q, ctl, cfg, m, PIECE, "again", "visual")
    assert second and second != first, why


def test_a_later_defect_joins_the_open_correction(world):
    cfg, q, ctl, _ = world
    team(cfg, roles=())
    mandated(cfg, q, ctl)
    verified(ctl)
    review(ctl, PIECE, "director", "defect", "first finding")
    first, _ = mandate.settle(q, ctl, cfg, PIECE, SHA)
    rec = ctl.task(PIECE)
    for r in rec["reviews"]:
        r.pop("correction", None)                                # a new round on the same commit (e.g. a re-review)
    set_rec(ctl, PIECE, reviews=rec["reviews"] + [{"role": "visual", "verdict": "defect", "by": "v", "sha": SHA,
                                                   "note": "second finding", "at": "t"}])
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert again == first and mandate.joined(why)
    n = int(first.rsplit("#", 1)[1])
    assert any("second finding" in c for c in q.comments("acme/app", n))
    done = parse_card(q.get("acme/app", n).body).done_when                # 2026-11-28: in the card, not only a comment
    assert done.count("first finding") == 1 and "- [visual] second finding" in done


# -- 2026-11-28: a finding that arrives after the round has filed its correction is not lost ------------------------------
# settle() answered "correction #N" and stopped, so `work correct` printed "correction #N filed" and the finding was
# recorded on the original card only.
def filed_round(world, mandate_=True):
    """PIECE verified, its one required review a defect, the round's correction filed: (correction key, its number)."""
    cfg, q, ctl, _ = world
    team(cfg, roles=("mechanical",))
    if mandate_:
        mandated(cfg, q, ctl)
    else:
        add(q, "candidate", state_="verified")
        approval.record(ctl, [q.get("acme/app", add(q, "piece", state_="verified", team="art"))], "owner")
    verified(ctl)
    review(ctl, PIECE, "mechanical", "defect", "the foot stripe is back on the boots.")
    new, _ = mandate.settle(q, ctl, cfg, PIECE, SHA)
    return new, int(new.rsplit("#", 1)[1])


def test_a_finding_after_the_round_filed_is_added_to_a_correction_that_has_not_started(world):
    cfg, q, ctl, w = world
    new, n = filed_round(world)
    assert approval.approved_by(ctl, q.get("acme/app", n)) == "mandate:Select"
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert again == new and mandate.joined(why) and not mandate.needs_approval(why) and len(corrections(q)) == 1
    fix = q.get("acme/app", n)
    card = parse_card(fix.body)
    assert "- [mechanical] the foot stripe" in card.done_when and "- [visual] the tiling joints" in card.done_when
    assert "tiling joints" in body_notes(fix.body)                             # the builder is given the notes too
    assert fix.state == "ready" and approval.approved_by(ctl, fix) == "mandate:Select"    # approved as it was filed
    assert "tiling joints" in w._correction_info(fix, card)["findings"]       # and its reviewers judge it
    last = ctl.task(PIECE)["reviews"][-1]
    assert last["role"] == "visual" and last["correction"] == new and "no_correction" not in last
    assert mandate.settle(q, ctl, cfg, PIECE, SHA) == (new, "")               # idempotent: nothing is added twice
    assert parse_card(q.get("acme/app", n).body).done_when.count("tiling joints") == 1


@pytest.mark.parametrize("state_", ["claimed", "verified", "blocked"])
def test_a_finding_after_the_correction_started_leaves_it_alone_and_names_the_next_command(world, state_):
    from tests.test_verdicts_and_accept_messages import printed_commands
    cfg, q, ctl, _ = world
    new, n = filed_round(world)
    before = q.get("acme/app", n).body
    set_rec(ctl, new, state=state_, generation=1)
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert again is None and mandate.left_out(why) and not mandate.joined(why) and not mandate.is_waiting(why)
    assert q.get("acme/app", n).body == before and len(corrections(q)) == 1   # not changed, and no second correction
    assert printed_commands(why) == [f'work correct {new} --note "<the finding>"']
    assert ("once" in why) is (state_ != "verified")
    last = ctl.task(PIECE)["reviews"][-1]
    assert last["no_correction"] == why and "correction" not in last
    assert mandate.settle(q, ctl, cfg, PIECE, SHA) == (None, why)


def test_a_correction_a_person_approved_is_not_approved_again_in_their_name(world):
    """No mandate and `auto_approve_corrections = false`: a person approves each correction's text. A finding added
    later changes that text, so it waits for the person again."""
    cfg, q, ctl, _ = world
    cfg.defaults = {"auto_approve_corrections": False}
    new, n = filed_round(world, mandate_=False)
    assert q.get("acme/app", n).state == "proposed"
    mandate.approve_correction(q, ctl, new, "alice")
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    fix = q.get("acme/app", n)
    assert again == new and mandate.joined(why) and mandate.needs_approval(why) and f"work approve {new}" in why
    assert "tiling joints" in parse_card(fix.body).done_when and not approval.is_approved(ctl, fix)


def test_without_a_mandate_the_added_finding_is_approved_as_the_correction_was_filed(world):
    cfg, q, ctl, _ = world
    new, n = filed_round(world, mandate_=False)
    by = approval.approved_by(ctl, q.get("acme/app", n))
    assert by.startswith(mandate.AUTO_APPROVER)
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert again == new and mandate.joined(why) and not mandate.needs_approval(why)
    assert approval.approved_by(ctl, q.get("acme/app", n)) == by


@pytest.mark.parametrize("started", [False, True])
def test_fm_review_fm_correct_and_the_worker_say_what_became_of_a_late_finding(as_me, capsys, started):
    cfg, q, ctl, w = as_me
    new, n = filed_round(as_me)
    if started:
        set_rec(ctl, new, state="claimed", generation=1)
    cli.cmd_review(argparse.Namespace(key=PIECE, sha=SHA, role="visual", verdict="defect", note="the tiling joints show."))
    out = capsys.readouterr().out
    assert "filed" not in out.replace("it was filed for this commit", "")     # never "correction #N filed" for a late finding
    assert (f"NOT ADDED to correction {new}" in out) is started and (f"added to the open correction {new}" in out) is (not started)
    try:
        cli.cmd_correct(argparse.Namespace(key=PIECE, review=None, note="the lamp flickers.", role="director", now=True))
        out = capsys.readouterr().out
        assert not started and f"no new correction: the director finding was added to the open correction {new}" in out
    except SystemExit as e:
        assert started and f"NOT ADDED to correction {new}" in str(e.code) and "is being built" in str(e.code)
    assert len(corrections(q)) == 1                                            # work correct files no second correction
    assert ("the lamp flickers" in parse_card(q.get("acme/app", n).body).done_when) is (not started)
    review(ctl, PIECE, "audio", "defect", "the door is silent.")
    w._settle_round(q.get("acme/app", 2), SHA, "audio")
    said = q.comments("acme/app", 2)[-1]
    assert ("no correction task was filed" in said and "NOT ADDED" in said) if started else \
        (f"no new correction was filed: the audio finding was added to the open correction {new}" in said)


# -- 2026-11-28: a cancelled correction of the commit does not block the next one ----------------------------------------
# rnd["filed"] kept naming a cancelled correction, so a defect that came after got "NOT ADDED ... decide on <key> itself".
@pytest.mark.parametrize("mandate_", [True, False])
def test_a_new_finding_after_the_filed_correction_was_cancelled_files_a_new_one_with_every_finding(world, mandate_):
    cfg, q, ctl, _ = world
    old, _ = filed_round(world, mandate_=mandate_)
    set_rec(ctl, old, state="cancelled")                                       # work cancel relabels; the issue stays open
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)                       # nothing new: a person cancelled it on purpose
    assert again is None and "was cancelled" in why and len(corrections(q)) == 1
    cfg.teams["art"]["require_reviews"] = ["mechanical", "visual"]
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    new, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert new and new != old and not mandate.left_out(why), why
    done = parse_card(q.get("acme/app", int(new.rsplit("#", 1)[1])).body).done_when
    assert "- [mechanical] the foot stripe" in done and "- [visual] the tiling joints" in done   # the old finding too
    assert [r["correction"] for r in ctl.task(PIECE)["reviews"]] == [new, new]
    assert mandate.settle(q, ctl, cfg, PIECE, SHA) == (new, "")


def test_fm_correct_after_the_filed_correction_was_cancelled_files_a_new_one(as_me, capsys):
    cfg, q, ctl, _ = as_me
    old, _ = filed_round(as_me)
    set_rec(ctl, old, state="cancelled")
    cli.cmd_correct(argparse.Namespace(key=PIECE, review=None, note="the lamp flickers.", role="director", now=False))
    out = capsys.readouterr().out
    assert "NOT ADDED" not in out and "filed" in out
    new = ctl.task(PIECE)["reviews"][-1]["correction"]
    assert new != old and "the lamp flickers" in parse_card(q.get("acme/app", int(new.rsplit("#", 1)[1])).body).done_when


def test_fm_why_says_that_the_commits_correction_was_cancelled(world):
    cfg, q, ctl, _ = world
    old, n = filed_round(world)
    from workcard import why
    assert not any("was cancelled" in line for line in why.explain(cfg, q, ctl, PIECE))
    set_rec(ctl, old, state="cancelled")
    lines = [line for line in why.explain(cfg, q, ctl, PIECE) if "was cancelled" in line]
    assert len(lines) == 1 and f"#{n}" in lines[0] and f"work correct {PIECE} --note" in lines[0], lines


@pytest.mark.parametrize("final", ["merged", "accepted"])
def test_a_correction_that_merged_or_was_accepted_is_not_dead(world, final):
    cfg, q, ctl, _ = world
    old, _ = filed_round(world)
    set_rec(ctl, old, state=final)
    cfg.teams["art"]["require_reviews"] = ["mechanical", "visual"]
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    again, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert again is None and mandate.left_out(why) and len(corrections(q)) == 1      # the further-correction way, as before


def test_a_cancelled_link_does_not_count_toward_the_depth_cap_or_lift_it(world):
    cfg, q, ctl, _ = world
    cfg.cards = {"max_correction_depth": 1}
    old, _ = filed_round(world, mandate_=False)                                # depth 1 of 1
    set_rec(ctl, old, state="cancelled")
    cfg.teams["art"]["require_reviews"] = ["mechanical", "visual"]
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    new, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert new and new != old, why                                              # the cancelled one did not use the depth
    set_rec(ctl, new, state="cancelled")
    cfg.cards = {"max_correction_depth": 0}                                    # the cap still holds when it is lower
    review(ctl, PIECE, "visual", "defect", "the dock planks are grey.")
    third, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert third is None and mandate.at_cap(why) and len(corrections(q)) == 2


# -- work correct <n> --review <file> -----------------------------------------------------------------------------------
@pytest.fixture
def as_me(world, monkeypatch):
    cfg, q, ctl, _ = world
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    monkeypatch.setattr(accept, "identity", lambda c: "me")
    return world


def test_fm_correct_files_from_a_verdict_json_without_a_mandate(as_me, tmp_path, capsys):
    cfg, q, ctl, _ = as_me
    add(q, state_="verified")
    set_rec(ctl, K, state="verified", generation=1, verified={"sha": SHA, "branch": "b"})
    f = tmp_path / "verdict.json"
    f.write_text(json.dumps({"verdict": "defect", "summary": "Two art problems.",
                             "defects": [{"what": "foot stripe on the boots", "where": "boots.png"},
                                         {"what": "tiling joints visible", "evidence": "frame_12.png"}]}))
    cli.cmd_correct(argparse.Namespace(key=K, review=str(f), note=None, role="visual", now=False))
    out = capsys.readouterr().out
    assert "correction acme/app#2 filed" in out
    card = parse_card(q.get("acme/app", 2).body)
    assert card.fixes == 1 and "foot stripe" in card.done_when and "frame_12.png" in card.done_when
    assert q.get("acme/app", 2).state == "ready"


def test_fm_correct_on_an_accepted_task_uses_corrects(as_me, tmp_path, capsys):
    cfg, q, ctl, _ = as_me
    add(q, state_="accepted")
    set_rec(ctl, K, state="accepted", accepted={"sha": SHA, "by": "me"})
    f = tmp_path / "notes.md"
    f.write_text("# Visual look\n\nThe lantern glow clips at the top.\n")
    cli.cmd_correct(argparse.Namespace(key=K, review=str(f), note=None, role="visual", now=False))
    card = parse_card(q.get("acme/app", 2).body)
    assert card.corrects == 1 and card.fixes is None and "lantern glow" in card.done_when


# -- 3. a merge fix is judged on its own change, not on the binaries it brought in ------------------------------------
def test_files_brought_in_unchanged_by_an_integration_are_not_the_runs_change(world, tmp_path):
    from tests.conftest import git
    cfg, q, ctl, w = world
    repo = tmp_path / "r"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    commit = lambda msg: git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", msg, cwd=repo)
    (repo / "a.txt").write_text("a\n")
    git("add", "-A", cwd=repo)
    commit("base")
    base = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    git("checkout", "-q", "-b", "upstream", cwd=repo)
    (repo / "tex.png").write_bytes(b"\x89PNG upstream")
    git("add", "-A", cwd=repo)
    commit("upstream texture")
    up = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    git("checkout", "-q", "main", cwd=repo)
    git("-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "--no-edit", up, cwd=repo)
    (repo / "own.png").write_bytes(b"\x89PNG mine")
    git("add", "-A", cwd=repo)
    commit("the fix's own binary")
    assert w._own_changes(repo, base, [up]) == ["own.png"]
    cfg.defaults = {"forbid": ["*.png"]}
    card = TaskCard(goal="bring #1 onto the base", acceptance=["true"], integrates=[1])
    assert w._binary_violations(card, repo, base, [up]) == ["own.png"]
    assert sorted(w._binary_violations(card, repo, base)) == ["own.png", "tex.png"]   # the old behaviour


@pytest.mark.parametrize("integrated", [False, True])
def test_moving_or_renaming_a_forbidden_file_counts_as_changing_it(world, tmp_path, integrated):
    """2027-01-01: git lists a move by its new path only, and quotes a name such as blå.png; both passed the check."""
    from tests.conftest import git
    cfg, q, ctl, w = world
    repo = tmp_path / "r"
    (repo / "art").mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=repo)
    commit = lambda msg: (git("add", "-A", cwd=repo), git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg, cwd=repo))
    (repo / "art" / "hero.png").write_bytes(b"\x89PNG " + b"hero " * 200)
    (repo / "art" / "blå.png").write_bytes(b"\x89PNG blue")
    (repo / "code.py").write_text("x = 1\n")
    commit("base")
    base = up = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    if integrated:
        (repo / "code.py").write_text("x = 2\n")
        commit("upstream")
        up = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    (repo / "art" / "hero.png").rename(repo / "hero.bak")                  # out of reach of the pattern
    (repo / "art" / "blå.png").write_bytes(b"\x89PNG darker blue")
    commit("the run's change")
    cfg.defaults = {"forbid": ["art/**", "**/*.png"]}
    check = lambda **kw: w._binary_violations(TaskCard(goal="tidy the art folder", acceptance=["true"], **kw), repo, base,
                                              [up] if integrated else None)
    assert sorted(check()) == ["art/blå.png", "art/hero.png"]
    assert check(allow_binary=["art/**"]) == []                            # the card may still allow it


# -- 5. the failing output keeps the failure, not the warnings after it -----------------------------------------------
def test_excerpt_keeps_the_failed_test_ahead_of_a_warning_trailer():
    from workcard.util import excerpt
    lines = [f"compiling {i}" for i in range(30)]
    lines += ["  Failed QuestLog.Tests.OpensOnKey [12 ms]", "  Expected: True", "  But was:  False", "  at QuestLog.cs:41"]
    lines += [f"warning CS0618: obsolete API {i}" for i in range(200)]
    lines += ["Failed!  - Failed: 1, Passed: 41, Skipped: 0, Total: 42"]
    out = excerpt("\n".join(lines), 30)
    assert "OpensOnKey" in out and "But was:  False" in out and "Failed: 1, Passed: 41" in out
    assert len(out.splitlines()) <= 32 and "lines …" in out
    assert excerpt("a\nb\nc", 30) == "a\nb\nc"


# -- 6. a required review that never reported is dispatched again ----------------------------------------------------
def test_a_missing_required_review_is_backfilled_once_per_backoff(world):
    from workcard import state
    from workcard.util import write_json
    cfg, q, ctl, w = world
    team(cfg, roles=("mechanical",))
    cfg.reviews = {"mechanical": {"vendor": "fake"}}
    add(q, state_="verified", team="art")
    approval.record(ctl, q.list("acme/app"), "owner")
    set_rec(ctl, K, state="verified", generation=1, team="art", risk={"tier": "low"},
            verified={"sha": SHA, "branch": "b", "run_id": "r1", "at": "2026-11-08T10:00:00+00:00"})
    write_json(ctl.root / "runs" / state.key_path(K) / "r1" / "result.json", {"tested_sha": SHA, "base_sha": "b" * 40})
    calls = []
    w._role_review = lambda role, issue, card, team_, wt, result: calls.append((role, issue.key, wt, result["tested_sha"]))
    recs = {r["key"]: r for r in ctl.tasks()}
    issues = {i.key: i for i in q.list("acme/app")}
    w._review_rounds("acme/app", recs, issues)
    assert calls == [("mechanical", K, None, SHA)]
    w._review_rounds("acme/app", {r["key"]: r for r in ctl.tasks()}, issues)
    assert len(calls) == 1                                       # backoff: not again on the next pass
    assert ctl.task(K)["review_dispatch"]["mechanical"]["attempts"] == 1


def test_an_open_round_times_out_into_a_correction(world):
    cfg, q, ctl, w = world
    team(cfg)
    cfg.studio = {"review_timeout_minutes": 1}
    mandated(cfg, q, ctl)
    verified(ctl)                                                # verified at 10:00 today: long past the timeout
    review(ctl, PIECE, "mechanical", "defect", "the foot stripe is back.")
    w._review_rounds("acme/app", {r["key"]: r for r in ctl.tasks()}, {i.key: i for i in q.list("acme/app")})
    assert len(corrections(q)) == 1


# -- 2026-11-28: after a defect the remaining reviews still go out, and a round that cannot complete closes at once ------
# The reconciler stopped dispatching for a commit as soon as any defect was recorded. With `after` or `blocks_lead` the
# roles behind the failed one could never start, so the round stood open for `review_timeout_minutes` (120 by default).
def round_in_progress(world, roles, reviews, lead=""):
    """PIECE verified just now (so nothing has timed out) under a team that requires `roles`; the reconciler's
    dispatches are recorded, not run: (pass, dispatched roles)."""
    from workcard import state
    from workcard.util import iso, write_json
    cfg, q, ctl, w = world
    team(cfg, roles=roles, lead=lead)
    cfg.reviews = reviews
    mandated(cfg, q, ctl)
    set_rec(ctl, PIECE, state="verified", generation=1, team="art", risk={"tier": "low"},
            verified={"sha": SHA, "branch": "b", "run_id": "r1", "at": iso()})
    write_json(ctl.root / "runs" / state.key_path(PIECE) / "r1" / "result.json", {"tested_sha": SHA, "base_sha": "b" * 40})
    sent = []
    w._role_review = lambda role, issue, card, team_, wt, result: sent.append(role)
    w._backfill_lead = lambda rec, issue, v: sent.append("lead")
    once = lambda: w._review_rounds("acme/app", {r["key"]: r for r in ctl.tasks()}, {i.key: i for i in q.list("acme/app")})
    return once, sent


def test_after_a_defect_an_independent_role_is_still_dispatched_and_one_correction_carries_both(world):
    cfg, q, ctl, w = world
    once, sent = round_in_progress(world, ("mechanical", "visual"), {"mechanical": {"vendor": "fake"}, "visual": {"vendor": "fake"}})
    review(ctl, PIECE, "mechanical", "defect", "the foot stripe is back on the boots.")
    assert mandate.is_waiting(mandate.settle(q, ctl, cfg, PIECE, SHA)[1])
    once()
    assert sent == ["visual"] and not corrections(q)             # not held back by the defect: it goes out, nothing filed yet
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    w._settle_round(q.get("acme/app", 2), SHA, "visual")          # what the dispatched review does with its verdict
    (fix,) = corrections(q)
    done = parse_card(fix.body).done_when
    assert "- [mechanical] the foot stripe" in done and "- [visual] the tiling joints" in done
    once()
    assert sent == ["visual"] and len(corrections(q)) == 1       # the round has filed: no second correction, no dispatch


def test_a_role_behind_the_one_that_found_a_defect_never_starts_so_the_round_closes_on_the_next_pass(world):
    cfg, q, ctl, w = world
    once, sent = round_in_progress(world, ("first", "second"), {"first": {"vendor": "fake"},
                                                                 "second": {"vendor": "fake", "after": ["first"]}})
    review(ctl, PIECE, "first", "defect", "the foot stripe is back on the boots.")
    assert mandate.never_starts(cfg, ctl.task(PIECE), SHA) == ["second"]
    once()                                                         # verified a moment ago: this is not the timeout
    (fix,) = corrections(q)
    assert sent == [] and "the foot stripe" in parse_card(fix.body).done_when
    assert ctl.task(PIECE)["reviews"][-1]["correction"] == fix.key
    once()
    assert sent == [] and len(corrections(q)) == 1


def test_fm_review_files_the_correction_at_once_when_the_remaining_role_can_never_start(world, monkeypatch):
    """No worker pass in between: settle (what `work review` and `work correct` call) answers the same as the reconciler."""
    cfg, q, ctl, w = world
    once, sent = round_in_progress(world, ("first", "second"), {"first": {"vendor": "fake"},
                                                                 "second": {"vendor": "fake", "after": ["first"]}})
    review(ctl, PIECE, "first", "defect", "the foot stripe is back on the boots.")
    new, why = mandate.settle(q, ctl, cfg, PIECE, SHA)
    assert new and not mandate.is_waiting(why)
    (fix,) = corrections(q)
    assert fix.key == new and "the foot stripe" in parse_card(fix.body).done_when
    assert mandate.settle(q, ctl, cfg, PIECE, SHA)[0] == new and len(corrections(q)) == 1


@pytest.mark.parametrize("blocks_lead", [True, False])
def test_a_defect_from_a_role_that_blocks_the_lead_does_not_dispatch_the_lead(world, blocks_lead):
    cfg, q, ctl, w = world
    once, sent = round_in_progress(world, ("visual",), {"visual": {"vendor": "fake", "blocks_lead": blocks_lead}}, lead="fake")
    review(ctl, PIECE, "visual", "defect", "the tiling joints show on the dock planks.")
    assert mandate.review_round(cfg, ctl.task(PIECE), SHA)["missing"] == ["lead"]
    assert mandate.never_starts(cfg, ctl.task(PIECE), SHA) == (["lead"] if blocks_lead else [])
    once()
    if blocks_lead:                                                # the lead can never review this commit: closed at once
        assert sent == [] and len(corrections(q)) == 1 and "lead" not in (ctl.task(PIECE).get("review_dispatch") or {})
    else:                                                          # the lead is not held back: its finding joins the round's
        assert sent == ["lead"] and not corrections(q)


def test_roles_behind_a_role_that_cannot_start_cannot_start_either(world):
    cfg, q, ctl, _ = world
    team(cfg, roles=("a", "b", "c", "d"), lead="fake")
    cfg.reviews = {"b": {"after": ["a"]}, "c": {"after": ["b"], "blocks_lead": True}, "d": {}}
    verified(ctl)
    assert mandate.never_starts(cfg, ctl.task(PIECE), SHA) == []
    review(ctl, PIECE, "a", "defect", "x")
    assert mandate.never_starts(cfg, ctl.task(PIECE), SHA) == ["b", "c", "lead"]      # d waits for nobody


# -- phase 2 ------------------------------------------------------------------------------------------------------------
def test_standing_rules_reach_runs_and_reviews_of_cards_in_scope(as_me, capsys):
    from workcard import standing
    cfg, q, ctl, w = as_me
    art = add(q, "boots", state_="ready", scope={"paths": ["Assets/Characters/**"]})
    add(q, "docs", state_="ready", scope={"paths": ["docs/**"]})
    cli.cmd_rule(argparse.Namespace(sub="add", text="No foot stripe on the boots.", paths=["Assets/Characters/**"],
                                    team=None, quiet=False))
    assert "reaches 1 unfinished card" in capsys.readouterr().out
    assert any("No foot stripe" in c for c in q.comments("acme/app", art))
    cfg.standing = [{"text": "Tiling joints must not show."}]
    boots, docs = (parse_card(q.get("acme/app", n).body) for n in (1, 2))
    assert "No foot stripe" in w._standing(boots) and "Tiling joints" in w._standing(boots)
    assert "No foot stripe" not in w._standing(docs) and "Tiling joints" in w._standing(docs)
    cli.cmd_rule(argparse.Namespace(sub="list", text=None, paths=None, team=None, quiet=False))
    rid = next(r["id"] for r in standing.rules(cfg, ctl.root) if "foot" in r["text"])
    cli.cmd_rule(argparse.Namespace(sub="remove", text=rid, paths=None, team=None, quiet=False))
    assert "No foot stripe" not in w._standing(boots)


def test_a_shared_budget_is_reserved_at_claim(world):
    cfg, q, ctl, _ = world
    budgets = {"triangles": {"total": 150000, "unit": "triangles"}}
    assert ctl.claim("acme/app#1", "r1", "claude", scope=["Art/a/**"], reserves={"triangles": 100000}, budgets=budgets) == 1
    assert ctl.claim("acme/app#2", "r2", "claude", scope=["Art/b/**"], reserves={"triangles": 60000}, budgets=budgets) == 0
    assert "100,000 of 150,000 triangles reserved" in ctl.last_refusal
    assert ctl.claim("acme/app#3", "r3", "claude", scope=["Art/c/**"], reserves={"triangles": 50000}, budgets=budgets) == 1
    set_rec(ctl, "acme/app#1", state="cancelled")                # a cancelled card gives its share back
    assert ctl.claim("acme/app#2", "r4", "claude", scope=["Art/b/**"], reserves={"triangles": 60000}, budgets=budgets) == 1


def test_subscription_spend_is_a_meter_not_a_limit(world):
    cfg, q, ctl, _ = world
    issues = [q.get("acme/app", add(q, milestone="Select"))]
    m = {"milestone": "Select", "policy": {"max_usd": 10, "max_attempts": 3}}
    results = [{"key": issues[0].key, "vendor": "claude", "cost_usd": 25.0}]
    assert mandate.status(m, issues, results, {})["limits"]
    cfg.billing = {"claude": "subscription"}
    st = mandate.status(m, issues, results, {}, cfg.subscription)
    assert not st["limits"] and st["usd_used"] == 0 and st["usd_meter"] == 25.0


def test_fm_why_names_the_holder_and_each_workers_reason(world):
    from workcard.why import explain
    from workcard.approval import record
    cfg, q, ctl, _ = world
    holder = add(q, "holder", state_="verified", scope={"paths": ["docs/handoff/env-kit/**"]},
                 exclusive=["docs/handoff/env-kit/**"])
    assert ctl.claim(f"acme/app#{holder}", "h1", "claude", scope=["docs/handoff/env-kit/**"],
                     exclusive=["docs/handoff/env-kit/**"]) == 1
    n = add(q, "waiting", scope={"paths": ["docs/handoff/env-kit/textures/**"]})
    record(ctl, [q.get("acme/app", n)], "owner")
    text = "\n".join(explain(cfg, q, ctl, f"acme/app#{n}"))
    assert f"acme/app#{holder} (claimed) holds exclusive paths docs/handoff/env-kit/**" in text
    assert "no worker is reporting" in text


def test_a_wide_glob_is_flagged_with_the_cards_it_blocks(world):
    from workcard.doctor import board_checks
    cfg, q, ctl, _ = world
    add(q, "wide", scope={"paths": ["docs/handoff/env-kit/**"]})
    for k in range(3):
        add(q, f"narrow {k}", scope={"paths": [f"docs/handoff/env-kit/part{k}/*.md"]})
    found = [c for c in board_checks(cfg, q.list("acme/app")) if c.name == "wide scope"]
    assert found and "'docs/handoff/env-kit/**'" in found[0].detail and "#2" in found[0].detail


def test_globs_with_different_extensions_do_not_overlap():
    from workcard.util import scopes_overlap
    assert not scopes_overlap(["Art/**/*.png"], ["Art/**/*.md"])
    assert scopes_overlap(["Art/**/*.png"], ["Art/kit/a.png"]) and scopes_overlap(["Art/**"], ["Art/**/*.md"])


# -- phase 3/4 ----------------------------------------------------------------------------------------------------------
def test_state_changes_stream_as_events(world):
    from workcard import events
    cfg, q, ctl, _ = world
    set_rec(ctl, K, state="verified", verified={"sha": SHA}, title="Harbour mood frames")
    set_rec(ctl, K, state="verified", note="no state change: no event")
    set_rec(ctl, K, state="accepted", accepted={"sha": SHA, "by": "me"})
    seen, got = {}, []
    found = events.read(ctl.root, seen)
    assert [(e["key"], e["state"]) for e in found] == [(K, "verified"), (K, "accepted")]
    assert found[0]["sha"] == SHA and found[1]["from"] == "verified"
    assert events.read(ctl.root, seen) == []                      # offsets: nothing new
    n = events.follow(ctl, states=["verified"], since="2000-01-01", follow_=False, say=got.append)
    assert n == 1 and K in got[0] and "verified" in got[0]


def test_a_verdict_keeps_each_defect_whole(tmp_path, monkeypatch):
    from workcard import runtools
    from workcard.util import read_json

    class Led:
        dir = tmp_path

        def record(self, *a, **k):
            pass
    monkeypatch.setattr(runtools, "ledger", lambda cwd=None: Led())
    runtools.verdict("defect", "Two problems.", defects=[{"what": "foot stripe", "where": "boots.png"}, "tiling joints"])
    v = read_json(tmp_path / "verdict.json")
    assert v["defects"][1] == {"what": "tiling joints"} and "foot stripe (where: boots.png)" in v["note"]


def test_ordered_reviews_and_a_lead_that_waits(world):
    cfg, q, ctl, _ = world
    team(cfg, roles=("mechanical", "visual"), lead="fake")
    cfg.reviews = {"visual": {"vendor": "person", "after": ["mechanical"], "blocks_lead": True}}
    verified(ctl)
    rec = ctl.task(PIECE)
    latest = mandate.review_round(cfg, rec, SHA)["latest"]
    assert not mandate.role_ready(cfg, "visual", latest) and mandate.role_ready(cfg, "mechanical", latest)
    assert mandate.lead_waits_for(cfg, rec, SHA) == ["visual"]
    review(ctl, PIECE, "mechanical", "pass")
    latest = mandate.review_round(cfg, ctl.task(PIECE), SHA)["latest"]
    assert mandate.role_ready(cfg, "visual", latest) and mandate.lead_waits_for(cfg, ctl.task(PIECE), SHA) == ["visual"]
    review(ctl, PIECE, "visual", "pass")
    assert mandate.lead_waits_for(cfg, ctl.task(PIECE), SHA) == []


def test_a_reviewer_gets_the_runs_evidence_inside_its_checkout(world, tmp_path):
    cfg, q, ctl, w = world
    img = tmp_path / "frame_12.png"
    img.write_bytes(b"\x89PNG")
    wt = tmp_path / "review"
    wt.mkdir()
    text = w._stage_evidence({"artifacts": [str(img), "https://example.invalid/build.zip"]}, wt)
    assert (wt / ".foreman" / "evidence" / "frame_12.png").exists()
    assert ".foreman/evidence/frame_12.png` (image" in text and "build.zip" in text and "work measure" in text


# -- money: billed dollars and plan list-price estimates are never mixed ------------------------------------------------
def billing_cfg(cfg):
    cfg.adapters = {"claude": {"kind": "claude"},
                    "claude-api": {"kind": "claude", "env_from": {"ANTHROPIC_API_KEY": "FOREMAN_CLAUDE_API_KEY"}},
                    "codex": {"kind": "codex"},
                    "claude-managed": {"kind": "managed"},
                    "claude-cloud": {"kind": "cloud"}}
    cfg.vendors = list(cfg.adapters)
    return cfg


def test_billing_is_inferred_from_the_adapter_and_can_be_overridden(world):
    from workcard import money
    cfg = billing_cfg(world[0])
    assert [money.billing(cfg, v) for v in cfg.adapters] == ["subscription", "api", "subscription", "api", "subscription"]
    assert money.billing(cfg, None) == "api"                        # an old record without a vendor counts as money
    assert [money.reports_cost(cfg, v) for v in cfg.adapters] == [True, True, False, True, False]
    cfg.billing = {"codex": "api", "claude-api": "subscription"}
    assert money.billing(cfg, "codex") == "api" and money.billing(cfg, "claude-api") == "subscription"


def test_status_spend_line_separates_billed_from_plan_usage(world):
    from workcard.board import spend_month_line
    cfg = billing_cfg(world[0])
    cfg.monthly_usd = {"claude-api": 50}
    line = spend_month_line(cfg, {"claude": 41.2, "claude-api": 12.0})
    assert "claude: ≈$41.20 sub" in line and "claude-api: $12.00/$50.00" in line
    assert "codex: plan" in line and "billed $12.00" in line
    assert "codex: plan, 1.2M tokens" in spend_month_line(cfg, {"claude": 1.0}, {"codex": 1_200_000})
    assert "billed $12.00" in line and "plan usage ≈$41.20 (not billed)" in line


def test_a_subscription_run_never_counts_against_a_mandate_but_an_api_run_does(world):
    cfg, q, ctl, _ = world
    billing_cfg(cfg)
    issues = [q.get("acme/app", add(q, milestone="Select"))]
    m = {"milestone": "Select", "policy": {"max_usd": 10, "max_attempts": 3}}
    sub = [{"key": issues[0].key, "vendor": "claude", "cost_usd": 25.0}]
    api = [{"key": issues[0].key, "vendor": "claude-api", "cost_usd": 25.0}]
    assert not mandate.status(m, issues, sub, {}, cfg.subscription)["limits"]
    assert mandate.status(m, issues, api, {}, cfg.subscription)["limits"]
    recorded = [{"key": issues[0].key, "vendor": "claude-api", "cost_usd": 25.0, "billing": "subscription"}]
    from workcard import money
    assert money.split_results(cfg, recorded) == {"billed": 0.0, "equivalent": 25.0, "unreported": 0}


def test_doctor_warns_about_a_dollar_cap_on_a_subscription(world):
    from workcard.doctor import WARN, billing_checks
    cfg = billing_cfg(world[0])
    cfg.monthly_usd = {"claude": 60}
    warn = [c for c in billing_checks(cfg) if c.status == WARN]
    assert len(warn) == 1 and "list-price estimates" in warn[0].detail


def test_doctor_says_whether_a_stream_json_vendor_has_reported_a_cost(world):
    from workcard.doctor import OK, WARN, billing_checks
    from workcard.util import write_json
    cfg, _, ctl, _ = world
    billing_cfg(cfg)
    cfg.adapters["othercli"] = {"kind": "generic", "output": "stream-json"}
    cfg.adapters["plain"] = {"kind": "generic"}
    cfg.vendors = list(cfg.adapters)
    line = lambda v: [c for c in billing_checks(cfg) if c.name == f"billing {v}" and c.status == OK][0].detail
    assert "reports a cost when its events carry one: none seen yet" in line("othercli")
    assert "reports no cost (tokens only)" in line("plain") and "reports no cost (tokens only)" in line("codex")
    assert "reports no cost" not in line("claude")
    cfg.monthly_usd = {"othercli": 30}                         # a cap, and no dollar figure yet: the vendor is not used
    (warn,) = [c for c in billing_checks(cfg) if c.status == WARN]
    assert "othercli is not used" in warn.detail and "no run of othercli has reported a dollar figure" in warn.detail
    assert "[monthly_usd] othercli" in warn.fix and "[daily_tokens] othercli" in warn.fix
    write_json(cfg.control_dir / "spend" / "2026-11-20" / "lap1.json", {"othercli": {"tokens": 10, "usd": 0.4}})
    assert "reports a cost when its events carry one: seen" in line("othercli")
    (warn,) = [c for c in billing_checks(cfg) if c.status == WARN]        # the cap now holds it: no "not used" warning,
    assert "is not used" not in warn.detail and "list-price estimates" in warn.detail   # only the subscription one


def test_the_run_summary_says_plan_usage_is_not_billed():
    from workcard.ledger import format_summary
    s = {"budget": {}, "used": {"minutes": 3, "tool_calls": 10, "tokens": 900, "files": 2, "usd": 1.5}, "percent": {}}
    assert "≈$1.50 (plan usage, not billed)" in format_summary(s, "subscription")
    assert "usd $1.50" in format_summary(s, "api")

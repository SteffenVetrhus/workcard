"""The affected-tests gate at merge and the test-scope allowance (2026-12-03: a card with node-only checks broke a C# test
outside its scope; both reviews and the merge queue passed, and main went red)."""
import sys
from types import SimpleNamespace

import pytest

from workcard import mergegate, mergeq, protocol, reviewbar, studio, testscope, verify, worker as worker_mod
from workcard.config import Config
from workcard.ledger import Ledger
from workcard.taskspec import Acceptance, TaskCard
from workcard.util import scopes_overlap
from tests.conftest import git

PY = sys.executable.replace("\\", "/")
CARD = "the card's change"

# The "test suite": every file in bad/ is a failing test. It logs where it ran and the diff it saw.
SUITE = r'''
import os, subprocess, sys
log = os.environ["GATE_LOG"]
here = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True).stdout.split()
head, diff = here("rev-parse", "HEAD")[0], sorted(here("diff", "--name-only", sys.argv[1]))
with open(log, "a") as f:
    f.write(f"{head} {sys.argv[1]} {','.join(diff)}\n")
runs = sum(1 for _ in open(log))
bad = sorted(os.listdir("bad")) if os.path.isdir("bad") else []
bad = [b for b in bad if not (b.startswith("once") and runs > 1) and not (b.startswith("basetwice") and runs == 3)]
for b in bad:
    if b.startswith("compile"):
        print("x.cs(1,1): error CS0103: nope")
    elif b.startswith("silent"):
        print("something broke")
    elif b.startswith("dup"):
        print("FAILED t.py::dup - x")
    elif b.startswith("dirty"):
        open("made.txt", "w").write("x"); print("FAILED t.py::dirty - x")
    else:
        print(f"FAILED t.py::{b} - x")
print(f"==== {len(bad)} failed in 1s ====")
if not any(b.startswith("early") for b in bad):
    print("suite: end")
sys.exit(1 if bad else 0)
'''


@pytest.fixture
def merge(tmp_path, monkeypatch):
    """merge(base_bad, card_bad, **settings) -> (stages, log lines, clone, base, merged): a real merge of a card into a moved base,
    then the gate, with the suite above. `base_bad` fail on the base, `card_bad` are added by the card."""
    def run(base_bad=(), card_bad=(), ran=(), rerun=0, **settings):
        suite, log = tmp_path / "suite.py", tmp_path / "log.txt"
        suite.write_text(SUITE)
        monkeypatch.setenv("GATE_LOG", str(log))
        clone = tmp_path / "clone"
        clone.mkdir()
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")

        def commit(files, msg):
            for f in files:
                (clone / f).parent.mkdir(parents=True, exist_ok=True)
                (clone / f).write_text("x")
            git("add", "-A", cwd=clone)
            git(*ident, "commit", "-q", "-m", msg, cwd=clone)
        git("init", "-q", "-b", "main", cwd=clone)
        commit(["a.txt"], "root")
        git("checkout", "-q", "-b", "card", cwd=clone)
        commit(["card.txt", *(f"bad/{b}" for b in card_bad)], CARD)
        git("checkout", "-q", "main", cwd=clone)
        commit(["main-only.txt", *(f"bad/{b}" for b in base_bad)], "someone else's merge")
        git("checkout", "-q", "-B", "fm-merge", cwd=clone)
        git(*ident, "merge", "-q", "--no-ff", "-m", "Merge", "card", cwd=clone)
        rev = lambda r: mergeq.run(["git", "rev-parse", r], cwd=clone).stdout.strip()
        base, merged = rev("HEAD^1"), rev("HEAD")
        cfg = Config(home=tmp_path, merge={"affected_tests": f'"{PY}" "{suite.as_posix()}" {{base}}', **settings})
        w = SimpleNamespace(cfg=cfg, control=SimpleNamespace(root=tmp_path, renew_lease=lambda *a: True), queue=None,
                            log=lambda m: None, platform="windows", redact=lambda t: t, rerun_failed=rerun,
                            _resolve=lambda items: ([Acceptance(cmd=a.resolve("windows"), timeout_s=a.timeout_s) for a in items], []))
        mq = mergeq.MergeQueue(w)
        stages = mergegate.Gate(mq, clone, "acme/app", [], None, None, None).run(set(ran))
        assert rev("HEAD") == merged                                        # what is pushed is what was merged
        lines = log.read_text().split("\n")[:-1] if log.exists() else []
        return SimpleNamespace(stages=stages, st=stages[0] if stages else None, log=lines, clone=clone, base=base, merged=merged,
                               ok=all(s["status"] in mergeq.OK for s in stages), suite=suite, mq=mq)
    return run


def test_the_gate_is_off_by_default():
    assert mergegate.check(Config(home=None, merge={"queue": True})) is None
    assert mergegate.Gate(SimpleNamespace(w=None, cfg=Config(home=None)), None, "r", [], None, None, None).run(set()) == []
    assert mergeq.DEFAULTS["affected_tests"] is None and mergeq.DEFAULTS["test_scope"] is None


def test_a_green_suite_passes_and_sees_exactly_the_cards_change(merge):
    r = merge()
    assert r.ok and r.st["status"] == "passed" and r.st["affected_tests"]
    assert r.log == [f"{r.merged} {r.base} card.txt"]                       # not main-only.txt
    assert "output" not in r.st


def test_a_newly_failing_test_refuses_the_merge_and_is_named(merge):
    r = merge(card_bad=["counts"])
    assert not r.ok and r.st["new_failures"] == ["t.py::counts"]
    assert "new failing tests: t.py::counts" in r.st["note"]
    assert r.log[1] == f"{r.base} {r.merged} bad/counts,card.txt"           # the base ran the same diff, read backwards


def test_a_test_that_also_fails_on_the_base_does_not_stop_the_merge(merge):
    r = merge(base_bad=["old"])
    assert r.ok and r.st["status"] == "no_new_failures" and r.st["base_failures"] == ["t.py::old"]
    assert len(r.log) == 3                                                  # merged, base, base again


def test_only_the_new_failure_stops_the_merge(merge):
    r = merge(base_bad=["old"], card_bad=["counts"])
    assert not r.ok and r.st["new_failures"] == ["t.py::counts"]
    assert "also failing on the base, so not counted: t.py::old" in r.st["note"]


def test_a_test_that_fails_on_the_base_only_some_of_the_time_is_not_excused(merge):
    r = merge(base_bad=["basetwice"])                                       # fails in runs 1 and 2, passes in run 3 (base again)
    assert not r.ok and "fails on the base only some of the time: t.py::basetwice" in r.st["note"]


@pytest.mark.parametrize("bad, why", [("silent", "names no failing test"), ("compile", "error CS0103"),
                                      ("early", "ended before printing 'suite: end'"),
                                      ("dirty", "changed files on the merged result")])
def test_a_failure_the_names_do_not_explain_blocks_even_with_a_red_base(merge, bad, why):
    base_bad = [] if bad == "silent" else ["old"]
    r = merge(base_bad=[*base_bad, "early"] if bad == "early" else base_bad, card_bad=[] if bad == "early" else [bad],
              affected_tests_complete="suite: end")
    assert not r.ok and why in r.st["note"], r.st["note"]
    assert len(r.log) == 1                                                  # nothing to compare


def test_two_failures_under_one_name_are_not_excused_as_one(merge):
    r = merge(base_bad=["dup1"], card_bad=["dup2"])
    assert not r.ok and "more failures than on the base" in r.st["note"]


def test_a_failure_that_passes_on_a_clean_rerun_is_flaky(merge):
    r = merge(card_bad=["once"], rerun=1)
    assert r.ok and r.st["status"] == "flaky" and r.st["flaky"] == ["t.py::once"] and r.st["reruns"] == 1
    assert [l.split()[0] for l in r.log] == [r.merged, r.base, r.merged]


def test_a_rerun_that_fails_again_still_refuses(merge):
    r = merge(card_bad=["counts"], rerun=1)
    assert not r.ok and r.st["new_failures"] == ["t.py::counts"] and len(r.log) == 3


def test_the_timeout_setting_bounds_each_run_and_a_timeout_blocks(merge, monkeypatch):
    seen = []
    real = verify.run_process

    def fake(cmd, **kw):
        seen.append(kw["timeout"])
        return (None, "FAILED t.py::old - x\n", "", True) if "suite.py" in str(cmd) else real(cmd, **kw)
    monkeypatch.setattr(verify, "run_process", fake)
    r = merge(base_bad=["old"], affected_tests_timeout_s=77)
    assert not r.ok and "it timed out" in r.st["note"] and seen == [77]


def test_it_is_skipped_when_the_cards_own_check_was_the_same_command(merge, tmp_path):
    suite = (tmp_path / "suite.py").as_posix()
    r = merge(card_bad=["counts"], ran=[f'"{PY}"  "{suite}"'])
    assert r.stages == [] and r.log == []


def test_same_command():
    t = "powershell.exe -NoProfile -File build.ps1 test-changed -Base {base}"
    assert mergegate.same_command(t, "powershell.exe -NoProfile -File build.ps1  test-changed")
    assert not mergegate.same_command(t, "powershell.exe -NoProfile -File build.ps1 test-changed -Dry")
    assert not mergegate.same_command(t, "powershell.exe -NoProfile -File build.ps1 test-changed -Test FooTests")
    assert mergegate.same_command("run --base={base} all", "run all")


def test_the_check_runs_the_gate_last_and_only_when_everything_else_passed(tmp_path, monkeypatch):
    """Wired into MergeQueue._check: an unrelated green card check does not let a broken test through."""
    calls = []

    class Fake:
        def __init__(self, *a):
            pass

        def run(self, ran):
            calls.append(ran)
            return [{"cmd": "suite", "status": "failed", "affected_tests": True, "note": "n", "tail": ""}]
    monkeypatch.setattr(mergegate, "Gate", Fake)
    w = SimpleNamespace(cfg=Config(home=tmp_path), control=SimpleNamespace(root=tmp_path), queue=None, log=lambda m: None,
                        redact=lambda t: t, rerun_failed=0, _resolve=lambda items: ([], []), generate_steps=lambda c, p: [],
                        scrubbed_env=lambda: {}, _check_gate=lambda scope: None,
                        resolve_checks=lambda card, changed=None: ([Acceptance(cmd="node x")], []))
    mq = mergeq.MergeQueue(w)
    monkeypatch.setattr(mq, "_git", lambda *a, **k: SimpleNamespace(stdout="", returncode=0))
    monkeypatch.setattr(verify, "read_baseline", lambda *a: None)
    status = ["passed"]
    monkeypatch.setattr(verify, "run_stages", lambda items, *a, **k: [{"cmd": i.cmd, "status": status[0]} for i in items])
    card = TaskCard(goal="g" * 20, acceptance=["node x"], scope={"paths": ["a/**"]})
    assert mq._check(tmp_path, card, "acme/app")[-1]["status"] == "failed" and calls == [{"node x"}]
    monkeypatch.setattr(mq, "_path_checks", lambda *a: [{"cmd": "p", "status": "failed", "path_check": ["a/**"]}])
    mq._check(tmp_path, card, "acme/app")                                   # a red path check already refuses the merge
    status[0] = "failed"
    mq._check(tmp_path, card, "acme/app")
    assert len(calls) == 1


def test_settings_are_checked():
    ok = {"affected_tests": "run {base}", "affected_tests_timeout_s": 60, "affected_tests_complete": "end", "test_scope": ["tests/**"]}
    assert mergeq.merge_problems(ok) == []
    got = mergegate.check(Config(home=None, merge=ok))
    assert got.cmd == "run {base}" and got.timeout_s == 60
    assert mergegate.check(Config(home=None, merge={"affected_tests": {"cmd": "r {base}", "timeout_s": 9}})).timeout_s == 9
    for bad, why in (({"affected_tests": "run"}, "{base}"), ({"affected_tests": []}, "must be a command"),
                     ({"affected_tests": {"cmd": "r {base}", "comand": 1}}, "unknown key"),
                     ({"affected_tests_timeout_s": 0}, "above 0"), ({"affected_tests_complete": " "}, "text"),
                     ({"test_scope": "tests/**"}, "list of globs"), ({"test_scope": ["**"]}, "whole repository"),
                     ({"test_scope": ["/*"]}, "whole repository")):
        assert any(why in p for p in studio.problems({"merge": bad})), (bad, studio.problems({"merge": bad}))


@pytest.mark.slow
def test_the_merge_queue_refuses_a_card_that_breaks_a_test_its_checks_do_not_run(env):
    """End to end, the shape of the-game#3133: the card's own check is green, the suite is not."""
    from tests.test_merge_queue import main_has, push_to_main, verify_and_accept, worker
    runner = env.tmp / "suite.py"
    runner.write_text("import os,sys\nbad=[n for n in ('a','b') if os.path.exists(f'quests/{n}.txt')]\n"
                      "[print(f'FAILED tests/t.py::{n} - x') for n in bad]\nsys.exit(bool(bad))\n")
    w = worker(env, affected_tests=f'"{PY}" "{runner.as_posix()}" {{base}}')
    key, sha = verify_and_accept(env, w)
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "accepted" and rec["merge_failure"]["kind"] == "checks", rec.get("merge_failure")
    assert "new failing tests: tests/t.py::a" in rec["merge_failure"]["detail"] and not main_has(env, sha)
    w.control.set_task_state(key, "accepted", merge_failure=None)
    w.control.set_task_state(rec["merge_failure"]["fix"], "cancelled")
    push_to_main(env, {"quests/a.txt.keep": "x", "quests/b.txt": "x"})          # b is red on main, a still new: refused
    mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task(key)["state"] == "accepted" and not main_has(env, sha)
    runner.write_text(runner.read_text().replace("('a','b')", "('b',)"))       # only the base's own failure is left
    w.control.set_task_state(key, "accepted", merge_failure=None)
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "merged" and main_has(env, sha), rec.get("merge_failure")


# -- the test-scope allowance -------------------------------------------------------------------------------------------
def scoped(**merge):
    return Config(home=None, merge={"test_scope": ["server/tests/**"], **merge}, defaults={"forbid": ["*.png"]},
                  studio={"high_risk": ["server/tests/Auth/**"]}, teams={"a": {"name": "A", "high_risk": ["server/tests/Net/**"]}})


CARD_ = TaskCard(goal="g" * 20, acceptance=["x"], scope={"paths": ["server/src/**"], "forbid": ["server/tests/Golden/**"]})


@pytest.mark.parametrize("path, allowed", [
    ("server/tests/AchTests.cs", True), ("server/tests/img.png", False), ("server/tests/Auth/A.cs", False),
    ("server/tests/Net/N.cs", False), ("server/tests/T.csproj", False), ("server/tests/CLAUDE.md", False),
    ("server/tests/Golden/G.cs", False), ("docs/x.md", False)])
def test_what_the_allowance_covers(path, allowed):
    assert testscope.covers(scoped(), path, CARD_.scope.forbid) is allowed
    assert not testscope.covers(Config(home=None), path)                    # off by default
    assert not testscope.covers(scoped(test_scope=["**", "server/tests/**"]), path)   # a bad list switches it off


def effective(cfg, card=CARD_):
    w = SimpleNamespace(cfg=cfg, derived=[], resolve_checks=lambda c, changed=None: ([], []), team_commands=lambda c, changed=None: set(), generate_steps=lambda c, p=None: [],
                        _resolve=lambda items: ([], []))
    return worker_mod.Worker.effective_card(w, card)


def warnings(tmp_path, card, path):
    led = Ledger.create(tmp_path / path.replace("/", "_"), card, {"key": "k", "run_id": "r"})
    return [m for m in led.record("tool", "Edit", [path]) if "scope" in m]


def test_the_agent_is_not_warned_for_an_allowed_test_and_still_is_for_the_rest(tmp_path):
    card = effective(scoped())
    assert not warnings(tmp_path, card, "server/tests/AchTests.cs")
    for p in ("server/tests/Auth/A.cs", "server/tests/Golden/G.cs", "server/tests/img.png", "docs/x.md"):
        assert warnings(tmp_path, card, p), p
    off = effective(Config(home=None, defaults={"forbid": []}))
    assert "tests" not in off["scope"] and warnings(tmp_path / "off", off, "server/tests/AchTests.cs")


def test_allowed_tests_never_make_two_cards_wait_for_each_other():
    a = TaskCard(goal="g" * 20, acceptance=["x"], scope={"paths": ["server/src/A/**"]})
    b = TaskCard(goal="g" * 20, acceptance=["x"], scope={"paths": ["server/src/B/**"]})
    w = SimpleNamespace(cfg=scoped(), derived=[])
    sa, sb = worker_mod.Worker.claim_scope(w, a), worker_mod.Worker.claim_scope(w, b)
    assert sa == ["server/src/A/**"] and not scopes_overlap(sa, sb)


def test_the_builder_is_told_what_it_may_update_and_nothing_else():
    meta = {"key": "k", "card": effective(scoped())}
    for text in (protocol.build_prompt(meta), protocol.session_context(meta, "")):
        assert "your own change made that test\nstale" in text and "Nothing else there is yours" in text
        assert "server/tests/**" in text
    off = {"key": "k", "card": effective(Config(home=None, defaults={"forbid": []}))}
    assert "Tests you may update" not in protocol.build_prompt(off) + protocol.session_context(off, "")


def test_the_reviewers_are_told_which_extra_tests_changed():
    changes = [{"path": p, "status": s} for p, s in (("server/src/a.cs", "M"), ("server/tests/AchTests.cs", "M"),
                                                     ("server/tests/Old.cs", "D"), ("server/tests/Auth/A.cs", "M"))]
    extra = testscope.extra_files(scoped(), CARD_, changes)
    assert [e["path"] for e in extra] == ["server/tests/AchTests.cs", "server/tests/Old.cs"]
    result = {"tested_sha": "a" * 40, "base_sha": "b" * 40, "extra_tests": extra}
    issue = SimpleNamespace(key="k#1", title="t")
    team = SimpleNamespace(name="T", mission="")
    for text in (worker_mod.review_prompt(scoped(), "independent", "codex", team, issue, CARD_, result, "", ""),
                 worker_mod.lead_prompt(scoped(), team, issue, CARD_, result, "", "")):
        assert "`server/tests/AchTests.cs` (changed)" in text and "`server/tests/Old.cs` (DELETED)" in text
        assert "if a check in them was weakened, skipped or deleted" in text
        assert text.index(reviewbar.BAR[:40]) < text.index("Test files changed outside") < text.index("Finish with exactly one")
    assert testscope.reviewer_text({"extra_tests": []}) == "" and testscope.reviewer_text({}) == ""
    assert testscope.extra_files(Config(home=None), CARD_, changes) == []
    own = TaskCard(goal="g" * 20, acceptance=["x"], scope={"paths": ["server/tests/AchTests.cs"]})
    assert [e["path"] for e in testscope.extra_files(scoped(), own, changes)] == ["server/tests/Old.cs"]   # not its own file


@pytest.mark.slow
def test_a_card_updates_a_stale_test_outside_its_scope_and_its_result_names_it(env, monkeypatch):
    """Through a real run: the edit is kept, recorded for the reviewers, and a forbidden one is not called allowed."""
    from tests.test_merge_queue import verify_and_accept, worker
    w = worker(env, test_scope=["quests/**"])
    w.cfg.merge["queue"] = False
    from workcard.util import read_json
    from workcard import state
    real = testscope.extra_files
    seen = {}
    monkeypatch.setattr(testscope, "extra_files", lambda cfg, card, changes, derived=():
                        seen.setdefault("x", real(cfg, card.model_copy(update={"scope": card.scope.model_copy(
                            update={"paths": ["docs/**"]})}), changes, derived)))
    key, sha = verify_and_accept(env, w)
    v = w.control.task(key)["verified"]
    res = read_json(w.control.root / "runs" / state.key_path(key) / v["run_id"] / "result.json")
    assert res["extra_tests"] == seen["x"] == [{"path": "quests/a.txt", "status": "A"}]


def test_an_allowed_test_edited_through_the_shell_is_not_reverted_as_churn(tmp_path):
    git("init", "-q", "-b", "main", cwd=tmp_path)
    (tmp_path / "a.txt").write_text("x")
    git("add", "-A", cwd=tmp_path)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "root", cwd=tmp_path)
    base = mergeq.run(["git", "rev-parse", "HEAD"], cwd=tmp_path).stdout.strip()

    def dropped(cfg):
        for f in ("server/tests/AchTests.cs", "server/tests/Auth/A.cs", "server/tests/Golden/G.cs", "docs/x.md"):
            (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / f).write_text("x")
        git("add", "-A", cwd=tmp_path)
        w = SimpleNamespace(cfg=cfg, derived=[], _git=lambda wt, *a, check=True: mergeq.run(["git", *a], cwd=wt, check=check))
        led = SimpleNamespace(state=lambda: {"files_measured": True, "files": []})
        return sorted(worker_mod.Worker._drop_churn(w, tmp_path, base, CARD_, led, []))
    rest = ["docs/x.md", "server/tests/Auth/A.cs", "server/tests/Golden/G.cs"]
    assert dropped(scoped()) == rest
    assert dropped(Config(home=None)) == sorted([*rest, "server/tests/AchTests.cs"])


def test_a_merge_fix_may_edit_the_newly_failing_test_unless_every_card_may(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "t.py").write_text("x")
    st = {"new_failures": ["tests/t.py::a"]}
    assert mergegate.failing_files(Config(home=None), tmp_path, st) == ["tests/t.py"]
    assert mergegate.failing_files(Config(home=None, merge={"test_scope": ["tests/**"]}), tmp_path, st) == []

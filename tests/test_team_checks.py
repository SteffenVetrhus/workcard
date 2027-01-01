"""Team checks: `[defaults] checks` are run for every card that touches matching paths (issue 4).

A team could refuse a check and regenerate files for every card, but could not require a check of the cards that
change certain paths. The worker now adds the team's checks to a card's own, decided by the files the commit changed
(by the card's scope before there is a commit), in a card's run and in the merge queue."""
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from workcard import approval, mergeq, planner, studio, teamchecks
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, render_body
from workcard.worker import Worker
from tests.test_safety import offline_worker

PY = sys.executable.replace("\\", "/")
CHECKS = [{"cmd": "pnpm check"},
          {"cmd": "pnpm drives", "timeout_s": 3600, "when": ["apps/**", "packages/**"]},
          {"target": "docs-lint", "when": ["docs/**"]}]


def card(paths, **kw):
    kw.setdefault("acceptance", ["pnpm --filter @app/web test cart"])
    return TaskCard(goal="the cart keeps the delivery address", scope={"paths": paths}, **kw)


def cfg_with(checks=CHECKS, **defaults):
    return NS(defaults={"checks": checks, **defaults})


# -- the setting -----------------------------------------------------------------------------------------------------
def test_entries_are_checks_with_their_when():
    got = teamchecks.entries(cfg_with())
    assert [(a.cmd, a.target, a.timeout_s, a.when) for a in got] == [
        ("pnpm check", None, 900, None), ("pnpm drives", None, 3600, ["apps/**", "packages/**"]), (None, "docs-lint", 900, ["docs/**"])]
    assert teamchecks.entries(cfg_with(["pnpm check"]))[0].cmd == "pnpm check"          # a plain command is an entry too
    assert teamchecks.entries(NS(defaults={})) == [] and teamchecks.entries(NS(defaults=None)) == []


def test_a_malformed_entry_is_refused_not_skipped():
    assert teamchecks.problems(CHECKS) == [] and teamchecks.problems(None) == [] and teamchecks.problems(["make check"]) == []
    assert "must be a list" in teamchecks.problems("pnpm check")[0]
    bad = teamchecks.problems([{"cmd": "pnpm check", "paths": ["apps/**"]}, {"when": ["apps/**"]}, 7,
                               {"cmd": "pnpm drives", "when": "apps/**"}, {"cmd": "pnpm drives", "when": []}])
    assert "#1 has unknown key(s) paths" in bad[0] and "#2:" in bad[1] and "needs `cmd`, `target` or `os`" in bad[1]
    assert "#3 must be a command or a table" in bad[2] and "#4: `when` must be a list of globs" in bad[3] and "#5: `when`" in bad[4]
    # work team edit and work doctor refuse the file (studio.problems), and such an entry never runs half-understood
    assert any("[defaults] checks #1" in p for p in studio.problems({"defaults": {"checks": [{"cmd": "x", "paths": []}]}}))
    assert teamchecks.entries(cfg_with([{"cmd": "pnpm check", "paths": ["apps/**"]}, {"cmd": "pnpm drives"}]))[0].cmd == "pnpm drives"


# -- which checks a card gets ----------------------------------------------------------------------------------------
def test_before_a_commit_the_cards_scope_decides():
    cmds = lambda c: [a.label for a in teamchecks.for_scope(cfg_with(), c)]
    assert cmds(card(["apps/web/src/cart/**"])) == ["pnpm check", "pnpm drives"]
    assert cmds(card(["docs/guide/**"])) == ["pnpm check", "target docs-lint"]
    assert cmds(card(["**"])) == ["pnpm check", "pnpm drives", "target docs-lint"]           # it may touch anything
    assert cmds(card(["tools/release.py"])) == ["pnpm check"]


def test_once_there_is_a_commit_the_files_it_changed_decide():
    cmds = lambda c, changed: [a.label for a in teamchecks.for_changes(cfg_with(), c, changed)]
    wide = card(["**"])
    assert cmds(wide, ["docs/guide/cart.md"]) == ["pnpm check", "target docs-lint"]          # docs only: no browser suite
    assert cmds(wide, ["apps/web/src/cart/address.ts", "README.md"]) == ["pnpm check", "pnpm drives"]
    assert cmds(card(["docs/**"]), ["packages/ui/button.tsx"]) == ["pnpm check", "pnpm drives"]   # it left its scope
    assert cmds(wide, []) == ["pnpm check"]


def test_jobs_and_baseline_runs_get_none():
    job = TaskCard(type="job", goal="render the marsh turntable", job={"runner": "shell", "args": {"cmd": "make render"}})
    assert teamchecks.for_scope(cfg_with(), job) == [] and teamchecks.for_changes(cfg_with(), job, ["apps/x"]) == []
    assert teamchecks.for_scope(cfg_with(), card(["apps/**"], baseline=True)) == []


# -- the worker ------------------------------------------------------------------------------------------------------
def worker(tmp_path, checks=CHECKS, **defaults):
    w, _ = offline_worker(tmp_path)
    w.cfg.defaults = {**w.cfg.defaults, "checks": checks, "targets": {"posix": "make {target}", "windows": "make {target}"},
                      **defaults}
    return w


def test_the_teams_checks_follow_the_cards_own_and_one_it_already_has_runs_once(tmp_path):
    w = worker(tmp_path)
    c = card(["apps/web/src/cart/**"], acceptance=["pnpm --filter @app/web test cart", "pnpm check"])
    checks, missing = w.resolve_checks(c)
    assert [a.cmd for a in checks] == ["pnpm --filter @app/web test cart", "pnpm check", "pnpm drives"] and missing == []
    assert checks[-1].timeout_s == 3600
    assert w.team_commands(c) == {"pnpm drives"}                                   # `pnpm check` is the card's own
    by_changes, _ = w.resolve_checks(c, changed=["docs/a.md"])
    assert [a.cmd for a in by_changes] == ["pnpm --filter @app/web test cart", "pnpm check", "make docs-lint"]


def test_the_agent_is_told_which_checks_are_the_teams(tmp_path):
    w = worker(tmp_path)
    eff = w.effective_card(card(["apps/web/src/cart/**"]))
    assert [a["cmd"] for a in eff["acceptance"]] == ["pnpm --filter @app/web test cart", "pnpm check", "pnpm drives"]
    assert eff["team_checks"] == ["pnpm check", "pnpm drives"]
    from workcard.adapters.claude import ClaudeAdapter
    assert "Bash(pnpm drives)" in ClaudeAdapter.allowed_tools(eff)                 # so it may run them itself
    assert "team_checks" not in worker(tmp_path / "none", checks=[]).effective_card(card(["apps/**"]))


def test_a_machine_without_a_command_for_a_team_check_does_not_take_the_card(tmp_path):
    w = worker(tmp_path, targets={"windows": "build.ps1 {target}"} if sys.platform != "win32" else {"posix": "make {target}"})
    assert w.match(card(["docs/**"]), {}) is None and "docs-lint" in w._match_reason
    assert w.match(card(["apps/**"]), {}) == ("fake", "agent")


# -- what a person sees ----------------------------------------------------------------------------------------------
def test_lint_and_approve_name_the_team_checks_for_the_cards_scope(tmp_path, monkeypatch, capsys):
    c = card(["apps/web/src/cart/**"])
    assert teamchecks.lines(cfg_with(), c) == ["team check: pnpm check (every card)",
                                               "team check: pnpm drives (when it changes apps/**, packages/**)"]
    runs = planner.what_runs(c, cfg_with())
    assert runs.index("check: pnpm --filter @app/web test cart") < runs.index("team check: pnpm check (every card)") \
        < runs.index("may change: apps/web/src/cart/**")
    assert not any("team check" in line for line in planner.what_runs(c))             # without settings: the card alone
    from workcard import cli
    w = worker(tmp_path)
    q = FileQueue(w.cfg.queue_path)
    n = q.create("acme/app", "cart", render_body(c), ["fm:proposed"])
    monkeypatch.setattr(cli, "_ctx", lambda: (w.cfg, q, w.control))
    monkeypatch.setattr(cli, "_milestone_warnings", lambda a, card: [])
    cli.cmd_task_lint(NS(file=None, target=f"acme/app#{n}", fix=False))
    out = capsys.readouterr().out
    assert "team check: pnpm drives (when it changes apps/**, packages/**)" in out and out.startswith("OK: agent size S")


# -- end to end (real git) -------------------------------------------------------------------------------------------
def mark(env, name, fail=False):
    return (f'"{PY}" -c "import sys; open(r\'{(env.tmp / name).as_posix()}\', \'a\').write(\'x\'); sys.exit({1 if fail else 0})"')


def run_card(env, goal, paths, checks, merge=False):
    cfg = env["make_cfg"]("lap1")
    cfg.defaults = {**cfg.defaults, "checks": checks}
    if merge:
        cfg.merge = {"queue": True}
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    c = TaskCard(goal=goal, scope={"paths": paths}, publish="push", acceptance=[mark(env, "own.txt")])
    n = w.queue.create("acme/app", goal, render_body(c), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    key = f"acme/app#{n}"
    return w, key, w.control.task(key), w.control.task_run(key)[2]


@pytest.mark.slow
def test_a_card_that_changes_matching_files_must_pass_the_teams_check(env):
    checks = [{"cmd": mark(env, "drives.txt", fail=True), "when": ["apps/**"]}, {"cmd": mark(env, "docs.txt"), "when": ["docs/**"]}]
    w, key, rec, result = run_card(env, "write apps/web/cart.txt", ["**"], checks)
    assert rec["state"] == "blocked", rec                                           # the card's text never named the check
    assert (env.tmp / "own.txt").exists() and (env.tmp / "drives.txt").exists() and not (env.tmp / "docs.txt").exists()
    team = [st for st in result["stages"] if st.get("source") == "team"]
    assert len(team) == 1 and team[0]["status"] == "failed" and rec["failed_checks"] == [team[0]["cmd"]]
    assert [st.get("source") for st in result["stages"]] == [None, "team"]         # after the card's own


@pytest.mark.slow
def test_a_docs_only_change_skips_it_even_with_a_wide_scope(env):
    checks = [{"cmd": mark(env, "drives.txt", fail=True), "when": ["apps/**"]}, {"cmd": mark(env, "every.txt")}]
    w, key, rec, result = run_card(env, "write docs/cart.md", ["**"], checks)
    assert rec["state"] == "verified", rec
    assert not (env.tmp / "drives.txt").exists() and (env.tmp / "every.txt").read_text() == "x"
    assert [st.get("source") for st in result["stages"]] == [None, "team"]


@pytest.mark.slow
def test_the_merge_queue_runs_the_teams_checks_for_the_files_the_commit_changes(env):
    checks = [{"cmd": mark(env, "drives.txt"), "when": ["apps/**"]}, {"cmd": mark(env, "docs.txt"), "when": ["docs/**"]}]
    w, key, rec, result = run_card(env, "write apps/web/cart.txt", ["apps/**"], checks, merge=True)
    assert rec["state"] == "verified" and (env.tmp / "drives.txt").read_text() == "x"
    ok, msg = w.control.accept(key, rec["verified"]["sha"], "me")
    assert ok, msg
    mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task(key)["state"] == "merged", w.control.task(key)
    assert (env.tmp / "drives.txt").read_text() == "xx" and not (env.tmp / "docs.txt").exists()   # once more, on the merged result


# -- a moved file, and a name git quotes (2027-01-01) ------------------------------------------------------------------
@pytest.fixture
def moved(tmp_path):
    """A merge whose incoming side moved apps/cart.txt out of apps/ and changed docs/blå.md, as the merge queue has it."""
    from tests.conftest import git
    repo = tmp_path / "clone"
    (repo / "apps").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "lib").mkdir()
    ids = ("-c", "user.name=t", "-c", "user.email=t@t")
    git("init", "-q", "-b", "main", cwd=repo)

    def commit(msg):
        git("add", "-A", cwd=repo)
        git(*ids, "commit", "-q", "-m", msg, cwd=repo)
    (repo / "apps" / "cart.txt").write_text("line\n" * 50)
    (repo / "docs" / "blå.md").write_text("a\n", encoding="utf-8")
    commit("base")
    git("checkout", "-q", "-b", "card", cwd=repo)
    (repo / "apps" / "cart.txt").rename(repo / "lib" / "cart.txt")
    (repo / "docs" / "blå.md").write_text("b\n", encoding="utf-8")
    commit("the card")
    git("checkout", "-q", "main", cwd=repo)
    git(*ids, "merge", "-q", "--no-ff", "--no-edit", "card", cwd=repo)
    return repo


WHENS = [{"cmd": "git --version", "when": ["apps/**"]}, {"cmd": "git status", "when": ["docs/*.md"]}, {"cmd": "false", "when": ["web/**"]}]


def test_the_merge_queue_sees_where_a_file_was_moved_from_and_every_name(tmp_path, moved):
    w = worker(tmp_path, WHENS)
    c = TaskCard(goal="move the cart out of the app", scope={"paths": ["**"]}, acceptance=["git log -1"])
    stages = mergeq.MergeQueue(w)._check(moved, c, "acme/app")
    assert [st["cmd"] for st in stages] == ["git log -1", "git --version", "git status"]
    assert all(st["status"] == "passed" for st in stages)


def test_the_cards_own_run_sees_the_same_files(tmp_path, moved):
    from workcard import affected
    w = worker(tmp_path, WHENS)
    want = ["apps/cart.txt", "docs/blå.md", "lib/cart.txt"]
    assert affected.changed_paths(w._git, moved, "HEAD^1", "HEAD") == want
    assert affected.changed_paths(w._git, moved, "nope", "HEAD") is None           # git cannot tell: the scope decides
    assert sorted(w._touched(moved, "HEAD^1")) == want                             # which generate steps run
    from tests.conftest import git
    git("mv", "lib/cart.txt", "lib/kurv å.txt", cwd=moved)                         # staged, not committed
    (moved / "docs" / "ny ø.md").write_text("n\n", encoding="utf-8")
    assert set(w._touched(moved, "HEAD^1")) >= {"lib/cart.txt", "lib/kurv å.txt", "docs/ny ø.md"}

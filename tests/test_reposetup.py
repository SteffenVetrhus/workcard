"""`setup` under [[repos]]: what a fresh checkout needs before a run, a review or a merge uses it (reposetup.py)."""
import json
import sys
import threading
import tomllib

import pytest

from workcard import approval, config, mergeq, reposetup, studio
from workcard.config import Config, RepoCfg
from workcard.queue import FileQueue
from workcard.setup import found_installs, repos_block
from workcard.taskspec import TaskCard, render_body
from workcard.util import ProcessScope, run as run_cmd
from workcard.worker import Worker
from tests.conftest import git
from tests.test_merge_queue import check, push_to_main

PY = sys.executable.replace("\\", "/")


def py(code):
    return f'"{PY}" -c "{code}"'


INSTALL = py("import pathlib; p=pathlib.Path('deps'); p.mkdir(exist_ok=True); (p/'lib.txt').write_text('1')")


# -- the setting --------------------------------------------------------------------------------------------------------
def test_steps_take_a_command_or_a_table(tmp_path):
    cfg = Config(home=tmp_path, repos=[RepoCfg("acme/app", setup=["npm ci", {"cmd": "make deps", "timeout_s": 60}])])
    assert [(a.cmd, a.timeout_s) for a in reposetup.steps(cfg, "acme/app")] == [("npm ci", 900), ("make deps", 60)]
    assert reposetup.steps(cfg, "acme/other") == []


@pytest.mark.parametrize("value,said", [("npm ci", "must be a list"), ([{"cmd": "x", "when": ["a"]}], "unknown key(s) when"),
                                        ([{}], "needs `cmd`"), ([""], "a step is a command")])
def test_a_bad_setting_is_refused_and_named(value, said):
    (bad,) = reposetup.problems({"repos": [{"name": "acme/app", "setup": value}]})
    assert "acme/app" in bad and said in bad
    assert any(said in p for p in studio.problems({"repos": [{"name": "acme/app", "setup": value}]}))


def test_a_machines_own_repo_list_keeps_the_teams_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    team = {"repos": [{"name": "acme/app", "setup": ["npm ci"]}, {"name": "acme/b", "setup": ["make"]}]}
    (tmp_path / "worker.toml").write_text('[[repos]]\nname = "Acme/App"\nurl = "/srv/app"\n[[repos]]\nname = "acme/b"\nsetup = []\n')
    cfg = config.load(team=team)
    assert cfg.repos[0].setup == ["npm ci"] and cfg.repo("acme/b").setup == [] and not cfg.warnings


def test_work_setup_writes_the_install_command_of_the_checkout_it_runs_in(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    git("init", "-q", cwd=app)
    git("remote", "add", "origin", "https://github.com/acme/app.git", cwd=app)
    assert found_installs(["acme/app"], app) == {}
    (app / "package-lock.json").write_text("{}")
    assert found_installs(["acme/other", "acme/app"], app) == {"acme/app": "npm ci"}
    got = tomllib.loads(repos_block(["acme/app", "acme/other"], {"acme/app": "npm ci"}))["repos"]
    assert got == [{"name": "acme/app", "base": "main", "setup": ["npm ci"]}, {"name": "acme/other", "base": "main"}]


# -- running it ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git("init", "-q", "-b", "main", cwd=r)
    (r / ".gitignore").write_text("deps/\n")
    (r / "app.lock").write_text("v1\n")
    git("add", "-A", cwd=r)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base", cwd=r)
    return r


def go(repo, *cmds, log=lambda m: None):
    import os
    return reposetup.run([reposetup._step(c) for c in cmds], repo, dict(os.environ),
                         lambda wt, *a: run_cmd(["git", *a], cwd=wt), lambda s: s, ProcessScope(), log)


def status(repo):
    return git("status", "--porcelain", cwd=repo).stdout


def test_ignored_files_stay_and_a_rewritten_tracked_file_is_put_back(repo):
    said = []
    assert go(repo, INSTALL, py("open('app.lock','w').write('v2')"), log=said.append) is None
    assert (repo / "deps" / "lib.txt").exists() and (repo / "app.lock").read_text() == "v1\n" and status(repo) == ""
    assert "app.lock" in said[0]


def test_a_change_that_was_there_before_is_not_put_back(repo):
    (repo / "app.lock").write_text("mine\n")
    assert go(repo, INSTALL) is None
    assert (repo / "app.lock").read_text() == "mine\n"


def test_a_new_file_git_does_not_ignore_fails_and_names_it(repo):
    bad = go(repo, py("import os; os.mkdir('vendor'); open('vendor/x','w').write('1')"))
    assert bad["status"] == "failed" and "vendor/" in bad["tail"] and ".gitignore" in bad["tail"]


def test_a_failing_step_is_the_answer_and_later_steps_do_not_matter(repo):
    bad = go(repo, py("import sys; print('registry down'); sys.exit(3)"), INSTALL)
    assert bad["status"] == "failed" and "registry down" in bad["tail"]
    assert "registry down" in reposetup.reason(bad, "lap1")


# -- a worker -----------------------------------------------------------------------------------------------------------
NEEDS_DEPS = check("os.path.exists('deps/lib.txt')")


def worker(env, setup, **kw):
    c = env["make_cfg"]("lap1", **kw)
    c.repos = [RepoCfg("acme/app", url=env["code"], setup=setup)]
    c.merge = {"queue": True}
    lines = []
    return Worker(c, queue=FileQueue(env["qdir"]), log=lines.append), lines


def run_card(w, title="a"):
    card = TaskCard(goal=f"write the quest file {title}", acceptance=[NEEDS_DEPS], scope={"paths": ["quests/**"]}, publish="push")
    n = w.queue.create("acme/app", title, render_body(card), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    return f"acme/app#{n}", w.control.task(f"acme/app#{n}")


@pytest.mark.slow
def test_a_run_and_a_merge_both_get_the_setup(env):
    push_to_main(env, {".gitignore": "deps/\n"}, "ignore")
    w, lines = worker(env, [INSTALL])
    key, rec = run_card(w)
    assert rec["state"] == "verified", rec
    changed = w.control.task_run(key)[2]
    assert "deps" not in json.dumps(changed.get("changed_files") or [])
    assert w.control.accept(key, rec["verified"]["sha"], "me")[0]
    push_to_main(env, {"docs.md": "x\n"}, "moved")
    out = mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task(key)["state"] == "merged", out


@pytest.mark.slow
def test_a_failed_setup_blocks_as_tooling_and_never_starts_the_agent(env):
    w, lines = worker(env, [py("import sys; print('registry down'); sys.exit(3)")])
    key, rec = run_card(w)
    assert rec["state"] == "blocked" and rec["tooling"]["kind"] == "setup" and "registry down" in rec["blocked_reason"], rec
    assert not rec.get("failures")                                          # not an attempt
    assert any("blocked before the agent started" in c for c in w.queue.comments("acme/app", 1))
    assert w.queue.get("acme/app", 1).state == "blocked"


@pytest.mark.slow
def test_the_merge_queue_blames_the_machine_when_the_base_cannot_be_set_up_either(env):
    push_to_main(env, {".gitignore": "deps/\n"}, "ignore")
    w, lines = worker(env, [INSTALL])
    key, rec = run_card(w)
    assert w.control.accept(key, rec["verified"]["sha"], "me")[0]
    w.cfg.repos[0].setup = [py("import sys; sys.exit(3)")]
    (line,) = mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert "fails on main as well" in line and rec["state"] == "accepted" and not rec.get("merge_failure")
    assert mergeq.MergeQueue(w).run("acme/app") == []                       # left alone for a while, by the next pass too
    w._setup_held.clear()
    w.cfg.repos[0].setup = [INSTALL]
    mergeq.MergeQueue(w).run("acme/app")
    assert w.control.task(key)["state"] == "merged"


@pytest.mark.slow
def test_a_setup_only_the_merged_result_breaks_is_the_cards_failure(env):
    push_to_main(env, {".gitignore": "deps/\n"}, "ignore")
    w, lines = worker(env, [INSTALL])
    key, rec = run_card(w)
    assert w.control.accept(key, rec["verified"]["sha"], "me")[0]
    w.cfg.repos[0].setup = [check("not os.path.exists('quests')")]
    mergeq.MergeQueue(w).run("acme/app")
    rec = w.control.task(key)
    assert rec["state"] == "accepted" and rec["merge_failure"]["kind"] == "checks" and not w._setup_held

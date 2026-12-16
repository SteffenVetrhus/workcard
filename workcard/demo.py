"""`work demo`: the whole Workcard flow in a throwaway sandbox, in about a minute.

Local git repos stand in for GitHub, a directory stands in for issues, and a stand-in agent does
the "work", so it costs no tokens and touches neither GitHub nor your config. Useful to learn the
flow and to check that a new machine (git, Python, process handling) works.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

from . import planner, ui
from .accept import accept
from .config import Config, RepoCfg
from .control import ControlRepo
from .queue import FileQueue
from .taskspec import TaskCard, render_body
from .util import run

REPO = "demo/ashen-marsh"


def _check(path: str) -> str:
    py = sys.executable.replace("\\", "/")
    return f'"{py}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"'


def _leaf(title: str, path: str, after: list[int] | None = None) -> dict:
    return {"title": title, "goal": f"write {path}", "size": "S", "scope": {"paths": [path]},
            "acceptance": [_check(path)], "depends_on_local": after or []}


BREAKDOWN = [
    _leaf("Zone validator (spawn points on navmesh)", "zone/validator.txt"),
    _leaf("Quest: The Drowned Lantern", "quests/lantern.txt", [0]),
    _leaf("Quest: The Bog Witch", "quests/witch.txt", [0]),
]


def _bare(path: Path, seed: bool) -> str:
    run(["git", "init", "-q", "--bare", "-b", "main", str(path)])
    if seed:
        work = path.with_name(path.name + "-seed")
        run(["git", "clone", "-q", str(path), str(work)])
        (work / "README.md").write_text("# Ashen Marsh (demo)\n", encoding="utf-8")
        ident = ["-c", "user.name=demo", "-c", "user.email=demo@example.invalid"]
        run(["git", *ident, "add", "-A"], cwd=work)
        run(["git", *ident, "commit", "-q", "-m", "seed"], cwd=work)
        run(["git", "push", "-q", "origin", "HEAD:main"], cwd=work)
    return str(path)


def run_demo(keep: bool = False, say=print) -> dict:
    if say is print:
        ui.banner("demo")
        say = lambda text: print(ui.narrate(text))
    from .worker import Worker
    t0 = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="workcard-demo-"))
    say(f"Workcard demo in {tmp}\n(stand-in agent, local repos: no tokens, nothing sent to GitHub)\n")
    cfg = Config(home=tmp / "laptop", host="demo-laptop", vendors=["demo"], reviewers=["you"],
                 adapters={"demo": {"kind": "generic", "command": sys.executable,
                                    "args": [str(Path(__file__).with_name("demo_agent.py"))]}},
                 control_url=_bare(tmp / "control.git", False), queue_backend="file",
                 queue_path=str(tmp / "issues"), repos=[RepoCfg(REPO, url=_bare(tmp / "game.git", True))],
                 poll_seconds=0, max_cpu_percent=101, min_free_ram_gb=0, keep_failed_worktrees=False)
    q, ctl = FileQueue(cfg.queue_path), ControlRepo(cfg)
    worker = Worker(cfg, queue=q, control=ctl, log=lambda m: None)

    def board():
        for line in planner.tree_lines(q, REPO, epic):
            say(f"     {line}")

    say("1. You describe the work as an epic (in the app: /work-breakdown ...)")
    epic = q.create(REPO, "Ashen Marsh zone", render_body(TaskCard(goal="ship the Ashen Marsh zone, level 30-35",
                                                                   size="epic")), ["fm:proposed"])
    say("2. An agent breaks it into small tasks, each with a check that proves it is done")
    planner.file_plan(q, REPO, epic, BREAKDOWN)
    board()
    say("3. You review and approve the plan (work approve)")
    planner.approve(q, REPO, epic, ctl, "you@demo")
    def accept_all(numbers):
        for n in numbers:
            key = f"{REPO}#{n}"
            sha = ctl.task(key)["verified"]["sha"]
            ok, msg = accept(cfg, q, ctl, key, sha, "you")
            say(f"     work accept {key} --sha {sha[:12]}  -> {'accepted, tagged fm/accepted/' + str(n) if ok else msg}")

    say("4. Workers pick up what is unblocked: only the validator, the quests wait for it")
    worker.serve(once=True)
    board()
    validator = planner.descendants(q.list(REPO), epic)[0].number
    say("5. Its checks passed on an exact commit (verified, draft PR). You accept that exact commit;")
    say("   only then are the quests unblocked, and they run in parallel")
    accept_all([validator])
    worker.serve(once=True)
    board()
    say("6. You accept the quests too; the epic completes itself (merging the PRs stays with you)")
    accept_all([i.number for i in planner.descendants(q.list(REPO), epic) if i.number != validator])
    worker.reconcile_states(REPO, q.list(REPO))
    board()

    say("7. You lock the marsh scene while you light it; a task that needs it waits, nothing else does")
    ctl.lock(REPO, "Assets/Scenes/Marsh*", "you@demo", "lighting pass")
    py = sys.executable.replace("\\", "/")
    perf = (f'"{py}" -c "import json,os; os.makedirs(\'.foreman/artifacts\', exist_ok=True); '
            f'json.dump({{\'frame_ms_p95\': 19.4, \'log_errors\': 0}}, open(\'.foreman/artifacts/metrics.perf.json\', \'w\'))"')
    scene_task = q.create(REPO, "Marsh fog volumes", render_body(TaskCard(
        goal="write Assets/Scenes/MarshFog.txt", acceptance=[_check("Assets/Scenes/MarshFog.txt")],
        scope={"paths": ["Assets/Scenes/Marsh*"]})), ["fm:proposed"])
    playtest = q.create(REPO, "Playtest Ashen Marsh", render_body(TaskCard(
        type="job", goal="the marsh route stays within 16.6 ms p95 frame time",
        job={"runner": "shell", "args": {"cmd": perf}}, metrics={"frame_ms_p95": "<= 16.6", "log_errors": "<= 0"},
        series="playtest-ashen-marsh")), ["fm:proposed"])
    for n in (scene_task, playtest):
        planner.approve(q, REPO, n, ctl, "you@demo")
    say("8. A nightly playtest reports its frame time; the budget is a quality gate")
    worker.serve(once=True)
    say(f"     #{scene_task} {q.get(REPO, scene_task).state}: waiting for your lock on Assets/Scenes/Marsh*")
    gate = next(c for c in q.comments(REPO, playtest) if "quality gate" in c)
    say(f"     #{playtest} {q.get(REPO, playtest).state}: frame_ms_p95 19.4 against a budget of 16.6 "
        f"({'recorded as a FAIL' if 'FAIL' in gate else 'unexpected'}), kept as a trend for the dashboard")
    ctl.unlock(REPO, None, "you@demo")

    prs = json.loads((Path(cfg.queue_path) / REPO.replace("/", "__") / "prs.json").read_text())
    ctl.refresh()
    results = ctl.results()
    seconds = round(time.monotonic() - t0)
    say(f"\n{len(prs)} pull requests opened, {sum(r['ok'] for r in results)}/{len(results)} runs passed "
        f"their checks, every run recorded in the control repo ({seconds}s).")
    say("Repeatable work like quests or creatures needs no planning at all: work recipe list")
    say("Look around: work demo --keep, then point work dashboard at it. Next: work setup, then /work-breakdown in the apps.")
    summary = {"states": {i.number: i.state for i in q.list(REPO)}, "prs": len(prs), "seconds": seconds, "dir": str(tmp),
               "locked_waiting": q.get(REPO, scene_task).state, "playtest": q.get(REPO, playtest).state}
    if not keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return summary

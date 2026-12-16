"""`work demo milestone`: approve a UI milestone once, then get a playable build.

Two "laptops" (two workers with their own homes) share one control repo, one issue queue and one
code repo, all local. A stand-in agent does the work, so it costs no tokens and touches neither GitHub
nor your config. The scenario, with the evidence each step produced:

  1. one milestone approval releases four cards: two screens, an integrator and a packaging job
  2. the two screens are built independently, one on each laptop
  3. the integrator starts from the exact commits of both, merged, without anyone releasing it
  4. its check fails (a real defect); the failure is kept, a correction runs and the checks re-run
  5. the packaging job builds the verified candidate; the build is handed off with an alert
  6. one screen is revised upstream: the build and its evidence go stale, and are rebuilt
  7. the first thing left to review is the new playable build
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

from . import mandate, ui
from .config import Config, RepoCfg
from .control import ControlRepo
from .dashboard import build_state
from .demo import _bare, _check
from .notify import Notifier
from .queue import FileQueue
from .taskspec import TaskCard, render_body

REPO = "demo/northwind"
MILESTONE = "Character Select"
SCREEN_A, SCREEN_B, INTEGRATOR, PACKAGE = (f"{REPO}#{n}" for n in (1, 2, 3, 4))
UI = Path(__file__).with_name("demo_ui.py")


def run_milestone_demo(keep: bool = False, say=print) -> dict:
    if say is print:
        ui.banner("milestone demo")
        say = lambda text: print(ui.narrate(text))
    from .worker import Worker
    t0 = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="workcard-milestone-demo-"))
    say(f"Milestone demo in {tmp}\n(stand-in agent, local repos: no tokens, nothing sent to GitHub)\n")
    control_url, game_url, issues = _bare(tmp / "control.git", False), _bare(tmp / "game.git", True), tmp / "issues"
    py = sys.executable.replace("\\", "/")

    def laptop(name: str) -> Config:
        return Config(home=tmp / name, host=name, vendors=["demo"], reviewers=["you"],
                      adapters={"demo": {"kind": "generic", "command": sys.executable, "args": [str(UI), "agent"]}},
                      control_url=control_url, queue_backend="file", queue_path=str(issues),
                      repos=[RepoCfg(REPO, url=game_url)], poll_seconds=0, max_cpu_percent=101, min_free_ram_gb=0,
                      keep_failed_worktrees=False, slots={"agent": 1, "job": 1, "cpu_heavy": 1, "gpu": 1},
                      artifacts={"store": "lan", "path": str(tmp / "artifacts")})

    cfgs = {name: laptop(name) for name in ("laptop-1", "laptop-2")}
    q = FileQueue(str(issues))
    ctls = {name: ControlRepo(c) for name, c in cfgs.items()}
    workers = [Worker(c, queue=q, control=ctls[name], log=lambda m: None) for name, c in cfgs.items()]
    cfg, ctl = cfgs["laptop-1"], ctls["laptop-1"]
    evidence: dict = {"dir": str(tmp)}

    def refresh():
        for c in ctls.values():
            c.refresh()
        return ctl

    def task(key: str) -> dict:
        return refresh().task(key)

    def results(key: str) -> list[dict]:
        return sorted((r for r in refresh().results() if r.get("key") == key), key=lambda r: r["run_id"])

    def pump(done, what: str, limit: int = 12) -> int:
        """Alternate the two laptops, one pass each, until `done()` holds."""
        for n in range(limit):
            workers[n % 2].serve(once=True)
            if done():
                return n + 1
        raise RuntimeError(f"gave up waiting for: {what}")

    def state_of() -> dict:
        return build_state(cfg, q, refresh())

    def milestone_row(st: dict) -> dict:
        return next(m for m in st["production"]["milestones"] if m["name"] == MILESTONE)

    # -- 1. one approval
    say("1. You write four cards and approve the milestone once")
    card = lambda **kw: TaskCard(milestone=MILESTONE, **kw)
    make = lambda title, c: q.create(REPO, title, render_body(c), ["fm:proposed"])
    make("Character select screen", card(goal="write ui/character_select.txt", scope={"paths": ["ui/character_select.txt"]},
                                         acceptance=[_check("ui/character_select.txt")]))
    make("Settings screen", card(goal="write ui/settings.txt", scope={"paths": ["ui/settings.txt"]},
                                 acceptance=[_check("ui/settings.txt")]))
    make("Integrate the UI", card(goal="integrate the screens into one candidate", integrates=[1, 2], scope={"paths": ["ui/**"]},
                                  acceptance=[f'"{py}" "{UI}" check']))
    make("Package the build", card(type="job", goal="package the playable build", build_on=3,
                                   job={"runner": "shell", "args": {"cmd": f'"{py}" "{UI}" package'}}))
    out = mandate.approve(q, ctl, cfg, MILESTONE, "you@demo", max_attempts=4, max_usd=25.0,
                          criteria=["Mail does not steal focus", "Both screens are reachable"],
                          launch="Open the packaged build and sign in with the test account",
                          walkthrough=["Sign in", "Create a character", "Select the character", "Open Settings"])
    say(f"     work mandate approve: {len(out['mandate']['cards'])} cards pinned, limits "
        f"{out['mandate']['policy']['max_attempts']} attempts each and ${out['mandate']['policy']['max_usd']:g}")
    evidence["released"] = out["released"]

    # -- 2. two laptops, independent changes
    say("2. Two laptops each take one screen; the integrator and the build wait for them")
    workers[0].serve(once=True)
    workers[1].serve(once=True)
    first = {k: results(k)[0] for k in (SCREEN_A, SCREEN_B)}
    evidence["hosts"] = {k: r["host"] for k, r in first.items()}
    evidence["screens_verified"] = [task(k)["state"] for k in (SCREEN_A, SCREEN_B)]
    for k, r in first.items():
        say(f"     {k}: {r['host']} verified {r['tested_sha'][:12]}")
    screen_shas = {k: r["tested_sha"] for k, r in first.items()}

    # -- 3 & 4. the integrator picks up exact revisions, fails a real check, is corrected
    say("3. The integrator starts by itself, from those two exact commits merged together")
    say("4. Its check finds a defect; the failure is kept and a correction runs, then the checks re-run")
    pump(lambda: task(INTEGRATOR)["state"] == "verified", "the integrator to verify")
    rec = task(INTEGRATOR)
    evidence["integrator_inputs"] = {k: v["sha"] for k, v in rec["inputs"].items()}
    evidence["pinned_exactly"] = evidence["integrator_inputs"] == screen_shas
    evidence["failures"] = rec["failures"]
    evidence["integrator_generations"] = rec["generation"]
    evidence["retried_by"] = rec.get("retried_by")
    f = rec["failures"][0]
    pins = ", ".join(f"#{k.split('#')[1]}@{v[:8]}" for k, v in evidence["integrator_inputs"].items())
    say(f"     built on {pins}; generation 1 failed its check: {f['failing'][0]['tail'].strip().splitlines()[-1]}")
    say(f"     retried by {rec['retried_by']}: generation {rec['generation']} verified {rec['verified']['sha'][:12]}")

    # -- 5. the build and the handoff
    say("5. The packaging job builds that exact candidate; Workcard hands it over")
    pump(lambda: len(refresh().handoffs()) >= 1, "the first handoff")
    first_handoff = refresh().handoffs()[0]
    evidence["first_handoff"] = first_handoff
    evidence["alert"] = Notifier.build_text(first_handoff)
    say(f"     playable build at {first_handoff['sha'][:12]}: {', '.join(Path(a).name for a in first_handoff['artifacts'])}")

    # -- 6. an upstream revision changes: evidence goes stale, then is rebuilt
    say("6. You send one screen back for a revision; the build and its evidence go stale")
    refresh().set_task_state(SCREEN_A, "ready", expect=("verified",), reason="owner asked for a revision")
    q.set_state(REPO, 1, "ready")
    workers[1].serve(once=True)
    st = state_of()
    row, tasks = milestone_row(st), {t["key"]: t for t in st["tasks"]}
    evidence["stale"] = {"upstream": [s["key"] for s in row["candidate"]["stale"]], "playable": row["candidate"]["playable"],
                         "handoff_current": row["handoff"]["current"], "integrator_next": tasks[INTEGRATOR]["next"],
                         "integrator_checks_gate": next(g["status"] for g in tasks[INTEGRATOR]["gates"] if g["gate"] == "Automated checks")}
    say(f"     candidate stale on {evidence['stale']['upstream']}; playable={row['candidate']['playable']}; "
        f"the earlier build is no longer current")
    pump(lambda: len(refresh().handoffs()) >= 2, "the rebuilt handoff")
    second_handoff = refresh().handoffs()[-1]
    evidence["second_handoff"] = second_handoff
    evidence["rebuilt_on"] = task(INTEGRATOR)["inputs"][SCREEN_A]["sha"]
    say(f"     rebuilt automatically on the new revision: build {second_handoff['sha'][:12]}")

    # -- 7. what is left for you
    st = state_of()
    row, needs = milestone_row(st), st["needs_you"]
    evidence["needs_you"] = {"build": needs["build"], "review_count": needs["review_count"], "blocked": len(needs["blocked"]),
                             "mandate_limits": len(needs["mandate"])}
    evidence["owner_of_head"] = {t["key"]: t["owner"] for t in st["tasks"]}[INTEGRATOR]
    evidence["handoff_current"] = row["handoff"]["current"] and row["handoff"]["sha"] == second_handoff["sha"]
    evidence["usd_used"] = row["mandate"]["usd_used"]
    seconds = round(time.monotonic() - t0)
    say(f"7. Left for you: the playable build at {second_handoff['sha'][:12]} "
        f"({needs['review_count']} individual cards to review, {len(needs['blocked'])} blocked, limits hit: "
        f"{len(needs['mandate'])}). Merge and release stay your decision. ({seconds}s)")
    evidence["seconds"] = seconds
    if not keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return evidence

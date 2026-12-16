"""Leads plan a milestone: the director states the goal once, each team's lead breaks down its own part.

    work studio plan "Glass Steps Normal" --goal "A complete three-boss Normal run" --criteria "..." [--teams a,b]

1. A milestone root issue (planned, epic) holds the goal and the acceptance criteria.
2. For each team (in the order of `--teams`, else of team.toml), a part issue under it: the team's slice of
   the goal, scoped to the team's paths, carrying its `team`, `skills` and the milestone.
3. The team's lead splits that part with the normal planner (rules, budgets, size limits), with the team's
   mission and skills in the brief and the titles and numbers of what earlier teams planned, so a content
   task can depend on an engine task (`depends_on: [N]`). A lead with nothing to do for this goal answers
   `[]` and its part is closed as not needed.
4. Every task is `proposed`: nothing runs until the director approves (`work mandate approve "<milestone>"`,
   or `work approve` on the root).

A lead that fails (no answer, invalid plan) is reported and its part is left for the director; the others
still plan. Teams without a lead are skipped, with a note.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import planner, studio
from .taskspec import CardError, TaskCard, render_body


def _skills_summary(cwd, names: list[str]) -> str:
    out = []
    for n in names:
        p = Path(cwd or ".") / ".claude" / "skills" / n / "SKILL.md"
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            out.append(f"- {n} (not found in this checkout)")
            continue
        out.append(f"### Skill: {n}\n\n{text[:12000]}")
    return "\n\n".join(out)


def part_notes(cfg, team: studio.Team, milestone: str, goal: str, criteria: list[str], earlier: list[str], cwd) -> str:
    st = studio.studio(cfg)
    lines = [f"You are the lead of the {team.name} team{(' at ' + st['name']) if st.get('name') else ''}, planning "
             f"your team's part of the milestone **{milestone}**.",
             f"Milestone goal (the director's words): {goal}"]
    if criteria:
        lines += ["Acceptance criteria for the whole milestone:"] + [f"- {c}" for c in criteria]
    if team.mission:
        lines.append(f"Your team's mission: {team.mission}")
    lines += [f"Your team's area (keep every task's scope inside it): {', '.join(team.paths) or '(not set)'}",
              "Plan only your team's part. Other teams plan theirs. If the goal needs nothing from your team, "
              "answer with an empty JSON array `[]`.",
              "Where your task needs another team's task first, add its issue number to that task's `depends_on`."]
    if earlier:
        lines += ["", "Already planned by other teams:"] + earlier
    skills = _skills_summary(cwd, team.skills)
    if skills:
        lines += ["", "Your team's skills (each task you plan should follow them):", skills]
    return "\n".join(lines)


def plan_milestone(cfg, queue, control, repo: str, milestone: str, goal: str, criteria: list[str] | None = None,
                   teams: list[str] | None = None, cwd=None, answers: dict | None = None, log=print) -> dict:
    """Returns {"root": key, "teams": {team_id: {"part": key, "tasks": n, "error": str}}}.
    `answers` ({team_id: JSON text}) replaces the leads' agents (offline use and tests)."""
    all_teams = studio.teams(cfg)
    order = [t for t in (teams or list(all_teams)) if t in all_teams]
    unknown = [t for t in teams or [] if t not in all_teams]
    if unknown:
        raise CardError(f"unknown team(s): {', '.join(unknown)} (known: {', '.join(all_teams)})")
    criteria = criteria or []
    root_card = TaskCard(goal=f"{milestone}: {goal}"[:400], size="epic", milestone=milestone, scope={"paths": ["**"]})
    root_notes = f"Milestone **{milestone}**, planned by the studio's team leads.\n\nGoal: {goal}" + \
        ("\n\nAcceptance criteria:\n" + "\n".join(f"- {c}" for c in criteria) if criteria else "")
    root = queue.create(repo, f"Milestone: {milestone}", render_body(root_card, root_notes), ["fm:planned"])
    out = {"root": f"{repo}#{root}", "teams": {}}
    earlier: list[str] = []
    for tid in order:
        team = all_teams[tid]
        info = out["teams"][tid] = {"part": None, "tasks": 0, "error": ""}
        if not team.lead and not (answers and tid in answers):
            info["error"] = "no lead: plan this team's part yourself"
            log(f"{team.name}: skipped ({info['error']})")
            continue
        card = TaskCard(goal=f"{team.name} part of {milestone}: {goal}"[:400], size="epic", milestone=milestone,
                        team=tid, skills=list(team.skills), parent=root,
                        scope={"paths": [p for p in team.paths] or ["**"]})
        notes = part_notes(cfg, team, milestone, goal, criteria, earlier, cwd)
        n = queue.create(repo, f"{milestone}: {team.name}", render_body(card, notes), ["fm:proposed"])
        info["part"] = f"{repo}#{n}"
        ask = (lambda prompt, _t=tid: answers[_t]) if answers and tid in answers else None
        try:
            if ask and json.loads(answers[tid] or "[]") == []:
                raise _NothingToDo()
            nodes = planner.plan(cfg, queue, control, repo, n, vendor=team.lead or None, cwd=cwd, recursive=True, ask=ask)
        except _NothingToDo:
            queue.set_state(repo, n, "cancelled")
            queue.comment(repo, n, f"Workcard: the {team.name} lead found nothing for this team in {milestone}.")
            info["error"] = "nothing to do"
            continue
        except (CardError, ValueError, Exception) as e:
            text = str(e)
            if "non-empty list" in text:                 # the lead answered [] itself
                queue.set_state(repo, n, "cancelled")
                queue.comment(repo, n, f"Workcard: the {team.name} lead found nothing for this team in {milestone}.")
                info["error"] = "nothing to do"
                continue
            info["error"] = f"the lead's plan was not usable: {text[:300]}"
            queue.comment(repo, n, f"Workcard: the {team.name} lead could not plan this part ({text[:500]}). "
                                   f"Plan it yourself with `work plan {repo}#{n}` or `work plan --from-file`.")
            log(f"{team.name}: {info['error']}")
            continue
        leaves = [x for x in planner._walk(nodes) if not x.children]
        info["tasks"] = len(leaves)
        outside = [x for x in leaves if team.paths and not all(studio.match_any(p, team.paths) or
                                                                studio.scopes_overlap([p], team.paths)
                                                                for p in x.card.scope.paths)]
        if outside:
            queue.comment(repo, n, "Workcard: these tasks reach outside the team's area, so their results will come to "
                                   "the director: " + ", ".join(f"#{x.number}" for x in outside))
        earlier += [f"- #{x.number} ({team.name}) {x.title}" for x in leaves]
        log(f"{team.name}: {len(leaves)} task(s) under {info['part']}")
    queue.comment(repo, root, "Workcard: the team leads planned this milestone (nothing runs yet):\n\n"
                  + "\n".join(f"- **{all_teams[t].name}**: " + (f"{i['tasks']} task(s) under {i['part']}" if not i["error"]
                                                                else i["error"]) for t, i in out["teams"].items())
                  + f"\n\nReview with `work tree {repo}#{root}`; release with `work mandate approve \"{milestone}\"` "
                    f"or `work approve {repo}#{root}`.")
    return out


class _NothingToDo(Exception):
    pass

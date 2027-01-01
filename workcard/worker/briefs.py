"""The briefs Workcard hands a review, lead, triage or director session: text built from a card, a run and the studio, with no side effects.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import re
from pathlib import Path

from .. import director, reviewbar, state, studio, verify
from .. import testproof, testscope
from ..util import (match_any, scopes_overlap)
from .common import DIRECTOR_RULES, SKILL_MAX_CHARS


RULES_MAX_CHARS = 6000


def scoped_rules(repo_root: Path, scope_paths: list[str]) -> list[tuple[str, str]]:
    """[(name, text)] of `.claude/rules/*.md` files whose front-matter `paths:` globs touch the scope. A rule with no
    `paths:` applies everywhere and is left to the repo's own entry points, not repeated here."""
    out = []
    for p in sorted((repo_root / ".claude" / "rules").glob("*.md")):
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
        if not m:
            continue
        globs = re.findall(r'^\s*-\s*["\']?([^"\'\n]+?)["\']?\s*$', m.group(1), re.M)
        globs = [g.strip() for g in globs if g.strip()]
        if not globs:
            continue
        hit = any(match_any(s, globs) for s in scope_paths) or scopes_overlap(globs, scope_paths)
        if hit:
            body = text[m.end():].strip()
            out.append((p.stem, body[:RULES_MAX_CHARS] + ("\n[workcard] rule truncated" if len(body) > RULES_MAX_CHARS else "")))
    return out


def _record_file(adapter, path: Path) -> Path | None:
    """The verdict, triage or director file a local session is told to write itself, whatever its vendor. A cloud
    session has no folder here (its final message is parsed instead).
    2026-11-26: only Codex (`can_run_fm = False`) was given the file. Claude and Antigravity had one door, the `work`
    command, and when a permission rule refused it or the shell broke the note's quoting the finished review was
    lost ("claude wrote no verdict": #1707 seven times, #1644 twice three; the Claude director "could not decide" on
    five cards in one day). The file is the one way to record that nothing can refuse, so every vendor gets it."""
    if adapter is None or getattr(adapter, "remote", False):
        return None
    return Path(path).resolve()


def _record_instructions(record_file: Path | None, kind: str) -> str:
    """The brief's lines telling a local session to write the file Workcard reads (2026-11-09: inside Codex's sandbox
    `work` cannot start, so every Codex review "gave no verdict"; 2026-11-26: the same instruction goes to every
    vendor, see `_record_file`). Empty for a session with no folder on this machine (a cloud one)."""
    if record_file is None:
        return ""
    if kind == "director":
        shape = ('{"action": "owner", "note": "..."}', '"action" is one of "amend", "retry", "review-again", "owner" (an '
                 'amend also carries "amend": {"checks": [{"replace": "<exact old cmd>", "with": "<new cmd>"}], '
                 '"scope_add": ["<path>"], "team": "<team id>", "host": ["<host>"]} with only the parts it changes, and a '
                 'review-again carries "role": "<role>")')
    elif kind == "triage":
        shape = ('{"action": "retry", "note": "..."}', '"action" is one of "retry", "split", "escalate", "amend" (an '
                 'amend also carries "amend": {"checks": [{"replace": "<exact old cmd>", "with": "<new cmd>"}], '
                 '"scope_add": ["<path>"]})')
    else:
        shape = ('{"verdict": "pass", "note": "...", "followup_notes": ["file:line: what, and the corrected text"]}',
                 '"verdict" is "pass" or "defect" and "followup_notes" (optional, a pass only) lists the follow-up notes')
    return f"""
- The command can fail without you noticing (a sandbox that cannot start `work`, a permission rule that refuses it, a
  shell that breaks the note's quoting), so also record your decision yourself in the one way that cannot
  be refused: write the file
  `{record_file}`
  containing one JSON object in UTF-8, for example `{shape[0]}`, where {shape[1]} and "note" is
  the same text as the command's note. Workcard reads exactly that file. It is the only file you may write; it lies under
  `.foreman/`, which is not part of the change, so writing it does not void the session. Then still print the
  command line above as your final message."""


def review_prompt(cfg, role: str, vendor: str, team, issue, card, result: dict, diff: str, skills: str,
                  record_file: Path | None = None, bar_file: str = "", correction: dict | None = None) -> str:
    """The brief for a review role Workcard dispatches itself (`[reviews.<role>] vendor = ...`): a fresh-context,
    read-only read of one exact commit, independent of the builder and of the team lead."""
    st = studio.studio(cfg)
    checks = "\n".join(f"- `{x['cmd']}`: {x['status']}" for x in result.get("stages") or []) or "- (none)"
    risk_ = result.get("risk") or {}
    how = reviewbar.correction_section(correction) if correction else """## How to review
- Read the diff against the goal, the repository's rules (CLAUDE.md, AGENTS.md, .claude/rules) and any reviewer
  the repository defines for this kind of work in .claude/agents.
- For every new or changed test, ask what production line it guards and whether the test would fail if that line
  were wrong. You may run the task's checks and read any file; you may not edit, commit, push or open anything.
  A review that changes the worktree is void."""
    return f"""You are the **{role}** reviewer{(' at ' + st['name']) if st.get('name') else ''}: a fresh pair of eyes that
did not build this change and does not lead the {team.name if team else ''} team. Your pass is required before the
team may accept it, so look for what the builder's own checks cannot see.

## The task
{issue.key}: {issue.title}
Goal: {card.goal}
Done when: {card.done_when}

## What Workcard measured on commit {result['tested_sha']}
Risk: {risk_.get('tier')} ({'; '.join(risk_.get('reasons') or [])})
Checks (re-run by the worker on this commit):
{checks}

{how}

{reviewbar.bar_section(bar_file)}

{testscope.reviewer_text(result)}{testproof.reviewer_text(result)}Finish with exactly one command:
  `work verdict pass --note "<one paragraph: what you verified and how>" [--followup-note "file:line: what, and the corrected text"]...`
  `work verdict defect --note "<every defect: what is wrong, specific enough to become the correction task's goal>"`{_record_instructions(record_file, "verdict")}

{skills}

## The change ({result['base_sha'][:12]}..{result['tested_sha'][:12]})
```diff
{diff}
```
"""


def lead_prompt(cfg, team, issue, card, result: dict, diff: str, skills: str, record_file: Path | None = None,
                bar_file: str = "", correction: dict | None = None) -> str:
    """The brief for a team lead's review of one exact commit."""
    st = studio.studio(cfg)
    checks = "\n".join(f"- `{x['cmd']}`: {x['status']}" for x in result.get("stages") or []) or "- (none)"
    risk_ = result.get("risk") or {}
    how = reviewbar.correction_section(correction) if correction else """## How to review
- Judge the diff below against the goal, the skills below, and the repository's own rules (CLAUDE.md,
  AGENTS.md, .claude/rules). If the repository defines a reviewer for this kind of work in .claude/agents
  (for example a class or quest supervisor), apply its checklist.
- You may read any file and run the task's checks. Do not edit, commit, push or open anything: you only
  judge. A review that changes the worktree is void."""
    return f"""You are the lead of the {team.name} team{(' at ' + st['name']) if st.get('name') else ''}.
{('Team mission: ' + team.mission) if team.mission else ''}

You review one verified change before it is accepted in your team's name. If you pass it, it is accepted
without the director looking at it, so judge it as the person answerable for it.

## The task
{issue.key}: {issue.title}
Goal: {card.goal}
Done when: {card.done_when}

## What Workcard measured on commit {result['tested_sha']}
Risk: {risk_.get('tier')} ({'; '.join(risk_.get('reasons') or [])})
Checks (re-run by the worker on this commit):
{checks}

{how}

{reviewbar.bar_section(bar_file)}

{testscope.reviewer_text(result)}{testproof.reviewer_text(result)}Finish with exactly one command:
  `work verdict pass --note "<one paragraph: why it is right>" [--followup-note "file:line: what, and the corrected text"]...`
  `work verdict defect --note "<every defect: what is wrong, specific enough to become the correction task's goal>"`{_record_instructions(record_file, "verdict")}

{skills}

## The change ({result['base_sha'][:12]}..{result['tested_sha'][:12]})
```diff
{diff}
```
"""


def triage_prompt(cfg, team, issue, card, result: dict, rec: dict, diff: str, skills: str, checkpoint: str,
                  retries_left: int, record_file: Path | None = None, amends_left: int = 1) -> str:
    """The brief for a team lead diagnosing one blocked run."""
    from ..taskspec import findings_outside_scope       # 2026-11-27: a correction's findings may name files past its scope
    outside = "".join(f"\nScope warning: {w}. A file inside your team's paths: `work triage amend --add-scope <file>`."
                      for w in findings_outside_scope(card))
    st = studio.studio(cfg)
    fails = _failing_lines(result)
    history = "\n".join(f"- generation {f.get('generation')}: {f.get('reason') or ', '.join(c['cmd'] for c in f.get('failing', []))}"
                        for f in (rec.get("failures") or [])[-5:]) or "- (none recorded)"
    return f"""You are the lead of the {team.name} team{(' at ' + st['name']) if st.get('name') else ''}.
{('Team mission: ' + team.mission) if team.mission else ''}

One of your team's tasks just blocked. Diagnose why, then decide what happens next. Do not fix it yourself:
do not edit, commit or push anything (a triage that changes the worktree is void).

## The task
{issue.key}: {issue.title}
Goal: {card.goal}
Scope: {', '.join(card.scope.paths)}{outside}

## Why it blocked (generation {result.get('generation')})
{rec.get('blocked_reason') or result.get('push_error') or 'its checks failed'}
{chr(10).join(fails) or '(no failing check output)'}

Earlier attempts:
{history}

Last checkpoint from the agent:
{checkpoint.strip() or '(none)'}

## Decide (finish with exactly one command)
- `work triage retry --note "<concrete guidance for the next attempt: the cause and what to do differently>"`:
  the cause is clear and the task is right as written. Retries you may still grant: {max(0, retries_left)}.
- `work triage split --note "<the smaller tasks, one per line, each with its own check>"`: the task is too big or
  mixes concerns (for example, it needs an engine change before the content change).
- `work triage amend --note "<why the card was wrong>" [--replace-check "<exact old cmd>" "<new cmd>"]... [--add-scope <path>]...`:
  the card itself is wrong (a check uses a tool this worker does not have, names a wrong path, or the fix needs a
  file missing from scope) AND the fix is inside your team's own paths{(' (' + ', '.join(team.paths) + ')') if team.paths else ''}.
  Workcard rewrites the card and runs it again with your note as guidance. Give at least one `--replace-check` (the
  old command exactly as the card writes it; the new one must prove the same thing) or `--add-scope` (one literal
  file path each, no globs). It may be used once per card; amendments you may still make: {max(0, amends_left)}.
  Anything outside your team's paths, any person-only path, or a change to what the card must prove is `escalate`.
- `work triage escalate --note "<what the director must decide>"`: it needs a design decision, an owner ruling,
  a change outside your team's area, or the checks/environment themselves are wrong.{_record_instructions(record_file, "triage")}

{skills}

## What the attempt changed
```diff
{diff or '(no changes)'}
```
"""


def _failing_lines(result: dict) -> list[str]:
    """The failing checks of a run with the end of their output, as a lead's triage and the director read them."""
    fails = []
    for s in result.get("stages") or []:
        if s.get("status") not in (*verify.GOOD, "unrun"):
            fails += [f"- `{s['cmd']}`: {s['status']} (exit code {s.get('exit_code')})"
                      + (": " + ", ".join(f"`{t}`" for t in (s.get("new_failures") or s.get("failures") or [])[:10])
                         if (s.get("failures") or s.get("new_failures")) else ""),
                      "```", str(s.get("tail") or "")[-1500:], "```"]
    return fails


def director_prompt(cfg, team, issue, card, result: dict, rec: dict, diff: str, trigger: dict, hosts: list[str],
                    rules: str = "", record_file: Path | None = None, turns_left: int = 0,
                    related: list[str] | None = None, rules_path: str = DIRECTOR_RULES) -> str:
    """The brief for one turn of the automatic director on a card that landed on the director's desk. `related`:
    one line per card filed after this one that is tied to it (what `approve` and `supersede` may name). `rules_path`:
    the file `rules` was read from."""
    st = studio.studio(cfg)
    ts = studio.teams(cfg)
    kind = trigger.get("kind")
    checks = "\n".join(f"- `{a.cmd}`" if a.cmd is not None else f"- target `{a.target}` (cannot be replaced)"
                       for a in card.acceptance) or "- (none)"
    req = card.requires
    requires = (f"agent {req.agent}" + (f"; caps {', '.join(req.caps)}" if req.caps else "")
                + f"; host {', '.join(req.host) if req.host else 'any'}")
    if kind == "review":
        desk = (f"The dispatched **{trigger.get('role')}** review of commit `{str(trigger.get('sha'))[:12]}` ran out of "
                f"attempts, so nothing reviews it again by itself:\n{trigger.get('line') or ''}")
    elif kind == "no-triage":
        desk = (f"The task blocked and the {team.name if team else ''} lead could not triage it: {trigger.get('why')}.\n"
                f"Block reason: {rec.get('blocked_reason') or result.get('push_error') or 'its checks failed'}")
    else:
        e = trigger.get("entry") or {}
        want = e.get("proposed_amend") or {}
        asked = ("\nThe amendment the lead asked for, which Workcard refused (the reason is in front of its note):\n"
                 + "\n".join([f"- check `{c['replace']}` → `{c['with']}`" for c in want.get("checks") or []]
                             + [f"- scope + `{p}`" for p in want.get("scope_add") or []])) if want else ""
        desk = (f"The task blocked and the {team.name if team else ''} lead escalated it to the director with this note:\n"
                f"> {str(e.get('note') or '').strip() or '(no note)'}{asked}\n"
                f"Block reason: {rec.get('blocked_reason') or result.get('push_error') or 'its checks failed'}")
    if trigger.get("alarm"):
        since = director.desk_since(rec)
        desk = (f"Idle alarm: this card has waited on the director's desk since "
                f"{state.when(since.isoformat()) if since else 'earlier'} while a machine stands idle with nothing to "
                "start. Look again with what is true now: a card that settles it may have been filed since (see the "
                "cards tied to this one below). Hand it to the owner again only when it is truly on the owner-only "
                f"list.\n\n{desk}")
    vsha = (rec.get("verified") or {}).get("sha")
    found = [r for r in rec.get("reviews") or [] if isinstance(r, dict) and r.get("sha") == vsha and r.get("verdict") == "defect"]
    defects = ("\n\n## Review defects on the verified commit\n" + "\n".join(
        f"- {r.get('role')} review by {r.get('by')}: {str(r.get('note') or '')[:1500]}"
        + (f" (correction {r['correction']})" if r.get("correction") else "")
        + (f" (no correction: {str(r['no_correction'])[:300]})" if r.get("no_correction") else "")
        for r in found)) if rec.get("state") == "verified" and found else ""
    tied = "\n".join(related or []) or "- (none)"
    yours = "; ".join(director.owner_only(cfg))
    fails = "\n".join(_failing_lines(result)) or "(no failing check output)"
    past = [f"- generation {f.get('generation')} failed: {f.get('reason') or ', '.join(c['cmd'] for c in f.get('failing', []))}"
            for f in (rec.get("failures") or [])[-5:]]
    past += [f"- generation {t.get('generation')}, lead triage by {t.get('by')}: {t.get('action')}: {str(t.get('note') or '')[:600]}"
             for t in (rec.get("triage") or [])[-5:]]
    past += [f"- generation {d.get('generation')}, automatic director: {d.get('action')}: {str(d.get('note') or '')[:600]}"
             for d in (rec.get("director") or [])[-5:] if isinstance(d, dict)]
    team_lines = "\n".join(f"- `{t.id}` ({t.name}): {', '.join(f'`{p}`' for p in t.paths) or '(no paths)'}"
                           for t in ts.values()) or "- (no teams)"
    risky = list(st.get("high_risk") or []) + [p for t in ts.values() for p in t.high_risk]
    cut = "\n[workcard] rules truncated" if len(rules) > SKILL_MAX_CHARS else ""
    own = (f"\n## The repository's standing rules for the automatic director ({rules_path})\n"
           f"{rules[:SKILL_MAX_CHARS]}{cut}\n") if rules.strip() else ""
    return f"""You are the automatic director{(' of ' + st['name']) if st.get('name') else ''}. A card landed on the director's
desk: something its team lead may not decide. The person who directs this studio is not at the desk, so you answer
now. You fix cards and routing, never code: do not edit, commit or push anything (a turn that changes the worktree
is void). You cannot accept, merge or cancel, and you never touch a person-only (`high_risk`) path. Decide with
exactly one command. The owner is not there to answer and a card handed to the owner stops: `owner` is only for
{yours}. Everything else you decide yourself, with the narrowest command that moves the card.

## The card
{issue.key}: {issue.title}
Goal: {card.goal}
Done when: {card.done_when}
Checks:
{checks}
Scope: {', '.join(card.scope.paths)}{(' (forbidden: ' + ', '.join(card.scope.forbid) + ')') if card.scope.forbid else ''}
Team: {card.team or (team.id if team else '(none)')}
Requires: {requires}

## Why it is on the director's desk
{desk}{defects}

## Cards tied to this one (filed after it; its lead names them or they name it)
{tied}

## The failing check output (generation {result.get('generation')})
{fails}

## What happened before
{chr(10).join(past) or '- (nothing recorded)'}

## The studio
Teams and the paths each owns:
{team_lines}
Person-only paths (`high_risk`): {', '.join(f'`{p}`' for p in risky) or '(none)'}
Worker hosts: {', '.join(f'`{h}`' for h in hosts) or '(none reports)'}
{own}
## Decide (finish with exactly one command)
- `work director amend --note "<why the card was wrong>" [--replace-check "<exact old cmd>" "<new cmd>"]... [--add-scope <path>]... [--team <team id>] [--host <host>]...`:
  the card or its routing is wrong and you can name the exact fix. A replaced check must prove the same thing (the
  old command exactly as the card writes it; never a check that cannot fail). An added scope path is one literal
  file (no globs, at most 8) inside some team's paths above, never a person-only path, never one the card forbids.
  `--team` moves the card to another team above; `--host` sets the machines that may run it to worker hosts above.
  Workcard rewrites the card and runs it again with your note as guidance. A blocked card only.
- `work director retry --note "<concrete guidance for the next attempt>"`: the card is right; the environment or the
  attempt was at fault and another run with your guidance will do it. A blocked card only.
- `work director review-again --role <role> --note "<why another attempt will end differently>"`: only when a
  review ran out of attempts (see above): send that role's review again, once per role and commit.
- `work director correct --note "<the one finding to fix, stated as narrowly as the card's goal allows>"`: a verified
  card only, when a review found a defect on its commit and no correction was filed (the round waits for a review
  that never comes, or the finding asks for more than the card said). Workcard files one correction of that commit,
  released at once and judged against your note instead of the wider finding. It counts against the correction
  limits, so it is refused when the chain is at its cap.
- `work director approve <key> --note "<why this card must land first>"`: a blocked card only, when it waits for a
  prerequisite that is listed above as tied to it and still proposed. Workcard releases that card (only one in the
  same team and milestone, filed after this one, valid, with no person-only path) and makes this card wait for
  it, then run again with your note as guidance.
- `work director supersede #{issue.number} --by <key> --note "<why the other card replaces this one>"`: a blocked card
  only, when a card listed above as tied to it does its work instead. Workcard retires this card and the cards that
  waited for it wait for the other one. A replacement that is still proposed is released under the same rules as
  `approve`.
- `work director owner --note "<the decision the person must make, with two or three concrete options and the recommended one first>"`:
  only for the owner-only list above, or when every other command would be refused. The person is told and nothing
  else moves the card until the idle alarm looks at it again.
This is one of at most {director.turns(cfg)} automatic turns on this card; turns left after this one: {max(0, turns_left)}.{_record_instructions(record_file, "director")}

## What the attempt changed
```diff
{diff or '(no changes)'}
```
"""

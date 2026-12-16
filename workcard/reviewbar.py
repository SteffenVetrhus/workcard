"""What a reviewer is told counts as a defect, and how a correction is reviewed.

2026-11-25: one project filed thirty auto-corrections in a day. Five caught a code or test fault, each fixed in one
round; the chains of three and four rounds were wording in handoff and play-check documents and a plan asked to prove
more each round. A reviewer could only end `pass` or `defect`, so every remark cost a full rebuild and two more
reviews, and the reviewer of a correction got the same open brief as the first one and raised new points on code the
correction had not touched. So: a defect is only what breaks the card (BAR), everything else is a follow-up note on a
pass (collected by followups.py), and a correction is reviewed for the findings it was filed for (CORRECTION)."""
from __future__ import annotations

from pathlib import Path

from . import mandate, state

BAR_FILE_MAX_CHARS = 12_000

BAR = """## What counts as a defect
Give `defect` only for one of these:
  (a) behaviour that contradicts the card's goal or acceptance, in code a player, a test or another system meets;
  (b) a new or changed test that cannot fail;
  (c) a broken build or check;
  (d) a breach of a repository decision or rule that loses data, crashes, desynchronises client and server, or can be abused.
Everything else is a follow-up note on a pass: wording in docs and handoffs, hardening the goal did not ask for,
style, and work that needs files outside the card's scope or another team (name the card that should own it).
A defect costs a full rebuild and two more reviews, so do not raise a note as one.
Report every defect you find in the one note: a held-back point does not get a second round.
Pass with notes: `work verdict pass --note "<what you verified>" --followup-note "file:line: what, and the corrected text"`
(repeat the flag per note). Workcard collects the notes on a Follow-ups card without a person; they never stop acceptance
or the merge."""

CORRECTION = """## How to review (this card is a correction)
This is correction {depth} of {root}. It was filed for exactly these findings, and nothing else:
{findings}

Check two things, and only these:
  1. each named finding above is fixed;
  2. the fix broke nothing (its checks pass, and nothing the diff touched regressed).
A new point about code this diff did not change is a follow-up note on a pass, unless it is a crash, data loss or a
security fault. You may run the task's checks and read any file; you may not edit, commit, push or open anything.
A review that changes the worktree is void."""


# Issue 106 (2026-11-27): chains still ran five and six deep (#1796 → #2094 → #2098 → #2102 → #2106 → #2126), each
# review raising a point the round before had not named, on lines the correction had touched, which CORRECTION allows.
# From the third correction of one original on, the review is of the named findings and nothing else.
NARROW_FROM = 3

CORRECTION_NARROW = """## How to review (this card is correction {depth} of {root}: named findings only)
This is round {depth} on the same original card. Earlier reviews already judged the work as a whole; this review does
not. It was filed for exactly these findings:
{findings}

Give `defect` only when:
  1. a finding named above is still not fixed; or
  2. a check of the task fails, or the build is broken.
Everything else you notice is a follow-up note on a pass, however real it is and whichever lines it is on: start each
with `FOLLOW-UP:` and record it with `--followup-note` (Workcard collects them on a Follow-ups card; nothing is lost).
That includes new points about code this correction changed, a better test, wording, and anything an earlier round
could have raised and did not. Do not re-open the original card's acceptance.
You may run the task's checks and read any file; you may not edit, commit, push or open anything.
A review that changes the worktree is void."""


def bar_file_text(cfg, cwd=None, read=None) -> str:
    """The repository's own review bar: `[reviews] bar_file = "docs/workflow/review-bar.md"` in team.toml names a file in
    the code repo. `read(name)` gives its text as committed on the base the reviewed commit was built on (None when it
    is not there): a review is judged by the bar that was merged, never by a bar file the reviewed commit itself
    changed. Without `read` it is read from `cwd` (the same pattern as `[planner] rules_file`). Empty when no file is
    named; a one-line note when it is named but missing, so the review still runs."""
    name = (getattr(cfg, "reviews", None) or {}).get("bar_file")
    if not name or not isinstance(name, str):
        return ""
    p = Path(cwd or ".") / name
    try:
        if read is not None:
            text = read(name)
            if text is None:
                return f"(the team's review bar file {name} is not on the base branch; the built-in bar applies)"
            text = text.strip()
        else:
            text = p.read_text(encoding="utf-8").strip()
    except OSError:
        return f"(the team's review bar file {name} was not found in {p.parent.resolve()}; the built-in bar applies)"
    if len(text) > BAR_FILE_MAX_CHARS:
        text = text[:BAR_FILE_MAX_CHARS] + "\n[workcard] bar file truncated"
    return text


def bar_section(bar_file: str = "") -> str:
    """The built-in bar, then the repository's own, which wins where it is stricter or looser."""
    out = BAR
    if bar_file:
        out += (f"\n\n## The repository's own review bar\n{bar_file}\n\nThis repository bar wins over the built-in one "
                "above wherever it is stricter or looser.")
    return out


def correction_info(card, key: str, rec: dict | None, card_of, task_of) -> dict | None:
    """{depth, root, findings} when `key` is a correction (its card says `fixes:` / `corrects:`, or its record does),
    else None. `card_of(key)` gives a card or None, `task_of(key)` a record. Depth counts the chain: a card that fixes
    the original is correction 1 of it, a correction of that one is 2 of the same root."""
    targets = state.correction_targets(key, card, rec)
    if not targets:
        return None
    depth, cur, seen = 1, targets[0], {key, targets[0]}
    while True:
        nxt = [t for t in state.correction_targets(cur, card_of(cur), task_of(cur)) if t not in seen]
        if not nxt:
            break
        depth, cur = depth + 1, nxt[0]
        seen.add(cur)
    done = (getattr(card, "done_when", "") or "").strip()
    findings = [f"Goal: {getattr(card, 'goal', '')}", done] if done else [f"Goal: {getattr(card, 'goal', '')}"]
    # A correction that lists its findings (mandate.correction_done_when: every route that files one writes it) is judged
    # for those and nothing more. 2026-11-28: the newest defect review of the corrected card was added whenever its note
    # was not in done_when, so a correction the director had narrowed to one ruling (`work director correct`: the bar is
    # the director's note, the reviews' findings are context in the notes) was still reviewed for the lead's original
    # finding. Only a card that lists none (written by hand, or filed before done_when carried them) gets the review.
    for t in targets if mandate.FINDINGS not in done else ():
        for r in reversed((task_of(t) or {}).get("reviews") or []):
            if r.get("verdict") == "defect" and (r.get("note") or "").strip() and (r["note"].strip()[:200] not in done):
                findings.append(f"Review finding on {t} ({r.get('role')}): {r['note'].strip()}")
                break
    text = "\n".join(x for x in findings if x)
    return {"depth": depth, "root": cur, "targets": targets,
            "findings": text[:8000] + ("\n[workcard] findings truncated" if len(text) > 8000 else "")}


def correction_section(corr: dict) -> str:
    text = CORRECTION_NARROW if corr["depth"] >= NARROW_FROM else CORRECTION
    return text.format(depth=corr["depth"], root=corr["root"], findings=corr["findings"])

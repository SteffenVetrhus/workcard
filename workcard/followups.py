"""Follow-up notes of passing reviews, collected on one card per parent, with no person in the loop.

2026-11-25: a reviewer could only pass or file a defect, so every remark (wording in a handoff, hardening nobody asked
for) cost a full rebuild and two more reviews. A pass now carries `followup_notes`; when the card is accepted its notes
go to one `Follow-ups: <parent title>` card under the card's top-level parent (per milestone when it has no parent, per
card when it has neither), created on first use as fm:proposed. Workcard never approves it.

Why at acceptance: the notes belong to the commit people decided on, no later event adds any, and every path that
accepts (a lead, a person, `work accept`, an old worker) leaves the record at accepted/merged/done, so one sweep over the
records covers them all. A merge can fail and the card go back to a correction; the notes about its accepted commit
stay true. The control repo is the authority: `followups/<scope>.json` holds the notes (added in one transaction that
also marks the source record, so a retry or a second worker adds nothing) and the issue body is rendered from it, so two
cards finishing at once never overwrite each other's notes.

2026-11-27: "Workcard never approves it" had become "nobody can": every approval skipped the card. Now a person's
`work approve <the card>` releases it once its scope is not the whole repository and it has a real check
(release_problem); a parent's approval, a milestone mandate and Workcard itself still leave it alone. Once it is
released its text never changes again (that would void the approval under a running worker): later notes of the same
scope go to a new collecting card (_retire)."""
from __future__ import annotations

from . import state
from .queue import split_key
from .taskspec import Acceptance, CardError, TaskCard, parse_card, render_body

TITLE = "Follow-ups: "
MARK = "<!-- foreman:followups -->"           # Workcard never releases it; a person's `work approve <it>` does
NOTES_START = "<!-- foreman:followup-notes -->"
DONE_STATES = ("accepted", "merged", "done")


def comment_lines(notes: list[str]) -> str:
    """The notes as they close a review's issue comment ("" when there are none)."""
    if not notes:
        return ""
    return ("\n\n**Follow-up notes** (they do not stop the card; collected on a Follow-ups card once it is accepted):\n"
            + "\n".join(f"- {n}" for n in notes))


def is_collecting(issue) -> bool:
    return MARK in (getattr(issue, "body", "") or "")


WHOLE_REPO = ("**", "**/*", "*", "./**", "")


def release_problem(card) -> str:
    """Why a person may not release this Follow-ups card yet, or "". It is filed with scope `**` and the placeholder
    check `git diff --check` (collecting_body); a person sets the files the notes touch and checks that prove them
    first. 2026-11-27: approving it as filed would hand a whole-repository card with a check that cannot fail to a
    worker."""
    from .amend import is_noop
    paths = [str(p).strip() for p in card.scope.paths]
    if not paths or any(p in WHOLE_REPO for p in paths):
        return ("its scope.paths is still the whole repository (`**`): set the files the notes touch, then approve "
                "it again")
    real = [a for a in card.acceptance if a.target or (a.cmd and not is_noop(a.cmd))]
    if not real:
        return ("it has no real acceptance check (`git diff --check` is the placeholder it was filed with): add a "
                "check that proves the notes are dealt with, then approve it again")
    return ""


def released(control, issue) -> bool:
    """The collecting card was released or approved (by a person): its text must not change any more, so new notes
    go to a new collecting card (2026-11-27: editing it would void the approval under a running worker)."""
    from . import approval
    if issue is None:
        return False
    if getattr(issue, "closed", False) or getattr(issue, "state", "proposed") != "proposed":
        return True
    try:
        return approval.approved_by(control, issue) is not None
    except Exception:
        return False


def scope_of(worker, issue, card, issues: dict) -> tuple[str, str]:
    """(scope id, title) of the collecting card for `issue`: under its top-level parent, else its milestone, else the
    card itself."""
    repo = issue.repo
    cur, c, seen = issue, card, {issue.key}
    while True:
        n = getattr(c, "parent", None)
        pk = f"{repo}#{n}" if n else None
        if not pk or pk in seen:
            break
        up = issues.get(pk)
        if up is None:
            try:
                up = worker.queue.get(repo, n)
            except Exception:
                break
        seen.add(pk)
        cur = up
        try:
            c = parse_card(up.body)
        except CardError:
            break
    ms = getattr(card, "milestone", None) or getattr(issue, "milestone", None)
    if cur is not issue:
        return f"parent|{cur.key}", (TITLE + cur.title)[:80]
    if ms:
        return f"milestone|{repo}|{ms}", (TITLE + ms)[:80]
    return f"card|{issue.key}", (TITLE + issue.title)[:80]


def render_notes(f: dict) -> str:
    """The notes section of the collecting card, from the control repo's list (grouped by source card and commit)."""
    out = [NOTES_START, "Notes left by passing reviews, collected here by Workcard. Workcard never approves this card: "
           "set its scope and acceptance, then approve this card by its own number (`work approve` on it; approving its "
           "parent leaves it out). Once released, new notes go to a new Follow-ups card. Fix a note, or answer it "
           "with the reason it stays.", ""]
    groups: dict = {}
    for n in f.get("notes") or []:
        groups.setdefault((n["from"], n["sha"]), []).append(n)
    for (src, sha), ns in groups.items():
        repo, num = split_key(src)
        out.append(f"### From #{num} (commit `{sha[:12]}`)" + ("" if repo == f.get("repo") else f" in {repo}"))
        out += [f"- [ ] {n['note']} _({n['role']} review{(' by ' + str(n['by'])) if n.get('by') else ''})_" for n in ns]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def collecting_body(f: dict, parent: int | None, milestone: str | None) -> str:
    """A new collecting card: a valid task card (agent, size S, scope left at the default for the planner or director
    to set) plus the notes. The validator wants an acceptance command on an agent card of size S, so it carries
    `git diff --check`: it passes on any clean change and says nothing about the notes, so it is replaced when the
    card is planned."""
    card = TaskCard(type="agent", goal="Work through the follow-up notes listed below", size="S", priority="P3",
                    parent=parent, milestone=milestone, acceptance=[Acceptance(cmd="git diff --check")],
                    done_when="Every note below is fixed, or answered in the card with the reason it stays")
    return render_body(card, MARK + "\n" + render_notes(f))


def project(issue, f: dict) -> str:
    """The collecting issue's body with its notes section replaced by the control repo's list. The card block above
    it is kept, so a scope or acceptance a person set since is not overwritten."""
    head = (issue.body or "").split(NOTES_START)[0].rstrip()
    if MARK not in head:
        head = head + "\n\n" + MARK
    return head + "\n\n" + render_notes(f)


def sweep(worker, repo: str, recs: dict, issues: dict) -> None:
    """Collect the notes of every accepted (or merged or done) card of `repo` once, then bring each collecting card
    in line with the control repo's list (create it on first use, fill its body)."""
    control = worker.control
    for rec in list(recs.values()):
        if rec.get("state") not in DONE_STATES:
            continue
        sha = (rec.get("accepted") or {}).get("sha") or (rec.get("verified") or {}).get("sha")
        if not sha or (rec.get("followups_collected") or {}).get("sha") == sha:
            continue
        notes = state.pass_notes(rec, sha)
        issue = issues.get(rec["key"])
        if not notes or issue is None or is_collecting(issue):
            continue
        try:
            card = parse_card(issue.body)
        except CardError:
            continue
        scope, title = scope_of(worker, issue, card, issues)
        got = control.collect_followups(rec["key"], sha, scope, repo, title, notes)
        worker.log(f"{rec['key']}: {len(notes)} follow-up note(s) of its passing reviews -> {scope}"
                   + ("" if got["added"] else " (already collected)"))
    for scope in control.followup_scopes(repo):
        _tend(worker, scope, issues)


def _tend(worker, scope: str, issues: dict) -> None:
    """Make the collecting card exist and show every note the control repo holds for `scope`."""
    control, queue = worker.control, worker.queue
    f = control.followups(scope)
    if not f.get("notes"):
        return
    repo, number = f["repo"], f.get("issue")
    if not number:
        if not control.followup_claim(scope):
            return                                     # another worker is creating it (or will, in a pass or two)
        parent = int(scope.rpartition("#")[2]) if scope.startswith("parent|") else None
        ms = scope.split("|", 2)[2] if scope.startswith("milestone|") else None
        try:
            number = queue.create(repo, f["title"], collecting_body(f, parent, ms), ["fm:proposed"])
        except Exception:
            control.followup_issue(scope, None)        # free the claim: the next pass tries again
            raise
        control.followup_issue(scope, number, projected=len(f["notes"]))
        worker.log(f"{repo}#{number}: created {f['title']!r} (fm:proposed; Workcard never approves it)")
        return
    if (f.get("projected") or 0) >= len(f["notes"]):
        return
    try:
        issue = queue.get(repo, number)              # fresh: a listing can lag a release by minutes
    except Exception:
        issue = issues.get(f"{repo}#{number}")
    if issue is None:
        return
    if released(control, issue):                     # its approved text never changes: the new notes start a new card
        if _retire(control, scope, number):
            worker.log(f"{repo}#{number}: released, so {len(f['notes']) - (f.get('projected') or 0)} new follow-up "
                       "note(s) go to a new collecting card")
            _tend(worker, scope, issues)
        return
    queue.edit_body(repo, number, project(issue, f))
    control.followup_issue(scope, number, projected=len(f["notes"]))
    worker.log(f"{repo}#{number}: follow-up notes now {len(f['notes'])}")


def _retire(control, scope: str, number: int) -> bool:
    """Close the collecting card `number` of `scope` to new notes: the notes its body already shows move to
    `released` (with the card's number), the rest stay, and `issue` is cleared so the next pass creates a new card for
    them. One control-repo transaction; False when another worker did it first."""
    from .util import iso, read_json, write_json

    def mutate(root):
        path = control._followup_file(root, scope)
        f = read_json(path)
        if not f or f.get("issue") != number:
            return False
        shown = int(f.get("projected") or 0)
        f["released"] = (f.get("released") or []) + [{"issue": number, "notes": f["notes"][:shown], "at": iso()}]
        f["notes"] = f["notes"][shown:]
        f["issue"], f["projected"] = None, 0
        f.pop("creating", None)
        write_json(path, f)
        return True
    return bool(control.transact(mutate, f"follow-up card {scope}: #{number} released, new notes start a new card"))

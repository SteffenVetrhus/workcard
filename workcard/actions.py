"""What the director can do: one implementation behind both the `work` commands and the dashboard's buttons.

Every function returns (ok, message). Nothing here bypasses a rule the CLI enforces: acceptance still needs a
listed reviewer logged in to `gh`, only blocked tasks can be retried, delivered work cannot be cancelled, and a
milestone approval pins exactly the cards it releases. With people configured (people.py) each one first checks
that the person at this machine may do it to that card.
"""
from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path

from . import state
from .util import iso, run


def accept(cfg, queue, control, key: str, sha: str, override_defect: bool = False) -> tuple[bool, str]:
    from . import accept as acc
    control.refresh()
    already = state.already_accepted(control.task(key), sha)
    if already:                                   # a lead got there first: say who and when, ask GitHub nothing
        return already
    try:
        who = acc.identity(cfg)
    except acc.IdentityError as e:
        return False, str(e)
    return acc.accept(cfg, queue, control, key, sha, who, override_defect=override_defect)


DEAD = ("merged", "done", "cancelled", "superseded")


def dependents(queue, key: str) -> list[tuple]:
    """(issue, card) for every open card in the same repo whose `depends_on` or `after` names `key`: they wait for it,
    and a cancelled card never satisfies them (2026-11-10b: cancelling one card left its dependents waiting forever)."""
    from .taskspec import CardError, parse_card
    repo, _, n = key.rpartition("#")
    out = []
    for i in queue.list(repo):
        if i.closed or i.state in DEAD or i.key == key:
            continue
        try:
            card = parse_card(i.body)
        except CardError:
            continue
        if int(n) in card.depends_on or int(n) in card.after:
            out.append((i, card))
    return out


def _approve_written(control, queue, issue, by: str, body: str) -> bool:
    """Approve the body just written to a card that was approved before the edit. False when the issue holds another
    text by now (someone edited it in between): that text is nobody's approval, and the card waits for `work approve`."""
    from . import approval
    try:
        approval.record_written(control, queue, issue.repo, issue.number, by, body)
    except approval.TextChanged:
        return False
    return True


def drop_dependency(cfg, queue, control, issue, card, number: int, by: str, why: str) -> bool:
    """Remove `number` from the card's depends_on and after, keeping its notes; re-approve it when its text was
    approved before the edit (the edit itself would drop the approval). Returns whether it was re-approved."""
    from . import approval
    from .taskspec import body_notes, render_body
    was = approval.is_approved(control, issue)
    card.depends_on = [d for d in card.depends_on if d != number]
    card.after = [d for d in card.after if d != number]
    body = render_body(card, body_notes(issue.body))
    queue.edit_body(issue.repo, issue.number, body)
    if was:
        was = _approve_written(control, queue, issue, by, body)
    try:
        queue.comment(issue.repo, issue.number, f"Workcard: #{number} was cancelled ({why}); it was removed from this "
                                                f"card's dependencies by {by}"
                                                + (" and the card was re-approved." if was else "."))
    except Exception:
        pass
    return was


def move_dependency(queue, control, issue, card, old: int, new: int, by: str, why: str) -> bool:
    """Replace `old` by `new` in the card's depends_on and after, keeping its notes; re-approve it when its text was
    approved before the edit. Returns whether it was re-approved. (A card superseded by another: its dependents
    wait for the other one, issue 112.)"""
    from . import approval
    from .taskspec import body_notes, render_body
    was = approval.is_approved(control, issue)
    swap = lambda xs: sorted({new if d == old else d for d in xs} - {issue.number})
    card.depends_on, card.after = swap(card.depends_on), swap(card.after)
    body = render_body(card, body_notes(issue.body))
    queue.edit_body(issue.repo, issue.number, body)
    if was:
        was = _approve_written(control, queue, issue, by, body)
    try:
        queue.comment(issue.repo, issue.number, f"Workcard: #{old} was superseded by #{new} ({why}); this card now waits "
                                                f"for #{new} instead" + (" and was re-approved." if was else "."))
    except Exception:
        pass
    return was


def cancel(cfg, queue, control, key: str, reason: str = "", deps: str | None = None) -> tuple[bool, str]:
    """Cancel `key`. When open cards depend on it, `deps` must say what happens to them: "drop" removes it from their
    depends_on/after (and re-approves the ones that were approved), "keep" leaves them waiting (they never start
    until edited); without it nothing is cancelled and the dependents are listed."""
    from . import people
    from .approval import signer
    control.refresh()
    refused = people.check_card(cfg, control, queue, people.RELEASE, key)     # None with no people configured
    if refused:
        return False, refused
    repo, _, n = key.rpartition("#")
    waiting = dependents(queue, key)
    if waiting and deps not in ("drop", "keep"):
        names = "; ".join(f"{i.key} {i.title[:50]}" for i, _ in waiting[:10]) + (" ..." if len(waiting) > 10 else "")
        return False, (f"not cancelled: {len(waiting)} open card(s) depend on {key}, and a cancelled card never "
                       f"satisfies a dependency: {names}. Run again with --drop-deps (remove {key} from their "
                       "depends_on and re-approve them) or --keep (they wait until you edit them)")
    ok, msg = control.cancel(key, reason)
    if not ok:
        return False, msg
    queue.set_state(repo, int(n), "cancelled")
    try:                                               # an epic planned from a plain issue: its author hears
        from . import sources
        from .taskspec import parse_card
        sources.tell(cfg, queue, control, parse_card(queue.get(repo, int(n)).body), key, "cancelled")
    except Exception:
        pass
    out = f"cancelled {key}; its PR closes on the next pass, the branch is kept"
    if waiting and deps == "drop":
        by = signer(cfg)
        again = [i.key for i, card in waiting if drop_dependency(cfg, queue, control, i, card, int(n), by, reason or "work cancel")]
        out += (f"\nremoved {key} from the dependencies of {', '.join(i.key for i, _ in waiting)}"
                + (f"; re-approved {', '.join(again)}" if again else ""))
    elif waiting:
        out += (f"\nkept: {', '.join(i.key for i, _ in waiting)} still depend on {key} and will not start until "
                "you edit them")
    return True, out


def parse_pr(text: str, repo: str) -> tuple[str, int]:
    """'123', '#123' or 'https://github.com/owner/name/pull/123' -> (repo, 123)."""
    import re
    s = str(text).strip()
    m = re.fullmatch(r"#?(\d+)", s)
    if m:
        return repo, int(m.group(1))
    m = re.search(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", s) or re.fullmatch(r"file-pr://([\w.-]+/[\w.-]+)/(\d+)", s)
    if m:
        return m.group(1), int(m.group(2))
    raise ValueError(f"expected a PR number or URL, got {text!r}")


def pr_names_card(info: dict, key: str) -> bool:
    """True when the PR names the card: `owner/repo#n` or `#n` in its title, body or a commit message, or `n` as a
    separate part of its head branch (`fm/owner/repo/n/g2`, `claude/card-1020`)."""
    import re
    repo, _, n = key.rpartition("#")
    text = "\n".join([info.get("title") or "", info.get("body") or "", *(info.get("commits") or [])])
    if re.search(rf"{re.escape(key)}(?!\d)", text) or re.search(rf"(?<![\w/])#{n}\b", text):
        return True
    return bool(re.search(rf"(?:^|[/_.-]){n}(?:$|[/_.-])", info.get("head") or ""))


def land(cfg, queue, control, key: str, pr: str, note: str = "", by: str | None = None,
         force_unrelated: bool = False) -> tuple[bool, str]:
    """`work land`: the card's work landed on the base branch through a reviewed pull request made outside Workcard (an
    external session held the card). Refused unless the PR is in the card's configured code repo, GitHub says it is
    merged into that repo's base branch, and it names the card (pr_names_card; `force_unrelated` is the director's
    override). Then marks the card merged (its dependents are satisfied), comments with the PR and closes the issue."""
    from . import people
    from .approval import signer
    from .taskspec import CardError, parse_card
    control.refresh()
    refused = people.check_card(cfg, control, queue, people.ACCEPT, key)      # landing delivers it, like accepting
    if refused:
        return False, refused
    repo, _, n = key.rpartition("#")
    try:
        card = parse_card(queue.get(repo, int(n)).body)
        code_repo = card.repo or repo
    except CardError:
        code_repo = repo
    try:
        pr_repo, number = parse_pr(pr, code_repo)
    except ValueError as e:
        return False, str(e)
    configured = [r.name for r in cfg.repos]
    if code_repo not in configured:
        return False, f"not landed: the card's code repo {code_repo} is not a configured repo ({', '.join(configured) or 'none'})"
    if pr_repo != code_repo:
        return False, f"not landed: the PR is in {pr_repo}, but the card's code repo is {code_repo}"
    info = queue.pr_info(pr_repo, number)
    if not info:
        return False, f"not landed: no pull request #{number} in {pr_repo}"
    base = cfg.repo(pr_repo).base
    if not info.get("merged"):
        return False, f"not landed: {info.get('url') or f'{pr_repo}#{number}'} is {str(info.get('state') or 'not merged').lower()}, not merged"
    if not info.get("base"):
        return False, f"not landed: the base branch of {info.get('url') or f'{pr_repo}#{number}'} is unknown, so it cannot be shown to be merged into `{base}`"
    if info["base"] != base:
        return False, f"not landed: {info.get('url')} was merged into `{info['base']}`, not the base branch `{base}`"
    if not force_unrelated and not pr_names_card(info, key):
        return False, (f"not landed: {info.get('url') or f'{pr_repo}#{number}'} does not name {key} (#{n}) in its head "
                       "branch, title, body or commit messages; if it really landed this card's work, pass "
                       "--force-unrelated (MCP: force_unrelated)")
    by = by or signer(cfg)
    url = info.get("url") or f"{pr_repo}#{number}"
    ok, msg = control.land(key, {"into": base, "at": iso(), "sha": info.get("merge_sha"), "tested": False,
                                 "via": "pr", "pr": url, "by": by, "note": note or ""})
    if not ok:
        return False, msg
    queue.set_state(repo, int(n), "merged")
    sha = info.get("merge_sha")
    queue.comment(repo, int(n), f"Workcard: landed by {url}" + (f" (merge commit `{sha[:12]}`)" if sha else "")
                  + (" (the PR does not name this card; the director confirmed it with --force-unrelated)"
                     if force_unrelated and not pr_names_card(info, key) else "")
                  + f", merged into `{base}`; marked merged by {by}, so the cards that depend on it can start."
                  + (f"\n\n{note.strip()}" if note.strip() else ""))
    try:
        queue.close_issue(repo, int(n))
    except Exception as e:
        return True, f"landed {key} by {url} (merged); the issue could not be closed: {e}"
    return True, f"landed {key} by {url}: merged into {base}, dependents satisfied, issue closed"


def mark_done(cfg, queue, control, key: str, note: str = "") -> tuple[bool, str]:
    """`work mark-done`: a person did a card that is theirs (`requires.agent: human`: a play-check, a decision, work at
    a machine). It ends `done` with kind `human`, which satisfies the cards that depend on it, the issue gets the `done`
    label and is closed. Refused for any card an agent builds: those end through a review and the merge queue."""
    from . import people
    from .approval import signer
    from .taskspec import CardError, parse_card
    control.refresh()
    refused = people.check_card(cfg, control, queue, people.ACCEPT, key)      # it delivers the card, like accepting
    if refused:
        return False, refused
    repo, _, n = key.rpartition("#")
    try:
        issue = queue.get(repo, int(n))
        card = parse_card(issue.body)
    except CardError:
        return False, f"not marked done: {key} is not a task card"
    except Exception as e:
        return False, f"not marked done: cannot read {key}: {e}"
    if (card.requires.agent or "").lower() != "human":
        return False, (f"not marked done: {key} is built by an agent, not by a person; it ends through a review and "
                       "the merge queue (work accept, work land)")
    if issue.closed or issue.state in DEAD:
        return False, f"not marked done: {key} is already {issue.state or 'closed'}"
    by = signer(cfg)
    if not control.set_task_state(key, "done", expect=(None, "ready", "blocked"), kind="human",
                                  completed={"at": iso(), "by": by, "note": note or ""}):
        return False, f"not marked done: {key} is {control.task(key)['state']}"
    queue.set_state(repo, int(n), "done")
    queue.comment(repo, int(n), f"Workcard: done by hand, marked by {by}; the cards that depend on it can start."
                  + (f"\n\n{note.strip()}" if note.strip() else ""))
    try:
        queue.close_issue(repo, int(n))
    except Exception as e:
        return True, f"marked {key} done; the issue could not be closed: {e}"
    return True, f"marked {key} done: dependents satisfied, issue closed"


def retry(cfg, queue, control, key: str) -> tuple[bool, str]:
    from . import people
    control.refresh()
    refused = people.check_card(cfg, control, queue, people.RELEASE, key)
    if refused:
        return False, refused
    repo, _, n = key.rpartition("#")
    ok = control.set_task_state(key, "ready", expect=("blocked", "ready", None), **state.RETRY_RESET)
    msg = f"{key} is back to ready; the next free worker starts a new generation"
    if not ok and control.rebuild_stale(key, "work retry"):
        ok, msg = True, f"{key} is rebuilding on the current upstream commits"
    if not ok:
        return False, f"not retried: {key} is {control.task(key)['state']} (only blocked tasks can be retried)"
    queue.set_state(repo, int(n), "ready")
    clear_question_flag(queue, control, key)
    from .approval import not_approved_note
    return True, msg + not_approved_note(control, queue, key)


def clear_question_flag(queue, control, key: str) -> None:
    """Take the `fm:question` label off a card that has ever stopped on a question and waits on none now."""
    from . import questions
    rec = control.task(key)
    if not rec.get("questions") or questions.open_question(rec):
        return
    repo, _, n = key.rpartition("#")
    try:
        queue.set_flag(repo, int(n), "question", False)
    except Exception:
        pass                                           # a label for people to filter on; the record is what counts


def answer(cfg, queue, control, key: str, text: str | None = None, option: int | None = None) -> tuple[bool, str]:
    """A person's answer to the question a card stopped on (questions.py): the question and the answer go into the
    card's notes, that text is approved by the person answering, and the card is ready again. Only someone who may
    release the card answers it, and never from inside a run (cli.main refuses every person's command there)."""
    from . import approval, people, questions
    control.refresh()
    refused = people.check_card(cfg, control, queue, people.RELEASE, key)
    if refused:
        return False, refused
    rec = control.task(key)
    asked = questions.open_question(rec)
    if asked is None:
        return False, (f"not answered: {key} is not waiting on a question"
                       + (f" (it is {rec.get('state')})" if rec.get("state") else ""))
    said, why = questions.choose(asked, text, option)
    if said is None:
        return False, f"not answered: {why}"
    by = approval.signer(cfg)
    repo, _, n = key.rpartition("#")
    issue = queue.get(repo, int(n))
    body = issue.body.rstrip() + "\n\n" + questions.notes_block(asked, said, by) + "\n"
    queue.edit_body(repo, int(n), body)
    approved = _approve_written(control, queue, issue, by, body)
    history = [dict(q) for q in rec.get("questions") or [] if isinstance(q, dict)]
    history[-1].update(answer=said, answered_by=by, answered_at=iso())
    if not control.set_task_state(key, "ready", expect=("blocked",), questions=history, blocked_reason=None,
                                  **state.RETRY_RESET):
        return False, f"not answered: {key} is {control.task(key)['state']} by now"
    queue.set_state(repo, int(n), "ready")
    clear_question_flag(queue, control, key)
    try:
        queue.comment(repo, int(n), f"Workcard: answered by {by}; the card is ready again, and the next run has the "
                                    f"question and the answer in its brief.\n\n> " + said.replace("\n", "\n> "))
    except Exception:
        pass
    return True, (f"{key} is answered and back to ready; the next free worker starts a new generation"
                  + ("" if approved else approval.not_approved_note(control, queue, key)))


def approve_milestone(cfg, queue, control, milestone: str, max_usd: float | None = None,
                      max_attempts: int | None = None) -> tuple[bool, str]:
    from . import mandate, people
    from .approval import signer
    control.refresh()
    refused = people.refusal(cfg, people.RELEASE, None, people.whoami(cfg) if people.configured(cfg) else None,
                             f"the milestone {milestone!r}")
    if refused:
        return False, refused
    try:
        out = mandate.approve(queue, control, cfg, milestone, signer(cfg), max_usd=max_usd, max_attempts=max_attempts)
    except ValueError as e:
        return False, str(e)
    msg = f"approved {milestone!r}: {len(out['released'])} task(s) released"
    if out["blocked"]:
        msg += f"; re-pinned {len(out['blocked'])} blocked task(s), they run again on retry: {', '.join(out['blocked'])}"
    if out["not_pinned"]:
        msg += f"; not pinned because they are running or delivered: {', '.join(out['not_pinned'])}"
    if out["unplanned"]:
        msg += f"; still too big, plan these first: {', '.join(out['unplanned'])}"
    return True, msg


# -- planning runs for minutes: a background job the page can follow ---------------------------------------
class Jobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}

    def start(self, title: str, fn) -> str:
        jid = uuid.uuid4().hex[:10]
        job = {"id": jid, "title": title, "state": "running", "log": [], "result": None, "started": time.time()}
        with self.lock:
            self.jobs[jid] = job

        def log(line: str):
            with self.lock:
                job["log"] = (job["log"] + [str(line)])[-40:]

        def work():
            try:
                job["result"] = fn(log)
                job["state"] = "done"
            except Exception as e:
                log(f"failed: {type(e).__name__}: {e}")
                job["state"] = "failed"
        threading.Thread(target=work, daemon=True).start()
        return jid

    def list(self) -> list[dict]:
        with self.lock:
            return sorted(({k: v for k, v in j.items()} for j in self.jobs.values()), key=lambda j: -j["started"])[:5]


def plan_checkout(cfg, repo: str) -> Path:
    """A clean checkout of the repo's base branch for the leads to read (never the worker's own clone)."""
    d = cfg.home / "plan" / repo.replace("/", "__")
    base = cfg.repo(repo).base
    if not (d / ".git").exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "-q", cfg.repo(repo).clone_url, str(d)], timeout=3600)
    run(["git", "fetch", "-q", "origin", base], cwd=d, timeout=900)
    run(["git", "checkout", "-q", "-f", "-B", base, f"origin/{base}"], cwd=d)
    run(["git", "clean", "-qfd"], cwd=d)
    return d


def plan_milestone(cfg, queue, control, repo: str, milestone: str, goal: str, criteria: list[str],
                   teams: list[str] | None, log) -> dict:
    from . import studio_plan
    control.refresh()
    log(f"updating a checkout of {repo} for the leads to read")
    cwd = plan_checkout(cfg, repo)
    out = studio_plan.plan_milestone(cfg, queue, control, repo, milestone, goal, criteria, teams, cwd=cwd, log=log)
    log(f"done: milestone root {out['root']}; review it, then approve the milestone")
    return out

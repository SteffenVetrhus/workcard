"""Approval pinning: a worker only runs the exact issue text that a human approved.

Approvals live in the private control repo (`approved/<repo>/<n>.json`), so the trust anchor is
write access to that repo, not the ability to open or edit issues. Any edit to the title or body
after approval (by anyone) changes the digest, and workers refuse the task until it is approved
again.

The record holds the approved title and body themselves, not only their digest (since 2026-12-13). Whatever acts
on a card after its run started (the merge queue's checks, a correction that copies the card, a review's brief)
reads the card from there with `approved_issue`, never from the issue as it is on GitHub now: an edit nobody
approved is then never run, copied or shown to an agent as the card. A record from before holds the digest only,
and is honoured while the issue still has that text.
"""
from __future__ import annotations

import dataclasses
import getpass
import hashlib

from .util import iso, read_json, write_json


def digest(issue) -> str:
    return hashlib.sha256(f"{issue.title}\n{issue.body}".encode("utf-8")).hexdigest()


def _record(control, key: str) -> dict | None:
    from .control import key_path
    rec = read_json(control.root / "approved" / f"{key_path(key)}.json")
    return rec if isinstance(rec, dict) else None


def approved_text(control, key: str) -> tuple[str, str] | None:
    """(title, body) the card was last approved at, from its record in the control repo; None when it was never
    approved, or its record is from before the text was kept, or the text in it is not the text of its digest."""
    rec = _record(control, key)
    if not rec or not isinstance(rec.get("title"), str) or not isinstance(rec.get("body"), str):
        return None
    if hashlib.sha256(f"{rec['title']}\n{rec['body']}".encode("utf-8")).hexdigest() != rec.get("digest"):
        return None
    return rec["title"], rec["body"]


def approved_issue(control, issue):
    """`issue` at its approved text, for everything that acts on a card after approval: the issue itself when its
    text is the approved one; a copy with the approved title and body when it was edited since (the edit is nobody's
    approval, so nothing runs it, copies it or briefs an agent from it); None when nothing shows what was approved
    (never approved, or a record that kept the digest only and an issue edited since).
    Read from the local control clone; call control.refresh() first for fresh data."""
    if is_approved(control, issue):
        return issue
    text = approved_text(control, issue.key)
    if text is None:
        return None
    return dataclasses.replace(issue, title=text[0], body=text[1])


NOT_APPROVED_TEXT = ("its text was edited since it was approved, and that approval is from before the approved text "
                     "was kept; put the approved text back in the issue (a card that is not accepted yet can instead "
                     "be approved at the text it has now: work approve)")


def approved_card(control, queue, key: str):
    """The card `key` was approved as, parsed, with the issue it came from: (card, issue). Raises CardError when no
    approved text is known (NOT_APPROVED_TEXT) or it does not parse. The issue is read from GitHub only for a record
    that kept no text."""
    from .queue import Issue, split_key
    from .taskspec import CardError, parse_card
    repo, n = split_key(key)
    text = approved_text(control, key)
    if text is not None:
        issue = Issue(repo, int(n), text[0], text[1])
    else:
        issue = approved_issue(control, queue.get(repo, int(n)))
        if issue is None:
            raise CardError(f"{key} is not at an approved text: {NOT_APPROVED_TEXT}")
    return parse_card(issue.body), issue


class TextChanged(RuntimeError):
    """The issue does not hold the text this process just wrote to it: someone edited it in between."""


def _plain(text: str | None) -> str:
    """Text as compared between what was written and what was read back: line endings and trailing blanks aside."""
    return "\n".join(line.rstrip() for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").strip().split("\n"))


def record_written(control, queue, repo: str, number: int, by: str, body: str, title: str | None = None):
    """Approve the text this process just wrote to an issue (a card it filed or rewrote), and return the issue.
    The issue is read back and pinned only when it holds what was written; otherwise TextChanged is raised and
    nothing is approved.
    2026-12-13: every such place approved whatever the read returned, so an edit that landed between the write and
    the read was approved as `lead:<team>`, `mandate:<milestone>` or `merge-queue:<card>`."""
    issue = queue.get(repo, number)
    if _plain(issue.body) != _plain(body) or (title is not None and " ".join(issue.title.split()) != " ".join(title.split())):
        raise TextChanged(f"{repo}#{number} does not hold the text that was just written to it (someone edited it "
                          "in between), so it was not approved")
    record(control, [issue], by)
    return issue


def approver(cfg) -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return f"{user}@{cfg.host}"


def signer(cfg) -> str:
    """Who a person's approval, release or cancel is recorded as: their GitHub login when Workcard knows it
    (people.whoami), else `user@host` as before. Locks keep `approver` (unlocking matches the owner exactly)."""
    from .people import whoami
    try:
        login = whoami(cfg)
    except Exception:
        login = None
    return login or approver(cfg)


def record(control, issues: list, by: str) -> None:
    """Pin the current text of these issues as approved (one control-repo transaction)."""
    from .control import key_path
    if not issues:
        return

    def mutate(root):
        for i in issues:
            write_json(root / "approved" / f"{key_path(i.key)}.json",
                       {"key": i.key, "digest": digest(i), "by": by, "at": iso(), "title": i.title, "body": i.body})
    control.transact(mutate, f"approve {', '.join(i.key for i in issues)}")


def not_approved_note(control, queue, key: str) -> str:
    """"" when the card's current text is approved, else the loud line saying it is not and what to run.
    2026-11-09: an edited card dropped its approval and `work retry` still said "back to ready"; nothing ran it."""
    repo, _, n = key.rpartition("#")
    try:
        issue = queue.get(repo, int(n))
        if is_approved(control, issue):
            return ""
    except Exception:
        return ""                                   # cannot tell: no false alarm
    return f"\nNOT APPROVED: the card changed since approval (or was never approved); run work approve {key}"


# mergeq pinned every Main red card as this until 2026-11-24, when one released with the whole suite as its check ran
# for hours. Since 2026-11-26 it is used again, only under `[merge] on_red = "fix_first"` or `"fix_card"` and only for a card whose
# checks are filtered to the failing test classes (mergeq.scoped_fix); the whole-suite card stays a proposal.
MERGE_QUEUE_APPROVER = "merge-queue:full-check:"


def filed_by_merge_queue(control, issue) -> bool:
    """A Main red card the merge queue filed and pinned itself, still at that exact text: it reruns the full check by
    design, so `[cards] forbid_acceptance` does not apply to it. A person's edit (a new digest) ends the exemption."""
    from .control import key_path
    rec = read_json(control.root / "approved" / f"{key_path(issue.key)}.json")
    return bool(rec) and str(rec.get("by") or "").startswith(MERGE_QUEUE_APPROVER) and rec.get("digest") == digest(issue)


def approved_by(control, issue) -> str | None:
    """Who approved the issue's current text, or None (never approved, or edited since)."""
    from .control import key_path
    rec = read_json(control.root / "approved" / f"{key_path(issue.key)}.json")
    return str(rec.get("by") or "?") if rec and rec.get("digest") == digest(issue) else None


def is_approved(control, issue) -> bool:
    """Read from the local control clone; call control.refresh() first for fresh data."""
    from .control import key_path
    rec = read_json(control.root / "approved" / f"{key_path(issue.key)}.json")
    return bool(rec) and rec.get("digest") == digest(issue)

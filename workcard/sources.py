"""Plan from a plain issue and keep it as the source (issue 8).

Workcard could only plan an issue that already was a card. Someone who files issues in plain words (a cofounder, a
tester) then either had their issue rewritten into a card (their text under a YAML block they did not write, their
issue labelled `fm:*`), or a separate epic was filed that nothing tied to what they wrote.

    work plan --from acme/app#412 --into acme/app-cards

- **The source is never edited.** No body change, no label. A new epic card is filed in `--into` (default: the
  source's repo) with `source: owner/repo#n`, and its code repo is the source's.
- **The author's words go into the epic's notes**: the title, the body and the comments, oldest first, each with its
  author. Every planner reads a card's notes, and whoever approves the plan sees what it was made from. Only the
  comments of the source's author and of people with write access to its repo are copied; on a public repo anyone
  can comment, and that text would go straight into a planning prompt. HTML comments are shown as text, so nothing
  in the copy is hidden from the person who approves.
- **A source is planned once.** The control repo holds `sources/<owner__repo>/<n>.json` naming the epic, written in
  one transaction before the epic is filed, so two sessions that start together file one epic. `--again` files a
  new one from the source as it is now.
- **The source hears back twice**: when the plan is filed, and when the epic is done or cancelled. `[cards]
  source_comment = false` turns that off; a table `{ planned = "...", done = "...", cancelled = "..." }` sets the
  text, with `{epic}`, `{url}`, `{source}` and `{tree}` filled in.
"""
from __future__ import annotations

from pathlib import Path

from .state import key_path
from .taskspec import CardError, TaskCard, extract_yaml, render_body
from .util import iso, read_json, write_json

FOLDER = "sources"
WRITE_ACCESS = ("OWNER", "MEMBER", "COLLABORATOR")       # GitHub's author_association of people who can write
MARK = "<!-- fm:source-note -->"                         # ends every comment Workcard posts on a source
BODY_CHARS, COMMENT_CHARS, MAX_COMMENTS = 20_000, 4_000, 40
HEADING = "## Source:"
TEXTS = {
    "planned": ("Workcard: this was planned as {epic} ({url}). Nothing runs until that plan is approved.\n\n{tree}"),
    "done": "Workcard: the work planned from this issue is done: every card under {epic} ({url}) is accepted or merged.",
    "cancelled": "Workcard: the work planned from this issue was cancelled ({epic}, {url}).",
}


class SourceError(CardError):
    """A source that cannot be planned from, with the reason for the person."""


def split(key: str) -> tuple[str, int]:
    repo, _, n = str(key or "").strip().rpartition("#")
    if not repo or "/" not in repo or not n.isdigit():
        raise SourceError(f"a source is an issue, as owner/repo#number (got {key!r})")
    return repo, int(n)


def url(key: str) -> str:
    repo, n = split(key)
    return f"https://github.com/{repo}/issues/{n}"


def _file(root: Path, key: str) -> Path:
    return Path(root) / FOLDER / f"{key_path(key)}.json"


def record(control, key: str) -> dict:
    """What the control repo knows of a source: {} when it was never planned."""
    return read_json(_file(control.root, key), {}) or {}


def _shown(text, limit: int) -> str:
    """A person's text as it goes into a card's notes: HTML comments become visible text (the card marker is one, and
    what GitHub hides from a reader must not be hidden from the one who approves the plan), and it is cut at `limit`."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip().replace("<!--", "&lt;!--")
    return text if len(text) <= limit else text[:limit] + "\n[workcard] cut here; the rest is in the source"


def _comments(queue, issue) -> tuple[list[dict], int]:
    """(the comments to copy, how many were left out): those of the source's author and of people with write access."""
    try:
        every = [c for c in queue.comments_detail(issue.repo, issue.number) if isinstance(c, dict)]
    except Exception:
        return [], 0
    every = [c for c in every if MARK not in str(c.get("body") or "")]           # Workcard's own notes to the author
    mine = [c for c in every if (c.get("author") and c.get("author") == issue.author)
            or str(c.get("association") or "").upper() in WRITE_ACCESS]
    return mine[:MAX_COMMENTS], len(every) - len(mine[:MAX_COMMENTS])


def notes(queue, issue) -> str:
    """The epic's notes: the source as its author wrote it, copied now."""
    key = issue.key
    lines = [f"{HEADING} {key}: {' '.join(issue.title.split())}", "",
             f"{url(key)}" + (f", opened by {issue.author}" if issue.author else "")
             + f". Copied {iso()[:10]}; later edits of the source are not followed.", "",
             _shown(issue.body, BODY_CHARS) or "(the source has no text)"]
    kept, left_out = _comments(queue, issue)
    if kept:
        lines += ["", "### Comments on the source"]
        for c in kept:
            who = str(c.get("author") or "someone")
            role = "author" if who == issue.author else str(c.get("association") or "").lower()
            lines += ["", f"**{who}**" + (f" ({role})" if role else "") + (f", {str(c.get('at'))[:10]}" if c.get("at") else "") + ":",
                      "", _shown(c.get("body"), COMMENT_CHARS)]
    if left_out:
        lines += ["", f"{left_out} other comment(s) were not copied: they are not by the source's author or by someone "
                      f"with write access to {issue.repo}."]
    return "\n".join(lines)


def adopt(cfg, queue, control, source: str, into: str | None = None, again: bool = False, by: str = "",
          size: str = "epic") -> tuple[str, int]:
    """File the epic for a source and return (its repo, its number). SourceError when the source is a card already,
    or was planned before (unless `again`): the message names the epic that exists."""
    repo, n = split(source)
    key = f"{repo}#{n}"
    into = into or repo
    issue = queue.get(repo, n)
    if extract_yaml(issue.body) is not None:           # a card, even one that does not parse: fix it, do not copy it
        raise SourceError(f"{key} is a card already: plan it as it is (work plan {key})")
    out: dict = {}

    def claim(root):
        rec = read_json(_file(root, key), {}) or {}
        if rec.get("epic") and not again:
            out["why"] = (f"{key} was planned before, as {rec['epic']}. Plan that card (work plan {rec['epic']}), or "
                          f"file a new epic from the source as it is now with --again")
            return False
        if rec.get("filing") and not rec.get("epic") and not again:
            out["why"] = (f"{key} is being planned right now (by {rec['filing'].get('by') or 'someone'}, since "
                          f"{rec['filing'].get('at')}). If that stopped half-way, use --again")
            return False
        rec.update(source=key, filing={"by": by, "at": iso(), "into": into})
        write_json(_file(root, key), rec)
        return True
    if control.transact(claim, f"source {key}: planning") is False:
        raise SourceError(out.get("why") or f"{key} could not be planned")

    card = TaskCard.model_validate({"goal": f"Deliver what {key} asks for: {' '.join(issue.title.split())}"[:300],
                                    "size": size, "source": key, "repo": repo if into != repo else None})
    try:
        number = queue.create(into, issue.title, render_body(card, notes(queue, issue)), ["fm:proposed"])
    except Exception:
        def release(root):
            rec = read_json(_file(root, key), {}) or {}
            rec.pop("filing", None)
            write_json(_file(root, key), rec)
        control.transact(release, f"source {key}: not planned")
        raise
    epic = f"{into}#{number}"

    def done(root):
        rec = read_json(_file(root, key), {}) or {}
        earlier = [e for e in [*(rec.get("epics") or []), rec.get("epic")] if e]
        rec.pop("filing", None)
        rec.update(source=key, epic=epic, epics=list(dict.fromkeys([*earlier, epic])), at=iso(), by=by, told={})
        write_json(_file(root, key), rec)
    control.transact(done, f"source {key}: planned as {epic}")
    return into, number


# -- telling the source ----------------------------------------------------------------------------------------------
def texts(cfg) -> dict | None:
    """`[cards] source_comment`: None when the comments are off, else {planned, done, cancelled} with the team's own
    text where it set one."""
    setting = (getattr(cfg, "cards", None) or {}).get("source_comment", True)
    if setting is False:
        return None
    own = setting if isinstance(setting, dict) else {}
    return {k: str(own.get(k) or v) for k, v in TEXTS.items()}


def setting_problems(value) -> list[str]:
    """What is wrong with `[cards] source_comment` ([] when fine)."""
    if isinstance(value, bool):
        return []
    if not isinstance(value, dict):
        return ["[cards] source_comment must be true, false or a table { planned = \"...\", done = \"...\", cancelled = \"...\" }"]
    bad = sorted(set(value) - set(TEXTS))
    out = [f"[cards] source_comment has an unknown key `{k}` (known: {', '.join(TEXTS)})" for k in bad]
    return out + [f"[cards] source_comment {k} must be text" for k in TEXTS if k in value and not isinstance(value[k], str)]


def tell(cfg, queue, control, card, epic: str, event: str, tree: str = "") -> bool:
    """Comment on the source of the epic `epic` (its `card`) that the plan was filed, or that the work is done or
    cancelled: once per event and epic, and only for the epic the source's record names. Returns whether it was said.
    Never raises: a source that cannot be reached must not stop a plan or a merge."""
    source = getattr(card, "source", None)
    said = texts(cfg)
    if not source or said is None or event not in TEXTS:
        return False
    try:
        repo, n = split(source)
        key = f"{repo}#{n}"
        out: dict = {}

        def mark(root):
            rec = read_json(_file(root, key), {}) or {}
            told = dict(rec.get("told") or {})
            if rec.get("epic") != epic or told.get(event):
                return False
            told[event] = iso()
            rec["told"] = told
            write_json(_file(root, key), rec)
            out["go"] = True
            return True
        if control.transact(mark, f"source {key}: {event}") is False or not out.get("go"):
            return False
        text = said[event].replace("{epic}", epic).replace("{url}", url(epic)).replace("{source}", key).replace("{tree}", tree).strip()
        queue.comment(repo, n, f"{text}\n\n{MARK}")
        return True
    except Exception:
        return False

"""Acceptance: a named reviewer accepts one exact verified commit.

- Only people in `reviewers` (team.toml) can accept; repository write access is not enough. With people configured
  (people.py) the directors and team owners are reviewers too, and a person accepts only what people.py allows.
- `work accept owner/repo#n --sha <sha>` refuses any SHA other than the verified one (its first 7+ characters will do), and refuses a commit with an
  open defect review unless given `--override-defect` (recorded on the acceptance).
- A GitHub PR approval counts only when the approver is a listed reviewer and approved that exact
  head commit (checked by the worker's reconciler).
- The accepted SHA is recorded in the control repo and kept reachable by a tag in the code repo,
  `fm/accepted/<owner>/<repo>/<n>`. Protect `fm/accepted/*` with a GitHub tag protection rule.
"""
from __future__ import annotations

import getpass
import shutil

from . import state
from .util import file_lock, run


class IdentityError(Exception):
    pass


def declared(cfg) -> bool:
    """Whether `identity` is a name the person gave, not one GitHub vouches for: the offline file queue has no
    GitHub login to ask."""
    return cfg.queue_backend != "github"


def identity(cfg) -> str:
    """Who is accepting, from an authenticated source only: the logged-in GitHub account. (No
    override: a self-declared name would let anyone with control-repo access act as a reviewer.)
    The offline file queue, used for demos and tests, takes WORKCARD_USER (or FOREMAN_USER), else the OS user. Such a
    name is `declared`: `accept` refuses it for a card that lives on GitHub."""
    if cfg.queue_backend != "github":
        from .names import getenv
        return (getenv("USER") or "").strip() or getpass.getuser()
    if not shutil.which("gh"):
        raise IdentityError("the GitHub CLI is needed to establish who you are: install gh and run gh auth login")
    p = run(["gh", "api", "user", "--jq", ".login"], check=False, timeout=30)
    if p.returncode != 0 or not p.stdout.strip():
        raise IdentityError("not logged in to GitHub: run gh auth login")
    return p.stdout.strip()


def tag_accepted(cfg, code_repo: str, tag: str, sha: str, move: bool = False) -> str | None:
    """Make refs/tags/<tag> point at sha in the code repo. Uses its own clone (never the worker's,
    so it cannot race a running worker's git operations). Returns an error, or None when the tag
    exists at exactly that commit (already there counts). `move`: a task the merge queue rebased was accepted
    before at another commit; only then is the tag moved."""
    rc = cfg.repo(code_repo)
    repo_dir = cfg.home / "repos-accept" / code_repo.replace("/", "__")
    try:
        with file_lock(repo_dir.parent / f"{repo_dir.name}.lock", timeout=600):
            if not (repo_dir / ".git").exists():
                repo_dir.parent.mkdir(parents=True, exist_ok=True)
                run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", rc.clone_url, str(repo_dir)],
                    timeout=3600)
            # --force: a tag that moved on the remote moves here too. Without it git refuses the whole fetch ("would
            # clobber existing tag"), and since Workcard moves fm/accepted/... itself for a rebased card, one such move
            # made every later `work accept` on this machine fail (2026-12-13).
            run(["git", "fetch", "-q", "--tags", "--force", "origin", "--prune"], cwd=repo_dir, timeout=900)
            existing = run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"], cwd=repo_dir, check=False)
            if existing.returncode == 0:
                current = existing.stdout.strip()
                if current == sha:
                    return None
                if not move:
                    return f"tag {tag} already points at {current[:12]}"
            p = run(["git", "push", "-q", "origin", f"{'+' if move else ''}{sha}:refs/tags/{tag}"], cwd=repo_dir,
                    check=False, timeout=300)
            return None if p.returncode == 0 else (p.stderr or p.stdout).strip()[-300:]
    except Exception as e:
        return str(e)


def accept(cfg, queue, control, key: str, sha: str, by: str, via: str = "work accept",
           override_defect: bool = False, say=None) -> tuple[bool, str]:
    """(ok, message). A card that is already accepted (by a team lead, or by you a minute ago) answers who accepted
    it, when and which commit, and counts as success: nothing is tagged, written or posted. `say(text)`, when given,
    hears what a slow step is waiting for."""
    from . import people
    from .util import slow_step
    # with people configured (people.py) the people rule decides, and its refusal says who may; it only lets through
    # a director or an owner of the card's team, who are reviewers too (people.reviewers)
    refused = people.check_card(cfg, control, queue, people.ACCEPT, key, login=by)   # None with no people configured
    if refused:
        return False, refused
    listed = people.reviewers(cfg)
    if not listed:
        return False, "no reviewers configured: add `reviewers = [\"<github login>\", ...]` with `work team edit`"
    if by.lower() not in {r.lower() for r in listed}:     # GitHub logins do not differ by case (people.py compares so too)
        return False, f"{by} is not a listed reviewer ({', '.join(listed)})"
    rec = control.task(key)
    already = state.already_accepted(rec, sha)
    if already:                                           # (True, who and when) or (False, refusal: another sha)
        return already
    # 2026-12-13: which queue a machine uses is its own setting, and with the file queue the name is whatever
    # WORKCARD_USER says. A home with `[queue] backend = "file"` and a team's control repo accepted that team's card
    # under any listed reviewer's name. A card whose pull request is on GitHub is accepted by a GitHub login.
    if declared(cfg) and str(rec.get("pr") or "").startswith(("https://", "http://")):
        return False, (f"refused: {key} is a GitHub card (its pull request is {rec['pr']}), and this machine uses the "
                       "offline file queue, where your name is only what you say it is. Accept it from a machine whose "
                       "`[queue] backend` is \"github\" and that is logged in with gh auth login.")
    verified = (rec.get("verified") or {}).get("sha")
    sha = state.resolve_sha(verified, sha)              # a unique prefix (7+ characters) of the verified commit
    if rec["state"] != "verified" or sha != verified:
        return control.accept(key, sha, by)                 # refuses, with the reason
    defects = state.open_defects(rec)
    if defects and not override_defect:
        return False, (f"refused: {key} has an open defect review on {sha}: "
                       + "; ".join(state.defect_line(d) for d in defects)
                       + f". Get it fixed, or accept anyway with an explicit override (`work accept {key} --sha {sha} --override-defect`, "
                         "or the dashboard's Accept despite defect).")
    repo, _, n = key.rpartition("#")
    tag = state.accepted_tag(key)
    args = (cfg, state.code_repo(rec), tag, verified)    # the tag first: acceptance must be backed by it
    # A tag at another commit is moved for a card the merge queue rebased, and for one with no acceptance on record:
    # that tag is what an acceptance left behind that was tagged and then refused, and it blocked every later one
    # with "tag ... already points at ..." (2026-12-13).
    move = bool(rec.get("rebased")) or not rec.get("accepted")
    with slow_step(say, f"tagging the accepted commit in {args[1]}..."):
        err = tag_accepted(*args, move=True) if move else tag_accepted(*args)
    if err:
        return False, f"not accepted: could not create tag {tag}: {err}"
    # Tagging can take minutes (a first clone). A defect review recorded meanwhile is not accepted over unseen.
    try:
        control.refresh()
        defects_now = state.open_defects(control.task(key))
    except Exception:
        defects_now = defects
    seen = {(d.get("role"), d.get("by"), d.get("note")) for d in defects}
    new = [d for d in defects_now if (d.get("role"), d.get("by"), d.get("note")) not in seen]
    if new:
        return False, (f"refused: a defect review of {key} on {sha} was recorded while it was being accepted: "
                       + "; ".join(state.defect_line(d) for d in new)
                       + f". Get it fixed, or accept anyway: work accept {key} --sha {sha} --override-defect")
    overrode = [{k: d.get(k) for k in ("role", "by", "note")} for d in defects]
    out: dict = {}
    if overrode:
        ok, msg = control.accept(key, sha, by, overrode=overrode, out=out)
    else:
        ok, msg = control.accept(key, sha, by, out=out)
    if not ok or out.get("already"):                      # someone accepted it while the tag was made: say who
        return ok, msg
    full = verified
    note = f" (tag {tag})"
    if overrode:
        note += f", overriding open defect review(s): {'; '.join(state.defect_line(d) for d in defects)}"
    followups = state.current_followups(rec)
    if followups:
        note += ", " + "; ".join(f"{r.get('role')} review by {r.get('by')} {state.verdict_text(r)}" for r in followups)
    try:
        with slow_step(say, "updating the GitHub issue..."):
            queue.set_state(repo, int(n), "accepted")
            queue.comment(repo, int(n), f"Workcard: accepted `{full}` by **{by}** via {via}{note}. Merging stays with a person.")
    except Exception as e:                                # control state is authoritative; labels catch up
        note += f"; GitHub not updated yet ({e})"
    return True, msg + note

"""People: who is at this machine, and which person may do what to a card.

Settings (team.toml, control repo):

    [studio]
    director = "alice"                 # or ["alice", "bob"]: signs off what no one else may, and edits settings
    coordinators = ["carol"]           # the Scrum Master level: releases, retries and cancels any card, accepts none

    [teams.engine]
    owners = ["dave", "erin"]          # the people who run this team: accept and release its cards

People are "configured" when at least one team has `owners` or `[studio] coordinators` is set. Until then nothing
here refuses anything: every command behaves as it did before people existed (the Northwind board runs that way).

Once people are configured:

    action                                    director   coordinator   owner of the card's team
    accept a verified card (work accept, PR)    yes        no            yes
    approve, retry, review-again, cancel      yes        yes           yes
    edit settings (work team edit, studio apply) yes       no            no
    a card that belongs to no team: the director and coordinators release it, only the director accepts it

This guards against mistakes, not against a hostile teammate: anyone with write access to the control repo can
still edit team.toml or a task record by hand. Agent paths (a lead's accept, the merge queue, the automatic
director, workers) never pass through here.

Who is at this machine (`whoami`): the environment variable FOREMAN_USER, else the logged-in GitHub account
(`gh api user`), remembered for WHOAMI_TTL_S in the Workcard home so a command does not ask GitHub every time.
`work accept` keeps its own, stricter identity (accept.identity: the GitHub login, never a declared name).
"""
from __future__ import annotations

import re
import shutil
import time

from . import names
from .util import read_json, run, write_json

ENV = "WORKCARD_USER"                  # FOREMAN_USER, its first name, is still read (names.getenv)
WHOAMI_TTL_S = 12 * 3600
LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")   # a GitHub login

ACCEPT, RELEASE, SETTINGS = "accept", "release", "settings"
VERBS = {ACCEPT: "accept", RELEASE: "approve, retry, cancel or send a review again for", SETTINGS: "change"}

_memo: dict[str, tuple[float, str | None]] = {}


# -- who is here --------------------------------------------------------------------------------------------------
def _gh_login() -> str | None:
    """The logged-in GitHub account, or None (no gh, not logged in, no network). Tests replace this."""
    if not shutil.which("gh"):
        return None
    try:
        p = run(["gh", "api", "user", "--jq", ".login"], check=False, timeout=20)
    except Exception:
        return None
    login = (p.stdout or "").strip() if p.returncode == 0 else ""
    return login if LOGIN.match(login) else None


def whoami(cfg) -> str | None:
    """The GitHub login of the person at this machine, or None when Workcard cannot tell.

    FOREMAN_USER first; else `gh api user`, only for the GitHub queue (the file queue of demos and tests has no
    GitHub), remembered in <home>/whoami.json for WHOAMI_TTL_S (a failed lookup is not remembered)."""
    env = (names.getenv(ENV) or "").strip()
    if env:
        return env
    if getattr(cfg, "queue_backend", "github") != "github":
        return None
    home = str(getattr(cfg, "home", "") or "")
    hit = _memo.get(home)
    if hit and time.time() - hit[0] < WHOAMI_TTL_S:
        return hit[1]
    path = cfg.home / "whoami.json" if home else None
    rec = read_json(path) if path else None
    if isinstance(rec, dict) and rec.get("login") and time.time() - float(rec.get("at") or 0) < WHOAMI_TTL_S:
        _memo[home] = (float(rec["at"]), str(rec["login"]))
        return str(rec["login"])
    login = _gh_login()
    if login:
        _memo[home] = (time.time(), login)
        if path:
            try:
                write_json(path, {"login": login, "at": time.time()})
            except OSError:
                pass
    return login


def source(cfg) -> str:
    """Where whoami's answer came from, in words."""
    if (names.getenv(ENV) or "").strip():
        return f"from the {ENV} variable"
    return "from GitHub (gh api user)" if getattr(cfg, "queue_backend", "github") == "github" else "unknown"


# -- the settings --------------------------------------------------------------------------------------------------
def _names(value) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if isinstance(x, str) and x.strip()]
    return []


def _studio(cfg) -> dict:
    return dict(getattr(cfg, "studio", None) or {})


def directors(cfg) -> list[str]:
    """`[studio] director` (one login or a list); without one, the `reviewers` list, as the dashboard shows it."""
    return _names(_studio(cfg).get("director")) or list(getattr(cfg, "reviewers", None) or [])


def coordinators(cfg) -> list[str]:
    return _names(_studio(cfg).get("coordinators"))


def owners(team) -> list[str]:
    return list(getattr(team, "owners", None) or []) if team is not None else []


def configured(cfg) -> bool:
    """People rules apply: some team has owners, or there are coordinators. Otherwise everything is as before."""
    from . import studio
    return bool(coordinators(cfg)) or any(t.owners for t in studio.teams(cfg).values())


def reviewers(cfg) -> list[str]:
    """Who may accept at all (accept.accept, PR approvals): `reviewers`, plus, with people configured, the directors
    and every team's owners (accept.accept then checks the card's team)."""
    out = list(getattr(cfg, "reviewers", None) or [])
    if configured(cfg):
        from . import studio
        for name in directors(cfg) + [o for t in studio.teams(cfg).values() for o in t.owners]:
            if name not in out:
                out.append(name)
    return out


def roles(cfg, login: str | None) -> dict:
    """{"director": bool, "coordinator": bool, "owns": [team ids]} for a login."""
    from . import studio
    if not login:
        return {"director": False, "coordinator": False, "owns": []}
    low = login.lower()
    return {"director": low in {d.lower() for d in directors(cfg)},
            "coordinator": low in {c.lower() for c in coordinators(cfg)},
            "owns": [tid for tid, t in studio.teams(cfg).items() if low in {o.lower() for o in t.owners}]}


def allowed(cfg, action: str, team=None) -> list[str]:
    """The logins that may take `action` on a card of `team` (None: a card no team owns, or a settings change)."""
    if action == SETTINGS:
        return directors(cfg)
    out = list(directors(cfg))
    if action == RELEASE:
        out += coordinators(cfg)
    if team is not None:
        out += owners(team)
    seen, uniq = set(), []
    for x in out:
        if x.lower() not in seen:
            seen.add(x.lower())
            uniq.append(x)
    return uniq


def _who_may(cfg, action: str, team) -> str:
    parts = []
    if directors(cfg):
        parts.append(f"the director ({', '.join(directors(cfg))})")
    if action == RELEASE and coordinators(cfg):
        parts.append(f"a coordinator ({', '.join(coordinators(cfg))})")
    if action != SETTINGS and team is not None and owners(team):
        parts.append(f"an owner of the {team.name} team ({', '.join(owners(team))})")
    if not parts:
        return "nobody is named who may"
    return "only " + (" or ".join(parts) if len(parts) < 3 else ", ".join(parts[:-1]) + " or " + parts[-1]) + " may"


def refusal(cfg, action: str, team=None, login: str | None = None, what: str = "") -> str | None:
    """None when `login` may take `action` (always None with no people configured), else the refusal in words:
    who may, and who Workcard thinks you are."""
    if not configured(cfg):
        return None
    if action == SETTINGS and not directors(cfg):
        return None                                  # no director named: nobody to keep it for (problems() says so)
    what = what or ("the team settings" if action == SETTINGS else "this card")
    if not login:
        return (f"refused: Workcard cannot tell who you are, and people are configured in team.toml, so it must know "
                f"before you {VERBS[action]} {what}. Set {ENV} to your GitHub login, or run gh auth login.")
    if login.lower() in {x.lower() for x in allowed(cfg, action, team)}:
        return None
    where = "" if action == SETTINGS else (f" (team {team.name})" if team is not None else " (it belongs to no team)")
    return (f"refused: {_who_may(cfg, action, team)} {VERBS[action]} {what}{where}; you are {login}. "
            f"Ask one of them, or see `work whoami`.")


# -- the card's team -----------------------------------------------------------------------------------------------
def team_of(cfg, control, queue, key: str, issue=None, card=None):
    """The team a card belongs to: its task record's team, else its card (studio.team_for). None when no team."""
    from . import studio
    ts = studio.teams(cfg)
    if not ts:
        return None
    try:
        rec = control.task(key) if control is not None else {}
    except Exception:
        rec = {}
    tid = (rec or {}).get("team")
    if tid and tid in ts:
        return ts[tid]
    try:
        if issue is None:
            repo, _, n = key.rpartition("#")
            issue = queue.get(repo, int(n))
        if card is None:
            from .taskspec import parse_card
            card = parse_card(issue.body)
    except Exception:
        return None
    return studio.team_for(cfg, issue.labels, card)


def check_card(cfg, control, queue, action: str, key: str, login: str | None = None, issue=None, card=None) -> str | None:
    """refusal() for one card, finding its team and (when needed) who is here. None: go ahead."""
    if not configured(cfg):
        return None
    team = team_of(cfg, control, queue, key, issue, card)
    return refusal(cfg, action, team, login if login is not None else whoami(cfg), key)


def tree_refusal(cfg, control, queue, repo: str, n: int) -> str | None:
    """`work approve` releases a card's open sub-issues (the card itself when it has none): with people configured the
    person here must be allowed to release every one of them. None, or one refusal naming each card refused."""
    if not configured(cfg):
        return None
    from .planner import descendants
    issues = queue.list(repo)
    kids = [i for i in descendants(issues, n) if not i.closed]
    pool = kids or [i for i in issues if i.number == n] or [queue.get(repo, n)]
    login = whoami(cfg)
    refused = [r for r in (check_card(cfg, control, queue, RELEASE, i.key, login=login, issue=i) for i in pool) if r]
    if not refused:
        return None
    if len(refused) == 1:
        return refused[0]
    return (f"refused: {len(refused)} of the {len(pool)} card(s) under {repo}#{n} are not yours to release:\n  "
            + "\n  ".join(refused))


def describe(cfg, login: str | None) -> list[str]:
    """`work whoami`: who you are, your role and what you may do, in lines."""
    from . import studio
    ts = studio.teams(cfg)
    out = [f"{login or 'unknown'}  ({source(cfg) if login else f'set {ENV} or run gh auth login'})"]
    if not configured(cfg):
        out.append("No people are configured in team.toml (no team has owners and there are no coordinators), so "
                   "every command works for everyone at a machine, as before.")
        if login and login.lower() in {d.lower() for d in directors(cfg)}:
            out.append("You are named the director.")
        return out
    r = roles(cfg, login)
    names = [ts[t].name for t in r["owns"]]
    role = (["director"] if r["director"] else []) + (["coordinator"] if r["coordinator"] else []) \
        + ([f"owner of {', '.join(names)}"] if names else [])
    out.append("role: " + ("; ".join(role) if role else "none (you are not named in team.toml)"))
    may = []
    if r["director"]:
        may += ["accept any card", "approve, retry, cancel or send a review again for any card", "change the settings"]
    else:
        if r["coordinator"]:
            may.append("approve, retry, cancel or send a review again for any card (accepting is not yours)")
        if names and not r["coordinator"]:
            may.append(f"approve, retry, cancel or send a review again for cards of {', '.join(names)}")
        if names:
            may.append(f"accept cards of {', '.join(names)}")
    out.append("may: " + ("; ".join(may) if may else "nothing that changes a card"))
    return out

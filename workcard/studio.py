"""The studio: teams with their own leads, all reporting to Workcard, and you directing.

A team is defined in `team.toml` (the control repo, so write access to it stays the trust anchor: a team's
right to accept work can never come from a file an agent may edit):

    [studio]
    name = "Northwind"
    director = "alice"                         # who signs off what the teams may not
    high_risk = ["server/src/Northwind.Contracts/**", "**/Migrations/**"]   # always yours

    [teams.classes]
    title = "Classes & Combat"
    mission = "Class Paths, abilities and their balance"
    lanes = ["content"]                         # issue labels lane:<x> that belong to the team
    paths = ["server/content/classes/**", "docs/design/classes.md"]
    skills = ["add-class-path"]                 # .claude/skills/<name>/SKILL.md in the code repo
    lead = "claude"                             # the vendor that runs the lead's reviews
    accept = "medium"                           # the lead may accept up to this risk: none | low | medium | high
                                                # (high never covers high_risk paths, surprise binaries or checks that
                                                # prove nothing, and needs a non-empty require_reviews)
    require_reviews = ["independent"]           # other review roles that must pass first

A task belongs to the team named in its card (`team:`), else to the team of its `lane:<x>` label, else to the
team whose paths its scope falls in. When a task verifies, Workcard scores its risk (risk.py). If the team has
a lead and the risk is within the team's `accept` level, the lead reviews the exact commit with the team's
skills and, on a pass, accepts it in the team's name. Everything else comes to the director.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import config
from . import risk as risk_mod
from . import state
from .util import match_any, scopes_overlap

ACCEPT_LEVELS = ("none", "low", "medium", "high")
RISK_RANK = {"low": 0, "medium": 1, "high": 2}


@dataclass
class Team:
    id: str
    title: str = ""
    mission: str = ""
    lanes: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    high_risk: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    lead: str = ""
    accept: str = "none"
    require_reviews: list[str] = field(default_factory=list)
    risk: dict = field(default_factory=dict)
    owners: list[str] = field(default_factory=list)      # the people who run this team (people.py), GitHub logins
    trial: bool = False                                  # the lead accepts nothing yet; what it would have is recorded
    review_min_tier: dict = field(default_factory=dict)  # {role: tier} from `[reviews.<role>] min_tier` (reviews_for)

    @property
    def name(self) -> str:
        return self.title or self.id

    @property
    def level(self) -> str:
        """The accept level that applies: `high` needs a second reader (2026-11-25), so with no `require_reviews` it is
        medium. `work doctor` names the team (problems())."""
        return "medium" if self.accept == "high" and not self.require_reviews else self.accept

    def reviews_for(self, tier: str | None) -> list[str]:
        """The `require_reviews` roles a commit of this risk tier needs: a role with `[reviews.<role>] min_tier` is
        left out below that tier (2026-12-11: every role reviewed every commit, low risk included, after its checks
        had passed; `work stats --reviews` shows what a role catches per tier). An unknown tier needs every role."""
        rank = RISK_RANK.get(tier or "")
        return [r for r in self.require_reviews
                if rank is None or self.review_min_tier.get(r) not in RISK_RANK
                or rank >= RISK_RANK[self.review_min_tier[r]]]

    def may_accept(self, tier: str | None, assessed: dict | None = None) -> bool:
        """Whether the lead may accept work of this risk tier on its own. A change with `director_only` set (a
        high_risk path, a surprise binary, checks that prove nothing) stays a person's even on an `accept = "high"`
        team; size, deletes and files outside the team's paths do not."""
        if not self.lead or self.accept not in ACCEPT_LEVELS or self.accept == "none" or tier not in RISK_RANK:
            return False
        if tier == "high" and director_only(assessed):
            return False
        return RISK_RANK[tier] <= RISK_RANK[self.level]


def director_only(assessed) -> bool:
    """Whether a measured risk holds a reason no lead may accept. A record measured before the field existed has
    `director` but no `director_only`; one with neither was measured before 2026-11-09: a person decides."""
    if not isinstance(assessed, dict):
        return True
    if "director_only" in assessed:
        return bool(assessed["director_only"])
    return bool(assessed.get("director", ["measured before 2026-11-09"]))


def teams(cfg) -> dict[str, Team]:
    out = {}
    roles = getattr(cfg, "reviews", None) or {}
    min_tier = {r: str(rc["min_tier"]).strip().lower() for r, rc in roles.items()
                if isinstance(rc, dict) and rc.get("min_tier") is not None and r != "lead"}
    for tid, t in (getattr(cfg, "teams", None) or {}).items():
        t = dict(t or {})
        accept = str(t.get("accept", "none")).lower()
        out[tid] = Team(id=tid, title=t.get("title", ""), mission=t.get("mission", ""),
                        lanes=list(t.get("lanes", [])), paths=list(t.get("paths", [])),
                        high_risk=list(t.get("high_risk", [])), skills=list(t.get("skills", [])),
                        lead=t.get("lead", ""), accept=accept if accept in ACCEPT_LEVELS else "none",
                        require_reviews=list(t.get("require_reviews", [])),
                        risk=dict(t.get("risk") or {}) if isinstance(t.get("risk"), dict) else {},
                        owners=[str(x).strip() for x in t.get("owners") or [] if isinstance(x, str) and x.strip()]
                        if isinstance(t.get("owners"), list) else [],
                        trial=t.get("trial") is True, review_min_tier=min_tier)
    return out


def problems(data: dict) -> list[str]:
    """What is wrong with the studio and team settings of a parsed team.toml, in words.

    2026-11-09: a misspelt `accept` silently became "none", so every lead accepted nothing and the board waited on
    the director all day. `work team edit` and `work studio apply` now refuse such a file and `work doctor` fails on it."""
    out = []
    from .config import machine_only
    local = machine_only(data)
    if local:                                    # 2026-11-28: they were applied to every machine; now ignored (config.load)
        out.append(f"{', '.join(local)} cannot be set in team.toml: every machine reads this file, and "
                   f"{'this key describes' if len(local) == 1 else 'these keys describe'} one machine. Remove "
                   f"{'it' if len(local) == 1 else 'them'} here and set {'it' if len(local) == 1 else 'them'} in that "
                   f"machine's worker.toml")
    lanes = data.get("lanes")
    if lanes is not None and not (isinstance(lanes, list) and all(isinstance(x, str) and x.strip() for x in lanes)):
        out.append(f"lanes = {lanes!r} must be a list of milestone names, e.g. lanes = [\"Upkeep\"]")
    st = data.get("studio") or {}
    out += risk_mod.limit_problems("[studio.risk]", st.get("risk") if isinstance(st, dict) else None)
    if isinstance(st, dict):
        out += login_problems("[studio] director", st.get("director"), allow_one=True)
        out += login_problems("[studio] coordinators", st.get("coordinators"))
    for tid, t in (data.get("teams") or {}).items():
        if not isinstance(t, dict):
            out.append(f"[teams.{tid}] must be a table")
            continue
        out += login_problems(f"[teams.{tid}] owners", t.get("owners"))
        if "accept" in t and str(t["accept"]).lower() not in ACCEPT_LEVELS:
            out.append(f"[teams.{tid}] accept = {t['accept']!r} is not a level (use {', '.join(ACCEPT_LEVELS)})")
        if not isinstance(t.get("trial", False), bool):
            out.append(f"[teams.{tid}] trial = {t['trial']!r} must be true or false")
        elif t.get("trial") and not (t.get("lead") and t.get("accept")):      # accept = "none" written out is a choice
            out.append(f"[teams.{tid}] trial = true shows what the lead would accept: it needs a `lead` and an `accept` level")
        out += risk_mod.limit_problems(f"[teams.{tid}.risk]", t.get("risk"))
        if str(t.get("accept", "")).lower() == "high" and not t.get("require_reviews"):
            out.append(f"[teams.{tid}] accept = \"high\" needs at least one entry in require_reviews (a second reader, "
                       f"e.g. [\"independent\"]); until then its lead accepts at most medium")
    from .taskspec import cards_problems
    out += cards_problems(data.get("cards"))
    from . import teamchecks
    defaults = data.get("defaults")
    out += teamchecks.problems(defaults.get("checks") if isinstance(defaults, dict) else None)
    from . import testproof
    out += testproof.problems(defaults)
    from . import reposetup
    out += reposetup.problems(data)
    from .mergeq import path_check_problems
    merge = data.get("merge") or {}
    out += path_check_problems(merge.get("path_checks") if isinstance(merge, dict) else None)
    from .mergeq import merge_problems
    from .notify import notify_problems
    out += merge_problems(merge) + notify_problems(data.get("notify"))
    from .flow import problems as flow_problems
    out += flow_problems(data.get("flow"))
    from .autoupdate import problems as update_problems
    out += update_problems(data.get("update"))
    from .limits import problems as limit_problems
    out += limit_problems(data)
    from .config import adapter_effort_problems, adapter_slot_problems
    out += adapter_slot_problems(data) + adapter_effort_problems(data) + review_role_problems(data)
    return out


def review_role_problems(data: dict) -> list[str]:
    """What is wrong with the `[reviews.<role>] min_tier` settings of a parsed team.toml ([] when fine)."""
    out = []
    for role, rc in ((data or {}).get("reviews") or {}).items():
        if not isinstance(rc, dict) or rc.get("min_tier") is None:
            continue
        if role == "lead":
            out.append("[reviews.lead] min_tier: the lead's reach is set by its team's `accept`, not here (leave it out)")
        elif str(rc["min_tier"]).strip().lower() not in RISK_RANK:
            out.append(f"[reviews.{role}] min_tier = {rc['min_tier']!r} is not a risk tier (use {', '.join(RISK_RANK)})")
    return out


def login_problems(where: str, value, allow_one: bool = False) -> list[str]:
    """A list of GitHub logins (or, with allow_one, one login), each written once. [] when left out."""
    from .people import LOGIN
    if value is None:
        return []
    shape = "a GitHub login or a list of them" if allow_one else "a list of GitHub logins"
    items = [value] if allow_one and isinstance(value, str) else value
    if not isinstance(items, list):
        return [f"{where} = {value!r} must be {shape}, e.g. [\"alice\", \"bob\"]"]
    bad = [x for x in items if not isinstance(x, str) or not LOGIN.match(x.strip())]
    if bad:
        return [f"{where}: {', '.join(repr(x) for x in bad)} is not a GitHub login (letters, digits and dashes, "
                f"at most 39); {where.split()[-1]} must be {shape}"]
    low = [x.strip().lower() for x in items]
    twice = sorted({x for x in low if low.count(x) > 1})
    return [f"{where} names {', '.join(twice)} twice"] if twice else []


def people_warnings(data: dict) -> list[str]:
    """What looks wrong about the people in a parsed team.toml without being invalid: shown by `work team edit`,
    `work studio apply` and `work doctor`, never a reason to refuse a save. [] while no people are configured."""
    st = data.get("studio") if isinstance(data.get("studio"), dict) else {}
    ts = {tid: t for tid, t in (data.get("teams") or {}).items() if isinstance(t, dict)}
    has_owners = {tid for tid, t in ts.items() if isinstance(t.get("owners"), list) and t["owners"]}
    if not has_owners and not st.get("coordinators"):
        return []
    director = st.get("director") or data.get("reviewers")
    out = []
    if not director:
        out.append("people are configured but no [studio] director is named: nobody may accept a card that belongs "
                   "to no team, and anyone may change the settings")
    for tid, t in ts.items():
        accept = str(t.get("accept", "none")).lower()
        lead_accepts = bool(t.get("lead")) and accept != "none"
        if tid not in has_owners and not lead_accepts and not director:
            out.append(f"[teams.{tid}] has accept = \"{accept}\" (or no lead), no owners and there is no director: "
                       f"nobody may accept its cards; add owners = [\"<login>\"]")
        elif tid not in has_owners and not lead_accepts:
            out.append(f"[teams.{tid}] has no owners and its lead accepts nothing, so every one of its cards waits for "
                       f"the director; add owners = [\"<login>\"] if a person runs this team")
    return out


def risk_limits(cfg, team: "Team | None") -> dict:
    """The risk thresholds for a team's work: [studio.risk], then [teams.<id>.risk]."""
    return risk_mod.merged_limits(studio(cfg).get("risk"), team.risk if team else None)


def studio(cfg) -> dict:
    return dict(getattr(cfg, "studio", None) or {})


def team_for(cfg, labels: list[str] | None, card) -> Team | None:
    """The team a task belongs to: its card's `team`, else its lane label, else where its scope falls."""
    ts = teams(cfg)
    if not ts:
        return None
    explicit = getattr(card, "team", None) if card is not None else None
    if explicit:
        return ts.get(explicit)
    lanes = [l.split(":", 1)[1] for l in labels or [] if l.startswith("lane:")]
    by_lane = [t for t in ts.values() if set(t.lanes) & set(lanes)]
    if len(by_lane) == 1:
        return by_lane[0]
    scope = list(getattr(getattr(card, "scope", None), "paths", []) or []) if card is not None else []
    candidates = by_lane or list(ts.values())
    if scope and scope != ["**"]:
        matched = [t for t in candidates if t.paths and all(match_any(p, t.paths) or scopes_overlap([p], t.paths)
                                                           for p in scope)]
        if len(matched) >= 1:
            return max(matched, key=lambda t: sum(match_any(p, t.paths) for p in scope))
    elif scope and (whole := [t for t in candidates if "**" in t.paths]):
        return whole[0]                            # a card for the whole repository: the team that owns all of it
    return by_lane[0] if by_lane else None


def handed_to_person(cfg, rec: dict | None) -> str:
    """state.handed_to_person with the studio's own rule filled in: whether this task's team lead may accept its risk
    (a `high_risk` path or a tier above the team's level always waits for a person)."""
    rec = rec or {}
    team = teams(cfg).get(rec.get("team") or "")
    assessed = rec.get("risk") or {}
    may = team.may_accept(assessed.get("tier"), assessed) if team and assessed.get("tier") else None
    if team and team.trial and rec.get("state") == "verified" and on_trial(rec):
        return f"the {team.name} lead is on trial: a person accepts"
    return state.handed_to_person(rec, lead_may_accept=may)


def live_holds(cfg, rec: dict | None) -> dict:
    """What a task reserves against other cards right now (state.live_holds): a parked card frees its groups."""
    return state.live_holds(rec, handed_to_person(cfg, rec))


def on_trial(rec: dict | None) -> dict | None:
    """The record that a lead on trial would have accepted the verified commit, if it is there."""
    sha = ((rec or {}).get("verified") or {}).get("sha")
    return next((t for t in (rec or {}).get("trial") or [] if sha and t.get("sha") == sha), None)


def lead_identity(team: Team) -> str:
    """How a lead appears in acceptance and review records (never a GitHub login)."""
    return f"lead:{team.id}"


def decision(cfg, rec: dict, lookup, corrections: dict | None = None, dead=()) -> dict:
    """What happens to a verified task under the studio: {"owner": "lead" | "director" | "correction", "why", "team",
    "risk", "waits_for"}. Read by the dashboard too, so the reason you see is the rule that applied.

    With `corrections` (state.corrections_of), a task a correction was filed against is owned by that correction
    ("correction", with `wait` from state.correction_wait): it is on no one's desk, it lands with or waits on it.

    `owner` keeps its meanings ("director" is any person's desk). `waits_for` (2026-11-27) names the people that
    desk is: the team's owners when it has some, else the director(s); [] when no person is waited for. When the
    team has owners, the reason ends with them."""
    out = _decision(cfg, rec, lookup, corrections, dead)
    out["waits_for"] = []
    if out["owner"] == "director":
        from . import people
        team = teams(cfg).get(out.get("team") or "")
        if team is not None and team.owners:
            out["waits_for"] = list(team.owners)
            out["why"] = (out["why"] + "; " if out["why"] else "") +                 f"it waits for the {team.name} team's owners ({', '.join(team.owners)})"
        else:
            out["waits_for"] = people.directors(cfg)
    return out


def _decision(cfg, rec: dict, lookup, corrections: dict | None = None, dead=()) -> dict:
    ts = teams(cfg)
    team = ts.get(rec.get("team") or "")
    tier = (rec.get("risk") or {}).get("tier")
    sha = (rec.get("verified") or {}).get("sha")
    out = {"team": team.id if team else None, "risk": rec.get("risk"), "owner": "director", "why": ""}
    wait = state.correction_wait(rec.get("key"), corrections, lookup, dead, merge_queue_on(cfg)) \
        if corrections is not None else None
    if wait and wait["hides"]:
        out.update(owner="correction", why=wait["label"], wait=wait)
        return out
    if wait:                                   # its correction merged, yet it is still open: a person resolves it
        out.update(why=wait["label"], wait=wait)
        return out
    if not team:
        out["why"] = "no team owns it"
        return out
    gave_up = state.review_gave_up(rec, config.review_max_attempts(cfg), sha)
    if gave_up and not state.open_defects(rec):                                # its attempts are used up: a person decides (work why says how each ended)
        out["why"] = (f"the {', '.join(gave_up)} review ended without a verdict "
                      f"{config.review_max_attempts(cfg)} times and was not sent again: record one with work review, "
                      "or send it again with work review-again")
        return out
    if not tier:
        out["why"] = "verified before risk was measured"
        return out
    if not team.may_accept(tier, rec.get("risk") or {}):
        held = (rec.get("risk") or {}).get("director") or []
        out["why"] = (f"only a person may sign this off, whatever the team's level: {'; '.join(held)}"
                      if tier == "high" and team.accept == "high" and director_only(rec.get("risk")) and held
                      else f"high risk, and accept = \"high\" needs a second reader: the {team.name} team has no "
                           f"require_reviews, so its lead accepts at most medium"
                      if tier == "high" and team.accept == "high" and not team.require_reviews and team.lead
                      else f"{tier} risk is above what the {team.name} lead may accept ({team.level})"
                      if team.lead and team.accept != "none" else f"the {team.name} team has no accepting lead")
        return out
    reviews = [x for x in rec.get("reviews") or [] if x.get("sha") == sha]
    latest = {}
    for x in reviews:
        latest[x["role"]] = x
    if any(x["verdict"] == "defect" for x in latest.values()):
        from .mandate import capped
        cap = capped(rec, sha)
        if cap:                                # issue 106: the chain is at its cap, no correction was filed; decide it
            out.update(why=cap, cap=True)
            return out
        out["why"] = "a review found a defect: " + "; ".join(f"{x['role']}: {x.get('note', '')[:120]}"
                                                         for x in latest.values() if x["verdict"] == "defect")
        return out
    if not state.passed((latest.get("lead") or {}).get("verdict")):
        out.update(owner="lead", why=f"waiting for the {team.name} lead's review")
        return out
    missing = [role for role in team.reviews_for(tier) if not state.passed((latest.get(role) or {}).get("verdict"))]
    if missing:
        out.update(owner="lead", why="waiting for required reviews: " + ", ".join(missing))
        return out
    if state.stale_inputs(rec, lookup):
        out["why"] = "an upstream it was built on moved (rebuild first)"
        return out
    if team.trial:
        out.update(why=f"on trial: the {team.name} lead would have accepted this ({tier} risk, its review passed); you decide",
                   would_accept=True)
        return out
    out.update(owner="lead", why=f"{tier} risk, lead passed: accepted in the {team.name} team's name", accept=True)
    return out


def merge_queue_on(cfg) -> bool:
    from . import mergeq
    try:
        return mergeq.enabled(cfg)
    except Exception:
        return False


def review_needs(cfg, issues, cards, recs, mandated=()) -> dict:
    """The one rule for what needs a person's review, read by the dashboard (needs_you.review_count), the studio desk
    and `work status`, so their counts agree. Over open verified cards (the control repo's state, else the label):
    {"need": [keys a person reviews], "lead": [keys a team lead decides], "mandate": [keys feeding a mandate's
    candidate; the playable build is reviewed instead], "waiting": {key: correction_wait that hides it},
    "waits": {key: every correction_wait, stuck ones included}}. With teams, the studio desk decides (a mandate
    does not take a card off it); without, a mandated milestone's parts are not reviewed one by one."""
    recs = recs or {}
    waits = state.correction_waits(issues, cards, recs, merge_queue_on(cfg))
    hidden = {k: w for k, w in waits.items() if w["hides"]}
    studio_on = bool(teams(cfg))
    lookup = lambda k: recs.get(k) or {}
    corrections, dead = state.corrections_of(recs.values(), cards), {i.key for i in issues if i.closed}
    # corrections filed fm:proposed (no mandate, not auto-approved) wait for `work approve`: counted and named wherever
    # review is (2026-11-10b), and an original hidden behind one says so instead of looking handled
    from .mandate import waiting_corrections
    approve = [(i.key, f"{i.repo}#{orig}") for i, orig in waiting_corrections(issues, cards)]
    pending = {k for k, _ in approve}
    for w in list(waits.values()):
        if w.get("key") in pending and "NEEDS APPROVAL" not in w.get("label", ""):
            w["label"] = f"{w['label']}; it NEEDS APPROVAL: work approve {w['key']}"
    out = {"need": [], "lead": [], "mandate": [], "waiting": hidden, "waits": waits,
           "corrections": corrections, "dead": dead, "approve": approve}
    for i in issues:
        rec = recs.get(i.key) or {}
        st = rec.get("state") or i.state
        card = (cards or {}).get(i.key)
        if i.closed or card is None or st not in ("verified", "review"):
            continue
        if i.key in hidden:
            continue
        if studio_on:                          # the studio desk: verified work its lead may not take
            if st != "verified":
                continue
            if decision(cfg, rec, lookup, corrections, dead)["owner"] == "lead":
                out["lead"].append(i.key)
                continue
        elif getattr(card, "milestone", None) in set(mandated or ()):
            out["mandate"].append(i.key)
            continue
        out["need"].append(i.key)
    return out

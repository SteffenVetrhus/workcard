"""The automatic director (2026-11-26): an agent answers what a team lead may not decide, at once.

The director of a studio is a person (`[studio] director`). Everything a lead escalates waited until that person
next looked. With `[studio] director_agent = "<adapter>"` Workcard starts a director session by itself when a card
lands on the director's desk, and the person hears only about what is truly theirs:

    work director amend --note "<why>" [--replace-check "<old>" "<new>"]... [--add-scope <path>]... [--team <team>] [--host <host>]...
    work director retry --note "<guidance>"
    work director review-again --role <role> --note "<why>"
    work director correct --note "<the one finding to fix, as narrow as the card>"
    work director approve <key> --note "<why>"
    work director supersede <key> --by <key> --note "<why>"
    work director owner --note "<the decision the person must make, the options, the recommended one first>"

The agent director fixes cards and routing, never code, and it has no command that accepts, merges or cancels:
those stay the person's. It gets at most `[studio] director_turns` turns per card (default 2).

2026-11-28 (issue 112): three cards stood on the desk for 3 to 14 hours over a night because each needed a decision
this had no command for, so it said "needs the owner" every time. Now it may also file a narrow correction for a
defect on a verified card (`correct`, counted against `[cards] max_correction_depth`), release a card that was
filed as the blocked card's prerequisite or replacement (`approve`: same team and milestone, filed after it, still
proposed, a valid card, no `high_risk` path) and retire a blocked card for the card that replaces it (`supersede`,
which moves its dependents' wait to that card). And a card left on the desk while machines stand idle gets a fresh
turn (`alarm_due`), at most once an hour and outside the turn limit.

Everything here is pure: `wants_turn` decides whether a state gets a director turn, `read` turns a decision file
into a decision or the reason it is none, `plan` validates an amendment with the director's wider reach (it reuses
amend.plan, so a check that proves nothing or a `high_risk` path is refused by the same rules a lead meets). The
worker (`Worker._director_turn`) runs the session and applies the decision; whatever is refused, void or missing
falls through to what happened before: the card waits for the person.
"""
from __future__ import annotations

import re
import shlex
from datetime import datetime, timezone

from . import amend, state, studio, taskspec

ACTIONS = ("amend", "retry", "review-again", "correct", "approve", "supersede", "owner")
CARD_ACTIONS = ("approve", "supersede")     # the ones that name another card
DEFAULT_TURNS = 2
DEFAULT_IDLE_ALARM_MIN = 30.0               # `[studio] idle_alarm_minutes`; 0 turns the idle alarm off
ALARM_EVERY_MIN = 60.0                      # a card gets an idle-alarm turn at most this often
# What the automatic director hands to the person when a team names nothing else (`[studio] owner_only`).
OWNER_ONLY = ("a person-only (`high_risk`) path", "accepting, merging or cancelling work",
              "anything the repository's own rules for the director reserve for the owner")
UNDECIDED = "undecided"                     # the record's word for a turn that changed nothing
# What puts a card on the director's desk, and the state the card is in when it does. A new trigger is one line here
# and one call of Worker._director_turn at the place that produces it.
TRIGGERS = {
    "escalate": "blocked",                  # a lead's triage ended in escalate (also a refused amend, a retry over its limit)
    "no-triage": "blocked",                 # the lead's triage was void or gave no decision
    "review": "verified",                   # a dispatched review role ran out of attempts
}
LABEL = {"owner": "needs the owner", "correct": "narrow correction filed", "approve": "prerequisite released",
         "supersede": "superseded"}         # how an action reads in the comment's headline


def agent(cfg) -> str:
    """The adapter that runs the automatic director, or "" when the studio has none (then nothing here applies)."""
    name = studio.studio(cfg).get("director_agent")
    return name.strip() if isinstance(name, str) else ""


def turns(cfg) -> int:
    value = studio.studio(cfg).get("director_turns")
    try:
        n = int(value) if value is not None and not isinstance(value, bool) else DEFAULT_TURNS
    except (TypeError, ValueError):
        n = DEFAULT_TURNS
    return max(0, n)


def turns_used(rec: dict | None) -> int:
    try:
        return int((rec or {}).get("director_turns") or 0)
    except (TypeError, ValueError):
        return 0


def identity(cfg) -> str:
    return f"director-agent:{agent(cfg)}"


def has_defect(rec: dict | None) -> bool:
    """Whether a review of the card's verified commit found a defect (nobody can accept that commit as it is)."""
    rec = rec or {}
    sha = (rec.get("verified") or {}).get("sha")
    return bool(sha) and any(r.get("sha") == sha and r.get("verdict") == "defect" for r in rec.get("reviews") or []
                             if isinstance(r, dict))


def wants_turn(cfg, rec: dict | None, kind: str, team=None, alarm: bool = False) -> tuple[bool, str]:
    """(True, "") when a card in this state gets an automatic director turn now; else (False, why), where an empty
    `why` means it is simply not the automatic director's (nothing is said on the card) and a non-empty one is said.

    Not the automatic director's: a studio without `director_agent`, an unknown trigger, a card that has moved on,
    and a verified card that waits for the person's accept anyway (its risk or a `high_risk` path keeps it from its
    lead), unless a review found a defect on that commit: then nobody accepts it and a correction is the next move.
    Proposed cards and the merge queue never get here: no trigger names them. `alarm`: an idle-alarm turn, which
    is outside the turn limit (`alarm_due` paces it)."""
    if not agent(cfg) or kind not in TRIGGERS:
        return False, ""
    rec = rec or {}
    if rec.get("state") != TRIGGERS[kind]:
        return False, ""
    if kind == "review" and not has_defect(rec):
        risk = rec.get("risk") or {}
        if team is None or not team.may_accept(risk.get("tier"), risk):
            return False, ""
    if alarm:
        return True, ""
    limit, used = turns(cfg), turns_used(rec)
    if used >= limit:
        return False, f"it has had its {limit} turn(s) on this card ([studio] director_turns)"
    return True, ""


def clean_amend(raw) -> dict | None:
    """A director's amendment as {"checks", "scope_add", "team", "host"}, or None when it is not readable."""
    base = amend.clean(raw)
    if base is None:
        return None
    team, host = raw.get("team"), raw.get("host")
    if team is not None and not isinstance(team, str):
        return None
    if isinstance(host, str):
        host = [host]
    if host is not None and not (isinstance(host, list) and all(isinstance(h, str) for h in host)):
        return None
    return {**base, "team": (team or "").strip() or None, "host": [h.strip() for h in host or []]}


def has_change(am: dict | None) -> bool:
    return bool(am and (am["checks"] or am["scope_add"] or am["team"] or am["host"]))


def read(raw) -> tuple[dict | None, str]:
    """(decision, "") or (None, why it is none) for what a director session left in director.json. The decision is
    {"action", "note"} plus "amend" for an amend and "role" for review-again. Any other action is no decision:
    there is no accept, merge, approve, cancel, split or escalate here, whatever the file says."""
    if not isinstance(raw, dict) or not raw:
        return None, "no decision"
    action = raw.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        return None, (f"`{str(action)[:40]}` is not a director decision (only {', '.join(ACTIONS)})"
                      if action else "no decision")
    note = raw.get("note")
    if not isinstance(note, str) or not note.strip():
        return None, f"{action} without a note"
    out = {"action": action, "note": note.strip()[:3000]}
    given = raw.get("amend")
    if action == "amend":
        am = clean_amend(given if given is not None else {})
        if am is None:
            return None, "the amendment is not readable (checks: [{replace, with}], scope_add: [paths], team, host: [hosts])"
        if not has_change(am):
            return None, "amend names no check to replace, no path to add, no team and no host"
        out["amend"] = am
    elif given and has_change(clean_amend(given)):
        return None, f"--replace-check, --add-scope, --team and --host belong to `work director amend` only, not {action}"
    role = raw.get("role")
    if action == "review-again":
        if not isinstance(role, str) or not role.strip():
            return None, "review-again needs --role"
        out["role"] = role.strip()
    elif role:
        return None, f"--role belongs to `work director review-again` only, not {action}"
    target, by = raw.get("target"), raw.get("by")
    if target and action not in CARD_ACTIONS:
        return None, f"a card key belongs to `work director approve` and `work director supersede` only, not {action}"
    if by and action != "supersede":
        return None, f"--by belongs to `work director supersede` only, not {action}"
    if action == "approve":
        if card_number(target) is None:
            return None, "approve needs the card to release: work director approve <key> --note \"...\""
        out["target"] = str(target).strip()
    if action == "supersede":
        if card_number(by) is None:
            return None, "supersede needs --by <the card that replaces it>"
        if target and card_number(target) is None:
            return None, f"`{str(target)[:40]}` is not a card key"
        out["by"] = str(by).strip()
        if target:
            out["target"] = str(target).strip()
    return out, ""


def card_number(text) -> int | None:
    """The issue number of `12`, `#12` or `owner/repo#12`, else None."""
    m = re.fullmatch(r"(?:[\w.-]+/[\w.-]+)?#?(\d+)", str(text or "").strip())
    return int(m.group(1)) if m else None


def from_args(action: str, note: str, replace_check=None, add_scope=None, team=None, host=None, role=None,
              target=None, by=None) -> dict:
    """The raw decision of `work director <action> ...` as director.json holds it (validated by `read`)."""
    raw = {"action": action, "note": note}
    if replace_check or add_scope or team or host:
        raw["amend"] = {**amend.from_args(replace_check, add_scope), "team": team or None, "host": list(host or [])}
    if role:
        raw["role"] = role
    if target:
        raw["target"] = target
    if by:
        raw["by"] = by
    return raw


# -- releasing a prerequisite or a replacement (issue 112) -------------------------------------------------------------
def names_card(text: str, number: int) -> bool:
    """Whether `text` names issue `number` as `#12` (never as part of `#123`)."""
    return bool(re.search(rf"(?<![\w/])#{int(number)}(?!\d)", text or ""))


def linked(desk_issue, other_issue, lead_note: str = "") -> bool:
    """Whether `other_issue` was filed for the card on the desk: the lead's escalation names it, or its own title or
    text names the card on the desk."""
    return (names_card(lead_note, other_issue.number)
            or names_card(f"{other_issue.title}\n{other_issue.body}", desk_issue.number))


def risky_paths(cfg) -> list[str]:
    st, ts = studio.studio(cfg), studio.teams(cfg)
    return list(st.get("high_risk") or []) + [p for t in ts.values() for p in t.high_risk]


def trusted_filers(cfg, own_login: str | None = None) -> set[str]:
    """The GitHub logins whose proposed cards the automatic director may release, lower-cased: the people the team's
    settings name (the director, the coordinators, every team's owners, the reviewers) and the account this machine
    files cards as."""
    from . import people
    names = [*people.reviewers(cfg), *people.directors(cfg), *people.coordinators(cfg), *([own_login] if own_login else [])]
    return {str(n).lower() for n in names if n}


def release_problem(cfg, desk_issue, desk_team: str | None, desk_milestone: str | None, other_issue,
                    other_milestone: str | None, lead_note: str = "", filers: set[str] | None = None) -> str:
    """"" when the automatic director may release `other_issue` for the card on its desk, else why not. It is new
    work only in name: a card someone filed for exactly this card (`linked`), after it, in the same team and
    milestone, still proposed, that parses and passes the filing rules (issue 111) and touches no `high_risk` path.
    Anything else is the person's to approve.

    `filers` (trusted_filers; None where issues have no author, the offline file queue): the card must have been
    opened by one of them. 2026-12-13: nothing looked at who filed it. Its link to the desk card, its team and its
    milestone are all its own text, and `fm:proposed` is a label, so anyone who may open and label an issue could
    write a card the director agent then released, and a worker ran its checks."""
    from . import followups
    from .util import match_any
    n = other_issue.number
    if other_issue.repo != desk_issue.repo:
        return f"#{n} is in another repository"
    if filers is not None and str(getattr(other_issue, "author", None) or "").lower() not in filers:
        return (f"#{n} was opened by {getattr(other_issue, 'author', None) or 'an account GitHub did not name'}, who is "
                "not one of the team's people (the director, a coordinator, a team owner, a reviewer) or this "
                "machine's own account: a person approves it")
    if n <= desk_issue.number:
        return f"#{n} was filed before #{desk_issue.number}, so it was not filed for it"
    if other_issue.closed or other_issue.state != "proposed":
        return f"#{n} is {'closed' if other_issue.closed else 'fm:' + str(other_issue.state)}, not a proposed card"
    try:
        card = taskspec.parse_card(other_issue.body)
    except taskspec.CardError as e:
        return f"#{n} is not a valid card ({str(e)[:300]})"
    refused = taskspec.filing_errors(card, cfg)
    if refused:
        return f"#{n} is not a valid card ({'; '.join(refused)[:300]})"
    if not card.claimable:
        return f"#{n} is size {card.size}: it must be planned into S/M cards first"
    if followups.is_collecting(other_issue):
        return f"#{n} is a Follow-ups card: a person sets its scope and releases it"
    if not linked(desk_issue, other_issue, lead_note):
        return (f"nothing ties #{n} to #{desk_issue.number}: the lead's escalation does not name it and it does not "
                f"name #{desk_issue.number}")
    team = studio.team_for(cfg, getattr(other_issue, "labels", []), card)
    if (team.id if team else None) != desk_team:
        return f"#{n} belongs to team {team.id if team else 'none'}, not {desk_team or 'none'}"
    if (other_milestone or None) != (desk_milestone or None):
        return f"#{n} is in milestone {other_milestone or 'none'}, not {desk_milestone or 'none'}"
    risky = risky_paths(cfg)
    hit = [p for p in card.scope.paths if risky and (match_any(p, risky) or p in ("**", "*"))]
    if hit:
        return f"#{n} touches a person-only (`high_risk`) path: {', '.join(hit[:3])}"
    return ""


# -- the idle alarm (issue 112) ----------------------------------------------------------------------------------------
def idle_alarm_minutes(cfg) -> float:
    """`[studio] idle_alarm_minutes` (default 30); 0 or less turns the idle alarm off."""
    value = studio.studio(cfg).get("idle_alarm_minutes")
    try:
        return float(value) if value is not None and not isinstance(value, bool) else DEFAULT_IDLE_ALARM_MIN
    except (TypeError, ValueError):
        return DEFAULT_IDLE_ALARM_MIN


def _at(text) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def desk_trigger(rec: dict | None, max_attempts: int) -> dict | None:
    """The trigger a card still on the director's desk would be looked at again with, or None when it is not there:
    a blocked card its lead escalated (or could not triage) on the run it is still on, and a verified card with a
    review that ran out of attempts."""
    rec = rec or {}
    gen = rec.get("generation")
    if rec.get("state") == "blocked":
        tri = next((t for t in reversed(rec.get("triage") or []) if isinstance(t, dict)), None)
        if tri and tri.get("generation") == gen and tri.get("action") == "escalate":
            return {"kind": "escalate", "entry": tri}
        said = next((e for e in reversed(rec.get("director") or [])
                     if isinstance(e, dict) and e.get("generation") == gen), None)
        if said and said.get("trigger") in ("escalate", "no-triage"):
            return {"kind": said["trigger"], "entry": tri or {}, "why": "no lead decision is on record"}
        return None
    if rec.get("state") == "verified":
        sha = (rec.get("verified") or {}).get("sha")
        gave = state.review_gave_up(rec, max_attempts, sha)
        if gave:
            role, line = next(iter(gave.items()))
            return {"kind": "review", "role": role, "sha": sha, "line": line}
    return None


def desk_since(rec: dict | None) -> datetime | None:
    """When the card landed on the desk on its current run: the first of the lead's escalation and the automatic
    director's own turns of that generation."""
    rec = rec or {}
    gen = rec.get("generation")
    times = [_at(e.get("at")) for e in (rec.get("triage") or []) + (rec.get("director") or [])
             if isinstance(e, dict) and e.get("generation") == gen]
    times = [t for t in times if t]
    return min(times) if times else None


def alarm_due(cfg, rec: dict | None, at: datetime) -> bool:
    """Whether a card on the desk gets an idle-alarm turn now: it has been there for `[studio] idle_alarm_minutes`
    and its last alarm turn (`director_alarm_at`) is at least an hour old."""
    minutes = idle_alarm_minutes(cfg)
    since = desk_since(rec)
    if minutes <= 0 or since is None or (at - since).total_seconds() < minutes * 60:
        return False
    last = _at((rec or {}).get("director_alarm_at"))
    return last is None or (at - last).total_seconds() >= ALARM_EVERY_MIN * 60


def alarm_event(host: str, keys: list[str], minutes: float, at: datetime) -> tuple[str, str, str]:
    """(kind, id, text) of the `stalled` notice an idle alarm sends: once per hour and set of cards."""
    names = ", ".join("#" + k.rpartition("#")[2] for k in keys[:8]) + (" ..." if len(keys) > 8 else "")
    return ("stalled", f"stalled:desk:{at.strftime('%Y-%m-%dT%H')}:{','.join(sorted(keys))[:200]}",
            f"⏰ **Idle alarm** `{host}` has a free slot and nothing to start, and {len(keys)} card(s) have waited on "
            f"the director's desk for over {minutes:g} min: {names}. The automatic director looks at each again.")


def owner_only(cfg) -> list[str]:
    """What the automatic director hands to the person: `[studio] owner_only` (a list of short phrases), else the
    defaults. Everything else it decides itself."""
    given = studio.studio(cfg).get("owner_only")
    if isinstance(given, list) and all(isinstance(x, str) and x.strip() for x in given) and given:
        return [x.strip() for x in given]
    return list(OWNER_ONLY)


def plan(cfg, card, amendment, hosts: list[str], current_team: str | None = None):
    """(amended card, [what changed, one line each], "") or (None, [], why it is refused).

    The lead's rules (amend.plan) with the director's reach: a scope path may lie in ANY team's `paths` (still a
    literal file, at most 8, never on the studio's or a team's `high_risk` list, never in the card's
    `scope.forbid`), `team` moves the card to another existing team, and `host` sets `requires.host` to machines
    that report as workers in the control repo (`hosts`). One bad part refuses the whole amendment."""
    am = clean_amend(amendment)
    if am is None:
        return None, [], "the amendment is not readable (checks: [{replace, with}], scope_add: [paths], team, host: [hosts])"
    if not has_change(am):
        return None, [], "the amendment names no check to replace, no path to add, no team and no host"
    ts, st = studio.teams(cfg), studio.studio(cfg)
    area = [p for t in ts.values() for p in t.paths]
    risky = list(st.get("high_risk") or []) + [p for t in ts.values() for p in t.high_risk]
    new_card, changes, why = amend.plan(cfg, None, card, am, risky, area=area, where="every team's paths",
                                        allow_empty=True)
    if new_card is None:
        return None, [], why
    changes = list(changes)
    data = new_card.model_dump()
    if am["team"]:
        if am["team"] not in ts:
            return None, [], f"`{am['team'][:60]}` is not a team of this studio ({', '.join(ts) or 'it has none'})"
        was = card.team or current_team
        if am["team"] != was:
            data["team"] = am["team"]
            changes.append(f"team `{was or 'none'}` → `{am['team']}`")
    if am["host"]:
        wanted = list(dict.fromkeys(am["host"]))
        known = [h for h in hosts or [] if h]
        for h in wanted:
            if h not in known:
                return None, [], (f"`{h[:60]}` is not a known worker host ({', '.join(sorted(known)) or 'none reports'}): "
                                  "give the exact name of a machine that runs a worker")
        if set(wanted) != set(card.requires.host):
            data["requires"] = {**data["requires"], "host": wanted}
            changes.append(f"requires.host {', '.join(f'`{h}`' for h in card.requires.host) or 'any'} → "
                           + ", ".join(f"`{h}`" for h in wanted))
    if not changes:
        return None, [], "the amendment changes nothing (the card already says all of it)"
    try:
        out = taskspec.TaskCard.model_validate(data)
        out = taskspec.parse_card(taskspec.render_body(out))              # as the worker will read it back
    except Exception as e:
        return None, [], f"the amended card is not a valid card ({amend._first(e)})"
    if len(out.acceptance) != len(card.acceptance):
        return None, [], "the number of checks changed"
    return out, changes, ""


def notes_line(day: str, changes: list[str]) -> str:
    """The one line a director's amendment appends to the card's notes."""
    return f"Amended by the automatic director on {day}: {'; '.join(changes)}"


def reviewed_again(rec: dict | None, role: str, sha: str | None) -> bool:
    """Whether the automatic director already sent this role's review of this commit again (it may do so once)."""
    return any(e.get("action") == "review-again" and e.get("role") == role and e.get("sha") == sha
               for e in (rec or {}).get("director") or [] if isinstance(e, dict))


_LINE = re.compile(r"(?:work|workcard|fm)\s+director\s+([a-z-]+)\s+([^\n]*)$", re.M)


def parse_command(text: str) -> dict | None:
    """The raw decision of the last valid `work director <action> --note "..." ...` line in a director's output (a
    cloud session, or an agent whose sandbox cannot run `work`), or None. The brief's own `--note "<...>"` examples
    and lines with an unknown action or option are passed over."""
    for m in reversed(list(_LINE.finditer(text or ""))):
        line = re.sub(r"""(?:(?<=["'])\.|[`*_]+\.?)?[\s`*_]*$""", "", m.group(2))
        try:
            toks = shlex.split(line, posix=True)
        except ValueError:
            continue
        opts = {"note": None, "checks": [], "paths": [], "team": None, "host": [], "role": None, "by": None,
                "target": None}
        i, ok = 0, True
        if toks and not toks[0].startswith("--"):                          # `approve <key>`, `supersede <key>`
            if m.group(1) not in CARD_ACTIONS or card_number(toks[0]) is None:
                continue
            opts["target"], i = toks[0], 1
        while i < len(toks) and ok:
            t = toks[i]
            if t == "--replace-check" and i + 2 < len(toks):
                opts["checks"].append((toks[i + 1], toks[i + 2]))
                i += 3
            elif t in ("--note", "--team", "--role", "--by") and i + 1 < len(toks):
                opts[t[2:]] = toks[i + 1]
                i += 2
            elif t == "--add-scope" and i + 1 < len(toks):
                opts["paths"].append(toks[i + 1])
                i += 2
            elif t == "--host" and i + 1 < len(toks):
                opts["host"].append(toks[i + 1])
                i += 2
            else:
                ok = False
        if not ok or opts["note"] is None or re.match(r"\s*<[^>]*>", opts["note"]):   # `--note "<...>"`: the brief's examples
            continue
        raw = from_args(m.group(1), opts["note"], opts["checks"], opts["paths"], opts["team"], opts["host"], opts["role"],
                        opts["target"], opts["by"])
        if read(raw)[0] is not None:
            return raw
    return None


def owner_entry(rec: dict | None) -> dict | None:
    """The automatic director's hand-over to the person that still stands: its last decision was `owner`, on the
    run (generation) the card is still on, and the card is still where it was left."""
    rec = rec or {}
    last = next((e for e in reversed(rec.get("director") or []) if isinstance(e, dict)), None)
    if not last or last.get("action") != "owner" or rec.get("state") not in ("blocked", "verified"):
        return None
    if last.get("generation") != rec.get("generation"):
        return None
    return last


def owner_event(key: str, title: str, entry: dict, link: str = "", mention: str = "") -> tuple[str, str, str]:
    """(kind, id, text) of the notification for a card the automatic director handed to the person (notify.py).
    `mention` (notify.mention) names the people it waits for, when `[notify] discord_users` knows them."""
    note = " ".join(str(entry.get("note") or "").split())
    return ("owner", f"owner:{key}:{entry.get('at')}",
            f"🧭 **Needs the owner** {key} {title}: {note[:700]} {link}".rstrip() + mention)


def why_lines(cfg, rec: dict | None) -> list[tuple[bool, str]]:
    """What `work why` says about the automatic director's turns on a card, as (is it yours now, text)."""
    rec = rec or {}
    out = []
    entries = [e for e in rec.get("director") or [] if isinstance(e, dict)]
    limit = turns(cfg) if agent(cfg) else None
    for e in entries[-3:]:
        what = "could not decide" if e.get("action") == UNDECIDED else LABEL.get(e.get("action"), e.get("action"))
        out.append((False, f"automatic director at {state.when(e.get('at'))}: {what}: "
                           + " ".join(str(e.get("note") or "").split())[:300]))
    if owner_entry(rec):
        out.append((True, "the automatic director handed this to you: decide what its note asks"))
    if limit is not None and entries:
        out.append((False, f"automatic director turns used: {turns_used(rec)} of {limit}"))
    if rec.get("director_alarm_at"):
        out.append((False, f"idle alarm: the automatic director looked at it again at {state.when(rec['director_alarm_at'])}"))
    return out

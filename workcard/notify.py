"""Discord notifications: what needs you, sent once, from whichever worker sees it first.

team.toml:
    [notify]
    discord_webhook_env = "FOREMAN_DISCORD_WEBHOOK"   # NAME of the env var holding the webhook URL
    digest_at = "09:00"                               # optional daily summary (worker's local time)
    events = ["blocked", "question", "review", "approval", "backstop", "cap", "milestone", "quality", "digest"]   # optional filter
    discord_users = { alice = "123456789012345678" }   # optional: GitHub login -> Discord user id (ids only)
    stalled_after_minutes = 45                        # optional: one `stalled` message when no card can move that long
    worker_silent_minutes = 30                        # one `stalled` message when another machine's worker stops
                                                      # reporting for that long (30 when left out; 0 or false: never)

The webhook variable is read each time a notice is sent: from the process environment and, on Windows, from the
User and then the Machine variables in the registry, so a variable set after the worker started works without a
restart (`webhook_url`). A notice that cannot be sent is logged with its reason, kept in the control repo and tried
again on later passes (`Notifier.retry_pending`); `work notify test` proves the path from one machine.

`owner` is the one event that is not found by a scan alone: when the automatic director (`[studio] director_agent`,
director.py) hands a card to the person, or could not decide, the worker delivers it at once (`deliver`); if that
worker has no webhook the event is kept on record unsent, and the next worker that has one posts it.

Each event has a stable id; the control repo records the ids with compare-and-swap (and whether the post succeeded),
so several workers never double-post. Messages carry titles, states and links only (no code, logs or diffs) and are
redacted. They ping nobody, except (2026-11-27) a notice about a card that waits for a person (`review`, `owner`):
it mentions the people it waits for (the team's owners, else the director) whose login is in `discord_users`, and
only those ids may ping (allowed_mentions). The mapping holds user ids only: no webhook address or token ever goes
in team.toml.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from . import director, limits, questions, state, studio
from .adapters.base import redact, secret_names
from .forecast import _card
from .util import now, parse_iso, read_json, write_json

ALL_EVENTS = ("blocked", "review", "approval", "backstop", "cap", "milestone", "mandate", "build", "quality", "digest",
              "owner", "stalled", "question")
MAX_PER_SCAN = 10
WARN_AT = 0.8
STALL_OPEN = ("ready", "blocked", "verified", "review", "accepted")   # open and not finished: work that should move


# A post that failed is tried again on later passes: after 1, 2, 4 ... minutes, at most every 30, MAX_TRIES posts in all
# (about nine hours), then it is dropped with a log line. A notice that waits for a missing variable uses no try.
MAX_TRIES = 20
RETRY_CAP_S = 1800.0
SILENT_DEFAULT_MINUTES = 30.0
SILENT_FORGET_DAYS = 3          # a record this old is a machine nobody runs any more, not one that just went silent
_WINDOWS = os.name == "nt"
_REGISTRY_ENV = (("HKEY_CURRENT_USER", "Environment"),
                 ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"))


def webhook_env(cfg) -> str | None:
    return (cfg.notify or {}).get("discord_webhook_env")


def _registry_env(name: str) -> str | None:
    """The value of a Windows environment variable as the registry has it now: the User variables, then the Machine
    ones. None anywhere else, or when neither has it.

    2026-11-26: the worker starts from a Task Scheduler logon task and keeps the environment of that logon. The
    webhook variable was set at User level afterwards, so the worker never saw it, and in 6,066 log lines not one
    notice was sent and not one line said why. Restarting the task does not help: only a new logon does."""
    if not _WINDOWS:
        return None
    try:
        import winreg
    except ImportError:
        return None
    for hive, sub in _REGISTRY_ENV:
        try:
            with winreg.OpenKey(getattr(winreg, hive), sub) as k:
                value, _ = winreg.QueryValueEx(k, name)
        except OSError:
            continue
        value = str(value or "").strip()
        if value:
            return value
    return None


def webhook_url(cfg) -> tuple[str | None, str]:
    """(the webhook address or None, where it was found: "process" / "registry" / ""). Read now, on every call."""
    name = webhook_env(cfg)
    if not name:
        return None, ""
    value = (os.environ.get(name) or "").strip()
    if value:
        return value, "process"
    value = _registry_env(name)
    return (value, "registry") if value else (None, "")


def webhook_problem(cfg) -> str | None:
    """Why this machine cannot send a notice, in words that never contain the address. None when it can, and None
    when `[notify] discord_webhook_env` is not set at all (notices are off on purpose, which is nobody's fault)."""
    name = webhook_env(cfg)
    if not name:
        return None
    url, _ = webhook_url(cfg)
    if not url:
        where = "the process environment or the User and Machine variables" if _WINDOWS else "the worker's environment"
        return f"the variable {name} ([notify] discord_webhook_env) is not set in {where}"
    if not url.lower().startswith(("https://", "http://")):
        return f"the variable {name} ([notify] discord_webhook_env) is set, but its value is not an http(s) address"
    return None


def post_failure(e: BaseException) -> str:
    """Why a post failed, without the address: the HTTP status, or the exception type. Never str(e): an URLError's
    text can carry the host, and the webhook address is a secret."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    inner = getattr(e, "reason", None)
    if isinstance(e, urllib.error.URLError) and isinstance(inner, BaseException):
        return f"{type(e).__name__}: {type(inner).__name__}"
    return type(e).__name__


def retry_gap_s(tries: int) -> float:
    """How long after post number `tries` failed the next one may go."""
    return min(60.0 * 2 ** max(0, tries - 1), RETRY_CAP_S)


# -- a machine that went silent (2026-11-26) -------------------------------------------------------------------------
# A machine that restarts for Windows Update, or whose supervisor dies, runs no worker until someone logs on, and it
# cannot say so itself. The other machines took its cards back after 600 seconds and went on, so nobody heard that a
# third of the team (and its Docker, Unity or Blender) was gone. Any live worker now says it once per silence.
def silent_minutes(cfg) -> float | None:
    """`[notify] worker_silent_minutes`: 30 when left out, None (no notice) for 0 or false."""
    raw = (getattr(cfg, "notify", None) or {}).get("worker_silent_minutes")
    if raw is None:
        return SILENT_DEFAULT_MINUTES
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return None
    return float(raw)


def silent_events(cfg, workers: list, host: str, at=None) -> list[tuple]:
    """[("stalled", id, text)] for every other machine whose last heartbeat is older than `worker_silent_minutes`
    AND older than the interval that heartbeat announced (an idle worker reports as seldom as once an hour, so a
    quiet half hour alone proves nothing: config.worker_silent). The id carries the host and that last heartbeat, so
    every worker that sees the silence offers the same event and it is posted once; a machine that comes back and
    goes silent again is a new one. A record older than SILENT_FORGET_DAYS is a machine that was retired."""
    from .config import worker_age_seconds, worker_silent
    minutes = silent_minutes(cfg)
    if minutes is None:
        return []
    out = []
    for w in workers or []:
        if not w or not w.get("host") or w.get("host") == host:
            continue
        age = worker_age_seconds(w, at)
        if age is None or age < minutes * 60 or age > SILENT_FORGET_DAYS * 86400 or not worker_silent(cfg, w, at):
            continue
        name, last = str(w["host"]), str(w.get("heartbeat"))
        doing = f" It was running {_numbers([str(k) for k in w['running']])}." if w.get("running") else ""
        out.append(("stalled", f"stalled:silent:{name}:{last}",
                    f"🔇 **{name} has gone silent**: its Workcard worker last reported {int(age // 60)} minutes ago "
                    f"({last}).{doing} The machine may be off, asleep or restarted with nobody logged on, or its worker "
                    f"has stopped. Work only {name} can do waits until someone looks at it (log on, then "
                    f"`work worker status`)."))
    return out


# -- a full stop (2026-11-26) --------------------------------------------------------------------------------------
# `[notify] stalled_after_minutes = 45`: one message when the whole team has stood still that long. For a team that
# runs with nobody at the desk the single questions can wait; a board on which no card can move cannot. Off unless set.
def stall_minutes(cfg) -> float | None:
    raw = (getattr(cfg, "notify", None) or {}).get("stalled_after_minutes")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return None
    return float(raw)


DISCORD_ID = re.compile(r"^\d{15,22}$")


def discord_users(cfg) -> dict[str, str]:
    """`[notify] discord_users`, lower-cased login -> Discord user id, only the well-formed entries."""
    raw = (getattr(cfg, "notify", None) or {}).get("discord_users")
    if not isinstance(raw, dict):
        return {}
    out = {}
    for login, uid in raw.items():
        uid = str(uid).strip() if isinstance(uid, (str, int)) and not isinstance(uid, bool) else ""
        if isinstance(login, str) and login.strip() and DISCORD_ID.match(uid):
            out[login.strip().lower()] = uid
    return out


def mention(cfg, rec: dict | None, lookup=None) -> str:
    """" <@id> <@id>" for the people a card waits for (studio.decision's `waits_for`: the team's owners, else the
    director), "" when none of them has an id in `discord_users` (always "" without the mapping)."""
    ids = discord_users(cfg)
    if not ids:
        return ""
    rec = rec or {}
    if studio.teams(cfg):
        who = studio.decision(cfg, rec, lookup or (lambda k: {}))["waits_for"]
        team = studio.teams(cfg).get(rec.get("team") or "")
        if not who and team is not None:           # a lead decides it now; a person is asked for something else
            who = team.owners
        if not who:
            from .people import directors
            who = directors(cfg)
    else:
        from .people import directors
        who = directors(cfg)
    tags = []
    for login in who:
        uid = ids.get(str(login).lower())
        if uid and f"<@{uid}>" not in tags:
            tags.append(f"<@{uid}>")
    return (" " + " ".join(tags)) if tags else ""


def notify_problems(raw) -> list[str]:
    """What is wrong with `[notify] stalled_after_minutes`, `worker_silent_minutes` and `discord_users` ([] when
    fine)."""
    if not isinstance(raw, dict):
        return []
    out = []
    users = raw.get("discord_users")
    if users is not None:
        if not isinstance(users, dict):
            out.append(f"[notify] discord_users = {users!r} must be a table of GitHub login = \"Discord user id\", "
                       f"e.g. discord_users = {{ alice = \"123456789012345678\" }}")
        else:
            for login, uid in users.items():
                text = str(uid) if isinstance(uid, (str, int)) and not isinstance(uid, bool) else ""
                if "://" in text or "discord.com" in text.lower():
                    out.append(f"[notify] discord_users.{login} looks like an address: only a Discord user id goes "
                               f"here (a webhook address belongs in the {raw.get('discord_webhook_env') or 'webhook'} "
                               f"environment variable, never in team.toml)")
                elif not DISCORD_ID.match(text.strip()):
                    out.append(f"[notify] discord_users.{login} = {uid!r} is not a Discord user id (15 to 22 digits; "
                               f"in Discord: Developer Mode, then right-click the person, Copy User ID)")
    v = raw.get("stalled_after_minutes")
    if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0):
        out.append(f"[notify] stalled_after_minutes = {v!r} must be a number of minutes above 0 (leave it out for no notice)")
    v = raw.get("worker_silent_minutes")           # `false` and 0 are the way to turn it off
    if v is not None and v is not False and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
        out.append(f"[notify] worker_silent_minutes = {v!r} must be a number of minutes "
                   f"(0 or false for no notice; 30 when left out)")
    return out


def stall(cfg, control, issues: list, workers: list | None = None, at=None) -> dict | None:
    """The full stop, if there is one right now: no worker runs anything, at least one card is open (ready, blocked,
    verified, accepted) and no ready card can be claimed by any worker. None when work can move, when the board is
    empty, when a person paused the team (or every machine), while a worker is updating, or when no worker is up
    to say why. Returns {open, reasons: [(reason, [keys])], unblock, moved, minutes, id, text}; `minutes` is how long
    no task has changed state (None when none ever did), `id` changes with every such change, so one stall is one id.

    Read from this clone alone: the workers' own records (`running`, `slot_users`, `why`) and the task records."""
    from . import insights, mergeq
    from .config import worker_silent
    try:
        if control.team_paused():
            return None
    except Exception:
        return None
    up = [w for w in (control.workers() if workers is None else workers) if w and not worker_silent(cfg, w, at)]
    if any(w.get("updating") for w in up):
        return None
    able = [w for w in up if not w.get("paused") and not w.get("team_paused")]
    if not able or any(w.get("running") or w.get("slot_users") for w in up):
        return None
    live = [i for i in issues if not i.closed]
    if any(i.state == "claimed" for i in live):
        return None
    waiting = [i for i in live if i.state in STALL_OPEN]
    if not waiting:
        return None
    if any(i.state == "ready" and any(i.key not in (w.get("why") or {}) for w in able) for i in waiting):
        return None                                    # a worker has not refused it: it is about to start
    recs = {r["key"]: r for r in control.tasks() if r.get("key")}
    try:
        limited = limits.active(control.root, at)    # vendors over their usage limit (limits.py)
    except Exception:
        limited = {}
    groups: dict[str, list[str]] = {}
    for i in waiting:
        groups.setdefault(_stall_reason(i, recs.get(i.key) or {}, able, cfg, limited), []).append(i.key)
    # a limit is named only when it holds a card here: one that rerouting absorbed is nobody's news
    named = [limited[v] for v in sorted(limited) if any(_names_limit(reason, v) for reason in groups)]
    reasons = sorted(groups.items(), key=lambda kv: (not any(_names_limit(kv[0], r["vendor"]) for r in named), -len(kv[1])))
    cards = {i.key: _card(i) for i in live}
    unblock = ""
    held = next((k for k in (mergeq.red_hold(cfg, control, r.name) for r in cfg.repos) if k), None)
    try:
        behind = insights.cards_behind(live, cards, recs)
    except Exception:
        behind = {}
    top = max(behind, key=behind.get) if behind else None
    if held:
        unblock = f"{held} (main is red: it is fixed first, the rest waits for it)"
    elif top and behind[top] > 0:
        unblock = f"{top} ({behind[top]} card(s) wait behind it)"
    stamps = [h[-1].get("at") for r in recs.values() if (h := r.get("history")) and h[-1].get("at")]
    moved = max(stamps) if stamps else None
    minutes = None
    if moved:
        try:
            minutes = max(0.0, ((at or now()) - parse_iso(moved)).total_seconds() / 60)
        except Exception:
            minutes = None
    shape = ",".join(sorted(f"{i.key}:{i.state}" for i in waiting))
    if named and not held_red(unblock):
        unblock = " / ".join(f"`work limits clear {r['vendor']}` once {r['vendor']} is topped up or reset" for r in named) \
            + (f"; else {unblock}" if unblock else "")
    out = {"open": len(waiting), "reasons": reasons, "unblock": unblock, "moved": moved, "minutes": minutes,
           "limits": [limits.line(r) for r in named],
           "id": f"stalled:{moved}" if moved else "stalled:never:" + hashlib.sha1(shape.encode()).hexdigest()[:12]}
    out["line"] = stall_line(out)
    return out


def held_red(unblock: str) -> bool:
    return "main is red" in (unblock or "")


def _names_limit(reason: str, vendor: str) -> bool:
    return f"{vendor} is over its usage limit" in reason or f"{vendor}: over its usage limit" in reason


def _review_limit(cfg, rec: dict, held: dict) -> dict | None:
    """The limit that holds a finished card's review, or None: its team's lead is over its usage limit with no
    `[studio] lead_fallback` that is not, or a review role the team requires is bound to a limited vendor whose
    `fallback` vendors are limited too. Read from team.toml alone (which machine has which vendor is not known here)."""
    team = studio.teams(cfg).get(rec.get("team") or "")
    if not team or not held:
        return None
    sha = (rec.get("verified") or {}).get("sha")
    have = {r.get("role") for r in rec.get("reviews") or [] if r.get("sha") == sha}
    if team.lead in held and "lead" not in have and not any(v not in held for v in limits.fallbacks(cfg, "lead_fallback")):
        return held[team.lead]
    for role in team.reviews_for((rec.get("risk") or {}).get("tier")):
        rc = (getattr(cfg, "reviews", None) or {}).get(role)
        rc = rc if isinstance(rc, dict) else {}
        if role not in have and rc.get("vendor") in held and not any(v not in held for v in rc.get("fallback") or []):
            return held[rc["vendor"]]
    return None


def _stall_reason(issue, rec: dict, workers: list, cfg=None, held: dict | None = None) -> str:
    """Why one open card stands still, in a few words (cards that share the words are listed together)."""
    if issue.state == "ready":
        said = next((w["why"][issue.key] for w in workers if issue.key in (w.get("why") or {})), "not started")
        return _plain(said)
    if issue.state == "blocked":
        return _plain("Blocked: " + str(rec.get("blocked_reason") or "its last run failed"))
    if issue.state == "accepted":
        fail = rec.get("merge_failure") or {}
        return _plain("Accepted, not merged: " + str(fail.get("needs_person") or fail.get("detail") or "waiting for the merge queue"))
    lim = _review_limit(cfg, rec, held or {}) if cfg is not None and issue.state in ("verified", "review") else None
    if lim:
        return _plain(f"Review held: {limits.line(lim)}")
    return "Finished, waiting for a review or an acceptance"


def _plain(text: str, n: int = 110) -> str:
    text = " ".join(str(text).replace("`", "").split()).rstrip(".")
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _numbers(keys: list[str], n: int = 8) -> str:
    shown = ", ".join("#" + k.rpartition("#")[2] for k in keys[:n])
    return shown + (f" and {len(keys) - n} more" if len(keys) > n else "")


def stall_line(s: dict) -> str:
    """The stall as one line (for `work status`)."""
    why = "; ".join(f"{reason} ({_numbers(keys, 5)})" for reason, keys in s["reasons"][:3])
    first = "".join(f"{l}. " for l in s.get("limits") or [])       # a vendor that ran out is the first thing to know
    return (f"STALLED: no card can move; {s['open']} open. {first}{why}"
            + (f". Unblocks the most: {s['unblock']}" if s.get("unblock") else ""))


def stall_text(s: dict, minutes: float | None = None) -> str:
    """The stall as a short message for someone who is not at the machine."""
    lasted = f" for {int(minutes)} minutes" if minutes else ""
    lines = [f"⏸️ **Workcard has stopped: no card can move**{lasted}. {s['open']} card(s) are open and none is running."]
    lines += [f"**{l}**, and nothing else here can do its work." for l in s.get("limits") or []]
    lines += [f"- {reason}: {_numbers(keys)}" for reason, keys in s["reasons"][:3]]
    if s.get("unblock"):
        lines.append(f"What would unblock the most: {s['unblock']}")
    return "\n".join(lines)


def main_red_event(repo: str, key: str, base: str, why: str, link: str = "") -> tuple:
    """Main is red and `on_red = "fix_first"` could not hand it to an agent: the person hears it once per card."""
    return ("stalled", f"stalled:main-red:{key}",
            f"🔴 **{base} is red in {repo} and Workcard cannot fix it by itself**: {_plain(why, 200)}. "
            f"{key} waits for you as a proposal; other work goes on. {link}".rstrip())


def team_file_event(cfg) -> tuple | None:
    """The `owner` notice while team.toml in the control repo does not parse (2026-11-28): running workers keep the
    settings they have and say so in their logs, but nobody reads those until work goes wrong. The id is the broken
    file's content, so every machine offers the same event and a different broken file is a new one."""
    import tomllib
    try:
        raw = cfg.team_path.read_bytes()
    except OSError:
        return None
    try:
        tomllib.loads(raw.decode("utf-8"))
    except ValueError as e:                      # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        return ("owner", f"owner:team-settings:{hashlib.sha1(raw).hexdigest()[:16]}",
                f"\U0001f6e0 **team.toml does not parse**: {_plain(str(e), 200)}. Running workers keep the settings "
                f"they had; a worker that starts now reads no team settings. Repair the file with `work team edit`.")
    return None


class Notifier:
    def __init__(self, cfg, control, log=lambda m: None):
        self.cfg, self.control, self.log = cfg, control, log
        names = secret_names(cfg.adapters)
        if webhook_env(cfg):
            names.add(webhook_env(cfg).upper())
        self.names = names

    @property
    def url(self) -> str | None:
        """The webhook address, read now (2026-11-26: not only what the process inherited at its start)."""
        return webhook_url(self.cfg)[0]

    def problem(self) -> str | None:
        """Why no notice can be sent from here (webhook_problem), or None."""
        return webhook_problem(self.cfg)

    @property
    def enabled(self) -> bool:
        return bool(webhook_env(self.cfg)) and self.problem() is None

    def _link(self, key: str) -> str:
        repo, _, n = key.rpartition("#")
        return f"<https://github.com/{repo}/issues/{n}>" if self.cfg.queue_backend == "github" else ""

    def events(self, issues: list, results: list[dict], spend: dict, month_usd: dict,
               forecasts: list[dict] | None = None, series: dict | None = None, local: datetime | None = None,
               mandates: list[dict] | None = None, handoffs: list[dict] | None = None) -> list[tuple]:
        """[(kind, id, text)] for everything that currently needs attention."""
        local = local or datetime.now()
        out = []
        by_key = {i.key: i for i in issues}
        latest = {}
        for r in results:
            if r.get("key") and r.get("run_id", "") >= latest.get(r["key"], {}).get("run_id", ""):
                latest[r["key"]] = r
        kids: dict[str, list] = {}
        for i in issues:
            c = _card(i)
            if c and c.parent is not None:
                kids.setdefault(f"{i.repo}#{c.parent}", []).append(i)
        waits = self._waits(issues)
        from .mandate import DEPTH_MARK
        for i in issues:
            if i.closed:
                continue
            if i.state == "blocked":
                run = latest.get(i.key, {}).get("run_id", "")
                asked = questions.open_question(self.control.task(i.key))
                if asked:                             # it waits for an answer, not for a fix (questions.py)
                    out.append(("question", f"question:{i.key}:{asked.get('run_id') or run}",
                                f"❓ **Question** {i.key} {i.title}: {' '.join(asked['question'].split())[:300]} "
                                f"(`work answer {i.key}`) {self._link(i.key)}"))
                else:
                    out.append(("blocked", f"blocked:{i.key}:{run}", f"🛑 **Blocked** {i.key} {i.title} {self._link(i.key)}"))
            if i.state == "verified" and i.key not in waits:     # one with a correction lands with it or waits on it
                task = self.control.task(i.key)
                sha = (task.get("verified") or {}).get("sha")
                pr = task.get("pr")
                if studio.teams(self.cfg) and studio.decision(self.cfg, task, self.control.task)["owner"] == "lead":
                    continue                          # its team lead decides; you hear about it in the digest
                if task["state"] == "verified" and task.get("published") and sha and pr:
                    out.append(("review", f"review:{i.key}:{task['generation']}:{sha}",
                                f"🔎 **Ready for review** {i.key} {i.title} at `{sha}` <{pr}>"
                                + mention(self.cfg, task, self.control.task)))
            if i.state in ("blocked", "verified") and director.agent(self.cfg):
                handed = director.owner_entry(self.control.task(i.key))     # the automatic director gave it to the person
                if handed:
                    task = self.control.task(i.key)
                    out.append(director.owner_event(i.key, i.title, handed, self._link(i.key),
                                                    mention(self.cfg, task, self.control.task)))
            if i.state == "verified":                                      # issue 106: a chain at its cap files nothing
                from .mandate import capped
                task = self.control.task(i.key)
                cap = capped(task)
                if cap:
                    out.append(("owner", f"owner:{i.key}:correction-cap:{(task.get('verified') or {}).get('sha')}",
                                f"🧭 **Needs the director** {i.key} {i.title}: {cap[:900]} {self._link(i.key)}".rstrip()
                                + mention(self.cfg, task, self.control.task)))
            if i.state == "proposed" and DEPTH_MARK in (i.body or ""):     # a correction the first cut of issue 70 held
                out.append(("owner", f"owner:{i.key}:correction-depth",
                            f"🧭 **Needs the owner** {i.key} {i.title}: a correction past `[cards] max_correction_depth`; "
                            f"its body lists the chain. Continue (`work approve {i.key}`), rewrite the original card, or "
                            f"pass the last correction with a follow-up. {self._link(i.key)}".rstrip()))
            if i.state == "planned":
                waiting = [k for k in kids.get(i.key, []) if k.state == "proposed"]
                if waiting:
                    out.append(("approval", f"approval:{i.key}:{len(waiting)}",
                                f"📝 **Plan waiting for approval** {i.key} {i.title}: {len(waiting)} task(s). "
                                f"`work approve {i.key}` {self._link(i.key)}"))
        for key, r in latest.items():
            if r.get("backstop") and key in by_key and not (by_key[key].finished or by_key[key].closed
                                                               or by_key[key].state == "cancelled"):
                out.append(("backstop", f"backstop:{key}:{r.get('run_id')}",
                            f"⏱️ **Backstop fired** {key} {by_key[key].title}: far past its time budget; consider splitting it"))
        for v, cap in (self.cfg.daily_tokens or {}).items():
            if cap and spend.get(v, 0) >= WARN_AT * cap:
                out.append(("cap", f"cap:{v}:daily:{local:%Y-%m-%d}",
                            f"💸 **{v}** at {round(100 * spend.get(v, 0) / cap)}% of its daily token cap"))
        for v, cap in (self.cfg.monthly_usd or {}).items():
            if cap and month_usd.get(v, 0) >= WARN_AT * cap:
                out.append(("cap", f"cap:{v}:monthly:{local:%Y-%m}",
                            f"💸 **{v}** at {round(100 * month_usd.get(v, 0) / cap)}% of its monthly budget "
                            f"(${month_usd.get(v, 0):.2f} of ${cap}"
                            + (", list-price equivalent of plan usage: not billed" if self.cfg.subscription(v) else "")
                            + ")"))
        for m in forecasts or []:
            if m["status"] in ("at risk", "late"):
                out.append(("milestone", f"milestone:{m['name']}:{m['status']}:{local:%G-W%V}",
                            f"📉 **{m['name']} is {m['status']}**: due {m['due']}, forecast {m['p50']} (p50) to "
                            f"{m['p85']} (p85), {m['remaining']} task(s) left"))
        for m in mandates or []:                      # a milestone limit is reached: Workcard stops and asks
            for warn in m.get("warnings", []):
                out.append(("mandate", f"mandate:{m['milestone']}:{warn['kind']}:{local:%Y-%m}",
                            f"⚠️ **{m['milestone']}**: {warn['detail']}. At 100% Workcard stops this milestone."))
            for lim in m.get("limits", []):
                out.append(("mandate", f"mandate:{m['milestone']}:{lim['kind']}:{lim.get('key', '')}:{lim.get('stamp', '')}",
                            f"🛑 **{m['milestone']}**: {lim['detail']}. Raise the limit (`work mandate approve`) or decide what to do next."))
        for h in handoffs or []:                      # a launchable build: the one thing worth interrupting for
            out.append(("build", f"build:{h['milestone']}:{h['sha']}", self.build_text(h)))
        for name, records in (series or {}).items():
            if records and not records[-1].get("ok", True):
                failed = [c["metric"] for c in records[-1].get("checks", []) if not c.get("ok")]
                out.append(("quality", f"quality:{name}:{records[-1].get('run_id')}",
                            f"🚨 **{name} failed its quality gates**: {', '.join(failed) or 'run failed'}"))
        digest_at = (self.cfg.notify or {}).get("digest_at")
        if digest_at and local.strftime("%H:%M") >= str(digest_at):
            counts = {s: sum(1 for i in issues if i.state in ((s, "review") if s == "verified" else (s,)) and not i.closed) for s in ("ready", "claimed", "verified", "blocked")}
            done = sum(1 for i in issues if i.finished)
            out.append(("digest", f"digest:{local:%Y-%m-%d}",
                        f"☀️ **Workcard daily digest**: {counts['claimed']} running, {counts['ready']} ready, "
                        f"{counts['verified']} to review, {counts['blocked']} blocked, {done} done in total"
                        + self._studio_digest()))
        allowed = set((self.cfg.notify or {}).get("events") or ALL_EVENTS)
        return [e for e in out if e[0] in allowed]

    def _waits(self, issues: list) -> dict:
        """Verified cards that land with, or wait on, their correction (state.correction_waits): no review ping."""
        try:
            recs = {r["key"]: r for r in self.control.tasks() if r.get("key")}
        except Exception:
            recs = {}
        waits = state.correction_waits(issues, {i.key: _card(i) for i in issues}, recs, studio.merge_queue_on(self.cfg))
        return {k: w for k, w in waits.items() if w["hides"]}    # a stuck one (correction merged, still open) pings

    def _studio_digest(self) -> str:
        """One line per team: what is moving, what its lead accepted, what waits for you."""
        ts = studio.teams(self.cfg)
        if not ts:
            return ""
        rows = {tid: {"running": 0, "blocked": 0, "lead": 0, "you": 0, "correction": 0, "by_lead": 0} for tid in ts}
        recs = self.control.tasks()
        corrections = state.corrections_of(recs)
        for rec in recs:
            tid, st = rec.get("team"), rec.get("state")
            if tid not in rows:
                continue
            r = rows[tid]
            if st == "claimed":
                r["running"] += 1
            elif st == "blocked":
                r["blocked"] += 1
            elif st == "verified":
                owner = studio.decision(self.cfg, rec, self.control.task, corrections)["owner"]
                r["lead" if owner == "lead" else "correction" if owner == "correction" else "you"] += 1
            elif st in ("accepted", "merged") and str((rec.get("accepted") or {}).get("by", "")).startswith("lead:"):
                r["by_lead"] += 1
        lines = [f"- **{ts[tid].name}**: {r['running']} running, {r['blocked']} blocked, {r['lead']} with the lead, "
                 f"**{r['you']} with you**, " + (f"{r['correction']} waiting on a correction, " if r["correction"] else "")
                 + f"{r['by_lead']} accepted by the lead so far" for tid, r in rows.items()]
        return "\n" + "\n".join(lines)

    @staticmethod
    def build_text(h: dict) -> str:
        lines = [f"🎮 **Playable build ready: {h['milestone']}** at `{h['sha']}`"]
        if h.get("artifacts"):
            lines.append("Artifact: " + ", ".join(f"<{a}>" if str(a).startswith("http") else f"`{a}`" for a in h["artifacts"][:3]))
        elif h.get("branch"):
            lines.append(f"Branch `{h['branch']}`" + (f" · PR <{h['pr']}>" if h.get("pr") else ""))
        if h.get("launch"):
            lines.append("Launch: " + h["launch"])
        if h.get("walkthrough"):
            lines.append("Click through: " + " → ".join(h["walkthrough"][:10]))
        if h.get("known_gaps"):
            lines.append("Known gaps: " + "; ".join(h["known_gaps"][:5]))
        lines.append("Say what to change with `work feedback \"" + h["milestone"] + "\" \"...\"`. Merge and release stay your call.")
        return "\n".join(lines)

    def scan(self, *args, **kw) -> list[str]:
        """Find events, claim the unsent ones in the control repo (one writer wins), post them."""
        if not self.enabled:
            return []
        return self.deliver(self.events(*args, **kw))

    def deliver(self, pending: list[tuple]) -> list[str]:
        """Claim the unsent ones of these (kind, id, text) events in the control repo and post them. Used by `scan`,
        and directly for an event that should not wait for the next scan (a card handed to the person).

        2026-11-26: the record was written before the post and said nothing about how the post went, so a failed
        post was logged once and never tried again, and with no webhook variable the event was dropped without a
        word. The record now says `sent` (false until the post succeeded), who tried last, how often and why it
        failed; `retry_pending` posts the unsent ones on later passes, from any machine. An event offered while the
        variable is missing is kept the same way (no try used) and goes out once a machine has the variable. A
        record without `sent` is from before this change and counts as sent."""
        allowed = set((self.cfg.notify or {}).get("events") or ALL_EVENTS)
        pending = [e for e in pending or [] if e[0] in allowed]
        if not pending or not webhook_env(self.cfg):
            return []
        problem = self.problem()
        stamp = now().isoformat(timespec="seconds")
        host = getattr(self.cfg, "host", None)

        def mutate(root):
            fresh = []
            for kind, eid, text in pending:
                path = root / "notify" / _record_name(eid)
                if not path.exists() and len(fresh) < MAX_PER_SCAN:
                    safe = redact(text, self.names)[:1900]
                    rec = {"id": eid, "at": stamp, "kind": kind, "sent": False, "text": safe,
                           "tries": 0 if problem else 1, "by": None if problem else host}
                    if not problem:
                        rec["last_try"] = stamp
                    write_json(path, rec)
                    fresh.append((path.name, safe))
            return fresh or False
        claimed = self.control.transact(mutate, "notify") or []
        if problem:
            if claimed:
                self.log(f"notice not sent ({len(claimed)} kept for a later try): {problem}")
            return []
        return self._post_claimed(claimed, {name: 1 for name, _ in claimed})

    def retry_pending(self, at=None) -> list[str]:
        """Post the notices on record that were never sent and are due again: one whose post failed (after
        `retry_gap_s`), one whose worker died between the claim and the post, one kept while the variable was missing.
        Any machine with a webhook takes them. Each try is claimed in the control repo first (one writer wins), so two
        workers do not post the same one; after MAX_TRIES posts it is dropped and the log says so."""
        if not self.enabled:
            return []
        at = at or now()
        folder = Path(self.control.root) / "notify"
        unsettled = self._unsettled()
        if not unsettled and not any(_due(read_json(p), at) for p in sorted(folder.glob("*.json"))):
            return []                                 # the usual pass: nothing waits, nothing is written
        stamp, host = at.isoformat(timespec="seconds"), getattr(self.cfg, "host", None)
        dropped: list[str] = []

        def mutate(root):
            dropped.clear()
            take, wrote = [], False
            for path in sorted((root / "notify").glob("*.json")):
                rec = read_json(path)
                if path.name in unsettled:            # this machine posted it; only the record did not get through
                    if not isinstance(rec, dict) or rec.get("sent", True) is not False:
                        continue
                    rec.update({"sent": True, "sent_at": stamp})
                    rec.pop("text", None)
                    rec.pop("error", None)
                elif not _due(rec, at):
                    continue
                elif int(rec.get("tries") or 0) >= MAX_TRIES:
                    rec["gave_up"] = stamp
                    dropped.append(f"{rec.get('kind')} {rec.get('id')}")
                elif len(take) < MAX_PER_SCAN:
                    rec.update({"tries": int(rec.get("tries") or 0) + 1, "by": host, "last_try": stamp})
                    take.append((path.name, str(rec.get("text") or ""), rec["tries"]))
                else:
                    continue
                write_json(path, rec)
                wrote = True
            return take if wrote else False
        taken = self.control.transact(mutate, "notify retry")
        self._forget_unsettled(unsettled)            # recorded now, or already on record as sent
        for what in dropped:
            self.log(f"notice dropped after {MAX_TRIES} failed posts: {what}")
        taken = taken or []
        return self._post_claimed([(name, text) for name, text, _ in taken], {name: n for name, _, n in taken})

    def _post_claimed(self, claimed: list[tuple], tries: dict) -> list[str]:
        """Post the claimed (record name, text) notices and write down how each went."""
        sent, outcome = [], {}
        for name, text in claimed:
            try:
                self.post(text)
            except Exception as e:
                why = post_failure(e)
                outcome[name] = why
                left = MAX_TRIES - tries.get(name, 1)
                self.log(f"discord post failed ({why}); " + (f"it is tried again later ({left} tries left)" if left > 0
                                                             else "no tries left"))
            else:
                outcome[name] = None
                sent.append(text)
                self._remember_unsettled(name)       # until the control repo has it: never posted twice from here
        if not outcome:
            return sent
        stamp = now().isoformat(timespec="seconds")

        def settle(root):
            for name, why in outcome.items():
                path = root / "notify" / name
                rec = read_json(path) or {}
                if why is None:
                    rec.update({"sent": True, "sent_at": stamp})
                    rec.pop("text", None)
                    rec.pop("error", None)
                else:
                    rec["error"] = why
                write_json(path, rec)
            return True
        try:
            self.control.transact(settle, "notify sent")
            self._forget_unsettled({n for n, why in outcome.items() if why is None})
        except Exception as e:
            # the message is out; the record still says unsent. The local note (notify-posted.json) makes the next
            # retry_pending write the record instead of posting again.
            self.log(f"could not record {len(sent)} sent notice(s) in the control repo ({type(e).__name__}); "
                     f"it is recorded on a later pass")
        return sent

    # -- posted here, not yet recorded in the control repo (survives a restart) ------------------------------------------
    def _posted_file(self) -> Path:
        return Path(self.cfg.home) / "notify-posted.json"

    def _unsettled(self) -> set:
        got = read_json(self._posted_file())
        return set(got) if isinstance(got, list) else set()

    def _remember_unsettled(self, name: str) -> None:
        try:
            write_json(self._posted_file(), sorted(self._unsettled() | {name}))
        except OSError:
            pass

    def _forget_unsettled(self, names) -> None:
        names = set(names or ())
        if not names:
            return
        try:
            left = self._unsettled() - names
            if left:
                write_json(self._posted_file(), sorted(left))
            else:
                self._posted_file().unlink(missing_ok=True)
        except OSError:
            pass

    def post(self, text: str) -> None:
        url = self.url
        if not url:
            raise RuntimeError("no webhook address")
        content = redact(text, self.names)[:1900]
        known = set(discord_users(self.cfg).values())       # only the mapped people may ping, never a title's <@id>
        users = sorted({u for u in re.findall(r"<@!?(\d+)>", content) if u in known})
        allowed = {"parse": [], "users": users} if users else {"parse": []}
        body = json.dumps({"content": content, "allowed_mentions": allowed}).encode()
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "workcard"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()


def _record_name(eid: str) -> str:
    return f"{hashlib.sha1(eid.encode()).hexdigest()[:20]}.json"


def _due(rec, at) -> bool:
    """Is this notice record unsent and due for a (next) post? A record without `sent` is from before 2026-11-26,
    when a record meant "sent"."""
    if not isinstance(rec, dict) or rec.get("sent", True) is not False or rec.get("gave_up") or not rec.get("text"):
        return False
    tries = int(rec.get("tries") or 0)
    if tries <= 0:
        return True                                   # kept while the variable was missing: goes at once
    try:
        return (at - parse_iso(rec["last_try"])).total_seconds() >= retry_gap_s(tries)
    except Exception:
        return True


def send_test(cfg, log=lambda m: None) -> tuple[bool, str]:
    """`work notify test`: post one clearly labelled test message from this machine, outside the once-only record
    (so it can be repeated), and say how it went: (True, what was sent) or (False, the reason without the address).

    2026-11-26: nothing proved the notice path short of a real stop, and it had never worked."""
    name = webhook_env(cfg)
    if not name:
        return False, "team.toml has no [notify] discord_webhook_env, so notices are off for the whole team"
    problem = webhook_problem(cfg)
    if problem:
        return False, problem
    _, where = webhook_url(cfg)
    host = getattr(cfg, "host", None) or "this machine"
    n = Notifier(cfg, None, log)
    try:
        n.post(f"🧪 **Workcard test message from {host}**: this is only a test of the notice path "
               f"(`work notify test`). Nothing has stopped and nothing needs you.")
    except Exception as e:
        return False, f"the post failed: {post_failure(e)} (variable {name}, read from the {where})"
    source = "process environment" if where == "process" else "registry (a running worker reads it there too)"
    return True, f"test message sent from {host} (variable {name}, read from the {source})"

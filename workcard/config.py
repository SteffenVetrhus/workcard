"""Configuration in two layers:

  team.toml   in the control repo: shared by every machine (repos, vendor order, spending caps,
              adapter args, artifacts, timings). Edit with `work team edit`.
  worker.toml in ~/.foreman (override with FOREMAN_HOME): this machine only (host, caps, slots,
              tool paths, which vendor CLIs are installed).

Machine values override team values, except the caps that are summed across all machines
(`daily_tokens`, `monthly_usd`): when a team file exists, only it may set those.

Vendor routing (team.toml, reloaded without a worker restart): a card that asks for one agent may also run on others.

  [routing]
  keep_caps = ["unity", "blender"]   # optional: a card needing any of these caps is never substituted

  [routing.substitute]
  claude = ["codex"]          # cards with requires.agent: claude may also run on codex (adapter name or family)

The substitute joins the candidates; `prefer` still orders them, caps and slots still apply. A card opts out with
`requires.agent_strict: true`. `requires.agent: any` cards already take every vendor; `human` is never substituted.
"""
from __future__ import annotations

import copy
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

TEAM_FILE = "team.toml"
SHARED_ONLY = ("daily_tokens", "monthly_usd")
# Keys that describe one machine. 2026-11-28: written in team.toml they were applied to every machine (one host name
# for all of them, one machine's caps everywhere, one control repo and queue). load() ignores them there with a
# warning, and `work team edit` and `work team set` refuse to save them (studio.problems). `[slots]`, `[tools]` and
# `vendors` are not in this list: a team default for those is a documented use.
MACHINE_ONLY = ("host", "caps", "control", "queue")
# Picked up by running workers on every tick, without a restart, from team.toml and worker.toml alike. `adapters`
# and `vendors`: the worker rebuilds its vendor CLIs (Worker._sync_adapters); a run in progress keeps its own.
RELOADABLE = ("repos", "prefer", "fallback_to_subscription", "daily_tokens", "monthly_usd",
              "backstop_factor", "backstop_grace_seconds", "artifacts", "defaults", "milestones",
              "schedules", "notify", "unity", "forecast", "reviewers", "groups", "teams", "studio", "merge", "flow", "adapters",
              "vendors", "update", "planner", "reviews", "billing", "standing", "budgets", "routing",
              "heartbeat_idle_seconds", "idle_heartbeat_max_seconds", "heartbeat_change_seconds", "tests", "cards", "lanes",
              "slots")   # 2026-11-27 (#67): [slots] too; a run already holding a slot keeps it, new claims count the new size
SCALARS = ("host", "caps", "vendors", "poll_seconds", "heartbeat_seconds", "heartbeat_idle_seconds", "idle_heartbeat_max_seconds", "heartbeat_change_seconds", "lease_ttl_seconds",
           "backstop_factor", "backstop_grace_seconds", "keep_failed_worktrees", "max_failed_worktrees", "max_cpu_percent",
           "min_free_ram_gb", "min_free_disk_gb", "daily_tokens", "monthly_usd", "prefer", "fallback_to_subscription", "tools",
           "defaults", "milestones", "schedules", "notify", "unity", "forecast", "reviewers", "groups",
           "teams", "studio", "merge", "update", "planner", "reviews", "billing", "standing", "budgets", "routing", "tests",
           "cards", "lanes", "limits", "flow")

# Files agents must not change unless a card allows it: Unity scenes/prefabs and art sources do not
# merge, so an agent edit can block your own editor work. ScriptableObject data (.asset) stays editable.
BINARY_FORBID = ["**/*.unity", "**/*.prefab", "**/*.mat", "**/*.controller", "**/*.anim", "**/*.overrideController",
                 "**/*.blend", "**/*.fbx", "**/*.psd", "**/*.png", "**/*.tga", "**/*.exr", "**/*.wav", "**/*.lighting"]


def home() -> Path:
    """WORKCARD_HOME, else FOREMAN_HOME, else ~/.workcard, but an existing ~/.foreman when ~/.workcard does not exist
    (names.home_dir: a machine set up before the rename keeps its folder)."""
    from .names import home_dir
    return Path(home_dir(user_home=Path.home()))


@dataclass
class RepoCfg:
    name: str                   # owner/repo
    url: str = ""               # clone url; defaults to https://github.com/<name>.git
    base: str = "main"
    setup: list | None = None   # commands a fresh checkout needs (reposetup.py); None in worker.toml: the team's

    @property
    def clone_url(self) -> str:
        return self.url or f"https://github.com/{self.name}.git"


@dataclass
class Config:
    home: Path
    host: str = field(default_factory=socket.gethostname)
    caps: list[str] = field(default_factory=list)
    vendors: list[str] = field(default_factory=lambda: ["claude"])
    poll_seconds: float = 30
    heartbeat_seconds: float = 60
    heartbeat_idle_seconds: float = 0     # DEPRECATED (2026-11-25): superseded by the idle backoff; only readers' fallback rule for old records uses it
    idle_heartbeat_max_seconds: float = 3600   # an idle worker doubles its gap between heartbeat commits from heartbeat_seconds up to this
    heartbeat_change_seconds: float = 60  # a changed record is pushed at most this often (the latest state, once); never above heartbeat_seconds
    lease_ttl_seconds: float = 600
    backstop_factor: float = 3.0          # x budget.minutes; 0 disables
    backstop_grace_seconds: float = 300
    keep_failed_worktrees: str | bool = "latest"  # latest (per card) | all (true) | none (false)
    max_failed_worktrees: int = 10        # kept failed worktrees on this machine; the oldest go first
    max_cpu_percent: float = 90
    min_free_ram_gb: float = 2
    min_free_disk_gb: float = 5           # free space on the Workcard home's drive; below it nothing new starts
    control_url: str = ""
    control_branch: str = "main"
    queue_backend: str = "github"         # github | file
    queue_path: str = ""
    slots: dict = field(default_factory=lambda: {"agent": 2, "job": 2, "cpu_heavy": 1, "gpu": 1, "cloud": 4, "unity": 1})
    daily_tokens: dict = field(default_factory=dict)   # vendor -> cap across all machines
    monthly_usd: dict = field(default_factory=dict)    # vendor -> month-to-date $ cap across all machines
    prefer: list[str] = field(default_factory=list)    # vendor order for requires.agent any/claude
    fallback_to_subscription: bool = True              # top preferred vendor capped -> next one, or stop
    tools: dict = field(default_factory=dict)          # blender = "...exe", unity = "...exe"
    adapters: dict = field(default_factory=dict)       # name -> {command, args, kind, env_from}
    artifacts: dict = field(default_factory=lambda: {"store": "none"})
    repos: list[RepoCfg] = field(default_factory=list)
    defaults: dict = field(default_factory=lambda: {"forbid": list(BINARY_FORBID)})
    milestones: list[dict] = field(default_factory=list)   # [{name, due, freeze}]
    lanes: list[str] = field(default_factory=list)         # milestone names that are standing lanes, not milestones (forecast.is_lane)
    schedules: list[dict] = field(default_factory=list)    # [{name, at, days, repo, recipe, params} | {..., card, title}]
    notify: dict = field(default_factory=dict)             # {discord_webhook_env, digest_at, events}
    unity: dict = field(default_factory=dict)              # {warm_worktrees, cache_server}
    forecast: dict = field(default_factory=lambda: {"hours_per_day": 8})
    reviewers: list[str] = field(default_factory=list)   # who may accept a verified commit (GitHub logins)
    groups: dict = field(default_factory=dict)            # coordination groups, e.g. {"ui-copy": {"shared": true}}
    teams: dict = field(default_factory=dict)             # studio teams (see studio.py)
    studio: dict = field(default_factory=dict)            # {name, director, high_risk}
    merge: dict = field(default_factory=dict)             # merge queue (see mergeq.py)
    flow: dict = field(default_factory=dict)              # finish work before starting new work (see flow.py)
    update: dict = field(default_factory=dict)            # {source}: what `work update` installs
    planner: dict = field(default_factory=dict)           # {rules_file}: repo-specific card rules for the planner
    reviews: dict = field(default_factory=dict)           # {<role>: {vendor}}: review roles Workcard dispatches itself
    billing: dict = field(default_factory=dict)           # {<vendor>: "subscription" | "api"}; default inferred (money.py)
    standing: list = field(default_factory=list)          # [[standing]] rules every run and review is held to
    budgets: dict = field(default_factory=dict)           # {<name>: {total, unit}}: shared budgets cards reserve from
    routing: dict = field(default_factory=dict)           # {substitute: {<agent>: [vendor]}, keep_caps: [cap]} (above)
    tests: dict = field(default_factory=dict)             # affected-test selection (see affected.py)
    cards: dict = field(default_factory=dict)             # filing rules, e.g. {forbid_acceptance: [...]} (taskspec.py)
    limits: dict = field(default_factory=dict)            # {default_wait_minutes}: a vendor over its usage limit (limits.py)
    source: Path | None = None                          # worker.toml this was loaded from
    unreadable: str = ""                                # why worker.toml could not be read (only load(strict=False) sets it)
    warnings: list[str] = field(default_factory=list)
    team_good: dict | None = field(default=None, repr=False, compare=False)   # the last team.toml that parsed (never written to disk): reload_shared applies worker.toml on it while the file does not parse

    @property
    def control_dir(self) -> Path:
        return self.home / "control"

    @property
    def team_path(self) -> Path:
        return self.control_dir / TEAM_FILE

    def subscription(self, vendor: str | None) -> bool:
        """A vendor billed by subscription: its usd is a list-price equivalent, not money spent, so it never stops a
        mandate. Inferred from the adapter (an API key or Managed Agents means billed); `[billing]` overrides."""
        from .money import SUBSCRIPTION, billing
        return billing(self, vendor) == SUBSCRIPTION

    def substitutes(self, card, implied: list[str] | tuple = ()) -> tuple[list[str], str]:
        """Vendors (adapter names or families) that may run a card asking for another agent, from `[routing]`,
        and when there are none, why not (for `work status`). `implied` = caps the card's checks need beyond
        `requires.caps` (Worker.implied_caps); `keep_caps` matches both with the has_caps prefix rule."""
        from .resources import has_caps
        want = card.requires.agent
        if want in ("any", "human"):
            return [], ""
        r = self.routing or {}
        subs = (r.get("substitute") or {}).get(want) or []
        subs = [subs] if isinstance(subs, str) else list(subs)
        if not subs:
            return [], "no [routing] substitute"
        if getattr(card.requires, "agent_strict", False):
            return [], "requires.agent_strict"
        needed = list(dict.fromkeys([*card.requires.caps, *implied]))
        kept = [k for k in (r.get("keep_caps") or []) if any(has_caps([c], [k]) for c in needed)]
        if kept:
            return [], f"it needs {', '.join(kept)}, which [routing] keep_caps keeps on {want}"
        return subs, ""

    def milestone(self, name: str | None) -> dict | None:
        return next((m for m in self.milestones if m.get("name") == name), None) if name else None

    def repo(self, name: str) -> RepoCfg:
        for r in self.repos:
            if r.name == name:
                return r
        return RepoCfg(name=name)


# -- slot pools (2026-11-27, Workcard #102) ---------------------------------------------------------------------------
# A vendor runs in the `agent` pool (a cloud session: `cloud`) unless its adapter names its own pool:
#
#   [adapters.claude-api]            # team.toml or worker.toml
#   slot = "api"                     # its runs take `api` slots, never an `agent` slot
#
#   [slots]                          # worker.toml: how many of that pool this machine runs at once
#   api = 2                          # left out (or 0): this machine runs no claude-api card (work doctor warns)
#
# The names job, cpu_heavy, gpu, unity and review are other kinds of slot and cannot be a vendor's pool.
AGENT_POOL, CLOUD_POOL = "agent", "cloud"
RESERVED_POOLS = ("job", "cpu_heavy", "gpu", "unity", "review")
_POOL_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def pool_name_problem(where: str, value) -> str:
    """Why `value` cannot be an adapter's `slot`, or ""."""
    if not isinstance(value, str) or not _POOL_NAME.match(value.strip()):
        return (f"{where} slot = {value!r} must be a pool name: lower-case letters, digits, - or _ "
                f"(e.g. slot = \"api\", with [slots] api = 2 in worker.toml)")
    if value.strip() in RESERVED_POOLS:
        return (f"{where} slot = {value!r} is another kind of slot ({', '.join(RESERVED_POOLS)} are taken); "
                f"name the vendor's own pool, e.g. slot = \"api\"")
    return ""


def adapter_pool(settings: dict | None, remote: bool = False) -> str:
    """The slot pool a vendor's runs take: `[adapters.<name>] slot`, else `cloud` for a remote session and `agent`
    for everything else. A value pool_name_problem refuses counts as not set (work doctor and work team edit name it)."""
    raw = settings.get("slot") if isinstance(settings, dict) else None
    if raw is not None and not pool_name_problem("", raw):
        return raw.strip()
    return CLOUD_POOL if remote else AGENT_POOL


def adapter_slot_problems(data: dict) -> list[str]:
    """What is wrong with the `[adapters.<name>] slot` settings of a parsed team.toml or worker.toml ([] when fine)."""
    out = []
    for name, s in ((data or {}).get("adapters") or {}).items():
        if isinstance(s, dict) and "slot" in s:
            bad = pool_name_problem(f"[adapters.{name}]", s["slot"])
            if bad:
                out.append(bad)
    return out


def adapter_effort_problems(data: dict) -> list[str]:
    """What is wrong with the `[adapters.<name>] effort` settings of a parsed team.toml or worker.toml ([] when fine):
    a level the vendor's CLI does not take, or an effort on a kind that has no such setting."""
    from .adapters import BUILTIN
    out = []
    for name, s in ((data or {}).get("adapters") or {}).items():
        if not isinstance(s, dict) or s.get("effort") is None:
            continue
        kind = s.get("kind", name)
        levels = getattr(BUILTIN.get(kind), "efforts", ())
        if not levels:
            out.append(f"[adapters.{name}] effort: the {kind} adapter has no effort setting (leave it out)")
        elif str(s["effort"]).strip().lower() not in levels:
            out.append(f"[adapters.{name}] effort = {s['effort']!r} is not a {kind} level (use {', '.join(levels)})")
    return out


def idle_heartbeat_cap(cfg: Config) -> float:
    """The longest gap between heartbeat commits of an idle worker (`idle_heartbeat_max_seconds`, default an hour).
    Never below `heartbeat_seconds`: a cap under the active rhythm would make an idle worker beat faster than a busy one."""
    cap = float(getattr(cfg, "idle_heartbeat_max_seconds", 0) or 3600)
    return max(cap, float(cfg.heartbeat_seconds))


def review_max_attempts(cfg) -> int:
    """`[reviews] max_attempts` (default 3): how many times a dispatched review that ended with no verdict is sent again, per
    commit and role. An attempt cut short by a stop, pause or update is not counted."""
    try:
        return max(1, int((getattr(cfg, "reviews", None) or {}).get("max_attempts", 3)))
    except (TypeError, ValueError):
        return 3


def review_retry_seconds(cfg) -> float:
    """`[reviews] retry_minutes` (default 5): how long after an attempt ended with no verdict the next one may start."""
    try:
        return max(0.0, float((getattr(cfg, "reviews", None) or {}).get("retry_minutes", 5)) * 60)
    except (TypeError, ValueError):
        return 300.0


def tooling_retries(cfg) -> int:
    """`[defaults] tooling_retries` (default 2): how many times in a row Workcard itself sends a card back to ready after
    a `blocked: tooling` run (a crash, a GitHub or network error, an agent that exited without a change, a refused
    tool). Past that the block goes to the lead's triage and the director like any other. 0 turns the retries off."""
    try:
        return max(0, int((getattr(cfg, "defaults", None) or {}).get("tooling_retries", 2)))
    except (TypeError, ValueError):
        return 2


def tooling_retry_seconds(cfg) -> float:
    """`[defaults] tooling_retry_minutes` (default 5): how long a tooling block rests before its automatic retry, so a
    GitHub incident or a machine short of memory has passed and the retry is not the same failure again."""
    try:
        return max(0.0, float((getattr(cfg, "defaults", None) or {}).get("tooling_retry_minutes", 5)) * 60)
    except (TypeError, ValueError):
        return 300.0


def heartbeat_change_gap(cfg: Config) -> float:
    """The shortest gap between two heartbeat commits caused only by a changed record (`heartbeat_change_seconds`, default 60).
    Never above `heartbeat_seconds`: a lease renewal is due by then, so a coalescing window longer than the renewal gap
    would be a second, slower rhythm. 0 or less turns coalescing off (every change is pushed at once, as before 2026-11-25)."""
    v = getattr(cfg, "heartbeat_change_seconds", 60)
    v = 60.0 if v is None else float(v)
    return max(0.0, min(v, float(cfg.heartbeat_seconds)))


def silent_after_seconds(cfg: Config) -> float:
    """The silence rule for a worker record that does not announce its interval (written by a Workcard from before
    2026-11-25): three heartbeats, or one `heartbeat_idle_seconds` plus a heartbeat when the team set that longer one."""
    idle = float(getattr(cfg, "heartbeat_idle_seconds", 0) or 0) or 2 * float(cfg.heartbeat_seconds)
    return max(3 * float(cfg.heartbeat_seconds), idle + float(cfg.heartbeat_seconds))


def silent_grace_seconds(cfg: Config) -> float:
    """How late a heartbeat may be, past the interval the worker announced, before it counts as silent: two active
    heartbeats, at least two minutes (a push can wait on another machine's push)."""
    return max(2 * float(cfg.heartbeat_seconds), 120.0)


def silent_after_for(w: dict, fallback_s: float, grace_s: float) -> float:
    """How old this worker's record may be before it is silent. The record says when its next heartbeat is due
    (`heartbeat_interval_s`, the gap it announced when it wrote the record: an idle worker backs off to an hour), so the
    limit is that interval plus a grace. A record without the field (an older Workcard) gets `fallback_s`, the old rule."""
    iv = w.get("heartbeat_interval_s")
    if isinstance(iv, (int, float)) and not isinstance(iv, bool) and iv > 0:
        return float(iv) + grace_s
    return fallback_s


def worker_age_seconds(w: dict, at=None) -> float | None:
    from .util import now, parse_iso
    try:
        return ((at or now()) - parse_iso(w["heartbeat"])).total_seconds()
    except Exception:
        return None


def worker_silent(cfg: Config, w: dict, at=None) -> bool:
    """The one judgment `work status`, `work why`, the dashboard, forecasts and update turns use for "this worker is down"."""
    age = worker_age_seconds(w, at)
    return age is None or age >= silent_after_for(w, silent_after_seconds(cfg), silent_grace_seconds(cfg))


class SettingsError(ValueError):
    """worker.toml does not parse. A command ends with this one line and exit code 1 (cli.main); `work doctor` loads the
    rest with load(strict=False) and reports it; a running worker keeps the settings it has (reload_shared)."""

    def __init__(self, problem: str):
        super().__init__(f"{problem}. Correct that line; work doctor checks the file.")
        self.problem = problem


def _repos(cfg: Config, entries, source) -> list[RepoCfg]:
    """The [[repos]] entries. 2026-11-28: a key RepoCfg does not have (`branch` for `base`) raised TypeError in every
    command on every machine. The key is ignored, an entry without a name is left out, and a warning names both."""
    known = ("name", "url", "base", "setup")
    out = []
    for r in entries if isinstance(entries, list) else [entries]:
        if not isinstance(r, dict):              # `repos = ["acme/app"]`: a string, not a table (2026-11-28: AttributeError)
            cfg.warnings.append(f"{source}: a [[repos]] entry must be a table, not {r!r}; ignoring it (write "
                                f"[[repos]] on its own line, then name = \"owner/repo\" under it)")
            continue
        unknown = sorted(k for k in r if k not in known)
        if unknown:
            cfg.warnings.append(f"{source}: [[repos]] {r.get('name') or 'entry'} has unknown key(s) "
                                f"{', '.join(unknown)}; ignoring them (a repo takes {', '.join(known)})")
        if not r.get("name"):
            cfg.warnings.append(f"{source}: a [[repos]] entry has no name; ignoring it (write name = \"owner/repo\")")
            continue
        out.append(RepoCfg(**{k: v for k, v in r.items() if k in known}))
    return out


def _apply(cfg: Config, data: dict, skip: tuple = (), source="") -> None:
    for key in SCALARS:
        if key in data and key not in skip:
            if key == "defaults":                # merged: a [defaults] table must not drop the binary-safe forbid list
                cfg.defaults = {**cfg.defaults, **(data[key] or {})}
            else:
                setattr(cfg, key, data[key])
    cfg.slots.update(data.get("slots", {}))
    cfg.artifacts.update(data.get("artifacts", {}))
    for name, settings in data.get("adapters", {}).items():
        cfg.adapters[name] = {**cfg.adapters.get(name, {}), **settings}
    ctl = data.get("control", {})
    cfg.control_url = ctl.get("url", cfg.control_url)
    cfg.control_branch = ctl.get("branch", cfg.control_branch)
    q = data.get("queue", {})
    cfg.queue_backend = q.get("backend", cfg.queue_backend)
    cfg.queue_path = q.get("path", cfg.queue_path)
    if "repos" in data:
        cfg.repos = _repos(cfg, data["repos"], source)


def machine_only(data: dict) -> list[str]:
    """The MACHINE_ONLY keys a parsed team.toml sets, as they are written: `host`, `caps`, `[control]`, `[queue]`."""
    return [f"[{k}]" if k in ("control", "queue") else k for k in MACHINE_ONLY if k in (data or {})]


def _read(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def load(path: Path | None = None, strict: bool = True, team: dict | None = None) -> Config:
    """The settings of this machine. A worker.toml that does not parse raises SettingsError (2026-11-28: every command
    ended in a TOMLDecodeError traceback); with strict=False (`work doctor`) it is read as empty and named in
    `unreadable`, so the other checks still run. `team`: the parsed team table to use instead of reading team.toml
    (reload_shared passes the last one that parsed while the file on disk does not)."""
    h = home()
    path = path or h / "worker.toml"
    unreadable = ""
    try:
        machine = _read(path)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        unreadable = f"{path} is not valid TOML ({e})"
        if strict:
            raise SettingsError(unreadable) from None
        machine = {}
    cfg = Config(home=h, source=path if path.exists() else None, unreadable=unreadable)
    team_file = cfg.team_path
    try:
        team = copy.deepcopy(team) if team is not None else _read(team_file)
        cfg.team_good = copy.deepcopy(team)
    except tomllib.TOMLDecodeError as e:
        team = {}
        cfg.warnings.append(f"{team_file} is not valid TOML ({e}); ignoring team settings")
    if team:
        local = machine_only(team)
        if local:
            cfg.warnings.append(f"{team_file} sets {', '.join(local)}, which describe one machine: ignoring them here "
                                f"(remove them with `work team edit`; each machine sets its own in worker.toml)")
            team = {k: v for k, v in team.items() if k not in MACHINE_ONLY}
        _apply(cfg, team, source=team_file)
        ignored = [k for k in SHARED_ONLY if k in machine]
        if ignored:
            cfg.warnings.append(f"worker.toml sets {', '.join(ignored)} but the team file owns shared caps; "
                                f"ignoring the machine values (edit them with `work team edit`)")
        shared = {r.name.lower(): r.setup for r in cfg.repos}
        _apply(cfg, machine, skip=SHARED_ONLY, source=path)
        for r in cfg.repos:                      # a machine's own [[repos]] list does not lose what the team's repo needs
            if r.setup is None:
                r.setup = shared.get(r.name.lower())
    else:
        _apply(cfg, machine, source=path)
    return cfg


def needs_restart(before: dict, after: dict) -> list[str]:
    """Team settings changed between two parsed team.toml files that a running worker only reads at start."""
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k) and k not in RELOADABLE)


def reload_shared(cfg: Config) -> Config:
    """Refresh team-level settings on a running worker (call after the control repo refreshed).
    Configs built in code (tests, demo) have no source file and are left alone."""
    if cfg.source is None:
        return cfg

    def keep(why: str, path=None) -> Config:
        msg = f"{path or cfg.source} {why}; keeping the settings already loaded"
        if msg not in cfg.warnings:
            cfg.warnings.append(msg)
        return cfg

    # A save cut short leaves worker.toml missing, empty or half written. Each would read as "no settings" (vendors
    # back to the default ["claude"]) or raise into the tick, so the worker keeps what it has until the file is whole.
    try:
        text = Path(cfg.source).read_text(encoding="utf-8")
    except FileNotFoundError:
        return keep("is missing")
    except (OSError, ValueError) as e:              # ValueError: UnicodeDecodeError from a cut-off multibyte write
        return keep(f"could not be read ({e})")
    if not text.strip():
        return keep("is empty")
    # 2026-11-28: load() reads a team.toml that does not parse as no team settings at all, so one typo pushed to the
    # control repo emptied repos, merge and prefer on every running worker, and nothing said so. The worker keeps
    # what it has until the file parses again; the worker's log, `work doctor` and one `owner` notice name the error.
    # worker.toml still applies meanwhile (2026-11-28: an edit to it, such as removing a vendor that misbehaves, waited
    # for the team file to be repaired): it is loaded on the last team.toml that parsed (cfg.team_good), so the team's
    # repos, merge and prefer stay as they were and the machine's own keys are the new ones.
    team = None
    try:
        team = _read(cfg.team_path)
    except tomllib.TOMLDecodeError as e:
        if cfg.team_good is None:                # this worker never read a team file that parsed: nothing to apply on
            return keep(f"is not valid TOML ({e})", cfg.team_path)
        msg = f"{cfg.team_path} is not valid TOML ({e}); keeping the settings already loaded"
        if msg not in cfg.warnings:
            cfg.warnings.append(msg)
        team = cfg.team_good
    except (OSError, ValueError) as e:
        return keep(f"could not be read ({e})", cfg.team_path)
    try:
        tomllib.loads(text)
        fresh = load(cfg.source, team=team)      # reads worker.toml again too: a vendor added there counts
    except (OSError, ValueError) as e:            # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        return keep(f"could not be read ({e})")
    from .autoupdate import problems as update_problems
    bad = update_problems(fresh.update)
    for key in RELOADABLE:
        if key == "update" and bad:
            # a mistyped `auto` or quiet hour must neither stop the worker nor switch its updates on or off by accident
            msg = f"{'; '.join(bad)}; keeping the [update] settings already loaded"
            if msg not in cfg.warnings:
                cfg.warnings.append(msg)
            continue
        setattr(cfg, key, getattr(fresh, key))
    cfg.team_good = fresh.team_good
    return cfg

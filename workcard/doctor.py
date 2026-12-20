"""`work doctor`: one re-runnable health check for a machine, with a fix for every problem."""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .detect import in_packaged_app, launcher_target, private_installs, synced_folder
from .util import read_json, run

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    fix: str = ""


def _cmd_ok(cmd: list[str], timeout: float = 30) -> tuple[bool, str]:
    if not shutil.which(cmd[0]):
        return False, f"{cmd[0]} not found on PATH"
    try:
        p = run(cmd, check=False, timeout=timeout)
    except Exception as e:
        return False, str(e)
    return p.returncode == 0, (p.stdout or p.stderr).strip().splitlines()[0] if (p.stdout or p.stderr).strip() else ""


def other_homes(current: "os.PathLike | str", user_home: str | None = None) -> list:
    """Folders on this machine that hold a worker.toml: the current home, ~/.workcard, ~/.foreman (the home's name
    before the rename) and any ~/fm-* folder. A machine with two of them has had two setups; WORKCARD_HOME pointing
    at an empty one is the usual mistake."""
    base = Path(user_home) if user_home else Path.home()
    found = []
    for p in [Path(current), base / ".workcard", base / ".foreman", *sorted(base.glob("fm-*"))]:
        try:
            if (p / "worker.toml").is_file() and p.resolve() not in [f.resolve() for f in found]:
                found.append(p)
        except OSError:
            continue
    return found


def install_checks(fm_path: str | None) -> list[Check]:
    """An install made from inside an MSIX app (Claude Desktop) writes its tool folder to the app's private storage:
    `fm.exe` lands in the real ~/.local/bin, but points at a Python nothing outside the app can see."""
    fix = ("from your own PowerShell, not a session inside the app: "
           "uv tool install --force <workcard source>")
    out = []
    target = launcher_target(fm_path) if fm_path and fm_path.lower().endswith(".exe") else None
    if target and not os.path.exists(target):
        out.append(Check("work launcher", FAIL, f"{fm_path} starts {target}, which does not exist here", fix))
    for path in private_installs():
        out.append(Check("private install", WARN, f"{path}: only that app can see this copy of Workcard", fix))
    if in_packaged_app():
        out.append(Check("packaged app", WARN, "this process runs in an MSIX app: what it installs under %APPDATA% stays "
                                               "in private storage", "install Workcard " + fix))
    return out


def _sandbox_override(value: str) -> str | None:
    """`sandbox_mode=...` from a `-c`/`--config` override, or None."""
    key, _, val = value.partition("=")
    return val.strip().strip("\"'") if key.strip() == "sandbox_mode" and val.strip() else None


def codex_sandbox(args: list[str], default: str = "read-only") -> str:
    """The sandbox mode a `codex exec` with these args runs in. With no flag it is `default`: Codex's own default for
    `exec` is `read-only`, unless ~/.codex/config.toml sets `sandbox_mode` (codex_config_sandbox).
    `--dangerously-bypass-approvals-and-sandbox`/`--yolo` is full access."""
    args = [str(a) for a in args or []]
    mode = default
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a in ("--dangerously-bypass-approvals-and-sandbox", "--yolo"):
            return "danger-full-access"
        if a in ("--sandbox", "-s") and nxt:
            mode = nxt
        elif a.startswith(("--sandbox=", "-s=")):
            mode = a.split("=", 1)[1]
        elif a in ("-c", "--config") and _sandbox_override(nxt):
            mode = _sandbox_override(nxt)
        elif a.startswith(("--config=", "-c=")) and _sandbox_override(a.split("=", 1)[1]):
            mode = _sandbox_override(a.split("=", 1)[1])
    return mode


def codex_config_sandbox(path=None) -> str | None:
    """`sandbox_mode` at the top of Codex's own config ($CODEX_HOME/config.toml, default ~/.codex), or None."""
    import tomllib
    if path is None:
        path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        mode = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("sandbox_mode")
    except (OSError, ValueError):
        return None
    return mode if isinstance(mode, str) and mode else None


def _under(path, root: str) -> bool:
    """`path` is inside `root` (Windows paths: either slash, any case)."""
    if not path or not root:
        return False
    norm = lambda x: str(x).replace("\\", "/").rstrip("/").lower()
    return norm(path).startswith(norm(root) + "/")


def codex_sandbox_checks(cfg, appdata: str | None = None, fm_paths: list | None = None,
                         nuget_config=None, codex_config=None) -> list[Check]:
    """Windows (2026-11-09): Codex's `workspace-write` (and `read-only`) sandbox denies every read and start under
    %APPDATA% ("Access is denied", Norwegian "Ingen tilgang"). The uv-installed `work` lives there
    (%APPDATA%/uv/tools, and the ~/.local/bin shim starts that Python), and so does NuGet's user config
    (%APPDATA%/NuGet/NuGet.Config), so `work` and `dotnet restore` fail inside every Codex run on this machine.
    Callers pass `appdata`, `fm_paths` and `nuget_config` in tests; by default they are read from this machine."""
    from .adapters import get_adapter
    from .detect import launcher_target
    appdata = os.environ.get("APPDATA", "") if appdata is None else appdata
    if not appdata:
        return []
    if fm_paths is None:
        fm = shutil.which("workcard")
        fm_paths = [fm, launcher_target(fm) if fm and fm.lower().endswith(".exe") else None, sys.executable]
    if nuget_config is None:
        nuget_config = Path(appdata) / "NuGet" / "NuGet.Config"
    fm_hit = next((str(p) for p in fm_paths if p and _under(p, appdata)), "")
    nuget_hit = str(nuget_config) if nuget_config and Path(nuget_config).is_file() and _under(nuget_config, appdata) else ""
    if not fm_hit and not nuget_hit:
        return []
    out = []
    for vendor in cfg.vendors:
        try:
            a = get_adapter(vendor, (cfg.adapters or {}).get(vendor))
        except (KeyError, ValueError):
            continue
        if a.kind != "codex":
            continue
        home_mode = codex_config_sandbox(codex_config)
        mode = codex_sandbox(a.args, default=home_mode or "read-only")
        if mode == "danger-full-access":
            continue
        what = []
        if fm_hit:
            what.append(f"`work` ({fm_hit}) cannot start")
        if nuget_hit:
            what.append(f"{nuget_hit} cannot be read, so `dotnet restore` fails")
        flagged = codex_sandbox(a.args, default="") != ""
        flag = (f"--sandbox {mode}" if flagged else
                f"no --sandbox flag, and the Codex config sets sandbox_mode = \"{mode}\"" if home_mode else
                "no --sandbox flag and no sandbox_mode in the Codex config (codex exec then runs read-only)")
        out.append(Check(f"vendor {vendor} sandbox", FAIL if nuget_hit else WARN,
                         f"{flag}: on Windows that sandbox denies access to everything under %APPDATA% ({appdata}) "
                         f"(\"Access is denied\" / \"Ingen tilgang\"), so inside its runs " + " and ".join(what),
                         f'in team.toml (work team edit): [adapters.{vendor}] args = ["--sandbox", "danger-full-access"]. '
                         "The agent then runs with your user's rights; the worker still runs the checks, commits and "
                         "pushes itself, and scope/forbid still apply to what it may merge"))
    return out


def repo_file_checks(cfg) -> list[Check]:
    """A code repo that still keeps its recipes or director rules in `.foreman/` (issue 6). They are read from there,
    but that folder is also every run's folder, which a worker's clone ignores: a card cannot add a file to it. Read
    from the base branch of this machine's clone of the repo; a repo this machine has not cloned is not judged."""
    from . import names
    out = []
    for r in cfg.repos:
        clone = cfg.home / "repos" / r.name.replace("/", "__")
        if not (clone / ".git").exists():
            continue
        old = [p for p in (names.repo_paths("recipes")[1] + "/", names.repo_paths("director.md")[1])]
        try:
            listed = run(["git", "-c", "core.quotepath=false", "ls-tree", "--name-only", f"origin/{r.base}", *old],
                         cwd=clone, check=False, timeout=60)
        except Exception:
            continue
        found = sorted({"/".join(l.strip().split("/")[:2]) for l in listed.stdout.splitlines() if l.strip()}) \
            if listed.returncode == 0 else []
        if found:
            out.append(Check(f"repo {r.name} files", WARN,
                             f"{', '.join(found)} on {r.base}: `{names.OLD_REPO_DIR}/` is also every run's folder, so a card "
                             f"cannot add a file there",
                             f"in {r.name}: git mv {names.OLD_REPO_DIR}/recipes {names.REPO_DIR}/recipes  (and director.md); "
                             f"both places are read"))
    return out


def suspect_checks(cfg, root=None) -> list[Check]:
    """Hosts whose checks fail where other hosts pass the same code (suspect.py, #68): a mark is a warning (that host is
    offered no card needing the capability); strikes below the threshold are shown, changing nothing."""
    from . import suspect
    out = []
    data = suspect.marks(root or cfg.control_dir)
    for host, caps in sorted(data.items()):
        for cap, m in sorted((caps or {}).items()):
            if not isinstance(m, dict) or not (m.get("strikes") or m.get("marked_at")):
                continue
            if m.get("marked_at"):
                out.append(Check(f"suspect {m.get('host') or host}", WARN, suspect.describe(m) + f"; it is offered no "
                                 f"card that needs {cap}", f"fix the machine, then work doctor --clear-suspect "
                                 f"{m.get('host') or host}:{cap} (a passing check there clears it too)"))
            else:
                out.append(Check(f"suspect {m.get('host') or host}", OK, suspect.describe(m), ""))
    return out


def pool_checks(cfg) -> list[Check]:
    """`[adapters.<name>] slot` (#102): a vendor in its own pool runs here only when worker.toml gives that pool a size.
    Left out, the pool has 0 slots on this machine and the vendor's cards wait for another machine."""
    from .config import AGENT_POOL, CLOUD_POOL, adapter_pool, pool_name_problem
    out = []
    for vendor in cfg.vendors or []:
        s = (cfg.adapters or {}).get(vendor) or {}
        if "slot" not in s:
            continue
        bad = pool_name_problem(f"[adapters.{vendor}]", s["slot"])
        if bad:
            out.append(Check(f"vendor {vendor} slot", WARN, bad + "; until then it runs in the agent pool",
                             "work team edit (or worker.toml)"))
            continue
        pool = adapter_pool(s)
        if pool in (AGENT_POOL, CLOUD_POOL):
            continue
        try:
            size = int((cfg.slots or {}).get(pool) or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            out.append(Check(f"vendor {vendor} slot", WARN, f"{vendor} runs in the `{pool}` slot pool and this machine "
                             f"has no {pool} slots, so it runs no {vendor} card here",
                             f"add `[slots] {pool} = 2` (any number) to {cfg.home / 'worker.toml'}, or leave it out "
                             f"on purpose"))
        else:
            out.append(Check(f"vendor {vendor} slot", OK, f"{size} `{pool}` slot(s), apart from the agent slots", ""))
    return out


def notify_checks(cfg) -> list[Check]:
    """Can this machine send a notice? 2026-11-26: the webhook variable was missing from every worker's environment,
    no notice had ever been sent, and nothing said so. Nothing is checked when team.toml has no
    `[notify] discord_webhook_env` (notices are off on purpose). The value is never shown."""
    from . import notify
    name = notify.webhook_env(cfg)
    if not name:
        return []
    problem = notify.webhook_problem(cfg)
    if problem:
        return [Check("notices", WARN, problem,
                      f"set {name} as a User environment variable on this machine (no restart needed), "
                      f"then prove it with `work notify test`")]
    where = "process environment" if notify.webhook_url(cfg)[1] == "process" else "registry (read when a notice is sent)"
    return [Check("notices", OK, f"{name} is set in the {where} (value never shown); `work notify test` sends one test message")]


def checks(cfg, network: bool = True) -> list[Check]:
    from .adapters import get_adapter
    out: list[Check] = []
    add = lambda *a: out.append(Check(*a))

    v = sys.version_info
    add("python", OK if v >= (3, 11) else FAIL, f"{v.major}.{v.minor}.{v.micro}", "install Python 3.11+")

    ok, detail = _cmd_ok(["git", "--version"])
    add("git", OK if ok else FAIL, detail, "install git: https://git-scm.com")
    if ok and os.name == "nt":
        lp = run(["git", "config", "--global", "core.longpaths"], check=False).stdout.strip()
        add("git long paths", OK if lp == "true" else WARN, lp or "not set",
            "git config --global core.longpaths true   (deep Unity/node paths exceed 260 chars)")

    if cfg.queue_backend == "github" and not cfg.unreadable:      # unreadable: the backend is a default, not this machine's
        ok, detail = _cmd_ok(["gh", "--version"])
        add("gh CLI", OK if ok else FAIL, detail, "install the GitHub CLI: https://cli.github.com")
        if ok and network:
            ok, detail = _cmd_ok(["gh", "auth", "status"])
            add("gh login", OK if ok else FAIL, detail, "gh auth login && gh auth setup-git")

    sync = synced_folder(cfg.home)
    add("workcard home", FAIL if sync else OK, str(cfg.home),
        f"{sync} sync corrupts git worktrees: set WORKCARD_HOME to a local folder, e.g. C:/dev/.workcard" if sync else "")

    others = [p for p in other_homes(cfg.home) if p.resolve() != Path(cfg.home).resolve()]
    if cfg.unreadable:
        # 2026-11-28: work doctor itself ended in a traceback on such a file. The checks below ran without this machine's settings.
        add("worker config", FAIL, cfg.unreadable,
            f"correct that line in {cfg.source} (a Windows path goes in single quotes, or with forward slashes); until "
            f"then the other work commands stop with this message and a running worker keeps the settings it had")
    elif cfg.source:
        add("worker config", OK, str(cfg.source), "")
    elif others:
        add("worker config", FAIL, f"no worker.toml in {cfg.home}; found one in {', '.join(str(p) for p in others)}",
            f"set WORKCARD_HOME to {others[0]} (that is this machine's existing home), or `work setup` to start fresh here")
    else:
        add("worker config", FAIL, str(cfg.home / "worker.toml"), "work setup")
    if cfg.source and others:
        add("other homes", WARN, "another Workcard home also holds a worker.toml: " + ", ".join(str(p) for p in others),
            "a leftover from an earlier setup; delete it once you are sure nothing points at it")
    for w in cfg.warnings:
        if w.startswith(f"{cfg.team_path} is not valid TOML"):
            # 2026-11-28: a warning before. No team setting is read from such a file (no repos, no reviewers, no caps)
            add("config", FAIL, w, "work team edit  (correct the line it names; running workers keep the settings they "
                                   "had, a worker that starts reads none of team.toml)")
            continue
        add("config", WARN, w, "work team edit")

    if cfg.unreadable:
        # 2026-11-28: the checks below ran on defaults and added consequences ("control repo not configured") to the one
        # real problem. Only what does not depend on this machine's settings still runs.
        add("workcard on PATH", OK if shutil.which("workcard") else WARN, shutil.which("workcard") or "not found",
            "install with `uv tool install` or `pipx install` so apps and plugins can start `work mcp`")
        if os.name == "nt":
            out.extend(install_checks(shutil.which("workcard")))
        add("other checks", WARN, "skipped: the control repo, repos, vendors, tools, slots and the background worker are "
            "checked against this machine's settings, and worker.toml does not parse",
            f"correct {cfg.source or cfg.home / 'worker.toml'}, then run work doctor again")
        return out

    if not cfg.control_url:
        add("control repo", FAIL, "not configured", "work setup --control <owner>/workcard-control")
    elif cfg.control_dir.exists() and not (cfg.control_dir / ".git").exists():
        add("control repo", FAIL, f"{cfg.control_dir} is a plain folder, not a clone: workers here read settings nobody "
                                  "else sees and record nothing", "move it away (rename it control.broken) and run work setup")
    elif network:
        ok, detail = _cmd_ok(["git", "ls-remote", "--heads", cfg.control_url], timeout=60)
        add("control repo", OK if ok else FAIL, cfg.control_url if ok else detail,
            "check the URL and that `gh auth setup-git` was run")
    lost = read_json(cfg.control_dir / ".git" / "fm-rescued.json", []) or []
    if lost:
        add("control hand edits", WARN, f"{len(lost)} hand edit(s) in the control clone conflicted with origin and were "
            "kept aside: " + "; ".join(f"{x.get('sha', '')[:8]} {x.get('subject', '')}" for x in lost[:3]),
            f"git -C {cfg.control_dir} log refs/foreman/rescued  (re-apply with work team edit, then delete "
            f"{cfg.control_dir / '.git' / 'fm-rescued.json'})")
    if cfg.team_path.exists():
        try:
            import tomllib
            from . import studio
            parsed = tomllib.loads(cfg.team_path.read_text(encoding="utf-8"))
            bad, odd = studio.problems(parsed), studio.people_warnings(parsed)
        except Exception:
            bad, odd = [], []                        # invalid TOML is reported by the config check
        from .config import machine_only
        for b in bad:
            # keys that describe one machine are ignored in team.toml and named by the `config` warning above: the team
            # keeps working on them being ignored, so that is not a failed check (work team edit still refuses to save them)
            if machine_only(parsed) and b.startswith(", ".join(machine_only(parsed)) + " cannot be set"):
                continue
            add("team settings", FAIL, b, "work team edit")
        for w in odd:
            add("people", WARN, w, "work team edit  (see `work whoami`)")
    add("team settings", OK if cfg.team_path.exists() else WARN,
        str(cfg.team_path) if cfg.team_path.exists() else "no team.toml yet",
        "work setup creates it; edit with `work team edit`")

    if not cfg.repos:
        add("repos", WARN, "no code repos configured", "work team edit  (add [[repos]] entries)")
    elif cfg.queue_backend == "github" and network and shutil.which("gh"):
        for r in cfg.repos:
            p = run(["gh", "label", "list", "-R", r.name, "--search", "fm:", "--json", "name"], check=False, timeout=60)
            names = {l["name"] for l in json.loads(p.stdout or "[]")} if p.returncode == 0 else set()
            add(f"repo {r.name}", OK if "fm:ready" in names else WARN,
                "labels present" if "fm:ready" in names else (p.stderr.strip() or "fm:* labels missing"),
                f"work labels {r.name}")

    out.extend(repo_file_checks(cfg))

    secret_sources = {s for a in cfg.adapters.values() for s in a.get("env_from", {}).values()}
    for vendor in cfg.vendors:
        try:
            a = get_adapter(vendor, cfg.adapters.get(vendor))
        except (KeyError, ValueError) as e:
            add(f"vendor {vendor}", FAIL, str(e), "fix [adapters] in worker.toml or team.toml")
            continue
        if a.kind == "managed":                            # Managed Agents: API key, GitHub token, the SDK
            try:
                import anthropic  # noqa: F401
                sdk = True
            except ImportError:
                sdk = False
            if a.missing_env():
                add(f"vendor {vendor}", FAIL, f"env var {', '.join(a.missing_env())} not set (value never shown)",
                    "set the API key and a fine-grained GitHub token (Contents: read and write) as user variables")
            elif not sdk:
                add(f"vendor {vendor}", FAIL, "the anthropic package is not installed", 'pip install "workcard[managed]"')
            else:
                add(f"vendor {vendor}", OK, f"Managed Agents ({a.model}, ${a.budget_usd:g} per session)")
        elif getattr(a, "routine", ""):                   # a cloud routine: only its trigger token is needed here
            if a.missing_env():
                add(f"vendor {vendor}", FAIL, f"env var {', '.join(a.missing_env())} not set (value never shown)",
                    "set the routine's API trigger token as a user environment variable, then restart the worker")
            else:
                add(f"vendor {vendor}", OK, f"routine {a.routine} (cloud, plan-billed)")
        elif not shutil.which(a.command):
            add(f"vendor {vendor}", FAIL, f"`{a.command}` not on PATH", f"install the {a.kind} CLI or remove it from vendors")
        elif a.missing_env():
            add(f"vendor {vendor}", FAIL, f"env var {', '.join(a.missing_env())} not set (value never shown)",
                "set it as a user environment variable on this machine, then restart the worker")
        else:
            add(f"vendor {vendor}", OK, shutil.which(a.command))
    from . import vendorhold
    for vendor, hold in vendorhold.active(cfg.home).items():  # the worker took it out of rotation here (vendorhold.py)
        add(f"vendor {vendor} held", WARN, vendorhold.describe(vendor, hold),
            f"fix {vendor} on this machine (log in, check its key), then delete {cfg.home / vendorhold.FILE}")
    out.extend(pool_checks(cfg))
    out.extend(suspect_checks(cfg))
    if os.environ.get("ANTHROPIC_API_KEY"):
        add("ANTHROPIC_API_KEY", WARN, "set in this environment",
            "Workcard strips it from subscription runs, but other tools here will bill your API account; "
            f"prefer a dedicated variable ({', '.join(sorted(secret_sources)) or 'WORKCARD_CLAUDE_API_KEY'}) via env_from")

    from . import detect
    for tool, (path, source) in sorted(detect.tool_sources(cfg).items()):      # issue 108: say where each path is from
        exists = bool(path) and (os.path.exists(path) or shutil.which(path))
        add(f"tool {tool}", OK if exists else FAIL, f"{path} (from {source})",
            "the path in [tools] of worker.toml is gone and no install was found: fix or remove the entry")

    add("workcard on PATH", OK if shutil.which("workcard") else WARN, shutil.which("workcard") or "not found",
        "install with `uv tool install` or `pipx install` so apps and plugins can start `work mcp`")
    if os.name == "nt":
        out.extend(install_checks(shutil.which("workcard")))
    for vendor, settings in (cfg.adapters or {}).items():
        if "--full-auto" in (settings or {}).get("args", []) and vendor in cfg.vendors:
            add(f"vendor {vendor} args", WARN, "--full-auto: current Codex rejects it",
                'use args = ["--sandbox", "workspace-write"] (work team edit); on Windows see the codex sandbox check')
    if os.name == "nt":
        out.extend(codex_sandbox_checks(cfg))

    try:
        from .service import status as service_status
        st = service_status()
        add("background worker", OK if st["installed"] else WARN, st["detail"], "work worker install")
        if st.get("stops_on_battery"):
            add("worker on battery", WARN, "the task stops when this laptop is unplugged",
                "work worker install   (only when no local claims are running: it restarts the task definition)")
        if st.get("no_restart"):
            # 2026-11-26: tasks registered before that day have no restart-on-failure, and `work update` keeps the task
            add("worker restart", WARN, "the task is not started again when the worker process dies",
                "work worker install   (only when no local claims are running: it restarts the task definition)")
    except Exception as e:
        add("background worker", WARN, str(e), "")
    out.extend(notify_checks(cfg))
    out.extend(disk_checks(cfg))
    out.extend(billing_checks(cfg))
    out.extend(flake_checks(cfg))
    out.extend(tests_checks(cfg))
    if network and cfg.repos:
        try:
            from .queue import make_queue
            queue = make_queue(cfg)
            out.extend(board_checks(cfg, [i for r in cfg.repos for i in queue.list(r.name)]))
        except Exception as e:
            add("board", WARN, f"could not read the board: {e}", "")
    from .update import install_info, pause_reason, update_failed
    info = install_info()
    add("workcard version", OK, f"workcard {info['version']}" + (f" at commit {info['commit'][:7]}" if info["commit"] else ""))
    failed = update_failed(cfg.home)
    if failed:
        # 2026-11-09: an update failed half-way, the old version stayed installed and only a PAUSED file said anything
        add("update", FAIL, failed, f"read {cfg.home / 'update.log'}, then work update again from your own PowerShell "
                                    f"or terminal (a successful update, or work update --check, clears this; so does a "
                                    f"worker that finds itself on the target commit)")
    from . import autoupdate, updatelock
    from .update import attempts, source_ref
    from .util import now
    lock = updatelock.read(cfg.home)
    if lock:
        import time as _time
        add("update lock", WARN, f"an update is installing on this machine since "
                                 f"{_time.strftime('%H:%M', _time.localtime(lock['since']))}: every other work command "
                                 f"leaves at once (exit {updatelock.EXIT}) until it is done",
            f"wait a minute; the lock ({cfg.home / updatelock.NAME}) is ignored once it is "
            f"{updatelock.STALE_S // 60} minutes old")
    auto, _ = autoupdate.settings(cfg.update)      # a bad value is named by the team settings check above
    if auto["auto"] in autoupdate.AUTO:
        mode = auto["auto"]
        spec = str((cfg.update or {}).get("source") or "")
        bad = autoupdate.failures(attempts(cfg.home), now())
        if not source_ref(spec):
            add("update when idle", WARN, f'[update] auto = "{mode}" but source {spec!r} is not a git URL: there is no '
                                          "commit to compare with, so nothing updates",
                'set [update] source = "workcard @ git+https://github.com/SteffenVetrhus/workcard" (work team edit)')
        elif not info["commit"]:
            add("update when idle", WARN, f'[update] auto = "{mode}" but this install records no commit (not installed '
                                          "from git): it is never updated automatically",
                "work update once, from the git source")
        elif len(bad) >= autoupdate.MAX_FAILURES:
            add("update when idle", WARN, f"automatic updates failed {len(bad)} times in 24 hours on this machine: no "
                                          f"more are tried until a person has looked",
                f"read {cfg.home / 'update.log'}, then work update from your own PowerShell or terminal")
        elif mode == "idle":
            add("update when idle", OK, "on: this worker updates itself when it is idle and it is its turn")
        else:
            add("update when idle", OK, f"on (drain): when it is behind and it is its turn this worker stops starting "
                                        f"new work, lets running work finish (at most {auto['drain_minutes']:g} min) "
                                        f"and installs; open apps' work mcp servers are "
                                        f"{'stopped for it' if auto['stop_apps'] else 'waited for (stop_apps is off)'}")
    records = [read_json(p) for p in sorted((cfg.control_dir / "workers").glob("*.json"))]
    target = autoupdate.team_target([r for r in records if r])
    if target:
        # per machine, plainly: on target / behind and why it has not updated yet / updating since
        for r in records:
            if r and r.get("host"):
                behind = r.get("commit") and not autoupdate.same_commit(r["commit"], target)
                add(f"update {r['host']}", WARN if r.get("update_failed") else OK,
                    autoupdate.machine_line(r, target, now()).split(": ", 1)[1],
                    "" if not behind else "it updates itself when its turn comes; work update there does it now")
    for host, commit, since in autoupdate.stuck(records, now()):
        add("update when idle", WARN, f"{host} did not come back from an update to {commit[:7]} (started {since})",
            f"look at {host}: read update.log there and run work update by hand; no other machine updates itself to "
            f"{commit[:7]} until {host} heartbeats again")
    reason = pause_reason(cfg.home)
    if reason is not None:
        add("paused", WARN, "this worker is paused" + (f": {reason}" if reason != "paused" else ""), "work worker resume")
    team_pause = read_json(cfg.control_dir / "paused.json")
    if team_pause:
        add("team paused", WARN, f"every worker is paused by {team_pause.get('by')} since {team_pause.get('at')}"
            + (f" ({team_pause['reason']})" if team_pause.get("reason") else ""), "work resume --all")
    return out


def board_checks(cfg, issues: list) -> list[Check]:
    """Settings and cards that quietly cost throughput: a `[unity] heavy_checks` pattern that matches no check of any
    open card (it was compared with the whole command, so `cold-launch*` never matched and two Player builds ran at
    once), and ready cards that all claim one wide glob (every engine card held `server/tests/**`, so one ran at a
    time)."""
    from .resources import heavy_match
    from .taskspec import CardError, parse_card
    from .util import scopes_overlap
    out, cards = [], {}
    for i in issues:
        if i.closed:
            continue
        try:
            cards[i.key] = (i, parse_card(i.body))
        except CardError:
            continue
    checks = []
    for _, c in cards.values():
        for a in [*c.acceptance, *c.generate]:
            checks += [(cmd, a.target) for cmd in [a.cmd, *(a.os or {}).values()] if cmd] or [("", a.target)]
    for pattern in (cfg.unity or {}).get("heavy_checks") or []:
        if checks and not any(heavy_match(str(pattern), cmd, target) for cmd, target in checks):
            out.append(Check("heavy_checks", WARN, f"[unity] heavy_checks pattern {pattern!r} matches no check of the "
                             f"{len(cards)} open card(s)", "match a script name (cold-launch*), a target, or the whole "
                             "command (*cold-launch*); work team edit"))
    ready = [(i, c) for i, c in cards.values() if i.state == "ready" and c.type == "agent" and c.claimable]
    if len(ready) >= 2:
        counts = {}
        for _, c in ready:
            for p in dict.fromkeys(c.scope.paths):
                counts[p] = counts.get(p, 0) + 1
        for glob, n in sorted(counts.items(), key=lambda x: -x[1]):
            if n >= 2 and ("*" in glob) and all(scopes_overlap(c.scope.paths, [glob]) for _, c in ready):
                out.append(Check("scope overlap", WARN, f"all {len(ready)} ready cards overlap on {glob!r}, so only one "
                                 "of them can run at a time", "give each card the exact test files or a per-feature "
                                 "folder instead of the shared glob"))
                break
    out += wide_glob_checks(cards)
    return out


WIDE_GLOB_CARDS = 3


def wide_globs(cards: dict) -> list[tuple[str, str, list[str]]]:
    """(card key, glob, [other open cards it overlaps]) for globs that overlap WIDE_GLOB_CARDS or more other open,
    unfinished agent cards: each of those waits whenever this one runs (2026-11-08: one `docs/handoff/env-kit/**`
    serialised the board for two hours)."""
    from .util import scopes_overlap
    live = {k: (i, c) for k, (i, c) in cards.items() if c.type == "agent" and i.state in ("ready", "claimed", "proposed")}
    out = []
    for k, (_i, c) in live.items():
        for glob in dict.fromkeys(c.scope.paths):
            if "*" not in glob:
                continue
            hit = [o for o, (_, oc) in live.items() if o != k and scopes_overlap([glob], list(oc.scope.paths))]
            if len(hit) >= WIDE_GLOB_CARDS:
                out.append((k, glob, sorted(hit)))
    return out


def wide_glob_checks(cards: dict) -> list[Check]:
    return [Check("wide scope", WARN, f"{k} claims {glob!r}, which overlaps {len(hit)} other open card(s) "
                  f"({', '.join(h.rsplit('#', 1)[1] and '#' + h.rsplit('#', 1)[1] for h in hit[:6])}"
                  f"{', ...' if len(hit) > 6 else ''}): they cannot run while it does",
                  "narrow it to the files the card really writes, or give it its own folder")
            for k, glob, hit in wide_globs(cards)[:5]]


def billing_checks(cfg) -> list[Check]:
    """How each vendor's dollars are counted (money.py), and caps that would count the wrong thing: a `monthly_usd`
    cap on a subscription vendor stops it on list-price estimates of plan usage, not on money."""
    from . import money
    out = []
    unsure = {v for v in getattr(cfg, "vendors", None) or []                    # generic CLIs that print stream-json events
              if ((cfg.adapters or {}).get(v) or {}).get("kind", v) == "generic"
              and str(((cfg.adapters or {}).get(v) or {}).get("output") or "text") == "stream-json"}
    if unsure:
        from .control import ControlRepo
        control = ControlRepo(cfg)
        seen = {v for v in unsure if control.spend_usd_reported(v)}
    else:
        seen = set()
    for v in getattr(cfg, "vendors", None) or []:
        b = money.billing(cfg, v)
        what = ("billed (API key or Managed Agents)" if b == money.API else
                "subscription: its dollars are list-price estimates, not billed")
        if v in unsure:
            # 2026-11-28: a generic stream-json CLI reports a cost only when its events carry one; the evidence is the
            # same the worker uses to let a dollar cap hold it (ControlRepo.spend_usd_reported)
            what += ("; reports a cost when its events carry one: seen" if v in seen else
                     "; reports a cost when its events carry one: none seen yet (tokens only so far)")
        elif not money.reports_cost(cfg, v):
            what += "; reports no cost (tokens only)"
        out.append(Check(f"billing {v}", OK, what))
    for v, cap in (cfg.monthly_usd or {}).items():
        if cap and v in unsure and v not in seen:
            out.append(Check(f"billing {v}", WARN, f"monthly_usd caps {v} at ${cap}, but no run of {v} has reported a dollar "
                             f"figure yet, so {v} is not used: Workcard cannot tell whether the cap would hold",
                             f"remove [monthly_usd] {v} (work team edit) until one card has run on {v}, then set it again; "
                             f"or cap [daily_tokens] {v} instead"))
        elif cap and money.billing(cfg, v) == money.SUBSCRIPTION:
            out.append(Check(f"billing {v}", WARN, f"monthly_usd caps {v} at ${cap}, but {v} runs on a subscription: the "
                             "cap counts list-price estimates of plan usage, not money",
                             "use daily_tokens to throttle plan usage, or set [billing] "
                             f"{v} = \"api\" if it really runs on an API key"))
    return out


FLAKE_WARN_COUNT = 2


def flake_checks(cfg, ledgers: dict | None = None) -> list[Check]:
    """Tests that passed only after a rerun at least FLAKE_WARN_COUNT times (the control repo's flakes/<repo>.json):
    each costs every run that hits it a rerun, and hides a real failure in the same test. Read from the local clone;
    no network."""
    from .control import read_flakes, top_flakes
    if ledgers is None:
        try:
            ledgers = read_flakes(cfg.control_dir)
        except Exception:
            return []
    rows = top_flakes(ledgers, limit=5, min_count=FLAKE_WARN_COUNT)
    if not rows:
        return []
    detail = "; ".join(f"{r['test']} ({r['count']}x, last {str(r['last_seen'])[:10]})" for r in rows)
    return [Check("flaky tests", WARN, f"{len(rows)} test(s) keep passing only after a rerun: {detail}",
                  "file a fix card for the test (work task), or set [defaults] rerun_failed = 0 to block on the first failure")]


def tests_checks(cfg) -> list[Check]:
    """The team's `[tests]` table (affected-test selection, affected.py): each bad entry by name. While any is bad,
    no card is narrowed; every check runs as written."""
    from .affected import problems, settings
    raw = getattr(cfg, "tests", None)
    bad = problems(raw if raw is not None else {})
    if bad:
        return [Check("tests selection", WARN, f"{len(bad)} problem(s), so every check runs in full: " + "; ".join(bad),
                      "fix [tests] in team.toml (work team edit); see README: Affected tests")]
    if settings(cfg).get("select"):
        return [Check("tests selection", OK, f"{len(settings(cfg)['select'])} selection(s), "
                      f"default {'narrow' if settings(cfg).get('narrow') else 'full'}")]
    return []


def disk_checks(cfg, free_gb: float | None = None) -> list[Check]:
    """Free space for worktrees (a Unity worktree with its Library and a Player build is several GB). Below
    `min_free_disk_gb` the worker claims nothing new; a warning starts at twice that."""
    from .resources import free_disk_gb
    free = free_disk_gb(cfg.home) if free_gb is None else free_gb
    floor = float(getattr(cfg, "min_free_disk_gb", 0) or 0)
    kept = sum(1 for d in (cfg.home / "worktrees").glob("*/*-g*")) if (cfg.home / "worktrees").exists() else 0
    detail = f"{free}GB free on the drive of {cfg.home}" + (f", {kept} worktree(s) kept" if kept else "")
    if free is None:
        return [Check("disk space", WARN, f"cannot read the free space of {cfg.home}", "")]
    if floor and free < floor:
        return [Check("disk space", WARN, detail + f": under min_free_disk_gb ({floor:g}GB), so this worker claims nothing",
                      "run `work gc` (`work gc --dry-run` first to see what goes), or free space; the worker removes "
                      "the worktrees of finished cards and old failed ones first (keep_failed_worktrees, max_failed_worktrees)")]
    if floor and free < 2 * floor:
        return [Check("disk space", WARN, detail + f": close to min_free_disk_gb ({floor:g}GB)",
                      "free space before the worker stops claiming")]
    return [Check("disk space", OK, detail)]


SYMBOL = {OK: "[ok]  ", WARN: "[warn]", FAIL: "[FAIL]"}   # ASCII: Windows consoles may be cp1252


STYLE = {OK: "ok", WARN: "warn", FAIL: "err"}
TEXT_COLUMN = 31                         # where the detail starts: ` [warn] ` + a 22-wide name + a space
BRIEF_EXAMPLES = 2                       # `work doctor --brief` shows this many of a group of similar warnings


def render(results: list[Check], width: int | None | str = "auto") -> str:
    """Every check on its line. On a terminal the detail and the fix wrap at its width and continue under
    themselves (a 300-character warning used to run to the window's edge and restart at column 0); piped output
    keeps one line per check, as before. `width`: a number to wrap at, None for no wrapping."""
    from . import ui
    w = ui.wrap_width() if width == "auto" else width
    hang = " " * TEXT_COLUMN
    lines = []
    for c in results:
        lines += ui.wrap(c.detail, w, first=f" {ui.paint(SYMBOL[c.status], STYLE[c.status])} {c.name:<22} ", hang=hang)
        if c.status != OK and c.fix:
            lines += ui.wrap(c.fix, w, first=f"   {'':<22} fix: ", hang=hang)
    fails = sum(c.status == FAIL for c in results)
    warns = sum(c.status == WARN for c in results)
    lines.append(f"\n{ui.paint(f'{fails} problem(s), {warns} warning(s)', 'err' if fails else 'warn')}" if fails or warns
                 else f"\n{ui.paint('All good.', 'ok')}")
    return "\n".join(lines)


def render_short(results: list[Check], width: int | None | str = "auto") -> str:
    """`work doctor` (2026-11-27): the problems and warnings in full, as render() shows them, and the passing checks as one
    line (`41 checks passed`): 58 lines of mostly `[ok]` hid the three that mattered. `work doctor -v` is render()."""
    from . import ui
    bad = [c for c in results if c.status != OK]
    passed = len(results) - len(bad)
    body = render(bad, width) if bad else ""
    if bad:                                        # render() ends with the counts line; keep it last
        body = body.rsplit("\n\n", 1)[0]
    line = ui.paint(f"{passed} check{'' if passed == 1 else 's'} passed", "ok") + ("  (work doctor -v lists them)" if passed else "")
    fails = sum(c.status == FAIL for c in results)
    warns = sum(c.status == WARN for c in results)
    tail = (ui.paint(f"{fails} problem(s), {warns} warning(s)", "err" if fails else "warn") if fails or warns
            else ui.paint("All good.", "ok"))
    return "\n".join(([body, ""] if body else []) + [line, tail])


def counts(results: list[Check]) -> str:
    """`28 ok, 3 warnings, 0 problems`, each part in its colour on a terminal."""
    from . import ui
    n = {s: sum(c.status == s for c in results) for s in (OK, WARN, FAIL)}
    plural = lambda k, word: f"{k} {word}{'' if k == 1 else 's'}"
    return ", ".join([ui.paint(f"{n[OK]} ok", "ok"),
                      ui.paint(plural(n[WARN], "warning"), "warn" if n[WARN] else "dim"),
                      ui.paint(plural(n[FAIL], "problem"), "err" if n[FAIL] else "dim")])


def groups(results: list[Check]) -> list[tuple[str, str, list[Check]]]:
    """The checks that are not ok as (status, name, [checks]): problems first, then warnings, checks of one name
    together (nine `wide scope` warnings are one entry), otherwise in the order the doctor found them."""
    out: dict[tuple[str, str], list[Check]] = {}
    for status in (FAIL, WARN):
        for c in results:
            if c.status == status:
                out.setdefault((status, c.name), []).append(c)
    return [(status, name, found) for (status, name), found in out.items()]


def render_brief(results: list[Check], width: int | None | str = "auto") -> str:
    """`work doctor --brief`, shown after `work update`: the counts on one line, then only the problems and warnings.
    Each has its name on a line of its own, the text wrapped under it and its `fix:` on its own line; checks of
    one name are one entry with a count, the first BRIEF_EXAMPLES of them and `and N more`. Ends by naming
    `work doctor`, which lists everything."""
    from . import ui
    w = ui.wrap_width() if width == "auto" else width
    lines = [f"  {counts(results)}"]
    text, sub = " " * 9, " " * 11
    for status, name, found in groups(results):
        many = len(found) > 1
        lines.append("")
        lines.append(f"  {ui.paint(SYMBOL[status], STYLE[status])} {ui.paint(name, 'bold')}" + (f" ({len(found)})" if many else ""))
        one_fix = len({c.fix for c in found}) == 1
        for c in found[:BRIEF_EXAMPLES]:
            lines += ui.wrap(c.detail, w, first=text + "- ", hang=sub) if many else ui.wrap(c.detail, w, first=text, hang=text)
            if c.fix and not one_fix:
                lines += ui.wrap(c.fix, w, first=sub + ui.paint("fix:", "accent") + " ", hang=sub + " " * 5)
        if len(found) > BRIEF_EXAMPLES:
            lines.append(f"{text}and {len(found) - BRIEF_EXAMPLES} more: work doctor")
        if found[0].fix and one_fix:
            lines += ui.wrap(found[0].fix, w, first=text + ui.paint("fix:", "accent") + " ", hang=text + " " * 5)
    if len(lines) > 1:
        lines += ["", f"  Full list: {ui.paint('work doctor', 'accent')}"]
    return "\n".join(lines)

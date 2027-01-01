"""`work setup`: get a machine from nothing to a running worker in one command.

First machine:   work setup --control <you>/foreman-control --repo <org>/<game>    (with --yes: add --create-control)
Every other one: work setup --control <you>/foreman-control      (repos come from team.toml)

It detects what is installed (agent CLIs, Blender, Unity editors, GPU), writes this machine's
worker.toml, creates the private control repo and team.toml if they do not exist, adds the fm:*
labels, installs the skill/commands/MCP server into Claude Code and Codex, optionally starts the
worker in the background, and finishes with `work doctor`.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
from pathlib import Path

from . import config, detect, reposetup, ui
from .util import run

SHORTHAND = re.compile(r"^[\w.-]+/[\w.-]+$")

TEAM_TEMPLATE = """\
# Workcard team settings, shared by every machine. Edit with `work team edit`.
# Machine-specific settings (caps, slots, tool paths) live in each machine's worker.toml.

prefer = {prefer}             # vendor order for cards with requires.agent = any/claude
fallback_to_subscription = true
{reviewers}

# Cards that ask for one agent may also run on another (see README "Routing a card to another vendor"):
# [routing.substitute]
# claude = ["codex"]

[daily_tokens]                # summed across all machines
# claude = 5000000

[monthly_usd]                 # month-to-date dollars, summed across all machines
# claude-api = 190

[adapters.claude]
args = ["--permission-mode", "acceptEdits"]   # each run also allows exactly its own acceptance commands

[adapters.codex]
args = ["--sandbox", "workspace-write"]

# Bill Claude runs to API credits instead of the subscription (key read from a machine env var):
# [adapters.claude-api]
# kind = "claude"
# command = "claude"
# env_from = {{ ANTHROPIC_API_KEY = "WORKCARD_CLAUDE_API_KEY" }}
# args = ["--permission-mode", "acceptEdits", "--model", "sonnet"]

{defaults}[artifacts]
store = "none"                # none | lan (path = "//nas/workcard") | gh-release (repo = "org/workcard-control")
# max_mb = 200                # a file a card's checks produced that is larger is not published
# keep_days = 30              # stored files of finished cards are removed this long after the run
{repos}"""

WORKER_TEMPLATE = """\
# This machine only. Shared settings live in team.toml in the control repo (`work team edit`).
host = {host}
vendors = {vendors}           # agent CLIs installed here
caps = {caps}                 # auto-detected; add your own (e.g. "fast-ssd")

[slots]                       # how much runs here at once
agent = 2
job = 2
cpu_heavy = 1
gpu = 1
unity = 1                     # Unity editor runs at once: Unity job cards and Unity-heavy checks share it

[tools]
{tools}
[control]
url = {control}

[queue]
backend = {queue}
path = {queue_path}
"""


KINDS = ("unity", "other")
# the package managers a commented `[defaults] targets` line is written for, by the file that gives each away
PACKAGE_MANAGERS = (("pnpm-lock.yaml", "pnpm {target}"), ("pnpm-workspace.yaml", "pnpm {target}"),
                    ("yarn.lock", "yarn {target}"), ("package-lock.json", "npm run {target}"),
                    ("package.json", "npm run {target}"), ("Makefile", "make {target}"))


def detect_repo(cwd=None, repos: list[str] | None = None) -> dict | None:
    """What kind of repo `work setup` was started in: {root, kind, targets} (kind "unity" when a Unity project is in
    it, at most two folders down, else "other"; targets: the command a check target runs through, or None). None
    when the folder is not a git checkout, or is the checkout of a repo other than the ones named with --repo: a
    guess from an unrelated folder would write the wrong defaults for the whole team."""
    p = run(["git", "rev-parse", "--show-toplevel"], cwd=cwd or Path.cwd(), check=False, timeout=30)
    if p.returncode != 0 or not p.stdout.strip():
        return None
    root = Path(p.stdout.strip())
    if repos:
        origin = run(["git", "remote", "get-url", "origin"], cwd=root, check=False, timeout=30).stdout.strip().lower()
        origin = origin.removesuffix(".git").rstrip("/")
        if not any(origin.endswith("/" + r.lower()) or origin.endswith(":" + r.lower()) for r in repos):
            return None
    mark = Path("ProjectSettings") / "ProjectVersion.txt"
    unity = (root / mark).exists() or any(root.glob(f"*/{mark.as_posix()}")) or any(root.glob(f"*/*/{mark.as_posix()}"))
    targets = next((cmd for name, cmd in PACKAGE_MANAGERS if (root / name).exists()), None)
    return {"root": root, "kind": "unity" if unity else "other", "targets": targets,
            "install": reposetup.install_command(root)}


def defaults_block(kind: str | None, targets: str | None = None) -> str:
    """The `[defaults]` table a new team.toml starts with (issue 7). The built-in `forbid` list protects a Unity
    project's scenes, prefabs and art, and a team that never saw it had a PNG icon or a screenshot fixture refused
    on its first web card. So the list is written out where a Unity project was found, and `forbid = []` with the
    list as a commented example where one was not. `kind` None (nothing is known): no table, the built-in list
    applies, as before."""
    if kind not in KINDS:
        return ""
    listed = json.dumps(config.BINARY_FORBID)
    lines = ["[defaults]"]
    if kind == "unity":
        lines += ["# Globs no agent run may change unless the card lists the path in `allow_binary`: Unity scenes, prefabs",
                  "# and art, which an agent cannot edit safely as text. `forbid = []` protects nothing.",
                  f"forbid = {listed}"]
    else:
        lines += ["# Globs no agent run may change unless the card lists the path in `allow_binary`. Empty: no file is",
                  "# protected. A Unity project protects its scenes, prefabs and art:",
                  f"# forbid = {listed}",
                  "forbid = []"]
    example = targets or "make {target}"
    lines += ["# A check may name a target (`target: check`) in place of a command, and run on Windows and Linux alike:",
              f'# targets = {{ windows = "{example}", posix = "{example}" }}']
    return "\n".join(lines) + "\n\n"


def team_kind(kind: str | None, repos: list[str], yes: bool, ask, say, cwd=None) -> tuple[str | None, str | None]:
    """(kind, targets) for a new team.toml: the `--kind` given; else what the checkout `work setup` runs in shows;
    else the person's answer; else, with --yes and nothing to go by, None: no `[defaults]` table is written and the
    built-in list applies, as it always did."""
    found = detect_repo(cwd, repos)
    targets = found["targets"] if found else None
    if kind is None and found:
        kind = found["kind"]
        say(f"  {found['root']}: " + ("a Unity project" if kind == "unity" else "no Unity project in it"))
    elif kind is None and not yes:
        kind = "unity" if ask("Does this team work on a Unity project? [y/N] ").strip().lower() in ("y", "yes") else "other"
    return kind, targets


def toml_str(s) -> str:
    return json.dumps(str(s).replace("\\", "/"))


def repos_block(repos: list[str], installs: dict[str, str] | None = None) -> str:
    """`installs`: {repo: the command that installs its dependencies}, written as its `setup` (reposetup.py)."""
    have = installs or {}
    return "".join(f'\n[[repos]]\nname = "{r}"\nbase = "main"\n'
                   + (f"setup = [{json.dumps(have[r])}]   # run in every fresh checkout before anything else\n"
                      if r in have else "") for r in repos)


def found_installs(repos: list[str], cwd=None) -> dict[str, str]:
    """{repo: install command} for the repo whose checkout `work setup` runs in, when a lock file gives one away."""
    for r in repos:
        found = detect_repo(cwd, [r])
        if found and found["install"]:
            return {r: found["install"]}
    return {}


def say_installs(installs: dict[str, str], repos: list[str], say) -> None:
    for r, cmd in installs.items():
        if r in repos:
            say(f"  {r}: each run starts with `{cmd}` (its lock file was found; change `setup` with work team edit)")


def resolve_control(spec: str) -> str:
    if SHORTHAND.match(spec) and not Path(spec).exists():
        return f"https://github.com/{spec}.git"
    return spec


def gh_login() -> str | None:
    if not shutil.which("gh"):
        return None
    p = run(["gh", "api", "user", "--jq", ".login"], check=False, timeout=30)
    return p.stdout.strip() or None


def ensure_github_repo(spec: str, confirm, say, yes: bool = False, create: bool = False) -> bool:
    if run(["gh", "repo", "view", spec, "--json", "name"], check=False, timeout=60).returncode == 0:
        return True
    if create:                                   # --create-control: asked for on purpose, so no question
        pass
    elif yes:
        # 2026-11-28: --yes answered the question below with yes, so a mistyped --control on a machine joining a team
        # made a new private repository (and a new, empty team) without anyone being asked
        say(f"  control repo {spec} does not exist, or this GitHub login cannot see it. --yes never creates a control repo.\n"
            f"  Check the name after --control. To create {spec} as a private repo on purpose, run the same command\n"
            f"  again with --create-control added.")
        return False
    elif not confirm(f"Control repo {spec} does not exist. Create it as a PRIVATE repo?"):
        say("  skipped: create it yourself, then re-run work setup")
        return False
    p = run(["gh", "repo", "create", spec, "--private", "--description", "Workcard machine state (do not edit by hand)"],
            check=False, timeout=120)
    say(f"  created private repo {spec}" if p.returncode == 0 else f"  could not create it: {p.stderr.strip()}")
    return p.returncode == 0


def detect_machine(say) -> dict:
    vendors = detect.find_vendors()
    tools = {**detect.find_blender(), **detect.find_unity()}
    caps = sorted(k for k in tools if "-" in k) + (["gpu"] if detect.has_nvidia_gpu() else [])
    say(f"  agent CLIs : {', '.join(vendors) or 'none found (install claude and/or codex)'}")
    say(f"  blender    : {', '.join(k for k in tools if k.startswith('blender-')) or 'not found'}")
    say(f"  unity      : {', '.join(k for k in tools if k.startswith('unity-')) or 'not found'}")
    say(f"  gpu        : {'NVIDIA' if 'gpu' in caps else 'none detected'}")
    return {"vendors": vendors, "tools": tools, "caps": caps}


def write_worker_toml(path: Path, host: str, machine: dict, control_url: str, queue: str, queue_path: str) -> None:
    tools = "".join(f"{json.dumps(k)} = {toml_str(v)}\n" for k, v in sorted(machine["tools"].items()))
    text = WORKER_TEMPLATE.format(host=json.dumps(host), vendors=json.dumps(machine["vendors"]),
                                  caps=json.dumps(machine["caps"]), tools=tools, control=toml_str(control_url),
                                  queue=json.dumps(queue), queue_path=toml_str(queue_path or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copyfile(path, path.with_suffix(".toml.bak"))
    path.write_text(text, encoding="utf-8")


def reviewer_login(cfg) -> str | None:
    """Who a new team.toml lists as its reviewer: the person running setup, under the name `work accept` will know them
    by (accept.identity). The GitHub login with the GitHub queue; with the file queue FOREMAN_USER, else the OS user."""
    from . import accept, people
    if cfg.queue_backend == "github":
        login = gh_login()
        return login if login and people.LOGIN.match(login) else None     # a logged-out gh prints an error, not a login
    try:
        return accept.identity(cfg) or None
    except Exception:                          # no user name on this system: the team file says what to add
        return None


def update_worker_toml(path: Path, host: str | None, machine: dict, control_url: str, queue: str, queue_path: str,
                       effective, say) -> None:
    """An existing worker.toml is kept (2026-11-28: setup wrote it again from the template, which dropped hand-added
    `[adapters.*]` tables, extra vendors, `[slots]` values and `[tools]` lines). Only what setup must set is changed:
    `[control] url`, `[queue]`, `host` when --host names one, and what was detected here and the file lacks. Nothing
    is removed or reordered and comments stay (presets.set_key, the editor behind `work team set`). What cannot be
    placed safely is not written: the line to add by hand is printed. `effective`: the settings loaded from the file."""
    import tomllib
    from . import presets
    text = before = path.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    q, tools = data.get("queue") or {}, data.get("tools") or {}
    same = lambda a, b: str(a).replace("\\", "/") == str(b).replace("\\", "/")
    edits = []                                   # (table, key, new value as TOML, what is said)
    if host and data.get("host") != host:
        edits.append(("", "host", json.dumps(host), f"host: {data.get('host', '(not set)')} -> {host}"))
    for key, found in (("vendors", machine["vendors"]), ("caps", machine["caps"])):
        have = list(data[key]) if isinstance(data.get(key), list) else list(getattr(effective, key))
        new = [x for x in found if x not in have]
        if new:
            edits.append(("", key, json.dumps(have + new), f"{key}: added {', '.join(new)} (found on this machine)"))
    for name, exe in sorted(machine["tools"].items()):
        if name not in tools:
            edits.append(("tools", name, toml_str(exe), f"[tools]: added {name} = {toml_str(exe)}"))
    if not same((data.get("control") or {}).get("url", ""), control_url):
        edits.append(("control", "url", toml_str(control_url), f"[control] url: {toml_str(control_url)}"))
    if q.get("backend", "github") != queue:
        edits.append(("queue", "backend", json.dumps(queue), f"[queue] backend: {json.dumps(queue)}"))
    if not same(q.get("path", ""), queue_path or ""):
        edits.append(("queue", "path", toml_str(queue_path or ""), f"[queue] path: {toml_str(queue_path or '')}"))
    done = []
    for table, key, value, what in edits:
        try:
            text = presets.set_key(text, table, key, value, file="worker.toml", by_hand="a text editor")
            done.append(what)
        except ValueError as e:
            line = f"{key if presets._BARE.match(key) else json.dumps(key)} = {value}"
            say(f"  not changed in {path}: {e}\n"
                f"    the line it needs, {f'under [{table}]' if table else 'above the first line that starts with ['}:  {line}")
    if text == before:
        say(f"  kept {path} as it is")
        return
    shutil.copyfile(path, path.with_suffix(".toml.bak"))
    path.write_text(text, encoding="utf-8")
    say(f"  updated {path} (the file as it was: {path.with_suffix('.toml.bak').name}); everything else in it is kept")
    for what in done:
        say(f"    {what}")


def ensure_team_file(control, vendors: list[str], repos: list[str], say, login: str | None = None,
                     kind: str | None = None, targets: str | None = None, installs: dict[str, str] | None = None) -> None:
    """Create team.toml when the control repo has none; an existing one only gets repos it lacks. `kind` ("unity",
    "other" or None) and `targets` choose the `[defaults]` table a new file starts with (defaults_block)."""
    import tomllib
    path = control.root / config.TEAM_FILE
    if not path.exists():
        # 2026-11-28: a new file listed no reviewer, so the first `work accept` refused with "no reviewers configured"
        reviewers = (f"reviewers = {json.dumps([login])}        # who may accept a verified commit (work accept); GitHub logins"
                     if login else
                     '# reviewers = ["<your GitHub login>"]   # nobody may accept yet: put your login here and remove the leading "# "')
        text = TEAM_TEMPLATE.format(prefer=json.dumps(vendors or ["claude"]), reviewers=reviewers,
                                    repos=repos_block(repos, installs),
                                    defaults=defaults_block(kind, targets))
        control.transact(lambda root: (root / config.TEAM_FILE).write_text(text, encoding="utf-8"),
                         "create team.toml")
        say(f"  created team settings ({config.TEAM_FILE} in the control repo)")
        say_installs(installs or {}, repos, say)
        if kind == "unity":
            say("  [defaults] forbid protects Unity scenes, prefabs and art from agent edits (change it with work team edit)")
        elif kind == "other":
            say("  [defaults] forbid is empty: no file type is protected from agent edits (a Unity project would protect "
                "its scenes and art; see the commented line, work team edit)")
        say(f"  {login} is its reviewer: the one who may accept work with work accept (change `reviewers` with work team edit)"
            if login else
            "  no login found for its `reviewers`, so nobody can work accept yet: run `work team edit` and add\n"
            '    reviewers = ["<your GitHub login>"]   above the first line that starts with [')
        return
    known = {r["name"] for r in tomllib.loads(path.read_text(encoding="utf-8")).get("repos", [])}
    new = [r for r in repos if r not in known]
    if new:
        from . import people
        cfg = config.load()                       # adding a repo changes the team settings: the director's, once named
        refused = people.refusal(cfg, people.SETTINGS, None, people.whoami(cfg)) if people.configured(cfg) else None
        if refused:
            say(f"  not added to team settings: {', '.join(new)} ({refused.removeprefix('refused: ')})")
            return

        def add(root):
            p = root / config.TEAM_FILE
            p.write_text(p.read_text(encoding="utf-8").rstrip("\n") + "\n" + repos_block(new, installs), encoding="utf-8")
        control.transact(add, f"add repos {', '.join(new)}")
        say(f"  added {', '.join(new)} to team settings")
        say_installs(installs or {}, new, say)
    else:
        say("  team settings found; using them")


def setup(control: str | None = None, repos: list[str] | None = None, host: str | None = None,
          yes: bool = False, integrate: bool = True, service: bool | None = None,
          queue: str | None = None, queue_path: str | None = None, ask=input, say=print,
          create_control: bool = False, kind: str | None = None) -> int:
    from .control import ControlRepo
    from .queue import make_queue
    repos = repos or []

    def confirm(question: str) -> bool:
        if yes:
            return True
        return ask(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes")

    h = config.home()
    if say is print:
        ui.banner("setup")
    say(f"Workcard setup  (home: {h})")
    sync = detect.synced_folder(h)
    if sync:
        say(f"  {h} is inside {sync}. Sync tools corrupt git worktrees.\n"
            f"  Set WORKCARD_HOME to a local folder (e.g. C:/dev/.workcard) and run work setup again.")
        return 1

    worker_toml = h / "worker.toml"
    if worker_toml.exists():
        import tomllib
        try:
            tomllib.loads(worker_toml.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            say(f"  {worker_toml} is not valid TOML ({e}).\n"
                f"  work setup does not overwrite it: correct that line and run work setup again, or move the file away\n"
                f"  to have a new one written from what is detected here.")
            return 1
    existing = config.load()
    # 2026-11-28: the parser's default was "github", so a plain `work setup` on a file-queue machine switched it. Now: the
    # value given, else the backend worker.toml already has (a new machine: github)
    queue = queue or (existing.queue_backend if worker_toml.exists() else "github")
    if not control:
        login = gh_login() if queue == "github" and not existing.control_url else None
        default = existing.control_url or (f"{login}/workcard-control" if login else "")
        control = default if yes else (ask(f"Control repo (owner/name, URL or path) [{default}]: ").strip() or default)
    if not control:
        say("  a control repo is required: work setup --control <owner>/workcard-control")
        return 1
    if queue == "github" and SHORTHAND.match(control) and not Path(control).exists():
        if not ensure_github_repo(control, confirm, say, yes=yes, create=create_control):
            return 1
    control_url = resolve_control(control)

    say("Detecting this machine")
    machine = detect_machine(say)
    if worker_toml.exists():
        update_worker_toml(worker_toml, host, machine, control_url, queue, queue_path or existing.queue_path, existing, say)
    else:
        write_worker_toml(worker_toml, host or existing.host or socket.gethostname(), machine, control_url,
                          queue, queue_path or existing.queue_path)
        say(f"  wrote {worker_toml}")

    cfg = config.load()
    ctl = ControlRepo(cfg)
    try:
        ctl.ensure()
    except RuntimeError as e:
        say(f"  control repo: {e}")
        return 1
    if not (ctl.root / ".git").exists():
        say(f"  control repo: {ctl.root} is not a git clone after cloning {control_url}; check the URL and `gh auth setup-git`")
        return 1
    ctl.refresh()
    targets = None
    if not (ctl.root / config.TEAM_FILE).exists():         # a new team: which files may agents never edit?
        kind, targets = team_kind(kind, repos, yes, ask, say)
    ensure_team_file(ctl, machine["vendors"], repos, say, login=reviewer_login(cfg), kind=kind, targets=targets,
                     installs=found_installs(repos))
    cfg = config.load()

    q = make_queue(cfg)
    for r in cfg.repos:
        try:
            q.ensure_labels(r.name)
            say(f"  labels ready on {r.name}")
        except Exception as e:
            say(f"  could not create labels on {r.name}: {e}")

    if integrate and machine["vendors"]:
        from . import integrations
        for v in machine["vendors"]:
            for line in integrations.install(v):
                say(f"  {line}")

    if service is None:
        service = confirm("Run the worker in the background at login?")
    if service:
        from . import service as svc
        for line in svc.install():
            say(f"  {line}")

    from .doctor import FAIL, checks, render
    say("\n" + ui.step("Health check"))
    results = checks(cfg)
    say(render(results))
    say("\nNext: in your checkout,  work do \"<a small thing you want done>\"\n"
        "      or open Claude Code or Codex and type  /work-breakdown <what you want built>\n"
        "      or try the whole flow locally first:  work demo")
    return 1 if any(c.status == FAIL for c in results) else 0

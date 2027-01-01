"""What a fresh checkout of a code repo needs before anything runs in it: its dependencies.

    [[repos]]
    name = "acme/web"
    setup = ["pnpm install --frozen-lockfile"]        # or { cmd = "...", timeout_s = 1800 }, { os = { windows = "...", posix = "..." } }

Every run gets a new git worktree, and a worktree holds only what git tracks: no node_modules, no .venv. Without this
each check had to install them itself. The steps run, in order, in the three places Workcard runs a repo's commands:
a run's worktree before the agent starts, a reviewer's checkout, and the merge queue's clone.

They may leave only files git ignores. A tracked file they rewrote (a lock file) is put back, so it never lands in a
card's commit. A new file git does not ignore fails the setup and is named: it would be committed with every card.

A setup that fails is the machine's or the registry's fault, not the card's: the agent is not started, the attempt does
not count toward `max_attempts`, and the card is retried by itself like any tooling block.
"""
from __future__ import annotations

from pathlib import Path

from . import verify
from .taskspec import Acceptance

KEY = "setup"
FIELDS = ("cmd", "target", "os", "timeout_s")
HOLD_S = 600                          # the merge queue leaves a repo alone this long after its setup failed on the base
# the install command `work setup` writes for a repo with this lock file at its root
INSTALLS = (("pnpm-lock.yaml", "pnpm install --frozen-lockfile"), ("package-lock.json", "npm ci"),
            ("yarn.lock", "yarn install"), ("uv.lock", "uv sync --frozen"))


def _step(raw) -> Acceptance:
    if isinstance(raw, str) and raw.strip():
        return Acceptance(cmd=raw)
    if not isinstance(raw, dict):
        raise ValueError("a step is a command, or a table with cmd, target or os")
    unknown = sorted(set(raw) - set(FIELDS))
    if unknown:
        raise ValueError(f"unknown key(s) {', '.join(unknown)} (a step takes {', '.join(FIELDS)})")
    return Acceptance.model_validate(raw)


def problems(data: dict) -> list[str]:
    """What is wrong with the `setup` lists of a parsed team.toml's [[repos]] ([] when fine)."""
    out = []
    repos = (data or {}).get("repos")
    for r in repos if isinstance(repos, list) else []:
        if not isinstance(r, dict) or r.get(KEY) is None:
            continue
        where = f"[[repos]] {r.get('name') or 'entry'}: {KEY}"
        if not isinstance(r[KEY], list):
            out.append(f"{where} must be a list of commands, e.g. {KEY} = [\"npm ci\"]")
            continue
        for raw in r[KEY]:
            try:
                _step(raw)
            except ValueError as e:                       # pydantic's ValidationError is one
                out.append(f"{where}: {raw!r}: {str(e).splitlines()[-1] if not hasattr(e, 'errors') else e.errors()[0]['msg']}")
    return out


def steps(cfg, repo: str) -> list[Acceptance]:
    """The repo's setup steps as written. A step that is not valid is left out (`work doctor` and `work team edit`
    name it)."""
    out = []
    raw = getattr(cfg.repo(repo), KEY, None)
    for item in raw if isinstance(raw, list) else []:
        try:
            out.append(_step(item))
        except ValueError:
            continue
    return out


def install_command(root: Path) -> str | None:
    return next((cmd for name, cmd in INSTALLS if (Path(root) / name).exists()), None)


def _new_files(git, wt: Path) -> set[str]:
    return {p for p in git(wt, "ls-files", "-z", "--others", "--exclude-standard").stdout.split("\0") if p}


def _modified(git, wt: Path) -> set[str]:
    return {p for p in git(wt, "diff", "--name-only", "-z", "--no-renames").stdout.split("\0") if p}


def run(resolved: list[Acceptance], wt: Path, env: dict, git, redact, scope, log=lambda m: None) -> dict | None:
    """Run the steps in `wt`. None when all passed, else the stage that failed ({cmd, status, tail, ...})."""
    if not resolved:
        return None
    new, modified = _new_files(git, wt), _modified(git, wt)
    stages = verify.run_stages(resolved, wt, env, {}, redact, scope=scope)
    bad = next((st for st in stages if st["status"] not in verify.GOOD), None)
    rewritten = sorted(_modified(git, wt) - modified)
    for i in range(0, len(rewritten), 100):
        git(wt, "--literal-pathspecs", "checkout", "-q", "--", *rewritten[i:i + 100])
    if rewritten:
        log(f"the setup rewrote {len(rewritten)} tracked file(s), put back: {', '.join(rewritten[:5])}")
    if bad:
        return bad
    left = sorted(_new_files(git, wt) - new)
    if left:
        tops = sorted({p.split("/", 1)[0] + ("/" if "/" in p else "") for p in left})
        return {**stages[-1], "status": "failed",
                "tail": (f"[workcard] the setup left {len(left)} file(s) that git does not ignore: {', '.join(tops[:8])}. They "
                         "would be committed with every card: add them to the repository's .gitignore.")}
    return None


def reason(stage: dict, host: str) -> str:
    """The blocked reason of a run whose setup failed."""
    last = next((l.strip() for l in reversed((stage.get("tail") or "").splitlines()) if l.strip()), "")
    return (f"blocked: tooling: the repository's setup step `{stage['cmd']}` failed on {host}"
            + (f": {last[:300]}" if last else "")
            + ". The agent was not started. Fix the machine or `setup` under [[repos]] (work team edit), then work retry; "
              "this attempt does not count toward max_attempts")


def brief(resolved: list[Acceptance]) -> str:
    """What the agent is told ("" without steps)."""
    if not resolved:
        return ""
    return ("## Dependencies\nThis worktree was set up with " + ", ".join(f"`{a.cmd}`" for a in resolved)
            + ". Run it again only if you change what it installs.")

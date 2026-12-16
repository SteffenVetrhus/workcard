"""Install Workcard into agent apps from one source of truth (templates/skill, templates/commands):

  claude         ~/.claude/skills/foreman, ~/.claude/commands/work-*.md, user-scope MCP server
  codex          ~/.codex/skills/foreman, ~/.codex/prompts/work-*.md, [mcp_servers.foreman] in config.toml
  claude-plugin  a Claude Code plugin + local marketplace folder, for sharing with a team

The terminal CLIs and the desktop apps of both vendors read these same user-level locations.
CLAUDE_CONFIG_DIR and CODEX_HOME are honoured.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

from . import __version__, names
from .util import run

TEMPLATES = Path(__file__).parent / "templates"
SKILL = TEMPLATES / "skill" / "SKILL.md"
COMMANDS = sorted((TEMPLATES / "commands").glob("work-*.md"))


def _python() -> str:
    return sys.executable.replace("\\", "/")


def _env() -> dict:
    home = names.getenv("HOME")
    return {"WORKCARD_HOME": home.replace("\\", "/")} if home else {}


def _copy_assets(skill_dir: Path, commands_dir: Path, force: bool) -> list[str]:
    out = []
    for src, dest in [(SKILL, skill_dir / "SKILL.md"), *[(c, commands_dir / c.name) for c in COMMANDS]]:
        if dest.exists() and not force and dest.read_text(encoding="utf-8") != src.read_text(encoding="utf-8"):
            out.append(f"skip {dest} (exists and differs; --force to overwrite)")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        out.append(f"wrote {dest}")
    out += _remove_old_commands(commands_dir)
    return out


def _remove_old_commands(commands_dir: Path) -> list[str]:
    """The slash commands were /fm-approve, /fm-breakdown, ... before they became /work-*. Ours are removed once the
    new ones are written, so an app does not list both; a file named so that is not ours (it does not call the
    `foreman_*` tools or the `foreman` skill) is left alone."""
    out = []
    for c in COMMANDS:
        old = commands_dir / ("fm-" + c.name[len("work-"):])
        try:
            text = old.read_text(encoding="utf-8")
        except OSError:
            continue
        if "foreman_" in text or "the foreman skill" in text:
            old.unlink()
            out.append(f"removed {old} (now /{c.stem})")
    return out


def install_claude(force: bool = False) -> list[str]:
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    out = _copy_assets(home / "skills" / "foreman", home / "commands", force)
    server = {"type": "stdio", "command": _python(), "args": ["-m", "workcard", "mcp"], "env": _env()}
    if shutil.which("claude") and not names.getenv("NO_VENDOR_CLI"):
        if force:
            run(["claude", "mcp", "remove", "--scope", "user", "foreman"], check=False)
        p = run(["claude", "mcp", "add-json", "--scope", "user", "foreman", json.dumps(server)], check=False)
        out.append("registered MCP server 'foreman' (user scope)" if p.returncode == 0
                   else f"MCP registration skipped: {(p.stderr or p.stdout).strip()[:200]}")
    else:
        out.append("claude CLI not found; register the MCP server manually with:\n"
                   f"  claude mcp add-json --scope user foreman '{json.dumps(server)}'")
    return out


def _toml_str(s: str) -> str:
    return json.dumps(s)          # a JSON string is a valid TOML basic string


def install_codex(force: bool = False) -> list[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    out = _copy_assets(home / "skills" / "foreman", home / "prompts", force)
    cfg = home / "config.toml"
    text = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    has = re.search(r"^\[mcp_servers\.foreman(\.env)?\]", text, re.M)
    if has and not force:
        out.append(f"skip {cfg} [mcp_servers.foreman] (exists; --force to replace)")
        return out
    if has:
        kept, skipping = [], False
        for line in text.splitlines():
            if re.match(r"^\[", line):
                skipping = bool(re.match(r"^\[mcp_servers\.foreman(\.env)?\]", line))
            if not skipping:
                kept.append(line)
        text = "\n".join(kept)
    block = ["", "[mcp_servers.foreman]", f"command = {_toml_str(_python())}", 'args = ["-m", "workcard", "mcp"]']
    if _env():
        block += ["", "[mcp_servers.foreman.env]"] + [f"{k} = {_toml_str(v)}" for k, v in _env().items()]
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text.rstrip("\n") + "\n" + "\n".join(block) + "\n", encoding="utf-8")
    out.append(f"wrote [mcp_servers.foreman] to {cfg}")
    return out


def build_claude_plugin(out_dir: str | None) -> list[str]:
    """A shareable plugin. It runs `work mcp`, so `work` must be on PATH on each machine."""
    root = Path(out_dir or "foreman-claude-plugin").resolve()
    plugin = root / "foreman"
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (plugin / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
        "name": "foreman-local", "owner": {"name": "foreman"},
        "plugins": [{"name": "foreman", "source": "./foreman", "description": "Quantified, parallel agent work"}],
    }, indent=2), encoding="utf-8")
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": "foreman", "version": __version__,
        "description": "Break down any task into quantified task cards and run them in parallel across machines and vendors.",
    }, indent=2), encoding="utf-8")
    (plugin / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"foreman": {"command": "workcard", "args": ["mcp"]}}}, indent=2), encoding="utf-8")
    _copy_assets(plugin / "skills" / "foreman", plugin / "commands", force=True)
    return [f"built plugin marketplace at {root}",
            f"install with: claude plugin marketplace add {root.as_posix()} && claude plugin install foreman@foreman-local"]


BEGIN = "<!-- foreman:begin (managed by `work integrate repo`; edit outside these markers) -->"
END = "<!-- foreman:end -->"


def upsert_section(path: Path, body: str) -> str:
    """Add or update the marked Workcard section; never touch anything outside the markers."""
    section = f"{BEGIN}\n{body.strip()}\n{END}\n"
    if not path.exists():
        path.write_text(section, encoding="utf-8")
        return f"created {path.name} with a Workcard section"
    text = path.read_text(encoding="utf-8")
    start, end = text.find("<!-- foreman:begin"), text.find(END)
    if start != -1 and end != -1 and end > start:
        new = text[:start] + section.rstrip("\n") + text[end + len(END):]
        if new == text:
            return f"{path.name}: Workcard section already up to date"
        path.write_text(new, encoding="utf-8")
        return f"updated the Workcard section in {path.name} (the rest is unchanged)"
    path.write_text(text.rstrip("\n") + "\n\n" + section, encoding="utf-8")
    return f"appended a Workcard section to {path.name} (the rest is unchanged)"


def install_repo(repo_path: str | None) -> list[str]:
    """Put the agent protocol into a code repo's AGENTS.md and CLAUDE.md without overwriting them."""
    from .protocol import PROTOCOL
    root = Path(repo_path or ".").resolve()
    out = [upsert_section(root / "AGENTS.md", PROTOCOL)]
    claude = root / "CLAUDE.md"
    already_imports = "@AGENTS.md" in _outside_section(claude.read_text(encoding="utf-8")) if claude.exists() else False
    out.append(upsert_section(claude, "Follow the Workcard working protocol in AGENTS.md (its section between the foreman markers)."
                              + ("" if already_imports else "\n\n@AGENTS.md")))
    return out


def _outside_section(text: str) -> str:
    start, end = text.find("<!-- foreman:begin"), text.find(END)
    return text[:start] + text[end + len(END):] if start != -1 and end > start else text


def install(target: str, force: bool = False, out: str | None = None) -> list[str]:
    if target == "claude":
        return install_claude(force)
    if target == "codex":
        return install_codex(force)
    if target == "claude-plugin":
        return build_claude_plugin(out)
    if target == "all":
        return install_claude(force) + install_codex(force)
    if target == "repo":
        return install_repo(out)
    raise ValueError(target)


# -- after the rename: registrations that still start the old tool folder's Python ---------------------------------------
def _old_tool_python(command: str) -> bool:
    """A Python in the tool folder of the install made before the rename (uv's tools/foreman, pipx's venvs/foreman),
    not this install's own. The MCP server keeps its name, `foreman`; only what it starts moves."""
    norm = str(command or "").replace("\\", "/").lower()
    mine = sys.prefix.replace("\\", "/").lower().rstrip("/") + "/"
    return any(f"/{d}/foreman/" in norm for d in ("tools", "venvs")) and not norm.startswith(mine)


def _claude_json() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base) / ".claude.json" if base else Path.home() / ".claude.json"


def refresh_after_rename() -> list[str]:
    """Point the apps' `foreman` MCP server at this install when it still starts the Python of the install made before
    the rename. Run by `work worker install`, which every update runs, so no app needs `work integrate` again. Anything
    else registered under that name (a custom command) is left alone."""
    out = []
    try:
        data = json.loads(_claude_json().read_text(encoding="utf-8"))
        server = ((data.get("mcpServers") or {}).get("foreman") or {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        server = {}
    if _old_tool_python(server.get("command", "")):
        new = {"type": "stdio", "command": _python(), "args": ["-m", "workcard", "mcp"], "env": server.get("env") or {}}
        if shutil.which("claude") and not names.getenv("NO_VENDOR_CLI"):
            run(["claude", "mcp", "remove", "--scope", "user", "foreman"], check=False)
            p = run(["claude", "mcp", "add-json", "--scope", "user", "foreman", json.dumps(new)], check=False)
            out.append(f"Claude Code: the MCP server 'foreman' now starts {_python()}" if p.returncode == 0 else
                       f"Claude Code: could not re-register the MCP server 'foreman': {(p.stderr or p.stdout).strip()[:200]}")
        else:
            out.append("Claude Code: the MCP server 'foreman' still starts the old install; register it again with:\n"
                       f"  claude mcp add-json --scope user foreman '{json.dumps(new)}'")
    cfg = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        text = cfg.read_text(encoding="utf-8")
        import tomllib
        command = ((tomllib.loads(text).get("mcp_servers") or {}).get("foreman") or {}).get("command", "")
    except (OSError, ValueError):
        command = ""
    if _old_tool_python(command):
        lines, inside = [], False
        for line in text.splitlines():
            if re.match(r"^\[", line):
                inside = bool(re.match(r"^\[mcp_servers\.foreman\]", line))
            if inside and re.match(r"^\s*command\s*=", line):
                line = f"command = {_toml_str(_python())}"
            elif inside and re.match(r"^\s*args\s*=", line):
                line = 'args = ["-m", "workcard", "mcp"]'
            lines.append(line)
        cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
        out.append(f"Codex: [mcp_servers.foreman] in {cfg} now starts {_python()}")
    return out

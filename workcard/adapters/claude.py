"""Claude Code: headless `claude -p` with stream-json output, plus hooks for live soft warnings."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from ..runtools import AGENT_COMMANDS
from ..util import read_json, write_json
from .base import Adapter, RunContext
from .streamjson import usage_total

HOOK_EVENTS = ("SessionStart", "PreToolUse", "PostToolUse", "Stop")


FOREMAN_MCP_TOOLS = ("mcp__foreman__foreman_done", "mcp__foreman__foreman_note", "mcp__foreman__foreman_checkpoint",
                      "mcp__foreman__foreman_budget", "mcp__foreman__foreman_ask",
                      # 2026-11-26: a Claude reviewer reached "pass", called this tool, was refused, and ended the review
                      # with "record it by hand" (#1707 six times, #1641 twice). Inside a run it only writes verdict.json.
                      "mcp__foreman__foreman_verdict")

# Python interpreter spellings and the flags that change how it runs, not what it runs (2026-11-08: cards were blocked for
# tooling because the agent ran `python -I tools/...` and `python -I -m unittest ...`, the exact forms of the card's own
# acceptance commands, while the team's allow list only had `python tools/:*`).
PY_EXE = re.compile(r"(?:python(?:\d+(?:\.\d+)*)?w?|py)(?:\.exe)?", re.I)     # any path: .venv/Scripts/python, C:/Py/python.exe
PY_VERSION = re.compile(r"-(?:[23](?:\.\d+)?(?:-(?:32|64))?|V:\S+)")           # the py launcher's pick: -3, -3.12, -V:3.12
PY_FLAGS = re.compile(r"-[IBuEsSOPqbdRv]+")                                    # flags without an argument: -I, -B, -u, -IB, -OO
PY_SPELLINGS = ("python", "python -I", "python3", "python3 -I", "py", "py -I", "py -3", "py -3 -I")
SHELL_OPERATORS = re.compile(r"[;&|<>`$\n]")
# A card command never widens into an installer or a server: `python -m pip install -e .` stays exact.
NO_PREFIX_MODULES = {"pip", "pip3", "ensurepip", "venv", "virtualenv", "pipx", "uv", "poetry", "setuptools", "easy_install",
                     "http.server", "site",
                     "workcard", "foreman"}     # a check `python -m workcard unity test ...` must not allow every `work` command
NO_PREFIX_WORDS = re.compile(r"\b(?:un)?install\b", re.I)


def parse_python(cmd: str) -> tuple[str, str, str] | None:
    """(interpreter, run flags, body) of a python command, or None when it is not one (or runs nothing):
    `.venv/Scripts/python -I -m pytest -q` gives (".venv/Scripts/python", "-I", "-m pytest -q"); `py -3.12 -B tools/x.py`
    gives ("py -3.12", "-B", "tools/x.py"). Flags that take an argument (-c, -X, -W) end the flags and stay in the body."""
    toks = cmd.split()
    if not toks:
        return None
    exe = toks[0].replace("\\", "/").rsplit("/", 1)[-1]
    if not PY_EXE.fullmatch(exe):
        return None
    i = 1
    if not exe.lower().startswith("python") and i < len(toks) and PY_VERSION.fullmatch(toks[i]):
        i += 1
    j = i
    while j < len(toks) and PY_FLAGS.fullmatch(toks[j]):
        j += 1
    body = " ".join(toks[j:])
    return (" ".join(toks[:i]), " ".join(toks[i:j]), body) if body else None


def python_body(cmd: str) -> str | None:
    """What a python command runs, without the interpreter and its run flags (None when it is not a python command)."""
    parsed = parse_python(cmd)
    return parsed[2] if parsed else None


def python_spellings(interp: str, flags: str, body: str) -> list[str]:
    """The same python command as written (interpreter and flags kept), the same interpreter with or without `-I`,
    and every common spelling with or without `-I`."""
    forms = [" ".join(x for x in (interp, flags, body) if x), f"{interp} {body}", f"{interp} -I {body}",
             *(f"{s} {body}" for s in PY_SPELLINGS)]
    return list(dict.fromkeys(forms))


def command_rules(cmd: str, from_card: bool) -> list[str]:
    """Allow rules for one command, always including the command exactly as written. A python command is also
    normalised: every interpreter spelling and `-I` form is allowed, so `python tools/:*` also covers
    `python -I tools/...`. A card's own python command (from its approved acceptance or generate list, never an
    arbitrary command) also allows its script or module with other arguments: `python -I -m unittest discover -s
    tools/tests` allows `python -I -m unittest:*`. A chained command, an installer (`-m pip`, `install`) and `-c`/`-X`
    never get a prefix rule."""
    parsed = parse_python(cmd)
    if parsed is None:
        return [cmd]
    interp, flags, body = parsed
    rules = [cmd, *python_spellings(interp, flags, body)]
    toks = body.split()
    if from_card and not SHELL_OPERATORS.search(cmd) and not NO_PREFIX_WORDS.search(body):
        target = None
        if toks[0] == "-m" and len(toks) > 1 and toks[1].lower() not in NO_PREFIX_MODULES:
            target = f"-m {toks[1]}"
        elif not toks[0].startswith("-"):
            target = toks[0]
        if target:
            rules += python_spellings(interp, flags, f"{target}:*")
    return drop_covered(list(dict.fromkeys(rules)))         # half the rules: the prefix rules cover the exact ones


def rule_path(path: Path) -> str:
    """An absolute path in Claude Code's permission-rule form: `//c/Users/x` for C:/Users/x, `//home/x` for /home/x."""
    posix = str(path).replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", posix):
        posix = "/" + posix[0].lower() + posix[2:]
    return "/" + posix


def drop_covered(bases: list[str]) -> list[str]:
    """Drop exact rules a `prefix:*` rule already covers (`python tools/x.py --strict` under `python tools/x.py:*`)."""
    prefixes = [b[:-2] for b in bases if b.endswith(":*")]
    return [b for b in bases if b.endswith(":*") or not any(b == p or b.startswith(p + " ") for p in prefixes)]


# How an agent may spell `work`: the launcher, its long and first names, and the module under both package names.
WORK_LAUNCHERS = ("work", "workcard", "fm", "python -m workcard", "python -m foreman")

# The one file a review, triage or director session may write, by the session's role (worker.py names the same files).
RECORD_FILES = ("verdict.json", "triage.json", "director.json")


class ClaudeAdapter(Adapter):
    name = "claude"
    measures = ("tool_calls", "tokens", "usd", "files")      # hooks count tools; transcript/result give tokens and cost
    default_command = "claude"
    default_args = ["--permission-mode", "acceptEdits"]
    efforts = ("low", "medium", "high", "xhigh", "max")      # `claude --effort`

    def __init__(self, settings: dict | None = None):
        super().__init__(settings)
        # `[adapters.claude] allow = ["dotnet test:*", "git status:*"]`: command prefixes every run may use besides its
        # own checks. Read-only and test commands belong here; pushes, `gh` and commits never do (the worker commits).
        self.allow: list[str] = list((settings or {}).get("allow", []))

    def build_command(self, ctx):
        # The allow rules go in a per-run settings file, not on the command line: one argument per rule passed the
        # Windows limits (32,767 characters for claude.exe, 8,191 for an npm claude.cmd) with a dozen python checks.
        path = self.permissions_file(ctx)
        allow, args = self.allowed_tools(ctx.ledger.card, self.allow), list(self.args)
        if self.read_only(ctx):
            allow += self.record_rules(ctx.run_dir)
            args = self.read_only_args(args)
        write_json(path, {"permissions": {"allow": allow, "deny": [f"Edit({rule_path(path)})"]}})
        return [self.command, "-p", "--output-format", "stream-json", "--verbose", *args, *self.effort_args(),
                "--settings", path.as_posix()]

    def effort_args(self) -> list[str]:
        """`--effort <level>`, unless `args` already sets it (the hand-written argument wins)."""
        if not self.effort or any(a == "--effort" or a.startswith("--effort=") for a in self.args):
            return []
        return ["--effort", self.effort]

    @staticmethod
    def read_only(ctx) -> bool:
        """Whether this session only judges: a review, a lead's review or triage, or the automatic director. The
        worker gives each of those a role in its ledger (`_lead_session`); a builder's run has none."""
        try:
            return bool((ctx.ledger.meta or {}).get("role"))
        except Exception:
            return False

    @staticmethod
    def record_rules(run_dir) -> list[str]:
        """Allow rules for writing the session's own result file in its run folder, and nothing else.
        2026-11-26: the brief's "write the file" is the one way to record that must never be refused, and a judging
        session no longer runs with `acceptEdits` (see `read_only_args`), so the write needs its own rule. Both tool
        names are given: which of them a rule for the other covers has changed between Claude Code versions."""
        base = rule_path(Path(run_dir).resolve())
        return [f"{tool}({base}/{name})" for name in RECORD_FILES for tool in ("Edit", "Write")]

    @staticmethod
    def read_only_args(args: list[str]) -> list[str]:
        """The adapter's arguments for a session that only judges: `--permission-mode acceptEdits` becomes
        `default`, where every edit and every command needs an allow rule and, with nobody to ask in `-p`, is
        refused without one.
        2026-11-26: a Claude reviewer ran with `acceptEdits`, edited a tracked file to try something, and the review
        was void and its verdict thrown away (#1464; #1658 three times in a row). It can no longer edit tracked
        files; its own result file stays writable through `record_rules`. A mode the team set on purpose
        (`bypassPermissions`, `plan`, `--dangerously-skip-permissions`) is left as it is: the worker still voids a
        review that changes the tree."""
        out = list(args)
        for i, a in enumerate(out):
            if a == "--permission-mode" and i + 1 < len(out) and out[i + 1] == "acceptEdits":
                out[i + 1] = "default"
            elif a == "--permission-mode=acceptEdits":
                out[i] = "--permission-mode=default"
        return out

    @staticmethod
    def permissions_file(ctx) -> Path:
        """Where the run's permission settings go: never inside the worktree. The run directory is `<worktree>/.foreman`,
        and `--permission-mode acceptEdits` lets the agent edit any file in its worktree, so a settings file there could
        be widened mid-run (review of #52). The worker passes a directory under the Workcard home; anything else falls
        back to a directory under the system temp folder named after the run."""
        wt = Path(ctx.worktree).resolve()
        digest = hashlib.sha1(str(Path(ctx.run_dir).resolve()).encode("utf-8")).hexdigest()[:16]
        for base in (ctx.private_dir, Path(tempfile.gettempdir()) / "workcard-claude" / digest):
            if base is None:
                continue
            path = (Path(base) / "claude-permissions.json").resolve()
            if not path.is_relative_to(wt):
                return path
        raise RuntimeError(f"no place outside the worktree {wt} for the run's permission settings")

    @staticmethod
    def allowed_tools(card: dict, allow: list[str] | None = None, windows: bool | None = None) -> list[str]:
        """Least privilege without configuration: the agent may run exactly this card's acceptance
        commands (so it can check its own work), the commands a run reports with (runtools.AGENT_COMMANDS; never a
        person's command such as `work approve`) and the team's `allow` list,
        nothing broader. On Windows every rule is emitted for the PowerShell tool as well as Bash: Claude
        Code on Windows runs commands through either, and a rule for one tool does not cover the other."""
        # 2026-12-13: these were `work:*` and so on, every command of the CLI: an agent could `work task new` a card with
        # any check (filed, approved and run), `work approve` or `work accept`. Only what a run is for is named now;
        # the CLI also refuses the rest inside a run (runtools.command_refusal).
        bases = [f"{launcher} {cmd}:*" for launcher in WORK_LAUNCHERS for cmd in AGENT_COMMANDS]
        if card.get("integrates") or card.get("fixes"):     # integration work: it must be able to finish a merge
            bases += ["git merge:*", "git status:*", "git diff:*", "git log:*"]
        for a in [*card.get("acceptance", []), *card.get("generate", [])]:   # generate: so it can rebuild outputs too
            cmd = (a.get("cmd") if isinstance(a, dict) else str(a)).strip()
            if cmd and "(" not in cmd and ")" not in cmd:   # parentheses would break the rule syntax
                bases += [r for r in command_rules(cmd, from_card=True) if r not in bases]
        for a in allow or []:
            a = str(a).strip()
            if a and "(" not in a and ")" not in a:
                bases += [r for r in command_rules(a, from_card=False) if r not in bases]
        tools = ("Bash", "PowerShell") if (os.name == "nt" if windows is None else windows) else ("Bash",)
        rules = []
        for tool in tools:
            rules += [f"{tool}({b})" for b in bases]
        # The run's own report channel (2026-11-08): an agent that finished its work called mcp__foreman__foreman_done / _note,
        # was refused because only Bash(...) and PowerShell(...) rules existed, and after three refusals the run was
        # blocked for "tooling" (#727 four times, #746, #790). These are MCP tool names, so they are not wrapped.
        rules += list(FOREMAN_MCP_TOOLS)
        return rules

    def prepare(self, ctx: RunContext) -> None:
        py = sys.executable.replace("\\", "/")
        path = ctx.worktree / ".claude" / "settings.local.json"
        settings = read_json(path, {}) or {}
        hooks = settings.setdefault("hooks", {})
        for ev in HOOK_EVENTS:
            entry = {"hooks": [{"type": "command", "command": f'"{py}" -m workcard hook claude {ev}'}]}
            if ev in ("PreToolUse", "PostToolUse"):
                entry["matcher"] = "*"
            # ours from before the rename (`-m foreman hook`) is replaced too, never left to run twice
            hooks[ev] = [h for h in hooks.get(ev, []) if not any(f"-m {n} hook" in json.dumps(h) for n in ("workcard", "foreman"))] + [entry]
        write_json(path, settings)

    def on_line(self, line, ctx):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("model"):
            ctx.ledger.record("model", model=str(ev["model"]))       # the dashboard shows it next to the vendor
        if ev.get("type") == "result" and ev.get("usage"):
            total = usage_total(ev["usage"]) or 0      # shared with generic stream-json CLIs (streamjson.py)
            ctx.ledger.update_tokens(lambda st: total)
            ctx.ledger.record("usage", tokens_total=total, usd=ev.get("total_cost_usd"),
                              num_turns=ev.get("num_turns"))

"""The task card: the contract that makes every unit of work quantified before it runs.

A card lives in a GitHub issue body as a fenced ```yaml block following the marker
`<!-- fm:task -->`. Everything after the block is free-form human notes.
"""
from __future__ import annotations

import fnmatch
import re
import threading
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

MARKER = "<!-- fm:task -->"
CLAIMABLE_SIZES = ("S", "M")

# Starting estimates per size; `work stats` replaces these with calibrated actuals.
DEFAULT_BUDGETS = {
    "S": {"minutes": 20, "tool_calls": 40, "tokens": 200_000, "files": 4},
    "M": {"minutes": 60, "tool_calls": 120, "tokens": 800_000, "files": 12},
    "L": {"minutes": 180, "tool_calls": 400, "tokens": 3_000_000, "files": 40},
    "epic": {"minutes": 600, "tool_calls": 1500, "tokens": 10_000_000, "files": 200},
}

THRESHOLD = re.compile(r"(<=|>=|<|>|==)\s*-?\d+(\.\d+)?")


def parse_tokens(v) -> int:
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*([\d.]+)\s*([kKmM]?)\s*", str(v))
    if not m:
        raise ValueError(f"bad token amount: {v!r}")
    mult = {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2).lower()]
    return int(float(m.group(1)) * mult)


class Budget(BaseModel):
    minutes: float = 30
    tool_calls: int = 80
    tokens: int = 400_000
    files: int = 10

    @field_validator("tokens", mode="before")
    @classmethod
    def _tokens(cls, v):
        return parse_tokens(v)


OS_KEYS = ("windows", "linux", "darwin", "posix")


def platform_key(name: str | None = None) -> str:
    """windows | darwin | linux for this machine (or for a sys.platform value)."""
    import sys
    name = name or sys.platform
    return "windows" if name.startswith(("win", "cygwin", "msys")) else "darwin" if name == "darwin" else "linux"


class Acceptance(BaseModel):
    """A check (or a `generate` step). Give a plain `cmd`, a named `target` that the team maps to a command
    per OS (`[defaults] targets`), or per-OS commands in `os` (keys windows, linux, darwin, posix). Each
    worker runs the command for its own OS, so one card can run on a Windows laptop or a Linux container."""
    cmd: str | None = None
    target: str | None = None
    os: dict[str, str] | None = None
    timeout_s: int = 900
    report: str | None = None      # JUnit XML / TRX / NUnit file this command writes (test ids, skips)
    unity: bool | None = None      # takes this machine's Unity slot; unset: decided from the command (resources.py)
    when: list[str] | None = None  # generate steps only: run it when the card's scope or its changes touch these globs

    @model_validator(mode="after")
    def _some_command(self):
        if not (self.cmd or self.target or self.os):
            raise ValueError("a check needs `cmd`, `target` or `os`")
        for c in [self.cmd or "", *(self.os or {}).values()]:
            m = PLACEHOLDER.search(c)
            if m:
                raise ValueError(f"check {c[:80]!r} contains the placeholder {m.group(0)}; a check is an exact command")
        bad = sorted(set(self.os or {}) - set(OS_KEYS))
        if bad:
            raise ValueError(f"os keys must be {', '.join(OS_KEYS)} (not {', '.join(bad)})")
        if self.target is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]+", self.target):
            raise ValueError("target must be a plain name such as unity-check")
        return self

    @property
    def label(self) -> str:
        """How the check reads where no machine has resolved it yet (dashboard, plans)."""
        if self.cmd:
            return self.cmd
        if self.target:
            return f"target {self.target}"
        return " | ".join(f"{k}: {v}" for k, v in (self.os or {}).items())

    def resolve(self, platform: str, targets: dict | None = None) -> str | None:
        """The command to run on `platform` (windows | linux | darwin), or None if there is none."""
        posix = platform != "windows"
        by_os = self.os or {}
        if platform in by_os:
            return by_os[platform]
        if posix and "posix" in by_os:
            return by_os["posix"]
        if self.target:
            tpl = (targets or {}).get(platform) or ((targets or {}).get("posix") if posix else None)
            if tpl:
                return tpl.replace("{target}", self.target)
            return None
        return self.cmd


class Scope(BaseModel):
    paths: list[str] = Field(default_factory=lambda: ["**"])
    forbid: list[str] = Field(default_factory=list)


class Requires(BaseModel):
    agent: str = "any"          # any | claude | codex | human | <custom adapter name>
    agent_strict: bool = False  # only `agent` itself: never a team.toml [routing.substitute] vendor
    caps: list[str] = Field(default_factory=list)
    host: list[str] = Field(default_factory=list)              # only these machines (names or globs) may claim it
    exclude_vendors: list[str] = Field(default_factory=list)   # never these vendors; "cloud" = every remote session

    @field_validator("host", "exclude_vendors", mode="before")
    @classmethod
    def _one_or_many(cls, v):
        return [v] if isinstance(v, str) else (v or [])


# What the built-in runners read from `job.args`: a planned job must name one exact thing to run.
JOB_ARGS = {"shell": ({"cmd"}, {"cmd", "artifacts", "slot"}),
            "blender": ({"file"}, {"file", "frames", "output", "engine", "format", "device", "artifacts"}),
            "unity": (set(), {"mode", "platform", "filter", "category", "method", "project", "nographics", "extra"})}
PLACEHOLDER = re.compile(r"<[A-Za-z][^<>\s]*>")


class Job(BaseModel):
    runner: str                 # shell | blender | unity | <plugin>
    args: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def _known_args(self):
        if self.runner not in JOB_ARGS:
            return self                                        # a plugin runner checks its own args
        required, allowed = JOB_ARGS[self.runner]
        missing = sorted(required - set(self.args))
        unknown = sorted(set(self.args) - allowed)
        if missing or unknown:
            raise ValueError(f"{self.runner} job " + "; ".join(
                ([f"needs {', '.join(missing)}"] if missing else []) + ([f"does not take {', '.join(unknown)}"] if unknown else []))
                + f" (it takes: {', '.join(sorted(allowed))}); a job runs one exact command, use type: agent for anything else")
        if self.runner == "shell" and not (isinstance(self.args["cmd"], str) and self.args["cmd"].strip()
                                           or isinstance(self.args["cmd"], list) and self.args["cmd"]):
            raise ValueError("shell job: cmd must be one command (a string or a list of arguments)")
        if self.runner == "unity" and self.args.get("mode") == "build" and not self.args.get("method"):
            raise ValueError("unity build job needs method (the static C# method that builds)")
        return self


class TaskCard(BaseModel):
    type: Literal["agent", "job"] = "agent"
    goal: str
    acceptance: list[Acceptance] = Field(default_factory=list)
    done_when: str = "All acceptance commands pass; changes committed for review"
    scope: Scope = Field(default_factory=Scope)
    budget: Budget = Field(default_factory=Budget)
    size: Literal["S", "M", "L", "epic"] = "S"
    requires: Requires = Field(default_factory=Requires)
    depends_on: list[int] = Field(default_factory=list)
    parallel_safe: bool = True
    parent: int | None = None
    job: Job | None = None
    # production
    priority: Literal["P0", "P1", "P2", "P3"] | None = None   # None = inherit from parent, else P2
    milestone: str | None = None                              # None = inherit from parent
    hotfix: bool = False                                      # may run during a milestone freeze
    # asset pipeline
    exclusive: list[str] = Field(default_factory=list)        # paths no other run or person may touch meanwhile
    allow_binary: list[str] = Field(default_factory=list)     # exceptions to the team's binary-safe forbid list
    # quality gates
    metrics: dict[str, str] = Field(default_factory=dict)     # e.g. {frame_ms_p95: "<= 16.6"}
    reserves: dict[str, float] = Field(default_factory=dict)   # shares of team [budgets], e.g. {triangles: 12000}
    series: str | None = None                                 # metrics trend name (default: the issue key)
    # v1: where the work starts, who it replaces, how it is published
    repo: str | None = None              # code repo (owner/name); default: the issue's repo
    base: str | None = None              # exact commit to start from
    base_from: int | None = None         # start from issue #N's accepted commit (implies depends_on N)
    corrects: int | None = None          # correction of accepted #N: starts from it, takes over its holds
    after: list[int] = Field(default_factory=list)   # released once each of these has a verified commit; pins it
    build_on: int | None = None          # like `after`, and starts from that task's verified commit
    integrates: list[int] = Field(default_factory=list)   # integrator: pins these and merges their verified commits
    fixes: int | None = None             # correction of candidate #N (not yet accepted): builds on its verified commit
    groups: list[str] = Field(default_factory=list)          # coordination groups (exclusive unless shared)
    publish: Literal["none", "push", "draft_pr", "pr"] | None = None   # default: team setting, else draft_pr
    baseline: bool = False               # record this run's check failures as the known baseline
    generate: list[Acceptance] = Field(default_factory=list)   # run after the agent, before the commit (default: team's)
    team: str | None = None              # studio team (default: from the lane label or the scope)
    skills: list[str] = Field(default_factory=list)   # repo skills for the agent (default: the team's)
    library_cache: str | bool | None = None   # Unity Library reuse (unitycache.py): a path, or false for a cold build
    preflight: bool | None = None         # run the checks on the base commit before the agent starts (default: team's)
    prove_tests: bool | None = None       # run its tests against the code as it was before (default: team's; testproof.py)
    narrow_checks: bool | None = None     # run only the tests its changes reach (team [tests]; default: [tests] narrow)
    source: str | None = None             # the plain issue this card was planned from, owner/repo#n (sources.py)

    @property
    def dependencies(self) -> list[int]:
        """Issues that must be accepted or merged first (explicit, plus a base or correction source)."""
        extra = [n for n in (self.base_from, self.corrects) if n is not None]
        return sorted(set(self.depends_on) | set(extra))

    @property
    def pinned_dependencies(self) -> list[int]:
        """Issues whose verified (not yet accepted) commit releases this card; each is pinned at start."""
        single = {n for n in (self.build_on, self.fixes) if n is not None}
        return sorted(set(self.after) | set(self.integrates) | single)

    @property
    def start_from(self) -> int | None:
        """The task whose verified commit this card starts from (if any)."""
        return self.build_on if self.build_on is not None else self.fixes

    @property
    def all_dependencies(self) -> list[int]:
        return sorted(set(self.dependencies) | set(self.pinned_dependencies))

    @property
    def effective_priority(self) -> str:
        return self.priority or "P2"

    @field_validator("metrics")
    @classmethod
    def _metrics(cls, v: dict):
        for name, rule in v.items():
            if not THRESHOLD.fullmatch(str(rule).strip()):
                raise ValueError(f"metric {name}: threshold must look like '<= 16.6' (ops: <= >= < > ==)")
        return {k: str(r).strip() for k, r in v.items()}

    @field_validator("base")
    @classmethod
    def _base(cls, v):
        if v is not None and not re.fullmatch(r"[0-9a-f]{40}", v.strip().lower()):
            raise ValueError("base must be a full 40-character commit SHA (a branch name could resolve to a stale commit)")
        return v.strip().lower() if v else v

    @field_validator("source")
    @classmethod
    def _source(cls, v):
        if v is None:
            return v
        repo, _, n = str(v).strip().rpartition("#")
        if not repo or "/" not in repo or not n.isdigit():
            raise ValueError("source must be an issue, as owner/repo#number")
        return f"{repo}#{int(n)}"

    @field_validator("goal")
    @classmethod
    def _goal(cls, v: str):
        if len(v.strip()) < 8:
            raise ValueError("goal must be a concrete one-sentence outcome")
        return v.strip()

    @field_validator("depends_on", "after", "integrates", mode="before")
    @classmethod
    def _issue_list(cls, v):
        """Issue numbers may be written `123` or `#123` (a symbolic name such as GS12 is still refused)."""
        if v is None:
            return []
        return [_issue_number(x) for x in (v if isinstance(v, list) else [v])]

    @field_validator("base_from", "corrects", "build_on", "fixes", "parent", mode="before")
    @classmethod
    def _issue_one(cls, v):
        return None if v is None else _issue_number(v)

    @field_validator("acceptance", "generate", mode="before")
    @classmethod
    def _acc(cls, v):
        return [{"cmd": a} if isinstance(a, str) else a for a in (v or [])]

    @model_validator(mode="after")
    def _rules(self):
        if self.type == "agent" and self.size in CLAIMABLE_SIZES and not self.acceptance:
            raise ValueError("agent tasks need at least one runnable acceptance command")
        if self.type == "job" and self.job is None:
            raise ValueError("job tasks need a `job: {runner, args}` section")
        return self

    @property
    def claimable(self) -> bool:
        return self.size in CLAIMABLE_SIZES

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True)
        for key in OPTIONAL_FIELDS:              # keep issue bodies short: omit unused optional fields
            if not data.get(key):
                data.pop(key, None)
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


OPTIONAL_FIELDS = ("exclusive", "allow_binary", "metrics", "hotfix", "groups", "baseline", "generate", "team", "skills")


BINARY_EXTS = (".unity", ".prefab", ".mat", ".controller", ".anim", ".overrideController", ".blend", ".fbx", ".psd",
               ".png", ".tga", ".exr", ".wav", ".lighting")


def lint(card: "TaskCard") -> list[str]:
    """Card-writing traps that validate but waste a run. Warnings, not errors: the planner shows them, `work task lint`
    prints them, and a person decides. Each one was learned from a real blocked run."""
    from .util import static_prefix
    out = []
    for a in card.acceptance:
        for cmd in [a.cmd or "", *(a.os or {}).values()]:
            if not cmd:
                continue
            if re.search(r";\s*exit\s+0\b|\|\|\s*(true|exit\s+0)\b", cmd):
                out.append(f"check `{cmd[:70]}` ends in `exit 0` or `|| true`: it can never fail, so it proves nothing")
            if "(" in cmd or ")" in cmd:
                out.append(f"check `{cmd[:70]}` contains parentheses: the agent's tool rules cannot allow it, so only the "
                           "worker runs it (fine for a final check, useless for one the agent must iterate on)")
            if re.search(r"\bdotnet\s+test\b.*--filter\b", cmd) and not any(
                    re.search(r"Test-Path|test -f|\[ -f|ls-files\s+--error-unmatch", (b.cmd or ""))
                    for b in card.acceptance):
                out.append(f"check `{cmd[:70]}` filters tests by name: a filter that matches nothing is failed by the "
                           "worker now, but pair it with a check that the test file exists so a renamed file is caught too")
    for p in card.scope.paths:
        if p == "**":
            out.append("scope.paths is `**`: it reserves the whole repository, so nothing else runs meanwhile")
            continue
        prefix = static_prefix(p).strip("/")
        if any(ch in p for ch in "*?[") and prefix.count("/") < 1:
            out.append(f"scope `{p}` has the static prefix `{prefix or '/'}`: it reserves everything under it against other "
                       "cards, not just the files the glob matches")
        if p.endswith(BINARY_EXTS) and not any(fnmatch.fnmatch(p, x) for x in card.allow_binary):
            out.append(f"scope `{p}` names a binary or merge-unfriendly asset without `allow_binary`: the run would be "
                       "blocked for review on changing it")
    if not card.parallel_safe:
        out.append("parallel_safe: false blocks every other agent card in this repo on every host while it runs; "
                   "prefer an exact scope, `exclusive` paths or a `groups` entry")
    if card.type == "agent" and not card.team and not card.skills:
        out.append("no `team`: the card lands on the director's desk unless a lane label or its paths place it")
    out += scope_conflicts(card)
    out += unix_tool_checks(card)
    out += findings_outside_scope(card)
    out += order_without_code(card)
    return out


# -- three traps from the night of 2026-11-25 ---------------------------------------------------------------------------
# the-game#1590 blocked on `grep -q ...`: a Windows worker resolves no standalone grep. #1577, #1576 and #1656 were
# corrections whose findings named a file their inherited scope did not hold, so the run could not fix it and escalated.
# #1514 said `after: [1405]` but needed #1405's code: it was dispatched on a base without it and wrote nothing.
UNIX_ONLY = {"grep": "git grep -q <text> -- <file>", "egrep": "git grep -qE <pattern> -- <file>", "sed": None,
             "awk": None, "cat": None, "head": None, "tail": None, "wc": None, "find": "git ls-files <pattern>",
             "xargs": None, "rg": "git grep -q <text> -- <file>"}     # `test -f` stays: the lint above recommends it
_PATH_IN_TEXT = re.compile(r"(?<![\w./\\-])((?:[\w.-]+[/\\])+[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,9})(?![\w/\\-])")


def unix_tool_checks(card: "TaskCard") -> list[str]:
    """Checks whose command starts with a Unix tool. The plain `cmd` runs on every worker, Windows included, where
    grep, sed or cat may not be on the path; a per-OS command (`os:`) is the author's own choice and is left alone."""
    out = []
    for a in card.acceptance:
        cmd = a.cmd or ""
        for seg in _SEGMENT.split(cmd):
            toks = _tokens(seg)
            if toks and toks[0] in UNIX_ONLY:
                hint = UNIX_ONLY[toks[0]]
                out.append(f"check `{cmd[:70]}` runs `{toks[0]}`, a Unix tool a Windows worker may not have: the check "
                           "fails there whatever the change is" + (f"; use `{hint}`" if hint else "; use git or the "
                           "project's own script, or give the check an `os:` form"))
                break
    return out


def paths_named(text: str) -> list[str]:
    """Repository-style paths a piece of prose names (`server/src/Foo.cs:120` gives `server/src/Foo.cs`). A path needs a
    folder and a file extension, so `and/or`, version numbers and URLs' hosts are not taken for one."""
    out = []
    for m in _PATH_IN_TEXT.finditer(re.sub(r"\w+://\S+", " ", text or "")):
        out.append(_norm_path(m.group(1)))
    return list(dict.fromkeys(out))


def findings_outside_scope(card: "TaskCard") -> list[str]:
    """A correction (`fixes` or `corrects`) whose findings name a file outside its scope: the run cannot touch the
    file the review asked it to change. One warning, naming every such file."""
    from .util import match_any
    if card.fixes is None and card.corrects is None:
        return []
    if not card.scope.paths or card.scope.paths == ["**"]:
        return []
    named = paths_named(f"{card.goal}\n{card.done_when}")
    outside = [f for f in named if not match_any(f, card.scope.paths)
               or (card.scope.forbid and match_any(f, card.scope.forbid))]
    if not outside:
        return []
    return ["the findings name " + ", ".join(f"`{f}`" for f in outside[:6]) + (" and more" if len(outside) > 6 else "")
            + ", outside scope.paths: a correction cannot fix a file it may not change; add each file the fix needs "
            "to scope.paths before the run starts"]


def order_without_code(card: "TaskCard") -> list[str]:
    """`after` only orders: the card is released once the other has a verified commit, and starts from the base branch,
    which need not hold that commit yet. A card that needs the other card's code says `build_on` or `depends_on`."""
    loose = [n for n in card.after if n not in card.depends_on and n != card.build_on]
    if not loose or card.build_on is not None or card.fixes is not None:
        return []
    return ["after: " + ", ".join(f"#{n}" for n in loose) + " only orders the cards: this one starts from the base "
            "branch, which may not hold their changes yet. If it needs their code, use `build_on` (one card, starts "
            "from its verified commit) or `depends_on` (waits for the merge)"]


# -- checks that target files the card may not change (2026-11-10) -----------------------------------------------------
# the-game#1000 blocked seven generations in a row: its acceptance ran tests that pinned the old geometry, in files
# outside the card's scope, so no run could make them pass. A check that names a test file the card may not edit is
# caught when the card is filed, not after the first run.
CODE_EXTS = (".cs", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".gd", ".lua", ".go", ".rs", ".java", ".kt")
READS_ONLY = ("test", "[", "Test-Path", "ls", "dir", "cat", "type", "grep", "rg", "findstr", "Select-String", "git", "wc")
_SEGMENT = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


def _tokens(segment: str) -> list[str]:
    import shlex
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _norm_path(tok: str) -> str:
    p = tok.strip().strip("'\"").replace("\\", "/").split("::", 1)[0]
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def _check_commands(card: "TaskCard") -> list[str]:
    return [c for a in card.acceptance for c in [a.cmd or "", *(a.os or {}).values()] if c]


def check_targets(cmd: str) -> tuple[list[str], list[str]]:
    """(test files, test names) a check command clearly runs: files after `node --test` or any test-named source file
    (relative to a leading `cd <dir>`), and the identifiers a `--filter` names."""
    files, names, cwd = [], [], ""
    for seg in _SEGMENT.split(cmd):
        toks = _tokens(seg)
        if len(toks) >= 2 and toks[0] in ("cd", "pushd", "Set-Location"):
            cwd = _norm_path(toks[1]) if not toks[1].startswith("/") else ""
            continue
        if toks and toks[0] in READS_ONLY:              # `test -f X.cs` checks that a file exists; it runs nothing
            continue
        after_test = False
        for i, tok in enumerate(toks):
            if tok in ("--test", "-t") and toks[0] in ("node", "deno", "bun"):
                after_test = True
                continue
            if tok == "--filter" and i + 1 < len(toks) or tok.startswith("--filter="):
                expr = toks[i + 1] if tok == "--filter" else tok.split("=", 1)[1]
                names += [w for w in re.split(r"[^A-Za-z0-9_]+", expr) if w and w[0].isupper()]
                continue
            if tok.startswith("-") or "://" in tok or "=" in tok:
                continue
            p = _norm_path(tok)
            name = p.rsplit("/", 1)[-1].lower()
            if not p.lower().endswith(CODE_EXTS) or ("/" not in p and not after_test):
                continue
            if after_test or "test" in name or "spec" in name:
                files.append(f"{cwd}/{p}" if cwd and not p.startswith("/") else p)
    return list(dict.fromkeys(files)), list(dict.fromkeys(names))


def scope_conflicts(card: "TaskCard") -> list[str]:
    """Warnings for acceptance checks that run a test file outside scope.paths or inside scope.forbid, or a `--filter`
    naming a test class whose file the card forbids: the card cannot change the test it must make pass."""
    from .util import match_any
    out = []
    whole = card.scope.paths == ["**"] or not card.scope.paths
    for cmd in _check_commands(card):
        files, names = check_targets(cmd)
        for f in files:
            if card.scope.forbid and match_any(f, card.scope.forbid):
                out.append(f"check `{cmd[:70]}` runs `{f}`, which scope.forbid forbids: the card must make it "
                           "pass as it stands, and a run that changes it is blocked. Right for a test that must not "
                           "change; if the test needs an update, take it out of scope.forbid")
            elif not whole and not match_any(f, card.scope.paths):
                out.append(f"check `{cmd[:70]}` runs `{f}`, outside scope.paths: if the change needs that test updated, "
                           "no run can do it and every attempt blocks the same way; add it to scope.paths or drop the check")
        for n in names:
            hit = [p for p in card.scope.forbid if re.search(rf"(^|/){re.escape(n)}\.[A-Za-z]+$", p.replace("\\", "/"))]
            if hit:
                out.append(f"check `{cmd[:70]}` filters on `{n}`, whose file `{hit[0]}` scope.forbid forbids: the card "
                           "must make it pass as it stands, and a run that changes it is blocked")
    return out


# -- unfiltered full suites (2026-11-10, owner rule) -------------------------------------------------------------------
# Cards and reviews run filtered tests only; the whole suite runs in the merge queue's full_check and nightly. team.toml:
#   [cards]
#   forbid_acceptance = ["dotnet test server"]        # refused unless the command has --filter
#   # or a table: { cmd = "pytest", unless = ["-k", "--lf"] }
# A rule refuses a check when one of its commands (split at && || ; |) starts with the rule's words and carries none of
# its `unless` options (default ["--filter"]). Cards the merge queue files for a red main are exempt.
CARDS_KEYS = {"forbid_acceptance", "overlap_warn", "max_correction_depth", "max_questions", "source_comment"}


def cards_problems(raw) -> list[str]:
    """What is wrong with a `[cards]` table ([] when fine): a misspelt key or rule would silently allow the suite."""
    if raw is None or raw == {}:
        return []
    if not isinstance(raw, dict):
        return ["[cards] must be a table"]
    out = [f"[cards] has an unknown key `{k}` (known: {', '.join(sorted(CARDS_KEYS))})" for k in sorted(set(raw) - CARDS_KEYS)]
    ow = raw.get("overlap_warn", 0)
    if isinstance(ow, bool) or not isinstance(ow, int) or ow < 0:
        out.append("[cards] overlap_warn must be a whole number of cards (0 turns the warning off)")
    depth = raw.get("max_correction_depth", 4)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        out.append("[cards] max_correction_depth must be a whole number of corrections, 0 or more (0: no correction is "
                   "filed automatically; every defect goes to the director's desk)")
    if "source_comment" in raw:
        from .sources import setting_problems
        out += setting_problems(raw["source_comment"])
    asks = raw.get("max_questions", 3)
    if isinstance(asks, bool) or not isinstance(asks, int) or asks < 0:
        out.append("[cards] max_questions must be a whole number of questions, 0 or more (0: an agent cannot stop a "
                   "card on a question)")
    rules = raw.get("forbid_acceptance", [])
    if not isinstance(rules, list):
        return out + ["[cards] forbid_acceptance must be a list of commands or {cmd, unless} tables"]
    for i, r in enumerate(rules, 1):
        if isinstance(r, str) and r.strip():
            continue
        unless = r.get("unless", []) if isinstance(r, dict) else None
        if isinstance(r, dict) and isinstance(r.get("cmd"), str) and r["cmd"].strip() and set(r) <= {"cmd", "unless"} \
                and (isinstance(unless, str) or isinstance(unless, list) and all(isinstance(u, str) and u.strip() for u in unless)):
            continue
        out.append(f"[cards] forbid_acceptance #{i} must be a command string or {{ cmd = \"...\", unless = [\"--filter\"] }}")
    return out


def forbid_rules(cfg) -> list[dict]:
    out = []
    for r in ((getattr(cfg, "cards", None) or {}).get("forbid_acceptance") or []):
        if isinstance(r, str):
            r = {"cmd": r}
        if isinstance(r, dict) and str(r.get("cmd") or "").strip():
            unless = r.get("unless", ["--filter"])
            out.append({"cmd": str(r["cmd"]).strip(), "unless": [unless] if isinstance(unless, str) else list(unless)})
    return out


def _forbidden(cmd: str, rule: dict) -> bool:
    want = [_norm_path(t) for t in _tokens(rule["cmd"])]
    for seg in _SEGMENT.split(cmd):
        toks = _tokens(seg)
        if [_norm_path(t) for t in toks[:len(want)]] == want and not any(
                t == u or t.startswith(u + "=") or t.startswith(u + ":") for t in toks for u in rule["unless"]):
            return True
    return False


def forbidden_acceptance(card: "TaskCard", cfg) -> list[str]:
    """Errors for checks team.toml `[cards] forbid_acceptance` refuses (an unfiltered full suite). Every OS command
    and a named target's per-OS command (`[defaults] targets`) are checked."""
    rules = forbid_rules(cfg)
    if not rules:
        return []
    targets = (getattr(cfg, "defaults", None) or {}).get("targets") or {}
    out = []
    for a in card.acceptance:
        cmds = [a.cmd or "", *(a.os or {}).values()]
        if a.target:
            cmds += [t.replace("{target}", a.target) for t in targets.values() if isinstance(t, str)]
        for cmd in dict.fromkeys(c for c in cmds if c):
            rule = next((r for r in rules if _forbidden(cmd, r)), None)
            if rule:
                need = " or ".join(f"`{u}`" for u in rule["unless"]) or "a narrower command"
                example = f", e.g. `{rule['cmd']} --filter FullyQualifiedName~MyFeature`" if "--filter" in rule["unless"] else ""
                out.append(f"check `{a.label[:80]}` runs the full suite `{rule['cmd']}`: cards and reviews run filtered "
                           f"tests only (the merge queue's full_check and nightly run everything); add {need}{example}")
    return out


# -- comma-joined values (2026-11-10b) ---------------------------------------------------------------------------------
# `work task new --paths a,b,c` filed ONE scope entry 'a,b,c': it matches no file, so the worker reverted all the agent's
# work as out of scope and reported "no changes"; `--caps a,b` asked for a cap no machine has. Every filing path (the
# CLI, foreman_validate_card / foreman_create_task, plans, recipes) splits comma-joined values into separate entries,
# and filing refuses a card (an issue body written by hand) that still carries one. Globs here are fnmatch globs, which
# have no `{a,b}` braces, so a comma never means anything in a path.
SPLIT_FIELDS = (("scope", "paths"), ("scope", "forbid"), ("requires", "caps"), (None, "depends_on"), (None, "exclusive"))


def split_commas(values) -> list:
    """['a,b', 'c'] or 'a, b' -> ['a', 'b', 'c']: each comma-separated part its own entry (blank parts dropped)."""
    if values is None:
        return []
    out = []
    for v in values if isinstance(values, (list, tuple)) else [values]:
        if isinstance(v, str) and "," in v:
            out += [part.strip() for part in v.split(",") if part.strip()]
        else:
            out.append(v.strip() if isinstance(v, str) else v)
    return out


def split_joined(data):
    """A raw card dict (before TaskCard.model_validate) with comma-joined paths, forbid, caps, depends_on and
    exclusive split into separate entries. Anything that is not a dict is returned as it is (validation reports it)."""
    if not isinstance(data, dict):
        return data
    data = dict(data)
    for section, key in SPLIT_FIELDS:
        holder = data if section is None else data.get(section)
        if not isinstance(holder, dict) or key not in holder:
            continue
        if section is not None:
            holder = data[section] = dict(holder)
        holder[key] = split_commas(holder[key])
    return data


def comma_problems(card: "TaskCard") -> list[str]:
    """Errors for scope paths, forbid globs, exclusive paths and caps that contain a comma (see SPLIT_FIELDS)."""
    out = []
    for where, values, why in (
            ("scope.paths", card.scope.paths, "it matches no file, so the worker reverts every change as out of scope"),
            ("scope.forbid", card.scope.forbid, "it forbids nothing"),
            ("exclusive", card.exclusive, "it holds nothing"),
            ("requires.caps", card.requires.caps, "no machine has that cap, so no worker ever claims the card")):
        for v in values:
            if "," in v:
                parts = " ".join(f"`{x.strip()}`" for x in v.split(",") if x.strip())
                out.append(f"{where} entry `{v}` contains a comma: it is read as ONE value ({why}); list each value as "
                           f"its own entry: {parts} (repeat the flag, e.g. --paths a --paths b, or write a YAML list)")
    return out


# -- scope that matches nothing (2026-11-10b) ---------------------------------------------------------------------------
# A card whose scope.paths match no file and could not be new (a typo, a comma, a folder that does not exist) runs, and
# the worker then reverts all the agent's work as out of scope. Filing refuses it when this machine has a clone of the
# repo to look in (the worker's or the merge queue's); without one nothing is checked.
# 2026-11-28: "not even its top folder exists" also refused every card that creates a top-level folder, the built-in
# recipes in a repository without `Assets/` among them. Such a path is now refused only when its top folder is a near
# miss of one that exists (`sever/src/**` beside `server/`, `assets/` beside `Assets/`); a new folder is a warning.
NEAR_FOLDER = 0.8          # difflib ratio from which a missing top folder counts as a mistyped existing one


def near_folder(top: str, files: list[str]) -> str | None:
    """The existing top-level folder that the missing folder `top` is probably a mistyping of (compared without
    case), or None."""
    import difflib
    folders = {name.lower(): name for name in sorted({f.split("/", 1)[0] for f in files if "/" in f}, reverse=True)}
    hit = difflib.get_close_matches(top.lower(), list(folders), n=1, cutoff=NEAR_FOLDER)
    return folders[hit[0]] if hit else None


_TREES: dict = {}
TREE_TTL_S = 120


def repo_files(cfg, repo: str) -> list[str] | None:
    """Every file on the base branch of `repo`, from a clone this machine already has (the worker's under
    <home>/repos, else the merge queue's under <home>/merge), or None when there is none. Cached for TREE_TTL_S."""
    import time
    from pathlib import Path
    home = getattr(cfg, "home", None)
    if not home or not repo:
        return None
    try:
        base = cfg.repo(repo).base
    except Exception:
        base = "main"
    hit = _TREES.get((str(home), repo))
    if hit and time.monotonic() - hit[0] < TREE_TTL_S:
        return hit[1]
    files = None
    for d in (Path(home) / "repos" / repo.replace("/", "__"), Path(home) / "merge" / repo.replace("/", "__")):
        if not (d / ".git").exists():
            continue
        from .util import run
        for ref in (f"origin/{base}", base, "HEAD"):
            try:
                p = run(["git", "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", ref], cwd=d,
                        check=False, timeout=60)
            except Exception:
                continue
            if p.returncode == 0 and p.stdout.strip():
                files = [l.strip() for l in p.stdout.splitlines() if l.strip()]
                break
        if files is not None:
            break
    _TREES[(str(home), repo)] = (time.monotonic(), files)
    return files


def unmatched_scope(card: "TaskCard", files: list[str], repo: str = "the repo", new_folders: list | None = None) -> list[str]:
    """Errors for scope.paths entries that match no file or folder in `files` and could not be new: the entry has a
    comma, or its top folder does not exist and is a near miss of one that does (near_folder). A path under an existing
    folder may be a file the card creates, and a card may create a top-level folder: `new_folders` collects
    (entry, top folder, near miss or None) for each entry under a top-level folder that does not exist yet."""
    from .util import match_any, static_prefix
    if not files:
        return []
    tops = {f.split("/", 1)[0] for f in files}
    out = []
    for p in card.scope.paths:
        norm = p.replace("\\", "/").strip()
        while norm.startswith("./"):
            norm = norm[2:]
        prefix = static_prefix(norm).strip("/")
        if not prefix or norm in ("**", "*"):
            continue                                   # `**`, `**/*.cs`: matches wherever the files are
        top = prefix.split("/", 1)[0]
        why = "it contains a comma"
        if "," not in norm:
            folder = prefix if prefix == norm.rstrip("/") else None        # a plain folder path, no wildcard
            near = [f for f in files if f.startswith(prefix)]
            if any(match_any(f, [norm]) or (folder and f.startswith(folder + "/")) for f in near):
                continue
            if top in tops or "/" not in norm:
                continue                               # a new file or folder under one that exists: plausible
            meant = near_folder(top, files)
            if not meant or "/" not in prefix:         # a new top-level folder (`sever/**` was never refused): a warning
                if new_folders is not None:
                    new_folders.append((p, top, meant))
                continue
            why = (f"its top folder `{top}/` does not exist; did you mean `{meant}{norm[len(top):]}`? A card may create "
                   f"a new top-level folder, but not one named this close to `{meant}/`")
        out.append(f"scope.paths entry `{p}` matches no file or folder in {repo} and could not be new ({why}): the "
                   "worker would revert every change the agent makes as out of scope; fix the path")
    return out


def filing_warnings(card: "TaskCard", cfg=None, repo: str | None = None, files: list[str] | None = None) -> list[str]:
    """What filing accepts and a person should still read, from the same tree as filing_errors (nothing without one):
    a card whose scope creates a new top-level folder, one warning per folder."""
    code_repo = card.repo or repo
    if files is None and cfg is not None and code_repo:
        try:
            files = repo_files(cfg, code_repo)
        except Exception:
            files = None
    found: list = []
    if files:
        unmatched_scope(card, files, code_repo or "the repo", new_folders=found)
    out = []
    for top in dict.fromkeys(t for _, t, _ in found):
        entries = ", ".join(f"`{p}`" for p, t, _ in found if t == top)
        meant = next((m for _, t, m in found if t == top and m), None)
        out.append(f"the card creates a new top-level folder `{top}/` in {code_repo or 'the repo'} (scope.paths {entries}): "
                   "no file on the base branch is under it" + (f", and `{meant}/` exists" if meant else "")
                   + ". If the path is mistyped, fix it: the worker reverts every change outside the scope")
    return out


def filing_errors(card: "TaskCard", cfg=None, repo: str | None = None, forbid: bool = True,
                  files: list[str] | None = None) -> list[str]:
    """Everything that refuses a card at filing: `[cards] forbid_acceptance` (unless `forbid` is False: a schedule or
    a Main red card), comma-joined values, and scope paths that match nothing in the repo (when this machine has a
    clone of it, or `files` is given)."""
    out = forbidden_acceptance(card, cfg) if forbid and cfg is not None else []
    out += comma_problems(card)
    code_repo = card.repo or repo
    if files is None and cfg is not None and code_repo:
        try:
            files = repo_files(cfg, code_repo)
        except Exception:
            files = None
    if files:
        out += unmatched_scope(card, files, code_repo or "the repo")
    return out


# -- wide scopes (2026-11-10b) -----------------------------------------------------------------------------------------
# `tools/unity-logic-tests/**` on one card overlapped every test card, so they ran one after another. Filing warns when
# a card's scope overlaps the scopes of many ready or claimed cards in the repo (team.toml `[cards] overlap_warn`,
# default 3; 0 turns it off), naming them and the overlapping globs, so the filer can narrow it.
OVERLAP_WARN = 3
LIVE_FOR_OVERLAP = ("ready", "claimed")


def overlap_threshold(cfg) -> int:
    try:
        return int((getattr(cfg, "cards", None) or {}).get("overlap_warn", OVERLAP_WARN))
    except (TypeError, ValueError):
        return OVERLAP_WARN


def overlap_warnings(card: "TaskCard", issues: list, cfg=None, skip: tuple = ()) -> list[str]:
    """A warning when `card`'s scope.paths overlap the scope of `[cards] overlap_warn` or more ready/claimed cards in
    `issues` (the repo's listing): which cards, and which of its globs meet which of theirs. `skip`: keys to leave
    out (the card itself)."""
    from .util import scopes_overlap
    limit = overlap_threshold(cfg)
    mine = [p for p in card.scope.paths if p]
    if limit <= 0 or not mine or "**" in mine or card.type != "agent":
        return []                                      # `**` already has its own warning
    hits = []
    for i in issues or []:
        if i.closed or i.state not in LIVE_FOR_OVERLAP or i.key in skip:
            continue
        try:
            other = parse_card(i.body)
        except CardError:
            continue
        if other.type != "agent":
            continue
        pairs = [(a, b) for a in mine for b in other.scope.paths if scopes_overlap([a], [b])]
        if pairs:
            hits.append((i, pairs))
    if len(hits) < limit:
        return []
    shown = "; ".join(f"#{i.number} ({', '.join(f'{a} ~ {b}' for a, b in pairs[:3])})" for i, pairs in hits[:8])
    more = f" and {len(hits) - 8} more" if len(hits) > 8 else ""
    return [f"scope overlaps {len(hits)} ready/claimed cards, so it waits for them (or they for it): {shown}{more}; "
            "narrow scope.paths to the files this card changes ([cards] overlap_warn sets the count)"]


def _issue_number(v):
    if isinstance(v, str) and re.fullmatch(r"\s*#?\d+\s*", v):
        return int(v.strip().lstrip("#"))
    return v


class CardError(Exception):
    pass


_KEY = r"^(\s*(?:-\s+)?[\w.-]+:\s+)"
_LONE_QUOTE = re.compile(r"(?<!')'(?!')")


def _fix_line(line: str) -> str | None:
    """The line with a known YAML trap repaired, or None. Single-quoted value with a lone ' inside (can't, Coolify's):
    double it. Unquoted value containing ': ' (YAML reads a new key): put it in double quotes."""
    m = re.match(_KEY + r"'(.*)'\s*$", line) or re.match(r"^(\s*-\s+)'(.*)'\s*$", line)
    if m and _LONE_QUOTE.search(m.group(2)):
        return f"{m.group(1)}'{_LONE_QUOTE.sub(chr(39) * 2, m.group(2))}'"
    m = re.match(_KEY + r"'([^']*'[^']*)$", line)                     # 'can't (the value closes early)
    if m and _LONE_QUOTE.search(m.group(2)):
        return f"{m.group(1)}'{_LONE_QUOTE.sub(chr(39) * 2, m.group(2))}'"
    m = re.match(_KEY + r"""([^'"|>\[{&*!#\s].*)$""", line)
    if m and ": " in m.group(2) and not m.group(2).rstrip().endswith(":"):
        value = m.group(2).rstrip()
        return m.group(1) + '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return None


def repair_yaml(raw: str) -> tuple[str, list[tuple[int, str, str]]]:
    """(repaired text, [(line number, before, after)]) for the card-writing traps _fix_line knows."""
    lines, changes = raw.splitlines(), []
    for i, line in enumerate(lines):
        fixed = _fix_line(line)
        if fixed is not None and fixed != line:
            changes.append((i + 1, line, fixed))
            lines[i] = fixed
    return "\n".join(lines) + ("\n" if raw.endswith("\n") else ""), changes


def yaml_hint(raw: str, err: Exception) -> str:
    """Where a card's YAML broke, as a person fixes it: the line, and the corrected line for a known trap."""
    mark = getattr(err, "problem_mark", None) or getattr(err, "context_mark", None)
    lines = raw.splitlines()
    near = [mark.line, mark.line - 1, mark.line + 1] if mark else []
    order = [n for n in near if 0 <= n < len(lines)] + [n for n in range(len(lines)) if n not in near]
    for n in order:
        fixed = _fix_line(lines[n])
        if fixed is not None:
            why = ("a single quote inside a single-quoted value must be doubled" if "''" in fixed and "''" not in lines[n]
                   else "a colon and a space inside an unquoted value starts a new key; quote the value")
            return f"line {n + 1}: {why}: write {fixed.strip()!r} instead of {lines[n].strip()!r}"
    if mark and mark.line < len(lines):
        return f"line {mark.line + 1}, column {mark.column + 1}: {lines[mark.line].strip()!r}"
    return ""


_FENCE_OR_COMMENT = re.compile(r"<!--|```[^\n]*\n")


def _block(body: str):
    """The card block of an issue body, as a match with the YAML in group 1, or None: the first ```yaml block after the marker that
    someone reading the issue on GitHub sees. A block inside an HTML comment is passed over, and so is anything inside
    another code block; a comment that is never closed hides the rest of the issue, so nothing after it counts.
    2026-12-13: the first ```yaml block after the marker was the card wherever it stood. GitHub shows nothing of
    `<!-- ... -->`, so an issue could show one card and carry another in a comment above it, and the hidden one was
    what a person approved and a worker ran."""
    body = body or ""
    start = body.find(MARKER)
    pos = start + len(MARKER) if start >= 0 else 0
    while True:
        m = _FENCE_OR_COMMENT.search(body, pos)
        if m is None:
            return None
        if m.group(0) == "<!--":
            end = body.find("-->", m.end())
            if end < 0:
                return None
            pos = end + 3
            continue
        block = _yaml_block(body, m.start())
        if block is not None:
            return block
        end = body.find("```", m.end())             # some other code block: nothing in it is the card
        if end < 0:
            return None
        pos = end + 3


def _yaml_block(body: str, at: int):
    """The ```yaml block that opens at `at`, as a match with the YAML in group 1, or None when `at` opens another kind
    of block. The block ends at the next ``` that starts a line at the opening fence's own indentation, not at the
    first ``` anywhere. Dumped YAML indents everything below a key, so three backticks inside a value never end it.
    2026-12-13: it ended at the first ``` wherever it stood. A reviewer's note with a code sample in it, copied into
    a correction's `done_when`, cut the card off there: the correction was filed, approved and never parsed. And a
    check amended to end in ``` dropped every key below it, `scope` included, from the card that was then approved."""
    line = body.rfind("\n", 0, at) + 1
    indent = body[line:at] if not body[line:at].strip() else ""
    return re.compile(r"```ya?ml[^\n]*\n(.*?)^" + re.escape(indent) + r"```", re.S | re.M).match(body, at)


def extract_yaml(body: str) -> str | None:
    m = _block(body)
    return m.group(1) if m else None


def body_notes(body: str) -> str:
    """Free-form text after the card block."""
    body = body or ""
    m = _block(body)
    return body[m.end():].strip() if m else body.strip()


_PARSED: dict[str, TaskCard] = {}
_PARSED_MAX = 4096
_PARSED_LOCK = threading.Lock()


def parse_card(body: str) -> TaskCard:
    """The card in an issue body. Parsing YAML in pure Python costs about a millisecond a card, and a dashboard or
    planner pass reads every card many times over, so a parsed card is kept by its exact text (an edited card has
    new text) and each caller gets its own copy, free to change."""
    raw = extract_yaml(body)
    if raw is None:
        raise CardError("no ```yaml task card found in issue body")
    hit = _PARSED.get(raw)
    if hit is None:
        hit = _parse_raw(raw)
        with _PARSED_LOCK:
            if len(_PARSED) >= _PARSED_MAX:
                _PARSED.clear()
            _PARSED[raw] = hit
    return hit.model_copy(deep=True)


def _parse_raw(raw: str) -> TaskCard:
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as e:
        hint = yaml_hint(raw, e)
        first = str(e).splitlines()[0] if str(e) else type(e).__name__
        raise CardError(f"invalid YAML ({first})" + (f"; {hint}" if hint else "")) from e
    except Exception as e:
        # 2026-12-13: anyone who can open an issue writes this text. A block nested a few thousand levels deep raised
        # RecursionError, which is no CardError: every worker's tick ended at it and nothing was claimed or merged.
        # Whatever the parser raises, the card is invalid and only that card is left out.
        raise CardError(f"invalid YAML ({_unreadable(e)})") from e
    try:
        return TaskCard.model_validate(data)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, x['loc'])) or 'card'}: {x['msg']}" for x in e.errors())
        raise CardError(msgs) from e
    except Exception as e:                       # the same, for what the parsed data does to the validators
        raise CardError(f"invalid card ({_unreadable(e)})") from e


def _unreadable(e: Exception) -> str:
    """One line for a card the parser gave up on: `nested too deeply` for RecursionError, else the error's own name."""
    return "nested too deeply" if isinstance(e, RecursionError) else f"{type(e).__name__}: {str(e)[:120]}".rstrip(": ")


def render_body(card: TaskCard, notes: str = "") -> str:
    out = f"{MARKER}\n```yaml\n{card.to_yaml()}```\n"
    if notes.strip():
        out += f"\n{notes.strip()}\n"
    return out

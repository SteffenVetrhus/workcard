"""Regenerate the parts of the reference documentation that come straight from the code.

    python tools/gen_docs.py            rewrite the generated regions
    python tools/gen_docs.py --check    exit 1 if a file would change (tests/test_docs.py runs this)

Three pages have a region between `<!-- BEGIN GENERATED ... -->` and `<!-- END GENERATED -->`. This script replaces
the region and leaves the text around it alone:

    docs/reference/cli.md         every command and flag, from workcard.cli.build_parser()
    docs/reference/card.md        every card field, from the pydantic models in workcard.taskspec
    docs/reference/mcp-tools.md   every MCP tool, from workcard.mcp_server.TOOLS

Descriptions the code does not carry live in two tables below: ARG_HELP (command arguments whose `help=` is empty)
and FIELD_HELP (card fields). The script fails when an entry is missing or names something that no longer exists,
so a new flag or card field cannot ship without a line of documentation.
"""
from __future__ import annotations

import argparse
import sys
import types
import typing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BEGIN, END = "<!-- BEGIN GENERATED: {name}. Edit tools/gen_docs.py, not this region. -->", "<!-- END GENERATED -->"


# (command, argument) -> description, for an argument the parser gives no help for. Empty since 2026-11-28: every
# argument has its help text in the parser. A new argument without one stops the script and belongs there, not here.
ARG_HELP: dict = {}

# model name -> field -> description. Every field of every model must have one.
FIELD_HELP = {
    "TaskCard": {
        "type": "`agent`: an agent works on it. `job`: a runner executes `job` and no agent is involved.",
        "goal": "One sentence stating the outcome, at least 8 characters.",
        "acceptance": "The checks. An S or M agent card needs at least one. Each entry is a command string or a "
                      "table (see [Checks](#checks)).",
        "done_when": "What the reviewer judges the result against, beyond the checks.",
        "scope": "The files the card may and may not change (see [Scope](#scope)).",
        "budget": "The run's limits (see [Budget](#budget)). `work task new` fills in the defaults for the size.",
        "size": "Only `S` and `M` cards run. `L` and `epic` cards are split first.",
        "requires": "What the machine and vendor must offer (see [Requires](#requires)).",
        "depends_on": "Cards that must be accepted, merged or done before this one starts.",
        "parallel_safe": "`false`: no other agent card of the repo runs while this one does.",
        "parent": "The card this one was split from. Set by the planner.",
        "job": "Required for `type: job`: the runner and its arguments (see [Job](#job)).",
        "priority": "`P0` is most urgent. Left out: the parent's priority, else `P2`.",
        "milestone": "The milestone name. Left out: the parent's milestone.",
        "hotfix": "`true`: the card may start during its milestone's freeze, and while the base branch is held red.",
        "exclusive": "Paths or globs reserved for this card from claim until it is merged.",
        "allow_binary": "Globs excepted from the team's protected-file list (`[defaults] forbid`).",
        "metrics": "Quality gates: a metric name and a threshold such as `\"<= 16.6\"`. Operators: `<=` `>=` `<` `>` `==`.",
        "reserves": "Amounts taken from shared budgets (`[budgets.<name>]`) while the card is active.",
        "series": "The name its metrics are kept under as a trend. Left out: the card's key.",
        "repo": "The code repo (`owner/name`) the work happens in. Left out: the repo the issue is in. A child a plan "
                "files gets its parent's.",
        "source": "The plain issue this card was planned from, as `owner/repo#n`. `work plan --from` sets it. The "
                  "source is told when the plan is filed and when the work is done or cancelled.",
        "base": "Start from this exact commit: a full 40-character SHA.",
        "base_from": "Start from that card's accepted commit. Implies a dependency on it.",
        "corrects": "This card corrects that accepted card: it starts from its accepted commit and takes over its holds.",
        "after": "Released once each of these cards has a verified commit, without waiting for acceptance.",
        "build_on": "Like `after` for one card, and the work starts from that card's verified commit.",
        "integrates": "This card is an integrator: it merges the verified commits of these cards.",
        "fixes": "This card corrects that card's verified, not yet accepted, commit and builds on it.",
        "groups": "Coordination groups: one active card per group at a time, unless the group is shared.",
        "publish": "What happens to a verified commit. Left out: `[defaults] publish`, else `draft_pr`.",
        "baseline": "`true`: record this run's failing tests as the known failures of the base branch.",
        "generate": "Commands run after the agent exits and before the worker commits. Left out: `[defaults] generate`.",
        "team": "The studio team. Left out: taken from a `lane:<x>` label, else from the scope.",
        "skills": "Skills from `.claude/skills/<name>/SKILL.md` to put in the brief. Left out: the team's.",
        "library_cache": "Unity Library reuse: a path to opt in, `false` for a cold build. Left out: `[unity] library_cache`.",
        "preflight": "Run the checks on the untouched base before the agent starts. Left out: `[defaults] preflight`.",
        "prove_tests": "After the card verifies, run its tests against the code as it was before, and say whether they "
                       "fail. Left out: `[defaults] prove_tests`.",
        "narrow_checks": "Run only the tests the change can reach. Left out: `[tests] narrow`.",
    },
    "Acceptance": {
        "cmd": "The command to run, the same on every machine.",
        "target": "A name the team maps to a command per OS with `[defaults] targets`.",
        "os": "A command per OS. Keys: `windows`, `linux`, `darwin`, `posix`.",
        "timeout_s": "Seconds before the check is stopped and counted as failed.",
        "report": "A JUnit, NUnit 3 or TRX file the command writes. Workcard reads test counts and failing tests from it.",
        "unity": "`true`: the check takes the machine's Unity slot. Left out: decided from the command.",
        "when": "`generate` steps only: run the step when the card's scope or its changes match these globs.",
    },
    "Scope": {
        "paths": "Globs the card may change. Changes outside them are reverted.",
        "forbid": "Globs the card must not change, even inside `paths`. A run that changes one is blocked.",
    },
    "Budget": {
        "minutes": "Wall-clock minutes for the agent's session.",
        "tool_calls": "Tool calls the agent may make.",
        "tokens": "Tokens. Accepts `200k` and `1.5m`.",
        "files": "Files the run may change.",
    },
    "Requires": {
        "agent": "`any`, a vendor name or family such as `claude` or `codex`, or `human` for work a person does.",
        "agent_strict": "`true`: only the named agent, never a `[routing.substitute]` vendor.",
        "caps": "Capabilities the machine must have, such as `unity-6000`, `blender` or `gpu`.",
        "host": "Only these machines may claim the card: names or globs.",
        "exclude_vendors": "Never these vendors. `cloud` means every remote session.",
    },
    "Job": {
        "runner": "`shell`, `blender`, `unity`, or a runner a plug-in registers.",
        "args": "The runner's arguments (see [recipes and runners](recipes-and-runners.md)).",
    },
}
MODELS = (("TaskCard", "Card fields", None), ("Acceptance", "Checks", "acceptance"), ("Scope", "Scope", "scope"),
          ("Budget", "Budget", "budget"), ("Requires", "Requires", "requires"), ("Job", "Job", "job"))


# Some help texts in the parser still carry an `<org>` placeholder in the install URL. The pages name the real owner.
OWNER = "SteffenVetrhus"


def cell(text) -> str:
    return str(text).replace("<org>", OWNER).replace("|", "\\|").replace("\n", " ").strip()


def sentence(text: str) -> str:
    """Capitalise the first word unless it is an identifier, a path or a command (`owner/repo#n`, `work notify test: ...`)."""
    text = text.strip()
    first = text.split(" ", 1)[0] if text else ""
    if not first or not first.isalpha() or first in ("work", "workcard", "fm", "foreman"):
        return text
    return text[0].upper() + text[1:]


# -- commands ---------------------------------------------------------------------------------------------------------

def _subparsers(parser):
    return next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)


def _arguments(parser):
    return [a for a in parser._actions if not isinstance(a, (argparse._HelpAction, argparse._SubParsersAction,
                                                              argparse._VersionAction)) and a.help != argparse.SUPPRESS]


def _required(a) -> bool:
    """Whether an argument must be given, the same on every Python version: argparse marks a positional
    `nargs=REMAINDER` required on 3.11 and not on 3.12+, though it takes zero words on both."""
    if not a.option_strings and a.nargs in ("?", "*", argparse.REMAINDER):
        return False
    return bool(a.required)


def _synopsis(path: str, parser) -> str:
    """One usage line, built here and not by argparse so that it reads the same on every Python version."""
    parts = [path]
    acts = _arguments(parser)
    for a in [x for x in acts if x.option_strings] + [x for x in acts if not x.option_strings]:
        if a.option_strings:
            flag = a.option_strings[0] if a.option_strings[0].startswith("--") or len(a.option_strings) == 1 else a.option_strings[-1]
            if a.nargs == 0:
                text = flag
            else:
                n = a.nargs if isinstance(a.nargs, int) else 1
                text = flag + "".join(f" <{(a.metavar[i] if isinstance(a.metavar, tuple) else a.metavar or a.dest).lower()}>"
                                      for i in range(n))
            parts.append(text if _required(a) else f"[{text}]")
        else:
            name = f"<{(a.metavar or a.dest).lower()}>" if not a.choices else "{" + "|".join(map(str, a.choices)) + "}"
            if a.nargs == argparse.REMAINDER:
                name = f"[{name[1:-1]} ...]" if not a.choices else name
            parts.append(f"[{name}]" if a.nargs in ("?", "*") else name)
    return " ".join(parts)


def _arg_rows(path: str, parser, used: set) -> list[str]:
    rows = []
    for a in _arguments(parser):
        name = ", ".join(f"`{s}`" for s in a.option_strings) if a.option_strings else f"`{(a.metavar or a.dest).lower()}`"
        key = (path, a.option_strings[0] if a.option_strings and a.option_strings[0].startswith("--")
               else (a.option_strings[-1] if a.option_strings else a.dest))
        text = (a.help or "").strip()
        if not text:
            if key not in ARG_HELP:
                raise SystemExit(f"gen_docs: `{path}` argument `{key[1]}` has no help text: add it to ARG_HELP")
            text = ARG_HELP[key]
            used.add(key)
        elif key in ARG_HELP:
            raise SystemExit(f"gen_docs: `{path}` argument `{key[1]}` has help text in the parser now: remove it from ARG_HELP")
        text = sentence(text)
        if a.choices:
            text += (" " if text.endswith(".") else ". ") + "One of: " + ", ".join(f"`{c}`" for c in a.choices) + "."
        default = a.default
        shown = "" if default in (None, False, [], argparse.SUPPRESS) or a.nargs == 0 else f"`{default}`"
        if _required(a):
            shown = "required"
        rows.append(f"| {name} | {shown} | {cell(text)} |")
    return rows


def _command(path: str, parser, summary: str, level: int, used: set) -> list[str]:
    out = [f"{'#' * level} `{path}`", ""]
    if summary:
        out += [sentence(summary).rstrip(".") + ".", ""]
    subs = _subparsers(parser)
    if subs is not None:
        helps = {c.dest: c.help or "" for c in subs._choices_actions}
        for name, sp in subs.choices.items():
            out += _command(f"{path} {name}", sp, helps.get(name, ""), level + 1, used)
        return out
    out += [f"`{_synopsis(path, parser)}`", ""]
    rows = _arg_rows(path, parser, used)
    if rows:
        out += ["| Argument | Default | What it does |", "|---|---|---|"] + rows + [""]
    return out


def gen_cli() -> str:
    from workcard import cli
    parser = cli.build_parser()
    subs = _subparsers(parser)
    helps = {c.dest: c.help or "" for c in subs._choices_actions}
    groups = list(cli.COMMAND_GROUPS)
    rest = tuple(n for n in subs.choices if not any(n in names for _, names in groups))
    if rest:
        groups.append(("other", rest))
    used: set = set()
    out = ["## Global options", "", "These go before the command: `work --plain status`.", "",
           "| Option | What it does |", "|---|---|"]
    for a in parser._actions:
        if a.option_strings and not isinstance(a, argparse._HelpAction):
            text = (a.help or "").replace("%(prog)s", "work") if not isinstance(a, argparse._VersionAction) else "Print the version and exit"
            out.append(f"| {', '.join(f'`{s}`' for s in a.option_strings)} | {cell(sentence(text))}. |")
    out += ["", "## All commands", "", "| Command | What it does |", "|---|---|"]
    for _title, names in groups:
        for n in names:
            if n in subs.choices:
                out.append(f"| [`work {n}`](#work-{n}) | {cell(sentence(helps[n]))} |")
    out.append("")
    for title, names in groups:
        out += [f"## {title[0].upper() + title[1:]}", ""]
        for n in names:
            if n in subs.choices:
                out += _command(f"work {n}", subs.choices[n], helps[n], 3, used)
    stale = sorted(set(ARG_HELP) - used)
    if stale:
        raise SystemExit(f"gen_docs: ARG_HELP names arguments that no longer exist: {stale}")
    return "\n".join(out).rstrip() + "\n"


# -- card fields ------------------------------------------------------------------------------------------------------

def _type(ann) -> str:
    origin = typing.get_origin(ann)
    args = typing.get_args(ann)
    if origin in (typing.Union, types.UnionType):
        return " or ".join(_type(a) for a in args if a is not type(None))
    if origin is typing.Literal:
        return " \\| ".join(f"`{a}`" for a in args)
    if origin is list:
        inner = _type(args[0])
        return {"string": "list of strings", "integer": "list of card numbers"}.get(inner, f"list of {inner}s")
    if origin is dict:
        return "table"
    return {str: "string", int: "integer", float: "number", bool: "boolean", dict: "table"}.get(ann, getattr(ann, "__name__", str(ann)).lower())


def _default(info) -> str:
    from pydantic_core import PydanticUndefined
    from pydantic import BaseModel
    value = info.default_factory() if info.default_factory is not None else info.default
    if value is PydanticUndefined:
        return "required"
    if isinstance(value, BaseModel):
        return "see below"
    if value is None or value == [] or value == {}:
        return ""
    if isinstance(value, bool):
        return f"`{str(value).lower()}`"
    if isinstance(value, str):
        return f'`"{value}"`'
    if isinstance(value, float) and value == int(value):
        value = int(value)
    return f"`{value}`".replace("'", '"')


def gen_card() -> str:
    from workcard import taskspec
    out = []
    for model_name, title, yaml_key in MODELS:
        model = getattr(taskspec, model_name)
        doc = FIELD_HELP[model_name]
        missing, extra = sorted(set(model.model_fields) - set(doc)), sorted(set(doc) - set(model.model_fields))
        if missing or extra:
            raise SystemExit(f"gen_docs: FIELD_HELP[{model_name!r}] is out of step with the model: "
                             f"missing {missing}, no longer a field {extra}")
        out += [f"## {title}", ""]
        if yaml_key:
            out += [{"acceptance": "Each entry of `acceptance` and `generate`. A plain string is short for `{cmd: \"...\"}`. "
                                   "An entry needs one of `cmd`, `target` or `os`.",
                     "scope": "The `scope` table.", "budget": "The `budget` table.", "requires": "The `requires` table.",
                     "job": "The `job` table of a `type: job` card."}[yaml_key], ""]
        out += ["| Field | Type | Default | What it does |", "|---|---|---|---|"]
        for name, info in model.model_fields.items():
            kind = {"Acceptance": "list of checks", "Scope": "table", "Budget": "table", "Requires": "table",
                    "Job": "table"}.get(getattr(typing.get_args(info.annotation)[0] if typing.get_args(info.annotation) else info.annotation, "__name__", ""), None)
            if name in ("acceptance", "generate"):
                kind = "list of checks"
            if name in ("parent", "base_from", "corrects", "build_on", "fixes"):
                kind = "card number"
            out.append(f"| `{name}` | {kind or _type(info.annotation)} | {_default(info)} | {cell(doc[name])} |")
        out.append("")
        if yaml_key == "acceptance":
            out += ["A check and a generate step can read which card, branch and commit they run for from their "
                    "environment: `WORKCARD_CARD`, `WORKCARD_BRANCH`, `WORKCARD_TESTED_SHA` and the others in "
                    "[The card's context](environment-variables.md#the-cards-context). Not all of them are set in "
                    "the merge queue.", ""]
    out += ["## Default budgets by size", "",
            "`work task new` and the planner start from these. `work stats` shows what past runs really used.", "",
            "| Size | Minutes | Tool calls | Tokens | Files |", "|---|---|---|---|---|"]
    for size, b in taskspec.DEFAULT_BUDGETS.items():
        out.append(f"| `{size}` | {b['minutes']} | {b['tool_calls']} | {b['tokens']:,} | {b['files']} |")
    out += ["", "A card written without a `budget` gets the model's own defaults from the Budget table above, "
                "whatever its size."]
    return "\n".join(out).rstrip() + "\n"


# -- MCP tools --------------------------------------------------------------------------------------------------------

def gen_mcp() -> str:
    from workcard import mcp_server
    out = ["| Tool | What it does |", "|---|---|"]
    for name, desc, _ in mcp_server.TOOLS:
        out.append(f"| [`{name}`](#{name}) | {cell(desc.split('. ')[0].rstrip('.'))}. |")
    out.append("")
    for name, desc, schema in mcp_server.TOOLS:
        out += [f"### `{name}`", "", " ".join(desc.split()), ""]
        props, required = schema.get("properties") or {}, set(schema.get("required") or [])
        if not props:
            out += ["No parameters.", ""]
            continue
        out += ["| Parameter | Type | Required | Notes |", "|---|---|---|---|"]
        for p, spec in props.items():
            kind = spec.get("type", "")
            if kind == "array":
                kind = f"list of {(spec.get('items') or {}).get('type', 'value')}s"
            notes = spec.get("description", "")
            if spec.get("enum"):
                notes = (notes + " " if notes else "") + "One of: " + ", ".join(f"`{e}`" for e in spec["enum"]) + "."
            out.append(f"| `{p}` | {kind} | {'yes' if p in required else ''} | {cell(notes)} |")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


PAGES = (("docs/reference/cli.md", "commands", gen_cli), ("docs/reference/card.md", "card fields", gen_card),
         ("docs/reference/mcp-tools.md", "MCP tools", gen_mcp))


def render(path: Path, name: str, body: str) -> str:
    text = path.read_text(encoding="utf-8")
    begin = BEGIN.format(name=name)
    if begin not in text or END not in text:
        raise SystemExit(f"gen_docs: {path} has no `{begin}` ... `{END}` region")
    head, _, rest = text.partition(begin)
    _, _, tail = rest.partition(END)
    return f"{head}{begin}\n\n{body}\n{END}{tail}"


def main(argv=None) -> int:
    check = "--check" in (sys.argv[1:] if argv is None else argv)
    stale = []
    for rel, name, gen in PAGES:
        path = ROOT / rel
        new = render(path, name, gen())
        if new != path.read_text(encoding="utf-8"):
            stale.append(rel)
            if not check:
                path.write_text(new, encoding="utf-8")
    if check and stale:
        print("out of date: " + ", ".join(stale) + "\nrun: python tools/gen_docs.py", file=sys.stderr)
        return 1
    print(("up to date" if not stale else "rewrote " + ", ".join(stale)) if not check else "up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

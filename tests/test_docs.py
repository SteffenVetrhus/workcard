"""The documentation is checked against the code, so it cannot drift silently.

- The generated reference pages are current (tools/gen_docs.py --check).
- Every relative link and every #anchor in the Markdown files resolves.
- Every `work ...` line in a fenced bash block (and none with `fm`, the old name) parses with the real parser, and every `work <command> --flag` written
  inline names a command and flags that exist.
- The settings reference lists every key the code keeps a default for, with that default.
"""
import argparse
import importlib.util
import re
import shlex
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = ("workcard/templates", "docs/releases", "docs/design", ".venv", "build", "node_modules")


def _pages() -> list[Path]:
    out = []
    for p in sorted(ROOT.rglob("*.md")):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(SKIP_DIRS) or "/." in "/" + rel:
            continue
        out.append(p)
    return out


PAGES = _pages()
IDS = [p.relative_to(ROOT).as_posix() for p in PAGES]
FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")


def _blocks(text: str):
    """(language, lines) of every fenced block, and the text outside the fences."""
    blocks, prose, fence, lang, buf = [], [], None, "", []
    for line in text.split("\n"):
        m = FENCE.match(line.strip())
        if fence is None and m:
            fence, lang, buf = m.group(1), m.group(2).strip().lower(), []
        elif fence is not None and line.strip().startswith(fence) and line.strip().strip(fence[0]) == "":
            blocks.append((lang, buf))
            fence = None
        elif fence is not None:
            buf.append(line)
        else:
            prose.append(line)
    return blocks, "\n".join(prose)


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)           # a link keeps its text
    text = re.sub(r"[`*]", "", text).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    blocks, prose = _blocks(path.read_text(encoding="utf-8"))
    seen: dict[str, int] = {}
    out = set(re.findall(r"<a (?:name|id)=\"([^\"]+)\"", prose))
    for line in prose.split("\n"):
        m = re.match(r"#{1,6}\s+(.*?)\s*#*$", line)
        if not m:
            continue
        slug = _slug(m.group(1))
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    return out


def test_the_generated_reference_pages_are_current():
    spec = importlib.util.spec_from_file_location("gen_docs", ROOT / "tools" / "gen_docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["--check"]) == 0, "run: python tools/gen_docs.py"


@pytest.mark.parametrize("page", PAGES, ids=IDS)
def test_links_and_anchors_resolve(page):
    _, prose = _blocks(page.read_text(encoding="utf-8"))
    prose = re.sub(r"`[^`\n]*`", "", prose)                         # a link inside code is text
    bad = []
    for target in re.findall(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", prose):
        if re.match(r"[a-z][a-z0-9+.-]*:", target):                  # http:, https:, mailto:
            continue
        rel, _, frag = target.partition("#")
        dest = (page.parent / rel).resolve() if rel else page
        if not dest.exists():
            bad.append(f"{target}: no such file")
        elif frag and dest.suffix == ".md" and frag not in _anchors(dest):
            bad.append(f"{target}: no heading with that anchor")
    assert not bad, f"{page.relative_to(ROOT)}: " + "; ".join(bad)


def _parser_tree():
    from workcard.cli import build_parser
    root = build_parser()
    tree = {}

    def walk(parser, path):
        flags = {s for a in parser._actions for s in a.option_strings}
        subs = next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)
        tree[path] = flags
        for name, sp in (subs.choices.items() if subs else ()):
            walk(sp, path + (name,))
    walk(root, ())
    return root, tree


ROOT_PARSER, TREE = _parser_tree()
GLOBAL = TREE[()] | {"--help"}


# the one page that must name `fm` commands: a machine on the version before the rename has no `work` yet
OLD_COMMAND_PAGES = {"docs/how-to/update-workcard.md"}


def _fm_lines(page: Path):
    blocks, _ = _blocks(page.read_text(encoding="utf-8"))
    for lang, lines in blocks:
        if lang not in ("bash", "sh", "shell", "console"):
            continue
        for line in lines:
            line = re.sub(r"^\$\s+", "", line.strip())
            while re.match(r"[A-Z_][A-Z0-9_]*=\S+\s", line):         # FOREMAN_HOME=... work status
                line = line.split(None, 1)[1]
            if line.startswith(("work ", "workcard ", "fm ")):
                yield line


@pytest.mark.parametrize("page", PAGES, ids=IDS)
def test_every_fm_command_in_a_bash_block_parses(page, capsys):
    bad = []
    for line in _fm_lines(page):
        if line.startswith("fm "):
            bad.append(f"`{line}`: `fm` is the old name of the command; write `work`")
            continue
        try:
            words = shlex.split(line, comments=True)
        except ValueError as e:
            bad.append(f"`{line}`: {e}")
            continue
        for stop in ("|", "&&", "||", ";", ">", ">>", "2>&1"):
            if stop in words:
                words = words[:words.index(stop)]
        try:
            ROOT_PARSER.parse_args(words[1:])
        except SystemExit as e:
            if e.code not in (0, None):
                bad.append(f"`{line}`: {capsys.readouterr().err.strip().splitlines()[-1]}")
    assert not bad, f"{page.relative_to(ROOT)}: " + "; ".join(bad)


@pytest.mark.parametrize("page", PAGES, ids=IDS)
def test_inline_fm_commands_name_real_commands_and_flags(page):
    if page.relative_to(ROOT).as_posix() == "docs/reference/cli.md":
        return                                                      # generated from the parser itself
    _, prose = _blocks(page.read_text(encoding="utf-8"))
    bad = []
    if page.relative_to(ROOT).as_posix() not in OLD_COMMAND_PAGES:
        bad += [f"`{s}`: `fm` is the old name of the command; write `work`" for s in re.findall(r"`(fm [a-z][^`\n]*)`", prose)]
    for span in re.findall(r"`((?:work|workcard) [^`\n]+)`", prose):
        words = [w for w in re.split(r"[\s\[\]|{}]+", span)[1:] if w]
        path = ()
        for w in words:
            if w.startswith("-") or path + (w,) not in TREE:
                break
            path += (w,)
        first = next((w for w in words if not w.startswith("-")), "")
        if not path:
            if first and re.fullmatch(r"[a-z][a-z-]*", first):
                bad.append(f"`{span}`: no command `work {first}`")
            continue
        known = GLOBAL | TREE[path] | {f for p, fl in TREE.items() if p[:len(path)] == path for f in fl}
        for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", span):
            if flag not in known:
                bad.append(f"`{span}`: `work {' '.join(path)}` has no {flag}")
    assert not bad, f"{page.relative_to(ROOT)}: " + "; ".join(bad)


@pytest.mark.parametrize("page", PAGES, ids=IDS)
def test_no_placeholders_or_move_markers_are_left(page):
    text = page.read_text(encoding="utf-8")
    assert "<!-- moved from README.md" not in text, "a moved chunk was not rewritten"
    assert "<org>" not in text, "an unfilled <org> placeholder"


# -- the settings reference -------------------------------------------------------------------------------------------

CONFIG = ROOT / "docs" / "reference" / "configuration.md"


def _settings_tables() -> dict[str, dict[str, dict]]:
    """{section heading: {key: row}} from the tables of the settings reference."""
    out, section, header = {}, None, None
    for line in CONFIG.read_text(encoding="utf-8").split("\n"):
        m = re.match(r"#{2,4}\s+(.*)$", line)
        if m:
            section, header = m.group(1).strip().strip("`"), None
            continue
        if not line.startswith("|") or section is None:
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if header is None:
            header = [c.lower() for c in cells]
            continue
        if set(cells[0]) <= set("-: "):
            continue
        row = dict(zip(header, cells))
        for key in re.findall(r"`([^`]+)`", row.get("key", "")):
            out.setdefault(section, {})[key] = row
    return out


def _toml(cell: str):
    """The value in a Default cell, or `...` when the cell is not one TOML literal ("not set", prose)."""
    m = re.fullmatch(r"`(.*)`", cell.strip())
    if not m:
        return ...
    try:
        return tomllib.loads(f"v = {m.group(1)}")["v"]
    except tomllib.TOMLDecodeError:
        return ...


def _section(tables: dict, *names: str) -> dict:
    for name in names:
        for heading, rows in tables.items():
            if heading == name or heading.startswith(name + " ") or name in re.findall(r"\[+[^\]]+\]+|Top-level keys", heading):
                return rows
    return {}


def test_the_settings_reference_has_every_key_the_code_keeps_a_default_for():
    from workcard import affected, flow, mergeq, notify, taskspec
    from workcard.config import Config, SCALARS
    tables = _settings_tables()
    assert tables, "docs/reference/configuration.md has no settings tables"
    problems = []

    def expect(section_names, key, default=...):
        rows = _section(tables, *section_names)
        if key not in rows:
            problems.append(f"{section_names[0]}: `{key}` is not documented")
            return
        if default is ...:
            return
        shown = _toml(rows[key].get("default", ""))
        if default is None:
            if shown is not ...:
                problems.append(f"{section_names[0]} `{key}`: the code has no default, the page says {shown!r}")
        elif shown != default:
            problems.append(f"{section_names[0]} `{key}`: the code's default is {default!r}, the page says "
                            f"{rows[key].get('default', '')!r}")

    cfg = Config(home=Path("."))
    tabled = ("defaults", "milestones", "schedules", "notify", "unity", "forecast", "groups", "teams", "studio", "merge",
              "update", "planner", "reviews", "billing", "standing", "budgets", "routing", "tests", "cards", "limits",
              "tools", "daily_tokens", "monthly_usd", "flow")
    for key in SCALARS:
        if key in tabled:
            continue                                               # a table of its own, checked by section below
        value = getattr(cfg, key)
        if key == "host":
            expect(("Top-level keys",), key)                        # default: the machine's hostname
        else:
            expect(("Top-level keys",), key, value if value not in ("", [], {}) else None)
    for key, value in cfg.slots.items():
        expect(("[slots]",), key, value)
    for key, value in mergeq.DEFAULTS.items():
        expect(("[merge]",), key, value if value not in (None, []) else None)
    for key, value in flow.DEFAULTS.items():
        expect(("[flow]",), key, value)
    for key in taskspec.CARDS_KEYS:
        expect(("[cards]",), key)
    for key in affected.KEYS:
        expect(("[tests]",), key)
    for key in affected.SELECT_KEYS:
        expect(("[[tests.select]]", "[tests]"), key)
    expect(("[notify]",), "worker_silent_minutes", notify.SILENT_DEFAULT_MINUTES)
    expect(("[forecast]",), "hours_per_day", cfg.forecast["hours_per_day"])
    expect(("[artifacts]",), "store", cfg.artifacts["store"])
    assert not problems, "docs/reference/configuration.md: " + "; ".join(problems)


def test_the_settings_reference_marks_reloadable_tables_correctly():
    from workcard.config import RELOADABLE, SCALARS
    tables = _settings_tables()
    top = _section(tables, "Top-level keys")
    wrong = []
    for key in SCALARS:
        if key not in top:
            continue
        reload_ = top[key].get("reload", "").lower()
        if reload_ in ("n/a", ""):
            continue
        if (key in RELOADABLE) != reload_.startswith("yes"):
            wrong.append(f"`{key}`: the page says {reload_!r}, config.RELOADABLE says {'yes' if key in RELOADABLE else 'restart'}")
    assert not wrong, "docs/reference/configuration.md, top-level keys: " + "; ".join(wrong)

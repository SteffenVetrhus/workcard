"""Presets: packaged ways of running Workcard, laid over the settings you already have (`work studio apply --preset`).

A preset is never a second mode: it only writes ordinary team.toml keys, the ones `work team edit` could write by
hand, and the same code reads them. A preset file (workcard/presets/<name>.toml) holds:

    [preset]
    summary = "one line for `work studio preset list`"
    remove = ["director_agent"]          # [studio] keys taken out
    [studio]                             # [studio] keys set
    [studio_defaults]                    # [studio] keys set only where team.toml has none
    [team]                               # keys set on every existing [teams.<id>]
    [team_defaults]                      # keys set on every existing team that has none
    [team_at_least]                      # accept = "medium": raised to this level where it is lower, never lowered
    [new_team]                           # the team a team.toml without any gets: `id`, and its keys
    [reviews_defaults.<role>]            # [reviews.<role>] keys set only where team.toml has none

`$builder` and `$reviewer` in the last two stand for vendors of this team.toml (for_vendors).

The overlay edits team.toml line by line, so your comments and every other table stay as they are. It never removes a
team, adds one only where there is none ([new_team]), and never touches a team's title, mission, lanes, paths, skills
or owners: a preset never names people. The result is parsed again and compared with what was meant; anything that did not land is refused.
"""
from __future__ import annotations

import re
import tomllib
from importlib import resources

SECTIONS = ("studio", "studio_defaults", "team", "team_defaults", "team_at_least", "new_team", "reviews_defaults")
LEVELS = ("none", "low", "medium", "high")                 # studio.ACCEPT_LEVELS, the only key team_at_least takes
NEVER = ("title", "mission", "lanes", "paths", "skills", "owners", "high_risk")   # what a preset may not set on a team


def _folder():
    return resources.files("workcard").joinpath("presets")


def available() -> dict[str, str]:
    """{name: summary} of the packaged presets."""
    out = {}
    for f in sorted(_folder().iterdir(), key=lambda f: f.name):
        if f.name.endswith(".toml"):
            name = f.name[:-5]
            out[name] = summary(load(name))
    return out


def text(name: str) -> str:
    f = _folder().joinpath(f"{name}.toml")
    if not re.fullmatch(r"[a-z0-9-]+", name or "") or not f.is_file():
        raise KeyError(f"no preset {name!r}: the presets are {', '.join(available()) or 'none'}")
    return f.read_text(encoding="utf-8")


def load(name: str) -> dict:
    data = tomllib.loads(text(name))
    bad = [k for k in data if k not in ("preset", *SECTIONS)]
    for sec in ("team", "team_defaults"):
        bad += [f"{sec}.{k}" for k in data.get(sec) or {} if k in NEVER]
    bad += [f"team_at_least.{k}" for k, v in (data.get("team_at_least") or {}).items() if k != "accept" or v not in LEVELS]
    if data.get("new_team") is not None and not _BARE.match(str(data["new_team"].get("id") or "")):
        bad.append("new_team.id")
    bad += ["new_team.owners"] if "owners" in (data.get("new_team") or {}) else []
    if bad:
        raise KeyError(f"preset {name!r} is malformed: {', '.join(bad)}")
    data.setdefault("preset", {})["name"] = name
    return data


def summary(preset: dict) -> str:
    return str((preset.get("preset") or {}).get("summary") or "")


def for_vendors(preset: dict, vendors: list[str], adapters: dict | None = None) -> dict:
    """The preset with `$builder` and `$reviewer` replaced: the first vendor, and the first one after it of another kind
    that runs on the machine itself (a cloud session costs money nobody agreed to here); the builder when there is none."""
    def kind(v: str) -> str:
        return str(((adapters or {}).get(v) or {}).get("kind") or v)
    builder = (vendors or ["claude"])[0]
    reviewer = next((v for v in vendors or [] if kind(v) not in (kind(builder), "cloud", "managed")), builder)

    def put(x):
        if isinstance(x, dict):
            return {k: put(v) for k, v in x.items()}
        return {"$builder": builder, "$reviewer": reviewer}.get(x, x) if isinstance(x, str) else x
    return {k: put(v) if k in ("new_team", "reviews_defaults") else v for k, v in preset.items()}


def _new_team(data: dict, preset: dict) -> tuple[str, dict] | None:
    """(id, keys) of the team the preset adds to this team.toml, or None. ValueError when it has other teams already."""
    spec = dict(preset.get("new_team") or {})
    if not spec:
        return None
    tid, have = spec.pop("id"), list(data.get("teams") or {})
    if have and tid not in have:
        raise ValueError(f"this preset is for a team.toml without teams, and yours has {', '.join(have)}. To see what the lead "
                         f"of one would accept before you let it: work team set teams.{have[0]}.trial true")
    return None if have else (tid, spec)


# -- the overlay -----------------------------------------------------------------------------------------------------
def _render(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(value, list):
        return "[" + ", ".join(_render(v) for v in value) + "]"
    raise ValueError(f"a preset value must be a string, number, boolean or list, not {value!r}")


def _header(line: str) -> str | None:
    """The table name of a `[table]` header line (not `[[array]]`), dotted parts unquoted; None otherwise."""
    m = re.match(r"^\s*\[(?!\[)\s*([^\]]+?)\s*\]\s*(#.*)?$", line)
    if not m:
        return None
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'|([A-Za-z0-9_-]+)', m.group(1))
    return ".".join(a or b or c for a, b, c in parts)


def _depth(line: str) -> int:
    """Open brackets minus closed ones outside strings and comments: > 0 means the value goes on."""
    depth, quote, i = 0, None, 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        i += 1
    return depth


def _span(lines: list[str], table: str) -> tuple[int, int] | None:
    """(first body line, end) of a table: from after its header to the next header."""
    start = None
    for i, line in enumerate(lines):
        h = _header(line) if not line.lstrip().startswith("[[") else "[["
        if start is None:
            if h == table:
                start = i + 1
        elif h is not None:
            return start, i
    return (start, len(lines)) if start is not None else None


def _find_key(lines: list[str], lo: int, hi: int, key: str) -> tuple[int, int] | None:
    """(first line, one past the last line) of `key = ...` inside lines[lo:hi], multi-line arrays included."""
    pat = re.compile(rf'^\s*("{re.escape(key)}"|{re.escape(key)})\s*=')
    i = lo
    while i < hi:
        if pat.match(lines[i]):
            j, depth = i, _depth(lines[i].split("=", 1)[1])
            while depth > 0 and j + 1 < hi:
                j += 1
                depth += _depth(lines[j])
            return i, j + 1
        i += 1
    return None


def _set(lines: list[str], table: str, key: str, value, tag: str, only_missing: bool = False) -> list[str]:
    span = _span(lines, table)
    if span is None:
        while lines and not lines[-1].strip():
            lines.pop()
        return lines + ["", f"[{table}]", f"{key} = {_render(value)}   # {tag}"]
    lo, hi = span
    found = _find_key(lines, lo, hi, key)
    if found:
        if only_missing:
            return lines
        a, b = found
        return lines[:a] + [f"{key} = {_render(value)}   # {tag}"] + lines[b:]
    last = lo
    for i in range(lo, hi):                       # after the table's last key, before trailing comments and blanks
        if lines[i].strip() and not lines[i].lstrip().startswith("#"):
            last = i + 1
    while last < hi and last > lo and _depth("".join(lines[lo:last])) > 0:
        last += 1
    return lines[:last] + [f"{key} = {_render(value)}   # {tag}"] + lines[last:]


def _remove(lines: list[str], table: str, key: str) -> list[str]:
    span = _span(lines, table)
    found = _find_key(lines, *span, key) if span else None
    return lines[:found[0]] + lines[found[1]:] if found else lines


def _team_header(tid: str) -> str:
    return f"teams.{tid}"


def overlay(current: str, preset: dict) -> str:
    """team.toml text `current` with the preset laid over it. Raises ValueError when the result would not say what
    the preset means (a hand-made layout the line editor cannot follow)."""
    data = tomllib.loads(current or "")
    tag = f"preset {(preset.get('preset') or {}).get('name') or ''}".strip()
    lines = (current or "").replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    st = data.get("studio") if isinstance(data.get("studio"), dict) else {}
    for key in (preset.get("preset") or {}).get("remove") or []:
        lines = _remove(lines, "studio", key)
    for key, value in (preset.get("studio") or {}).items():
        lines = _set(lines, "studio", key, value, tag)
    for key, value in (preset.get("studio_defaults") or {}).items():
        if key not in st:
            lines = _set(lines, "studio", key, value, tag)
    for tid, team in (data.get("teams") or {}).items():
        if not isinstance(team, dict):
            continue
        for key, value in (preset.get("team") or {}).items():
            lines = _set(lines, _team_header(tid), key, value, tag)
        for key, value in (preset.get("team_defaults") or {}).items():
            if key not in team:
                lines = _set(lines, _team_header(tid), key, value, tag)
        for key, value in (preset.get("team_at_least") or {}).items():
            if _rank(team.get(key)) < _rank(value):
                lines = _set(lines, _team_header(tid), key, value, tag)
    added = _new_team(data, preset)
    if added:
        for key, value in added[1].items():
            lines = _set(lines, _team_header(added[0]), key, value, tag)
    for role, keys in (preset.get("reviews_defaults") or {}).items():
        if role not in (data.get("reviews") or {}):
            for key, value in keys.items():
                lines = _set(lines, f"reviews.{role}", key, value, tag)
    out = "\n".join(lines).rstrip("\n") + "\n"
    try:
        parsed = tomllib.loads(out)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"the preset could not be laid over team.toml cleanly ({e}); apply it by hand with "
                         "work team edit")
    _prove(data, parsed, preset)
    return out


def _rank(level) -> int:
    level = str(level or "none").lower()
    return LEVELS.index(level) if level in LEVELS else 0


def _prove(before: dict, after: dict, preset: dict) -> None:
    st, st0 = after.get("studio") or {}, before.get("studio") or {}
    wrong = [f"[studio] {k}" for k in (preset.get("preset") or {}).get("remove") or []
             if k in st and k not in (preset.get("studio") or {})]
    wrong += [f"[studio] {k}" for k, v in (preset.get("studio") or {}).items() if st.get(k) != v]
    wrong += [f"[studio] {k}" for k, v in (preset.get("studio_defaults") or {}).items()
              if st.get(k) != (st0[k] if k in st0 else v)]
    t0, t1 = before.get("teams") or {}, after.get("teams") or {}
    added = _new_team(before, preset)
    if added:
        t0 = {added[0]: added[1]}
        if t1 != t0:
            wrong.append(f"[teams.{added[0]}]")
    if set(t0) != set(t1):
        wrong.append("the list of teams")
    for tid, team in t1.items():
        was = t0.get(tid) or {}
        wrong += [f"[teams.{tid}] {k}" for k, v in (preset.get("team") or {}).items() if team.get(k) != v]
        wrong += [f"[teams.{tid}] {k}" for k, v in (preset.get("team_defaults") or {}).items()
                  if team.get(k) != (was[k] if k in was else v)]
        wrong += [f"[teams.{tid}] {k}" for k, v in (preset.get("team_at_least") or {}).items()
                  if _rank(team.get(k)) != max(_rank(was.get(k)), _rank(v))]
        wrong += [f"[teams.{tid}] {k}" for k in NEVER if team.get(k) != was.get(k)]
    rest0 = {k: v for k, v in before.items() if k not in ("studio", "teams")}
    if preset.get("reviews_defaults"):
        rest0["reviews"] = {**preset["reviews_defaults"], **(before.get("reviews") or {})}
    rest1 = {k: v for k, v in after.items() if k not in ("studio", "teams")}
    if rest0 != rest1:
        wrong.append("tables outside [studio] and [teams.*]")
    if wrong:
        raise ValueError("the preset could not be laid over team.toml cleanly (" + ", ".join(wrong)
                         + "); apply it by hand with work team edit")


def changes(before: dict, after: dict) -> list[str]:
    """What the overlay changes, one line per key: `[teams.engine] accept: "high" -> "none"`."""
    out = []

    def diff(where: str, a: dict, b: dict):
        for k in list(a) + [k for k in b if k not in a]:
            if isinstance(a.get(k), dict) or isinstance(b.get(k), dict):
                continue
            if a.get(k) != b.get(k):
                old = _render(a[k]) if k in a else "(not set)"
                new = _render(b[k]) if k in b else "(removed)"
                out.append(f"{where} {k}: {old} -> {new}")
    diff("[studio]", before.get("studio") or {}, after.get("studio") or {})
    for tid in after.get("teams") or {}:
        diff(f"[teams.{tid}]", (before.get("teams") or {}).get(tid) or {}, (after.get("teams") or {})[tid] or {})
    for role, rc in (after.get("reviews") or {}).items():
        if isinstance(rc, dict):
            diff(f"[reviews.{role}]", (before.get("reviews") or {}).get(role) or {}, rc)
    return out


def need_owners(data: dict) -> list[str]:
    """Teams on which no agent accepts and no person is named: their cards wait for the director."""
    out = []
    for tid, t in (data.get("teams") or {}).items():
        if not isinstance(t, dict):
            continue
        lead_accepts = bool(t.get("lead")) and str(t.get("accept", "none")).lower() != "none"
        if not lead_accepts and not t.get("owners"):
            out.append(tid)
    return out


# -- one key at a time (`work team set SECTION.KEY VALUE`, `work team get SECTION.KEY`; issue 72, 2026-11-27) -----------
# `work team edit` only opens an editor, so scripts pointed EDITOR at a wrapper. `set` writes one key with the same line
# editor as the overlay above (comments and layout stay), re-parses the file and proves that exactly that key changed;
# anything it cannot place safely is refused, never guessed.
# 2026-11-28: a key outside every table (`work team set prefer '["codex", "claude"]'`) was refused as "not SECTION.KEY",
# so changing the vendor order still needed the editor. A path of one name is now a top-level key.
_BARE = re.compile(r"^[A-Za-z0-9_-]+$")


def split_path(path: str) -> tuple[str, str]:
    """("teams.engine", "accept") for "teams.engine.accept", and ("", "prefer") for the top-level key "prefer".
    Bare parts only: a quoted or empty part is refused."""
    parts = (path or "").strip().split(".")
    if not all(_BARE.match(p) for p in parts):
        raise ValueError(f"{path!r} is not KEY or SECTION.KEY (bare names joined by dots, e.g. prefer, "
                         "studio.lead_amends or teams.engine.accept)")
    return ".".join(parts[:-1]), parts[-1]


def parse_value(text: str):
    """VALUE as TOML: "propose" (with the quotes), 2, true, ["a", "b"], { a = 1 }. A bare word is refused: it would be
    a guess whether a string was meant."""
    text = (text or "").strip()
    if not text or "\n" in text or "\r" in text:
        raise ValueError("VALUE must be one line of TOML")
    try:
        got = tomllib.loads(f"v = {text}")
    except tomllib.TOMLDecodeError:
        raise ValueError(f"{text!r} is not a TOML value; a string needs its quotes, e.g. '\"{text}\"'")
    if list(got) != ["v"]:
        raise ValueError(f"{text!r} is not one TOML value")
    return got["v"]


def get_value(data: dict, path: str):
    """The value at KEY or SECTION.KEY in parsed team.toml; KeyError when it is not set."""
    table, key = split_path(path)
    cur = data
    for part in (table.split(".") if table else []) + [key]:
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(path)
        cur = cur[part]
    return cur


def render_value(value) -> str:
    """A parsed value as one line of TOML."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k if _BARE.match(k) else _render(k)} = {render_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(render_value(v) for v in value) + "]"
    if hasattr(value, "isoformat") and not isinstance(value, (str, bool, int, float)):
        return value.isoformat()
    return _render(value)


def _comment_at(line: str) -> int | None:
    """Where a `# comment` starts on the line, outside strings, or None."""
    quote, i = None, 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return i
        i += 1
    return None


def _with_path(data: dict, table: str, key: str, value) -> dict:
    import copy
    out = copy.deepcopy(data)
    cur = out
    for part in table.split(".") if table else []:
        cur = cur.setdefault(part, {})
        if not isinstance(cur, dict):
            raise ValueError(f"[{table}] is not a table in team.toml")
    cur[key] = value
    return out


def set_value(current: str, path: str, value_text: str) -> str:
    """team.toml text `current` with SECTION.KEY, or the top-level KEY, set to VALUE (TOML text, written as given). An
    existing key keeps its place and its trailing comment; a new key goes after the last key of its table (a top-level
    one above the first table header), and a missing table is added at the end. Raises ValueError when the edit cannot
    be placed safely or would change anything else."""
    table, key = split_path(path)
    return set_key(current, table, key, value_text)


def _top_level(lines: list[str]) -> tuple[int, int]:
    """(0, end) of the keys above the first `[table]` or `[[array]]` header: the top level of the file."""
    for i, line in enumerate(lines):
        if _header(line) is not None or line.lstrip().startswith("[["):
            return 0, i
    return 0, len(lines)


def set_key(current: str, table: str, key: str, value_text: str, file: str = "team.toml",
            by_hand: str = "work team edit") -> str:
    """set_value with the table and the key given apart, for a key that is not a bare name (`[tools] "blender-4.2"`)
    and for the top level (`table` ""), where a new key goes after the last top-level key, above the first table
    header. `work setup` edits worker.toml with it (`file`, `by_hand`: what the refusals name)."""
    path = f"{table}.{key}" if table else key
    value = parse_value(value_text)
    text = value_text.strip()
    before = tomllib.loads(current or "")
    lines = (current or "").replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    span = _span(lines, table) if table else _top_level(lines)
    line = f"{key if _BARE.match(key) else _render(key)} = {text}"
    if span is None:
        cur = before
        for part in table.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is not None:
            raise ValueError(f"[{table}] is written without its own [{table}] header (dotted keys or an inline "
                             f"table): set this key with {by_hand}")
        while lines and not lines[-1].strip():
            lines.pop()
        lines = lines + ["", f"[{table}]", line]
    else:
        lo, hi = span
        found = _find_key(lines, lo, hi, key)
        if found:
            a, b = found
            block = lines[a:b]
            if b - a > 1 and any(_comment_at(x) is not None for x in block):
                raise ValueError(f"{path} spans {b - a} lines with comments inside: set it with {by_hand}")
            first = block[0]
            indent, tail = first[:len(first) - len(first.lstrip())], ""
            if b - a == 1:                             # keep the line's own `# comment`, and the spaces before it
                eq = first.index("=") + 1
                at = _comment_at(first[eq:])
                if at is not None:
                    head = first[:eq + at]
                    tail = head[len(head.rstrip()):] + first[eq + at:]
            lines = lines[:a] + [indent + line + tail] + lines[b:]
        else:
            if not table and key in before:            # set, but by no `key = ...` line above the tables
                raise ValueError(f"{key} is a table in {file} ([{key}], [[{key}]] or {key}.NAME lines): name one key "
                                 f"inside it, as {key}.KEY, or change the table with {by_hand}")
            last = lo
            for i in range(lo, hi):
                if lines[i].strip() and not lines[i].lstrip().startswith("#"):
                    last = i + 1
            while last < hi and last > lo and _depth("".join(lines[lo:last])) > 0:
                last += 1
            if not table and last == lo:               # no top-level key yet: above the first header and its comment
                last = hi
                while last > lo and lines[last - 1].lstrip().startswith("#"):
                    last -= 1
                lines = lines[:last] + [line] + ([""] if last < len(lines) else []) + lines[last:]
            else:
                lines = lines[:last] + [line] + lines[last:]
    out = "\n".join(lines).rstrip("\n") + "\n"
    try:
        after = tomllib.loads(out)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path} could not be placed in {file} cleanly ({e}): set it with {by_hand}")
    if after != _with_path(before, table, key, value):
        raise ValueError(f"setting {path} would change more than that key in {file}: set it with {by_hand}")
    return out

"""Suspect hosts: a machine whose checks fail where other machines pass the same check on the same code (Workcard #68).

2026-11-27: on one host every filtered `dotnet test` check exited 1 although the same commits passed on the other host.
It failed five cards' builds and pre-flights before anyone noticed, and each failure looked like the card's fault.

Evidence. Every check a machine runs on a known tree is a record in the control repo,
`hostchecks/<tree>/<host>-<run id>.json` = {host, key, run_id, sha, tree, kind, at, results: [{cmd, ok, cap}]}. The tree
(`git rev-parse <commit>^{tree}`) is the code itself, so the merge queue's merge commit of an accepted card whose base did
not move counts as the same code as the card's verified commit: the merge queue re-running a card's checks on the merged
result is the commonest second opinion. A build's and a pre-flight's records ride in the push that submits the run (no
extra commit); the merge queue writes one only when a check failed there, when another host's failure on that tree is
already on record, or when this host is suspect (a pass may clear it). Only `passed`, `no_new_failures` and `flaky`
(passes) and `failed` count; a timeout, a stop or an unrun check says nothing about the machine.

A disagreement: host A failed command C on tree T, and another host passed C on T. Each one is a strike against A for C's
capability (`check_cap`: `dotnet test` -> dotnet, `powershell` -> os-windows, `pytest`/`python` -> python, ...).

Threshold (conservative on purpose: one flaky test must not bench a machine): A is *marked* suspect for a capability once
its strikes name at least SUSPECT_CARDS different cards within SUSPECT_WINDOW_H hours. Strikes are kept on the record
below the threshold, so `work doctor` can show them, but they change nothing.

While marked, A is offered no card that needs that capability (its `requires.caps`, or the program of one of its checks
or generate steps); every other card runs there as before. The mark lives in `hostchecks/suspects.json`
({host: {cap: {host, cap, strikes: [...], marked_at}}}), is shown by `work doctor` and in A's heartbeat (`suspect`), and
clears itself when A next passes a check of that capability whose program and subcommand (`dotnet test`) match a
struck command, with no check of that capability failing in the same run; or a person clears it with
`work doctor --clear-suspect HOST[:CAP]`. While marked, A takes no card with that capability, so the usual clearing pass
comes from A's merge queue (it re-runs accepted cards' checks) or from a person after fixing the machine.
"""
from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

from .util import iso, now, parse_iso, read_json, write_json

DIR = "hostchecks"
MARKS = f"{DIR}/suspects.json"
SUSPECT_CARDS = 2           # different cards with a disagreement before a host is marked
SUSPECT_WINDOW_H = 72       # ... within this many hours
PASS = ("passed", "no_new_failures", "flaky")
FAIL = ("failed",)
_ALIASES = {"python3": "python", "py": "python", "pytest": "python", "node": "node", "npm": "node", "npx": "node"}


def program(cmd: str) -> str:
    """The program a check starts, lower case, without its folder or `.exe` ("" for an empty command)."""
    text = (cmd or "").strip()
    first = text[1:].split(text[0], 1)[0] if text[:1] in ('"', "'") else (text.split() or [""])[0]
    return Path(first.replace("\\", "/")).name.lower().removesuffix(".exe")


def check_cap(cmd: str, unity: bool = False) -> str | None:
    """The capability a check exercises: what Worker.implied_caps names (dotnet, docker, pwsh, os-windows, make, unity),
    else the program itself for the common runners (python, node, git), else None."""
    from .worker import Worker
    if unity:
        return "unity"
    prog = program(cmd)
    if not prog:
        return None
    if prog in Worker.IMPLIED_CAPS:
        return Worker.IMPLIED_CAPS[prog]
    if prog.endswith(".ps1"):
        return "pwsh"
    return _ALIASES.get(prog, prog if re.fullmatch(r"[a-z][a-z0-9_.-]{0,30}", prog) else None)


def verb(cmd: str) -> str:
    """'dotnet test' for `dotnet test server --filter X`: the program and its first word that is not an option."""
    words = (cmd or "").split()
    rest = next((x.lower() for x in words[1:] if not x.startswith("-")), "")
    return f"{program(cmd)} {rest}".strip()


def _slug(host: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", str(host).strip().lower()).strip("-") or "host"


def entry(host: str, key: str, run_id: str, sha: str, tree: str, stages: list[dict], kind: str,
          unity_cmds: set | None = None) -> tuple[str, dict] | None:
    """(control-repo path, record) for the conclusive checks of one run on one tree, or None when there are none."""
    results = []
    for st in stages or []:
        # `status == "skipped"` is the merge queue's stage for a check it did not run (mergeq._check). The stage's
        # `skipped` field is something else: the number of skipped tests in the check's report, and such a check ran.
        if st.get("phase") == "generate" or st.get("status") == "skipped":
            continue
        if st.get("timed_out") or st.get("stopped"):
            continue                                      # the verifier records both as `failed`; neither says anything
        status = st.get("status")
        if status not in PASS + FAIL or not st.get("cmd"):
            continue
        results.append({"cmd": st["cmd"], "ok": status in PASS,
                        "cap": check_cap(st["cmd"], st["cmd"] in (unity_cmds or set()))})
    if not results or not tree:
        return None
    rel = f"{DIR}/{tree}/{_slug(host)}-{_slug(run_id)}.json"
    return rel, {"host": host, "key": key, "run_id": run_id, "sha": sha, "tree": tree, "kind": kind, "at": iso(),
                 "results": results}


def _entries(root: Path, tree: str) -> list[dict]:
    folder = Path(root) / DIR / tree
    out = []
    for f in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        rec = read_json(f)
        if isinstance(rec, dict) and rec.get("host"):
            out.append(rec)
    return out


def marks(root: Path) -> dict:
    data = read_json(Path(root) / MARKS)
    return data if isinstance(data, dict) else {}


def marked(root: Path, host: str) -> dict:
    """{cap: mark} for the capabilities `host` is marked suspect for (the threshold reached), from this clone."""
    mine = marks(root).get(str(host).lower()) or {}
    return {cap: m for cap, m in mine.items() if isinstance(m, dict) and m.get("marked_at")}


def _judge(data: dict, entries: list[dict], new_rels: set, at) -> dict:
    """The marks after one tree's records: strikes from every disagreement on it, then clears from the new records."""
    out = {h: {c: dict(m, strikes=list(m.get("strikes") or [])) for c, m in caps.items()} for h, caps in data.items()}
    by_cmd: dict[str, dict[str, list]] = {}
    names = {str(e["host"]).lower(): str(e["host"]) for e in entries}
    for e in entries:
        for r in e.get("results") or []:
            by_cmd.setdefault(r["cmd"], {}).setdefault(str(e["host"]).lower(), []).append((bool(r["ok"]), e, r))
    for cmd, hosts in by_cmd.items():
        passed = {h for h, rs in hosts.items() if any(ok for ok, _, _ in rs)}
        for h, rs in hosts.items():
            others = sorted(passed - {h})
            fails = [(e, r) for ok, e, r in rs if not ok]
            if not others or not fails or not fails[0][1].get("cap"):
                continue
            e, r = fails[0]
            m = out.setdefault(h, {}).setdefault(r["cap"], {"host": e["host"], "cap": r["cap"], "strikes": []})
            if m.get("cleared_at") and _when(e.get("at")) <= _when(m["cleared_at"]):
                continue                                  # a failure from before the mark was cleared stays forgiven
            if any(s.get("tree") == e["tree"] and s.get("cmd") == cmd for s in m["strikes"]):
                continue
            m["strikes"] = (m["strikes"] + [{"key": e.get("key"), "cmd": cmd, "tree": e["tree"], "sha": e.get("sha"),
                                             "failed_at": e.get("at"), "passed_on": [names[x] for x in others],
                                             "at": iso(at)}])[-20:]
    cutoff = at - timedelta(hours=SUSPECT_WINDOW_H)
    for _h, caps in out.items():
        for _cap, m in caps.items():
            recent = {s.get("key") for s in m["strikes"] if _when(s.get("at")) >= cutoff}
            if not m.get("marked_at") and len(recent) >= SUSPECT_CARDS:
                m["marked_at"] = iso(at)
    for e in entries:                                     # a pass on the suspect host itself clears its mark
        if e.get("_rel") not in new_rels:
            continue
        h = str(e["host"]).lower()
        for cap in list((out.get(h) or {}).keys()):
            results = [r for r in e.get("results") or [] if r.get("cap") == cap]
            verbs = {verb(s.get("cmd", "")) for s in out[h][cap]["strikes"]}
            if results and all(r["ok"] for r in results) and any(verb(r["cmd"]) in verbs for r in results):
                out[h][cap] = _cleared(out[h][cap], at, f"passed `{results[0]['cmd'][:120]}` here ({e.get('key')})")
    return out


def _cleared(m: dict, at, why: str) -> dict:
    """A mark after it cleared: no strikes, and the time, so the failures before it are never counted again."""
    return {"host": m.get("host"), "cap": m.get("cap"), "strikes": [], "cleared_at": iso(at), "cleared": why}


def _when(text):
    try:
        return parse_iso(text)
    except Exception:
        return now() - timedelta(days=3650)


def _with_rels(root: Path, tree: str) -> list[dict]:
    out = []
    folder = Path(root) / DIR / tree
    for f in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        rec = read_json(f)
        if isinstance(rec, dict) and rec.get("host"):
            rec["_rel"] = f"{DIR}/{tree}/{f.name}"
            out.append(rec)
    return out


def would_change(root: Path, tree: str, new_rels, at=None) -> bool:
    """Whether judge() would change the marks, read from `root` without writing anything (a clone outside a
    transaction must stay clean)."""
    before = marks(root)
    return _judge(before, _with_rels(root, tree), set(new_rels or ()), at or now()) != before


def judge(root: Path, tree: str, new_rels, at=None) -> bool:
    """Update hostchecks/suspects.json for one tree in `root` (inside a transaction). True when the marks changed."""
    before = marks(root)
    after = _judge(before, _with_rels(root, tree), set(new_rels or ()), at or now())
    if after == before:
        return False
    write_json(Path(root) / MARKS, after)
    return True


def worth_recording(root: Path, host: str, rel: str, data: dict) -> bool:
    """For a writer that would add a commit (the merge queue): only a failure, a tree where another host failed one of
    the same commands, or a pass on a host that has strikes for one of these capabilities is worth one."""
    if any(not r["ok"] for r in data["results"]):
        return True
    cmds = {r["cmd"] for r in data["results"]}
    if any(str(e["host"]).lower() != str(host).lower() and any(not r["ok"] and r["cmd"] in cmds for r in e.get("results") or [])
           for e in _entries(root, data["tree"])):
        return True
    mine = marks(root).get(str(host).lower()) or {}
    return any((mine.get(r.get("cap")) or {}).get("strikes") for r in data["results"])


def clear(root: Path, host: str, cap: str | None = None, by: str = "") -> list[str]:
    """Clear the mark (and strikes) of `host` for `cap`, or for every capability, as a person does. Returns what was
    cleared ([]: nothing to clear)."""
    data = marks(root)
    caps = data.get(str(host).lower()) or {}
    gone = [c for c, m in caps.items() if (cap is None or c == cap) and (m.get("strikes") or m.get("marked_at"))]
    for c in gone:
        caps[c] = _cleared(caps[c], now(), f"cleared by {by or 'a person'} (work doctor --clear-suspect)")
    if gone:
        write_json(Path(root) / MARKS, data)
    return gone


def describe(m: dict) -> str:
    """'dotnet: `dotnet test server --filter X` failed on #5, #7 where LAP passed the same code (marked 2026-11-27T...)'"""
    strikes = m.get("strikes") or []
    cards = ", ".join(dict.fromkeys("#" + str(s.get("key", "?")).rpartition("#")[2] for s in strikes))
    others = ", ".join(dict.fromkeys(h for s in strikes for h in s.get("passed_on") or []))
    last = strikes[-1]["cmd"] if strikes else "?"
    state = (f"marked {m['marked_at']}" if m.get("marked_at")
             else f"{len(strikes)} strike(s) on {len({s.get('key') for s in strikes})} card(s), below the threshold of "
                  f"{SUSPECT_CARDS} cards")
    return f"{m.get('cap')}: `{last[:120]}` failed on {cards} where {others or 'another host'} passed the same code ({state})"

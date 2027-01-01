"""`work` command line. Human commands manage the board and workers; agent commands (budget,
checkpoint, note, done) are what agents call from inside a run; `hook` is for vendor hooks."""
from __future__ import annotations

import argparse
import re
import json
import sys
from pathlib import Path

from . import names
from .names import NOTE_PREFIXES
from . import ui
from .state import VERDICTS


def _key(s: str) -> tuple[str, int]:
    from .queue import split_key
    try:
        return split_key(s)
    except ValueError:
        raise SystemExit(f"expected owner/repo#number, got {s!r}")


STATUS_FRESH_S = 90       # work status reuses this machine's issue listing when its worker made it this recently


CONTROL_FETCH_REUSE_S = 20.0     # a command's transaction reuses the fetch its refresh made this long ago


def _answer(cfg, msg: str, next_: str | None = None) -> None:
    """A command's answer: keys short when one repo is configured (console.short_keys), then the next command."""
    from . import console as con
    print(con.short_keys(msg, con.repo_names(cfg)))
    if next_:
        print(con.paint("Next: ", "dim") + next_)


def _say(text: str) -> None:
    """A progress note ("waiting for the control repo...") on stderr: shown once on a terminal, dropped when piped
    unless -v or FOREMAN_VERBOSE=1 (console.progress)."""
    from .console import progress
    progress(text)


def _ctx(interactive: bool = True):
    """Config, queue and control repo for a command. A person's command (interactive) hears every wait that takes more
    than a moment (`waiting for the control repo, held by the worker...`), goes first at the clone's lock once it has
    waited, and skips a second fetch right after its own refresh. Long-running servers pass interactive=False."""
    from . import config
    from .control import ControlRepo
    from .queue import make_queue
    cfg = config.load()
    control = ControlRepo(cfg)
    if interactive:
        control.say, control.interactive, control.fetch_reuse_s = _say, True, CONTROL_FETCH_REUSE_S
    return cfg, make_queue(cfg), control


# -- human commands ---------------------------------------------------------------------------
def cmd_setup(a):
    from .setup import setup
    raise SystemExit(setup(control=a.control, repos=a.repo, host=a.host, yes=a.yes,
                           integrate=not a.no_integrate, service=False if a.no_service else (True if a.service else None),
                           queue=a.queue, queue_path=a.queue_path, create_control=a.create_control, kind=a.kind))


def cmd_init(a):
    """Older name for a non-interactive `work setup` without app integration or service."""
    from .setup import setup
    raise SystemExit(setup(control=a.control, repos=a.repo, host=a.host, yes=True, integrate=False,
                           service=False, queue=a.queue, queue_path=a.queue_path, create_control=a.create_control))


def cmd_mark_done(a):
    """work mark-done KEY: a card for a person (requires.agent: human) is done; its dependents may start."""
    from . import actions
    cfg, queue, control = _ctx()
    ok, msg = actions.mark_done(cfg, queue, control, a.key, a.note or "")
    print(msg)
    raise SystemExit(0 if ok else 1)


def _gc_artifacts(cfg, control, dry_run: bool) -> None:
    """The `[artifacts] keep_days` part of `work gc`: the stored files of finished cards that are past it."""
    from . import artifacts
    if artifacts.keep_days(cfg) is None:
        return
    gone = artifacts.expire(cfg, lambda key: control.task(key).get("state"), dry_run=dry_run)
    for name in gone:
        print(f"{'would remove' if dry_run else 'removed'}  artifacts  {name}")
    if gone:
        print(f"{len(gone)} stored run(s) of finished cards past [artifacts] keep_days = {artifacts.keep_days(cfg):g}.\n")


def cmd_gc(a):
    """work gc: free the disk now. The worker does this itself (every 2 minutes, and at once under the free-disk floor);
    this is the same pass on demand, without a grace period (`gc_days`), and with a preview (--dry-run)."""
    from . import worktrees
    cfg, _, control = _ctx()
    control.read_refresh()
    doomed = worktrees.plan(cfg, control, {}, pressure=True, keep_failed=worktrees.keep_policy(cfg))
    _gc_artifacts(cfg, control, a.dry_run)
    if not doomed:
        print("Nothing to collect: no worktree belongs to a finished card, is left over from a dead run, or is an old failed one.")
        return
    rows = [(wt, key, why, worktrees.tree_bytes(wt)) for wt, repo, key, why in doomed]
    for wt, key, why, size in rows:
        print(f"{'would remove' if a.dry_run else 'removing'}  {wt.parent.name}/{wt.name}  {size / 1e9:.1f} GB  ({key}: {why})")
    total = sum(r[3] for r in rows) / 1e9
    if a.dry_run:
        print(f"\n{len(rows)} worktree(s), {total:.1f} GB. Run `work gc` without --dry-run to remove them.")
        return
    gone = worktrees.remove(cfg, doomed)
    print(f"\nRemoved {len(gone)} of {len(rows)} worktree(s), about {total:.1f} GB."
          + ("" if len(gone) == len(rows) else " The rest could not be deleted (open in another program?)."))


def cmd_doctor(a):
    from . import config
    from .doctor import FAIL, checks, render, render_brief, render_short
    from . import ui
    if getattr(a, "clear_suspect", None):
        return _clear_suspect(a.clear_suspect)
    if not a.brief:
        ui.banner("doctor")
    results = checks(config.load(strict=False), network=not a.offline)   # a worker.toml that does not parse is a failed check
    print(render_brief(results) if a.brief else render(results) if getattr(a, "verbose", False) else render_short(results))
    raise SystemExit(1 if any(c.status == FAIL for c in results) else 0)


def _clear_suspect(spec: str):
    """work doctor --clear-suspect HOST[:CAP]: a person says the machine is fixed (suspect.py)."""
    from . import people, suspect
    from .approval import approver
    cfg, _, control = _ctx()
    control.refresh()
    host, _, cap = spec.partition(":")
    _guard_team(cfg, f"the worker on {host.strip()}")   # it sends cards to that machine again, as resuming it does
    who = people.whoami(cfg) or approver(cfg)
    out = {}
    control.transact(lambda root: out.update(gone=suspect.clear(root, host.strip(), cap.strip() or None, who))
                     or bool(out["gone"]), f"clear suspect {spec} by {who}")
    gone = out.get("gone") or []
    print(f"{host}: cleared {', '.join(gone)}; it is offered those cards again" if gone
          else f"{host} is not suspect{' for ' + cap if cap else ''}")


def cmd_team(a):
    import os
    import subprocess
    import tempfile
    import tomllib
    from . import config
    cfg, _, control = _ctx()
    control.refresh()
    path = cfg.team_path
    if a.sub == "show":
        print(path.read_text(encoding="utf-8") if path.exists() else "no team.toml yet (work setup creates one)")
        return
    _guard_settings(cfg)
    opened =path.read_text(encoding="utf-8") if path.exists() else ""
    tmp = None
    if a.file:
        text = Path(a.file).read_text(encoding="utf-8")
    else:
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8") as f:
            f.write(opened)
            tmp = f.name
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or ("notepad" if os.name == "nt" else "nano")
        subprocess.run([editor, tmp])
        text = Path(tmp).read_text(encoding="utf-8")
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"not saved: invalid TOML ({e})" + (f"; your edit is still in {tmp}" if tmp else ""))
    from . import studio
    bad = studio.problems(parsed)
    if bad:
        raise SystemExit("not saved:\n  " + "\n  ".join(bad) + (f"\nyour edit is still in {tmp}" if tmp else ""))
    for w in studio.people_warnings(parsed):
        print(f"warning: {w}")
    try:
        before =tomllib.loads(opened) if opened else {}
    except tomllib.TOMLDecodeError:              # the file being repaired did not parse (`work doctor` sends people here)
        before = {}
    saved = save_team_file(control, opened, text, "edit team.toml")
    if tmp:
        Path(tmp).unlink(missing_ok=True)
    print("team settings saved and confirmed on the control repo; running workers pick them up on their next tick"
          + ("" if saved == text else " (merged with a change someone pushed while you edited)"))
    text = saved
    restart = config.needs_restart(before, tomllib.loads(text))
    if restart:
        print(f"except {', '.join(restart)}: those are read at start, so restart the workers for them")


def _team_toml(path: Path, text: str) -> dict:
    """team.toml parsed, or one line and exit 1 when it does not parse (`work team set` / `work team get`; 2026-11-28: a traceback)."""
    import tomllib
    try:
        return tomllib.loads(text) if text else {}
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"{path} is not valid TOML ({e}). `work team edit` opens it so you can repair it.")


def cmd_team_set(a):
    """work team set KEY VALUE: one key of team.toml, with work team edit's validation, people rule and confirmed save,
    keeping the file's comments and layout (presets.set_value). KEY is SECTION.KEY for a key inside a table, or one
    name for a top-level key (`prefer`, `reviewers`). 2026-11-27: scripts had to point EDITOR at a wrapper to change
    one setting."""
    import tomllib
    from . import config, presets, studio
    cfg, _, control = _ctx()
    control.refresh()
    _guard_settings(cfg)
    path = cfg.team_path
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    _team_toml(path, current)
    try:
        text = presets.set_value(current, a.key, a.value)
    except ValueError as e:
        raise SystemExit(f"not saved: {e}")
    parsed = tomllib.loads(text)
    bad = studio.problems(parsed)
    if bad:
        raise SystemExit("not saved:\n  " + "\n  ".join(bad))
    for w in studio.people_warnings(parsed):
        print(f"warning: {w}")
    before = tomllib.loads(current) if current else {}
    if parsed == before:
        print(f"{a.key} is already {presets.render_value(presets.get_value(parsed, a.key))}: nothing to save")
        return
    try:
        saved = save_team_file(control, current, text, f"team set {a.key}",
                               merge=lambda now: presets.set_value(now, a.key, a.value))
    except ValueError as e:                            # someone changed team.toml meanwhile and the key no longer fits
        raise SystemExit(f"not saved: {e}")
    print(f"{a.key} = {presets.render_value(presets.get_value(tomllib.loads(saved), a.key))} saved and confirmed on "
          "the control repo; running workers pick it up on their next tick")
    restart = config.needs_restart(before, tomllib.loads(saved))
    if restart:
        print(f"except {', '.join(restart)}: those are read at start, so restart the workers for them")


def cmd_team_get(a):
    """work team get KEY: the value of SECTION.KEY or of a top-level key as TOML, from the control repo's team.toml
    (exit 1 when it is not set)."""
    from . import presets
    cfg, _, control = _ctx()
    control.refresh()
    path = cfg.team_path
    data = _team_toml(path, path.read_text(encoding="utf-8") if path.exists() else "")
    try:
        value = presets.get_value(data, a.key)
    except ValueError as e:
        raise SystemExit(str(e))
    except KeyError:
        raise SystemExit(f"{a.key} is not set in team.toml (its default applies)")
    print(presets.render_value(value))


def cmd_pin(a):
    """work pin KEY --host NAME [--host NAME]... | --clear: pin a card to machines without editing its text, so its
    approval stands (pins.py). Under the people rules it is a release: whoever may approve the card may pin it."""
    from . import approval, people, pins
    cfg, queue, control = _ctx()
    repo, n = _key(a.key)
    key = f"{repo}#{n}"
    if a.clear == bool(a.host):
        raise SystemExit("usage: work pin KEY --host NAME [--host NAME]...  or  work pin KEY --clear")
    hosts = [] if a.clear else [h.strip() for h in a.host]
    bad = [] if a.clear else pins.problems(hosts)
    if bad:
        raise SystemExit("not pinned: " + "; ".join(bad))
    _guard_card(cfg, queue, control, people.RELEASE, key)
    control.refresh()
    issue = queue.get(repo, n)
    if issue.closed or issue.state in ("merged", "done", "cancelled"):
        raise SystemExit(f"not pinned: {key} is {'closed' if issue.closed else 'fm:' + issue.state}")
    out = pins.set_pin(control, key, hosts, approval.signer(cfg))
    if out["before"] == out["after"]:
        print(f"{key} is already " + (f"pinned to {', '.join(hosts)}" if hosts else "not pinned") + ": nothing changed")
        return
    print(f"{key} " + (f"pinned to {', '.join(hosts)}" if hosts else "unpinned")
          + (f" (was {', '.join(out['before'])})" if out["before"] else "")
          + "; the card's text and its approval are unchanged")
    if hosts:
        import fnmatch
        known = sorted({w.get("host") for w in control.workers() if w and w.get("host")})
        if known and not any(fnmatch.fnmatch(h.lower(), p.lower()) for h in known for p in hosts):
            print(f"warning: no worker reports as {', '.join(hosts)} (workers: {', '.join(known)}); it waits until one does")
    if control.active_claim(key):
        print("it is running now: the pin applies from its next claim")


def _guard_settings(cfg) -> None:
    """With people configured, only the director changes the settings (people.py); exits non-zero otherwise."""
    from . import people
    if not people.configured(cfg):
        return
    refused = people.refusal(cfg, people.SETTINGS, None, people.whoami(cfg))
    if refused:
        raise SystemExit(refused)


def _guard_team(cfg, what: str) -> None:
    """With people configured, refuse (exit 1) unless the person here may release work for the whole team: the
    director or a coordinator. For what belongs to no single card (a milestone, every worker, a recipe)."""
    from . import people
    if not people.configured(cfg):
        return
    refused = people.refusal(cfg, people.RELEASE, None, people.whoami(cfg), what)
    if refused:
        raise SystemExit(refused)


def _guard_card(cfg, queue, control, action: str, key: str) -> None:
    """With people configured, refuse (exit 1) unless the person here may take `action` on this card."""
    from . import people
    refused = people.check_card(cfg, control, queue, action, key)
    if refused:
        raise SystemExit(refused)


def cmd_whoami(a):
    """work whoami: the GitHub login Workcard sees at this machine, with the person's role and teams."""
    from . import config, people
    cfg = config.load()
    login = people.whoami(cfg)
    for line in people.describe(cfg, login):
        print(line)
    if login and cfg.queue_backend == "github" and people.source(cfg).startswith(f"from the {people.ENV}"):
        gh = people._gh_login()
        if gh and gh.lower() != login.lower():
            print(f"note: work accept and work review record your GitHub login {gh}, not {people.ENV}")


def save_team_file(control, base: str, ours: str, message: str, merge=None) -> str:
    """Write team.toml in one transaction and prove origin has it. Returns what was saved.

    2026-11-09: an edit could silently vanish (a hand commit dropped by a worker's reset) or silently undo a change
    someone pushed while the editor was open (the whole file was written back). Now a change made upstream since
    `base` is merged with ours line by line (`git merge-file`); a real conflict saves nothing and says so. `merge`,
    if given, rebuilds our text from the current file instead (work studio apply)."""
    import tomllib
    from . import config

    def mutate(root):
        f = root / config.TEAM_FILE
        theirs = f.read_text(encoding="utf-8") if f.exists() else ""
        if merge is not None:
            text = merge(theirs)
        elif theirs in (base, ours):
            text = ours
        else:
            text = _merge3(root, base, ours, theirs)
        tomllib.loads(text)
        f.write_text(text, encoding="utf-8")
        mutate.text = text
        return text

    control.transact(mutate, message)
    landed = control.file_on_origin(config.TEAM_FILE)
    if landed is None or landed.replace("\r", "") != mutate.text.replace("\r", ""):
        raise SystemExit("team.toml was pushed but origin does not show it (someone may have pushed over it): "
                         "run `work team show` and edit again")
    return mutate.text


def _merge3(root, base: str, ours: str, theirs: str) -> str:
    import tempfile
    from .util import run
    with tempfile.TemporaryDirectory() as d:
        paths = []
        for name, body in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = Path(d) / name
            p.write_bytes(body.replace("\r\n", "\n").encode("utf-8"))
            paths.append(str(p))
        out = run(["git", "merge-file", "-p", *paths], cwd=root, check=False)
    if out.returncode != 0:
        keep = Path(tempfile.gettempdir()) / "team.toml.yours"
        keep.write_text(ours, encoding="utf-8")
        raise SystemExit("not saved: someone changed the same lines of team.toml while you edited. "
                         f"Your version is in {keep}; run `work team edit` again and re-apply it")
    return out.stdout.replace("\r\n", "\n")


def cmd_studio(a):
    """work studio: your desk and the teams. work studio apply <file>: adopt team definitions (shows the change first).
    work studio preset list|show <name>, work studio apply --preset <name>: the packaged ways of running Workcard."""
    if a.sub == "preset":
        return _studio_preset(a)
    cfg, queue, control = _ctx()
    if a.sub == "apply":
        if a.preset and a.file:
            raise SystemExit("give a file or --preset <name>, not both")
        if not a.file and not a.preset:
            raise SystemExit("usage: work studio apply <file with [studio] and [teams.*]> [--yes], "
                             "or work studio apply --preset <name> [--yes] (see work studio preset list)")
        _guard_settings(cfg)
        if a.preset:
            return _studio_apply_preset(cfg, control, a.preset, a.yes)
        return _studio_apply(cfg, control, a.file, a.yes)
    if a.sub == "plan":
        return _studio_plan(cfg, queue, control, a)
    from .dashboard import build_state
    st = build_state(cfg, queue, control).get("studio")
    if not st:
        print("no studio yet: define teams in team.toml ([teams.<id>], see `work studio apply`), or read the README")
        return
    _print_studio(cfg, st, verbose=bool(getattr(a, "verbose", False)))


def _print_studio(cfg, st: dict, verbose: bool = False) -> None:
    """work studio (2026-11-27): each desk entry in at most three lines by default (the card, the one-sentence reason,
    the command that acts on it); -v prints every reason in full, as before. Keys are short with one repo."""
    from . import console as con, people
    repos, w = con.repo_names(cfg), con.width()
    if verbose:                                # -v: every word, as before (rows may wrap)
        say = lambda text="": print(con.short_keys(text, repos))
    else:
        say = lambda text="": print(con.fit(con.short_keys(text, repos), w) if text else "")
    pool, sep, approx = st["pool"], con.sep(), con.sym("approx")
    say(con.paint(st["name"], "accent") + f"{sep}director {st['director'] or 'you'}{sep}billed this month ${pool['usd_month']:.2f}"
        + (f" of ${pool['usd_cap']:.2f}" if pool.get("usd_cap") else "")
        + (f"{sep}plan usage {approx}${pool['equivalent_usd']:.2f} (not billed)" if pool.get("equivalent_usd") else ""))
    desk = st["desk"]
    entry = lambda d: _desk_lines(d, verbose, say)
    if people.configured(cfg):                 # 2026-11-27: with people, the desk is split by who it waits for
        me = people.whoami(cfg)
        mine = [d for d in desk if me and me.lower() in {x.lower() for x in d.get("waits_for") or []}]
        others = [d for d in desk if d not in mine]
        say()
        say(f"You are {me or 'unknown (set ' + people.ENV + ' or run gh auth login)'}.")
        say()
        say(con.paint(f"WAITING FOR YOU ({len(mine)})", "accent"))
        for d in mine:
            entry(d)
        if not mine:
            say("  nothing waits for you")
        if others:
            say()
            say(con.paint(f"WAITING FOR OTHERS ({len(others)})", "accent"))
            for d in others:
                say(f"  [{(d['risk'] or '?').upper():6}] {d['key']} {d['title']}" + (f"  ({d['team']})" if d["team"] else "")
                    + f"  waits for {', '.join(d.get('waits_for') or []) or 'nobody named'}")
    else:
        say()
        say(con.paint(f"YOUR DESK ({len(desk)})", "accent"))
        for d in desk:
            entry(d)
        if not desk:
            say("  nothing needs your sign-off")
    waiting = st.get("waiting_on_correction") or []
    if waiting:
        say()
        say(con.paint(f"WAITING ON CORRECTIONS ({len(waiting)}, not on your desk)", "accent"))
        if verbose:
            for x in waiting:
                say(f"  {x['key']} {x['title']}" + (f"  ({x['team']})" if x["team"] else ""))
                say(f"           {x['why']}")
        else:
            rows = [[con.short_key(x["key"], repos), x["title"][:50], con.paint(str(x["why"]).split(chr(10))[0], "dim")]
                    for x in waiting]
            for line in con.columns(rows, indent="  "):
                say(line)
    say()
    say(con.paint("TEAMS", "accent"))
    if verbose:
        for tm in st["teams"]:
            c = tm["counts"]
            lead = f"lead {tm['lead']} (accepts {tm['accept']})" if tm["lead"] else "no lead"
            say(con.short_keys(f"  {tm['title']:<22} {lead:<34} running {c['running']}, ready {c['ready']}, blocked {c['blocked']}, "
                  f"with lead {c['with_lead']}, with you {c['with_director']}, accepted {tm['delivered']} "
                  f"({c['accepted_by_lead']} by lead), billed ${tm['usd_month']:.2f}"
                  + (f" + plan {approx}${tm['equivalent_usd']:.2f}" if tm.get("equivalent_usd") else "") + " this month"
                  + (f"; owners {', '.join(tm['owners'])}" if tm.get("owners") else ""), repos))
    else:
        rows = [["", "lead", "running", "ready", "blocked", "with you", "accepted", "billed", "plan"]]
        for tm in st["teams"]:
            c = tm["counts"]
            rows.append([tm["title"], f"{tm['lead']} ({tm['accept']})" if tm["lead"] else "none", str(c["running"]),
                         str(c["ready"]), str(c["blocked"]), str(c["with_director"]), str(tm["delivered"]),
                         f"${tm['usd_month']:.2f}", f"{approx}${tm['equivalent_usd']:.2f}" if tm.get("equivalent_usd") else ""])
        lines = con.columns(rows, indent="  ", right={2, 3, 4, 5, 6, 7})
        say(con.paint(lines[0], "dim"))
        for line in lines[1:]:
            say(line)
    if st["unassigned"]:
        say()
        say(f"{st['unassigned']} open task(s) belong to no team and come to you.")
    if desk and not verbose:
        say()
        say(con.paint("Full reasons: work studio -v, or work why <n> for one card", "dim"))


def _desk_lines(d: dict, verbose: bool = True, say=print) -> None:
    """One desk entry. Default: the card, the first line of the reason, the command (work why <n> when there is none).
    verbose: every reason in full, as before."""
    say(f"  [{(d['risk'] or '?').upper():6}] {d['key']} {d['title']}" + (f"  ({d['team']})" if d["team"] else ""))
    if verbose:
        say(f"           {d['why']}")
        for r in d["reasons"]:
            say(f"           - {r}")
        if d["accept"]:
            say(f"           {d['accept']}")
        return
    say(f"           {str(d['why']).strip().splitlines()[0] if str(d['why']).strip() else ''}")
    say(f"           {d['accept'] or 'work why ' + str(d['key'])}")


def _studio_preset(a) -> None:
    """work studio preset list | show <name>: the packaged presets (workcard/presets/*.toml). Reads nothing remote."""
    from . import presets
    what, name = a.file or "list", a.name
    if what == "list":
        for pname, summary in presets.available().items():
            print(f"  {pname:<14} {summary}")
        print("show one: work studio preset show <name>; use one: work studio apply --preset <name>")
        return
    if what != "show" or not name:
        raise SystemExit("usage: work studio preset list | work studio preset show <name>")
    try:
        print(presets.text(name), end="")
    except KeyError as e:
        raise SystemExit(str(e.args[0]))


def _studio_apply_preset(cfg, control, name: str, yes: bool) -> None:
    """Overlay a preset on team.toml: its [studio] keys, and its team defaults on every existing team. Team ids,
    titles, missions, lanes, paths, skills and owners stay as they are. Shows the change first, like `apply`."""
    import tomllib
    from . import presets, studio
    try:
        preset = presets.for_vendors(presets.load(name), cfg.prefer or cfg.vendors, cfg.adapters)
    except KeyError as e:
        raise SystemExit(str(e.args[0]))
    control.refresh()
    current = cfg.team_path.read_text(encoding="utf-8") if cfg.team_path.exists() else ""
    data = tomllib.loads(current or "")
    try:
        merged = presets.overlay(current, preset)
    except ValueError as e:
        raise SystemExit(f"not applied: {e}")
    after = tomllib.loads(merged)
    bad = studio.problems(after)
    if bad:
        raise SystemExit("not applied:\n  " + "\n  ".join(bad))
    print(f"Preset {name}: {presets.summary(preset)}")
    if not after.get("teams"):
        print("note: team.toml has no [teams.*] yet, so only [studio] changes; add teams, then apply it again")
    changes = presets.changes(data, after)
    if not changes:
        print("team.toml already matches this preset: nothing to change")
        return
    print("Changes to team.toml:")
    for line in changes:
        print(f"  {line}")
    for w in studio.people_warnings(after):
        print(f"warning: {w}")
    new, reviewer = preset.get("new_team") or {}, ((after.get("reviews") or {}).get("independent") or {}).get("vendor")
    if new and not data.get("teams") and reviewer == (cfg.prefer or cfg.vendors or ["claude"])[0]:
        print(f"note: {reviewer} both builds and reviews: `prefer` names no agent of another kind. Each review is a new session "
              "that did not build the change, but another vendor sees more")
    need = presets.need_owners(after)
    if need:
        print(f"still needed: owners = [\"<login>\", ...] on {', '.join(need)} (a preset never names people); "
              "until then their cards wait for the director")
    if not yes and input("Apply to team.toml in the control repo? [y/N] ").strip().lower() != "y":
        print("not applied")
        return
    save_team_file(control, current, merged, f"studio: apply preset {name}",
                   merge=lambda now: presets.overlay(now, preset))
    print("applied and confirmed on the control repo; running workers pick it up on their next tick")


def _studio_plan(cfg, queue, control, a) -> None:
    """The team leads plan a milestone (see studio_plan.py); nothing runs until you approve it."""
    from . import studio_plan
    if not a.file or not a.goal:
        raise SystemExit('usage: work studio plan "<milestone>" --goal "<what it delivers>" [--criteria ...] [--teams a,b]')
    repo = a.repo or (cfg.repos[0].name if cfg.repos else None)
    if not repo:
        raise SystemExit("no repo: pass --repo owner/name")
    answers = None
    if a.from_dir:                                   # offline: one <team>.json breakdown per team
        answers = {p.stem: p.read_text(encoding="utf-8") for p in Path(a.from_dir).glob("*.json")}
    control.refresh()
    out = studio_plan.plan_milestone(cfg, queue, control, repo, a.file, a.goal, a.criteria or [],
                                     a.teams.split(",") if a.teams else None, cwd=Path.cwd(), answers=answers)
    print(f"\nmilestone root: {out['root']}")
    print(f"review: work tree {out['root']}    release: work mandate approve \"{a.file}\"")


def _with_teams(current: str, text: str) -> str:
    """team.toml `current` with its [studio] and [teams.*] tables replaced by those in `text`."""
    kept, skipping = [], False
    for line in current.splitlines():
        head = line.strip()
        if head.startswith("[") and not head.startswith("[["):
            name = head.strip("[]").strip()
            skipping = name == "studio" or name == "teams" or name.startswith("teams.")
        elif head.startswith("[["):
            skipping = False
        if not skipping:
            kept.append(line)
    return "\n".join(kept).rstrip() + "\n\n" + text.strip() + "\n"


def _studio_apply(cfg, control, file: str, yes: bool) -> None:
    """Replace the [studio] and [teams.*] tables in team.toml with those in `file` (e.g. the game repo's
    .workcard/studio.toml). The proposal may live in the code repo, but it only takes effect once someone with
    write access to the control repo applies it: that is where the right to accept work comes from."""
    import tomllib
    from . import config, studio
    text = Path(file).read_text(encoding="utf-8")
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"not applied: invalid TOML ({e})")
    extra = sorted(set(data) - {"studio", "teams"})
    if extra:
        raise SystemExit(f"not applied: a studio file may only hold [studio] and [teams.*], not {', '.join(extra)}")
    probe = config.Config(home=cfg.home, teams=data.get("teams", {}), studio=data.get("studio", {}))
    teams = studio.teams(probe)
    bad = studio.problems(data)
    if bad:
        raise SystemExit("not applied:\n  " + "\n  ".join(bad))
    control.refresh()
    current = cfg.team_path.read_text(encoding="utf-8") if cfg.team_path.exists() else ""
    merged = _with_teams(current, text)
    tomllib.loads(merged)
    old = studio.teams(config.Config(home=cfg.home, teams=tomllib.loads(current or "").get("teams", {})))
    print("Teams after this change:")
    for t in teams.values():
        was = old.get(t.id)
        tag = "new" if not was else ("changed" if was != t else "same")
        print(f"  {t.name:<22} lead {t.lead or '-':<16} accepts {t.level:<7} skills {', '.join(t.skills) or '-'}  [{tag}]")
    for tid in sorted(set(old) - set(teams)):
        print(f"  {old[tid].name:<22} [removed]")
    for w in studio.people_warnings(tomllib.loads(merged)):
        print(f"warning: {w}")
    if not yes and input("Apply to team.toml in the control repo? [y/N] ").strip().lower() != "y":
        print("not applied")
        return
    save_team_file(control, current, merged, "studio: apply teams", merge=lambda now: _with_teams(now, text))
    print("applied and confirmed on the control repo; running workers pick it up on their next tick")


def cmd_worker_service(a):
    from . import config, service
    if a.sub == "install":
        lines = service.install(dry_run=a.dry_run)
        if lines and lines[0].startswith("refused:"):
            raise SystemExit("\n".join(lines))
        if not a.dry_run:
            from .integrations import refresh_after_rename
            lines += refresh_after_rename()        # the apps' MCP server, when it still starts the pre-rename install
    elif a.sub == "uninstall":
        lines = service.uninstall()
    elif a.sub == "pause":
        (config.home() / "PAUSED").write_text("paused\n", encoding="utf-8")
        lines = ["paused: running tasks finish, nothing new is claimed (work worker resume)"]
    elif a.sub == "resume":
        (config.home() / "PAUSED").unlink(missing_ok=True)
        lines = ["resumed"]
    else:
        st = service.status()
        lines = [f"background worker: {st['detail']}",
                 "paused" if (config.home() / "PAUSED").exists() else "not paused"]
    print("\n".join(_style_service_line(l) for l in lines))
    if a.sub == "install" and not a.dry_run and ui.enabled() and not any("failed" in l for l in lines):
        print(ui.ok("background worker registered"))


def _style_service_line(line: str) -> str:
    """Decorate `work worker ...` output; identical text when styling is off."""
    t = line.strip()
    if t.startswith(("failed", "warning", "retrying", "refused")):
        return line.replace(t, ui.warn(t), 1)
    if t.startswith(("write ", "run ")):
        return line.replace(t, ui.step(t), 1)
    return ui.ok(line)


def cmd_pause(a):
    """work pause / work resume: this machine (like work worker pause), or with --all every worker of the team (a file in the
    control repo that each worker reads after its refresh). Running tasks finish either way."""
    from . import config
    if getattr(a, "host", None):
        return _pause_host(a)
    if not a.all:
        flag = config.home() / "PAUSED"
        if a.cmd == "pause":
            flag.write_text("paused\n", encoding="utf-8")
            print("this machine is paused: running tasks finish, nothing new is claimed (work resume; work pause --all for the team)")
        else:
            flag.unlink(missing_ok=True)
            print("this machine is resumed" + (" (the team is still paused: work resume --all)"
                                               if _ctx()[2].team_paused() else ""))
        return
    from .approval import approver
    cfg, _, control = _ctx()
    control.refresh()
    _guard_team(cfg, "every worker of the team")       # as `--host` asks for one machine (hostpause.refusal)
    who = approver(cfg)
    if a.cmd == "pause":
        control.team_pause(who, a.reason or "")
        print(f"team paused by {who}: every worker finishes its running tasks and claims nothing new, merges included "
              f"(work resume --all)")
    else:
        print("team resumed" if control.team_resume(who) else "the team was not paused")


def _pause_host(a):
    """work pause --host NAME / work resume --host NAME: another machine, by a file in the control repo (hostpause.py)."""
    from . import hostpause, people
    from .approval import approver
    cfg, _, control = _ctx()
    control.refresh()
    host = a.host.strip()
    login = people.whoami(cfg)
    refused = hostpause.refusal(cfg, login, host)
    if refused:
        raise SystemExit(refused)
    who = login or approver(cfg)
    known = {str(w.get("host", "")).lower(): w for w in control.workers() if w}
    w = known.get(host.lower())
    if a.cmd == "pause":
        hostpause.pause(control, w["host"] if w else host, who, a.reason or "")
        print(f"{host} paused by {who}: it finishes its running tasks and claims nothing new, merges included, from its "
              f"next tick (work resume --host {host})")
        if w is None:
            print(f"note: no worker named {host} has reported yet ({', '.join(sorted(x['host'] for x in known.values())) or 'none'}); "
                  "the pause waits for it")
        elif "host_paused" not in w:
            print(f"note: {host} runs a Workcard from before remote pauses and ignores this until it is updated "
                  "(pause it there with work worker pause)")
    else:
        print(f"{host} resumed" if hostpause.resume(control, host, who) else f"{host} was not paused from the control repo"
              + (" (it is paused on the machine itself: work worker resume there)" if w and w.get("paused") else ""))


def cmd_update(a):
    from .update import check_install, report, update
    if a.report:
        # run by the install script from the new install, on the terminal: the health check and the result panel
        raise SystemExit(report(old_version=a.old_version, old_commit=a.old_commit, apps_stopped=a.apps_stopped))
    if a.check:
        # run by the install script from the new install: is the copy on disk whole, and the commit the expected one?
        from . import config
        raise SystemExit(check_install(config.home(), expect=a.expect_commit, previous=a.previous_commit))
    cfg, _, control = _ctx()
    raise SystemExit(update(cfg, control, source=a.source, now=a.now, wait_minutes=a.wait_minutes, dry_run=a.dry_run,
                          follow=a.follow))


def cmd_dashboard(a):
    import webbrowser
    from .dashboard import make_server
    cfg, queue, control = _ctx(interactive=False)
    if hasattr(queue, "fresh_s"):
        queue.fresh_s = min(STATUS_FRESH_S, max(10, a.refresh))     # a worker here listed it moments ago: reuse it
    try:
        server = make_server(cfg, queue, control, port=a.port, repo=a.repo, refresh=a.refresh, root=a.root,
                             read_only=a.read_only, allow_hosts=a.allow_host)
    except ValueError as e:
        raise SystemExit(str(e))
    url = server.open_url                # with the key that gives this browser the buttons (dashboard.make_server)
    print(f"Workcard dashboard{' (read-only)' if a.read_only else ''} at {url}  -  Ctrl+C to stop")
    if not a.read_only:
        print("Open that link to use the buttons: the plain address shows the board without them. The key is new at "
              "every start.")
    if not a.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _default_repo(cfg, given: str | None) -> str:
    if given:
        return given
    if len(cfg.repos) == 1:
        return cfg.repos[0].name
    raise SystemExit(f"use --repo; configured repos: {', '.join(r.name for r in cfg.repos) or 'none'}")


def _flags(tokens: list[str]) -> dict:
    """--key value / --key=value / --flag  ->  {key: value | True}"""
    out, i = {}, 0
    while i < len(tokens):
        t = tokens[i]
        if not t.startswith("--"):
            raise SystemExit(f"unexpected argument {t!r}; recipe parameters look like --name \"value\"")
        key, eq, val = t[2:].partition("=")
        key = key.replace("-", "_")
        if eq:
            out[key] = val
        elif i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
            out[key] = tokens[i + 1]
            i += 1
        else:
            out[key] = True
        i += 1
    return out


def cmd_recipe(a):
    from . import approval, recipes
    from .planner import render_nodes
    from .taskspec import CardError
    cfg, queue, control = _ctx()
    if a.sub == "list":
        for r in sorted(recipes.find(cfg, a.repo).values(), key=lambda r: r.name):
            params = " ".join(f"--{k}" + ("" if (v or {}).get("default") is None and (v or {}).get("required", True) else "?")
                              for k, v in r.params.items())
            print(f"  {r.name:<16} {r.description}\n  {'':<16} {params}   [{r.source}]")
        return
    if a.sub == "show":
        found = recipes.find(cfg, a.repo)
        if a.name not in found:
            raise SystemExit(f"no recipe {a.name!r}")
        import json
        print(json.dumps(found[a.name].summary(), indent=2))
        return
    given = _flags(a.params)
    repo = _default_repo(cfg, given.pop("repo", None) or a.repo)
    approve = bool(given.pop("approve", False))
    try:
        n, nodes = recipes.file(cfg, queue, control, repo, recipes.find(cfg, repo), a.name, given)
    except (recipes.RecipeError, CardError) as e:
        raise SystemExit(f"recipe not filed: {e}")
    held = None
    if approve:                           # as `work approve` on what was filed: the people rules decide per card
        from . import people, planner
        held = people.tree_refusal(cfg, control, queue, repo, n)
        if held:
            approve = False
        else:
            planner.approve(queue, repo, n, control, approval.signer(cfg))
    print(f"filed {repo}#{n}" + (" and approved it" if approve else " (proposed)"))
    if held:
        print(f"  not approved: {held.removeprefix('refused: ')}")
    if nodes:
        print("\n".join(render_nodes(nodes)))
    if not approve:
        print(f"review it, then: work approve {repo}#{n}")


def _merge_preview(cfg, queue, control, key: str, sha: str) -> dict | None:
    """The merge queue's dry run for one verified commit (mergeq.MergeQueue.dry_run), or None if it cannot run."""
    from . import mergeq
    from .state import resolve_sha
    from .taskspec import CardError, parse_card
    from .worker import Worker
    repo, n = _key(key)
    rec = control.task(key)
    full = resolve_sha((rec.get("verified") or {}).get("sha"), sha)
    if not full or len(full) < 40:
        return None
    try:
        card = parse_card(queue.get(repo, n).body)
    except CardError:
        card = None
    code_repo = (card.repo if card and card.repo else None) or rec.get("code_repo") or repo
    w = Worker(cfg, queue=queue, control=control, log=lambda m: None)
    return mergeq.MergeQueue(w).dry_run(code_repo, full, card)


def _say_preview(p: dict) -> str:
    return {"already": "already on the base branch",
            "clean": f"merges cleanly onto {p['base'][:12]}",
            "derived": f"conflicts only in generated files ({', '.join(p['files'][:4])}); the queue regenerates them",
            "conflict": f"CONFLICTS with the base {p['base'][:12]} in: {', '.join(p['files'][:8])}; the queue will file "
                        "a merge fix"}[p["status"]]


def cmd_accept(a):
    """work accept. A card someone already accepted answers who and when at once (exit 0): no merge preview, no
    GitHub login check, no tag, no write. Only a verified card gets the merge preview (it fetches the code repo)."""
    from . import accept, mergeq, state
    from .util import slow_step
    cfg, queue, control = _ctx()
    control.refresh()
    rec = control.task(a.key)
    already = state.already_accepted(rec, a.sha)
    if already:                          # the accepted sha: exit 0; another sha: refused, exit 1
        print(already[1])
        raise SystemExit(0 if already[0] else 1)
    if rec.get("state") == "verified" and (a.dry_run or (mergeq.enabled(cfg) and not a.no_preview)):
        try:
            with slow_step(_say, "merge preview: checking the commit against the base branch..."):
                p = _merge_preview(cfg, queue, control, a.key, a.sha)
            print(f"merge preview: {_say_preview(p)}" if p else "merge preview: no verified commit matches that sha")
        except Exception as e:
            print(f"merge preview unavailable: {e}")
    if a.dry_run:
        if rec.get("state") != "verified":
            print(f"{a.key} is {rec.get('state') or 'not started'}, not verified: nothing to accept")
        return
    try:
        with slow_step(_say, "asking GitHub who you are..."):
            who = accept.identity(cfg)
    except accept.IdentityError as e:
        raise SystemExit(str(e))
    ok, msg = accept.accept(cfg, queue, control, a.key, a.sha, who, override_defect=a.override_defect, say=_say)
    _answer(cfg, msg, "work status --board (it waits under MERGE QUEUE until it lands)" if ok and mergeq.enabled(cfg) else None)
    raise SystemExit(0 if ok else 1)


def cmd_lifecycle(a):
    """work cancel / work retry: state changes go through the control repo; labels follow."""
    cfg, queue, control = _ctx()
    control.refresh()
    repo, n = _key(a.key)
    if a.cmd == "retry":
        from . import people
        _guard_card(cfg, queue, control, people.RELEASE, a.key)
    if a.cmd == "cancel":
        from . import actions
        ok, msg = actions.cancel(cfg, queue, control, a.key, a.reason or "",
                                 deps="drop" if a.drop_deps else "keep" if a.keep else None)
        print(msg)
        raise SystemExit(0 if ok else 1)
    else:
        from .state import RETRY_RESET
        ok = control.set_task_state(a.key, "ready", expect=("blocked", "ready", None), **RETRY_RESET)
        msg = "back to ready; the next free worker starts a new generation"
        if not ok and control.rebuild_stale(a.key, "work retry"):         # verified, but built on an upstream that moved
            ok, msg = True, "rebuilding on the current upstream commits; the next free worker starts a new generation"
        if not ok:
            msg = (f"not retried: {a.key} is {control.task(a.key)['state']} (only blocked tasks, or verified ones "
                   "whose upstream changed, can be retried)")
    if ok:
        from .util import slow_step
        with slow_step(_say, "updating the GitHub issue..."):
            queue.set_state(repo, n, "cancelled" if a.cmd == "cancel" else "ready")
        if a.cmd == "retry":
            from . import actions
            actions.clear_question_flag(queue, control, f"{repo}#{n}")     # a retry leaves an open question behind
            from .approval import not_approved_note
            msg += not_approved_note(control, queue, a.key)
    _answer(cfg, msg, f"work why {n} (where it stands)" if ok and a.cmd == "retry" else None)
    raise SystemExit(0 if ok else 1)


def cmd_land(a):
    """work land <card> --pr <url|number>: the work landed through a reviewed PR made outside Workcard."""
    from . import actions
    from .util import slow_step
    cfg, queue, control = _ctx()
    with slow_step(_say, "asking GitHub about the pull request..."):
        ok, msg = actions.land(cfg, queue, control, a.key, a.pr, a.note or "", force_unrelated=a.force_unrelated)
    print(msg)
    raise SystemExit(0 if ok else 1)


def cmd_baselines(a):
    cfg, _, control = _ctx()
    control.refresh()
    for f in sorted((control.root / "baselines").rglob("*.json")):
        from .util import read_json
        b = read_json(f) or {}
        print(f"  {f.parent.name.replace('__', '/'):<24} {b.get('command', '?')[:50]:<50} "
              f"{len(b.get('failures', []))} known failure(s) at {str(b.get('commit', ''))[:12]}")


def cmd_unity_test(a):
    """Run Unity tests on a project folder (usually a task worktree) and fail on any failure. Used as
    an acceptance check by recipes; inside a Workcard run the counts become the run's metrics."""
    from . import config, metrics
    from .ledger import find_run_dir
    from .resources import SLOT_HELD_ENV, host_slot
    from .runners import JobContext, UnityRunner
    cfg = config.load()
    project = Path(a.project).resolve()
    run_dir = find_run_dir(project)
    out = Path(a.out) if a.out else (run_dir / "unity-test" if run_dir else project / "Temp" / "workcard-unity-test")
    from . import detect
    tools = detect.tools(cfg)                   # worker.toml's [tools] and the editors installed now (issue 108)
    if a.version:
        match = [k for k in tools if k == a.version or k.startswith(a.version + ".") or k.startswith(a.version + "-")]
        if not match:
            raise SystemExit(f"no Unity {a.version} in [tools] of worker.toml and none found installed")
        tools["unity"] = tools[detect.newest(match)]        # by version: as text 6000.0.9f1 is after 6000.0.23f1
    if "unity" not in tools:
        raise SystemExit("no Unity editor in [tools] of worker.toml and none found installed on this machine")
    ctx = JobContext(project, out, {"mode": "tests", "platform": a.platform, "filter": a.filter, "category": a.category},
                     tools, out / "run.log", a.timeout, settings=dict(cfg.unity or {}))
    if names.getenv(SLOT_HELD_ENV):              # the worker runs this as a check and holds the slot for it
        res = UnityRunner().run(ctx)
    else:
        with host_slot(cfg.home, "unity", cfg.slots.get("unity", 1),
                       on_wait=lambda: print("waiting for this machine's Unity slot (another Unity run is in progress)", flush=True)):
            res = UnityRunner().run(ctx)
    if run_dir:
        metrics.add(run_dir, res.metrics)
    m = res.metrics
    print(f"Unity {a.platform} tests: {m.get('tests_passed', 0)}/{m.get('tests_total', 0)} passed, "
          f"{m.get('tests_failed', 0)} failed, {m.get('tests_skipped', 0)} skipped, {m.get('log_errors', 0)} log errors")
    for line in res.output.splitlines():
        if line.startswith(NOTE_PREFIXES):
            print(line)
    raise SystemExit(0 if res.ok and not m.get("tests_failed") else 1)


def _duration(text: str) -> float:
    import re
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", text.strip())
    if not m:
        raise SystemExit("durations look like 30m, 4h or 2d")
    return float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_measure(a):
    from . import measure
    print(json.dumps(measure.run(a.metric, a.image, region=a.region, colour=a.colour, tol=a.tol, ref=a.ref,
                                 axis=a.axis, k=a.k), indent=2))


def cmd_lock(a):
    from .approval import approver
    cfg, _, control = _ctx()
    repo = _default_repo(cfg, a.repo) if a.cmd != "locks" else None     # 2026-11-27: `work locks` crashed here (no --repo)
    if a.cmd == "lock":
        ok, msg = control.lock(repo, a.pattern.replace("\\", "/"), approver(cfg), a.reason or "", _duration(a.duration))
        print(msg)
        raise SystemExit(0 if ok else 1)
    if a.cmd == "unlock":
        removed = control.unlock(repo, a.pattern.replace("\\", "/") if a.pattern else None, approver(cfg))
        print(f"unlocked: {', '.join(removed)}" if removed else "nothing of yours was locked there")
        return
    control.refresh()
    from . import console as con
    held = sorted(control.locks(), key=lambda l: (l["repo"], l["pattern"]))
    if not held:
        print("no locks held")
        return
    one = len(cfg.repos) == 1
    print(f"{len(held)} lock(s) held")
    rows = [([] if one else [l["repo"]]) + [l["pattern"], l["owner"], f"until {con.clock(l['expires_at'])}", l.get("reason", "")]
            for l in held]
    print("\n".join(con.fit(x, con.width()) for x in con.columns(rows, indent="  ")))
    print("\n" + con.paint("Next: ", "dim") + "work unlock <pattern> (your own locks)")


def cmd_notify(a):
    """work notify test: prove the notice path from this machine without a real stop. Sends one message that says it is
    a test, outside the once-only record, and prints "sent" or the reason (never the address). Exit code 1 when not
    sent. 2026-11-26: no notice had ever arrived and the only way to find out was to wait for a stop."""
    from . import config, notify
    ok, said = notify.send_test(config.load())
    if not ok:
        raise SystemExit(f"not sent: {said}")
    print(f"sent: {said}")


def cmd_limits(a):
    """work limits: the vendors that are over their usage limit and until when (limits/<vendor>.json in the control repo,
    written by the worker that saw the refusal). work limits clear <vendor>: the limit was lifted early (topped up, reset):
    delete the record, so every worker uses the vendor again on its next pass."""
    from . import limits
    cfg, _, control = _ctx()
    control.refresh()
    if a.action == "clear":
        if not a.vendor:
            raise SystemExit("usage: work limits clear <vendor>")
        if control.clear_limit(a.vendor):
            print(f"cleared: {a.vendor} is used again from each worker's next pass (held reviews are sent by themselves)")
            return
        known = ", ".join(sorted(r["vendor"] for r in limits.read_all(control.root))) or "none"
        raise SystemExit(f"no usage limit is on record for {a.vendor} (on record: {known})")
    if a.action not in (None, "list") or a.vendor:
        raise SystemExit("usage: work limits [clear <vendor>]")
    from . import console as con
    held = control.limits()
    if not held:
        print("no vendor is over its usage limit")
        return
    w = con.width()
    print(f"{len(held)} vendor(s) over the usage limit")
    for _vendor, r in sorted(held.items()):
        print(con.fit(f"  {con.paint(limits.line(r), 'warn')}  (seen {con.clock(r.get('seen_at'))} on {r.get('by_host')}: "
                      f"{str(r.get('message') or '')[:120]})", w))
    print("\n" + con.paint("Next: ", "dim") + "work limits clear <vendor> once its limit is topped up or reset")


def cmd_demo(a):
    if a.scenario == "milestone":
        from .demo_milestone import run_milestone_demo
        run_milestone_demo(keep=a.keep)
        return
    from .demo import run_demo
    run_demo(keep=a.keep)


def cmd_labels(a):
    _, queue, _ = _ctx()
    queue.ensure_labels(a.repo)


def cmd_task_new(a):
    from .taskspec import DEFAULT_BUDGETS, TaskCard, filing_errors, split_joined
    cfg, queue, control = _ctx()
    budget = dict(DEFAULT_BUDGETS[a.size])
    for m in ("minutes", "tool_calls", "tokens", "files"):
        if getattr(a, m) is not None:
            budget[m] = getattr(a, m)
    data = {"type": a.type, "goal": a.goal, "acceptance": a.accept or [], "size": a.size,
            "scope": {"paths": a.paths or ["**"], "forbid": a.forbid or []}, "budget": budget,
            "requires": {"agent": a.agent, "caps": a.caps or []}, "depends_on": a.depends or [],
            "parallel_safe": not a.serial}
    if a.type == "job":
        data["job"] = {"runner": a.runner, "args": dict(kv.split("=", 1) for kv in a.arg or [])}
    try:
        card = TaskCard.model_validate(split_joined(data))      # --paths a,b,c is three paths (2026-11-10b)
    except ValueError as e:
        raise SystemExit(f"invalid card: {e}")
    refused = filing_errors(card, cfg, a.repo)
    if refused:
        raise SystemExit("refused: " + "; ".join(refused))
    _file_card(cfg, queue, control, a.repo, a.title, card, a.notes or "",
               a.state or ("ready" if card.claimable else "proposed"))


def _file_card(cfg, queue, control, repo: str, title: str, card, notes: str, state: str, warn: bool = True) -> tuple[int, str]:
    """File a card a person wrote or said yes to, approve it when `state` is ready and they may, and say what became of
    it. Returns (issue number, state)."""
    from .taskspec import filing_warnings, lint, overlap_warnings, render_body
    body = render_body(card, notes)
    n = queue.create(repo, title, body, ["fm:proposed"])
    held = None
    if state == "ready":                  # people configured: only someone who may release its team's cards does here
        from . import people
        held = people.check_card(cfg, control, queue, people.RELEASE, f"{repo}#{n}")
        if held:
            state = "proposed"
    changed = None
    if state == "ready":                  # created by a person at the terminal: approve it now
        from . import approval
        try:                              # ... the text they wrote, not whatever the issue holds a moment later
            approval.record_written(control, queue, repo, n, approval.signer(cfg), body, title)
            queue.set_state(repo, n, "ready")
        except approval.TextChanged as e:
            state, changed = "proposed", str(e)
    print(f"created {repo}#{n} [{card.size}] fm:{state}")
    if held:
        print(f"  not released: {held.removeprefix('refused: ')}")
    if changed:
        print(f"  not released: {changed}; read it, then work approve {repo}#{n}")
    try:
        wide = overlap_warnings(card, queue.list(repo), cfg, skip=(f"{repo}#{n}",))
    except Exception:
        wide = []
    for w in (lint(card) + filing_warnings(card, cfg, repo) if warn else []) + wide:
        print(f"  warning: {w}")
    return n, state


def _do_repo(cfg, named: str | None, cwd: str | None) -> tuple[str, Path | None]:
    """(repo, its checkout): the one named, else the configured repo this folder is a checkout of, else the only one."""
    from .setup import detect_repo
    names_ = [r.name for r in cfg.repos]
    if named and named not in names_:
        raise SystemExit(f"{named} is not a configured code repo ({', '.join(names_) or 'none is'}); add it with work team edit")
    for name in [named] if named else names_:
        found = detect_repo(cwd, [name])
        if found:
            return name, found["root"]
    if named or len(names_) == 1:
        return named or names_[0], Path(cwd) if cwd else None
    raise SystemExit("which repo? Run this inside a checkout of it, or pass --repo owner/name ("
                     + (", ".join(names_) or "no code repo is configured: work team edit") + ")")


def cmd_do(a):
    """work do: an agent drafts one card from a sentence, a person says yes, and it is filed and approved (draft.py)."""
    import subprocess

    from .draft import draft, show
    from .taskspec import CardError
    from .util import CommandError
    text = " ".join(a.text).strip()
    if not text:
        raise SystemExit('say what you want done: work do "fix the flaky login test"')
    cfg, queue, control = _ctx()
    repo, cwd = _do_repo(cfg, a.repo, a.cwd)
    vendor = a.vendor or (cfg.prefer or cfg.vendors or ["claude"])[0]
    if cwd is None and (cfg.adapters.get(vendor) or {}).get("kind") != "managed":
        raise SystemExit(f"{vendor} reads the code to write the card: run this inside a checkout of {repo}, or pass --cwd <checkout>")
    asks = sys.stdin is not None and sys.stdin.isatty()
    d, change = None, ""
    while True:
        print(f"{vendor} reads {repo} and {'changes' if d else 'drafts'} the card...", file=sys.stderr)
        try:
            d = draft(cfg, control, repo, text, vendor, cwd, d, change)
        except (CardError, CommandError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            raise SystemExit(f"nothing was filed: {' '.join(str(e).split())[:600]}")
        print("\n".join(show(d, cfg)))
        big = not d.card.claimable
        if not asks:
            break
        try:
            said = input(("It is too big for one run. File it, to be split? " if big else "File it and let a worker start? ")
                         + "[y/N, or say what to change] ").strip()
        except EOFError:
            said = ""
        if said.lower() in ("", "n", "no"):
            print("nothing was filed")
            return
        if said.lower() in ("y", "yes"):
            break
        text, change = (f"{text}\nThen changed: {change}" if change else text), said
    n, state = _file_card(cfg, queue, control, repo, d.title, d.card, d.notes, "ready" if asks and not big else "proposed",
                          warn=False)
    key = f"{repo}#{n}"
    _answer(cfg, "a free worker takes it on its next pass" if state == "ready" else
            "nothing runs yet" + ("" if asks else ": there is no terminal to ask you on"),
            f"work why {n if len(cfg.repos) == 1 else key} (where it stands)" if state == "ready" else
            f"work plan {key}" if big else f"work approve {key}")


def cmd_task_lint(a):
    from .taskspec import CardError, parse_card
    issue = cfg = control = None
    if a.file:
        body = Path(a.file).read_text(encoding="utf-8")
    else:
        cfg, queue, control = _ctx()
        issue = queue.get(*_key(a.target))
        body = issue.body
    try:
        card = parse_card(body)
    except CardError as e:
        from .taskspec import extract_yaml, repair_yaml
        fixed, changes = repair_yaml(extract_yaml(body) or "")
        lines = [f"INVALID: {e}"]
        if changes:
            lines.append("these lines would fix it:")
            lines += [f"  line {n}: {after.strip()}" for n, _, after in changes]
            if a.fix and a.file:
                Path(a.file).write_text(body.replace(extract_yaml(body), fixed, 1), encoding="utf-8")
                lines.append(f"fixed {a.file}")
        raise SystemExit("\n".join(lines))
    from .taskspec import filing_warnings, lint
    refused = _forbidden_acceptance(card, cfg, control, issue)
    if refused:
        raise SystemExit("\n".join(f"INVALID: {e}" for e in refused))
    print(f"OK: {card.type} size {card.size}" + ("" if card.claimable else " (must be decomposed with `work plan`)"))
    if cfg is None:
        try:
            from . import config
            cfg = config.load()
        except Exception:
            cfg = None                                 # no settings here: only the card itself is checked
    from . import teamchecks
    for line in teamchecks.lines(cfg, card) if cfg is not None else []:
        print(f"  {line}")
    for w in lint(card) + filing_warnings(card, cfg, issue.repo if issue is not None else None) + _milestone_warnings(a, card):
        print(f"  warning: {w}")


def _forbidden_acceptance(card, cfg=None, control=None, issue=None) -> list[str]:
    """Filing refusals for `work task lint` (taskspec.filing_errors): `[cards] forbid_acceptance`, comma-joined values
    and scope paths that match nothing in the repo. A Main red card the merge queue filed (and nobody edited since) is
    exempt from forbid_acceptance: it reruns the full check by design. A --file lint reads this machine's settings, if
    any, and has no repo to look in."""
    from . import approval, config
    from .taskspec import filing_errors
    if cfg is None:
        try:
            cfg = config.load()
        except Exception:
            cfg = None                             # no settings here: only the card itself is checked
    forbid = cfg is not None
    if issue is not None and control is not None:
        try:
            control.refresh()
            if approval.filed_by_merge_queue(control, issue):
                forbid = False
        except Exception:
            pass
    return filing_errors(card, cfg, issue.repo if issue is not None else None, forbid=forbid)


def _milestone_warnings(a, card) -> list[str]:
    """work task lint: a card that no milestone covers, or whose milestone starts nothing, waits without a word
    (2026-11-09: a capped milestone starved its cards silently)."""
    from . import forecast, mandate
    cfg = queue = control = None
    if not a.file:                                 # a --file lint reads nothing but the file
        try:
            cfg, queue, control = _ctx()
        except BaseException:
            pass
    ms = card.milestone
    if ms is None and queue is not None:
        try:
            repo, n = _key(a.target)
            ms = forecast.cards_for(queue.list(repo)).get(f"{repo}#{n}").milestone   # its own, a GitHub one or an ancestor's
        except Exception:
            pass
    if ms is None:
        where = f" (unless parent #{card.parent} has one)" if card.parent and a.file else ""
        return [f"no milestone{where}: no mandate covers it, so a correction of it is filed NOT APPROVED and waits "
                "for work approve, and no milestone view counts it; add `milestone:` (or [defaults] milestone in team.toml)"]
    out = []
    if cfg is not None and forecast.frozen(cfg, card.model_copy(update={"milestone": ms})):
        out.append(f"milestone {ms!r} is frozen: only P0 or hotfix cards run, so this card starves")
    if control is not None:
        try:
            control.refresh()
            m = mandate.active(control.mandates()).get(ms)
            blocked = mandate.vendor_block(cfg, card, m)
            if blocked:
                out.append(f"no agent may run it: {blocked}")
            if m:
                issues = [i for r in cfg.repos for i in queue.list(r.name)]
                st = mandate.status(m, issues, control.results(), {r["key"]: r for r in control.tasks()},
                                    getattr(cfg, "subscription", None))
                spent = next((l for l in st["limits"] if l["kind"] == "spend"), None)
                if spent:
                    out.append(f"milestone {ms!r} is CAPPED ({spent['detail']}): its mandate starts nothing, so this "
                               f"card starves until work mandate approve \"{ms}\" --max-usd ... (or it is revoked)")
        except Exception:
            pass
    return out


def cmd_plan(a):
    from .planner import plan, render_nodes
    cfg, queue, control = _ctx()
    if a.source:
        # a plain issue stays as its author wrote it: a new epic is planned from it (sources.py)
        from . import sources
        from .approval import signer
        if a.target:
            raise SystemExit("give the card to split, or --from <plain issue>, not both")
        try:
            repo, n = sources.adopt(cfg, queue, control, a.source, a.into, a.again, by=signer(cfg))
        except sources.SourceError as e:
            raise SystemExit(str(e))
        print(f"{a.source} is planned from as {repo}#{n} (it is not edited)")
        if a.no_plan:
            print(f"plan it when you are ready: work plan {repo}#{n}")
            return
    elif not a.target:
        raise SystemExit("give the card to split, or --from <plain issue>")
    else:
        repo, n = _key(a.target)
    nodes = plan(cfg, queue, control, repo, n, a.vendor, a.from_file, cwd=a.cwd, recursive=a.recursive)
    print(f"{repo}#{n} split into:")
    print("\n".join(render_nodes(nodes)))
    print(f"review them (work tree {repo}#{n}), then: work approve {repo}#{n}")


def _guard_release_tree(cfg, queue, control, repo: str, n: int) -> None:
    from . import people
    refused = people.tree_refusal(cfg, control, queue, repo, n)
    if refused:
        raise SystemExit(refused)


def _approved_lines(pinned: list, cfg=None) -> list[str]:
    """work approve: each released card with what it lets a worker execute (planner.what_runs)."""
    from .planner import what_runs
    out = []
    for issue, card in pinned:
        out.append(f"  #{issue.number} [{card.size}] {issue.title[:70]}")
        out += [f"      {line}" for line in what_runs(card, cfg)]
    return out


def _edited_lines(edited: list, cfg=None) -> list[str]:
    """work approve: each card edited since its approval, with what changed and what it runs now."""
    from .planner import text_change, what_runs
    out = []
    for issue, card, before in edited:
        out.append(f"#{issue.number} {issue.title[:70]} (fm:{issue.state}) was edited since it was approved:")
        if before and before[0] != issue.title:
            out.append(f"    title was: {before[0][:100]}")
        out += [f"    {line}" for line in text_change(before[1] if before else None, issue.body or "")]
        out.append("  it now runs:")
        out += [f"      {line}" for line in what_runs(card, cfg)]
    return out


def cmd_approve(a):
    """work approve: release the proposed cards under a card and say what each lets a worker run. A card already
    released whose text was edited since is approved again only after its change was shown and a person said yes:
    at the prompt on a terminal, or with --yes. --show does nothing and prints what would happen.
    2026-12-13: it printed issue numbers only, and approved every edited card under the target again unseen."""
    from .approval import signer
    from .planner import approve, repin_edited
    from .taskspec import CardError
    cfg, queue, control = _ctx()
    repo, n = _key(a.target)
    _guard_release_tree(cfg, queue, control, repo, n)
    by = signer(cfg)
    show, yes = getattr(a, "show", False), getattr(a, "yes", False)
    left: list = []
    pinned: list = []
    try:
        released, unplanned = approve(queue, repo, n, control, by, skipped=left, person=True, cfg=cfg, pinned=pinned,
                                      dry_run=show)
    except CardError as e:                          # no such issue (planner.listing_with): one line, no traceback
        raise SystemExit(str(e))
    skipped = []
    stale: list = []
    waiting: list = []                              # edited cards that were shown and not approved again

    def confirm(edited: list) -> list:
        for line in _edited_lines(edited, cfg):
            print(line)
        issues = [i for i, _, _ in edited]
        names = ", ".join(f"#{i.number}" for i in issues)
        if show:
            waiting.extend(issues)
            return []
        if yes:
            return issues
        if sys.stdin is not None and sys.stdin.isatty():
            try:
                said = input(f"Approve the text {names} {'has' if len(issues) == 1 else 'have'} now? [y/N] ")
            except EOFError:
                said = ""
            if said.strip().lower() in ("y", "yes"):
                return issues
        waiting.extend(issues)
        return []
    repinned = repin_edited(queue, repo, n, control, by, skipped, stale, confirm=confirm)
    if show:
        print(f"would release to fm:ready: {', '.join('#' + str(x) for x in released) or 'nothing'}")
    elif released or not repinned:
        print(f"released to fm:ready: {', '.join('#' + str(x) for x in released) or 'nothing'}")
    for line in _approved_lines(pinned, cfg):
        print(line)
    if stale:                                       # issue 123: say why workers may have refused an approved card
        print(f"the board listing had an older text of {', '.join('#' + str(x) for x in stale)}; "
              "refreshed it from GitHub, so workers judge the approved text")
    if repinned:
        print(f"re-approved after an edit: {', '.join('#' + str(x) for x in repinned)}")
        for line in _repinned_lines(control, repo, repinned):
            print(line)
    for num, why in skipped:
        print(f"  #{num}: {why}")
    for line in _approve_left_lines(left, released, repinned, skipped):
        print(line)
    if unplanned:
        print(f"still too big, plan these first: {', '.join('#' + str(x) for x in unplanned)}")
    from .approval import not_approved_note
    target = queue.get(repo, n)
    if not target.closed and target.state not in ("proposed", "planned", "accepted", "merged", "done", "cancelled"):
        note = not_approved_note(control, queue, f"{repo}#{n}").strip()
        if note:                                    # say it, never a quiet "nothing" (2026-11-09)
            why = dict(skipped).get(n)
            print(note.split("; run ")[0] + (f", and it was not re-approved: {why}" if why else "") + ".")
    for line in _vendor_warnings(cfg, queue, control, repo, n):
        print(line)
    if show:
        if waiting:
            print(f"would ask before approving the edited text of {', '.join('#' + str(i.number) for i in waiting)}")
        print("nothing was changed (--show)")
    elif released:
        from . import console as con
        print(con.paint("Next: ", "dim") + "work status --board (released cards wait under READY until a worker takes them)")
    from .planner import INVALID
    broken = [num for num, why in left if why.startswith(INVALID)]
    if broken:                                      # issue 111: fifteen such cards were skipped in a long listing
        raise SystemExit(f"{len(broken)} card(s) were NOT released because their text does not parse: "
                         f"{', '.join('#' + str(x) for x in broken)}. Fix the line named above in each, then run "
                         "work approve again.")
    if waiting and not show:
        raise SystemExit(f"NOT approved again: {', '.join('#' + str(i.number) for i in waiting)} (edited since approval, "
                         f"so nothing runs the new text). Read the change above, then: work approve {repo}#{n} --yes")


def _repinned_lines(control, repo: str, repinned: list) -> list[str]:
    """work approve: what builds the new text of each card approved again after an edit, by its state (the approval does
    not change the state; a ready card needs nothing). 2026-11-28: every such card was told "builds the new text after
    work retry", and `work retry` refuses a verified or running card."""
    out = []
    for x in repinned:
        key = f"{repo}#{x}"
        st = control.task(key).get("state")
        if st == "blocked":
            out.append(f"  #{x} is blocked: send it back to ready and the next run builds the new text (work retry {key})")
        elif st == "claimed":
            out.append(f"  #{x} is running: this run keeps the text it started with. Let it finish, or give the run up "
                       f"(work release {key}) and the next run builds the new text")
        elif st == "verified":
            out.append(f"  #{x} is verified: its commit was built from the old text. Build the new text on it with a "
                       f"correction (work correct {key} --note \"<what the new text asks for>\"), or cancel it "
                       f"(work cancel {key}) and file a new card")
    return out


def _approve_left_lines(left: list, released: list, repinned: list, skipped: list) -> list[str]:
    """work approve: why each card was not released (2026-11-27: "released to fm:ready: nothing" with no reason). When
    nothing was released every reason is shown; otherwise only the ones that are not "already released"."""
    said = set(repinned) | {num for num, _ in skipped}
    return [f"  #{num}: {why}" for num, why in left
            if num not in said and (not released or not why.startswith("already fm:"))]


def _vendor_warnings(cfg, queue, control, repo: str, n: int) -> list[str]:
    """work approve: an approved card whose milestone mandate allows none of the agents it can run on never starts."""
    from . import forecast, mandate
    from .planner import descendants, listing_with
    try:
        issues = listing_with(queue, repo, n)       # a card filed seconds ago is warned about too
        live = mandate.active(control.mandates())
    except Exception:
        return []
    if not live:
        return []
    cards = forecast.cards_for(issues)
    pool = [i for i in issues if i.number == n] + descendants(issues, n)
    out = []
    for i in pool:
        c = cards.get(i.key)
        if i.closed or c is None or not c.claimable:
            continue
        why = mandate.vendor_block(cfg, c, live.get(c.milestone))
        if why:
            out.append(f"WARNING: #{i.number} will not start: {why}")
    return out


def cmd_mandate(a):
    from . import mandate, people
    from .approval import signer as approver
    cfg, queue, control = _ctx()
    control.refresh()
    if a.action != "show" and people.configured(cfg):   # a milestone spans teams: the director or a coordinator
        refused = people.refusal(cfg, people.RELEASE, None, people.whoami(cfg), f"the milestone {a.milestone!r}")
        if refused:
            raise SystemExit(refused)
    if a.action in ("add-vendor", "remove-vendor"):
        if not a.milestone or not a.vendor:
            raise SystemExit(f"usage: work mandate {a.action} <milestone> <vendor>")
        ok, msg = mandate.set_vendors(control, a.milestone, approver(cfg),
                                      add=[a.vendor] if a.action == "add-vendor" else [],
                                      remove=[a.vendor] if a.action == "remove-vendor" else [])
        print(msg)
        raise SystemExit(0 if ok else 1)
    if a.action in ("approve", "revoke") and not a.milestone:
        raise SystemExit(f"work mandate {a.action} needs a milestone name")
    if a.action == "approve":
        try:
            out = mandate.approve(queue, control, cfg, a.milestone, approver(cfg), criteria=a.criteria,
                                  max_attempts=a.max_attempts, max_usd=a.max_usd,
                                  vendors=a.vendors.split(",") if a.vendors else None,
                                  auto_rebuild=False if a.no_auto_rebuild else None,
                                  max_corrections=a.max_corrections, reviews=a.require_review, launch=a.launch,
                                  walkthrough=a.walkthrough, known_gaps=a.known_gap, clear=getattr(a, "clear", None))
        except ValueError as e:
            raise SystemExit(str(e))
        m = out["mandate"]
        print(f"mandate approved for {a.milestone!r}: {len(m['cards'])} card(s) pinned, "
              f"released {', '.join(out['released']) or 'none'}")
        if out["blocked"]:
            print(f"blocked cards re-pinned (they run again on retry): {', '.join(out['blocked'])}")
        if out["not_pinned"]:
            print(f"NOT pinned, running or delivered (approve them again if their text changes): {', '.join(out['not_pinned'])}")
        if out["unplanned"]:
            print(f"still too big, plan these first: {', '.join(out['unplanned'])}")
        print("policy: " + json.dumps(m["policy"]))
        if out.get("cleared"):
            print(f"cleared: {', '.join(out['cleared'])}")
        if out.get("kept"):
            print(f"kept from the previous approval (not given now): {', '.join(out['kept'])}")
        for c in m.get("criteria") or []:
            print(f"  criterion: {c}")
        return
    if a.action == "revoke":
        ok = control.revoke_mandate(a.milestone, approver(cfg))
        print("revoked; running tasks finish, nothing new starts under it" if ok else f"no active mandate for {a.milestone!r}")
        raise SystemExit(0 if ok else 1)
    rows = [m for m in control.mandates() if not a.milestone or m["milestone"] == a.milestone]
    if not rows:
        print("no mandates")
    for m in rows:
        print(f"{m['milestone']}: {'REVOKED' if m.get('revoked') else 'active'}, approved by {m['by']} at {m['at']}, "
              f"{len(m['cards'])} card(s); policy {json.dumps(m['policy'])}")
        for c in m.get("criteria") or []:
            print(f"  - {c}")


def cmd_review(a):
    """work review: a specialist's verdict on one exact commit of the current candidate."""
    from . import accept, mandate
    cfg, queue, control = _ctx()
    control.refresh()
    repo, n = _key(a.key)
    try:
        who = accept.identity(cfg)
    except accept.IdentityError as e:
        raise SystemExit(str(e))
    from . import people
    if people.configured(cfg) and who.lower() not in {r.lower() for r in people.reviewers(cfg)}:
        # a verdict counts toward acceptance (a required review that passes lets a lead accept), so with people
        # configured it is recorded by someone who is a reviewer: the director, a team owner, or one listed
        raise SystemExit(f"refused: only a reviewer ({', '.join(people.reviewers(cfg)) or 'nobody is named'}) records a "
                         f"review verdict; you are {who}. Ask one of them, or see `work whoami`.")
    from .state import check_verdict, resolve_sha
    followup, err = check_verdict(a.verdict, getattr(a, "followup", None))
    err = err or mandate.check_followup(queue, a.key, followup)
    if err:
        raise SystemExit(f"refused: {err}")
    a.sha = resolve_sha((control.task(a.key).get("verified") or {}).get("sha"), a.sha)
    ok, msg = control.add_review(a.key, a.sha, who, a.role, a.verdict, a.note or "",
                                 **({"followup": followup} if followup else {}))
    print(msg)
    if not ok:
        raise SystemExit(1)
    key, why = mandate.settle(queue, control, cfg, a.key, a.sha)
    if why == "no defect on this commit":
        return
    if key and mandate.needs_approval(why):
        print(f"WARNING: {why}.")
    elif key:
        print(f"correction {key}: {why}" if why else f"correction {key} filed with every finding on this commit")
    elif mandate.is_waiting(why):
        print(f"no correction yet: {why}")
    elif mandate.left_out(why):                         # the commit's correction is running or built: say so, file nothing
        print(f"WARNING: {why}.")
    else:
        print(f"WARNING: NO CORRECTION WAS FILED: {why}.\n"
              f"Nothing will fix this defect on its own; it stays on your desk. File one with "
              f"work correct {a.key} --review <file>, or accept anyway with work accept {a.key} --sha {a.sha} --override-defect.")


def cmd_review_again(a):
    """work review-again <card> [--role ROLE]: send a dispatched review again without cancelling the card. Each review of the
    verified commit that has no verdict starts with no attempts used and no wait; one that is running is left alone.
    It only re-runs the reviewer: nothing here records a verdict."""
    cfg, queue, control = _ctx()
    control.refresh()
    from . import accept, people
    try:
        who = accept.identity(cfg)
    except accept.IdentityError as e:
        raise SystemExit(str(e))
    _guard_card(cfg, queue, control, people.RELEASE, a.key)
    rec = control.task(a.key)
    if rec.get("state") != "verified":
        raise SystemExit(f"refused: {a.key} is {rec.get('state') or 'not started'}; only a verified card has a review to send again")
    roles = control.review_again(a.key, a.role, who)
    if not roles:
        sha = (rec.get("verified") or {}).get("sha")
        known = [r for r, d in (rec.get("review_dispatch") or {}).items() if isinstance(d, dict) and d.get("sha") == sha]
        raise SystemExit(f"nothing to send again for {a.key}: " + (f"{', '.join(known)} already has a verdict or is running now"
                                                                  if known else "no review was dispatched for its verified commit yet"
                                                                  " (a worker does that on its own)"))
    print(f"{a.key}: the {', '.join(roles)} review will be dispatched again by the next worker pass")


def cmd_correct(a):
    """work correct <n> --review <file>: file one correction from a reviewer's verdict.json or notes, with or without
    a mandate (your command is the approval). A verified card gets `fixes:`, an accepted one `corrects:`."""
    from . import accept, mandate, people
    cfg, queue, control = _ctx()
    control.refresh()
    _guard_card(cfg, queue, control, people.RELEASE, a.key)     # it files a card and approves it: as `work approve` does
    try:
        who = accept.identity(cfg)
    except accept.IdentityError as e:
        raise SystemExit(str(e))
    review = mandate.read_review_file(a.review) if a.review else {"verdict": "defect", "note": a.note or "", "defects": []}
    if not review["note"]:
        raise SystemExit("nothing to correct: give --review <file> or --note \"...\"")
    from .state import passed
    if passed(review["verdict"]):
        raise SystemExit(f"{a.review} is a {review['verdict']} verdict; nothing to correct")
    rec = control.task(a.key)
    st, sha = rec.get("state"), (rec.get("verified") or {}).get("sha")
    role = a.role
    if st == "verified" and sha:
        ok, msg = control.add_review(a.key, sha, who, role, "defect", review["note"])
        print(msg)
        if not ok:
            raise SystemExit(1)
        key, why, outcome = mandate.correct_as_person(queue, control, cfg, a.key, sha, who, a.now, "work correct")
        if outcome == "approved":                           # your command is the approval
            print(f"no new correction: your finding was {mandate.JOINED} {key}, which has not started; its new text is "
                  "approved by you" if mandate.joined(why) else
                  f"correction {key} filed and approved by you (no mandate covers {a.key})")
        elif outcome == "filed":
            print(f"no new correction: {why}" if mandate.joined(why) else
                  f"correction {key} filed" + (f" ({why})" if why else ""))
        elif outcome == "waiting":
            print(f"recorded; {why} (add --now to file at once)")
        elif outcome == "left_out":
            raise SystemExit(f"recorded, but {why}.")
        else:
            print(f"correction {key} filed (approved by you; {why})")
    elif st in ("accepted", "merged", "done"):
        key = mandate.file_correction(queue, control, a.key, [{"role": role, "by": who, "note": review["note"]}],
                                      f"work correct by {who}", f"owner:{who}", accepted=True)
        print(f"correction {key} filed (corrects the accepted commit)")
    else:
        raise SystemExit(f"{a.key} is {st or 'not started'}: only a verified or accepted task can be corrected")


def cmd_rule(a):
    """work rule add|list|remove: the owner's standing rules, held against every unfinished card's runs and reviews."""
    from . import accept, standing
    from .taskspec import CardError, parse_card
    cfg, queue, control = _ctx()
    control.refresh()
    if a.sub == "list":
        found = standing.rules(cfg, control.root)
        for r in found:
            where = f"  paths={','.join(r['paths'])}" if r.get("paths") else ""
            teams = f"  teams={','.join(r['teams'])}" if r.get("teams") else ""
            print(f"{r['id']}  {r['text']}{where}{teams}  ({r['source']}, {r.get('by', '')})")
        if not found:
            print("no standing rules (work rule add \"...\")")
        return
    _guard_settings(cfg)                           # a standing rule is a team setting: the same as [[standing]] in team.toml
    if a.sub == "remove":
        if not a.text:
            raise SystemExit("work rule remove <id> (see work rule list)")
        print("removed" if standing.remove(control, a.text) else f"no rule {a.text} in {standing.FILE} "
              "(rules in team.toml are removed there)")
        return
    if not a.text:
        raise SystemExit('work rule add "no foot stripe on the boots" [--paths "Assets/Characters/**"] [--team art]')
    try:
        who = accept.identity(cfg)
    except accept.IdentityError:
        who = cfg.host
    rule = standing.add(control, a.text, who, a.paths, a.team)
    print(f"standing rule {rule['id']} added: every run and review of a card it reaches is held to it")
    reached = 0
    for r in cfg.repos:
        for i in queue.list(r.name):
            if i.closed or i.finished or i.state in ("accepted", "merged", "done", "cancelled", "superseded"):
                continue
            try:
                card = parse_card(i.body)
            except CardError:
                continue
            if not standing.applicable([rule], list(card.scope.paths), card.team):
                continue
            reached += 1
            if not a.quiet:
                queue.comment(i.repo, i.number, f"📌 Workcard: new standing rule, binding on this card from its next run "
                                                f"and review:\n\n> {rule['text']}")
    print(f"it reaches {reached} unfinished card(s)" + ("" if a.quiet else "; each got a comment"))


def cmd_feedback(a):
    """work feedback: what the owner found playing the build, turned into a correction of the candidate."""
    import secrets
    from . import accept, forecast, mandate
    cfg, queue, control = _ctx()
    control.refresh()
    _guard_team(cfg, f"the milestone {a.milestone!r}")           # it files a correction the mandate approves
    try:
        who = accept.identity(cfg)
    except accept.IdentityError as e:
        raise SystemExit(str(e))
    m = mandate.active(control.mandates()).get(a.milestone)
    if not m:
        raise SystemExit(f"no active mandate for {a.milestone!r}: approve one with work mandate approve")
    issues = [i for r in cfg.repos for i in queue.list(r.name)]
    keys = mandate.chain(issues, forecast.cards_for(issues), a.milestone)
    if not keys:
        raise SystemExit(f"{a.milestone!r} has no candidate yet (no integrator card)")
    key, why = mandate.correct(queue, control, cfg, m, keys[-1], a.text, f"owner feedback by {who}")
    entry = {"id": secrets.token_hex(3), "milestone": a.milestone, "text": a.text, "by": who, "at": iso_now(), "head": keys[-1],
             "correction": key, "refused": None if key else why}
    control.add_feedback(a.milestone, entry)             # kept even when no correction could be made
    if key:
        print(f"recorded. Correction {key} is queued on top of {keys[-1]}; a replacement build follows when it verifies.")
    else:
        print(f"recorded, but no correction was created: {why}. Your decision is needed.")


def iso_now() -> str:
    from .util import iso
    return iso()


def cmd_handoff(a):
    control = _ctx()[2]
    control.refresh()
    rows = [h for h in control.handoffs() if not a.milestone or h["milestone"] == a.milestone]
    if not rows:
        print("no playable build yet")
    for h in rows[-3:]:
        print(f"{h['milestone']} at {h['sha']}  ({h['at']})")
        for label, val in (("artifact", ", ".join(h["artifacts"])), ("branch", h.get("branch") or ""), ("launch", h["launch"])):
            if val:
                print(f"  {label}: {val}")
        for step in h["walkthrough"]:
            print(f"  click: {step}")
        for gap in h["known_gaps"]:
            print(f"  gap: {gap}")


def cmd_tree(a):
    """work tree <n> (2026-11-27): the counts first, then one aligned line per card (key, size, state, title), cut to the
    window, and the next command last. The MCP foreman_tree tool keeps planner.tree_lines."""
    from . import console as con
    from .planner import listing_with
    from .taskspec import CardError
    cfg, queue, _ = _ctx()
    repo, n = _key(a.target)
    try:
        issues = listing_with(queue, repo, n)       # an issue filed seconds ago is not in the listing yet
    except CardError as e:
        raise SystemExit(str(e))
    print("\n".join(tree_view(issues, repo, n, con.repo_names(cfg), con.width())))


def tree_view(issues, repo: str, number: int, repos: list[str], w: int | None = None) -> list[str]:
    from . import console as con
    from .planner import _index
    from .taskspec import CardError, parse_card
    by_num, kids = _index(issues)
    if number not in by_num:
        raise SystemExit(f"no issue {repo}#{number}")
    rows, states, seen = [], {}, set()

    def walk(k: int, depth: int) -> None:
        i = by_num[k]
        seen.add(k)
        try:
            size = parse_card(i.body).size
        except CardError:
            size = "?"
        if depth:
            states[i.state or "?"] = states.get(i.state or "?", 0) + 1
        style = {"blocked": "err", "ready": "ok", "claimed": "warn", "verified": "accent", "accepted": "accent"}.get(i.state or "")
        state = con.paint(i.state or "?", style) if style else (con.paint(i.state or "?", "dim")
                                                               if i.state in ("merged", "done", "cancelled") else (i.state or "?"))
        rows.append(["  " * depth + con.paint(con.short_key(i.key, repos), "bold"), size, state, i.title])
        for c in sorted(kids.get(k, []), key=lambda x: x.number):
            if c.number not in seen:                 # a cycle of parents is shown once
                walk(c.number, depth + 1)
    walk(number, 0)
    order = ("claimed", "verified", "accepted", "blocked", "ready", "proposed", "merged", "done", "cancelled")
    summary = con.sep().join(f"{states[s]} {s}" for s in sorted(states, key=lambda s: order.index(s) if s in order else 99))
    out = [con.fit(f"{len(rows) - 1} card(s) under {con.short_key(f'{repo}#{number}', repos)}" + (f": {summary}" if summary else ""), w), ""]
    out += [con.fit(x, w) for x in con.columns(rows)]
    nxt = (f"work approve {number}" if states.get("proposed") else "work status --board" if len(rows) > 1 else f"work why {number}")
    return out + ["", con.paint("Next: ", "dim") + nxt + con.sep() + "work why <n> for one card"]


def cmd_mcp(a):
    from .mcp_server import serve
    serve()


def cmd_integrate(a):
    from . import integrations
    for line in integrations.install(a.target, force=a.force, out=a.out):
        print(line)


def cmd_worker(a):
    import time
    from . import config
    from .worker import Worker

    def log(msg):
        print(msg, flush=True)
        with open(config.home() / "worker.log", "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    while True:
        cfg = config.load()
        cfg.home.mkdir(parents=True, exist_ok=True)
        try:
            Worker(cfg, log=log).serve(once=a.once)      # Ctrl+C: finish running tasks; twice: abandon
            return
        except Exception as e:
            if not a.supervise:
                raise
            log(f"worker crashed ({type(e).__name__}: {e}); restarting in 30s")
            time.sleep(30)


def cmd_status(a):
    """work status: the machines (2026-11-27). --board: the cards, grouped by who acts next; --all with them: merged,
    cancelled and planned too; -v: each machine's details, the claims and the full spend; --full: the classic listing
    (what the MCP foreman_status tool returns)."""
    from . import config
    from .control import ControlRepo
    from .queue import make_queue
    cfg = config.load()
    queue, control = make_queue(cfg, fresh_s=STATUS_FRESH_S), ControlRepo(cfg)
    from . import ui
    if getattr(a, "full", False):
        from .board import status_lines
        ui.mark("status")
        print(ui.board(status_lines(cfg, queue, control, a.repo, a.all)))
        return
    from . import console, statusview
    facts = statusview.gather(cfg, queue, control, a.repo)
    w = console.width()
    if getattr(a, "board", False) or a.cmd == "board" or a.all:
        lines = statusview.board_lines(cfg, facts, include_all=a.all, w_=w)
    else:
        held = None
        if getattr(a, "verbose", False):             # walks the folders: only when asked for
            from . import worktrees
            held = worktrees.finished_usage(cfg, control, {})
        lines = statusview.status_lines(facts, verbose=getattr(a, "verbose", False), w_=w, worktrees=held)
    print("\n".join(lines))


def cmd_events(a):
    from . import events
    _, _, control = _ctx()
    try:
        events.follow(control, states=a.state, repo=a.repo, since=a.since or "", exec_=a.exec_, follow_=a.follow,
                      interval=a.interval, as_json=a.json)
    except KeyboardInterrupt:
        pass


def cmd_why(a):
    """work why <n> (2026-11-27): the answer first (who moves next and why), then what stops it, then the machines'
    reasons with identical ones merged, and the next command last. -v: every line `explain` gives, idle notes too."""
    from .why import explain
    cfg, queue, control = _ctx()
    detail: dict = {}
    lines = explain(cfg, queue, control, a.key, detail)
    if not detail:
        print("\n".join(lines))
        return
    print("\n".join(why_lines(cfg, a.key, detail, verbose=bool(getattr(a, "verbose", False)))))


_HOST_NOTE = re.compile(r"^([A-Za-z0-9_.-]+): (.*?)( \(as of [^)]*\))?$")


def why_lines(cfg, key: str, d: dict, verbose: bool = False, w: int | None | str = "auto") -> list[str]:
    """`work why` from explain()'s facts. Pure, so tests feed it. Default: idle notes about the machines are left out
    and one reason that several machines give is one line; -v keeps every line as explain() has it."""
    from . import console as con
    from .why import NOTE, OK, RUN, STOP, WARN, is_idle_note
    repos = con.repo_names(cfg)
    w = con.width() if w == "auto" else w
    sk = lambda t: con.short_keys(t, repos)
    fit = (lambda t: sk(t)) if verbose else (lambda t: con.fit(sk(t), w))
    move = d.get("move") or {}
    out = [fit(con.paint(con.short_key(key, repos), "bold") + "  " + d.get("title", ""))]
    if d.get("source"):                                  # an epic planned from a plain issue (sources.py)
        out.append(fit("  " + con.paint("planned from: ", "accent") + str(d["source"])))
    if move.get("who"):
        out.append(fit("  " + con.paint("next move: ", "accent") + f"{move['who']}: {move.get('why')}"))
    marks = {STOP: ("fail", "err"), WARN: ("warn", "warn"), RUN: ("run", "accent"), OK: ("ok", "ok"), NOTE: ("dot", "dim")}
    hosts = {str(h) for h in d.get("hosts") or []}
    per_text: dict[str, list[str]] = {}
    shown: list = []
    for icon, text in d.get("findings") or []:
        if not verbose and icon == NOTE and is_idle_note(text):
            continue
        m = _HOST_NOTE.match(text) if icon == NOTE and not verbose else None
        if m and m.group(1) in hosts:
            seen = per_text.setdefault(m.group(2), [])
            if not seen:
                shown.append((icon, None, m.group(2)))
            seen.append(m.group(1))
            continue
        shown.append((icon, text, None))
    for icon, text, merged in shown:
        if merged is not None:
            who = per_text[merged]
            text = f"{'every machine' if len(who) > 2 else ', '.join(who)}: {merged}"
        name, style = marks.get(icon, ("dot", "dim"))
        out.append(fit(f"  {con.paint(con.sym(name), style)} {text}"))
    out += [fit(x) for x in d.get("extra") or []]
    out.append(fit(con.paint(f"  {d.get('label', '')}", "dim")))
    nxt = _why_next(key, d)
    if nxt:
        out += ["", con.paint("Next: ", "dim") + nxt]
    return out


def _why_next(key: str, d: dict) -> str:
    """The command to run next after `work why`: the card it waits for, the approval, the retry, the desk."""
    from .why import STOP
    n = key.rpartition("#")[2]
    st, move = d.get("state"), d.get("move") or {}
    stops = " ".join(t for icon, t in d.get("findings") or [] if icon == STOP)
    if d.get("issue_state") == "proposed" and st in (None, "proposed"):
        return f"work approve {n}"
    if st in (None, "ready"):
        m = re.search(r"#(\d+)", stops)
        if m and "wait" in stops:
            return f"work why {m.group(1)}"
        if "approve" in stops.lower():
            return f"work approve {n}"
        return "work status (the machines)"
    if st == "blocked":
        return f"work retry {n} (once the cause is fixed)"
    if st == "verified" and move.get("who") == "you":
        return "work studio (the accept command is on your desk)"
    if st == "claimed":
        return "work status"
    return ""


def cmd_release(a):
    from . import people
    cfg, queue, control = _ctx()
    _guard_card(cfg, queue, control, people.RELEASE, a.key)
    control.force_release(a.key)
    repo, n = _key(a.key)
    queue.set_state(repo, n, "ready")
    print(f"released {a.key} and set it back to fm:ready")


def cmd_stats(a):
    from .planner import calibrate
    _, _, control = _ctx()
    control.refresh()
    results = control.results()
    print(f"{len(results)} runs recorded; pass rate "
          f"{(sum(r.get('ok', False) for r in results) / len(results) * 100 if results else 0):.0f}%")
    for size, b in calibrate(results).items():
        print(f"  {size:<5} {b['source']:<10} n={b['samples']:<4} minutes={b['minutes']} "
              f"tool_calls={b['tool_calls']} tokens={b['tokens']:,} files={b['files']}"
              + (f"  from {', '.join(b['setups'])}" if b.get("setups") else ""))
    from . import money
    cfg = _ctx()[0]
    print("average cost per task (billed = API key or Managed Agents; plan = subscription list-price equivalent, "
          "not billed; Codex and cloud sessions are plan usage measured in tokens only):")
    for size in ("S", "M", "L", "epic"):
        rows = [r for r in results if r.get("size") == size and r.get("type") == "agent"]
        for kind, label in ((money.API, "billed"), (money.SUBSCRIPTION, "plan  ")):
            costs = [float(r["cost_usd"]) for r in rows if r.get("cost_usd")
                     and (r.get("billing") or money.billing(cfg, r.get("vendor"))) == kind]
            if costs:
                sign = "$" if kind == money.API else "≈$"
                print(f"  {size:<5} {label} n={len(costs):<4} avg={sign}{sum(costs) / len(costs):.2f}  "
                      f"total={sign}{sum(costs):.2f}")
        unreported = sum(1 for r in rows if r.get("cost_usd") is None)
        if unreported:
            print(f"  {size:<5} {unreported} run(s) measured in tokens only (Codex, cloud sessions)")
    if a.by:
        _stats_by(a.by, results)
    if a.reviews:
        from .reviewvalue import lines, review_value
        print()
        print("\n".join(lines(review_value(control.tasks(), results, control.lead_runs()))))
        from .reviewvalue import trial_lines, trial_value
        from .studio import teams
        for line in trial_lines(trial_value(control.tasks()), {t.id: t.name for t in teams(cfg).values() if t.trial}):
            print(line)


def _stats_by(by: str, results: list[dict]) -> None:
    from . import config, forecast
    cfg, queue, control = _ctx()
    issues = [i for r in cfg.repos for i in queue.list(r.name)]
    table = forecast.costs(issues, results, cfg)["by_feature" if by == "feature" else "by_milestone"]
    print(f"\ncost by {by}:  billed $ · plan usage ≈$ (not billed)")
    for row in table:
        label = f"{row['name']} {row.get('title', '')}".strip()
        print(f"  {label[:44]:<44} ${row['billed']:>8.2f}  ≈${row['equivalent']:>8.2f}  {row['tokens']:>11,} tokens  "
              f"{row['passed']}/{row['runs']} runs passed")
    if by == "milestone":
        up = [w for w in control.workers() if w and not config.worker_silent(cfg, w)]
        from .why import agent_capacity
        capacity = sum(agent_capacity(w) for w in up) or 1
        print(f"\nforecast (capacity {capacity} agent slot(s), {cfg.forecast.get('hours_per_day', 8)} h/day):")
        for m in forecast.forecast(cfg, issues, results, capacity):
            when = f"p50 {m['p50']}  p85 {m['p85']}" if m["p50"] else "-"
            print(f"  {m['name'][:28]:<28} {m['done']}/{m['scope']} done  due {m['due'] or '-':<10}  {when:<28}  {m['status']}")


# -- agent commands (run inside a task worktree) ----------------------------------------------
def _runtool(fn, *args):
    from .runtools import NotInRun
    try:
        print(fn(*args))
    except NotInRun as e:
        raise SystemExit(str(e))


def cmd_budget(a):
    from . import runtools
    _runtool(runtools.budget)


def cmd_checkpoint(a):
    from . import runtools
    _runtool(runtools.checkpoint, a.text)


def cmd_note(a):
    from . import runtools
    _runtool(runtools.note, a.text)


def cmd_verdict(a):
    from . import runtools
    defects = [dict(zip(("what", "where", "evidence"), [x.strip() for x in d.split("|", 2)])) for d in a.defect or []]
    if not a.note and not defects:
        raise SystemExit("give --note, and for a defect each finding with --defect \"what|where|evidence\"")
    _runtool(lambda result, note: runtools.verdict(result, note, defects=defects, followup=a.followup,
                                                        followup_notes=a.followup_note),
             a.result, a.note or "")


def cmd_triage(a):
    from . import runtools
    if a.action != "amend" and not (a.replace_check or a.add_scope):
        return _runtool(runtools.triage, a.action, a.note)
    from . import amend
    _runtool(lambda action, note: runtools.triage(action, note, amend=amend.from_args(a.replace_check, a.add_scope)),
             a.action, a.note)


def cmd_director(a):
    from . import director, runtools
    raw = director.from_args(a.action, a.note, a.replace_check, a.add_scope, a.team, a.host, a.role, a.key, a.by)
    _runtool(lambda action, note: runtools.director(action, note, amend=raw.get("amend"), role=raw.get("role"),
                                                    target=raw.get("target"), by=raw.get("by")),
             a.action, a.note)


def cmd_done(a):
    from . import runtools
    _runtool(runtools.done, a.summary)


def cmd_ask(a):
    """work ask: the build agent ends its run on a question only a person can answer (questions.py)."""
    from . import runtools
    _runtool(lambda: runtools.ask(a.question, a.context or "", a.option or []))


def cmd_answer(a):
    """work answer <card> ["<answer>"] [--option N]: a person answers the question a card stopped on."""
    from . import actions
    from .util import slow_step
    option, text = None, a.text
    if a.option:
        # `--option 2 "a remark"`: the remark is taken with the option. Before Python 3.12 argparse gives a positional
        # that follows an option to nobody ("unrecognized arguments"), so the answer's text may stand in either place.
        try:
            option = int(a.option[0])
        except ValueError:
            raise SystemExit(f"--option takes the number of one of the question's options, not {a.option[0]!r}")
        text = " ".join(x for x in (text, " ".join(a.option[1:])) if x) or None
    cfg, queue, control = _ctx()
    repo, n = _key(a.key)
    with slow_step(_say, "updating the GitHub issue..."):
        ok, msg = actions.answer(cfg, queue, control, f"{repo}#{n}", text, option)
    _answer(cfg, msg, f"work why {n} (where it stands)" if ok else None)
    raise SystemExit(0 if ok else 1)


def cmd_hook(a):
    from .hooks import handle
    out, err, code = handle(a.vendor, a.event, sys.stdin.read())
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    raise SystemExit(code)


def _version() -> str:
    """`0.1.243 (abc1234)`: the last number is the count of commits on main (version.py), the commit says which."""
    from .update import version_line
    return version_line().split(" ", 1)[1]


START_HERE = [("work demo", "the whole flow in a local sandbox, about a minute, no tokens"),
              ("work setup", "set up this machine (control repo, labels, apps, background worker)"),
              ("work status", "the machines: what each builds, and why a free slot is idle"),
              ("work status --board", "the cards, grouped by who acts next"),
              ("work doctor", "check this machine and say how to fix each problem"),
              ("work dashboard", "everything at a glance in the browser"),
              ("work --help", "every command")]


def cmd_splash(p: argparse.ArgumentParser) -> None:
    """Bare `work`: the wordmark and where to start on a terminal; the usual usage error everywhere else."""
    from . import ui
    if not ui.enabled():
        p.error("the following arguments are required: cmd")
    ui.banner()
    print(ui.rule("START HERE"))
    print(ui.splash(START_HERE))
    print()


COMMAND_GROUPS = (
    ("everyday", ("status", "board", "studio", "why", "tree", "dashboard", "events", "limits", "locks", "whoami")),
    ("cards", ("do", "task", "plan", "approve", "recipe", "mandate", "retry", "answer", "pin", "cancel", "land", "mark-done", "release", "lock", "unlock",
               "rule", "feedback", "handoff", "stats", "baselines")),
    ("reviews", ("accept", "review", "review-again", "correct")),
    ("this machine", ("pause", "resume", "worker", "update", "doctor", "gc")),
    ("setup", ("setup", "init", "team", "labels", "integrate", "notify", "demo", "unity")),
    ("used by agents and tools", ("budget", "checkpoint", "note", "done", "ask", "verdict", "triage", "director", "measure",
                                  "hook", "mcp")),
)


class GroupedParser(argparse.ArgumentParser):
    """`work --help` with the commands under a few headings (2026-11-27: one flat list of 50 was hard to read). Only the
    help text changes; parsing is argparse's own. A command no group names is listed under "other"."""

    def format_help(self) -> str:
        subs = next((x for x in self._actions if isinstance(x, argparse._SubParsersAction)), None)
        if subs is None:
            return super().format_help()
        helps = {c.dest: c.help or "" for c in subs._choices_actions}
        width = max((len(n) for n in helps), default=10) + 2
        out = [self.format_usage().rstrip(), "", self.description or ""]
        listed = set()
        for title, cmds in COMMAND_GROUPS + (("other", tuple(n for n in helps if not any(n in g for _, g in COMMAND_GROUPS))),):
            cmds = [n for n in cmds if n in helps]
            if not cmds:
                continue
            out += ["", f"{title}:"] + [f"  {n:<{width}}{helps[n]}" for n in cmds]
            listed.update(cmds)
        fmt = self._get_formatter()
        fmt.start_section("options")
        fmt.add_arguments(self._optionals._group_actions)
        fmt.end_section()
        out += ["", fmt.format_help().strip(), "", "work <command> --help shows one command's options."]
        return "\n".join(out) + "\n"


def build_parser() -> argparse.ArgumentParser:
    p = GroupedParser(prog="work", description="Workcard: quantified parallel agent work")
    p.add_argument("--home", help="Workcard home for this command (default: WORKCARD_HOME, FOREMAN_HOME, ~/.workcard, or an existing ~/.foreman)")
    p.add_argument("--plain", action="store_true", help="no colour and ASCII symbols (also WORKCARD_PLAIN=1 or NO_COLOR=1)")
    p.add_argument("--version", action="version", version=f"workcard {_version()}")
    sub = p.add_subparsers(dest="cmd", metavar="<command>", parser_class=argparse.ArgumentParser)

    s = sub.add_parser("setup", help="set up this machine: config, control repo, labels, apps, background worker")
    s.add_argument("--control", help="control repo: owner/name (asks before creating one that is missing), git URL or local path")
    s.add_argument("--create-control", action="store_true",
                   help="create the control repo as a private repository when it does not exist, without asking")
    s.add_argument("--repo", action="append", default=[], help="owner/name of a code repo to serve (repeatable)")
    s.add_argument("--host", help="name for this machine (default: hostname)")
    s.add_argument("--yes", "-y", action="store_true",
                   help="accept all defaults, no questions; never creates a control repo (see --create-control)")
    s.add_argument("--no-integrate", action="store_true", help="skip installing into Claude Code / Codex")
    s.add_argument("--service", action="store_true", help="install the background worker without asking")
    s.add_argument("--no-service", action="store_true", help="do not install the background worker")
    s.add_argument("--queue", choices=["github", "file"],
                   help="where cards are kept (default: what this machine's worker.toml says, else github)")
    s.add_argument("--queue-path", help="the folder for --queue file")
    s.add_argument("--kind", choices=["unity", "other"],
                   help="for a new team.toml: `unity` protects scenes, prefabs and art from agent edits ([defaults] forbid), "
                        "`other` protects nothing. Left out: decided from the checkout you run it in, else asked")
    s.set_defaults(fn=cmd_setup)

    s = sub.add_parser("init", help="(older name) non-interactive setup without apps or service")
    s.add_argument("--control", required=True, help="the control repo: owner/name, a git URL or a local path")
    s.add_argument("--create-control", action="store_true",
                   help="create the control repo as a private repository when it does not exist")
    s.add_argument("--repo", action="append", default=[], help="owner/name of a code repo to serve (repeatable)")
    s.add_argument("--vendor", action="append", help="ignored: vendors are detected")
    s.add_argument("--host", help="name for this machine (default: hostname)")
    s.add_argument("--queue", choices=["github", "file"],
                   help="where cards are kept (default: what this machine's worker.toml says, else github)")
    s.add_argument("--queue-path", help="the folder for --queue file")
    s.add_argument("--force", action="store_true", help="ignored: setup keeps an existing worker.toml")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("doctor", help="check this machine and say how to fix each problem")
    s.add_argument("--offline", action="store_true", help="skip network checks")
    s.add_argument("--brief", action="store_true",
                   help="the counts and only the problems and warnings, similar ones grouped (shown after work update)")
    s.add_argument("-v", "--verbose", action="store_true", help="every check, the passing ones too")
    s.add_argument("--clear-suspect", metavar="HOST[:CAP]",
                   help="clear a host marked suspect (its checks failed where other hosts passed), for one capability or all")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("mark-done", help="a card for a person (requires.agent: human) is done: close it and let its dependents start")
    s.add_argument("key", metavar="KEY", help="owner/repo#number")
    s.add_argument("--note", help="what was done or found; goes into the issue comment")
    s.set_defaults(fn=cmd_mark_done)

    s = sub.add_parser("gc", help="free the disk now: remove the worktrees of finished cards and old failed runs")
    s.add_argument("-n", "--dry-run", action="store_true", help="list what would be removed and how much space it holds; remove nothing")
    s.set_defaults(fn=cmd_gc)

    team = sub.add_parser("team", help="shared settings for all machines (team.toml in the control repo)")
    team_sub = team.add_subparsers(dest="sub", required=True)
    team_sub.add_parser("show").set_defaults(fn=cmd_team)
    s = team_sub.add_parser("edit")
    s.add_argument("--file", help="replace team.toml with this file instead of opening an editor")
    s.set_defaults(fn=cmd_team)
    s = team_sub.add_parser("set", help="set one key, e.g. work team set cards.max_correction_depth 3 or work team set "
                                         "prefer '[\"codex\", \"claude\"]' (VALUE is TOML: '\"propose\"', 2, true, "
                                         "'[\"a\", \"b\"]'); comments and layout are kept")
    s.add_argument("key", metavar="KEY", help="SECTION.KEY for a key inside a table (merge.max_rebases, "
                                              "teams.engine.accept), or one name for a top-level key (prefer, reviewers)")
    s.add_argument("value", metavar="VALUE", help="the value as TOML; a string needs its quotes: '\"propose\"'")
    s.set_defaults(fn=cmd_team_set)
    s = team_sub.add_parser("get", help="print one key's value as TOML, e.g. work team get studio.lead_amends or "
                                         "work team get prefer")
    s.add_argument("key", metavar="KEY", help="SECTION.KEY, or one name for a top-level key")
    s.set_defaults(fn=cmd_team_get)

    rec = sub.add_parser("recipe", help="repeatable work (quest, creature, zone, nightly build) as card trees")
    rec_sub = rec.add_subparsers(dest="sub", required=True)
    s = rec_sub.add_parser("list", help="recipes available here (built-in and from the game repo)")
    s.add_argument("--repo", help="the code repo whose `.workcard/recipes/` to include")
    s.set_defaults(fn=cmd_recipe)
    s = rec_sub.add_parser("show", help="a recipe's parameters")
    s.add_argument("name", help="the recipe name")
    s.add_argument("--repo", help="the code repo whose `.workcard/recipes/` to include")
    s.set_defaults(fn=cmd_recipe)
    s = rec_sub.add_parser("new", help="file a recipe: work recipe new quest --name \"The Drowned Lantern\" --zone \"Ashen Marsh\" [--approve]")
    s.add_argument("name", help="the recipe name, as `work recipe list` shows it")
    s.add_argument("--repo", help="the code repo to file the cards in")
    s.add_argument("params", nargs=argparse.REMAINDER, help="--param value ... plus --milestone, --priority, --approve")
    s.set_defaults(fn=cmd_recipe)

    s = sub.add_parser("accept", help="accept exactly the verified commit of a card (listed reviewers only)")
    s.add_argument("key", help="owner/repo#n")
    s.add_argument("--sha", required=True, help="the verified commit SHA, or its first 7+ characters (any other commit is refused)")
    s.add_argument("--override-defect", action="store_true",
                   help="accept although a defect review is open on this exact commit (recorded on the acceptance)")
    s.add_argument("--dry-run", action="store_true", help="only show what the merge queue would meet; accept nothing")
    s.add_argument("--no-preview", action="store_true", help="skip the merge preview (shown when the merge queue is on)")
    s.set_defaults(fn=cmd_accept)
    s = sub.add_parser("cancel", help="cancel a card (it never satisfies a dependency; its holds are released)")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("--reason", help="why, recorded on the card")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--drop-deps", dest="drop_deps", action="store_true",
                   help="cards that depend on it: remove it from their depends_on and re-approve them")
    g.add_argument("--keep", action="store_true", help="cards that depend on it: leave them waiting (they never start)")
    s.set_defaults(fn=cmd_lifecycle)
    s = sub.add_parser("land", help="mark a card merged because a reviewed PR landed its work on the base branch")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("--pr", required=True, help="the merged pull request: its number or URL")
    s.add_argument("--note", help="a line for the issue comment")
    s.add_argument("--force-unrelated", dest="force_unrelated", action="store_true",
                   help="land it although the PR does not name the card (head branch, title, body, commits)")
    s.set_defaults(fn=cmd_land)
    s = sub.add_parser("retry", help="send a blocked card back to ready (a new generation will run it)")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.set_defaults(fn=cmd_lifecycle)
    s = sub.add_parser("answer", help="answer the question a card stopped on; the card is ready again with the answer in its brief")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("text", nargs="?", help="the answer in your own words")
    s.add_argument("--option", nargs="+", metavar=("N", "REMARK"),
                   help="choose the question's option number N; text after the number is added to it as a remark")
    s.set_defaults(fn=cmd_answer)
    s = sub.add_parser("baselines", help="known check failures recorded by baseline runs")
    s.set_defaults(fn=cmd_baselines)

    unity = sub.add_parser("unity", help="Unity helpers").add_subparsers(dest="sub", required=True)
    s = unity.add_parser("test", help="run Unity tests on a checkout; exit 1 on any failure (used by recipe checks)")
    s.add_argument("--platform", default="EditMode", choices=["EditMode", "PlayMode"], help="the Unity test platform")
    s.add_argument("--filter", help="test name filter (Unity -testFilter)")
    s.add_argument("--category", help="test category (Unity -testCategory)")
    s.add_argument("--project", default=".", help="Unity project folder (default: current folder)")
    s.add_argument("--version", help="editor version prefix, e.g. unity-6000.0, when several are installed")
    s.add_argument("--out", help="where to write results.xml and the log")
    s.add_argument("--timeout", type=float, default=1800, help="seconds before the run is stopped")
    s.set_defaults(fn=cmd_unity_test)

    s = sub.add_parser("lock", help="hold a file or glob so no card touches it (e.g. a scene open in your editor)")
    s.add_argument("pattern", help="a file path or glob, relative to the repo root")
    s.add_argument("--repo", help="the code repo (`owner/name`). Needed when several are configured.")
    s.add_argument("--for", dest="duration", default="4h", help="how long, e.g. 30m, 4h, 2d (default 4h)")
    s.add_argument("--reason", help="shown to anyone whose card waits for the lock")
    s.set_defaults(fn=cmd_lock)
    s = sub.add_parser("unlock", help="release your lock (or all your locks in the repo)")
    s.add_argument("pattern", nargs="?", help="the locked path or glob. Left out: every lock of yours in the repo.")
    s.add_argument("--repo", help="the code repo (`owner/name`). Needed when several are configured.")
    s.set_defaults(fn=cmd_lock)
    s = sub.add_parser("locks", help="list held locks")
    s.set_defaults(fn=cmd_lock)
    s = sub.add_parser("notify", help="work notify test: send one test message to the team's Discord webhook from here")
    s.add_argument("action", choices=["test"], help="`test` sends one test message")
    s.set_defaults(fn=cmd_notify)
    s = sub.add_parser("limits", help="vendors over their usage limit: work limits, work limits clear <vendor>")
    s.add_argument("action", nargs="?", choices=["list", "clear"], help="`list` (the default) or `clear`")
    s.add_argument("vendor", nargs="?", help="with `clear`: the vendor whose limit to remove")
    s.set_defaults(fn=cmd_limits)

    s = sub.add_parser("dashboard", help="local web dashboard (127.0.0.1 only): see everything, accept, approve, plan")
    s.add_argument("--port", type=int, default=8765, help="the port to listen on, on 127.0.0.1")
    s.add_argument("--repo", help="only this owner/name")
    s.add_argument("--root", type=int, help="feature progress for this issue number only")
    s.add_argument("--refresh", type=int, default=30, help="seconds between updates")
    s.add_argument("--no-browser", action="store_true", help="do not open a browser")
    s.add_argument("--read-only", dest="read_only", action="store_true", help="view only: no buttons")
    s.add_argument("--allow-host", dest="allow_host", action="append", default=[], metavar="HOST[:PORT]",
                   help="also let a browser read the board (never act) when its address bar shows this host, e.g. one "
                        "that reaches this machine through `tailscale serve` or `ssh -L`; the exact Host header, any "
                        "case, so write the port as the browser does (myhost, or myhost:8765); repeat for more. "
                        "Anyone who can reach that address can read the board; buttons stay on 127.0.0.1/localhost")
    s.set_defaults(fn=cmd_dashboard)

    s = sub.add_parser("demo", help="the whole flow in a local sandbox (no GitHub, no tokens, ~1 min)")
    s.add_argument("scenario", nargs="?", choices=["flow", "milestone"], default="flow",
                   help="'milestone': approve a UI milestone once and get a playable build (two workers, a failed check, a stale build)")
    s.add_argument("--keep", action="store_true", help="keep the sandbox folder to look around")
    s.set_defaults(fn=cmd_demo)

    s = sub.add_parser("labels", help="create fm:* labels on a repo")
    s.add_argument("repo", help="the code repo, `owner/name`")
    s.set_defaults(fn=cmd_labels)

    s = sub.add_parser("do", help="say what you want done: an agent drafts the card, you say yes, a worker starts")
    s.add_argument("text", nargs="+", help="what you want, in a sentence or two")
    s.add_argument("--repo", help="the code repo, `owner/name`. Left out: the one this folder is a checkout of, else the only one configured.")
    s.add_argument("--vendor", help="the vendor that drafts. Left out: the first vendor in `prefer`, else the first in `vendors`.")
    s.add_argument("--cwd", help="the repo's checkout the vendor may read (default: this folder)")
    s.set_defaults(fn=cmd_do)

    task = sub.add_parser("task", help="create or lint cards").add_subparsers(dest="sub", required=True)
    s = task.add_parser("new")
    s.add_argument("repo", help="the code repo to file the card in, `owner/name`")
    s.add_argument("--title", required=True, help="the issue title")
    s.add_argument("--goal", required=True, help="the card's goal: one sentence a reviewer can verify")
    s.add_argument("--accept", action="append", help="a check: a command that must pass (repeatable)")
    s.add_argument("--size", default="S", choices=["S", "M", "L", "epic"], help="the card's size. S and M cards run; L and epic cards are filed proposed, to be split.")
    s.add_argument("--paths", action="append", help="scope glob (repeatable; a,b,c is three paths)")
    s.add_argument("--forbid", action="append", help="forbidden glob (repeatable; a,b is two)")
    s.add_argument("--minutes", type=float, help="budget: minutes (default: the size's default)")
    s.add_argument("--tool-calls", dest="tool_calls", type=int, help="budget: tool calls (default: the size's default)")
    s.add_argument("--tokens", help="budget: tokens (default: the size's default)")
    s.add_argument("--files", type=int, help="budget: files changed (default: the size's default)")
    s.add_argument("--agent", default="any", help="`requires.agent`: `any`, a vendor name, or `human`")
    s.add_argument("--caps", action="append", help="a cap the worker needs (repeatable; a,b is two caps)")
    s.add_argument("--depends", action="append", help="issue number it waits for (repeatable; 12,13 is two)")
    s.add_argument("--serial", action="store_true", help="not parallel_safe")
    s.add_argument("--type", default="agent", choices=["agent", "job"], help="`agent` for a card an agent works on, `job` for a runner")
    s.add_argument("--runner", help="with `--type job`: `shell`, `blender` or `unity`")
    s.add_argument("--arg", action="append", help="job arg key=value (repeatable)")
    s.add_argument("--state", choices=["proposed", "ready"], help="file it `proposed` or `ready`. Left out: `ready` for S and M, `proposed` for L and epic.")
    s.add_argument("--notes", help="free text placed under the card in the issue body")
    s.set_defaults(fn=cmd_task_new)
    s = task.add_parser("lint")
    s.add_argument("target", nargs="?", help="a filed card to lint: `owner/repo#n`, or `n` or `#n` when one code repo is configured.")
    s.add_argument("--file", help="a Markdown file holding a card that is not filed yet")
    s.add_argument("--fix", action="store_true", help="with --file: rewrite the quoting traps it reports")
    s.set_defaults(fn=cmd_task_lint)

    s = sub.add_parser("plan", help="split any card into a tree of proposed children")
    s.add_argument("target", nargs="?", help="the card to split. `owner/repo#n`, or `n` or `#n` when one code repo is configured.")
    s.add_argument("--from", dest="source", metavar="ISSUE",
                   help="plan from a plain issue (`owner/repo#n`) and keep it as it is: a new epic is filed with the "
                        "issue's text in its notes, and the issue is told what became of it")
    s.add_argument("--into", metavar="REPO", help="with --from: the repo the epic and its cards are filed in (default: the issue's repo)")
    s.add_argument("--again", action="store_true", help="with --from: file a new epic although the issue was planned before")
    s.add_argument("--no-plan", dest="no_plan", action="store_true", help="with --from: file the epic and stop; plan it later")
    s.add_argument("--recursive", action="store_true", help="keep splitting until every leaf is S or M")
    s.add_argument("--vendor", help="the vendor that plans. Left out: the first vendor in `prefer`, else the first in `vendors`.")
    s.add_argument("--from-file", help="use a JSON breakdown instead of asking an agent")
    s.add_argument("--cwd", help="repo checkout the planner may read")
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("approve", help="release every proposed S/M card under a parent to fm:ready, and say what each runs")
    s.add_argument("--yes", "-y", action="store_true",
                   help="also approve again the cards edited since their approval, without asking (each change is still printed)")
    s.add_argument("--show", action="store_true", help="change nothing: print what would be released and approved again")
    s.add_argument("target", help="the card to release, or a parent card: every proposed S or M card under it is released. `owner/repo#n`, or `n` or `#n` when one code repo is configured.")
    s.set_defaults(fn=cmd_approve)

    s = sub.add_parser("mandate", help="approve a whole milestone once, with limits "
                                       "(approve | show | revoke | add-vendor | remove-vendor)")
    s.add_argument("action", choices=["approve", "show", "revoke", "add-vendor", "remove-vendor"], help="what to do with the mandate. `show` needs no milestone.")
    s.add_argument("milestone", nargs="?", help="milestone name")
    s.add_argument("vendor", nargs="?", help="add-vendor / remove-vendor: the agent to allow or remove")
    s.add_argument("--criteria", action="append", help="an acceptance criterion for the director's review (repeatable)")
    s.add_argument("--max-attempts", type=int, help="runs allowed per card (default 3)")
    s.add_argument("--max-usd", type=float, help="reported model cost allowed for the milestone")
    s.add_argument("--vendors", help="comma-separated agents allowed to run it (default: kept, else any; 'any' lifts a list)")
    s.add_argument("--no-auto-rebuild", action="store_true", help="only flag stale results, never rebuild them or retry failed checks")
    s.add_argument("--max-corrections", type=int, help="corrections allowed on the candidate (default 5)")
    s.add_argument("--launch", help="how to launch the build (shown in the handoff)")
    s.add_argument("--walkthrough", action="append", help="a step to click through, in order (repeatable)")
    s.add_argument("--known-gap", action="append", help="a gap you already know about (repeatable)")
    s.add_argument("--require-review", action="append", help="a specialist role that must pass the candidate before handoff (repeatable)")
    s.add_argument("--clear", action="append", metavar="SETTING",
                   help="reset a setting kept from the last approval (repeatable): max-usd, max-attempts, max-corrections, "
                        "vendors, auto-rebuild, reviews, criteria, launch, walkthrough, known-gaps, handoff")
    s.set_defaults(fn=cmd_mandate)

    s = sub.add_parser("review", help="record a specialist review of the candidate's exact commit (a defect dispatches a correction)")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("--sha", required=True, help="the verified commit you reviewed, or its first 7+ characters")
    s.add_argument("--role", required=True, help="what you reviewed, e.g. ui, gameplay, audio")
    s.add_argument("--verdict", required=True, choices=list(VERDICTS),
                   help="pass-with-followup: it passes (and may be accepted) with a finding left open, carried by the "
                        "card named with --followup; the record and the dashboard show the override")
    s.add_argument("--followup", help="pass-with-followup: the issue that carries the open finding, e.g. 812")
    s.add_argument("--note", help="what you found (becomes the correction's goal)")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("review-again", help="send a review that ended without a verdict (or ran out of attempts) again, without cancelling the card")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("--role", help="only this review role (independent, lead, ...); default: every review of the commit that has no verdict")
    s.set_defaults(fn=cmd_review_again)

    s = sub.add_parser("correct", help="file one correction from a reviewer's verdict.json or notes: work correct 707 --review r.md")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("--review", help="verdict.json, or a text/markdown file with the findings")
    s.add_argument("--note", help="the findings inline instead of a file")
    s.add_argument("--role", default="review", help="the review role the findings come from (default: review)")
    s.add_argument("--now", action="store_true", help="file now even if other required reviews are still out")
    s.set_defaults(fn=cmd_correct)
    s = sub.add_parser("rule", help="standing rules every unfinished card is held to: work rule add \"no foot stripe\"")
    s.add_argument("sub", choices=["add", "list", "remove"], help="add a rule, list the rules, or remove one by its id")
    s.add_argument("text", nargs="?", help="add: the rule; remove: its id")
    s.add_argument("--paths", nargs="*", help="only cards whose scope overlaps these globs")
    s.add_argument("--team", nargs="*", help="only cards of these teams")
    s.add_argument("--quiet", action="store_true", help="do not comment on the cards it reaches")
    s.set_defaults(fn=cmd_rule)
    s = sub.add_parser("feedback", help="tell Workcard what to change in the current candidate (creates a correction)")
    s.add_argument("milestone", help="the milestone name")
    s.add_argument("text", help="what you found, e.g. 'Mail steals focus'")
    s.set_defaults(fn=cmd_feedback)

    s = sub.add_parser("handoff", help="show the playable build(s) for a milestone")
    s.add_argument("milestone", nargs="?", help="the milestone name. Left out: every milestone. The three latest handoffs are printed.")
    s.set_defaults(fn=cmd_handoff)

    s = sub.add_parser("tree", help="show a card and all its descendants")
    s.add_argument("target", help="the parent card. `owner/repo#n`, or `n` or `#n` when one code repo is configured.")
    s.set_defaults(fn=cmd_tree)

    s = sub.add_parser("mcp", help="run the MCP server (stdio) used by the Claude Code and Codex apps")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("integrate", help="install the skill, slash commands and MCP server into an agent app")
    s.add_argument("target", choices=["claude", "codex", "claude-plugin", "all", "repo"],
                   help="repo: add/update a marked Workcard section in AGENTS.md and CLAUDE.md (never overwrites)")
    s.add_argument("--force", action="store_true", help="overwrite existing Workcard entries")
    s.add_argument("--out", help="output folder for claude-plugin; the code repo folder for repo (default: .)")
    s.set_defaults(fn=cmd_integrate)

    w = sub.add_parser("worker", help="run the worker daemon").add_subparsers(dest="sub", required=True)
    s = w.add_parser("start", help="run in this terminal")
    s.add_argument("--once", action="store_true", help="one scheduling pass, wait for runs, exit")
    s.add_argument("--supervise", action="store_true", help="restart after a crash (used by the service)")
    s.set_defaults(fn=cmd_worker)
    s = w.add_parser("install", help="run in the background at login")
    s.add_argument("--dry-run", action="store_true", help="show what would be installed")
    s.set_defaults(fn=cmd_worker_service)
    for name, text in (("uninstall", "remove the background worker"), ("status", "is it installed / paused"),
                       ("pause", "stop claiming new cards (running ones finish)"), ("resume", "start claiming again")):
        w.add_parser(name, help=text).set_defaults(fn=cmd_worker_service)

    for name, text in (("pause", "stop claiming new work on this machine, or with --all on every worker of the team"),
                       ("resume", "claim again on this machine, or with --all lift the team-wide pause")):
        s = sub.add_parser(name, help=text)
        s.add_argument("--all", action="store_true", help="the whole team: stored in the control repo, honoured by every worker")
        s.add_argument("--host", help="another machine, by its host name: stored in the control repo, honoured by that worker")
        if name == "pause":
            s.add_argument("--reason", help="shown in work status and on the dashboard, e.g. 'play-testing on WIN'")
        s.set_defaults(fn=cmd_pause)

    s = sub.add_parser("update", help="reinstall Workcard here safely: pause, wait for claims, stop the service and the "
                                      "apps' work mcp servers, install, re-register, resume")
    s.add_argument("--source", help='what to install, e.g. "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard" '
                                    "(default: [update] source in team.toml)")
    s.add_argument("--now", action="store_true", help="do not wait for this machine's running claims")
    s.add_argument("--wait-minutes", type=float, default=60, help="how long to wait for claims (default 60)")
    s.add_argument("--dry-run", action="store_true", help="show the steps and the script without doing anything")
    s.add_argument("--follow", action="store_true",
                   help="stay in this terminal and show the install live (Ctrl+C is ignored until it finishes)")
    # used by the install script on the new install; a hand-run `work update --check` also clears UPDATE-FAILED
    s.add_argument("--check", action="store_true", help="check this install (imports, commit) and clear UPDATE-FAILED")
    s.add_argument("--expect-commit", help=argparse.SUPPRESS)
    s.add_argument("--previous-commit", help=argparse.SUPPRESS)
    # used by the install script (--follow) once the new install is checked and the worker runs again
    s.add_argument("--report", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--old-version", help=argparse.SUPPRESS)
    s.add_argument("--old-commit", help=argparse.SUPPRESS)
    s.add_argument("--apps-stopped", type=int, default=0, help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_update)

    for name, text in (("status", "the machines: up or not, what each builds and why a slot is free; the board as counts"),
                       ("board", "the cards, grouped by who acts next (same as work status --board)")):
        s = sub.add_parser(name, help=text)
        s.add_argument("--repo", help="only this code repo (`owner/name`)")
        s.add_argument("--board", action="store_true", help="the cards instead of the machines")
        s.add_argument("--all", action="store_true", help="with the cards: merged, done, cancelled and planned ones too")
        s.add_argument("-v", "--verbose", action="store_true",
                       help="each machine's vendors, slots, load, caps and install, the claims and the full spend")
        s.add_argument("--full", action="store_true", help="the classic listing: workers, claims, spend and every card")
        s.set_defaults(fn=cmd_status)

    s = sub.add_parser("events", help="board state changes as a stream: work events --follow --state verified")
    s.add_argument("--follow", "-f", action="store_true", help="keep watching (default: print today's and exit)")
    s.add_argument("--state", nargs="*", help="only these states, e.g. verified accepted blocked")
    s.add_argument("--repo", help="only this code repo (`owner/name`)")
    s.add_argument("--since", help="ISO time or date to start from")
    s.add_argument("--exec", dest="exec_", help="run per event; {key} {state} {sha} {title} {from} {at} are filled in, quoted for the shell; "
                                                   "the same values are in WORKCARD_EVENT_KEY, ..._TITLE and so on")
    s.add_argument("--interval", type=float, default=15.0, help="seconds between control-repo fetches")
    s.add_argument("--json", action="store_true", help="one JSON object per line")
    s.set_defaults(fn=cmd_events)

    s = sub.add_parser("why", help="why a card is not running, from every machine's point of view")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("-v", "--verbose", action="store_true", help="every line: each machine's idle note, reasons unmerged")
    s.set_defaults(fn=cmd_why)

    s = sub.add_parser("pin", help="run a card only on these machines, without editing its text (its approval stands)")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.add_argument("--host", action="append", default=[], metavar="NAME",
                   help="a worker host name or glob (repeatable); replaces the card's requires.host while pinned")
    s.add_argument("--clear", action="store_true", help="remove the pin: the card's own requires.host applies again")
    s.set_defaults(fn=cmd_pin)

    s = sub.add_parser("release", help="force-release a lease (owner/repo#n)")
    s.add_argument("key", help="the card: `owner/repo#n`, or `n` or `#n` when one code repo is configured")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("stats", help="pass rate and calibrated budgets from past runs")
    s.add_argument("--by", choices=["feature", "milestone"], help="cost per feature, or cost and forecast per milestone")
    s.add_argument("--reviews", action="store_true",
                   help="what each review role catches per risk tier, and what it costs; for a team with `trial`, what its lead "
                        "would have accepted and what you decided")
    s.set_defaults(fn=cmd_stats)

    s = sub.add_parser("budget", help="[agent] show budget used in this run")
    s.set_defaults(fn=cmd_budget)
    s = sub.add_parser("checkpoint", help="[agent] record progress for handoff/resume")
    s.add_argument("text", help="what is done, what is left and the next step, for whoever resumes the card")
    s.set_defaults(fn=cmd_checkpoint)
    s = sub.add_parser("note", help="[agent] record out-of-scope findings for the issue")
    s.add_argument("text", help="a finding outside the card's scope, recorded on the issue")
    s.set_defaults(fn=cmd_note)
    s = sub.add_parser("whoami", help="the GitHub login Workcard sees here, with your role and teams")
    s.set_defaults(fn=cmd_whoami)
    s = sub.add_parser("studio", help="the director's desk (what only the director signs off) and the teams; `apply` adopts team definitions; "
                                      "`preset` lists the packaged ways of running Workcard")
    s.add_argument("sub", nargs="?", default="show", choices=["show", "apply", "plan", "preset"], help="`show` (the default) prints the desk and the teams")
    s.add_argument("file", nargs="?", help="apply: a file with [studio] and [teams.*]; plan: the milestone name; "
                                           "preset: list or show")
    s.add_argument("name", nargs="?", help="preset show: the preset's name")
    s.add_argument("--preset", help="apply: overlay this packaged preset (work studio preset list) on team.toml")
    s.add_argument("--yes", action="store_true", help="apply without asking")
    s.add_argument("--goal", help="plan: what the milestone delivers, in your words")
    s.add_argument("--criteria", action="append", help="plan: an acceptance criterion (repeatable)")
    s.add_argument("--teams", help="plan: which teams plan, in this order (default: all, team.toml order)")
    s.add_argument("--repo", help="plan: the repo the milestone's issues go to (default: the first repo)")
    s.add_argument("--from-dir", dest="from_dir", help="plan: use <team>.json breakdowns from this folder instead of the leads")
    s.add_argument("-v", "--verbose", action="store_true", help="show: every desk reason and review note in full")
    s.set_defaults(fn=cmd_studio)
    s = sub.add_parser("verdict", help="[team lead] judge the change under review: pass, pass-with-followup or defect")
    s.add_argument("result", choices=list(VERDICTS),
                   help="pass or defect; pass-with-followup is a person's override (work review) and is refused in a run")
    s.add_argument("--followup", help="pass-with-followup: the issue that carries the open finding, e.g. 812")
    s.add_argument("--note", help="what you verified, or the defect in one paragraph")
    s.add_argument("--defect", action="append", help="one finding: \"what|where|evidence\" (repeatable)")
    s.add_argument("--followup-note", action="append", dest="followup_note",
                   help="pass only: a follow-up that does not stop the card, \"file:line: what and the corrected text\" "
                        "(repeatable); Workcard collects it on a Follow-ups card, no person needed")
    s.set_defaults(fn=cmd_verdict)
    s = sub.add_parser("triage", help="[team lead] diagnose a blocked card: retry, split, escalate or amend the card")
    s.add_argument("action", choices=["retry", "split", "escalate", "amend"], help="the lead's decision")
    s.add_argument("--note", required=True, help="retry: guidance for the next attempt; split: the smaller cards; "
                                                 "escalate: why; amend: why the card was wrong")
    s.add_argument("--replace-check", nargs=2, action="append", metavar=("OLD", "NEW"),
                   help="amend only: replace the check whose command is exactly OLD with NEW (repeatable)")
    s.add_argument("--add-scope", action="append", metavar="PATH",
                   help="amend only: add one literal file path inside the team's paths to scope.paths (repeatable)")
    s.set_defaults(fn=cmd_triage)
    s = sub.add_parser("director", help="[automatic director] decide a card on the director's desk: amend the card, "
                                        "retry it, send a review again, file a narrow correction, release its "
                                        "prerequisite, supersede it, or hand it to the director")
    s.add_argument("action", choices=["amend", "retry", "review-again", "correct", "approve", "supersede", "owner"], help="the decision")
    s.add_argument("key", nargs="?", help="approve: the proposed card to release; supersede: the card on the desk")
    s.add_argument("--by", help="supersede only: the card that replaces the one on the desk")
    s.add_argument("--note", required=True, help="amend: why the card was wrong; retry: guidance for the next attempt; "
                                                 "review-again: why; correct: the one finding to fix; approve, "
                                                 "supersede: why; owner: the decision the director must make, with "
                                                 "two or three options, the recommended one first")
    s.add_argument("--replace-check", nargs=2, action="append", metavar=("OLD", "NEW"),
                   help="amend only: replace the check whose command is exactly OLD with NEW (repeatable)")
    s.add_argument("--add-scope", action="append", metavar="PATH",
                   help="amend only: add one literal file path inside any team's paths to scope.paths (repeatable)")
    s.add_argument("--team", help="amend only: move the card to this team")
    s.add_argument("--host", action="append", metavar="HOST",
                   help="amend only: set requires.host to these worker hosts (repeatable)")
    s.add_argument("--role", help="review-again only: the review role to send again")
    s.set_defaults(fn=cmd_director)
    s = sub.add_parser("done", help="[agent] declare the card finished")
    s.add_argument("--summary", required=True, help="one paragraph: what changed and why")
    s.set_defaults(fn=cmd_done)
    s = sub.add_parser("ask", help="[agent] end the run on a question only a person can answer; nothing is verified and the card waits")
    s.add_argument("question", help="the question, as one sentence a person can answer")
    s.add_argument("--context", help="where it came up and what you found: files, and what each reading would mean")
    s.add_argument("--option", action="append", metavar="TEXT", help="one possible answer; repeat for each (at most 6)")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("measure", help="measure an image for an art review (needs workcard[art]); prints JSON")
    s.add_argument("metric", type=lambda t: t.replace("-", "_"),
                   choices=["saturation", "pixel_count", "luma", "palette", "palette_distance", "seam"], help="what to measure")
    s.add_argument("image", help="the image file")
    s.add_argument("--region", help="x,y,w,h in pixels (saturation, pixel_count, luma)")
    s.add_argument("--colour", "--color", dest="colour", help="pixel_count: target colour as #rrggbb")
    s.add_argument("--tol", type=float, default=16, help="pixel_count: Euclidean RGB tolerance (default 16)")
    s.add_argument("--ref", help="palette_distance: the reference image")
    s.add_argument("--axis", choices=["x", "y"], default="x", help="seam: x = left/right edges, y = top/bottom")
    s.add_argument("--k", type=int, default=6, help="palette, palette_distance: number of colours (default 6)")
    s.set_defaults(fn=cmd_measure)

    s = sub.add_parser("hook", help="vendor hook entry point (reads JSON on stdin)")
    s.add_argument("vendor", help="the vendor whose hook is calling")
    s.add_argument("event", help="the hook event name")
    s.set_defaults(fn=cmd_hook)
    return p


KEY_COMMANDS = {"accept": "key", "cancel": "key", "land": "key", "retry": "key", "answer": "key", "review": "key", "review-again": "key", "release": "key",
                "correct": "key", "why": "key", "pin": "key",
                "plan": "target", "approve": "target", "tree": "target", "lint": "target"}


def _normalize_keys(a) -> None:
    """`work cancel 571` and `work cancel #571` mean that issue in the only configured repo (they used to crash on Windows
    with a permission error at the drive root). With several repos the repo must be named."""
    from . import config
    from .queue import normalize_key
    attr = KEY_COMMANDS.get(getattr(a, "cmd", None) if getattr(a, "cmd", None) != "task" else getattr(a, "sub", None))
    value = getattr(a, attr, None) if attr else None
    if not value:
        return
    try:
        setattr(a, attr, normalize_key(value, [r.name for r in config.load().repos]))
    except ValueError as e:
        raise SystemExit(str(e))


def _tolerant_streams():
    """A redirected stdout on Windows encodes as cp1252, and one character outside it (the board's "≈") ended
    `work status` in a traceback for every agent and script that reads its output. Replace instead of raising."""
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def old_name_note(argv0: str | None = None, stream=None) -> bool:
    """A person who types `fm`, the old short form, is told the new one once per command. Only on a terminal: `fm` is
    still what apps, plugins, scripts and the install script of an older version run, and they must see nothing new.
    Not inside a run or an update either. Returns whether the note was printed."""
    import os
    stream = sys.stderr if stream is None else stream
    name = re.split(r"[\\/]", argv0 if argv0 is not None else sys.argv[0])[-1].lower()
    if name not in (names.OLD_COMMAND, names.OLD_COMMAND + ".exe", names.OLD_COMMAND + "-script.py"):
        return False
    from .updatelock import ENV, OLD_ENV
    if names.getenv("RUN_DIR") or os.environ.get(ENV) or os.environ.get(OLD_ENV):
        return False
    try:
        if not stream.isatty():
            return False
        print(f"note: `{names.OLD_COMMAND}` is the old name of this command: type `work` (or `workcard`). "
              f"`{names.OLD_COMMAND}` will be removed in a later release.", file=stream)
    except (AttributeError, OSError, ValueError):
        return False
    return True


def main(argv=None):
    # first, before anything is imported or parsed: while the install script replaces the tool folder no `work` may run
    # from it (2026-11-26, #93: one stray `work approve` held the folder and the machine ended with no Workcard at all)
    from .updatelock import guard
    guard(argv)
    _tolerant_streams()
    old_name_note()
    argv = list(sys.argv[1:] if argv is None else argv)
    cut = argv.index("--") if "--" in argv else len(argv)
    if "--plain" in argv[:cut]:                              # anywhere before `--`: no colour, no symbols
        argv = [x for x in argv[:cut] if x != "--plain"] + argv[cut:]
        names.setenv("PLAIN", "1")
    p = build_parser()
    a = p.parse_args(argv)
    if not a.cmd:
        return cmd_splash(p)
    if a.home:
        names.setenv("HOME", a.home)                         # both names: a WORKCARD_HOME in the shell must not win
    if getattr(a, "verbose", False) is True:
        names.setenv("VERBOSE", "1")                         # -v also shows the progress notes (console.progress)
    _normalize_keys(a)
    from .runtools import command_refusal
    refused = command_refusal(a.cmd, getattr(a, "sub", None))    # a person's command, started from inside a run
    if refused:
        raise SystemExit(refused)
    from .config import SettingsError
    from .control import ControlBusy
    from .control import mark_read_only_process, read_only_command
    mark_read_only_process(read_only_command(a))   # work status, why, ...: never wait for or reset the worker's clone (#71)
    try:
        a.fn(a)
    except ControlBusy as e:                  # never a traceback for a busy clone: say who holds it
        raise SystemExit(str(e))
    except SettingsError as e:                # nor for a worker.toml that does not parse: the file, the line and the column
        raise SystemExit(str(e))
    finally:
        mark_read_only_process(False)         # only for this command (a test or a long-lived caller runs more)


if __name__ == "__main__":
    main()

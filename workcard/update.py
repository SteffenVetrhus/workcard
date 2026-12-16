"""`work update`: reinstall Workcard on this machine without breaking the worker or the apps.

A reinstall by hand needs seven steps in the right order (pause, wait for claims, stop the service, stop the `work mcp`
servers the apps keep running from the tool folder, reinstall, re-register the service, resume), and the install
fails half-way if any `work` process is still alive, because `uv` cannot remove a folder with a running Python in it.
This command does the waiting itself, then hands the install to a detached script that runs once this process has
exited (it is itself one of the processes holding the folder). Progress goes to <FOREMAN_HOME>/update.log.

The script stops the worker's task or service and every process in the tool folder, waits for them to go, installs,
then checks the new install (`work update --check`: the key modules import and the commit is the one the source points
at) before it resumes the worker. PAUSED is removed whatever happens; a failure leaves <FOREMAN_HOME>/UPDATE-FAILED,
which `work status` and `work doctor` show until an update succeeds (2026-11-09: a half-done install went unnoticed).
"""
from __future__ import annotations

import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from . import ui
from .names import DIST, OLD_DIST
from .util import iso, run

WAIT_POLL_S = 15
HOLDERS_WAIT_S = 60          # how long the script waits for the stopped processes to let go of the tool folder
FAILED_MARKER = "UPDATE-FAILED"
INSTALL_TRIES = 3            # the installer is run up to this often: a process that still holds the tool folder may let go
RETRY_WAIT_S = 5             # between two tries, after the holders were stopped again
RETRY_HOLDERS_WAIT_S = 10    # how long each further try waits for the holders to go
ATTEMPTS = "update-attempts.json"    # the automatic updates this machine started (autoupdate.tried / failures)
AUTO_PAUSE = "paused for the automatic work update"   # how PAUSED starts when the worker paused itself for its update
NO_FOREMAN = "This machine has NO working Workcard install"  # how the marker says that neither install nor rollback left one
# the modules a half-done install lacked (2026-11-09: 'No module named foreman.resource(s)' after uv gave up half-way);
# importing them from the new install is the proof that the copy on disk is whole
KEY_MODULES = ("workcard", "workcard.resources", "workcard.worker", "workcard.control", "workcard.cli", "workcard.mcp_server",
               "workcard.doctor", "workcard.update")
# what an update does, in order: `work update` does the first three, the install script the rest
STEPS = ("Pause the worker", "Wait for running work", "Stop the background worker", "Stop helper processes",
         "Install", "Check the new install", "Start the worker again", "Health check")
TOTAL = len(STEPS)
TAIL_LINES = 15                          # lines of the output shown when the install or its check fails


# -- what is installed, and the files that say why a machine is paused or broken --------------------------------------
def install_info() -> dict:
    """{"version": "0.1.0", "commit": "abc1234..." or None}: the package version, and the git commit it was installed
    from when pip/uv recorded one (direct_url.json). Both go into the heartbeat so `work status` on one machine shows
    what the other one runs."""
    out = {"version": ui.version(), "commit": None}
    try:
        import json
        from importlib.metadata import distribution
        text = distribution(DIST).read_text("direct_url.json")
        if text:
            out["commit"] = (json.loads(text).get("vcs_info") or {}).get("commit_id") or None
    except Exception:
        pass
    return out


def version_line() -> str:
    """`work --version`: `fm 0.1.0 (abc1234)` when the install commit is known, so two machines can be compared."""
    info = install_info()
    return f"workcard {info['version']}" + (f" ({info['commit'][:7]})" if info["commit"] else "")


def pause_reason(home: Path) -> str | None:
    """The text of <home>/PAUSED (one line), or None when this machine is not paused."""
    try:
        text = (home / "PAUSED").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return text.splitlines()[0].strip() if text else "paused"


def update_failed(home: Path) -> str | None:
    """The first line of <home>/UPDATE-FAILED, or None. 2026-11-09: an update left PAUSED behind with the old version
    still installed and nothing said so; the marker is what `work status` and `work doctor` shout about."""
    try:
        text = (home / FAILED_MARKER).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return text.splitlines()[0].strip() if text else "work update failed (no reason recorded)"


def failed_target(home: Path) -> str | None:
    """The commit a failed update was heading for (the `target: <commit>` line the install script adds to
    UPDATE-FAILED), or None. Workers publish it, and nobody auto-updates to a commit that failed somewhere."""
    try:
        text = (home / FAILED_MARKER).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip().lstrip("﻿")
        if line.startswith("target:"):
            return line.split(":", 1)[1].strip() or None
    return None


def attempts(home: Path) -> list[dict]:
    """The automatic updates this machine started: [{"to", "from", "at", "result": None | "ok" | "failed"}]."""
    from .util import read_json
    data = read_json(home / ATTEMPTS)
    return [a for a in data if isinstance(a, dict)] if isinstance(data, list) else []


def record_attempt(home: Path, to: str, previous: str | None) -> None:
    """Called when the worker hands its reinstall to the install script: this commit is not tried a second time."""
    from .autoupdate import ATTEMPTS_KEPT
    from .util import write_json
    write_json(home / ATTEMPTS, [*attempts(home), {"to": to, "from": previous, "at": iso(), "result": None}][-ATTEMPTS_KEPT:])


def settle_attempts(home: Path, installed: str | None) -> list[dict]:
    """Give every attempt without a result one, now that no install is running: `ok` when the installed commit is the
    one it was heading for, `failed` otherwise. Returns the attempts that changed."""
    from .autoupdate import same_commit
    from .util import write_json
    every = attempts(home)
    changed = [a for a in every if a.get("result") is None]
    for a in changed:
        a["result"] = "ok" if same_commit(installed, str(a.get("to") or "")) else "failed"
    if changed:
        write_json(home / ATTEMPTS, every)
    return changed


def write_failed(home: Path, reason: str) -> Path:
    marker = home / FAILED_MARKER
    marker.write_text(f"work update failed {iso()}: {reason}\nlog: {home / 'update.log'}\n"
                      "fix: read the log, then run work update again from your own PowerShell or terminal "
                      "(a successful update clears this file)\n", encoding="utf-8")
    return marker


def check_install(home: Path, expect: str | None = None, previous: str | None = None, say=print) -> int:
    """Run by the install script from the NEW install (`work update --check`): import the key modules, read the installed
    commit and compare it with what the source resolved to. Writes UPDATE-FAILED with the reason on any problem and
    removes it on success. 2026-11-09: uv failed half-way, the old version stayed, and the only trace was a PAUSED file."""
    import importlib
    problems = []
    for name in KEY_MODULES:
        try:
            importlib.import_module(name)
        except Exception as e:                           # ImportError, or a SyntaxError in a half-written file
            problems.append(f"import {name}: {e}")
    info = install_info()
    have = info.get("commit")
    if expect and have and not (have.startswith(expect) or expect.startswith(have)):
        problems.append(f"installed commit {have[:7]} is not the expected {expect[:7]}")
    elif expect and not have:
        problems.append(f"the install records no commit, expected {expect[:7]} (not installed from git?)")
    if problems:
        marker = write_failed(home, "; ".join(problems))
        say(f"install check FAILED: {'; '.join(problems)}  (recorded in {marker})")
        return 1
    (home / FAILED_MARKER).unlink(missing_ok=True)
    what = f"workcard {info['version']}" + (f" at {have[:7]}" if have else "")
    if previous and have and have.startswith(previous[:7]) and not expect:
        say(f"install check ok: {what}, the same commit as before (nothing new, or the folder was not replaced)")
    else:
        say(f"install check ok: {what}")
    return 0


def source_ref(spec: str) -> tuple[str, str] | None:
    """(git url, ref) from a `pkg @ git+https://host/org/repo@ref` spec; None when the spec is not a git one."""
    import re
    m = re.search(r"git\+(?P<rest>[^\s#]+)", spec)
    if not m:
        return None
    rest = m.group("rest")
    # the ref is the `@` after the last `/`: `ssh://git@host/org/repo@main` has one in its user part too (review of #48)
    head, _, tail = rest.rpartition("/")
    if "@" in tail:
        name, _, ref = tail.partition("@")
        return f"{head}/{name}", ref or "HEAD"
    return rest, "HEAD"


def expected_commit(spec: str) -> str | None:
    """The commit the install should end at: `git ls-remote` on the source's ref. None when the spec is not a git one
    or the lookup fails; the check then settles for a whole import."""
    ref = source_ref(spec)
    if not ref:
        return None
    url, name = ref
    try:
        r = run(["git", "ls-remote", url, name], check=False, timeout=30)
    except Exception:
        return None
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and (name == "HEAD" or parts[1].endswith("/" + name) or parts[1] == name):
            return parts[0]
    return None


def pinned_spec(spec: str, commit: str | None) -> str | None:
    """The same source pinned to one commit (`pkg @ git+https://host/org/repo@<commit>`), which is what a rollback
    installs. None when the spec is not a git one or the commit is unknown."""
    import re
    m = re.search(r"git\+(?P<rest>[^\s#]+)", spec or "")
    if not m or not commit:
        return None
    rest = m.group("rest")
    head, _, tail = rest.rpartition("/")
    name = tail.partition("@")[0]
    return f"{spec[:m.start('rest')]}{head}/{name}@{commit}{spec[m.end('rest'):]}"


def rollback_command(spec: str, previous: str | None) -> list[str] | None:
    """The install command that puts the previously installed commit back, or None when it cannot be named."""
    pinned = pinned_spec(spec, previous)
    return installer(pinned) if pinned else None


def is_app_server(cmdline, exe: str = "", tool: str = "") -> bool:
    """Is this process an `work mcp` server (the Workcard tools an editor or desktop app keeps running)? `work mcp`,
    `fm.exe mcp`, `python -m foreman mcp`, or anything started from the tool folder with `mcp` as its command."""
    import re
    args = [str(a) for a in cmdline or []]
    if "mcp" not in args:
        return False
    head = args[:args.index("mcp")]
    base = lambda a: re.split(r"[\\/]", a)[-1].lower()
    if any(base(a) in ("workcard", "workcard.exe", "work", "work.exe", "fm", "fm.exe") for a in head):
        return True
    if any(a == "-m" and b in ("workcard", "foreman") for a, b in zip(head, head[1:])):
        return True
    norm = lambda s: str(s).replace("\\", "/").lower().rstrip("/")
    folder = norm(tool) + "/" if tool else ""
    return bool(folder) and any(norm(a).startswith(folder) for a in [exe, *head] if a)


def app_servers(tool: str | None = None) -> list[str]:
    """The `work mcp` servers running on this machine, as "pid: command line". `work update` stops them (they hold the
    tool folder), which drops the Workcard tools in the open app session: the automatic update waits for them instead."""
    try:
        import psutil
    except ImportError:
        return []
    tool = tool_dir() if tool is None else tool
    out = []
    for p in psutil.process_iter(["pid", "exe", "cmdline"]):
        try:
            info = p.info
            if info["pid"] != os.getpid() and is_app_server(info.get("cmdline") or [], info.get("exe") or "", tool):
                out.append(f"{info['pid']}: {' '.join(info['cmdline'])}")
        except (psutil.Error, OSError):
            continue
    return out


def tool_dir() -> str:
    """The folder uv or pipx installed Workcard in (the interpreter's prefix): every process whose program or command
    line lives there holds a file uv has to replace."""
    return sys.prefix


def windows_launch_flags() -> int:
    """How the background script is started. DETACHED_PROCESS gives powershell.exe no console and it silently never runs the
    script (2026-11-08: no update.log, no install, the worker stayed paused); CREATE_NO_WINDOW runs it and shows nothing."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def source_spec(cfg, override: str | None) -> str:
    """What to install: `--source`, else `[update] source` in team.toml or worker.toml."""
    spec = override or (cfg.update or {}).get("source") or ""
    if not spec:
        raise SystemExit("work update needs to know what to install: pass --source \"workcard[managed] @ git+https://github.com/"
                         "SteffenVetrhus/workcard\" once, or put it in team.toml as\n  [update]\n  source = \"...\"")
    return spec


def new_name_spec(spec: str) -> str:
    """`foreman[managed] @ git+https://...` as `workcard[managed] @ git+https://...`: the distribution was renamed, and
    uv and pipx refuse a source whose package name does not match ("Package metadata name `workcard` does not match
    given name `foreman`"). Only the requirement's name changes; the URL, the ref and the extras stay."""
    import re
    return re.sub(rf"^(\s*){OLD_DIST}(?=\s*(\[|@|$))", rf"\g<1>{DIST}", spec or "", flags=re.I)


def old_install(spec: str, expect: str | None = None, prefix: str | None = None) -> dict | None:
    """The tool folder of the install made before the rename, when it is still on this machine beside this one:
    {"folder", "cleanup": the command that removes it, "relink": the command that puts `work` back}. None otherwise.

    The first update to the new name is run by the old install script: uv and pipx then install the `workcard`
    tool beside the `foreman` one and point `work` at the new one (checked with a real uv tool install). The next
    update removes the old one. Both keep their tools side by side (uv: <tools>/<name>, with uv-receipt.toml;
    pipx: <venvs>/<name>, with pipx_metadata.json), so the old one is this install's sibling folder. `uv tool
    uninstall foreman` also deletes the `work` launcher, which by then belongs to `workcard`, so the script puts it
    back by installing the same commit again (cached: under a second); `pipx uninstall` leaves it alone."""
    here = Path(prefix or sys.prefix)
    if here.name.lower() != DIST:
        return None                                    # not a uv or pipx tool folder of its own (a venv, a checkout)
    folder = here.parent / OLD_DIST
    pinned = new_name_spec(pinned_spec(spec, expect) or spec)
    if (folder / "uv-receipt.toml").is_file():
        return {"folder": str(folder), "cleanup": ["uv", "tool", "uninstall", OLD_DIST],
                "relink": ["uv", "tool", "install", "--force", pinned]}
    if (folder / "pipx_metadata.json").is_file():
        return {"folder": str(folder), "cleanup": ["pipx", "uninstall", OLD_DIST],
                "relink": ["pipx", "install", "--force", pinned]}
    return None


def installer(spec: str) -> list[str]:
    """The install command for `spec`, with the package's first name read as the new one (new_name_spec)."""
    import shutil
    spec = new_name_spec(spec)
    if shutil.which("uv"):
        return ["uv", "tool", "install", "--force", "--reinstall", "--refresh", spec]
    if shutil.which("pipx"):
        return ["pipx", "install", "--force", spec]
    raise SystemExit("neither uv nor pipx is on PATH; install one of them first")


def service_stop_command(system: str | None = None) -> list[str] | None:
    """Stop the background worker that is registered: under its new name, or the one from before the rename when
    only that exists (service.registered)."""
    from .service import registered
    system = system or platform.system()
    reg = registered(system)
    if system == "Windows":
        return ["schtasks", "/End", "/TN", reg["task"]]
    if system == "Darwin":
        return ["launchctl", "unload", "-w", reg["plist"]]
    return ["systemctl", "--user", "stop", reg["unit"]]


def service_start_command(system: str | None = None) -> list[str]:
    """Start the background worker that is already registered (after a failed install the old copy keeps working)."""
    from .service import registered
    system = system or platform.system()
    reg = registered(system)
    if system == "Windows":
        return ["schtasks", "/Run", "/TN", reg["task"]]
    if system == "Darwin":
        return ["launchctl", "load", "-w", reg["plist"]]
    return ["systemctl", "--user", "start", reg["unit"]]


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _sh_quote(s: str) -> str:
    return "'" + str(s).replace("'", "'\\''") + "'"


def _ps_text(s: str) -> str:
    """Text for the inside of a double-quoted PowerShell string."""
    return str(s).replace("`", "``").replace('"', '`"').replace("$", "`$")


def _needs_quotes(a: str) -> bool:
    return any(ch in a for ch in " \t'\"[]()@$&|;<>`") or not a


# -- what the update looks like (2026-11-25: one long line after another, and no word on how it ended) ------------------
def version_text(version: str | None, commit: str | None) -> str:
    """`workcard 0.1.0 (abc1234)`: a version the way the result panel names it."""
    return f"workcard {version or '?'}" + (f" ({commit[:7]})" if commit else "")


def step_line(n: int, state: str, text: str) -> str:
    """Step n of STEPS on one line, the same shape in `work update` and in the install script."""
    return ui.stage(n, TOTAL, state, text)


def result_rows(outcome: str, old: str = "", new: str = "", worker: str = "", health: str = "", why: str = "",
                log: Path | str = "", next_steps: tuple | list = (), follow: bool = True) -> tuple[str, str, list]:
    """(title, style, rows) of the panel that ends an update. `outcome`: `updated`; `rolled_back` (the new install
    failed its check and the previous commit was installed again); `failed` (the worker was started on whatever is
    installed); `waiting` (work was still running, nothing was installed, the machine stays paused). The install
    script draws the two failure panels itself from these rows, because `work` may be the thing that is broken."""
    again = "work update --follow" if follow else "work update"
    if outcome == "updated":
        title, style = "UPDATE COMPLETE", "ok"
        facts = [("Version", f"{old}  {ui.arrow()}  {new}" if old else new), ("Worker", worker), ("Health", health)]
        todo = list(next_steps) or ["Nothing to do."]
    elif outcome == "waiting":
        title, style = "UPDATE NOT STARTED", "warn"
        facts = [("What failed", why), ("Now", "this machine stays paused: it claims nothing new, and nothing was "
                                               "installed")]
        todo = ["Wait for the work to finish, then run:  work update",
                "Or requeue a run you do not want to wait for:  work release <key>  and then  work update --now",
                "To claim work again without updating:  work worker resume"]
    elif outcome == "broken":
        title, style = "NO WORKING WORKCARD", "err"
        facts = [("What failed", why), ("Now", "neither the new version nor the previous one could be installed: fm "
                                               "does not start on this machine and the worker is not running"),
                 ("Log", str(log))]
        todo = ["Close everything that uses Workcard here (editors, terminals, scripts that call fm)",
                "Install it again by hand:  uv tool install --force --reinstall <the [update] source>",
                "Then:  work update --check  and  work worker install"]
    else:
        title, style = "UPDATE FAILED", "err"
        now = (f"the previous version, {old}, was installed again and the worker runs on it" if outcome == "rolled_back"
               else "the worker was started again on whatever is installed")
        facts = [("What failed", why), ("Now", now + "; work status and work doctor say UPDATE FAILED until an update "
                                                     "succeeds"), ("Log", str(log))]
        todo = ["Read the last lines of the output above, or the whole log", f"Run it again: {again}"]
    facts = [(k, v) for k, v in facts if v]
    pad = max(len(k) for k, _ in facts) + 2
    numbered = todo != ["Nothing to do."]
    rows = [*((k.ljust(pad), v) for k, v in facts), "", "Next",
            *((f"  {i}. " if numbered else "  ", t) for i, t in enumerate(todo, 1))]
    return title, style, rows


def result_panel(outcome: str, w: int | None = None, **kw) -> str:
    """The end of an update, drawn: a box for `updated`, `rolled_back`, `failed` and `waiting` (see result_rows), one
    line for `current` (the commit that was installed is the one that was there before), with the next steps under
    it when there are any."""
    if outcome == "current":
        lines = [f"  {ui.paint('Already up to date:', 'ok')} {kw.get('new', '')} reinstalled, nothing changed."]
        worker = kw.get("worker", "")
        todo = ([] if not worker or worker.startswith(("resumed", "registered and resumed")) else [f"Worker {worker}"])
        for i, t in enumerate([*todo, *(kw.get("next_steps") or ())], 1):
            lines.append(f"  Next {i}. {t}")
        w = w or ui.wrap_width()
        return "\n".join(l for line in lines for l in ui.wrap(line, w, hang="    "))
    title, style, rows = result_rows(outcome, **kw)
    return ui.box(rows, title, style, w)


_WHY = "\x00why\x00"                     # stands for the reason, which only the running script knows


def _panel_code(outcome: str, system: str, old: str, log: Path, follow: bool, indent: str = "") -> str:
    """The lines of the install script that draw a failure panel (result_rows), for PowerShell or bash. ASCII only:
    Windows PowerShell 5.1 reads a script without a byte order mark in the machine's code page."""
    title, style, rows = result_rows(outcome, old=old, why=_WHY, log=log, follow=follow)
    windows = system == "Windows"
    color = {"err": "'Red'", "warn": "'Yellow'"}[style] if windows else {"err": '"$r"', "warn": '"$y"'}[style]
    top, row, end = ("PanelTop", "PanelRow", "PanelEnd") if windows else ("panel_top", "panel_row", "panel_end")
    quote = _ps_quote if windows else _sh_quote
    reason = "$why" if windows else '"$1"'
    out = [f"  {top} {color} {quote(title)}"]
    for r in rows:
        label, text = r if isinstance(r, tuple) else (r, "")
        out.append(f"  {row} {color} {quote(label)} {reason if text == _WHY else quote(text)}")
    out.append(f"  {end} {color}")
    if windows:
        out.append("  Done")
    if indent:
        out = [indent + line for line in out]
    return "\n".join(out)


def _fill(helpers: str) -> str:
    return helpers.replace("@TOTAL@", str(TOTAL)).replace("@TAIL@", str(TAIL_LINES))


# The script's own output. Every line is one Write-Host (or printf) that ends the line; nothing is piped to the
# window, so no native program's stderr reaches it as a red PowerShell error record. ASCII only.
PS_FOLLOW = r"""$W = 79
try { $cw = $Host.UI.RawUI.WindowSize.Width; if ($cw -ge 40) { $W = [Math]::Min($cw - 1, 100) } } catch { }
$from = 0; $n = 4; $tail = $null
$MARK = @{ ok = 'ok  '; work = '..  '; warn = 'warn'; fail = 'FAIL' }
$COLOR = @{ ok = 'Green'; work = 'Cyan'; warn = 'Yellow'; fail = 'Red' }
function Note($m, $c = 'Cyan') { $m | Out-File -Append -Encoding utf8 $log }
function Say($m = '', $c = $null) { if ($c) { Write-Host $m -ForegroundColor $c } else { Write-Host $m } }
function Wrap($text, $w) {
  # the text as lines of at most $w columns, broken at spaces; a longer word is cut
  $out = New-Object System.Collections.Generic.List[string]
  $line = ''
  foreach ($word in ("$text" -split '\s+')) {
    while ($word.Length -gt $w) {
      if ($line -ne '') { $out.Add($line); $line = '' }
      $out.Add($word.Substring(0, $w)); $word = $word.Substring($w)
    }
    if ($word -eq '') { continue }
    if ($line -eq '') { $line = $word }
    elseif (($line.Length + 1 + $word.Length) -le $w) { $line = "$line $word" }
    else { $out.Add($line); $line = $word }
  }
  if ($line -ne '' -or $out.Count -eq 0) { $out.Add($line) }
  $out
}
function Step($k, $state, $m) {
  # one numbered step on its own line (and in the log); long text continues under itself
  "[$k/@TOTAL@] $state $m" | Out-File -Append -Encoding utf8 $log
  $first = $true
  foreach ($l in @(Wrap $m ($W - 14))) {
    if ($first) {
      Write-Host "  [$k/@TOTAL@] " -NoNewline -ForegroundColor DarkGray
      Write-Host ($MARK[$state]) -NoNewline -ForegroundColor ($COLOR[$state])
      Write-Host "  $l"
    } else { Write-Host ((' ' * 14) + $l) }
    $first = $false
  }
}
function Lines { @(Get-Content -Encoding UTF8 $log -ErrorAction SilentlyContinue).Count }
function Grab {
  # what the running step wrote to the log (the installer, or the check): its last lines, without the frame
  # PowerShell 5.1 puts around a native program's stderr
  if ($null -ne $script:tail) { return }
  $noise = '^(At .+:\d+ char:\d+|\s*\+ .*|\s*)$'
  $script:tail = @(Get-Content -Encoding UTF8 $log -ErrorAction SilentlyContinue | Select-Object -Skip $script:from |
    Where-Object { $_ -notmatch $noise } | Select-Object -Last @TAIL@)
}
function Tail {
  if (-not $script:tail) { return }
  Write-Host ''
  Write-Host '  The last lines of the output (all of it is in update.log):' -ForegroundColor DarkGray
  foreach ($t in $script:tail) { foreach ($l in @(Wrap $t ($W - 6))) { Write-Host "    | $l" -ForegroundColor DarkGray } }
}
function PanelTop($c, $title) {
  Write-Host ''
  Write-Host ('+-- ' + $title + ' ' + ('-' * [Math]::Max($W - 6 - $title.Length, 3)) + '+') -ForegroundColor $c
}
function PanelRow($c, $label, $text) {
  $first = $true
  foreach ($l in @(Wrap $text ($W - 4 - $label.Length))) {
    $head = if ($first) { $label } else { ' ' * $label.Length }
    Write-Host '| ' -NoNewline -ForegroundColor $c
    Write-Host (($head + $l).PadRight($W - 4)) -NoNewline
    Write-Host ' |' -ForegroundColor $c
    $first = $false
  }
}
function PanelEnd($c) { Write-Host ('+' + ('-' * ($W - 2)) + '+') -ForegroundColor $c }
function Done {
  # work has exited, so the shell printed its prompt before this script wrote its first line
  Write-Host ''
  Write-Host '  (finished: press Enter if no prompt is showing)' -ForegroundColor DarkGray
}
"""

PS_QUIET = r"""$from = 0; $n = 4
function Note($m, $c = 'Cyan') { $m | Out-File -Append -Encoding utf8 $log }
function Step($k, $state, $m) { "[$k/@TOTAL@] $state $m" | Out-File -Append -Encoding utf8 $log }
function Say($m = '', $c = $null) { }
function Lines { 0 }
function Grab { }
function Tail { }
function PanelTop($c, $title) { }
function PanelRow($c, $label, $text) { }
function PanelEnd($c) { }
function Done { }
"""

SH_FOLLOW = r"""W=$(tput cols 2>/dev/null || echo 80)
case "$W" in ''|*[!0-9]*) W=80;; esac
[ "$W" -lt 40 ] && W=80
[ "$W" -gt 101 ] && W=101
W=$((W - 1))
from=0; n=4; tail_text=; grabbed=
note() { echo "$1" >> "$log"; }
good() { note "$1"; }
bad() { note "$1"; }
say() { printf '%s%s%s\n' "${2:-}" "${1:-}" "${2:+$z}"; }
# the text as lines of at most $2 columns, broken at spaces
wrap() { printf '%s\n' "$1" | fold -s -w "$2" | sed 's/ *$//'; }
step() {
  # one numbered step on its own line (and in the log); long text continues under itself
  local mark col first=1 l
  case "$2" in ok) mark='ok  '; col=$g;; work) mark='..  '; col=$c;; warn) mark='warn'; col=$y;; *) mark='FAIL'; col=$r;; esac
  echo "[$1/@TOTAL@] $2 $3" >> "$log"
  while IFS= read -r l; do
    if [ -n "$first" ]; then printf '  %s[%s/@TOTAL@]%s %s%s%s  %s\n' "$d" "$1" "$z" "$col" "$mark" "$z" "$l"; first=
    else printf '%14s%s\n' '' "$l"; fi
  done < <(wrap "$3" $((W - 14)))
}
lines() { wc -l < "$log" 2>/dev/null | tr -d ' '; }
# what the running step wrote to the log (the installer, or the check): its last lines
grab() {
  [ -n "$grabbed" ] && return
  grabbed=1
  tail_text=$(tail -n +$((from + 1)) "$log" 2>/dev/null | grep -v '^[[:space:]]*$' | tail -n @TAIL@)
}
show_tail() {
  local l
  [ -z "$tail_text" ] && return
  printf '\n  %sThe last lines of the output (all of it is in update.log):%s\n' "$d" "$z"
  while IFS= read -r l; do printf '    %s| %s%s\n' "$d" "$l" "$z"; done < <(wrap "$tail_text" $((W - 6)))
}
panel_top() {
  local k=$((W - 6 - ${#2}))
  [ "$k" -lt 3 ] && k=3
  printf '\n%s+-- %s %s+%s\n' "$1" "$2" "$(printf '%*s' "$k" '' | tr ' ' '-')" "$z"
}
panel_row() {
  local first=1 l pad
  pad=$(printf '%*s' "${#2}" '')
  while IFS= read -r l; do
    if [ -n "$first" ]; then l="$2$l"; first=; else l="$pad$l"; fi
    printf '%s|%s %-*s %s|%s\n' "$1" "$z" $((W - 4)) "$l" "$1" "$z"
  done < <(wrap "$3" $((W - 4 - ${#2})))
}
panel_end() { printf '%s+%s+%s\n' "$1" "$(printf '%*s' $((W - 2)) '' | tr ' ' '-')" "$z"; }
"""

SH_QUIET = r"""from=0; n=4
note() { echo "$1" >> "$log"; }
good() { note "$1"; }
bad() { note "$1"; }
step() { echo "[$1/@TOTAL@] $2 $3" >> "$log"; }
say() { :; }
lines() { echo 0; }
grab() { :; }
show_tail() { :; }
panel_top() { :; }
panel_row() { :; }
panel_end() { :; }
"""


def script(home: Path, pid: int | None, install_cmd: list[str], system: str | None = None, follow: bool = False,
           expect: str | None = None, previous: str | None = None, tool: str | None = None,
           stop: list[str] | None = None, start: list[str] | None = None,
           rollback: list[str] | None = None, old_version: str | None = None, fm: list[str] | None = None,
           holder_patterns: tuple | None = None, retry_wait_s: int = RETRY_WAIT_S,
           leftover: dict | None = None) -> tuple[Path, str]:
    """The detached script: wait for the calling `work` to exit, stop the background worker and every process that holds
    the tool folder (the worker's `python -m foreman`, the apps' `work mcp` servers and the fm.exe launchers that start
    them, anything else running from the folder), wait until they are gone (bounded), install, check the new install
    (`work update --check`: key modules import, commit matches `expect`), re-register the worker, resume, run the doctor.

    2026-11-09: uv failed with 'failed to remove directory ...\\Scripts: access denied' because the worker and the
    apps' servers still held files, and the script left PAUSED behind with the old version and said nothing. Now
    PAUSED is removed on every path, a failure writes UPDATE-FAILED (shown by work status and work doctor) and restarts
    the worker that is registered, on whatever is installed.

    With `follow` the script also shows the install in the terminal: one numbered line per step (STEPS), the last
    lines of the installer's output when it fails, and a panel that says how it ended (the new install draws the
    success one, `work update --report`; the script draws the failure ones itself). The installer's own output goes
    to the log in both modes. Without `follow` nothing is printed. On Linux and macOS `work update --follow` replaces its own process with this script, so there is no
    pid to wait for; on Windows `work` exits and the script keeps writing into the same console.

    `pid` None: the caller is the worker itself (update when idle), which does not exit on its own; the script stops
    it with the task or service like every other process in the tool folder.

    `rollback` (the install command for `previous`, see rollback_command): when the installer fails or the new
    install does not pass its check, the script installs the previous commit again, checks that (`work update --check
    --expect-commit <previous>`: the modules import and the commit is the old one), and only then re-registers and
    starts the worker on it, leaving UPDATE-FAILED naming both commits. Without it, or without a known `previous`,
    a failure ends at the marker. A failure also adds a `target: <commit>` line to the marker when the expected
    commit is known (failed_target).

    2026-11-26 (#93: a script kept starting `work approve`, one of them held the tool folder, the installer failed
    with "access denied" and removed the old copy without writing the new one; every `work` then raised
    ModuleNotFoundError and the promised rollback never ran, because a failed installer was not a failed check):
    - the script holds <home>/update.lock (updatelock.py) from before it stops anything until the tool folder is
      whole again, so every other `work` leaves at once instead of holding the folder; its own `work` commands pass
      because it sets FOREMAN_UPDATING;
    - the installer, and the rollback's installer, run up to INSTALL_TRIES times, `retry_wait_s` apart, and the
      processes that hold the tool folder are stopped again before each further try;
    - a failure asks whether anything installed still starts (`work --version`). When nothing does, the marker says in
      plain words that this machine has no working Workcard and needs a person, and the worker is not started.

    `leftover` (old_install): the install made before the rename is still here. Its folder holds the tool folder too, and
    once the new install has passed its check the script removes it, then installs the same commit again, because
    `uv tool uninstall` also deletes the `fm` launcher the two tools shared (2026-11-28, a real run: `work` and
    `workcard` survived, `fm` did not, and plugins built before still run `fm mcp`). A failure to remove it is only
    noted.

    `work` (default `work` on PATH) and `holder_patterns` (the command-line fragments that mark a process as holding the
    tool folder, besides living in it) exist for the tests, which run this script against fakes."""
    system = system or platform.system()
    if not previous:
        rollback = None
    from .updatelock import ENV as LOCK_ENV, NAME as LOCK_NAME, OLD_ENV as OLD_LOCK_ENV
    log = home / "update.log"
    paused = home / "PAUSED"
    marker = home / FAILED_MARKER
    lock = home / LOCK_NAME
    fm = list(fm or ["workcard"])      # the full name: `fm`, the old short form, will go
    tries = INSTALL_TRIES
    tool = tool or tool_dir()
    olds = (leftover["folder"],) if leftover else ()
    stop = stop or service_stop_command(system)
    start = start or service_start_command(system)
    check_args = (f" --expect-commit {expect}" if expect else "") + (f" --previous-commit {previous}" if previous else "")
    report_args = "".join(f" {flag} {value}" for flag, value in (("--old-version", old_version), ("--old-commit", previous))
                          if value and not _needs_quotes(str(value)))
    old = version_text(old_version, previous)
    checked = f"The new install is whole{f' and at commit {expect[:7]}' if expect else ''}"
    by_hand = " ".join(install_cmd)                 # for the marker of a machine left without Workcard
    broken_why = (f"{NO_FOREMAN}: work cannot run and the worker cannot start. A person must close everything that "
                  f"uses Workcard there and install it again by hand: {by_hand}")
    if system == "Windows":
        path = home / "update.ps1"
        ps = lambda cmd: " ".join(_ps_quote(a) if _needs_quotes(a) else a for a in cmd)
        inst, stop_cmd, start_cmd, fm_cmd = ps(install_cmd), ps(stop), ps(start), ps(fm)
        patterns = (("-m workcard", "-m foreman", "workcard.exe", "work.exe", "fm.exe") if holder_patterns is None else tuple(holder_patterns)) + olds
        more = "".join(f" -or $_.CommandLine -like {_ps_quote('*' + pat + '*')}" for pat in patterns)
        # the installer's and the helpers' output goes to the log in both modes; --follow adds the step lines, the
        # last lines of the output on a failure and the result panel (2026-11-25: the raw output scrolled past, the
        # doctor's long lines filled the window and nothing said how it ended)
        tee = "Out-File -Append -Encoding utf8 $log"
        panel = lambda outcome, indent="": _panel_code(outcome, "Windows", old=old, log=log, follow=follow, indent=indent)
        if follow:
            helpers = _fill(PS_FOLLOW)
            # work writes to the console itself here (no pipe), so it sees the window's width and may use colour
            doctor = (f"Say ''\n$LASTEXITCODE = 1\n& {fm_cmd} update --report{report_args} --apps-stopped $apps\n"
                      "if ($LASTEXITCODE -ne 0) { Say '  work update finished. The summary could not be shown: run work doctor' 'Green' }\n"
                      "\"== doctor output shown on the terminal\" | Out-File -Append -Encoding utf8 $log")
        else:
            helpers = _fill(PS_QUIET)
            doctor = f"& {fm_cmd} doctor 2>&1 | Out-File -Append -Encoding utf8 $log"
        wait = f"while (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ Start-Sleep -Seconds 1 }}\n" if pid else ""
        target = f"\n  \"target: {expect}\" | Out-File -Append -Encoding utf8 $marker" if expect else ""
        bad_check, rollback_fn = "Fail", ""
        if rollback:
            bad_check = "Rollback"
            new = f"{expect[:7]}" if expect else "the source's head"
            rollback_fn = f"""function Rollback($why) {{
  # the new install is not usable (or was never written): put back the commit that was installed before, check it,
  # and only then start the worker; the failure stays visible
  Grab
  Note "== work update FAILED: $why" 'Red'
  Step $n 'fail' $why
  Note "== rolling back to {previous[:7]}: {ps(rollback)}" 'Yellow'
  Step $n 'work' 'Putting the previous version ({previous[:7]}) back'
  StopHolders {RETRY_HOLDERS_WAIT_S}
  $rc = TryInstall 'the rollback' {{ & {ps(rollback)} 2>&1 | {tee} }}
  if ($rc -eq 0) {{
    $global:LASTEXITCODE = 1
    & {fm_cmd} update --check --expect-commit {previous} 2>&1 | {tee}
    $rc = $global:LASTEXITCODE
  }}
  if ($rc -ne 0) {{
    Remove-Item -Force $marker -ErrorAction SilentlyContinue
    Fail "$why; the rollback from {new} to {previous} failed too (exit $rc)"
  }}
  # the check of the old install cleared the marker; the failed update must stay visible until a person has looked
  "work update failed $(Get-Date -Format o): $why; rolled back from {new} to {previous}", "log: $log",
  "fix: read the log; the worker runs the previous version. Run work update again from your own PowerShell once the cause is fixed (a successful update clears this file)" |
    Out-File -Encoding utf8 $marker{target}
  Unlock
  Note "== re-registering the background worker on the previous version ({previous[:7]})"
  & {fm_cmd} worker install 2>&1 | {tee}
  Remove-Item -Force $paused -ErrorAction SilentlyContinue
  Note "== work update rolled back to {previous[:7]} $(Get-Date -Format o); work status and work doctor show UPDATE FAILED until an update succeeds" 'Yellow'
  Step $n 'warn' 'The previous version ({previous[:7]}) is back and the worker runs on it'
  Tail
{panel("rolled_back")}
  exit 1
}}
"""
        ps_old = ""
        if leftover:
            ps_old = f"""Note "== removing the install from before the rename: {_ps_text(ps(leftover['cleanup']))}"
StopHolders {RETRY_HOLDERS_WAIT_S}
$LASTEXITCODE = 0
& {ps(leftover['cleanup'])} 2>&1 | {tee}
if ($LASTEXITCODE -ne 0) {{ Note "== it could not be removed (exit $LASTEXITCODE); the new install is used either way" 'Yellow' }}
# uv removes the launchers the two tools shared (fm.exe): install the same commit again to put every launcher back
Note "== putting the launchers back: {_ps_text(ps(leftover['relink']))}"
$rc = TryInstall 'putting the launchers back' {{ & {ps(leftover['relink'])} 2>&1 | {tee} }}
if ($rc -ne 0) {{ {bad_check} "the launchers could not be put back after removing the install from before the rename" }}
"""
        text = f"""$ErrorActionPreference = 'Continue'
$log = {_ps_quote(log)}
$paused = {_ps_quote(paused)}
$marker = {_ps_quote(marker)}
$lock = {_ps_quote(lock)}
# `work --home X update`: the check, the re-register and the doctor below must act on that same home (review of #48)
# (both names: a WORKCARD_HOME set on this machine would win over FOREMAN_HOME)
$env:WORKCARD_HOME = {_ps_quote(home)}
$env:FOREMAN_HOME = {_ps_quote(home)}
# every other work leaves at once while $lock exists (updatelock.py); the work commands this script runs itself pass
$env:{LOCK_ENV} = '1'
$env:{OLD_LOCK_ENV} = '1'
$tool = {_ps_quote(tool)}.TrimEnd('\\') + '\\'
{helpers}function Unlock {{ Remove-Item -Force $lock -ErrorAction SilentlyContinue }}
function Holders {{
  # the worker (python -m foreman), the apps' `work mcp` servers and the fm.exe launcher that starts them, and anything
  # else running out of the tool folder: uv cannot replace the folder or Scripts\\fm.exe while one of them lives
  # ($tool ends with a separator, so a sibling `foreman-x` tool folder is not stopped with it)
  Get-CimInstance Win32_Process | Where-Object {{
    $_.ProcessId -ne $PID -and (
      ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($tool, 'OrdinalIgnoreCase')) -or
      $_.CommandLine -like "*$tool*"{more}) }}
}}
function StopHolders($seconds) {{
  # stop whatever holds the tool folder and wait, at most $seconds, until it is gone
  $deadline = (Get-Date).AddSeconds($seconds)
  while ($true) {{
    $left = @(Holders)
    if ($left.Count -eq 0) {{ break }}
    $left | ForEach-Object {{ Note "stopping $($_.ProcessId): $($_.CommandLine)"; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}
    if ((Get-Date) -ge $deadline) {{ break }}
    Start-Sleep -Seconds 1
  }}
}}
function TryInstall($what, $block) {{
  # the installer, up to {tries} times: it cannot remove the tool folder while one process holds a file in it
  # (2026-11-26, #93: a script kept starting work commands), so the holders are stopped again before each further try
  $rc = 1
  for ($try = 1; $try -le {tries}; $try++) {{
    $global:LASTEXITCODE = 1
    & $block
    $rc = $global:LASTEXITCODE
    if ($rc -eq 0) {{ break }}
    Note "== $what exited $rc (try $try of {tries})" 'Yellow'
    if ($try -lt {tries}) {{
      Step $n 'warn' "$what failed (exit $rc), try $try of {tries}: stopping what holds the tool folder, then again"
      StopHolders {RETRY_HOLDERS_WAIT_S}
      Start-Sleep -Seconds {retry_wait_s}
    }}
  }}
  return $rc
}}
function Fail($why) {{
  Grab
  Note "== work update FAILED: $why" 'Red'
  Step $n 'fail' $why
  # does anything that is installed still start? (#93: the old copy was removed and the new one never written)
  $global:LASTEXITCODE = 1
  try {{ & {fm_cmd} --version 2>&1 | {tee} }} catch {{ $global:LASTEXITCODE = 1 }}
  $works = ($global:LASTEXITCODE -eq 0)
  if (-not $works) {{
    "work update failed $(Get-Date -Format o): $why. {_ps_text(broken_why)}", "log: $log",
    "fix: install Workcard again by hand, then work update --check and work worker install (a successful check clears this file)" |
      Out-File -Encoding utf8 $marker
  }} elseif (-not (Test-Path $marker)) {{
    "work update failed $(Get-Date -Format o): $why", "log: $log",
    "fix: read the log, then run work update again from your own PowerShell (a successful update clears this file)" |
      Out-File -Encoding utf8 $marker
  }}{target}
  Remove-Item -Force $paused -ErrorAction SilentlyContinue
  Unlock
  if ($works) {{
    Note "the worker is started again on whatever is installed; work status and work doctor show UPDATE FAILED until an update succeeds" 'Yellow'
    & {start_cmd} 2>&1 | {tee}
    Tail
{panel("failed", "  ")}
  }} else {{
    Note "== {NO_FOREMAN}: the worker is not started. A person must install it again: {_ps_text(by_hand)}" 'Red'
    Step $n 'fail' '{NO_FOREMAN}: install it again by hand'
    Tail
{panel("broken", "  ")}
  }}
  exit 1
}}
{rollback_fn}Note "== work update started $(Get-Date -Format o)"
"pid=$PID", "since=$([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())" | Out-File -Encoding ascii $lock
{wait}Say ''
Note "stopping the background worker: {stop_cmd}"
& {stop_cmd} 2>&1 | {tee}
$held = @(Holders)
$apps = @($held | Where-Object {{ $_.CommandLine -match '\\bmcp\\b' }}).Count
$held | ForEach-Object {{ Note "stopping $($_.ProcessId): $($_.CommandLine)"; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}
$deadline = (Get-Date).AddSeconds({HOLDERS_WAIT_S})
while ((Get-Date) -lt $deadline) {{
  $left = @(Holders)
  if ($left.Count -eq 0) {{ break }}
  $left | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}
  Start-Sleep -Seconds 1
}}
$left = @(Holders)
if ($left.Count -gt 0) {{
  Note "still holding the tool folder after {HOLDERS_WAIT_S}s: $(($left | ForEach-Object {{ $_.ProcessId }}) -join ', ')" 'Yellow'
  Step 4 'warn' "Still holding the tool folder after {HOLDERS_WAIT_S}s: process $(($left | ForEach-Object {{ $_.ProcessId }}) -join ', ') (the install may fail)"
}} elseif ($held.Count -gt 0) {{
  Step 4 'ok' "Stopped $($held.Count) process(es) that held the tool folder ($apps of them work mcp servers of open apps)"
}} else {{
  Step 4 'ok' 'No helper processes were running'
}}
Note "== installing: {inst}"
Step 5 'work' 'Installing (a minute or two; the installer writes to update.log)'
$n = 5; $from = Lines; $clock = [Diagnostics.Stopwatch]::StartNew()
$rc = TryInstall 'the install' {{ & {inst} 2>&1 | {tee} }}
if ($rc -ne 0) {{ {bad_check} "install exited $rc after {tries} tries" }}
Step 5 'ok' "Installed in $([int]$clock.Elapsed.TotalSeconds)s"
Note "== checking the install"
$n = 6; $from = Lines
if (-not (Get-Command {ps(fm[:1])} -ErrorAction SilentlyContinue)) {{ {bad_check} "work is not on PATH after the install" }}
$LASTEXITCODE = 1
& {fm_cmd} update --check{check_args} 2>&1 | {tee}
if ($LASTEXITCODE -ne 0) {{ {bad_check} "the new install did not pass its check (exit $LASTEXITCODE)" }}
Step 6 'ok' '{checked}'
{ps_old}Unlock
Note "== re-registering the background worker"
$n = 7; $LASTEXITCODE = 0
& {fm_cmd} worker install 2>&1 | {tee}
$rc = $LASTEXITCODE
Remove-Item -Force $paused -ErrorAction SilentlyContinue
if ($rc -eq 0) {{ Step 7 'ok' 'Worker registered again and resumed' }} else {{ Step 7 'warn' "work worker install exited $($rc): see update.log (the pause is lifted)" }}
{doctor}
Note "== work update finished $(Get-Date -Format o)" 'Green'
Done
"""
        return path, text
    path = home / "update.sh"
    sh = lambda cmd: " ".join(_sh_quote(a) if _needs_quotes(a) else a for a in cmd)
    inst, stop_cmd, start_cmd, fm_cmd = sh(install_cmd), sh(stop), sh(start), sh(fm)
    patterns = (("-m workcard", "-m foreman", "workcard mcp", "work mcp", "fm mcp") if holder_patterns is None else tuple(holder_patterns)) + olds
    more = "".join(f"pgrep -f -- {_sh_quote(pat)}; " for pat in patterns)
    out = '>> "$log" 2>&1'                          # the installer's output: the log, in both modes
    panel = lambda outcome, indent="": _panel_code(outcome, system, old=old, log=log, follow=follow, indent=indent)
    if follow:
        head = f"""#!/usr/bin/env bash
# Ctrl+C mid-install would leave the worker paused and unregistered, so this script ignores it
trap '' INT
set -o pipefail
log={_sh_quote(log)}
c=; g=; r=; y=; d=; z=
if [ -t 1 ] && [ -z "${{NO_COLOR:-}}" ] && [ -z "${{FM_PLAIN:-}}" ] && [ "${{TERM:-}}" != dumb ]; then
  c=$'\\e[36;1m'; g=$'\\e[32;1m'; r=$'\\e[31;1m'; y=$'\\e[33;1m'; d=$'\\e[2m'; z=$'\\e[0m'
fi
""" + _fill(SH_FOLLOW)
        wait = ""                                   # work update --follow became this script: there is no pid to wait for
        # work writes to the terminal itself here (no pipe), so it sees the window's width and may use colour
        doctor = (f"say\n{fm_cmd} update --report{report_args} --apps-stopped \"$apps\" || "
                  "say '  work update finished. The summary could not be shown: run work doctor' \"$g\"\n"
                  'echo "== doctor output shown on the terminal" >> "$log"')
    else:
        head = f"""#!/usr/bin/env bash
log={_sh_quote(log)}
""" + _fill(SH_QUIET)
        wait = f"while kill -0 {pid} 2>/dev/null; do sleep 1; done\n" if pid else ""
        doctor = f'{fm_cmd} doctor >> "$log" 2>&1'
    target = f"\n  echo {_sh_quote('target: ' + expect)} >> \"$marker\"" if expect else ""
    bad_check, rollback_fn = "fail", ""
    if rollback:
        bad_check = "rollback"
        new = f"{expect[:7]}" if expect else "the source's head"
        rollback_fn = f"""rollback() {{
  # the new install is not usable (or was never written): put back the commit that was installed before, check it,
  # and only then start the worker; the failure stays visible
  grab
  bad "work update FAILED: $1"
  step "$n" fail "$1"
  note "== rolling back to {previous[:7]}: {sh(rollback)}"
  step "$n" work 'Putting the previous version ({previous[:7]}) back'
  stop_holders {RETRY_HOLDERS_WAIT_S}
  rc=0
  try_install 'the rollback' {sh(rollback)} || rc=$?
  if [ "$rc" -eq 0 ]; then {fm_cmd} update --check --expect-commit {previous} {out} || rc=$?; fi
  if [ "$rc" -ne 0 ]; then
    rm -f "$marker"
    fail "$1; the rollback from {new} to {previous} failed too (exit $rc)"
  fi
  # the check of the old install cleared the marker; the failed update must stay visible until a person has looked
  printf '%s\\n' "work update failed $(date -Iseconds): $1; rolled back from {new} to {previous}" "log: $log" \\
    "fix: read the log; the worker runs the previous version. Run work update again once the cause is fixed (a successful update clears this file)" > "$marker"{target}
  unlock
  note "== re-registering the background worker on the previous version ({previous[:7]})"
  {fm_cmd} worker install {out}
  rm -f "$paused"
  bad "work update rolled back to {previous[:7]} $(date -Iseconds); work status and work doctor show UPDATE FAILED until an update succeeds"
  step "$n" warn 'The previous version ({previous[:7]}) is back and the worker runs on it'
  show_tail
{panel("rolled_back")}
  exit 1
}}
"""
    sh_old = ""
    if leftover:
        sh_old = f"""note "== removing the install from before the rename: {sh(leftover['cleanup'])}"
stop_holders {RETRY_HOLDERS_WAIT_S}
{sh(leftover['cleanup'])} {out} || note "== it could not be removed (exit $?); the new install is used either way"
# uv removes the launchers the two tools shared (fm): install the same commit again to put every launcher back
note "== putting the launchers back: {sh(leftover['relink'])}"
try_install 'putting the launchers back' {sh(leftover['relink'])} || {bad_check} "the launchers could not be put back after removing the install from before the rename"
{fm_cmd} --version {out} || {bad_check} "Workcard does not start after removing the install from before the rename"
"""
    text = head + f"""paused={_sh_quote(paused)}
marker={_sh_quote(marker)}
lock={_sh_quote(lock)}
# `work --home X update`: the check, the re-register and the doctor below must act on that same home (review of #48)
# (both names: a WORKCARD_HOME set on this machine would win over FOREMAN_HOME)
export WORKCARD_HOME={_sh_quote(home)} FOREMAN_HOME={_sh_quote(home)}
# every other work leaves at once while $lock exists (updatelock.py); the work commands this script runs itself pass
export {LOCK_ENV}=1 {OLD_LOCK_ENV}=1
unlock() {{ rm -f "$lock"; }}
tool={_sh_quote(tool)}; tool="${{tool%/}}/"      # with its separator, so a sibling foreman-x tool folder is left alone
# the worker (python -m foreman), the apps' work mcp servers and anything else running from the tool folder hold files
# the installer has to replace
holders() {{ {{ {more}pgrep -f -- "$tool"; }} 2>/dev/null | grep -vx "$$" | sort -u; }}
# stop whatever holds the tool folder and wait, at most $1 seconds, until it is gone
stop_holders() {{
  local i p
  for i in $(seq "$1"); do
    [ -z "$(holders)" ] && return 0
    for p in $(holders); do note "stopping $p"; kill -9 "$p" 2>/dev/null || true; done
    sleep 1
  done
  return 0
}}
# the installer ($2...), up to {tries} times: it cannot replace the tool folder while one process holds a file in it
# (2026-11-26, #93: a script kept starting work commands), so the holders are stopped again before each further try
try_install() {{
  local what=$1 try rc=1
  shift
  for try in $(seq {tries}); do
    rc=0
    "$@" {out} || rc=$?
    [ "$rc" -eq 0 ] && return 0
    note "== $what exited $rc (try $try of {tries})"
    if [ "$try" -lt {tries} ]; then
      step "$n" warn "$what failed (exit $rc), try $try of {tries}: stopping what holds the tool folder, then again"
      stop_holders {RETRY_HOLDERS_WAIT_S}
      sleep {retry_wait_s}
    fi
  done
  return "$rc"
}}
fail() {{
  grab
  bad "work update FAILED: $1"
  step "$n" fail "$1"
  # does anything that is installed still start? (#93: the old copy was removed and the new one never written)
  works=1
  {fm_cmd} --version {out} || works=
  if [ -z "$works" ]; then
    printf '%s\\n' "work update failed $(date -Iseconds): $1. "{_sh_quote(broken_why)} "log: $log" \\
      "fix: install Workcard again by hand, then work update --check and work worker install (a successful check clears this file)" > "$marker"
  elif [ ! -e "$marker" ]; then
    printf '%s\\n' "work update failed $(date -Iseconds): $1" "log: $log" \\
      "fix: read the log, then run work update again (a successful update clears this file)" > "$marker"
  fi{target}
  rm -f "$paused"
  unlock
  if [ -n "$works" ]; then
    note "the worker is started again on whatever is installed; work status and work doctor show UPDATE FAILED until an update succeeds"
    {start_cmd} {out} || true
    show_tail
{panel("failed", "  ")}
  else
    note "== {NO_FOREMAN}: the worker is not started. A person must install it again: "{_sh_quote(by_hand)}
    step "$n" fail '{NO_FOREMAN}: install it again by hand'
    show_tail
{panel("broken", "  ")}
  fi
  exit 1
}}
{rollback_fn}note "== work update started $(date -Iseconds)"
printf 'pid=%s\\nsince=%s\\n' "$$" "$(date +%s)" > "$lock"
{wait}say
note "stopping the background worker: {stop_cmd}"
{stop_cmd} {out} || true
held=0; apps=0
for p in $(holders); do
  args=$(ps -o args= -p "$p" 2>/dev/null)
  note "stopping $p: $args"
  held=$((held + 1)); case " $args " in *" mcp "*) apps=$((apps + 1));; esac
  kill "$p" 2>/dev/null || true
done
for i in $(seq {HOLDERS_WAIT_S}); do
  [ -z "$(holders)" ] && break
  for p in $(holders); do kill -9 "$p" 2>/dev/null || true; done
  sleep 1
done
if [ -n "$(holders)" ]; then
  note "still holding the tool folder after {HOLDERS_WAIT_S}s: $(holders | tr '\\n' ' ')"
  step 4 warn "Still holding the tool folder after {HOLDERS_WAIT_S}s: process $(holders | tr '\\n' ' ')(the install may fail)"
elif [ "$held" -gt 0 ]; then
  step 4 ok "Stopped $held process(es) that held the tool folder ($apps of them work mcp servers of open apps)"
else
  step 4 ok 'No helper processes were running'
fi
note "== installing: {inst}"
step 5 work 'Installing (a minute or two; the installer writes to update.log)'
n=5; from=$(lines); SECONDS=0
try_install 'the install' {inst} || {bad_check} "install exited $? after {tries} tries"
good "installed"
step 5 ok "Installed in ${{SECONDS}}s"
note "== checking the install"
n=6; from=$(lines)
command -v {sh(fm[:1])} >/dev/null 2>&1 || {bad_check} "work is not on PATH after the install"
{fm_cmd} update --check{check_args} {out} || {bad_check} "the new install did not pass its check (exit $?)"
step 6 ok '{checked}'
{sh_old}unlock
note "== re-registering the background worker"
n=7; rc=0
{fm_cmd} worker install {out} || rc=$?
rm -f "$paused"
good "worker resumed"
if [ "$rc" -eq 0 ]; then step 7 ok 'Worker registered again and resumed'; else step 7 warn "work worker install exited $rc: see update.log (the pause is lifted)"; fi
{doctor}
good "work update finished $(date -Iseconds)"
"""
    return path, text


def local_claims(control, host: str) -> list[str]:
    try:
        control.refresh()
    except Exception:
        pass
    return sorted(c["key"] for c in control._active_claims(control.root) if c.get("worker") == host)


def launch(path: Path, follow: bool, system: str | None = None, from_worker: bool = False) -> None:
    """Start the install script. Detached by default. With `follow` on Linux and macOS this process becomes the
    script (os.execvp keeps the terminal and releases the tool folder); on Windows the script is started attached
    to this console and `work` exits so the script can replace the folder.

    `from_worker`: the caller is the background worker, which the script is about to stop. The script must not go
    down with it, so it is started outside the worker's Task Scheduler job (Windows, when the job allows it) or
    outside the service's control group (Linux under systemd, when systemd-run is there)."""
    system = system or platform.system()
    if system == "Windows":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) if follow else windows_launch_flags()
        quiet = {} if follow else dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
        if from_worker:
            try:
                subprocess.Popen(cmd, creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000),
                                 close_fds=True, stdin=subprocess.DEVNULL, **quiet)
                return
            except OSError:
                # The job does not allow a breakaway. Started the plain way the script would be inside the worker's
                # job and die with it at its own `schtasks /End`, half-way through the install. A process created
                # through WMI belongs to the WMI service, not to this job (2026-11-26).
                if launch_outside_job(path):
                    return
        subprocess.Popen(cmd, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL, **quiet)
    elif follow:
        sys.stdout.flush()
        os.execvp("bash", ["bash", str(path)])
    else:
        import shutil
        cmd = ["bash", str(path)]
        if from_worker and system == "Linux" and os.environ.get("INVOCATION_ID") and shutil.which("systemd-run"):
            cmd = ["systemd-run", "--user", "--scope", "--quiet", *cmd]
        subprocess.Popen(cmd, start_new_session=True, close_fds=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch_outside_job(path: Path, run_=None) -> bool:
    """Start the install script through WMI (Win32_Process.Create): the new process is a child of the WMI provider
    host, outside the job object Task Scheduler put the worker in, so ending the worker's task does not end it.
    Such a process starts with the account's default environment, not this one's, so the PATH on which this worker
    finds `uv` and `work` is handed over. The script is dot-sourced, which is what `-File` does: its top-level
    variables are the session's (`$LASTEXITCODE` among them). True when WMI reports the process as created."""
    search = os.environ.get("PATH", "").replace('"', "")
    inner = ("powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command \""
             + (f"$env:PATH = {_ps_quote(search)}; " if search else "") + f". {_ps_quote(path)}\"")
    ask = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine = "
           + _ps_quote(inner) + "}; if ($r.ReturnValue -eq 0) { exit 0 } else { exit 1 }")
    try:
        r = (run_ or run)(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ask],
                          check=False, timeout=60)
    except Exception:
        return False
    return r.returncode == 0


def start_unattended(cfg, spec: str, expect: str, say=print) -> bool:
    """The automatic update (autoupdate.py): the worker hands its own reinstall to the same detached script `work update`
    uses. The caller has already established that nothing runs here. Pauses the worker (a PAUSED that starts with
    AUTO_PAUSE: the script removes it, and a worker that finds it with no update running removes it too), notes the
    attempt (one automatic try per commit), writes the script (with the rollback to the installed commit) and starts
    it; the script stops this worker with its task or service. Returns False, with nothing changed, when the install
    cannot be started from here."""
    from .detect import in_packaged_app
    if in_packaged_app():
        say("idle: no automatic update from inside an MSIX app (the install would land in the app's private storage)")
        return False
    try:
        # the commit the worker decided on, not whatever the source's branch points at when the installer runs
        # (2026-12-13: the unpinned source was installed, and the commit was only compared afterwards, by the new code)
        install_cmd = installer(pinned_spec(spec, expect) or spec)
    except SystemExit as e:
        say(f"idle: no automatic update: {e}")
        return False
    previous = install_info()["commit"]
    paused = cfg.home / "PAUSED"
    paused.write_text(f"{AUTO_PAUSE} to {expect[:7]} since {iso()}\n", encoding="utf-8")
    try:
        path, text = script(cfg.home, None, install_cmd, expect=expect, previous=previous,
                            rollback=rollback_command(spec, previous), leftover=old_install(spec, expect))
        path.write_text(text, encoding="utf-8")
        launch(path, False, from_worker=True)
    except Exception as e:
        paused.unlink(missing_ok=True)
        say(f"idle: the automatic update could not be started: {type(e).__name__}: {e}")
        return False
    try:
        record_attempt(cfg.home, expect, previous)
    except OSError as e:
        say(f"could not note the update attempt ({e}); it may be tried again")
    return True


def update(cfg, control, source: str | None = None, now: bool = False, wait_minutes: float = 60,
           dry_run: bool = False, say=print, sleep=time.sleep, follow: bool = False) -> int:
    from .detect import in_packaged_app
    spec = source_spec(cfg, source)
    if in_packaged_app() and not dry_run:
        say("refused: this process runs inside an MSIX app (Claude Desktop); an install from here lands in the app's "
            "private storage and breaks `work` everywhere else. Run work update from your own PowerShell.")
        return 1
    install_cmd = installer(spec)
    previous = install_info()["commit"]
    path, text = script(cfg.home, os.getpid(), install_cmd, follow=follow, previous=previous,
                        rollback=rollback_command(spec, previous), leftover=old_install(spec))
    stop = service_stop_command()
    if dry_run:
        say(f"would pause the worker ({cfg.home / 'PAUSED'}), wait for this machine's claims to finish"
            f"{' (skipped with --now)' if now else f' (up to {wait_minutes:g} min)'}, run `{' '.join(stop)}`,")
        say(f"then start {path} {'in this terminal (--follow)' if follow else 'detached'}, which does "
            f"(the expected commit is looked up with git ls-remote at run time):\n{text}")
        return 0
    if say is print:
        ui.banner("update")
    # one short line per step and per fact, each its own say(): the hand-over used to be one 300-character sentence
    w = ui.wrap_width()
    fact = lambda label, text: [say(l) for l in ui.wrap(text, w, first=f"  {label:<9}", hang=" " * 11)]
    (cfg.home / "PAUSED").write_text(f"paused for work update since {iso()}\n", encoding="utf-8")
    say(step_line(1, "ok", "Worker paused: nothing new is claimed on this machine"))
    if now:
        say(step_line(2, "ok", "Not waiting for running work (--now)"))
    else:
        deadline = time.monotonic() + wait_minutes * 60
        waited = False
        while True:
            claims = local_claims(control, cfg.host)
            if not claims:
                break
            if time.monotonic() >= deadline:
                why = f"still running after {wait_minutes:g} min: {', '.join(claims)}"
                say(step_line(2, "fail", why))
                say("")
                say(result_panel("waiting", why=why))
                return 1
            waited = True
            with ui.spinner(f"waiting for {', '.join(claims)} to finish (work release <key> requeues one you do not want to wait for)", say):
                sleep(WAIT_POLL_S)
        say(step_line(2, "ok", "The running work has finished" if waited else "No work is running here"))
    r = run(stop, check=False, timeout=60)
    say(step_line(3, "ok", f"Background worker stopped ({' '.join(stop)})") if r.returncode == 0
        else step_line(3, "warn", f"Background worker: {(r.stderr or r.stdout).strip()[:200] or 'not running'}"))
    # the commit the source points at right now, so the script can tell a real update from a half-done one (2026-11-09)
    expect = expected_commit(spec)
    if expect:                                # install that commit, not whatever the branch points at a minute later
        install_cmd = installer(pinned_spec(spec, expect) or spec)
    info = install_info()
    previous = info["commit"]
    back = rollback_command(spec, previous)
    path, text = script(cfg.home, os.getpid(), install_cmd, follow=follow, expect=expect, previous=previous,
                        rollback=back, old_version=info["version"], leftover=old_install(spec, expect))
    path.write_text(text, encoding="utf-8")
    say("")
    fact("Installed", version_text(info["version"], previous))
    fact("Source", spec)
    if expect:
        fact("Target", f"expecting commit {expect[:7]} (the install is checked against it)")
    fact("Log", str(cfg.home / "update.log"))
    say("")
    if follow:
        say(f"  Steps 4 to {TOTAL} follow in this window (Ctrl+C is ignored until they finish)."
            + (" Your prompt comes back first: wait for the UPDATE box." if platform.system() == "Windows" else ""))
    else:
        say(f"  Steps 4 to {TOTAL} run in the background once this command exits:")
        for n in range(4, TOTAL + 1):
            say(step_line(n, "todo", STEPS[n - 1]))
        say("")
        say("  Next")
        for label, line in (("1.", f"Watch the log until it says `work update finished`: {cfg.home / 'update.log'}"),
                            ("2.", "Run work doctor"),
                            ("", "If the install fails, work status and work doctor say UPDATE FAILED and "
                                 + ("the previous version is installed again." if back and previous else
                                    "the worker is started again on whatever is installed.")),
                            ("", "work update --follow shows all of it in this window next time.")):
            for l in ui.wrap(line, w, first=f"   {label:<3}", hang=" " * 6):
                say(l)
    launch(path, follow)
    return 0


def worker_text(results: list) -> str:
    """What the result panel says about the worker, from the doctor's checks: paused, not registered, or registered
    and resumed with the task or service the system reports."""
    by = {c.name: c for c in results}
    if "paused" in by:
        return f"PAUSED ({by['paused'].detail}): work worker resume"
    bw = by.get("background worker")
    if bw is None:
        return "resumed"
    if bw.status != "ok":
        return f"not registered ({bw.detail}): work worker install"
    return f"registered and resumed: {bw.detail}"


def report(old_version: str | None = None, old_commit: str | None = None, apps_stopped: int = 0, say=print,
           results: list | None = None, info: dict | None = None, w: int | None = None) -> int:
    """`work update --report`: the last step, run by the install script from the NEW install once it is checked and the
    worker is registered again. It writes to the terminal itself (the script does not pipe it), so it knows the
    window's width and whether it shows colour. Prints the health check in brief (doctor.render_brief) and the
    result panel: old and new version, the worker, and what is left to do. `results` and `info` are for tests."""
    from . import doctor
    info = info or install_info()
    problem = ""
    if results is None:
        say(step_line(TOTAL, "work", "Health check (work doctor)"))
        try:
            from . import config
            results = doctor.checks(config.load(strict=False))
        except BaseException as e:               # a broken config must not hide that the install itself worked
            if isinstance(e, KeyboardInterrupt):
                raise
            results, problem = [], f"{type(e).__name__}: {e}"
    fails = [c for c in results if c.status == doctor.FAIL]
    warns = [c for c in results if c.status == doctor.WARN]
    if problem:
        say(step_line(TOTAL, "warn", f"The health check could not run ({problem}): run work doctor"))
        health = "not checked: run work doctor"
    else:
        say(step_line(TOTAL, "fail" if fails else "warn" if warns else "ok", "Health check"))
        say("")
        say(doctor.render_brief(results, w or "auto"))
        health = doctor.counts(results)
    next_steps = []
    if apps_stopped:
        next_steps.append(f"Restart the Claude app sessions that use Workcard tools: {apps_stopped} work mcp "
                          f"server{'' if apps_stopped == 1 else 's'} of open apps had to be stopped for the install")
    if fails:
        next_steps.append(f"Fix `{fails[0].name}`: {fails[0].fix or fails[0].detail}")
    new_commit = info.get("commit")
    same = bool(old_commit and new_commit and (new_commit.startswith(old_commit) or old_commit.startswith(new_commit)))
    say("")
    say(result_panel("current" if same else "updated", w=w, old=version_text(old_version, old_commit) if old_commit or old_version else "",
                     new=version_text(info.get("version"), new_commit), worker=worker_text(results), health=health,
                     next_steps=next_steps))
    return 0

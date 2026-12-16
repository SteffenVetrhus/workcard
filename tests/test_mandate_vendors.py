"""2026-11-09: a card for a newly added vendor sat under "The milestone mandate only allows claude, codex" with no
warning, and re-approving the mandate to fix it reset every other setting."""
import argparse

import pytest

from workcard import cli, mandate
from workcard.board import status_lines
from workcard.taskspec import Requires
from tests.test_gap_fixes import K, add, world  # noqa: F401  (fixture)


def approve_args(milestone="Select", **kw):
    base = dict(action="approve", milestone=milestone, vendor=None, criteria=None, max_attempts=None, max_usd=None,
                vendors=None, no_auto_rebuild=False, max_corrections=None, require_review=None, launch=None,
                walkthrough=None, known_gap=None, clear=None)
    return argparse.Namespace(**{**base, **kw})


def antigravity_card(q):
    return add(q, "new vendor", state_="ready", milestone="Select", requires=Requires(agent="antigravity"))


# -- (a) re-approving keeps what is not given ---------------------------------------------------------------------
def test_reapproving_a_mandate_keeps_settings_not_given(world):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner", criteria=["mail keeps focus"], max_attempts=7, max_usd=40,
                    max_corrections=2, reviews=["visual"], vendors=["claude", "codex"], launch="run.bat")
    out = mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["claude", "codex", "antigravity"])
    m = out["mandate"]
    assert m["policy"]["max_attempts"] == 7 and m["policy"]["max_usd"] == 40 and m["policy"]["max_corrections"] == 2
    assert m["policy"]["reviews"] == ["visual"] and m["policy"]["vendors"] == ["antigravity", "claude", "codex"]
    assert m["criteria"] == ["mail keeps focus"] and m["handoff"]["launch"] == "run.bat"
    assert set(out["kept"]) >= {"max_attempts", "max_usd", "max_corrections", "reviews"}
    assert mandate.intact(m)
    lifted = mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["any"])["mandate"]
    assert lifted["policy"]["vendors"] is None and lifted["policy"]["max_usd"] == 40


def test_fm_mandate_approve_shows_what_it_kept(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner", max_usd=40)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_mandate(approve_args(max_attempts=5))
    out = capsys.readouterr().out
    assert '"max_usd": 40' in out and '"max_attempts": 5' in out and "kept from the previous approval (not given now): max_usd" in out


# -- (b) add-vendor / remove-vendor -------------------------------------------------------------------------------
def test_fm_mandate_add_and_remove_vendor(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner", max_usd=40, vendors=["claude", "codex"])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    with pytest.raises(SystemExit) as e:
        cli.main(["mandate", "add-vendor", "Select", "antigravity"])
    assert e.value.code == 0 and "antigravity, claude, codex" in capsys.readouterr().out
    m = mandate.active(ctl.mandates())["Select"]                    # still intact, so still active
    assert m["policy"]["vendors"] == ["antigravity", "claude", "codex"] and m["policy"]["max_usd"] == 40
    with pytest.raises(SystemExit) as e:
        cli.main(["mandate", "remove-vendor", "Select", "codex"])
    assert e.value.code == 0
    assert mandate.active(ctl.mandates())["Select"]["policy"]["vendors"] == ["antigravity", "claude"]


def test_add_vendor_to_a_mandate_that_allows_any(world):
    cfg, q, ctl, _ = world
    add(q, state_="ready", milestone="Select")
    mandate.approve(q, ctl, cfg, "Select", "owner")
    ok, msg = mandate.set_vendors(ctl, "Select", "owner", add=["antigravity"])
    assert ok and "already allows any agent" in msg
    assert not mandate.set_vendors(ctl, "Nope", "owner", add=["x"])[0]


# -- (c) the excluded vendor is said out loud ---------------------------------------------------------------------
def test_vendor_block_names_the_excluded_agent(world):
    cfg, q, ctl, _ = world
    n = antigravity_card(q)
    mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["claude", "codex"])
    from workcard.taskspec import parse_card
    m = mandate.active(ctl.mandates())["Select"]
    why = mandate.vendor_block(cfg, parse_card(q.get("acme/app", n).body), m)
    assert "only allows claude, codex" in why and "'antigravity'" in why and "add-vendor" in why
    assert mandate.vendor_block(cfg, parse_card(add_body(q)), m) == ""     # requires.agent: any runs on claude


def add_body(q):
    return q.get("acme/app", add(q, "any agent", state_="ready", milestone="Select")).body


def test_fm_status_shows_the_vendor_reason_on_the_starving_card(world):
    cfg, q, ctl, _ = world
    antigravity_card(q)
    mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["claude", "codex"])
    row = next(l for l in status_lines(cfg, q, ctl) if "STARVING" in l)
    assert K in row and "only allows claude, codex" in row and "antigravity" in row


def test_fm_task_lint_warns_on_an_excluded_vendor(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    antigravity_card(q)
    mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["claude", "codex"])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_task_lint(argparse.Namespace(file=None, target=K, fix=False))
    assert "no agent may run it" in capsys.readouterr().out


def test_fm_approve_warns_on_an_excluded_vendor(world, monkeypatch, capsys):
    cfg, q, ctl, _ = world
    antigravity_card(q)
    mandate.approve(q, ctl, cfg, "Select", "owner", vendors=["claude", "codex"])
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    cli.cmd_approve(argparse.Namespace(target=K))
    out = capsys.readouterr().out
    assert "WARNING: #1 will not start" in out and "work mandate add-vendor" in out
    mandate.set_vendors(ctl, "Select", "owner", add=["antigravity"])
    cli.cmd_approve(argparse.Namespace(target=K))
    assert "will not start" not in capsys.readouterr().out

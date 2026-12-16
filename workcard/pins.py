"""Host pins kept outside the approved card text (`work pin KEY --host NAME`, issue 72, 2026-11-27).

`requires.host` in a card pins it to named machines, but it is part of the card's text, so adding it to an approved
card voided the approval ("the card changed since approval"), although a pin changes where a card runs, not what it
does. A pin set with `work pin` lives in the card's task record in the control repo (`pin: {host, by, at}`), which the
approval digest never covers. The worker's matching reads it in place of `requires.host` (apply), `work why` shows it
(why_lines), and under the people rules setting or clearing it is a RELEASE (people.py: whoever may approve, retry or
cancel the card). `work pin KEY --clear` removes it, and the card's own `requires.host` (if any) applies again.

A worker that predates this ignores the record's pin: it still honours the card's `requires.host`, and nothing else.
"""
from __future__ import annotations

import re

from . import state
from .util import iso

HOST = re.compile(r"^[A-Za-z0-9*?\[\]._-]{1,64}$")     # a worker host name, or a glob of them (as requires.host takes)


def host_pin(rec: dict | None) -> list[str]:
    """The hosts the record pins the card to ([] when it has no pin)."""
    pin = (rec or {}).get("pin") or {}
    hosts = pin.get("host") if isinstance(pin, dict) else None
    return [str(h) for h in hosts if isinstance(h, str) and h.strip()] if isinstance(hosts, list) else []


def apply(card, rec: dict | None):
    """The card as the worker's matching sees it: with a pin in the record, its `requires.host` is the pin."""
    hosts = host_pin(rec)
    if not hosts:
        return card
    return card.model_copy(update={"requires": card.requires.model_copy(update={"host": hosts})})


def problems(hosts: list[str]) -> list[str]:
    out = []
    if not hosts:
        out.append("name at least one host (--host NAME), or --clear")
    for h in hosts:
        if not HOST.match(h.strip()):
            out.append(f"{h!r} is not a host name (letters, digits, . _ - and the globs * ? [ ])")
    return out


def set_pin(control, key: str, hosts: list[str] | None, by: str) -> dict:
    """Pin `key` to `hosts` (None or []: clear the pin) in one control-repo transaction. Returns {"before", "after"}:
    the hosts pinned before and now."""
    want = list(dict.fromkeys(h.strip() for h in hosts or [] if h.strip()))
    out = {"before": [], "after": want}

    def mutate(root):
        rec = state.read(root, key)
        out["before"] = host_pin(rec)
        if out["before"] == want:
            return False
        if want:
            rec["pin"] = {"host": want, "by": by, "at": iso()}
            event = f"pinned to {', '.join(want)} by {by}"
        else:
            rec.pop("pin", None)
            event = f"host pin cleared by {by}"
        state.write(root, rec, event)
        return True
    control.transact(mutate, f"pin {key}: {', '.join(want) or 'cleared'}")
    return out


def why_lines(rec: dict | None, card=None) -> list[str]:
    """What `work why` says about a pin."""
    hosts = host_pin(rec)
    if not hosts:
        return []
    pin = (rec or {}).get("pin") or {}
    over = list(getattr(getattr(card, "requires", None), "host", None) or [])
    return [f"  · pinned to {', '.join(hosts)} by {pin.get('by') or '?'} at {state.when(pin.get('at'))} (work pin; "
            "not part of the approved text)"
            + (f"; it overrides the card's requires.host {', '.join(over)}" if over and over != hosts else "")
            + "; work pin --clear removes it"]

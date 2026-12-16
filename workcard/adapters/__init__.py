from __future__ import annotations

from .. import names

from .base import Adapter, GenericAdapter, RunContext
from .claude import ClaudeAdapter
from .cloud import CloudAdapter
from .managed import ManagedAdapter
from .codex import CodexAdapter

BUILTIN: dict[str, type[Adapter]] = {"claude": ClaudeAdapter, "codex": CodexAdapter,
                                     "generic": GenericAdapter, "cloud": CloudAdapter,
                                     "managed": ManagedAdapter}


def get_adapter(name: str, settings: dict | None = None) -> Adapter:
    settings = settings or {}
    cls = BUILTIN.get(settings.get("kind", name))
    if cls is None:
        for ep in names.entry_points("adapters"):
            if ep.name == name:
                cls = ep.load()
                break
    if cls is None:
        raise KeyError(f"unknown agent adapter {name!r}")
    a = cls(settings)
    a.name = name
    a.kind = settings.get("kind", cls.name)
    return a


__all__ = ["Adapter", "RunContext", "get_adapter", "BUILTIN"]

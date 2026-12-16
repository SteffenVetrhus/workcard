"""The tool's first name, kept so that what older versions wrote down keeps working.

The package is `workcard`. Installations made before the rename registered `python -m foreman ...` as the background
worker, the MCP server and the Claude Code hooks, and third-party plugins import `foreman.adapters` and
`foreman.runners`. This package makes `foreman` and every `foreman.<module>` the same module objects as `workcard` and
`workcard.<module>`, so `foreman.adapters.Adapter is workcard.adapters.Adapter`. Nothing new should import it.
"""
from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

import workcard

OLD, NEW = "foreman", "workcard"


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Finds `foreman.x.y` and hands back the already imported (or freshly imported) `workcard.x.y`."""

    def find_spec(self, name, path=None, target=None):
        if not name.startswith(OLD + ".") or name == OLD + ".__main__":
            return None
        new = NEW + name[len(OLD):]
        if importlib.util.find_spec(new) is None:
            return None
        return importlib.util.spec_from_loader(name, self)

    def create_module(self, spec):
        return importlib.import_module(NEW + spec.name[len(OLD):])

    def exec_module(self, module):
        pass                                   # the workcard module ran its code when it was imported


if not any(isinstance(f, _Alias) for f in sys.meta_path):
    sys.meta_path.insert(0, _Alias())

__version__ = workcard.__version__

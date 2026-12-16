"""Workcard: quantified, parallel, vendor-neutral agent work coordinated through git + GitHub."""


def _installed_version() -> str:
    """The version of the installed package (0.1.<commits on main>, see version.py); "dev" when run from a checkout
    that was never installed. The same answer as `ui.version()`."""
    try:
        from importlib.metadata import version
        return version("workcard")      # names.DIST, not imported: `-m workcard` loads only updatelock before its check
    except Exception:
        return "dev"


__version__ = _installed_version()

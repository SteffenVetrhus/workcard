"""Only here to work out the version at build time: everything else is in pyproject.toml.

The number is `<BASE>.<commits on main>` (workcard/version.py, where BASE lives). pip and uv build from a full clone
when they install from git, so the count is the real one; a build that cannot count gets `<BASE>.0+unknown` and still
succeeds.
"""
import importlib.util
from pathlib import Path

from setuptools import setup

HERE = Path(__file__).resolve().parent


def _version() -> str:
    try:
        # by path, not `import workcard`: the build environment has setuptools and nothing else
        spec = importlib.util.spec_from_file_location("_foreman_version", HERE / "workcard" / "version.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.build_version(HERE)
    except Exception:
        return "0.0.0+unknown"


setup(version=_version())

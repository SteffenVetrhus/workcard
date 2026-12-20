"""The tool's names, and the names it had before it was renamed from Foreman to Workcard.

Identifiers that live on shared repositories (the `fm:*` labels, `fm/accepted/...` tags, branch prefixes, the control
repo's files and record fields) never changed. What lives on one machine moved to the new name with a fallback to the
old one: an existing installation keeps working with nothing renamed by hand. This module is the standard library
only, so anything may import it.
"""
from __future__ import annotations

PRODUCT = "Workcard"
DIST = "workcard"                     # the distribution and the import package
OLD_DIST = "foreman"                  # the distribution before the rename; `import foreman` still works (foreman/)
COMMANDS = ("workcard", "work")       # `work` is the short form
OLD_COMMAND = "fm"                    # the first short form: still installed, hidden, and says so when a person types it
# third-party plugins register under these entry-point groups; the old groups are still read
ENTRY_GROUPS = {"runners": ("workcard.runners", "foreman.runners"),
                "adapters": ("workcard.adapters", "foreman.adapters")}


def entry_points(kind: str) -> list:
    """Every entry point registered for `kind` ("runners" or "adapters"), the new group first, then the old one."""
    from importlib.metadata import entry_points as eps
    out = []
    for group in ENTRY_GROUPS[kind]:
        out.extend(eps(group=group))
    return out


def installed_version(default: str = "dev") -> str:
    """The version of the installed distribution; `default` when it is not installed (a checkout never installed)."""
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version(DIST)
    except PackageNotFoundError:
        return default


# -- environment variables: WORKCARD_<X> first, then the old FOREMAN_<X> ---------------------------------------------------
ENV_PREFIX, OLD_ENV_PREFIX = "WORKCARD_", "FOREMAN_"


def env_keys(name: str) -> tuple[str, str]:
    """("WORKCARD_X", "FOREMAN_X") for "X", "WORKCARD_X" or "FOREMAN_X"."""
    for prefix in (ENV_PREFIX, OLD_ENV_PREFIX):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return ENV_PREFIX + name, OLD_ENV_PREFIX + name


def getenv(name: str, default=None, environ=None):
    """The value of WORKCARD_<name>, else FOREMAN_<name>, else `default`. An empty value counts as not set, as every
    `os.environ.get(...) or ...` before the rename did."""
    import os
    environ = os.environ if environ is None else environ
    for key in env_keys(name):
        if environ.get(key):
            return environ[key]
    return default


def both(name: str, value: str) -> dict:
    """{"WORKCARD_<name>": value, "FOREMAN_<name>": value}: what the tool sets for a process it starts, so a script
    written against either name reads it, and a stale value of one name inherited from the parent cannot win."""
    return dict.fromkeys(env_keys(name), value)


def setenv(name: str, value: str, environ=None) -> None:
    """Set both names in this process's environment (both)."""
    import os
    (os.environ if environ is None else environ).update(both(name, value))


def secret_env(name: str, environ=None) -> str:
    """The name of the variable that holds a secret by default ("CLAUDE_API_KEY" -> "WORKCARD_CLAUDE_API_KEY"): the
    old FOREMAN_ name when only that one is set on this machine, the new name otherwise (also in messages)."""
    import os
    environ = os.environ if environ is None else environ
    new, old = env_keys(name)
    return old if environ.get(old) and not environ.get(new) else new


# -- the card's context, for the processes of a run ------------------------------------------------------------------------
# What a check, a generate step, a job or the build session may read about the card it works for (WORKCARD_CARD, ...).
# Not every name exists everywhere: a generate step has no tested commit yet, and the merge queue has no run, so no
# branch, generation, run id, base or run folder (docs/reference/environment-variables.md has the table).
CARD_ENV = ("CARD", "NUMBER", "REPO", "BRANCH", "GENERATION", "RUN_ID", "BASE_SHA", "TESTED_SHA", "RUN_DIR")


def card_env(env: dict, values: dict) -> dict:
    """`env` with the card's context set from `values` ({"CARD": "owner/repo#n", ...}), under both names. Every name of
    CARD_ENV that `values` lacks is removed: "not set" means absent, and a variable of the same name on the machine
    (or inherited from a session the worker was started in) never reaches a check in its place."""
    out = {k: v for k, v in env.items() if not any(k.upper() == key for name in CARD_ENV for key in env_keys(name))}
    for name in CARD_ENV:
        if values.get(name) not in (None, ""):
            out.update(both(name, str(values[name])))
    return out


# -- a code repo's own files for Workcard, and a run's folder -------------------------------------------------------------
# A repo keeps its recipes and the automatic director's rules in `.workcard/`. They used to live in `.foreman/`, which
# is also the folder every run works in (RUN_FOLDER): that folder is ignored in a worker's clone, so a card could not
# add a recipe, and an agent could not tell "inside a run" from "a repo with recipes" (issue 6). The old place is still
# read when the new one has nothing.
REPO_DIR, OLD_REPO_DIR = ".workcard", ".foreman"
RUN_FOLDER = ".foreman"


def repo_paths(rel: str) -> tuple[str, str]:
    """(".workcard/<rel>", ".foreman/<rel>"): where one of a repo's own files is looked for, in that order."""
    return f"{REPO_DIR}/{rel}", f"{OLD_REPO_DIR}/{rel}"


def in_run_folder(path: str) -> bool:
    """Whether a path relative to a worktree is the run folder or inside it."""
    p = str(path).replace("\\", "/").removeprefix("./")
    return p == RUN_FOLDER or p.startswith(RUN_FOLDER + "/")


# -- the home folder -------------------------------------------------------------------------------------------------------
HOME_DIR, OLD_HOME_DIR = ".workcard", ".foreman"


def default_home(user_home=None) -> str:
    """Where this machine's settings live when WORKCARD_HOME / FOREMAN_HOME is not set: ~/.workcard, but an existing
    ~/.foreman when ~/.workcard does not exist (a machine set up before the rename is never moved)."""
    import os
    base = os.path.expanduser("~") if user_home is None else str(user_home)
    new, old = os.path.join(base, HOME_DIR), os.path.join(base, OLD_HOME_DIR)
    return old if not os.path.exists(new) and os.path.isdir(old) else new


def home_dir(environ=None, user_home=None) -> str:
    """The home folder: WORKCARD_HOME, else FOREMAN_HOME, else default_home."""
    return getenv("HOME", environ=environ) or default_home(user_home)


# the tool's own notes in check output, job tails and logs start with this; the old prefix is still recognised
NOTE = "[workcard]"
NOTE_PREFIXES = ("[workcard]", "[foreman]")

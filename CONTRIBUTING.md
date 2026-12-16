# Contributing

This page gets you from a clone to a passing test run, and shows where to add an agent adapter, a job runner or
a documentation page.

## Set up

Clone the repository, create a virtual environment and install Workcard in editable mode with the development
tools.

Linux and macOS:

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Windows (PowerShell):

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

Use the environment's `python` and `work` for everything below: `.venv/bin/python` on Linux and macOS,
`.venv\Scripts\python` on Windows. The commands on this page write `python` for short.

An editable install keeps the version number from the day it was installed. `work --version` prints
`0.1.0+unknown` when the commits cannot be counted. That is expected in a development checkout.

## Make targets

With `make` available (Linux and macOS have it; on Windows use Git Bash with `choco install make`), the
Makefile wraps the commands on this page. `make help` lists the targets:

| Target | Runs |
|---|---|
| `make venv` | Creates `.venv` and installs Workcard with the dev tools |
| `make check` | `lint`, `typecheck`, `docs-check` and `test`: what a pull request must pass |
| `make lint` | ruff: errors and likely bugs, checked against Python 3.11, the oldest supported version |
| `make typecheck` | mypy on every module not listed as known-failing in `pyproject.toml` |
| `make test` / `make test-slow` | The fast suite, or everything including the slow tests, in parallel |
| `make coverage` | The fast suite with a coverage report (85% of `workcard/` on 2026-12-12) |
| `make docs` / `make docs-check` | Regenerates the generated reference pages, or fails when they are out of date |
| `make smoke` | Builds the wheel, installs it into a fresh environment and runs `work demo` |

CI (`.github/workflows/ci.yml`) runs the same targets. On a pull request it runs lint, the type check, the docs
check, the fast suite on Linux (Python 3.11 and 3.13, the latter with coverage) and Windows (3.11), and the smoke
test on Linux and Windows. Pushes to `main`, a weekly run and a manual run add macOS, Python 3.12 and the slow
suite. Run `make check` before you open a pull request.

Type checking is a ratchet. `[[tool.mypy.overrides]]` in `pyproject.toml` lists the modules that still have type
errors; mypy skips them and checks every other module. A new module is checked from the start. When you fix a
listed module, remove it from the list in the same pull request.

Lint is deliberately narrow: syntax errors, undefined and unused names, and likely bugs. A test module that
imports a fixture from another test module needs `# noqa: F401` on that import: pytest passes the fixture by
name, so ruff cannot see it used, and `make lint-fix` would otherwise delete it.

## Run the tests

The default run leaves out the slow tests:

```bash
python -m pytest -q
```

The slow tests drive several workers against real local git repositories. They are marked `slow` and are
skipped unless you pass `--slow`. Run everything in parallel:

```bash
python -m pytest -q --slow -n auto
```

`-n auto` comes from `pytest-xdist`, which the `dev` extra installs. On Windows every git process start costs a
few hundred milliseconds, much of it antivirus scanning, which is why the slow tests are kept out of the default
run and are best run in parallel.

Two tests print a whole card hand-over, from an agent filing a card through the MCP tools to a reviewer
accepting an exact commit. They use local repositories and a stand-in agent:

```bash
python -m pytest --slow -s -q tests/test_mcp_delivery.py tests/test_v1_fencing.py
```

## Try a change by hand

`work demo` and `work demo milestone` run the whole flow in a throwaway folder with no GitHub and no tokens. The
same milestone scenario runs as a test:

```bash
python -m pytest tests/test_milestone_proof.py --slow
```

## Where things are

| Path | Holds |
|---|---|
| `workcard/cli.py` | Every command: the parser (`build_parser`) and one `cmd_*` function per command |
| `workcard/config.py` | Loading `team.toml` and `worker.toml`; top-level defaults |
| `workcard/taskspec.py` | The card model, lint and filing rules |
| `workcard/control.py`, `workcard/state.py` | The control repo: transactions, claims, card state |
| `workcard/worker/` | The worker, one module per area: scheduling, runs, reviews, leads, the director, acceptance. See [Architecture](docs/explanation/architecture.md) |
| `workcard/mergeq.py` | The merge queue |
| `workcard/adapters/` | One module per kind of vendor: `claude`, `codex`, `cloud`, `managed`, and the generic base |
| `workcard/runners/` | Job runners: `shell`, `blender`, `unity` |
| `workcard/templates/` | Text Workcard installs into users' apps and repositories. It is product behaviour: change it with the same care as code |
| `unity/com.foreman.tools/` | The Unity package |
| `tools/` | Maintenance scripts, including the documentation generator |
| `docs/` | The documentation |

## Extend Workcard

**An agent adapter.** Subclass `workcard.adapters.Adapter` and implement `build_command`, `prepare` and
`on_line`. Register the class under the `workcard.adapters` entry-point group of your package:

```toml
[project.entry-points."workcard.adapters"]
gemini = "my_pkg:GeminiAdapter"
```

Many CLIs need no code at all: a `kind = "generic"` adapter in the settings is enough. See
[Add an agent CLI](docs/how-to/add-an-agent-cli.md).

**A job runner.** Subclass `workcard.runners.Runner` and implement `command`. Override `slot`, `ok`, `collect`,
`prepare` or `post` as needed. Register it under `workcard.runners`:

```toml
[project.entry-points."workcard.runners"]
houdini = "my_pkg:HoudiniRunner"
```

The groups' first names, `foreman.adapters` and `foreman.runners`, are still read, so a plugin registered
under them keeps loading. So does `import foreman.adapters`: the `foreman` package hands back the `workcard`
modules.

The built-in runners are `shell`, `blender` and `unity`; their arguments are in
[recipes and runners](docs/reference/recipes-and-runners.md).

**A queue backend.** `workcard.queue.Queue` is the interface, with two implementations: GitHub Issues and
`FileQueue`, a folder of JSON files for offline use (`[queue] backend = "file"`). There is no registration
point for a third: adding one means changing `make_queue` in `workcard/queue.py`.

**An artifact store.** `[artifacts] store` is `none`, `lan` (a shared folder, with `path`) or `gh-release` (a
GitHub release, with `repo`). The stores are in `workcard/artifacts.py`.

## Version numbers

Nobody types a version. `setup.py` computes `0.2.<commits on main>` when the package is built, so the number
rises with every merge. The base, `0.2`, is `BASE` in `workcard/version.py`: change it there for a release that
deserves a new base.

## Documentation

The documentation is plain Markdown under `docs/` and renders on GitHub. It is split by what the reader is
doing:

| Folder | Kind of page | Shape |
|---|---|---|
| `docs/tutorial/` | Learning: a first successful run | One path, every step shown, real output |
| `docs/how-to/` | Doing one job | Numbered steps; only the settings the job needs |
| `docs/reference/` | Looking something up | Tables; every command, field and key |
| `docs/explanation/` | Understanding how and why | Prose and diagrams; no steps |

Rules for every page:

- Start with what the reader can do after reading it.
- Use the terms in the [glossary](docs/reference/glossary.md), one word per thing. A card is a "card", not a
  "task"; a check is a "check"; the computer is a "machine" and the process on it a "worker".
- Write a setting with its table, as `[merge] max_rebases`, say which file it lives in and give its default.
- Show output only if a command really printed it. `work demo --keep` leaves a sandbox you can run commands
  against.
- Put a runnable command in a fenced `bash` block. Put syntax with brackets or alternatives in inline code.
- State what the code does today. Do not describe a behaviour you have not read in the code.

Three reference pages are generated from the code. After changing a command, a flag, a card field or an MCP
tool, regenerate them:

```bash
python tools/gen_docs.py
```

The script fails if a new argument or card field has no description: add one to the tables at the top of
`tools/gen_docs.py`.

`tests/test_docs.py` runs with the fast tests and checks that:

- the generated pages are current
- every relative link and anchor resolves
- every `work` command in a `bash` block parses, and every command and flag named inline exists
- `docs/reference/configuration.md` lists every setting the code keeps a default for, with that default

The settings reference is written by hand, because settings are read in many modules and have no single
schema. When you add a setting, add its row.

## Release notes

`docs/releases/` holds one dated note per release. Notes are a record: add a new one, and leave the old ones as
they are.

# Run fewer tests per card

After this page, each card runs only the tests its own change can reach, and a card whose check is
the whole test suite is refused when it is filed. The whole suite still runs before anything lands:
the merge queue runs every check as the card wrote it, on the merged result.

## Before you start

- The merge queue is on (`[merge] queue = true`). Without it nothing would run the full suite before
  a merge, so no check is narrowed. See [Enable the merge queue](enable-the-merge-queue.md).
- Your checks use `dotnet test` or pytest. Any other check, such as `node --test` or a Unity build,
  always runs as written.
- You may edit `team.toml` in the control repo (`work team edit`).

## 1. Map paths to tests

Say which tests each part of the repository reaches:

```toml
[tests]
narrow = false                    # team default; a card's narrow_checks overrides it
full_on = ["server/src/Game.Contracts/**", "**/*.csproj", "Directory.Build.props"]
ignore = ["docs/**", "**/*.md"]

[[tests.select]]
name = "sim"
paths = ["server/src/Game.Sim/**", "server/tests/Game.Sim.Tests/**"]
dotnet_filter = "FullyQualifiedName~Game.Sim"

[[tests.select]]
paths = ["tools/**"]
pytest = ["tools/tests"]
```

| Key | Default | Meaning |
|---|---|---|
| `[tests] narrow` | `false` | Whether cards narrow their checks when they do not say. |
| `[tests] full_on` | none | Globs for shared or risky files. A change to one runs every check in full. |
| `[tests] ignore` | none | Globs for changes that reach no test. They need no `[[tests.select]]` entry. |
| `[[tests.select]] paths` | required | Globs this entry covers. |
| `[[tests.select]] dotnet_filter` | none | The `--filter` expression for `dotnet test`. |
| `[[tests.select]] pytest` | none | A list of test paths for pytest. |
| `[[tests.select]] name` | none | A label. It appears only in the message about a bad entry. |

Each entry needs `paths` and at least one of `dotnet_filter` and `pytest`. A glob that starts with
`**/` also matches at the repository root, so `**/*.csproj` covers `Server.csproj`.

Filters and paths come only from `team.toml`, never from test output. They are limited to a few
characters so that the command reads the same in cmd.exe, PowerShell and sh:

| Value | Allowed |
|---|---|
| `dotnet_filter` | Letters, digits and `_ . ~ = ! & \| ( )`. No spaces or quotes. Balanced parentheses. At most 400 characters. |
| `pytest` path | Letters, digits and `_ . / : -`. Relative, no `..`, no leading `-` or `/`. At most 300 characters. |

## 2. Check the table

```bash
work doctor
```

`work doctor` warns under `tests selection` and names every bad entry and unknown key. While one
entry is bad, no card is narrowed and every check runs in full. When the table is fine,
`work doctor -v` lists the number of selections and the default. `work team edit` saves a `[tests]`
table without checking it, so run `work doctor` after each change.

## 3. Opt cards in

For one card, add the field to its YAML:

```yaml
narrow_checks: true
```

For every card, set the team default:

```toml
[tests]
narrow = true
```

A card's `narrow_checks: false` refuses narrowing whatever the default is. See
[Write a card](write-a-card.md) and the [card reference](../reference/card.md).

## 4. Know when a check is narrowed

When a run is verified, the worker lists the card's own changes against its base, counting both
sides of a rename. A check is narrowed only when all of these hold. Otherwise it runs exactly as the
card wrote it.

- The card has `type: agent`, and it is not a baseline card or a run that integrates other cards.
- The merge queue is on and `[tests]` has no errors.
- No changed path matches `full_on`.
- At least one changed path is outside `ignore`. When every changed path is ignored, the check runs
  in full.
- Every changed path outside `ignore` matches a `[[tests.select]]` entry that has a selection for
  this runner. A `.cs` change that only a `pytest` entry matches leaves `dotnet test` full.
- The command is one plain `dotnet test ...`, or `pytest ...`, `python -m pytest ...` or
  `uv run pytest ...`. It has no shell operators, quotes, parentheses, `%`, `$`, `^` or backticks.
- A `dotnet test` command has no `--filter` and no `--` of its own.
- A pytest command has only options and paths that exist. At least one selected path lies inside
  the paths the command names, and every such path exists.

What changes:

| Runner | Narrowed command |
|---|---|
| `dotnet test <args>` | Gets `--filter "<filter>"`. Several filters are joined as `(a)\|(b)`. |
| pytest | Its path arguments are replaced by the selected paths inside them. Options are kept. |

Narrowing applies to the run's own verification only:

- Pre-flight on the base commit runs the checks as written.
- The merge queue runs every check as the card wrote it, on the merged result.
- The merge queue never counts a narrowed pass as a pass of the full command.
- `[merge] full_check` and `full_check_at` stay the whole suite.

## 5. Read what a run selected

The run comment on the issue and the pull request body show the narrowed command in the check table
and add a **Test selection** list. `work why` shows the same lines for a verified, accepted, merged,
blocked or done card.

```bash
work why 42
```

The lines read like this:

```text
narrowed `dotnet test server` to FullyQualifiedName~Game.Sim (changed: server/src/Game.Sim/Combat.cs); the full suite runs in the merge queue
ran `dotnet test server` in full: server/src/Game.Contracts/Ids.cs is a full_on path
```

The run's evidence keeps `narrowed: {ran, selected, changed}` on each narrowed check.

## 6. Refuse cards that run the whole suite

To keep full suites out of cards, list the full-suite commands:

```toml
[cards]
forbid_acceptance = ["dotnet test server"]
```

A check is refused when one of its commands starts with the rule's words and has no narrowing
option. The default narrowing option is `--filter`. For another runner, name the options:

```toml
[cards]
forbid_acceptance = [
  "dotnet test server",
  { cmd = "pytest", unless = ["-k", "--lf"] },
]
```

A check is split at `&&`, `||`, `;` and `|`, and each part is compared. Every per-OS command and
every named target is checked too.

| Check | With the rules above |
|---|---|
| `dotnet test server --filter FullyQualifiedName~Game.Sim` | Passes |
| `dotnet test server/Game.Sim.Tests` | Passes: `server/Game.Sim.Tests` is not `server` |
| `dotnet test server` | Refused |
| `dotnet test ./server/ --no-build` | Refused |
| `cd repo && dotnet test server` | Refused |
| `pytest -k fog` | Passes |
| `pytest tools/tests/test_fog.py` | Refused: it starts with `pytest` and has neither `-k` nor `--lf` |

The refusal names the check and the option to add:

```text
check `dotnet test server` runs the full suite `dotnet test server`: cards and reviews run filtered tests only (the merge queue's full_check and nightly run everything); add `--filter`, e.g. `dotnet test server --filter FullyQualifiedName~MyFeature`
```

Where the rule applies:

- `work task new`, `work task lint`, the MCP tools `foreman_validate_card` and `foreman_create_task`,
  plans and recipes refuse such a card. A card with `narrow_checks: true` is refused too: its check
  as written is still the whole suite.
- A lead's amendment that replaces a check, and the automatic director's `approve`, are held to the
  same rule.
- `work approve` does not apply the rule. A card written by hand on GitHub, or filed before the rule
  existed, is released and run. Find such cards with `work task lint`:

  ```bash
  work task lint 42
  ```

- `[[schedules]]` in `team.toml` are exempt, so a nightly card may run everything.
- The Main red cards that the merge queue files are not checked when they are filed. `work task lint`
  accepts one that the queue approved itself, under `[merge] on_red = "fix_first"` or `"fix_card"`,
  until someone edits it. It reports the proposed Main red card, whose check is the whole suite,
  because that card is meant to be split.

`work team edit` refuses a misspelt `[cards]` key or a malformed rule, and `work doctor` names it.

## See also

- [Enable the merge queue](enable-the-merge-queue.md)
- [Write a card](write-a-card.md)
- [Verification](../explanation/verification.md)
- [Configuration reference](../reference/configuration.md)

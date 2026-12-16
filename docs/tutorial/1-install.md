# Install

After this page, `work` is installed on one machine and prints its version. This is the first of three tutorial
pages: next you [try the demo](2-try-the-demo.md), then you run [your first card](3-first-card.md).

## Before you start

You need:

- git
- Python 3.11 or newer
- the [GitHub CLI](https://cli.github.com/) (`gh`)
- [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/) to install with
- at least one agent CLI, `claude` or `codex`, for real work. The demo on the next page needs neither.

Keep your code repos and the Workcard home (`~/.workcard` by default) out of OneDrive, Dropbox and Google Drive
folders. Sync tools corrupt git worktrees. `work setup` refuses a home inside a synced folder and `work doctor` warns
about one. To put the home elsewhere, set `WORKCARD_HOME` to a local folder.

## 1. Sign in to GitHub

```bash
gh auth login
```

```bash
gh auth setup-git
```

The second command lets git use the same sign-in. Workcard clones and pushes over HTTPS and relies on it.

## 2. Install Workcard

```bash
uv tool install git+https://github.com/SteffenVetrhus/workcard
```

Without uv:

```bash
pipx install git+https://github.com/SteffenVetrhus/workcard
```

Either way two commands end up on your PATH: `workcard` and `work`. They are the same program; `work` is the short
form, and every example in these pages uses it. The tool was called Foreman, and the repository still has that name,
so the address above is right. If uv warns that its tool folder is not on your PATH, run
`uv tool update-shell` and open a new terminal.

Two optional extras add dependencies you may need later. Name them in the install source:

```bash
uv tool install "workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"
```

| Extra | Adds | Needed for |
|---|---|---|
| `managed` | the Anthropic SDK | [Managed Agents cloud sessions](../how-to/run-on-cloud-sessions.md) |
| `art` | Pillow | [`work measure`](../how-to/measure-art.md) |

> **Windows.** Run the install from your own terminal, never from a session inside a packaged (MSIX) app such as
> Claude Desktop. A packaged app writes `%APPDATA%` to its private storage: `fm.exe` lands in the real
> `~/.local/bin`, but it points at a tool folder that nothing outside the app can see. `work doctor` fails such a
> launcher and warns about private copies.

## 3. Check it

```bash
work --version
```

```text
workcard 0.1.337 (0ef15f2)
```

The last number is the count of commits on `main` at the commit you installed, so it rises with every merge.
The part in brackets is that commit. An install that cannot count commits (an archive without history) prints
`0.1.0+unknown` and works the same.

## Next

[Try the demo](2-try-the-demo.md): the whole flow in a local sandbox, in about a quarter of a minute.

## See also

- [Add a machine](../how-to/add-a-machine.md): install on a second computer
- [Update Workcard](../how-to/update-workcard.md)
- [Troubleshoot](../how-to/troubleshoot.md)

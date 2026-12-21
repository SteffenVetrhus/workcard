# Workcard

[![CI](https://github.com/SteffenVetrhus/workcard/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SteffenVetrhus/workcard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11, 3.12 and 3.13](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue.svg)](pyproject.toml)
[![Windows, Linux and macOS](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey.svg)](docs/tutorial/1-install.md)

![work status on a terminal](docs/images/console.png)

Workcard is a command-line tool, `workcard` or `work` for short, that splits work into small, verifiable cards and runs them in parallel on
Claude Code, Codex and job runners (Blender, Unity) across your machines. Git and GitHub are the only shared
infrastructure. There is no server to run.

## Why

Long, open-ended agent sessions spend tokens on work nobody asked for, and it is hard to tell when they are
done. In Workcard every card is quantified before it runs:

- a **goal**: one sentence a reviewer can verify
- a **check**: a command that proves the goal is met
- a **scope**: the files it may change
- a **budget**: minutes, tool calls, tokens and files

Large work is split into cards first. You approve the plan. Workers on your machines run the cards, commit the
result themselves and re-run every check. A card whose checks pass on one exact commit is *verified* and gets a
draft pull request. You accept that commit, and merging stays with you.

## Is it for you

Workcard fits when:

- you already use Claude Code or Codex and want several agents working at once without collisions
- your work can be checked by a command: a test, a build, a validator, a measured number
- you have one machine or several (Windows, Linux or macOS) and do not want to host a service
- you want a person to approve what runs and to accept what lands

It is a poor fit when the work cannot be checked by a command, or when you cannot use GitHub Issues and the
GitHub CLI: both are required.

## Before you start

Workcard is early software, used so far by a handful of people. Know these three things first:

- **A card is code.** A card's checks and jobs are shell commands, and a worker runs them as you, on your machine,
  with no sandbox. Only approve cards whose commands you have read; `work approve` prints them.
- **Your code goes to the agent's vendor.** Every agent run sends the brief and the files the agent reads to
  Claude or Codex, under your own account and plan.
- **Keep the control repo private** and give write access only to people you would let run commands on your
  machines.

The [security model](docs/explanation/security.md) says what Workcard protects and what it does not.

## Quickstart

You need git, Python 3.11 or newer, the [GitHub CLI](https://cli.github.com/) and
[uv](https://docs.astral.sh/uv/). To run real cards you also need [Claude Code](https://claude.com/claude-code)
or Codex installed and logged in; the demo below needs neither.

```bash
gh auth login
```

```bash
gh auth setup-git
```

```bash
uv tool install git+https://github.com/SteffenVetrhus/workcard
```

See the whole flow in a local sandbox, with no GitHub and no tokens, in about 15 seconds:

```bash
work demo
```

Then set it up for one of your own repositories. The control repo is a private repository for Workcard's state;
it is created if it does not exist.

```bash
work setup --control <you>/workcard-control --repo <owner>/<repo>
```

The [tutorial](docs/tutorial/1-install.md) takes you from here to a first accepted card, including the Windows
install caveat and the check that you are the team's reviewer before you accept work.

## Documentation

Start at the [documentation index](docs/README.md). It is organised by what you want to do.

| If you want to | Read |
|---|---|
| Get a first card running | [Tutorial](docs/tutorial/1-install.md): install, the demo, your first card |
| Do one specific job | [How-to guides](docs/README.md#how-to-guides): add a machine, write a card, enable the merge queue, pay with API credits, run on cloud sessions, and more |
| Look something up | [Commands](docs/reference/cli.md), [settings](docs/reference/configuration.md), [card fields](docs/reference/card.md), [glossary](docs/reference/glossary.md) |
| Understand how it works | [How Workcard works](docs/explanation/how-workcard-works.md), [what verified means](docs/explanation/verification.md), [security model](docs/explanation/security.md) |
| Find out why something stalled | [Troubleshoot](docs/how-to/troubleshoot.md) |

## Project

- [Changelog](CHANGELOG.md), and the dated [release notes](docs/releases/README.md) up to 2026-11-28
- [Contributing](CONTRIBUTING.md): development setup, tests, writing adapters and runners
- [Security policy](SECURITY.md)
- Licence: [MIT](LICENSE)

Workcard is at version 0.2. Commands and settings can still change between releases; the changelog says when
they do.

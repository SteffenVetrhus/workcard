# Security policy

## Reporting a vulnerability

Report a suspected vulnerability privately through GitHub: on the repository page open **Security**, then
**Report a vulnerability**. Do not open a public issue for it.

Include what you did, what happened and what you expected, the output of `work --version`, and your operating
system. If a card or a setting is needed to reproduce the problem, include it with secrets removed.

## What counts

Workcard runs shell commands taken from cards, starts agent CLIs and pushes to your repositories, so these are
in scope:

- a worker running a card whose text was not approved
- a secret (an API key, a GitHub token) reaching a process, a log, a comment or the control repo that should
  not have it
- a way to accept, approve or merge as someone else
- the dashboard acting on a request that did not come from the page it served

The [security model](docs/explanation/security.md) describes what Workcard protects and what it does not. One
limit is by design and is not a vulnerability: anyone with write access to the control repo can approve cards
and change settings.

## Supported versions

Only the latest commit on `main` is supported. Update with `work update` before reporting.

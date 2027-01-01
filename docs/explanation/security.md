# Security model

After this page you know what decides whether a worker runs something, what an agent can and cannot
do on your machine, where each secret goes, and what leaves your machines. You can then judge whether
Workcard fits the rules you work under.

## A card is code

A card's checks and jobs are shell commands, and a worker runs them as the user it runs as. Whoever
can make a worker run a card can run commands on that machine. Workcard does not sandbox checks and
jobs. Its protection is one rule: **a worker runs only the exact card text that was approved.**

## Approval pins the text

Approving a card stores the issue's title and body and their hash (SHA-256) in the control repo, in
`approved/<owner>__<repo>/<n>.json`, with who approved it and when.

- Before every start, the worker compares the issue's current text with that hash. If anyone edited
  the title or the body since, the worker does not start the card. `work why <n>` then says
  `not approved at its current text (edited since?)`, and `work status --board` lists the card as
  `ready but not approved (edited since approval?): needs work approve`.
- `work retry` and `work approve` print `NOT APPROVED` when a card still is not.
- Each run records which approved text it started on. Its result says `Built against v<N> of the
  card`, and a card that was edited while its run was building is flagged on the result, so nobody
  reviews work against a text the run never saw.
- A label proves nothing. A card labelled `fm:ready` with no matching approval does not run.
- After a card's run started, nothing reads the card from the issue again. The merge queue's generate
  steps and checks, a correction that copies the card's checks and scope, and the brief and allowed
  commands of a review, a lead's review or a director turn all come from the approved text in the
  control repo. An edit to the issue that nobody approved is not run, not copied and not shown to an
  agent as the card. An approval recorded before the text was kept holds while the issue still has
  that text; once the issue was edited, such a card is left alone until someone approves it.
- `work approve` prints, for every card it releases, the commands the card lets a worker run and the
  paths an agent may change. A card edited since its approval is approved again only after its change
  was printed and a person said yes (at the prompt, or with `--yes`), also when a parent is approved.
- The card is the first YAML block after the marker that a reader of the issue on GitHub sees. A
  block inside an HTML comment is not the card.
- A card that Workcard files or rewrites itself is approved only when the issue still holds exactly
  what Workcard wrote. If someone edited it in between, it stays unapproved.

**The trust anchor is write access to the control repo.** The ability to open, edit or label issues in
the code repo gives nobody the power to run anything. Keep the control repo private and give write
access only to the people and machines of the team.

### What records an approval

A person's command:

| Command | What it approves |
|---|---|
| `work approve <n>` | The proposed size S and M cards under that issue, and, after you confirmed each change, cards edited since their approval. The `foreman_approve` MCP tool does the same after you say yes in the app. |
| `work do` | The card an agent drafted, after the command showed it and you answered `y`, when it is size S or M. Without a terminal it approves nothing. With people configured, only when you may release that team's cards. |
| `work task new` | The card it files, when the card is size S or M and you did not pass `--state proposed`. With people configured, only when you may release that team's cards. |
| `work mandate approve` | Every runnable card of a milestone at its current text, and later the corrections filed under that mandate. The dashboard's milestone approval does the same. |
| `work correct` | The correction it files. When the commit already has a correction that has not started, your finding is added to that correction, and your command approves the new text where no mandate and no automatic rule does. |
| A change request on a card's pull request, by a listed reviewer at the verified commit | The correction it files, as `work correct --now` does. It copies the checks and the scope of the card, so the review's text reaches the builder but adds no command and no file. |
| `work recipe new` with `--approve` among its parameters | The cards the recipe files. |
| `work cancel <n> --drop-deps` | The cards it edits to remove the cancelled dependency, when they were approved before the edit. |

Workcard itself, in cases you switched on or that follow from an earlier approval:

| Who | What it approves |
|---|---|
| The merge queue | The merge fix it files for an accepted card that does not merge, and the narrowed fix card for a red base branch under `[merge] on_red`. |
| A correction of an approved card | A correction that no mandate covers is approved automatically when the card it corrects is approved and the correction stays in its milestone. `[defaults] auto_approve_corrections = false` in `team.toml` makes it wait for a person. |
| A finding added to a correction | When a review finding arrives after the commit's correction was filed and that correction has not started, Workcard adds the finding to the card. The new text is approved by the mandate or by the rule in the row above, and only if the text before it was approved. Where neither applies, the correction waits for `work approve`: an approval a person gave is never renewed for text that person did not see. |
| A schedule | The card or recipe a `[[schedules]]` entry files. |
| A lead or the automatic director | A card they amend, within the limits set for them: a replaced check is one command, fetches nothing from outside the repository and proves something. The automatic director can also release a proposed card that was filed for the card it is deciding, when one of the team's people (the director, a coordinator, a team owner, a reviewer) or the worker's own GitHub account opened it. |

Each record names its approver, for example `mandate:<milestone> by <login>`, `merge-queue:<card>` or
`schedule:<name>`.

A card filed through the MCP tools in an app session is always filed as proposed. Nothing runs it
until a person approves it.

## What an agent may run

The agent works in a worktree of its own, on a branch of its own. Agents are told not to commit, push
or open pull requests: the worker commits what the agent leaves, runs every check itself and pushes
([Verification](verification.md)). What the agent process may do beyond editing files depends on the
vendor.

### Claude

Each Claude run gets least privilege without configuration. It starts with
`--permission-mode acceptEdits`, so it may edit files in its worktree, and it may run only these
commands:

| Allowed | Why |
|---|---|
| `work budget`, `work checkpoint`, `work note`, `work done`, `work verdict`, `work triage`, `work director`, `work measure` (also as `python -m workcard ...`) | To report, to record a review's or a lead's result, and to measure an image. No other `work` command. |
| The card's own check commands and generate commands | So it can test its own work. |
| `git merge`, `git status`, `git diff`, `git log` | Only for a card with `integrates` or `fixes`: it must be able to finish a merge. |
| The team's `[adapters.claude] allow` list | Whatever you add. |
| The MCP tools `foreman_done`, `foreman_note`, `foreman_checkpoint`, `foreman_budget`, `foreman_verdict` | The same reports through the app protocol. |

Everything else is refused, because nobody is there to ask. Details that matter:

- Inside a run, `work` refuses every command that acts as a person, such as `work approve`,
  `work task new`, `work accept` and `work team set`, whichever vendor started it. So do the MCP tools
  other than the five above. `work` knows it is inside a run by the variables the worker sets for the
  agent's process and by the run folder above the working folder. This is not a sandbox: a process
  that can change its environment and its folder, such as a check, is not stopped by it.

- A Python command is allowed under every spelling of the interpreter (`python`, `python3`, `py -3`,
  with or without `-I`). A card's own Python check also allows its script or module with other
  arguments: `python -I -m unittest discover -s tools/tests` allows `python -I -m unittest:*`. An
  installer (`-m pip`, anything with `install`) and a chained command never get such a wider rule.
- A command that contains parentheses gets no rule. The worker still runs it as a check; the agent
  cannot run it itself.
- The rules are passed in a settings file (`--settings`), not on the command line, so a long list of
  checks stays under the Windows command-line limit of about 32,000 characters. The file is kept under
  `agent-settings` in the Workcard home, outside the worktree, and the run is denied edits to it, so an
  agent cannot widen its own rules.
- On Windows every rule is written for both the Bash tool and the PowerShell tool.
- A review, a triage or an automatic director session only judges. For it, `acceptEdits` is replaced
  by `default`: every edit needs a rule too, and the only file it may write is its own result file in
  its run folder. A review that changes the worktree is void.
- What tells such a session how to judge (the `[reviews] bar_file`, a review role's procedure, the
  team's skills) is read as committed on the base the work was built on, not from the commit under
  review. A card cannot rewrite the bar it is judged by.
- That run folder is inside the worktree, where a builder wrote before. The worker makes it new before
  each such session: a file, a folder or a link an earlier agent left in its place is removed, never
  followed, and when it cannot be removed the session does not start.

To let agents run read-only and test commands for debugging, add command prefixes to `team.toml`:

```toml
[adapters.claude]
allow = ["dotnet test:*", "dotnet build:*", "git status:*", "git diff:*", "git log:*"]
```

Do not add `git push`, `git commit` or `gh`: the worker does those.

### Codex

Codex runs in its own sandbox, by default `--sandbox workspace-write`: it may write inside the
worktree. Workcard adds no command list.

> **Windows.** That sandbox denies every read and program start under `%APPDATA%`. The `work` installed
> by `uv` and NuGet's user settings live there, so `work` and `dotnet restore` fail inside a Codex run.
> On such a machine the remedy is `args = ["--sandbox", "danger-full-access"]` under
> `[adapters.codex]`, which removes the sandbox. `work doctor` reports the situation. See
> [Add an agent CLI](../how-to/add-an-agent-cli.md).

### Other vendors

A `generic` adapter starts the command you configure with the arguments you configure. Workcard adds no
restriction of its own. A cloud session runs in the vendor's sandbox, not on your machine; the worker
takes the commit it pushes and verifies it locally like any other.

## Which secrets go where

No secret is written into a card, the control repo or a settings file. Settings name the environment
variable that holds a secret (`env_from`, `api_key_env`, `token_env`, `github_token_env`,
`[notify] discord_webhook_env`), never its value. GitHub access goes through the `gh` login.

| Process | What Workcard removes from its environment | What it gets |
|---|---|---|
| A local agent | `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `CODEX_API_KEY` (both kept for an agent of kind `codex`), every variable that any adapter names with `env_from`, `api_key_env`, `token_env` or `github_token_env`, and the Discord webhook variable. | Only what its own adapter injects with `env_from`, for example an API key for a vendor billed to API credits. |
| A check or a job | All of the above. `OPENAI_API_KEY` and `CODEX_API_KEY` are kept for none of them. | Nothing. These commands run code the agent may have written. |

The `gh` token variables are never passed to an agent: the worker pushes and opens pull requests
itself. The variables named by `api_key_env`, `token_env` and `github_token_env` (used by cloud and
Managed Agents vendors) are read by the worker, in its own process. No local agent gets them, on any
machine, whichever vendor it runs. To hand a secret to an agent's CLI, name it in that adapter's
`env_from`.

Removing variables is not a sandbox. A check or a job still runs as the worker's user and can reach
what that user can reach, including the `gh` login. That is the reason the card text must be approved.

**Managed Agents are different.** A vendor of kind `managed` runs on Anthropic's platform. To mount
the repository there, the worker sends the GitHub token named in `github_token_env` (default
`WORKCARD_MANAGED_GITHUB_TOKEN`) to that platform as the repository's authorisation token. Use a
fine-grained token limited to that one repository's contents. See
[Run on cloud sessions](../how-to/run-on-cloud-sessions.md).

**Redaction.** Before text leaves the worker, the values of all those variables are replaced by `***`:
in issue comments, pull request text, check output, the dashboard's data and Discord notices. In an
agent's log, the secrets its own adapter injected are replaced. For a secret that is a URL, such as a
webhook, each long path segment is replaced too. Redaction matches values of 8 characters or more that
are set in the worker's own environment. A secret that reaches output some other way is not caught.

## Who may do what

With no people configured, anyone who can run `work` against the control repo may approve, retry, cancel
and change settings; only acceptance is tied to the `reviewers` list. Once `[studio] coordinators` or a
team's `owners` are set, Workcard checks who is at the keyboard:

| Action | Director | Coordinator | Team owner of the card's team |
|---|---|---|---|
| Accept a verified card | yes | no | yes |
| Record a review verdict (`work review`) | yes | no | yes, and anyone in `reviewers` |
| Approve, retry, send a review again, cancel, pin, file a correction (`work correct`) | yes | yes | yes |
| Pause or resume every worker, clear a suspect machine, give feedback on a milestone's build | yes | yes | no |
| Change settings, add or remove a standing rule (`work rule`) | yes | no | no |

`work accept` takes your identity from the logged-in GitHub account only. The other commands also accept
the name in `WORKCARD_USER`. A machine that uses the offline file queue has no GitHub account to ask, so
there the name is the one you give; such a name does not accept a card whose pull request is on GitHub.

**The stated limit:** these rules guard against mistakes, not against a hostile teammate. Anyone with
write access to the control repo can still edit `team.toml` or a card's record by hand. The paths that
agents take (a lead's acceptance, the merge queue, the automatic director, the workers) do not pass
through these checks; they have limits of their own. Details:
[Set up a team of people](../how-to/set-up-a-team-of-people.md).

### Protect the acceptance tags

Accepting a commit pushes the tag `fm/accepted/<owner>/<repo>/<n>` to the code repo, and nothing is
accepted when the tag cannot be created. The tag is the record, inside the code repo, of which commit
was signed off. Anyone who may push tags there could delete or move one.

Guard the tags with a tag ruleset in the code repo: on GitHub, **Settings**, **Rules**, **Rulesets**,
**New tag ruleset**. Target `fm/accepted/**/*` and restrict deletions. The tags have several path
segments, and in GitHub's pattern syntax a single `*` does not cross a `/`. If you also restrict
updates, put the people who accept and the accounts your workers push as on the bypass list: Workcard
moves a card's tag when a merge fix that had to be built again is accepted.

## What the dashboard exposes

`work dashboard` serves a page on `127.0.0.1` only (port 8765 by default). Other machines cannot reach
it. Any process on the same machine can read the board. Only the browser that opened the link
`work dashboard` printed can act.

- Every request, to read or to act, must name the page's own address in its `Host` header:
  `127.0.0.1:<port>` or `localhost:<port>`. Another website open in the same browser cannot read the
  board by pointing its own host name at this machine (DNS rebinding); it gets `403`. The JSON routes
  also refuse a request whose `Origin` header names another site.
- `work dashboard --allow-host <host[:port]>` (repeatable) adds names under which the board may be
  **read**, for a phone behind `tailscale serve` or an SSH forward on another port. The `Host`
  header must equal one of them exactly (any case; no wildcards, and no port means no port). The
  page served there has no buttons, and `POST /api/action` still accepts only the two local names.
  There is no token on a read: anyone who can reach an allowed address can read the board, so allow
  only an address you control.
- The data it serves holds no settings and no environment, and is redacted before it is sent.
- Its buttons (accept, cancel, retry, approve a milestone, plan a milestone) post to one address. A
  request is accepted only with the token that this page was given when the server started, from this
  page's own origin and host name. Another website open in the same browser cannot act.
- The page that carries that token is served only to a browser holding the cookie that the printed
  link (`http://127.0.0.1:<port>/?key=...`, a new key at every start) set. Any other request for the
  page gets the one without buttons and without the token, so another process or another account on
  the machine cannot act as you. What it cannot stop is a process running as you that reads your
  browser's cookies or your terminal.
- The buttons go through the same people rules as the commands.
- `work dashboard --read-only` serves the page without buttons and refuses every action.

## What leaves your machines

Workcard has no server of its own. Its network traffic is git and `gh` to GitHub, the agent CLIs to
their vendors, and what you configure below.

| To | What | When |
|---|---|---|
| GitHub, code repos | Cards, labels, comments with results and the last lines of failing output, branches under `fm/`, pull requests, acceptance tags. | Always |
| GitHub, control repo | The state of every card, worker records (host names, load, versions), and each run's evidence, ledger, checkpoint, notes and result. | Always |
| The agent's vendor | The brief and everything the agent reads in its worktree: your source code. | Every agent run |
| A cloud vendor | The repository itself, through a handoff branch that the session checks out. | Cloud and Managed Agents vendors |
| Discord | Notices: card numbers and titles, reasons, machine names. Redacted. | Only with `[notify] discord_webhook_env` |
| A network share or GitHub releases | Artifacts of jobs. | Only with `[artifacts] store = "lan"` or `"gh-release"` |

## What updates Workcard

`work update` and the automatic update install from `[update] source`, a git address and a branch or
tag. Whoever may push to that branch or tag decides what code every worker runs, with everything the
worker's account can reach; with `[update] auto` set, no person is asked. Treat it like the control
repo: protect the branch, or name a tag only a few people may move. Workcard looks up the commit the
source points at and installs exactly that commit. It does not check a signature.

## Rules the worker follows

These keep one failure from becoming a wrong result:

- One worker per Workcard home. A second one refuses to start.
- Claims are renewed on a thread of their own, so a long check cannot starve the renewal.
- A run that loses its claim (sleep, network, a drifting clock) is stopped and changes nothing on
  GitHub.
- Every `gh` call is checked. A failure that looks transient is tried again, and a rate limit is waited
  out.
- An issue labelled `fm:claimed` that no claim covers is requeued automatically.
- A timeout or a stop kills the whole process tree of a command, on Windows too.
- The control repo decides. A label that disagrees with it is corrected, never believed.

## Before you use it at work

- Check your organisation's rules before you send its code to a vendor under a personal account or a
  personal subscription.
- Keep the control repo private, and keep code that belongs to an organisation in a GitHub organisation
  it approves.
- Never paste a key into a chat, a card or a settings file. Name the environment variable.
- If a project holds personal data or other regulated data, consult whoever is responsible for data
  protection before agents process it.

## See also

- [Verification](verification.md): what the worker checks before a card counts as verified.
- [How the control repo works](control-repo.md)
- [Set up a team of people](../how-to/set-up-a-team-of-people.md)
- [Pay with API credits](../how-to/pay-with-api-credits.md): `env_from` and API keys.
- [Environment variables](../reference/environment-variables.md)

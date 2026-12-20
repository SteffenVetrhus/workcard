# Get Discord notifications

After this page Workcard posts to a Discord channel when a card needs a person, when a machine goes
silent and when no card can move, and you know which events it sends and what data they carry.

## Before you start

- A webhook URL for the Discord channel. Treat it as a secret: anyone who has it can post there.
- You may edit `team.toml` in the control repo (`work team edit`).

## 1. Name the variable that holds the webhook

In `team.toml`:

```toml
[notify]
discord_webhook_env = "WORKCARD_DISCORD_WEBHOOK"
```

The setting is the name of an environment variable. The URL itself never goes into `team.toml`.
Without this setting notifications are off for the whole team. Running workers read the `[notify]`
table again on every pass.

## 2. Set the variable on the worker machines

Put the webhook URL in that variable on at least one machine that runs a worker. Every machine that
has it can post, and each notice is posted once whichever machine sees it first.

The variable is read each time a notice is sent:

- from the worker's own environment;
- on Windows also from the User variables, then the Machine variables, in the registry. A variable
  set after the worker started therefore works without a restart.

A notice that comes up on a machine without the variable is kept in the control repo, and the next
worker that has the variable posts it.

## 3. Send a test message

Run this on each machine that should be able to post:

```bash
work notify test
```

```text
sent: test message sent from LINUX-1 (variable WORKCARD_DISCORD_WEBHOOK, read from the process environment)
```

The channel shows a message that says it is a test from that machine. The command exits with 1 and
gives the reason when nothing was sent. The reason never contains the URL:

```text
not sent: the variable WORKCARD_DISCORD_WEBHOOK ([notify] discord_webhook_env) is not set in the worker's environment
```

```text
not sent: team.toml has no [notify] discord_webhook_env, so notices are off for the whole team
```

`work doctor` reports the same check on its `notices` line. A worker that cannot send writes "notices
cannot be sent from this machine: ..." to its log once, and `work status -v` shows the reason for that
machine.

## 4. Choose the events

With no `events` key every event is sent. To send fewer, list the ones you want:

```toml
[notify]
discord_webhook_env = "WORKCARD_DISCORD_WEBHOOK"
events = ["blocked", "review", "owner", "build", "stalled"]
```

The thirteen event names:

| About | Events |
|---|---|
| One card | `blocked`, `question`, `review`, `approval`, `backstop`, `owner` |
| Spending and limits | `cap`, `mandate` |
| A milestone, a build or a metric | `milestone`, `build`, `quality` |
| The whole board | `digest` (step 6), `stalled` (step 5) |

In that order they report: a blocked card, a card whose agent stopped on a question
([Answer a question from an agent](answer-a-question.md)), a verified card with a published pull request and its
tested commit, a plan that waits for approval, a run stopped by the backstop, a card handed to the
director, a vendor at 80% of a spending cap, a mandate near or at a limit, a milestone forecast at
risk or late, a build ready to try, and a failed quality gate. `owner` is also the event of two
notices about updates: a machine that did not come back from a Workcard update, and a machine that
stopped updating itself after repeated failures. And it is the event of the notice that `team.toml`
does not parse: running workers keep the settings they had until someone repairs the file with
`work team edit`.

The "Notify event names" table in [States, outcomes and event names](../reference/states.md) says
exactly when each one is sent.

An empty list (`events = []`) counts as no list: everything is sent. To turn notifications off, remove
`discord_webhook_env`.

A worker posts at most ten new notices of a scan at a time; the rest follow on later passes. A message
is cut at 1,900 characters.

## 5. Hear about a silent machine or a full stop

The `stalled` event covers four notices.

| Notice | Setting | Default | Sent when |
|---|---|---|---|
| A machine went silent | `[notify] worker_silent_minutes` | `30`; `0` or `false` for never | Another machine's worker has not reported for that long and is past the heartbeat interval it announced. Any live worker sends it, once per silence. A record older than three days is ignored. |
| A full stop | `[notify] stalled_after_minutes` | not set (off) | For that long no worker ran anything, at least one card was open (ready, blocked, verified or accepted), and no machine could claim a ready card. |
| Main is red and Workcard cannot fix it | `[notify] stalled_after_minutes` and `[merge] on_red = "fix_first"` | off | The full check on the base branch failed in a way Workcard cannot turn into a scoped fix card. |
| Idle alarm | `[studio] idle_alarm_minutes`, with `[studio] director_agent` | `30`; `0` for never | A machine has a free slot and nothing to start while cards have waited on the director's desk that long. |

The full-stop message gives the number of open cards, the three most common reasons with their card
numbers (the workers' own "why" lines) and the card that the most other cards wait behind. It is sent
once per stall, and again only after a card changed state and the board stopped again. It is never
sent for an empty board, while a person has paused the team or every machine, while a worker is
updating, or when no worker is up. With the setting on, `work status` shows the same as a line that
starts with `STALLED:`.

To hear only these over a weekend:

```toml
[notify]
discord_webhook_env = "WORKCARD_DISCORD_WEBHOOK"
stalled_after_minutes = 45
events = ["stalled"]
```

If you already have an `events` list, add `"stalled"` to it, or all four notices are filtered out.

## 6. Add a daily digest

```toml
[notify]
discord_webhook_env = "WORKCARD_DISCORD_WEBHOOK"
digest_at = "09:00"
```

The first worker whose local clock passes `digest_at` posts one message a day: how many cards are
running, ready, waiting for review and blocked, and how many are done in total. With a studio it adds
one line per team. Write the time as 24-hour `"HH:MM"` with a leading zero.

## 7. Decide who gets pinged

By default a message pings nobody. To ping the people a card waits for, map their GitHub logins to
Discord user ids:

```toml
[notify]
discord_webhook_env = "WORKCARD_DISCORD_WEBHOOK"
discord_users = { alice = "123456789012345678", bob = "234567890123456789" }
```

- Only `review` and `owner` notices about a card carry a mention.
- The mention names the people the card waits for: the team owners of its team, otherwise the
  director. Only those of them who are in the table are mentioned.
- Only ids in the table can ping. An `@` in a card title pings nobody.
- An id is 15 to 22 digits. In Discord, turn on Developer Mode, right-click the person and choose
  Copy User ID. `work team edit` refuses a value that looks like a URL.

## How failed posts are retried

A post that fails is logged with its reason (the HTTP status or the error type, never the URL) and
kept in the control repo. Any worker that has the variable tries it again on a later pass: after 1,
2, 4, 8 and 16 minutes, then every 30 minutes. After 20 failed posts, about seven and a half hours,
the notice is dropped and the log says so. A notice that waited for a missing variable uses none of
the 20 tries.

## What leaves your machines

Each message goes to Discord, an outside service. It can contain:

- card numbers and issue titles, and links to the issues and pull requests on GitHub;
- commit SHAs, milestone names, vendor names, machine names and metric names;
- short reasons: why a card is blocked or cannot start, the automatic director's note for the
  director, and for a build how to launch it, what to click through and its known gaps.

Messages carry no code, logs or diffs. The values of the API keys and tokens Workcard knows, and of the
webhook URL, are replaced with `***` before posting. For client projects, check that sending issue
titles to Discord is allowed.

## See also

- [States, outcomes and event names](../reference/states.md)
- [Troubleshoot](troubleshoot.md)
- [Set up a studio](set-up-a-studio.md)
- [Configuration reference](../reference/configuration.md)

# Pay with API credits

After this page, some or all of your cards run on an Anthropic API key instead of a Claude subscription,
and a [spending cap](../reference/glossary.md) stops Workcard from starting new work on the key once a
month's budget is used.

## Before you start

- Workcard runs on at least one machine that has the `claude` CLI
  (see [Install](../tutorial/1-install.md)).
- You have an Anthropic API key made for Workcard alone, with a spend limit set in the Anthropic
  Console. The Console limit is the hard stop. Workcard's cap is a soft one: it stops new runs and
  lets running ones finish.
- You may change the team settings (`team.toml` in the control repo).

## 1. Define the vendor

Open the team settings:

```bash
work team edit
```

Add an adapter that starts the same `claude` CLI with the key in its environment:

```toml
[adapters.claude-api]
kind = "claude"
command = "claude"
env_from = { ANTHROPIC_API_KEY = "WORKCARD_CLAUDE_API_KEY" }
args = ["--permission-mode", "acceptEdits", "--model", "sonnet"]
```

- `env_from` maps a variable the CLI reads to the **name** of a variable on the machine. The key itself
  never appears in a settings file.
- `claude -p` bills an API key whenever `ANTHROPIC_API_KEY` is in its environment. Workcard removes that
  variable from every agent it starts, and puts it back only for an adapter whose `env_from` names it.
- `args` replaces the default list (`["--permission-mode", "acceptEdits"]`), so repeat the permission
  mode when you add a model.

Because the adapter's kind is `claude`, a card with `requires.agent: claude` or `any` may run on it.

## 2. Order the vendors and set the cap

In the same file, above the first `[section]` header (these two are top-level keys):

```toml
prefer = ["claude-api", "claude", "codex"]
fallback_to_subscription = true
```

And the cap:

```toml
[monthly_usd]
claude-api = 190
```

Save and close the editor. Running workers read the change on their next pass.

| Setting (`team.toml`) | Default | What it does |
|---|---|---|
| `prefer` (top level) | `[]` | The order in which vendors are tried. Of the vendors that may run the card and have a free slot on the machine, the first one under its caps gets the card. Vendors not listed come last. `work setup` writes the detected vendors here. |
| `fallback_to_subscription` (top level) | `true` | `false`: when the first of those vendors is at its cap, the machine does not start the card on another vendor. |
| `[monthly_usd] <vendor>` | none | Dollars the vendor may report in one calendar month, summed over all machines. |
| `[daily_tokens] <vendor>` | none | Tokens the vendor may use in one day, summed over all machines. |

Both rules are applied per machine, to the vendors that machine has. A machine without `claude-api` in
its `vendors` starts cards on its other vendors, whatever `fallback_to_subscription` says.

`work plan` uses the first vendor in `prefer` unless you pass `--vendor`, and what it uses is not counted
against a cap.

### What a cap counts

- A cap is checked when a card is about to start. At the cap, Workcard starts nothing new on that
  vendor. Runs that are in progress finish.
- `monthly_usd` compares the dollars the vendor's runs **reported**, whatever the vendor's billing.
  That is money for `claude-api`. For a subscription vendor it is a list-price estimate of plan usage,
  so a `monthly_usd` cap on `claude` stops it on an estimate. `work doctor` warns about that case. Use
  `daily_tokens` for subscription vendors. See [How money is shown](../explanation/money.md).
- The sums include agent runs and the review, lead and triage sessions on that vendor. Days and months
  are counted in UTC.
- A vendor that cannot report the capped quantity is not used while the cap is set: Codex reports
  no dollars, a `kind = "cloud"` session reports nothing. A generic CLI with
  `output = "stream-json"` is held to a `monthly_usd` cap once one of its runs has reported dollars,
  and takes no cards under that cap before
  (see [Add an agent CLI](add-an-agent-cli.md#add-a-cli-with-a-generic-adapter)).

### Where a cap may be set

Set caps in `team.toml`. When `team.toml` exists, `daily_tokens` and `monthly_usd` in a machine's
`worker.toml` are ignored, with a warning. Only on a machine with no `team.toml` (an offline trial, for
example) do the `worker.toml` values apply.

One key can also be set without an editor. A top-level key is written by its name alone:

```bash
work team set monthly_usd.claude-api 190
work team set prefer '["claude-api", "claude", "codex"]'
work team set fallback_to_subscription false
```

## 3. Add the vendor on each machine

Do this on every machine that should spend credits.

1. Set a user environment variable `WORKCARD_CLAUDE_API_KEY` that holds the key. Do not set
   `ANTHROPIC_API_KEY` itself: other tools on the machine would bill the key too.
2. In `worker.toml` in the Workcard home, add the name to `vendors`:

   ```toml
   vendors = ["claude", "codex", "claude-api"]
   ```

3. Restart the worker so that its process has the new variable.
4. Check the machine:

   ```bash
   work doctor
   ```

   Until the variable is set, the vendor is reported like this and takes no cards:

   ```text
    [FAIL] vendor claude-api      env var WORKCARD_CLAUDE_API_KEY not set (value never shown)
                             fix: set it as a user environment variable on this machine, then restart the worker
   ```

   With `work doctor -v`, a correct setup shows how the vendor's dollars are counted:

   ```text
    [ok]   billing claude-api     billed (API key or Managed Agents)
   ```

> **A later `work setup` keeps these edits.** It leaves every `[adapters.*]` table, added vendor,
> capability and `[slots]` value in `worker.toml` as you typed it, and adds only what it detects and
> the file lacks. See [Run `work setup` again](add-a-machine.md#run-work-setup-again). Edit `worker.toml`
> by hand to change a setting; the worker reads it again on its next pass. To reinstall the app
> integration, run `work integrate`.

## 4. Give the vendor its own slots (optional)

By default `claude-api` takes an `agent` slot like every local vendor. On a machine with
`[slots] agent = 2`, an API card waits while two other agents hold those slots. To let it run beside
them, give the vendor its own [pool](../reference/glossary.md).

1. In `team.toml` (or in one machine's `worker.toml`), name the pool:

   ```toml
   [adapters.claude-api]
   slot = "api"
   ```

   Its runs now take `api` slots and never an `agent` slot. Other vendors never take an `api` slot.

2. In `worker.toml` on each machine that should run it, give the pool a size:

   ```toml
   [slots]
   api = 2
   ```

3. Check it:

   ```bash
   work doctor -v
   ```

   ```text
    [ok]   vendor claude-api slot 2 `api` slot(s), apart from the agent slots
   ```

A machine whose `[slots]` has no `api` entry, or `api = 0`, runs no `claude-api` card. `work doctor`
warns:

```text
 [warn] vendor claude-api slot claude-api runs in the `api` slot pool and this machine has no api slots, so it runs no claude-api card here
```

The card's reason in `work why` then ends with
``this machine has no api slots (set [slots] api = N in worker.toml to run them here).``
A `[slots]` entry in `team.toml` applies to every machine whose `worker.toml` does not set the same
key.

**The name rule.** A pool name starts with a lower-case letter and continues with lower-case letters,
digits, `-` or `_`, 32 characters at most. `job`, `cpu_heavy`, `gpu`, `unity` and `review` are other
kinds of slot and cannot be a pool. `work team edit` and `work team set` refuse a bad name:

```text
not saved:
  [adapters.claude-api] slot = 'gpu' is another kind of slot (job, cpu_heavy, gpu, unity, review are taken); name the vendor's own pool, e.g. slot = "api"
```

A bad name typed into `worker.toml` is not refused. `work doctor` names it, and until it is fixed the
vendor runs in the `agent` pool.

Two more facts about pools:

- Scope conflicts span every pool. An `api` run and an `agent` run never edit overlapping files at the
  same time.
- `work status -v`, `work why` and the dashboard show the pool beside the agent slots, in the form
  `0 / 2; api slots 1 / 2: #77 build (claude-api)`. Forecasts count its slots as capacity.

## How the key is handled

- **It is never stored in settings.** It is not in `team.toml`, `worker.toml`, the control repo, a card
  or a comment. Only the name of the variable is.
- **Only `claude-api` processes get it.** Workcard removes the variable from every other vendor's
  environment and from the environment of checks and jobs, which run code an agent may have written.
- **It is redacted.** The value is replaced with `***` in the agent's log and in what Workcard logs or
  posts.
- **The agent can still read it.** The `claude-api` agent's own processes have the key, because the
  CLI needs it. That is why the key should be a dedicated one with a Console spend limit.

## Check what was spent

```bash
work status -v
```

The summary line shows the billed total against the caps of the billed vendors, and the spend section
lists each vendor for the month as spent/cap:

```text
SPEND    today 0 tokens, billed this month $0.00 of $190
...
SPEND
  today  nothing yet
  SPEND MONTH  claude-api: $0.00/$190.00   = billed $0.00
```

At the cap the vendor's entry adds `(at its cap: Workcard starts nothing new on it)`. A card that waits
for the cap says so:

```bash
work why 42
```

The reason is `claude-api reached its monthly dollar cap.` (use `owner/repo#n` in place of the number
when several repos are configured). `work stats` prints the average cost of a card by size, and each run's
comment on its issue carries the run's own cost. With Discord notices on, a vendor at 80% of a cap posts
one notice (see [Get Discord notifications](get-discord-notifications.md)).

## See also

- [How money is shown](../explanation/money.md): billed dollars, plan usage and what each limit counts.
- [Run on cloud sessions](run-on-cloud-sessions.md): Managed Agents bill the same kind of key.
- [Add an agent CLI](add-an-agent-cli.md): adapters, `prefer` and routing in general.
- [Configuration reference](../reference/configuration.md): every setting and its default.

# How money is shown

After this page you can read every dollar figure Workcard prints: which ones are money you are billed,
which are estimates of subscription use, and which of them a spending cap or a mandate's limit counts.

## Two kinds of dollars

Vendors report cost in different ways.

- An agent that runs on an API key reports what the run cost. That is money: the provider bills it.
- Claude Code on a subscription reports the same figure, but nothing is billed. The figure is what the
  run would have cost at API list prices.
- Codex reports tokens and no dollars. A cloud session reports nothing.

A sum over all of these would mix money paid with estimates, so Workcard never adds them into one
number. It gives every vendor one of two billings and keeps the two apart everywhere:

| Billing | A vendor's dollars are | Written as |
|---|---|---|
| `api` | money billed to an account | `$4.20` |
| `subscription` | a list-price estimate of plan usage, not billed | `≈$4.20`, with the word `sub` or `plan` |

## How Workcard decides a vendor's billing

Workcard works the billing out from the vendor's adapter. The first rule that applies wins:

1. `[billing] <vendor>` in `team.toml`, when it holds one of the accepted values below.
2. An adapter of kind `managed` (Managed Agents) is `api`.
3. An adapter whose `env_from` passes `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CODEX_API_KEY` or
   `AZURE_OPENAI_API_KEY` to the agent is `api`.
4. Everything else is `subscription`.

So `claude` and `codex` with no adapter table are `subscription`, the `claude-api` vendor from
[Pay with API credits](../how-to/pay-with-api-credits.md) is `api`, and a cloud session is
`subscription`.

Rule 3 looks at the adapter's settings, not at the machine. Two cases follow from that:

- A `codex` vendor keeps an `OPENAI_API_KEY` that is set in the machine's environment, and is then
  billed by the provider. Workcard still reads it as `subscription`. Say so with
  `[billing] codex = "api"`.
- Rule 3 also reads an `env` table in the adapter. No adapter passes an `env` table to the agent, so
  writing a key name there changes the label and nothing else. Use `env_from`.

`work doctor -v` prints the billing of every vendor on the machine:

```text
 [ok]   billing claude         subscription: its dollars are list-price estimates, not billed
 [ok]   billing claude-api     billed (API key or Managed Agents)
```

A line ends with `; reports no cost (tokens only)` for a vendor whose runs carry no dollar figure
(Codex, a cloud session, a generic CLI whose output is only logged). For a generic CLI with
`output = "stream-json"` it ends with `; reports a cost when its events carry one: none seen yet`
until a spend record in the control repo shows dollars for that vendor, and `...: seen` after.
With a `[monthly_usd]` cap set and none seen yet, `work doctor` warns that the vendor is not used
and names the two ways on (see below).

### The `[billing]` setting

`[billing]` lives in `team.toml` and has one key per vendor. There is no default; without a key the
rules above apply.

```toml
[billing]
codex = "api"
```

| Value | Means |
|---|---|
| `"api"`, `"metered"`, `"credits"` | `api`: the vendor's dollars are billed |
| `"subscription"`, `"plan"` | `subscription`: the vendor's dollars are an estimate |

Upper or lower case does not matter. Any other value is ignored, and the rules above apply. Workers
read a change on their next pass.

Each run stores the billing its vendor had when it ran. Statistics and the dashboard use the stored
value, so a vendor moved from an API key to a subscription keeps its history as billed. A run record
with no vendor at all counts as billed.

## How each vendor's usage is displayed

The terminal and the dashboard use different words for the same split. The terminal says `sub`, the
dashboard says `plan`.

| Vendor | Billing | `work status -v` and `work status --full`, in SPEND MONTH | Dashboard |
|---|---|---|---|
| `claude` on a Claude subscription | subscription | `claude: ≈$4.20 sub` | `≈$4.20 plan` |
| A `claude` adapter with an API key in `env_from` | api | `claude-api: $12.34` | `$12.34` |
| Managed Agents (`kind = "managed"`) | api | `claude-managed: $3.00` | `$3.00` |
| `codex` on a ChatGPT plan | subscription | `codex: plan, 1.2M tokens` | `plan · tokens only` |
| `codex` with `[billing] codex = "api"` | api | `codex: billed, cost not reported (1.2M tokens)` | `billed · cost not reported` |
| A cloud session (`kind = "cloud"`) | subscription | `claude-cloud: plan` | `plan · tokens only` |

Codex and cloud sessions report no dollars, so Workcard shows their plan usage in tokens and does not
invent a price.

The other places follow the same split:

- **`work status`** (the default view) has one line with the totals. It names plan usage only when there
  is some: `billed this month $15.34 of $190, plan usage ~$4.20 (not billed)`. The amount after `of` is
  the sum of the `[monthly_usd]` caps of the `api` vendors. A fresh board reads:

  ```text
  SPEND    today 0 tokens, billed this month $0.00
  ```

- **`work status -v`** adds the SPEND MONTH line with one entry per vendor, in the forms of the table.
  A vendor with a `[monthly_usd]` cap shows it after a slash. This board has a cap on a subscription
  vendor and one on an `api` vendor:

  ```text
    SPEND MONTH  claude: ≈$0.00 sub/$50.00  claude-api: $0.00/$190.00  demo: plan   = billed $0.00
  ```

- **`work studio`** starts with `billed this month $… of $…` and, when there is some,
  `plan usage ≈$… (not billed)`.
- **`work stats`** prints the average cost of a card by size in separate `billed` and `plan` rows, and
  counts runs with no cost as `measured in tokens only`. `work stats --by feature` and
  `work stats --by milestone` print a `$` column and a `≈$` column.
- **A run's comment on its issue** ends with `usd $0.42` for a billed run and
  `usd ≈$0.42 (plan usage, not billed)` for a subscription run.
- **The dashboard** shows billed money as `$4.20` and plan usage as `≈$4.20 plan`, with a tooltip that
  says it is not billed.

On a terminal that cannot show `≈`, and in piped output of the default view, Workcard prints `~`.

## What counts against a spending cap

A [spending cap](../reference/glossary.md) is `[monthly_usd] <vendor>` or `[daily_tokens] <vendor>` in
`team.toml`. A worker compares it when a card is about to start on that vendor.

- **`monthly_usd` counts reported dollars, whatever the billing.** It compares the dollars the vendor's
  runs reported this calendar month with the cap. For an `api` vendor that is money. For a
  `subscription` vendor it is the list-price estimate, so a `monthly_usd` cap on `claude` stops new
  runs on an estimate, though nothing was billed. `work doctor` warns about exactly this:

  ```text
   [warn] billing claude         monthly_usd caps claude at $50, but claude runs on a subscription: the cap counts list-price estimates of plan usage, not money
                            fix: use daily_tokens to throttle plan usage, or set [billing] claude = "api" if it really runs on an API key
  ```

- **`daily_tokens` counts tokens**, for any billing. It is the way to throttle a subscription vendor.
- **Both sums cover all machines** and include the review, lead and triage sessions on that vendor
  beside the agent runs. Days and months are counted in UTC.
- **A vendor that cannot report the capped quantity is not used** while the cap is set. Codex
  reports no dollars, and neither does a generic CLI whose output is only logged, so with a
  `monthly_usd` cap they take no cards. A `kind = "cloud"` session reports nothing, so either cap
  keeps it unused.
- **A generic CLI with `output = "stream-json"` may report dollars, and nothing promises that it
  does.** A `monthly_usd` cap holds it once a spend record in the control repo shows dollars for that
  vendor, from any month and any machine. Before the first such run it takes no cards while the cap
  is set, so a cap is never left unenforced without anyone knowing. The reason that `work why` prints
  for a waiting card says so and names the two ways on: let one card run without the cap, or cap
  `daily_tokens` instead. `work doctor` gives the same warning before any card waits. See
  [Add an agent CLI](../how-to/add-an-agent-cli.md).
- **A cap stops new runs only.** Runs in progress finish, and the status line says
  `(at its cap: Workcard starts nothing new on it)`.

The total that `work status` and the dashboard print after "billed this month" is a different sum: it
adds only the dollars of `api` vendors, and only their caps.

## What counts against a mandate's `--max-usd`

A [mandate](../reference/glossary.md) approves a whole milestone with limits, one of them
`work mandate approve "<milestone>" --max-usd <n>`. Here the billing does decide:

- Counted: the reported cost of every run of the milestone's cards on a vendor whose billing is `api`.
- Not counted: runs on `subscription` vendors. Their dollars are shown as a meter and never stop the
  mandate. `work status --full` lists them beside the mandate's spend as
  `(+$… on subscription, not counted)`.
- Not counted: the review, lead and triage sessions for those cards. They are recorded apart from the
  card's runs.

This limit uses the billing that the settings give a vendor today, not the one stored with each run.
The dashboard's milestone row shows a different sum: its `$… billed of $…` figure adds the reported
dollars of every vendor, subscription vendors included. The worker enforces the limit on the `api`
sum described here.

When the counted spend reaches the limit, no new card of the milestone starts, and the status reads
`paused at your limit: no new card of it starts`. At 80% Workcard warns once and work continues. Raise
the limit with another `work mandate approve` and a higher `--max-usd`.

So the two limits differ on purpose:

| Limit | Counts for an `api` vendor | Counts for a `subscription` vendor |
|---|---|---|
| `[monthly_usd] <vendor>` | Billed dollars | List-price estimates |
| `[daily_tokens] <vendor>` | Tokens | Tokens |
| A mandate's `--max-usd` | Billed dollars of the milestone's runs | Nothing |

## See also

- [Pay with API credits](../how-to/pay-with-api-credits.md): add an API-key vendor and cap it.
- [Run on cloud sessions](../how-to/run-on-cloud-sessions.md): why a cloud session reports nothing and
  Managed Agents report dollars.
- [Approve a milestone](../how-to/approve-a-milestone.md): mandates and their limits.
- [Configuration reference](../reference/configuration.md): `[billing]`, `[monthly_usd]` and
  `[daily_tokens]`.

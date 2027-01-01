# Set up a studio

After this page, Workcard sorts cards into teams, each team's [lead](../reference/glossary.md) (an
agent) reviews the team's verified cards and accepts the routine ones, and only the rest reaches the
[director](../reference/glossary.md). An optional automatic director answers what a lead escalates.

## Before you start

- A machine runs a worker and has finished at least one card
  ([tutorial](../tutorial/3-first-card.md)).
- You can change `team.toml` in the control repo.
- The vendor you name as a team's lead is in `vendors` on at least one machine.

Commands below use the card number alone (`work why 42`). With several code repos configured, write
`owner/repo#n`.

## 1. Draft the teams

Write the teams in a file in the code repo, for example `.workcard/studio.toml`. The file is a draft:
it changes nothing until step 2 copies it into `team.toml` in the control repo. The right to accept
work comes only from the control repo, never from a file an agent can edit.

```toml
[studio]
name = "Acme Games"
director = "alice"                                # a GitHub login, or a list of logins
high_risk = ["server/src/Game.Contracts/**"]      # changes here are always signed off by a person

[teams.engine]
title = "Engine"
mission = "The simulation and the tools around it"
lanes = ["engine"]                                # cards labelled lane:engine
paths = ["server/src/Game.Sim/**"]                # the team's area of the code
skills = ["add-system"]                           # .claude/skills/add-system/SKILL.md (step 4)
lead = "claude"                                   # the vendor that acts as the team's lead
accept = "medium"                                 # none | low | medium | high

[teams.content]
title = "Content"
mission = "Quests, items and their balance"
lanes = ["content"]
paths = ["server/content/**"]
lead = "claude"
accept = "high"
require_reviews = ["independent"]                 # accept = "high" needs at least one

[teams.content.risk]                              # this team's risk thresholds (step 5)
high_lines = 3000
```

| `[teams.<id>]` key | Default | Meaning |
|---|---|---|
| `title` | the id | The team's name in output and briefs. |
| `mission` | empty | One line that goes into the lead's briefs. |
| `lanes` | `[]` | Cards with a `lane:<x>` label listed here belong to the team. |
| `paths` | `[]` | The team's area of the code. Places cards, defines "outside the team's area" for risk, and limits what a lead may add to a card's scope. |
| `high_risk` | `[]` | The team's own person-only paths, added to `[studio] high_risk`. |
| `skills` | `[]` | Skill names (step 4). |
| `lead` | none | The vendor that reviews, accepts, triages and plans for the team. Without one, no agent does any of that. |
| `accept` | `"none"` | The highest risk the lead may accept (step 5). |
| `require_reviews` | `[]` | Review roles that must also pass on the same commit before the lead's pass accepts the card. See [Reviews and corrections](../explanation/reviews-and-corrections.md). |
| `owners` | `[]` | People who accept the team's cards by hand. See [Set up a team of people](set-up-a-team-of-people.md). |

## 2. Adopt the draft

```bash
work studio apply .workcard/studio.toml
```

Workcard lists the teams as they will be, marks each `[new]`, `[changed]`, `[same]` or `[removed]`,
and asks `Apply to team.toml in the control repo? [y/N]`. `--yes` skips the question. In a demo
sandbox with two teams whose lead is the stand-in vendor `demo`:

```bash
work studio apply studio.toml --yes
```

```text
Teams after this change:
  Engine                 lead demo             accepts medium  skills -  [new]
  Content                lead demo             accepts high    skills -  [new]
applied and confirmed on the control repo; running workers pick it up on their next tick
```

What to know about `work studio apply <file>`:

- It replaces the whole `[studio]` table and every `[teams.*]` table in `team.toml` with the ones in
  the file. A team missing from the file is removed. Keep every `[studio]` key you use in the draft,
  including the ones later steps add, or change single keys with `work team set` instead.
- The file may hold only `[studio]` and `[teams.*]`. Anything else is refused.
- An existing `[studio.risk]` table in `team.toml` is not replaced, and a draft that also has one
  fails with the TOML error `Cannot declare ('studio', 'risk') twice`. Set `[studio.risk]` with
  `work team set` or `work team edit`.
- A misspelt `accept` level or risk setting is refused, here and in `work team edit` and
  `work team set`, and fails `work doctor`. The refusal reads
  `[teams.engine] accept = 'hgih' is not a level (use none, low, medium, high)`.

To change one key later:

```bash
work team set teams.engine.accept '"low"'
```

The value is TOML, so a string keeps its quotes.

## 3. Check how a card finds its team

Workcard takes the first of these that gives an answer:

1. `team: <id>` in the card's YAML. An id that is not a team means no team.
2. A `lane:<x>` label on the issue, when exactly one team lists `<x>` in `lanes`.
3. The card's `scope.paths`: the team whose `paths` every scope entry matches or overlaps. With
   several such teams, the one that matches the most entries. A scope of `**` is never placed this
   way.
4. If several teams share the card's lane and the scope did not decide, the first of them in
   `team.toml`.

A card that no rule places belongs to no team. A lead never reviews it, and `work studio` counts such
cards (`2 open task(s) belong to no team and come to you.`). `work task new` prints a warning for
every card it files without a `team:` field.

## 4. Give the teams skills

A skill is a file `.claude/skills/<name>/SKILL.md` in the code repo. Workcard copies the text of each
named skill into the brief of every run of the team's cards, for every vendor, local or cloud, and
into the lead's review and triage briefs.

- A card's own `skills:` list replaces its team's list.
- Each skill is cut at 24,000 characters.
- A skill that is named but missing from the repository is named in the brief, not skipped silently.

## 5. Decide how much each lead may accept

### How risk is scored

When a card verifies, the worker scores the exact diff of that commit as `low`, `medium` or `high`.
The tier is the highest one that has a reason, and the reasons are stored with it and shown on the
desk.

| Tier | Reason, as Workcard prints it | When |
|---|---|---|
| high | `touches high-risk paths: ...` | A changed file matches `[studio] high_risk` or the team's `high_risk`. |
| high | `changes binary files: ...` | A binary file changed, unless the card lists it in `allow_binary` and the team has `require_reviews`. |
| high | `it has no checks` or `its checks cannot fail on a wrong change` | The card has no check, or every check is one that cannot fail. |
| high | `changes files outside the team's area: ...` | A changed file is outside the team's `paths` (teams with `paths` only). The tier follows `outside_paths`. |
| high | `<n> changed lines (over 800)` | More changed lines than `high_lines`. |
| high | `deletes <n> files` | More deleted files than `max_deletes`. |
| medium | `<n> changed lines (over 200)` | More changed lines than `medium_lines`. |
| medium | `<n> files changed (over 10)` | More changed files than `medium_files`. |
| medium | `some checks cannot fail on a wrong change: ...` | A check that cannot fail stands next to real ones. |
| medium | `a check passed only against known failures (baseline)` | A check passed because it had no new failures. |
| medium | `passed after a rerun: flaky ...` | A check failed, then passed when run again. |
| medium | `integration or correction work` | The card has `integrates`, `fixes` or `corrects`. |
| medium | `changes binary files the card allows (independently reviewed): ...` | A binary the card lists in `allow_binary`, on a team with `require_reviews`. |
| low | `small change inside the team's area, with real checks` | Nothing above applies. |

Details that decide edge cases:

- A check "cannot fail" when the whole command is `git diff --check`, `true`, `:`, `exit 0`,
  `echo ...`, `git status ...`, `git restore ...` or `ls ...`.
- Changed lines are added plus deleted lines. A binary file counts as no lines.
- Files that match `[defaults] derived` (generated outputs) are left out of the line, file, delete,
  binary and outside-the-area counts. They still count for high-risk paths.
- Work a card integrated from other cards is not counted: each card is scored on its own change.
- A card of no team is scored too. It has no area, so nothing is "outside".

### Change the thresholds

Set them for every team in `[studio.risk]`, or for one team in `[teams.<id>.risk]`, which wins.

| Key | Default | Meaning |
|---|---|---|
| `high_lines` | 800 | Above this many changed lines the change is high risk. |
| `medium_lines` | 200 | Above this many changed lines it is medium. |
| `medium_files` | 10 | Above this many changed files it is medium. |
| `max_deletes` | 5 | Above this many deleted files it is high. |
| `outside_paths` | `"high"` | The tier of a change outside the team's `paths`: `"high"`, `"medium"` or `"low"`. With `"low"` it is not a reason at all. |

```bash
work team set studio.risk.high_lines 1200
```

An unknown key or a value that is not a whole number is refused when you save.

### Choose the `accept` level

| `accept` | The lead accepts |
|---|---|
| `"none"` (default) | Nothing. The lead does not review verified cards. |
| `"low"` | Low risk. |
| `"medium"` | Low and medium risk. |
| `"high"` | Low and medium risk, and high risk when every reason is about size or placement. Needs at least one role in `require_reviews`. |

Three high-risk reasons are never a lead's call. One of them is enough to keep the card for a
person, whatever else is true. The risk record marks such a change `director_only` and lists the
reasons under `director`.

| Reason for high risk | `accept` up to `"medium"` | `accept = "high"` |
|---|---|---|
| Touches a `high_risk` path | director | director |
| No checks, or only checks that cannot fail | director | director |
| Binary files, unless the card allows them and the team has `require_reviews` | director | director |
| Files outside the team's `paths` (with `outside_paths = "high"`) | director | lead |
| More than `high_lines` changed lines | director | lead |
| More than `max_deletes` deleted files | director | lead |

"Director" here means a person: the team's owners when it has any, otherwise the director.

To see what a lead would accept before you let it, set `trial = true` on the team: it reviews as usual and
accepts nothing. [Work alone with a reviewing agent](work-alone.md#2-read-the-trial) shows how to read
the result; it works the same for any team.

A team with `accept = "high"` and an empty `require_reviews` is refused when you save, with
`accept = "high" needs at least one entry in require_reviews (a second reader, e.g. ["independent"])`.
A `team.toml` that already holds one makes `work doctor` fail, and that lead accepts at most medium.

## 6. Know what the lead does with a verified card

The lead reviews a verified card only when its team has a `lead` and the card's risk is within the
team's `accept` level. Everything else goes to the desk (step 8).

```mermaid
flowchart TD
  V[Card verified, risk scored] --> Q{Lead may accept this risk?}
  Q -- no --> D[Desk: a person decides]
  Q -- yes --> R[Lead and required roles review the commit]
  R -- all pass --> A[Accepted as lead:team]
  R -- defect --> C[Correction]
  R -- no verdict after 3 attempts --> D
```

1. The roles in `require_reviews` are sent out. A role with `[reviews.<role>] blocks_lead = true`
   must pass before the lead starts. If that role finds a defect, the lead does not review the
   commit and the correction is filed on the next worker pass. A defect from any other role does
   not stop the lead or the remaining roles.
2. The lead reviews that exact commit in a read-only session. Its brief holds the card's goal, the
   risk and its reasons, the result of each check, the diff (cut at 150,000 characters), the team's
   skills, the standing rules that reach the card and the repository's review bar
   (`[reviews] bar_file`). The brief tells it to judge against the repository's own rules
   (`CLAUDE.md`, `AGENTS.md`, `.claude/rules`) and to apply a matching reviewer checklist from
   `.claude/agents`.
3. The lead may read files and run the checks. A review that changes the worktree or moves `HEAD` is
   void.
4. The lead ends with one command: `work verdict pass --note "<why it is right>"` or
   `work verdict defect --note "<every defect>"`. A pass may add `--followup-note "file:line: what"`,
   and a defect may list findings with `--defect "what|where|evidence"`. `work verdict` works only
   inside a run. A person records a verdict with `work review`
   ([Review and accept work](review-and-accept.md)).
5. On a pass, once every `require_reviews` role has also passed on the same commit, Workcard tags the
   commit and records the card as accepted by `lead:<team>`. The issue gets a comment that starts
   ``Workcard: accepted `<sha>` in the name of the **<team>** team``. Accepting does not merge: see
   [Review and accept work](review-and-accept.md).
6. On a defect the card is not accepted. Workcard files one correction when the review round closes.
   See [Reviews and corrections](../explanation/reviews-and-corrections.md).

A lead session may take `[studio] lead_minutes` (default 15) and is stopped at twice that. A lead
review that ends without a verdict is sent again, at most `[reviews] max_attempts` times (default 3)
per commit. After that the card is on the desk.

While the lead's vendor is over its usage limit, a vendor from `[studio] lead_fallback` (a list of
vendor names) stands in. Without one, another local subscription vendor of a different family stands
in, and failing that the review waits until the limit lifts.

## 7. Know what the lead does with a blocked card

When a card of a team with a lead blocks, the lead diagnoses the failure in a read-only session and
ends with one `work triage` command. This is called triage. It does not happen for `type: job` cards,
for a tooling block that still has automatic retries left, or for a card Workcard stopped after
repeated identical blocks.

| The lead ends with | What Workcard does | Limit |
|---|---|---|
| `work triage retry --note "<guidance>"` | Sends the card back to ready. The note is in the next run's brief. | `[studio] lead_retries` per card (default 1). Past it, the retry becomes an escalation. |
| `work triage amend --note "<why>"` with `--replace-check "<old>" "<new>"` or `--add-scope <path>` | Rewrites the card, records the new text as approved by `lead:<team>` and sends the card back to ready with the note as guidance. | `[studio] lead_amends` per card (default 1). It does not use up `lead_retries`. |
| `work triage split --note "<the smaller cards>"` | Leaves the card blocked and puts it on the desk with the note. | |
| `work triage escalate --note "<what to decide>"` | Leaves the card blocked and puts it on the desk with the note. The automatic director, if set, answers first. | |

A triage that changes the worktree, or ends without a decision, changes nothing: the issue gets
`Workcard: the <team> lead could not triage this block (...); it waits for you.`

### What an amendment may change

`amend` is for a card that is itself wrong: a check uses a tool the machine does not have, or the
fix needs a file that `scope.paths` leaves out. Workcard applies an amendment only when all of this
holds. Anything else is refused, changes nothing, and becomes an escalation with the reason in front
of the lead's note.

- The card's current text is approved and the card is still blocked on that run.
- **Checks.** A check is replaced by its exact `cmd`, in place. A lead cannot add or remove a check,
  and a `target` check cannot be replaced.
- **The new check** is not empty, differs from the old one, does not end in `; exit 0`, `|| true` or
  `|| exit 0`, is not a command that checks nothing (`true`, `:`, `echo`, `exit 0`, `git status`,
  `git diff --check`, `rem`, `Write-Host`, `Write-Output`), and is not one that
  `[cards] forbid_acceptance` refuses.
- **Scope.** At most 8 paths. Each is one literal, repository-relative file: no `*`, `?` or `[`, no
  absolute path, no `..`, no trailing `/`, no comma.
- Each added path lies inside the lead's own team's `paths`, is on no `high_risk` list and is not
  matched by the card's `scope.forbid`.

Workcard keeps the notes in the issue body and adds one line:
`Amended by the <team> lead on <date>: <what changed>`.

Turn triage off with `[studio] triage = false`.

## 8. Clear the desk

```bash
work studio
```

The desk is the list of cards that wait for a person. In the demo sandbox, after one card touched a
`high_risk` path and one card of no team verified:

```text
Acme, director alice, billed this month $0.00

YOUR DESK (2)
  [HIGH  ] #7 Document the fog contract  (Engine)
           high risk is above what the Engine lead may accept (medium)
           work accept 7 --sha b6a84eb5cd035134243051805965ab389b8d050a
  [LOW   ] #5 Marsh fog volumes
           no team owns it
           work accept 5 --sha 7b6dacd4bd775d6107d6d846145c5a004bcb12cf

TEAMS
           lead           running  ready  blocked  with you  accepted  billed  plan
  Engine   demo (medium)        0      0        0         1         1   $0.00
  Content  demo (high)          0      0        0         0         2   $0.00

2 open task(s) belong to no team and come to you.

Full reasons: work studio -v, or work why <n> for one card
```

Each entry is the card, the rule that put it there and the command that acts on it. Run the command,
or `work why <n>` first.

> **Check the desk regularly.** A lead accepts only within its level, and the automatic director
> never accepts, merges or cancels. A verified card above the lead's level stays on the desk until a
> person runs its `work accept` command.

What can be on the desk:

| Reason shown | The card |
|---|---|
| `no team owns it` | Verified, and no rule in step 3 places it. |
| `<tier> risk is above what the <team> lead may accept (<level>)` | Verified, above the team's `accept`. |
| `the <team> team has no accepting lead` | Verified, in a team with no `lead` or `accept = "none"`. |
| `only a person may sign this off, whatever the team's level: ...` | Verified, on an `accept = "high"` team, with a person-only reason. |
| `a review found a defect: ...` | Verified, with a defect on that commit and no correction that takes it over. |
| `the <role> review ended without a verdict 3 times and was not sent again: ...` | Verified. Record a verdict with `work review` or send the review again with `work review-again <n>`. |
| `an upstream it was built on moved (rebuild first)` | Verified and passed, but built on a commit that has since changed. |
| `blocked; the lead asks you to split it` or `... to decide` | Blocked, after the lead's `split` or `escalate`. The command shown is `work retry <n>`. |
| `correction for <card> needs approval: ...` | A proposed correction that nothing approves. The command shown is `work approve <n>`. |

Accepted cards that the merge queue could not merge are listed too. Other blocked cards are not on
the desk: find them with `work status --board`.

**Order.** Merge failures that need a person and blocked cards come last. Before them, the card with
the most open cards waiting behind it comes first, then the one that has waited longest, then the
higher risk.

**Below the desk.** `WAITING ON CORRECTIONS` lists verified cards that a correction will land with
or replace. `TEAMS` has one row per team.

| | `work studio` | `work studio -v` | Studio tab of `work dashboard` |
|---|---|---|---|
| Desk reasons | first line | in full, with every risk reason | in full |
| Per team: lead and level, running, ready, blocked, with you, accepted | yes | yes | yes |
| Per team: with its lead, accepted by the lead, owners | no | yes | yes |
| Per team: billed dollars and plan usage this month | yes | yes | yes |
| Per team: share of reported cost, cost per accepted card | no | no | yes |

Teams share the vendors' spending caps (`monthly_usd`). There is no cap per team. A lead's reviews
and triages are recorded as spend of its team.

With Discord on, a card its lead will decide sends no `review` notice. The daily digest adds one
line per team: running, blocked, with the lead, with you, accepted by the lead. See
[Get Discord notifications](get-discord-notifications.md).

## 9. Let the leads plan a milestone

Run this in a checkout of the code repo, on a machine that runs the leads' vendors:

```bash
work studio plan "Vertical slice" --goal "A complete three-boss run on Normal" --criteria "All three bosses can be defeated" --teams engine,content
```

1. Workcard files a milestone root, `Milestone: Vertical slice`, in state `planned`.
2. For each team that has a lead, in the order of `--teams` (default: every team, in `team.toml`
   order), it files a proposed part, `Vertical slice: <team>`, scoped to the team's `paths`.
3. The team's lead splits its part with the normal planner until every card is size S or M. Its
   brief holds the goal, the criteria, the team's mission, area and skills, and the cards earlier
   teams planned, so a content card can name an engine card in `depends_on`. List the team others
   depend on first.
4. The planned cards are `proposed`. Nothing runs.

Special cases:

- A lead with nothing to do answers `[]`. Its part is cancelled with a comment.
- A lead whose plan is unusable leaves its part proposed, with a comment that says why. Plan that
  part with `work plan <n>`. The other teams still plan.
- A team without a lead is skipped and gets no part.
- Cards that reach outside their team's `paths` are named in a comment on the part: their results
  will come to the desk.

`--criteria` is repeatable. `--repo owner/name` chooses the repository (default: the first
configured). `--from-dir <folder>` reads one `<team>.json` breakdown per team from a folder and asks
no lead.

Review the plan with `work tree <root>`, then release it:

```bash
work mandate approve "Vertical slice"
```

See [Approve a milestone](approve-a-milestone.md).

## Leads in the cloud

A lead can be a vendor whose adapter has `kind = "managed"` (Managed Agents), for example
`lead = "claude-managed"`. Each of its reviews, triages and plans runs as one read-only session on
the code repo. So does a turn of an automatic director on such a vendor.

- The session sees the commit under review when its branch was pushed, otherwise the base branch.
  The diff is in the brief either way.
- Its final message ends with the same `work verdict`, `work triage` or `work director` line, which
  Workcard reads.
- If the reviewed branch moved during the session, the result is void and the issue says so.
- The cost is recorded against the team like any other lead session.

An adapter of `kind = "cloud"` cannot act as a lead. See
[Run on cloud sessions](run-on-cloud-sessions.md).

## The automatic director

The director is a person, so what a lead may not decide waits until that person looks. With an
automatic director, Workcard starts a director session by itself as soon as such a card appears. It
fixes cards and routing. It never changes code, and it has no command that accepts, merges or
cancels.

### Turn it on

```bash
work team set studio.director_agent '"claude"'
```

`[studio] director_agent` in `team.toml` names an adapter. The machine on which the card landed must
run it (it is in that machine's `vendors`). Unset, which is the default, nothing in this section
applies.

### What starts a turn

| Trigger | Card is | When |
|---|---|---|
| Escalation | blocked | The lead's triage ended in `escalate`. This includes a refused amendment and a retry or amendment past its limit. |
| No triage | blocked | The lead's triage was void or gave no decision. Or no vendor could run the lead. Or the run crashed after its tooling retries were used up, and either left no clean worktree or belongs to a team without a lead. |
| Review gave up | verified | A review role ran out of `[reviews] max_attempts`, and either the team's lead may accept the card's risk or a review found a defect on that commit. |
| Idle alarm | blocked or verified | See [The idle alarm](#the-idle-alarm). |

It never runs for a verified card that only waits for a person's accept because of its risk, for a
lead's `split`, for a proposed card, or for anything in the merge queue.

### What the session sees

The session is read-only, like a lead's triage. A turn that changes the worktree or moves `HEAD` is
void. Its brief holds:

- the card: goal, checks, scope, team and `requires`;
- why it is on the desk: the lead's note and any amendment Workcard refused, or how the review's
  attempts ended;
- review defects on the verified commit, the failing check output, earlier failures, triages and
  director turns, and the diff;
- cards filed after this one that are tied to it (see `approve` below);
- every team's `paths`, the `high_risk` lists and the names of the machines that run workers;
- `.workcard/director.md` from the code repo, when it exists.

### The seven decisions

A turn ends with exactly one command. Like `work verdict`, these work only inside the session.

| Command | For | What Workcard does | Conditions |
|---|---|---|---|
| `work director amend --note "<why>"` with any of `--replace-check "<old>" "<new>"`, `--add-scope <path>`, `--team <team>`, `--host <host>` | A blocked card that is wrong, or routed wrongly | Rewrites the card, records the new text as approved by `director-agent:<adapter>`, sends it back to ready with the note as guidance. | The lead's amendment rules (step 7), with a wider reach: a scope path may lie in any team's `paths`. `--team` names an existing team. `--host` names machines that report as workers, and sets `requires.host`. |
| `work director retry --note "<guidance>"` | A blocked card that is right | Sends it back to ready with the note as guidance. Does not use up `lead_retries`. | The card is blocked. |
| `work director review-again --role <role> --note "<why>"` | A verified card whose review gave up | Sends that role's review again. | Only on the "review gave up" trigger, for a role that ran out of attempts, once per role and commit. |
| `work director correct --note "<the one finding to fix>"` | A verified card with a review defect and no correction | Files one correction, approved by `director-agent:<adapter>` and judged against the note. The reviews' findings go into its notes as context. | A review found a defect on the verified commit. No correction is filed or open for it. The chain is below `[cards] max_correction_depth` (default 4) and below the correction limit (the mandate's, else `[defaults] max_corrections`, default 5). |
| `work director approve <key> --note "<why>"` | A blocked card that waits for a prerequisite someone filed | Releases that card, adds it to the blocked card's `depends_on` and sends the blocked card back to ready. | The released card is in the same repository, was filed after the blocked card, is open and `proposed`, parses, passes the filing rules, is size S or M, is not a Follow-ups card, is tied to the blocked card, is in the same team and milestone, and has no scope path on a `high_risk` list. |
| `work director supersede <key> --by <key> --note "<why>"` | A blocked card whose work another card does | Marks the card `superseded` and closes its issue. Cards that waited for it now wait for the replacement, and are approved again if they were approved. | The first key is optional and must be the card on the desk. A replacement that is still proposed must meet the `approve` conditions and is released. Any other replacement was filed after the card, is tied to it and is not cancelled or superseded. |
| `work director owner --note "<the decision, two or three options, the recommended one first>"` | Anything only a person may decide | Leaves the card where it is, comments, and sends a Discord `owner` notice at once. | None. |

"Tied to" means the lead's escalation names the other card as `#n`, or the other card's title or
text names the card on the desk as `#n`.

`amend` and `approve` rewrite the blocked card, so both are refused when its text was edited since
it was approved. An edit nobody approved is never approved by the automatic director.

Every applied decision posts `🧭 **Director (automatic)**: **<what>**` on the issue with what
changed. `<what>` is `amend`, `retry`, `review-again`, `narrow correction filed` (for `correct`),
`prerequisite released` (for `approve`), `superseded` or `needs the owner`.

### Limits

- **Turns.** At most `[studio] director_turns` per card (default 2). A turn counts when its session
  starts. It is handed back when the vendor refused the session for a usage limit.
- **Reach.** The only changes it makes: a blocked card back to ready, a blocked card to
  `superseded`, a proposed prerequisite or replacement to ready, one correction filed, one review
  sent again.
- **No decision.** A refused or unreadable decision, a void session, no decision, an adapter that
  cannot run on that machine, or the turn limit changes nothing. The issue gets
  `Workcard: the automatic director could not decide (<why>); it waits for you.` and Discord gets the
  same `owner` notice as a hand-over.
- **Record.** Each turn is kept in the card's record. `work why <n>` shows the last three, the turns
  used, and `the automatic director handed this to you: decide what its note asks` when that is the
  case.
- **Usage limits.** While `director_agent` is over its usage limit, a vendor from
  `[studio] director_fallback` (a list of vendor names) stands in.

### The idle alarm

While a machine has a free agent slot and started nothing on a pass, each card that has been on the
director's desk for `[studio] idle_alarm_minutes` (default 30; 0 turns the alarm off) gets a fresh
director turn. The turn is outside `director_turns` and comes at most once an hour per card. One
`stalled` notice names the cards. A turn that changes nothing, or says `owner` again, is only
logged: no second comment and no second notice.

The alarm exists because cards that would settle a stuck card are often filed after it was handed
over.

### Standing rules for the automatic director

- **`.workcard/director.md`** in the code repo holds your rules for the automatic director in plain
  text. Workcard reads it from the run's base commit, so never from a file a run left behind, and
  puts up to 24,000 characters of it into the brief. A repo that still has the file at
  `.foreman/director.md` is read from there.
- **`[studio] owner_only`** is a list of short phrases that says what `owner` is for:

  ```toml
  [studio]
  owner_only = ["new lore names", "auth", "anything that changes save data"]
  ```

  The brief tells the agent to use `owner` only for this list and to decide everything else itself.
  Without the key the list is: a person-only (`high_risk`) path; accepting, merging or cancelling
  work; anything `.workcard/director.md` reserves for the director.

## Studio settings on this page

All are `[studio]` keys in `team.toml`. The full list is in the
[configuration reference](../reference/configuration.md).

| Key | Default | Meaning |
|---|---|---|
| `name` | `"Studio"` | Shown in `work studio` and in briefs. |
| `director` | the `reviewers` list | The login, or logins, of the director. |
| `high_risk` | `[]` | Paths only a person signs off, for every team. |
| `triage` | `true` | Whether leads triage blocked cards. |
| `lead_retries` | 1 | Retries a lead may grant per card. |
| `lead_amends` | 1 | Amendments a lead may make per card. |
| `lead_minutes` | 15 | Time for one lead or director session. Stopped at twice this. |
| `lead_fallback` | none | Vendors that stand in for a lead over its usage limit. |
| `director_agent` | none | The adapter that runs the automatic director. |
| `director_turns` | 2 | Automatic director turns per card. |
| `director_fallback` | none | Vendors that stand in for `director_agent` over its usage limit. |
| `idle_alarm_minutes` | 30 | Minutes on the desk before the idle alarm. 0 turns it off. |
| `owner_only` | see above | What the automatic director hands to a person. |

## See also

- [Set up a team of people](set-up-a-team-of-people.md): owners who accept by hand, and presets.
- [Review and accept work](review-and-accept.md): `work accept`, `work review` and `work review-again`.
- [Reviews and corrections](../explanation/reviews-and-corrections.md): review rounds and what a
  defect becomes.
- [Approve a milestone](approve-a-milestone.md): releasing what the leads planned.
- [Configuration reference](../reference/configuration.md): every `team.toml` key.

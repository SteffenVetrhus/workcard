# Approve a milestone

After this page you can approve every card of a milestone with one command, set the limits Workcard
works inside, get a build to try with its launch steps, and send back what you find.

The one approval is called a [mandate](../reference/glossary.md). It never accepts or merges anything:
those stay separate decisions.

## Before you start

- The milestone's cards are filed. A card belongs to a milestone when its YAML says
  `milestone: Vertical slice`, or when its nearest parent with a milestone does.
- With people configured ([Set up a team of people](set-up-a-team-of-people.md)), only the director or
  a coordinator may run `work mandate approve`, `revoke`, `add-vendor` and `remove-vendor`.
- `work feedback` records your GitHub login, so `gh auth login` is done on this machine.

Commands take the card number alone (`work why 42`). With several code repos configured, write
`acme/game#42`.

## 1. Add an integrator card

Skip this step if you only want the approval and the limits. For a build to try, the milestone needs
one card that merges the others into one result:

```yaml
type: agent
goal: Integrate the character select and settings screens into one build
integrates: [12, 13]
milestone: Vertical slice
size: S
scope:
  paths:
    - ui/**
acceptance:
  - cmd: python -m pytest tests/ui -q
```

- `integrates` pins the verified commits of cards 12 and 13. The integrator starts by itself once
  both are verified, and Workcard merges those commits into its worktree.
- A commit that does not merge cleanly is handed to the agent with the exact `git merge` command. The
  run passes only when every pinned commit is in the result and no conflict markers are left.
- The integrator and the corrections built on it (`fixes`) are the milestone's
  [candidate](../reference/glossary.md). With several open integrator cards in one milestone, the
  one with the lowest number is the candidate.

To attach a packaged build, add a job that builds on the integrator:

```yaml
type: job
goal: Package the vertical slice build
build_on: 14
milestone: Vertical slice
job:
  runner: shell
  args:
    cmd: ./tools/package.sh
    artifacts:
      - build/*.zip
```

## 2. Approve the milestone

```bash
work mandate approve "Vertical slice" --criteria "The marsh is playable from the first quest to the last" --max-usd 20 --max-attempts 3 --vendors claude,codex
```

```text
mandate approved for 'Vertical slice': 3 card(s) pinned, released demo/ashen-marsh#8, demo/ashen-marsh#9, demo/ashen-marsh#10
still too big, plan these first: demo/ashen-marsh#11
policy: {"max_attempts": 3, "max_usd": 20.0, "vendors": ["claude", "codex"], "auto_rebuild": true, "max_corrections": 5, "reviews": []}
  criterion: The marsh is playable from the first quest to the last
```

This output is from a demo sandbox with three S cards and one L card in the milestone. Every
proposed S or M card of the milestone is approved and released to ready, and workers start
them. The mandate is stored under `mandates/` in the control repo, so write access to that repo is
what makes an approval count, as for `work approve`. A mandate file edited by hand is no longer
honoured.

| Flag | Default | Meaning |
|---|---|---|
| `--criteria "<text>"` | none | An acceptance criterion for your own review of the result. Repeatable. Shown by `work mandate show` and, with the build, on the dashboard. |
| `--max-attempts <n>` | 3 | Runs allowed per card. A run blocked for tooling does not count. |
| `--max-usd <amount>` | no limit | Reported model cost allowed for the whole milestone. Cost of a vendor billed by subscription is shown and not counted. |
| `--vendors a,b` | any | The vendors that may run the milestone's cards. `--vendors any` lifts a list. |
| `--no-auto-rebuild` | rebuild on | Workcard only flags stale results. It neither rebuilds them nor retries failed checks. |
| `--max-corrections <n>` | 5 | Corrections allowed on the candidate, and on any other card of the milestone. |
| `--require-review <role>` | none | A review role that must pass the candidate's current commit before the build is handed over. Repeatable. |
| `--launch "<text>"` | none | How to launch the build. |
| `--walkthrough "<step>"` | none | A step to click through, in order. Repeatable. |
| `--known-gap "<text>"` | none | A gap you already know about. Repeatable. |
| `--clear <setting>` | | Resets one setting kept from the last approval. Repeatable. See [step 6](#6-change-or-end-the-mandate). |

### What the mandate pins and what it does not

Approval stores a hash of each card's title and body. An edited card needs approval again.

| Card of the milestone | What `work mandate approve` does |
|---|---|
| Proposed, size S or M | Approves it and releases it to ready. |
| Ready, or not started | Approves its current text. |
| Blocked | Approves its current text. It stays blocked and runs again on a retry. |
| Running or verified | Nothing. Listed under `NOT pinned`. If its text changes, approve it again. |
| Proposed, size L or epic | Nothing. Listed under `still too big, plan these first`. |
| A Follow-ups card | Nothing. A person releases it with `work approve` and its own number. |
| A planned parent, or an accepted, merged, done or closed card | Nothing. |

A card added to the milestone later is not approved by the mandate. Approve it with `work approve`, or
run `work mandate approve` again. The limits apply to every card of the milestone, however it was
approved. Corrections that Workcard files under the mandate are approved by it.

## 3. Know what happens inside the limits and at a limit

Inside the limits, with no command from you:

- A verified card whose upstream commit moved is rebuilt on the current one.
- A card blocked by failing checks is run again. The next run's brief includes what failed, and every
  failed attempt stays in the card's history. This stops when the card has used its attempts, or
  after two blocks in a row for the same cause on unchanged card text. A card blocked for another
  reason follows the usual rules ([States](../reference/states.md)).
- A defect review on a card of the milestone becomes a correction, approved by the mandate. See
  [Reviews and corrections](../explanation/reviews-and-corrections.md).

`--no-auto-rebuild` turns the first two off.

| Limit | What stops | Until |
|---|---|---|
| Spend reaches `--max-usd` | No card of the milestone starts, and no correction is filed under the mandate. | You approve again with a higher `--max-usd`, or clear it. |
| A card has used `--max-attempts` | That card does not start again. | You approve again with a higher `--max-attempts`. |
| A card was blocked for tooling 3 times in a row | That card does not start again. | You fix the tooling and run `work retry`. |
| `--max-corrections` is reached | No further correction is filed for that card or candidate. | You decide: see [At the cap](../explanation/reviews-and-corrections.md#at-the-cap). |
| `--vendors` leaves a card no vendor | That card does not start. `work task lint` and `work approve` warn about it. | `work mandate add-vendor`. |

At a spend or attempts limit Workcard comments once on the milestone's issue (its integrator, else its
top-level planned card or epic, else its oldest open top-level card) and sends one Discord notice
(the `mandate` event). At 80% of the spend limit it warns the same way, once, and work continues.
`work status --board` lists each affected card under WAITING FOR YOU as `will not start:` with the
reason, and `work status --full` has a line per mandate:

```text
MANDATES
  Vertical slice                 $0.00/$20  attempts<=3
```

At a limit the line ends with `paused at your limit: no new card of it starts`, followed by a
`LIMIT:` line with the detail.

## 4. Try the build

Record how to launch and what to click through. You can give these flags in step 2, or approve again
later: settings you do not repeat are kept.

```bash
work mandate approve "Vertical slice" --launch "Open Build/Game.exe and sign in with the test account" --walkthrough "Sign in" --walkthrough "Create a character" --known-gap "No music yet"
```

The candidate is **playable** when all of these hold:

- its head (the integrator, or the latest correction on it) has a verified commit;
- nothing it was built on has moved since;
- no defect review is open on that commit;
- every `--require-review` role has passed that exact commit;
- every `type: job` card of the milestone that names the head in `build_on` or `after` was built from
  that exact commit.

Then a worker records one handoff for that commit and sends one Discord notice (the `build` event).
Until then the dashboard shows the candidate's head card and what it lacks: stale, open defects, or
the reviews it still needs. Print the handoff with:

```bash
work handoff "Vertical slice"
```

```text
Character Select at a1e6faa3db43e459b6e5ee4bab42008c1860426a  (2026-11-28T11:02:40.508157+00:00)
...
  launch: Open the packaged build and sign in with the test account
  click: Sign in
  click: Create a character
  click: Select the character
  click: Open Settings
...
```

This output is from the milestone demo, whose milestone is called Character Select. The lines cut
here are `artifact:` (the files the packaging job produced), `branch:` and one `gap:`
line per known gap. The gaps are yours plus what Workcard kept: failed attempts before this build,
checks that were not run, skipped tests, and a missing packaged artifact. `work handoff` prints the last
three handoffs; without a milestone name, across all milestones. The dashboard shows the current
build as **Playable build ready**.

A person records a `--require-review` role on the head card with `work review`
([Review and accept work](review-and-accept.md#record-a-specialist-review)). A new commit needs new
reviews.

## 5. Send feedback

```bash
work feedback "Vertical slice" "Mail steals focus"
```

Workcard records what you found and files a correction on top of the candidate's head, so each
correction builds on the one before. The correction is now the head. When it verifies, a new handoff
follows, and the earlier build stays on the dashboard as **Earlier build**, marked superseded.

- `work feedback` needs an active mandate and an integrator card.
- It is refused at the mandate's `--max-corrections` and at its spend limit. The feedback is recorded
  anyway, and the command prints `recorded, but no correction was created:` with the reason.
- A packaging job that names the integrator is not rebuilt for the correction and no longer counts
  toward the candidate. Unless the correction's own run produced an artifact, the next handoff lists
  this gap: `No packaged build artifact is attached; launch from the exact commit.`

## 6. Change or end the mandate

```bash
work mandate show
```

`work mandate show` lists every mandate, active or revoked; add a milestone name to see one. This
output is also from the milestone demo:

```text
Character Select: active, approved by you@demo at 2026-11-28T11:02:19+00:00, 4 card(s); policy {"max_attempts": 4, "max_usd": 25.0, "vendors": null, "auto_rebuild": true, "max_corrections": 5, "reviews": []}
  - Mail does not steal focus
  - Both screens are reachable
```

| You want to | Command |
|---|---|
| Raise or change one setting | `work mandate approve "<milestone>"` with that flag. Every setting you do not give is kept, and the command prints `kept from the previous approval`. |
| Reset one setting | `work mandate approve "<milestone>" --clear <setting>`: `max-usd`, `max-attempts`, `max-corrections`, `vendors`, `auto-rebuild`, `reviews`, `criteria`, `launch`, `walkthrough`, `known-gaps`, or `handoff` (the last three together). Limits go back to their default; the rest are emptied. |
| Allow one more vendor | `work mandate add-vendor "<milestone>" <vendor>` |
| Remove a vendor | `work mandate remove-vendor "<milestone>" <vendor>`. Removing the last one leaves an empty list: nothing may run. |
| End it | `work mandate revoke "<milestone>"` |

- `add-vendor` and `remove-vendor` change only an existing vendor list. A mandate that allows any
  vendor needs a list first, from `work mandate approve` with `--vendors`.
- Approving again also approves the cards that were added or edited since.
- After `revoke`, running cards finish, and the mandate's limits, automatic rebuilds, automatic
  retries and handoffs stop. Cards it already released keep their approval: they stay ready and
  workers still start them. Cancel them, or pause the team with `work pause --all`, to stop them.

## See also

- [Reviews and corrections](../explanation/reviews-and-corrections.md): how corrections are filed and capped
- [Review and accept work](review-and-accept.md): accept, review, correct and cancel one card
- [Milestones, recipes and schedules](milestones-recipes-schedules.md): due dates, freezes and forecasts
- [Get Discord notifications](get-discord-notifications.md): the `mandate` and `build` events
- [Command reference](../reference/cli.md): every flag of `work mandate`, `work handoff` and `work feedback`

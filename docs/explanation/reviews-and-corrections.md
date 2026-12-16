# Reviews and corrections

After this page you know what happens between a verified commit and its acceptance: which reviews
run, when a defect becomes a correction, what the correction carries, where a chain of corrections
stops, and which settings change each of these.

This page explains. For the commands, see [Review and accept work](../how-to/review-and-accept.md).

## The round

A [review](../reference/glossary.md) judges one exact verified commit under a role name and ends in
a verdict. All the reviews required for one commit form a round.

```mermaid
flowchart TD
    V[Card verified at commit C] --> R[Required reviews of C run]
    R --> E{Every required role has a verdict?}
    E -- "a review ended without one" --> S["Sent again, up to max_attempts"]
    S --> R
    S -- "attempts used up" --> D["Director's desk"]
    E -- yes --> F{Any defect?}
    F -- no --> A[A lead or a person accepts C]
    F -- yes --> K{Chain at a cap?}
    K -- no --> N[One correction is filed with every finding]
    K -- yes --> D
    N --> W[Correction verified at a new commit]
    W --> R
```

Which roles a round requires depends on the card's team (`[teams.<id>]` in `team.toml`, in the
control repo):

- every role in the team's `require_reviews`;
- the team's [lead](../reference/glossary.md), when the lead may accept a change of this risk.

A card that no team owns has no required roles. A person can still record a review on any verified
card with `work review`, under any role name.

Three rules hold for every round:

- **Each role's latest review of the commit counts.** A later verdict under the same role replaces
  the earlier one.
- **A review belongs to one commit.** A new commit starts a new round with no verdicts.
- **A defect does not file a correction on its own.** The round files one correction once every
  required role has reported, and that correction carries every finding. A correction costs a full
  rebuild and another round of reviews, so Workcard collects the findings first.

A defect does not stop the other reviews of the commit. Workcard still starts, and sends again, every
review that the defect does not hold back, so that the one correction carries every finding. Two
kinds of review are held back by a defect and never start on that commit:

- a role whose `after` names the role that found the defect, or names a role that is itself held
  back;
- the lead, when a role with `blocks_lead = true` found the defect or is itself held back.

When every review still missing is held back in this way, nothing more can report, and the round
closes the moment the defect is recorded, whoever records it (a worker, `work review` or `work correct`):
it files the correction with the findings it has.

A round that has a defect and still misses a review for another reason does not wait for ever. After
`[studio] review_timeout_minutes` (in `team.toml`, default 120), counted from the verification, it
files the correction with the findings it has. A person who does not want to wait runs `work correct`
with `--now`.

## What counts as a defect

Every reviewer Workcard runs, the lead included, gets the same bar in its brief. A defect is only what
breaks the card:

1. behaviour that contradicts the card's goal or checks, in code that a player, a test or another
   system meets;
2. a new or changed test that cannot fail;
3. a broken build or check;
4. a breach of a repository decision or rule that loses data, crashes, desynchronises client and
   server, or can be abused.

Everything else is a **follow-up note on a pass**: wording in documents and handoffs, hardening the
goal did not ask for, style, and work that needs files outside the card's scope or another team. The
brief also tells the reviewer to report every defect in one note, because a point held back does not
get a second round.

### The repository's own bar

A repository can add its own review bar:

```toml
# team.toml
[reviews]
bar_file = "docs/review-bar.md"
```

The file lives in the code repo and is read from the checkout under review, 12,000 characters at
most. It is included in every review brief after the built-in bar, and the brief says it wins where
it is stricter or looser. If the named file is missing, the brief says so and the review still runs.
There is no default.

Use it when reviewers keep asking for more than cards say, or less. When one lead review asks for
more than the card says, the director can also rule on that card: `work correct` with `--now` and a
`--note` files the correction at once with the director's note as a finding. The correction still
carries the lead's finding in full, so the note should say what the correction must do and what is
out of scope. The [automatic director](../reference/glossary.md) has a narrower tool: its correction
carries only its own note, with the review findings attached as context. The reviewers of that
correction judge the note and not the findings it set aside.

## Follow-up notes

A reviewer passes with notes like this:

```bash
work verdict pass --note "Checked the focus order on both screens" --followup-note "ui/settings.txt:12: label says Sound, the design says Audio"
```

`--followup-note` repeats. The MCP tool `foreman_verdict` takes `followup_notes`, and a reviewer that
cannot run `work` writes `"followup_notes": [...]` in its verdict file. Up to 20 notes of up to 1,000
characters each are kept on the review and shown with the verdict: in the issue comment, in `work why`
and on the dashboard. They never stop acceptance or the merge.

A follow-up note is not `pass-with-followup`. That verdict is a person's override: it passes a commit
with a finding left open and names an existing card that carries it. `work review` records it, and so
does the MCP tool `foreman_verdict` outside a run. Inside a run it is refused, and when an automated
reviewer or lead writes it in a verdict file it is recorded as a defect.

### The Follow-ups card

When a card is accepted, Workcard adds the notes of its accepted commit to one collecting card:

| The accepted card has | The notes go to |
|---|---|
| a parent | `Follow-ups: <title of its top-level parent>` |
| no parent, a milestone | `Follow-ups: <milestone>` |
| neither | `Follow-ups: <its own title>` |

The card is created on first use as a proposed agent card of size S with the goal "Work through the
follow-up notes listed below". Each note names its source card, commit and reviewer role. The list in
the control repo (`followups/`) is the authority and the issue body is rendered from it, so two cards
finishing at once lose no note.

Workcard never approves a Follow-ups card. Approving its parent skips it, and so does a mandate. It is
filed with the whole repository as its scope and `git diff --check` as a placeholder check, because
scope and checks are for a person to set. A person then releases it with `work approve` and the card's
own number. That is refused while `scope.paths` is still `**` or the placeholder is its only check.
Once the card is released its text never changes again, because a change would void the approval
under a running worker. Later notes of the same scope go to a new Follow-ups card.

## When a review ends without a verdict

A review that Workcard runs can end with no verdict: the session crashed, ran out of time, wrote an
unreadable verdict file, or was void because it changed the worktree or moved `HEAD`. Workcard sends
it again by itself. This holds for every role it dispatches and for the lead.

| Setting (`team.toml`) | Default | Meaning |
|---|---|---|
| `[reviews] max_attempts` | 3 | Counted attempts per commit and role. The lowest value is 1. |
| `[reviews] retry_minutes` | 5 | The wait after a counted ending before the next attempt. |

- **Counted endings:** no verdict, out of time, void, failed to run, and a review that another machine
  started and never reported. The last is closed after twice `[studio] lead_minutes` plus 15 minutes.
- **Not counted, sent again at once:** an attempt cut short because the worker stopped or restarted
  (an update included), a machine that could not run the reviewer, and a vendor over its usage limit.
- The next attempt goes to another reviewer when one can run: a vendor whose attempt ended without a
  verdict is avoided, in favour of the role's `fallback` vendors and then other local vendors.
- The count is in the card's record in the control repo, so a restart or another machine reads the
  same number. A new commit starts again at zero.

While it retries, `work why` has a line of this form: `independent review: attempt 2 of 3, the last
one ended with no verdict at 13:15; it is sent again on the next pass`.

When the attempts are used up, Workcard comments once on the issue with how each attempt ended, and
the card goes to the director's desk with that reason. The card then stops holding its groups, so
other cards of those groups can start. From there a person records the verdict with `work review`, or
sends the review again with `work review-again`, which resets the count.

## What a correction is

A [correction](../reference/glossary.md) is a new card, a copy of the card it corrects with these
changes:

| Field | Value |
|---|---|
| `goal` | `Fix the review defect on #42: <first sentence of the first finding>`, or `Fix 2 review defects on #42: ...` |
| `done_when` | "Every review defect below is resolved, and the original card still holds", then every finding in full, each with its role. The next reviewers judge against this. |
| `fixes` or `corrects` | `fixes: 42` when card 42 is verified. `corrects: 42` when it is accepted, merged or done; only a person's `work correct` files that kind. |
| `size`, `priority` | S, P1 |
| `depends_on`, `after`, `integrates`, `build_on`, `base` | emptied |
| scope, checks, budget, team | unchanged |
| `milestone` | the original's milestone, else `[defaults] milestone` from `team.toml` |

**Where it starts.** A `fixes` correction starts from the verified commit it corrects. A `corrects`
correction starts from the accepted commit. Neither starts from the head of the base branch, so work
merged since is not in its worktree. A `fixes` correction that also lists cards in `depends_on` gets
their accepted commits merged into its worktree before the agent starts.

**Scope.** The scope is the original's. When the findings name a file outside it, Workcard adds a
scope warning to the correction card and changes nothing: a person edits `scope.paths` and approves
the card again.

**The original.** The corrected card stays where it is and waits on its correction, on nobody's
desk; the board shows it as `correction #57 in progress`. When the correction is merged, each card it
corrected is resolved: merged if its own commit is now in the base branch, else superseded. A card
that is accepted and not yet merged, corrected with `corrects`, is superseded as soon as the
correction is accepted, and its exclusive paths and groups move to the correction.

**One per commit.** A commit gets one correction. A defect recorded on the commit after that, by a
review that reported late or by `work correct`, never files a second one. What happens to the finding
depends on how far the correction has come:

| The correction | What happens to the later finding |
|---|---|
| Proposed or ready, and no worker has claimed it | Workcard adds the finding to the correction card: to `done_when`, which the builder is given and the reviewers judge against, and to the notes. It comments on the correction. The new text is approved as a correction filed at that moment would be (see [Who approves a correction](#who-approves-a-correction)), and only if the text before it was approved. Otherwise the correction waits for `work approve`. |
| Cancelled or superseded | It no longer counts as the commit's correction: the round is open again. The next defect on the commit, from a late review or `work correct`, files a new correction that carries every finding no live correction carries, the cancelled one's too, under the same limits (`[cards] max_correction_depth`, `[defaults] max_corrections`); the cancelled link does not count toward the depth. Nothing files it by itself: a person cancelled the correction on purpose, so a pass verdict or a worker pass answers that the correction was cancelled and files nothing. `work why` on the card says that the correction was cancelled and gives the `work correct` command. |
| Claimed, verified, accepted or blocked | The correction is not changed, because a run must not find its card edited under it. The finding stays on the original card, whose review records `NOT ADDED to correction ...` with the command to use: `work correct <the correction> --note "<the finding>"` once the correction is verified. That files a correction of the correction. |
| Closed, or merged | The correction is not changed. The finding stays on the original card, which is yours to decide; `work correct` on the merged card files a correction of the accepted commit. |

The same holds for a live correction that was filed another way, such as one from `work feedback`.

## Who approves a correction

A correction runs only when it is approved, like any card.

| Situation | Approval |
|---|---|
| An active [mandate](../reference/glossary.md) covers the original's milestone | The mandate approves it. It is released at once. |
| No mandate, and the original's current text is approved | Approved automatically and released, recorded as `auto:original-approved-by:<who>`. |
| No mandate, and the original's text was edited since its approval | Filed as proposed, **not approved**. |
| No mandate, and `[defaults] auto_approve_corrections = false` | Filed as proposed, **not approved**. |
| A person runs `work correct` | That person's command is the approval. |

`[defaults] auto_approve_corrections` lives in `team.toml` and defaults to `true`. The automatic
approval rests on the correction being a copy of an approved card, in the same team and milestone,
that fixes its reviewed defects. A correction of a card with no milestone is filed under
`[defaults] milestone` when that is set; if that milestone has its own active mandate, the
correction is not approved automatically.

A correction that is not approved waits for `work approve`. A worker says so on the original's issue,
`work status --board` lists it under WAITING FOR YOU as `correction for #42: needs work approve`, and
the dashboard shows it as **Needs approval**. A person's own `work review` prints the warning and the
command; it does not comment on the issue.

## Chains and caps

A defect on a correction files a correction of the correction. Three settings stop the chain. The
last two are one limit kept in two places: only one of them applies to a given card.

| Setting | Default | Applies to | Counts |
|---|---|---|---|
| `[cards] max_correction_depth` in `team.toml` | 4 | Every automatic correction, with or without a mandate | The corrections between the original card and this one, following `fixes` and `corrects` links. A merge fix in the chain is walked through and not counted. |
| `--max-corrections` of `work mandate approve` | 5 | Cards whose milestone has an active mandate | For the candidate: the corrections built on the integrator. For any other card: the `fixes` links back to its original. |
| `[defaults] max_corrections` in `team.toml` | 5 | Cards with no active mandate | The `fixes` links back to the original. |

With the defaults, the depth cap is reached first: the fourth correction of one original is the last
that Workcard files by itself. `max_correction_depth = 0` means no correction is filed automatically
and every defect goes to the director's desk. Under a mandate, a reached spend limit also stops
automatic corrections.

What a person files is treated differently:

| Command | Depth cap | Count limit | Mandate spend limit |
|---|---|---|---|
| `work correct` | not applied | not applied | not applied |
| `work feedback` | not applied | the mandate's `--max-corrections` applies | applies |

From the third correction of one original on, the reviewers' brief narrows: a defect is only a named
finding that is still not fixed, or a failing check or broken build. Anything else is a `FOLLOW-UP:`
note on a pass.

### At the cap

At `max_correction_depth` no correction is filed. The review records why, in a note that starts with
`CORRECTION CAP`, and the card goes to the director's desk: `work studio`, a **Needs the director**
notice (the `owner` event), and a line under BOARD in `work status` that names the cards. At a count
limit the worker comments on the issue that no correction was filed, and the card stays on the desk
with its open defect.

The ways out, and who may take each when people are configured
([Set up a team of people](../how-to/set-up-a-team-of-people.md)). Without people configured,
accepting needs a login in `reviewers` and the rest work for anyone:

| Way out | Command | Who |
|---|---|---|
| Accept the work as it is | `work accept 42 --sha <sha> --override-defect` | The director, or an owner of the card's team |
| Change what it is judged against and go one more round | `work correct 42 --note "<what must hold>"` | Anyone whose GitHub login Workcard can read; no role is checked |
| Drop the chain | `work cancel 42` | The director, a coordinator, or an owner of the card's team |
| Start over with a new card | `work cancel 42`, then a new card and `work approve` | As for cancel |

The message Workcard prints at the cap gives the three commands with the card's full key
(`owner/repo#42`, which works with several code repos configured; with one repo the console shortens
it to the number), and the accept command with the full verified commit. The automatic director cannot take any of these
ways: it cannot accept or cancel, and its own corrections count against `max_correction_depth`.

## How a correction is reviewed

When the card under review is a correction, the brief replaces the open "How to review" section with:

- the findings the card was filed for: its goal and its `done_when`, which lists every finding the
  correction carries. Nothing is added from the reviews of the corrected card. A correction whose
  `done_when` lists no findings (one written by hand) also gets the newest defect review of the card
  it corrects;
- its place in the chain, for example "correction 2 of acme/game#42";
- two questions only: is each named finding fixed, and did the fix break anything.

A new point about code the diff did not change is a follow-up note, unless it is a crash, data loss
or a security fault.

## Reviews that Workcard runs

Without further settings a person records each required role with `work review`. Binding a role to a
[vendor](../reference/glossary.md) makes Workcard run it:

```toml
# team.toml
[teams.ui]
lead = "claude"
accept = "medium"
paths = ["ui/**"]
require_reviews = ["independent", "visual"]

[reviews.independent]
vendor = "codex"
fallback = ["claude"]

[reviews.visual]
vendor = "person"            # no vendor of that name: a person records it with work review
after = ["independent"]      # only once independent has passed this commit
blocks_lead = true           # the lead neither reviews nor accepts before it
```

When a card of that team verifies, a machine that has the bound vendor runs the review on the exact
commit, in its own checkout, locally or as a read-only cloud session. If the repository has
`.claude/skills/<role>-review/SKILL.md`, that file is the procedure. Standing rules that reach the
card and the run's evidence files are in the brief too. The verdict is recorded as `work review` would
record it, by `<role>:<vendor>`, and commented on the issue. A review that changes the worktree is
void.

| Key in `[reviews.<role>]` | Default | Meaning |
|---|---|---|
| `vendor` | not set | The vendor that runs the role. Not set, or a name that is no configured vendor (such as `"person"`): a person records the role. |
| `fallback` | `[]` | Vendors tried when the bound vendor built the commit, is over its usage limit, or ended an attempt without a verdict. A cloud vendor stands in only when it is listed here. |
| `prefer_other_vendor` | `true` for `independent`, else `false` | The role is not run by the vendor family that built the commit. Workcard tries `fallback`, then another local vendor of another family. If none can run, the same vendor reviews and the review is marked `same-vendor review` on its record and in `work why`. |
| `after` | `[]` | Roles that must have passed this commit before this role runs. When one of them finds a defect, this role never runs on that commit. |
| `blocks_lead` | `false` | The lead does not review or accept before this role has passed. When this role finds a defect, the lead never reviews that commit. |
| `min_tier` | not set | The lowest risk tier the role reviews (`low`, `medium` or `high`). Below it the role is not part of the round: it does not run, and acceptance and the roles `after` it do not wait for it. |

A review session gets `[studio] lead_minutes` (default 15). Reviews and lead triage take an agent
slot while they run, and `work status` lists them under their machine. `[slots] review = 1` in
`worker.toml` gives a machine a slot for reviews, so a build can start in the agent slot a review
gave back; the default is 0. When the bound vendor is over its usage limit and no other can stand in,
the review is held, not counted, and sent again when the limit lifts.

## Is a review worth its cost

By default every role in `require_reviews` and the lead review each verified commit, at every risk tier,
after the card's own checks have passed on that commit. A role that never finds a defect the others miss
only adds cost. `work stats --reviews` shows what each role found, per risk tier:

```text
reviews by role and risk tier: one row per reviewed commit, the role's latest verdict on it
  ...
  role           tier     commits defects  only shared alone sessions      cost       tokens
  lead           low           38       2     1      1     0       38    $11.40    3,120,000
  independent    low           38       1     0      1     0       38    $14.90    4,410,000
  independent    medium        12       3     2      0     1       12     $6.10    1,520,000

found no defect that another review missed:
  independent on low-risk work (38 commits, $14.90)
```

A commit counts once per role, with that role's latest verdict on it. `only` counts the defects no other
role found on that commit, while the others passed it. `shared` counts the defects another role found
too. `alone` counts the defects on a commit no other role judged. Those cannot tell whether another role
would have caught them, because a role ordered after this one (`after`, `blocks_lead`) never runs once it
finds a defect. Cost and tokens come from the review sessions. Sessions recorded before 2026-12-11 did
not record their commit, so they are left out. A role and tier with no `only` and no `alone` defects
is listed at the end. The command changes nothing.

When the numbers show a role adds nothing below some tier, limit it to the tiers where it does:

```toml
# team.toml
[reviews.independent]
vendor = "codex"
min_tier = "medium"          # low-risk commits are accepted on the lead's review alone
```

The lead's own review is not affected: its reach is the team's `accept`. A second reader for `accept =
"high"` is still there, since every role reviews high-risk work. Binary files a card allows count as
medium risk only while some required role reviews medium-risk work; when none does, they stay high and a
person signs them off. Look at the numbers again after a model or effort change.

## Reviews a mandate requires

`work mandate approve` with `--require-review <role>` is a separate condition. It does not add a role
to any round. It says the milestone's candidate is not playable until that role has passed the
candidate's current commit. See [Approve a milestone](../how-to/approve-a-milestone.md).

## See also

- [Review and accept work](../how-to/review-and-accept.md): the commands
- [Approve a milestone](../how-to/approve-a-milestone.md): mandates, the candidate and feedback
- [Set up a studio](../how-to/set-up-a-studio.md): teams, leads and the automatic director
- [States](../reference/states.md): verdicts and review attempt endings
- [Configuration](../reference/configuration.md): every key and default

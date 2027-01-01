# Review and accept work

After this page you can accept a verified card at its exact commit, record a review, send work back
with a correction, and clear a card that is stuck: retry it, cancel it, release its claim, or mark it
landed by a pull request made outside Workcard.

## Before you start

- A card is verified. `work studio` lists what waits for you, and `work why 42` shows the verified commit.
- `gh auth login` is done on this machine. `work accept`, `work review`, `work correct` and `work review-again`
  record your GitHub login, which Workcard reads from `gh`.
- You may accept: see [Who may do what](#who-may-do-what).

Commands take the card number alone (`work why 42`). With several code repos configured, write
`acme/game#42`. The output shown on this page comes from Workcard's demo sandboxes, so its card
numbers differ from the commands.

## Accept an exact commit

1. Find the verified commit. Its first 12 characters are in the run's comment on the issue
   (`tested ...`) and in `work why`:

   ```bash
   work why 42
   ```

   ```text
   #1  Character select screen
     next move: you: no team owns it
     > verified at a9ba92a0e0c8; director decides: no team owns it
     label fm:verified, control state verified
   ```

2. Optional: see whether the commit will merge. This accepts nothing.

   ```bash
   work accept 42 --sha a9ba92a --dry-run
   ```

   ```text
   merge preview: merges cleanly onto 91c6169e6471
   ```

   | The preview says | Meaning |
   |---|---|
   | `merges cleanly onto <base>` | Nothing to do. |
   | `already on the base branch` | The commit is already merged. |
   | `conflicts only in generated files (...)` | The merge queue regenerates them. |
   | `CONFLICTS with the base <base> in: ...` | The merge queue will file a [merge fix](../reference/glossary.md). |

3. Accept it:

   ```bash
   work accept 42 --sha a9ba92a
   ```

   Workcard pushes the tag `fm/accepted/<owner>/<repo>/<n>` to the code repo, records the acceptance
   in the control repo, labels the issue `fm:accepted` and comments on it. If the tag cannot be
   pushed, nothing is accepted. With the [merge queue](enable-the-merge-queue.md) on, the same
   preview is printed first (`--no-preview` skips it) and the queue merges the commit. Without the
   queue you merge as usual; Workcard sees the merge by git ancestry and marks the card merged.

`--sha` is required. It takes the full verified SHA or its first 7 or more characters. Any other
value is refused:

```text
refused: #1 was verified at a9ba92a0e0c8b94c80b76bc67cf74cdf10604a05; give that exact full SHA (or a prefix of at least 7 characters of it), not a9ba92
```

A card that is already accepted answers who accepted it and when. With the accepted SHA the command
exits 0 and changes nothing. With another SHA it is refused: a new commit needs a correction.

### Accept over an open defect

A commit with a defect review on it is refused, and the refusal lists each defect. To accept it
anyway:

```bash
work accept 42 --sha a9ba92a --override-defect
```

`--override-defect` still needs `--sha`. With more than one code repo configured, name the card by its
full key (`work accept acme/app#42 --sha a9ba92a --override-defect`); the messages Workcard prints do. The acceptance records which defects you overrode, and the
issue comment names them. The dashboard's **Accept despite defect** button does the same.

### Accept by approving the pull request

Approve the card's pull request on GitHub at exactly the verified head commit. A worker takes the
approval on its next pass when the approver may accept that card. An approval of an older head does
not count. A pull request approval never overrides a defect: use `work accept` with `--override-defect`.

GitHub does not let you approve a pull request you opened yourself, and a worker opens pull requests as the account
that `gh` is logged in to on its machine. If that is your own account, accept with `work accept` or the dashboard.

### Ask for changes on the pull request

Review the card's pull request on GitHub, at exactly the verified head commit, with **Request changes**. On its next
pass a worker takes your text and your line comments as a defect, files the correction approved by you, and answers
on the pull request with its number. It is what `work correct 42 --now` does, so it works from a phone.

On a pull request your own account opened, GitHub offers no **Request changes**. Submit a **Comment** review whose
text starts with `/changes` instead:

```text
/changes the door never opens when the quest is already done
```

- It counts from the people whose pull request approval counts. Anyone else's review is ignored.
- Each review is taken once, as it reads at that moment: editing it later changes nothing. Submit a new review.
- Only a verified card takes it. For an accepted or merged card use `work correct`.
- You may not release cards of that team? Then the correction is filed and waits for `work approve`.
- A review without any text is not taken.

## Record a specialist review

A review is a verdict on the verified commit under a role name of your choice (`ui`, `gameplay`,
`audio`). `--sha`, `--role` and `--verdict` are required.

```bash
work review 42 --sha a9ba92a --role gameplay --verdict pass --note "Played the first quest twice"
work review 42 --sha a9ba92a --role gameplay --verdict defect --note "Mail steals focus"
work review 42 --sha a9ba92a --role gameplay --verdict pass-with-followup --followup 57 --note "Focus bug moved to #57"
```

| Verdict | What happens |
|---|---|
| `pass` | Recorded. Nothing else changes. |
| `defect` | Recorded, with `--note` as the finding. Workcard files one correction for the commit once every required review has reported. The command prints which correction, or what it still waits for. When the commit already has its correction, the command prints whether the finding was added to it (see [One correction per commit](#file-a-correction-by-hand)). |
| `pass-with-followup` | Counts as a pass with a finding left open. `--followup` names another existing card that carries the finding. The review, the acceptance, `work why` and the dashboard show "passed with follow-up #57". |

- A review applies to the verified commit only. A new commit needs new reviews.
- A role's latest review of a commit is the one that counts. To clear another reviewer's defect,
  record your verdict under the same role.
- `pass-with-followup` is for a person. Inside a run, `work verdict` refuses it, and an automated
  reviewer that writes it is recorded as a defect.
- If the command prints `WARNING: NOT APPROVED: correction ...`, nothing runs the correction until you
  release it with `work approve` and the correction's number.

[Reviews and corrections](../explanation/reviews-and-corrections.md) explains the round, the caps and
when a correction is approved without you.

## File a correction by hand

`work correct` turns findings into one correction card. Your command is the approval, and the
correction caps do not apply to it.

```bash
work correct 42 --review notes.md
work correct 42 --note "The settings screen has no Back button"
```

| Card state | What `work correct` does |
|---|---|
| verified | Records a defect review on the verified commit, then files a correction with `fixes: 42`. |
| accepted, merged or done | Files a correction with `corrects: 42` at once. |
| anything else | Refused: only a verified or accepted card can be corrected. |

| Flag | Meaning |
|---|---|
| `--review <file>` | A `verdict.json` (`verdict`, `note` or `summary`, `defects` as a list of `what`, `where`, `evidence`), or a text or Markdown file whose whole text is the finding. A file with a passing verdict is refused. |
| `--note "<text>"` | The finding inline. |
| `--role <role>` | The role the defect review is recorded under. Default `review`. |
| `--now` | File at once, even if other required reviews of the commit are still out. |

Three things to know:

- **It waits for the other reviews.** On a verified card whose team requires reviews that have not
  reported, the command prints `recorded; waiting for the ... review(s) before one correction is filed
  with every finding (add --now to file at once)`. A worker files the correction when the last
  review reports or the round times out, and it is then approved like any automatic correction.
  Add `--now` to file it at once with your approval.
- **Paths in the note do not widen the scope.** The correction copies the scope and checks of the
  card it corrects. When your findings name a file outside that scope, Workcard adds this to the
  correction card:

  ```text
  **Scope warning:** the findings name `ui/theme.txt`, outside scope.paths: a correction cannot fix a file it may not change; add each file the fix needs to scope.paths before the run starts.
  ```

  Edit `scope.paths` on the correction card, then approve the correction again with `work approve`:
  an edit voids the approval.
- **One correction per commit.** If the commit already has a correction, a second `work correct`, or
  a defect from `work review`, files no new one. What it prints depends on the existing correction:

  | The existing correction | What the command prints | What happened |
  |---|---|---|
  | Not started (proposed or ready, not claimed) | `no new correction: the review finding was added to the open correction acme/game#57, which has not started` | The finding is now in that card's `done_when` and notes, so its builder and its reviewers get it. The card keeps the approval it would get if it were filed now. If nothing can approve the new text, the line starts with `NOT APPROVED` and names `work approve 57`; after `work correct`, your command is the approval. |
  | Being built, or already built | `recorded, but NOT ADDED to correction acme/game#57: ... once acme/game#57 is verified, file a further correction with work correct acme/game#57 --note "<the finding>"` | The correction was not changed. Your finding is recorded on the original card only. Run the command shown once the correction is verified; `work correct` exits 1 to say that nothing carries the finding yet. |

  A cancelled or superseded correction is not "the existing correction": a defect recorded after
  `work cancel` of the commit's correction files a new one with every finding, as if none had been filed.

### When to file a new card instead of a correction

A correction starts from the commit it corrects, not from the head of the base branch: the verified
commit for `fixes`, the accepted commit for `corrects`. Work merged since then is not in its
worktree. A `fixes` correction gets the accepted commits of the cards it `depends_on` merged in
before the agent starts, so you can add what it needs by editing the correction card.

File a new card ([Write a card](write-a-card.md)) when:

- the fix needs code that reached the base branch after the corrected commit, from more cards than
  you want to list in `depends_on`;
- the fix needs other files or other checks than the original card had;
- the finding is new work and not a fault in what the card delivered;
- the correction chain is at its cap.

If the new card replaces the original, cancel the original. A verified card keeps its exclusive paths
reserved until it is cancelled, merged or superseded, and a replacement that touches them waits for
it.

## Send a review again

A review that Workcard runs itself is sent again without you, up to a limit. To send one again by hand:

```bash
work review-again 42
work review-again 42 --role independent
```

The card must be verified. Each dispatched review of the verified commit that has no verdict starts
again with no attempts used and no wait; one that is running is left alone. The next worker pass
starts it. The command records no verdict and takes no note, so it cannot tell the reviewer anything
new.

## Retry a blocked card

Read why it blocked first (`work why 42`, and the run's comment on the issue). Fix the card if the card
is the cause, then:

```bash
work retry 42
```

```text
back to ready; the next free worker starts a new generation
Next: work why 6 (where it stands)
```

`work retry` works on a blocked card, and on a verified card whose upstream commit changed (it is
rebuilt on the current one). It also clears what stopped automatic retries: the recorded check
failures, the count of tooling blocks in a row and a stop for repeated blocks. If you edited the card,
the answer ends with `NOT APPROVED: the card changed since approval`; run `work approve` for it.

## Cancel a card

```bash
work cancel 42 --reason "replaced by a new card"
```

```text
cancelled demo/ashen-marsh#5; its PR closes on the next pass, the branch is kept
```

- A cancelled card never satisfies a dependency, and its exclusive paths and groups are released.
- A card can be cancelled until it has delivered: not started, ready, running, verified or blocked.
  An accepted card can be cancelled only after the merge queue failed to merge it. Merged and done
  cards cannot.
- When open cards name it in `depends_on` or `after`, nothing is cancelled and they are listed:

  ```text
  not cancelled: 2 open card(s) depend on demo/ashen-marsh#2, and a cancelled card never satisfies a dependency: demo/ashen-marsh#3 Quest: The Drowned Lantern; demo/ashen-marsh#4 Quest: The Bog Witch. Run again with --drop-deps (remove demo/ashen-marsh#2 from their depends_on and re-approve them) or --keep (they wait until you edit them)
  ```

  Run it again with one of the two flags:

  | Flag | Effect on the cards that depend on it |
  |---|---|
  | `--drop-deps` | Removes the card from their `depends_on` and `after`, approves again the ones that were approved, and comments on each. |
  | `--keep` | Leaves them as they are. They do not start until you edit them. |

## Release a stuck claim

When a card shows as running on a machine that is gone, drop the claim without waiting for it to
expire:

```bash
work release 42
```

```text
released demo/ashen-marsh#6 and set it back to fm:ready
```

The card goes back to ready and the next free worker starts a new generation. If the old run is
still alive, it has lost the card: its result is kept as stale and changes nothing. Use it only on a
card that is running.

## Mark a card landed by an outside pull request

When a pull request you reviewed outside Workcard landed a card's work:

```bash
work land 42 --pr 318 --note "Done in a pairing session"
```

`--pr` takes a number or a URL. Workcard asks GitHub and refuses unless all of these hold:

- the pull request is in the card's configured code repo;
- it is merged into that repo's base branch;
- it names the card: `acme/game#42` or `#42` in its title, body or a commit message, or `42` as a
  separate part of its head branch (`claude/card-42`). `--force-unrelated` skips this check.

Then the card is marked merged, so the cards that depend on it can start, the issue gets a comment
with the pull request and is closed. This works from any state that has not delivered, so a card held
for an outside session does not need cancelling first. A worker that still runs the card loses it.

## Who may do what

Without people configured (no `[teams.<id>] owners` and no `[studio] coordinators` in `team.toml`):

- `work accept` and a pull request approval need a login in the top-level `reviewers` list.
- Every other command on this page works for anyone at a machine.

With people configured ([Set up a team of people](set-up-a-team-of-people.md)):

| Command | Director | Coordinator | Owner of the card's team |
|---|---|---|---|
| `work accept`, a pull request approval, `work land` | yes | no | yes |
| `work retry`, `work cancel`, `work release`, `work review-again`, `work approve` | yes | yes | yes |

- `work review` and `work correct` check no role: anyone whose GitHub login Workcard can read may run
  them.
- A card that belongs to no team: the director and coordinators release it, only the director accepts
  it.
- Without `[studio] director`, the logins in `reviewers` count as directors.
- `work whoami` prints who Workcard thinks you are and what you may do. `work accept` always uses the
  login `gh` reports, never the `WORKCARD_USER` variable.

In a [studio](set-up-a-studio.md), a team's lead also accepts verified cards within the team's risk
level, with no command from you.

## See also

- [Reviews and corrections](../explanation/reviews-and-corrections.md): the round, the caps, the review bar
- [Approve a milestone](approve-a-milestone.md): one approval, a build to try, feedback
- [Command reference](../reference/cli.md): every flag
- [States](../reference/states.md): card states, verdicts and block causes
- [Troubleshoot](troubleshoot.md): why a card is not moving

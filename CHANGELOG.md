# Changelog

Notable changes for people who run Workcard. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Workcard has no tagged releases yet: the version is `0.2.<commits on main>` (see `workcard/version.py`).
Until 2026-11-28 changes were described in dated [release notes](docs/releases/README.md).

## Unreleased

### Added
- `work studio apply --preset solo`: for one person and a `team.toml` without teams. Adds one team for every card, with
  another agent than the builder as its reviewer. `trial = true` on a team (on in this preset, off otherwise): the lead
  reviews as usual and accepts nothing; Workcard records what it would have accepted, and `work stats --reviews` sets
  that beside what you decided. A card whose scope is the whole repository now belongs to the team whose `paths` has
  `**`; before, it belonged to none. See "Work alone with a reviewing agent".
- Checks, generate steps, jobs and the build agent can read the card they work for from their environment:
  `WORKCARD_CARD`, `WORKCARD_NUMBER`, `WORKCARD_REPO`, `WORKCARD_BRANCH`, `WORKCARD_GENERATION`, `WORKCARD_RUN_ID`,
  `WORKCARD_BASE_SHA`, `WORKCARD_TESTED_SHA` and `WORKCARD_RUN_DIR`. The merge queue sets the card, the repo and the
  merged commit only. See "The card's context" in the environment variable reference. (#3)
- What an agent card's checks leave in the run's artifacts folder (`$WORKCARD_RUN_DIR/artifacts/`) is published with
  the result, as a job's files already were: linked in the issue comment, the pull request and the evidence record.
  The worker empties the folder before it verifies, so every file is of the tested commit. `[artifacts] max_mb` and
  `max_run_mb` limit what a run publishes, and `[artifacts] keep_days` removes the stored files of finished cards
  (also `work gc`). See "Publish what a check produces" in "Write a card". (#2)
- `work ask`: a build agent ends its run on a question only a person can answer, instead of guessing. Nothing is
  verified, the card is blocked on the question (label `fm:question`, notice `question`), and nobody but a person
  answers: `work answer <card> --option N` or `work answer <card> "<answer>"` puts the question and the answer into
  the card's notes and sends it back to ready. `[cards] max_questions` (default 3) limits the questions per card.
  MCP tool `foreman_ask`. See "Answer a question from an agent". (#5)
- `work plan --from <issue> [--into <repo>]` plans from a plain issue and keeps it as the source: the issue is never
  edited, a new epic is filed with the issue's text and its author's comments in its notes (new card field `source`),
  a source is planned once (`--again` to repeat), and the source is told when the plan is filed and when the work is
  done or cancelled (`[cards] source_comment`). `/work-breakdown` and `foreman_plan_context` take a plain issue the
  same way. See "Plan from a plain issue" in "Plan and approve work". (#8)
- `work setup` says in a new `team.toml` which files agents may never edit: the scenes, prefabs and art of a Unity
  project when it finds one in the checkout it runs in, and `[defaults] forbid = []` otherwise, with the Unity list
  and a `targets` line for the detected package manager as commented examples. `--kind unity|other` decides it on the
  command line. The built-in default and existing `team.toml` files do not change. The docs gained a web card and a
  web recipe to copy. (#7)
- `[defaults] checks`: checks the team requires of every agent card that touches matching paths. An entry is a check
  plus `when` globs; the worker adds it to the card's own checks when the commit being verified changes a matching
  file, in the card's run and in the merge queue. `work task lint` and `work approve` list the ones that match a
  card's scope. See "Require a check of every card that touches some paths" in "Write a card". (#4)
- `[defaults] prove_tests` (off unless set; `prove_tests` on a card wins): after a card verifies, the worker runs its
  tests once more against the code as it was before the card. Tests that pass either way guard nothing that can be
  shown: the change is then at least medium risk and the reviewers are asked why. It never blocks a card.
  `[defaults] test_files` says which files are tests. See "Do the new tests fail without the change" in
  "Verification".
- `work do "<what you want>"`: an agent reads the repository and drafts one card, the command shows all of it, and
  you answer `y`, `n` or what to change. A yes files and approves it. See "File the card" in "Write a card".
- **Request changes** on a card's pull request files the correction, with the review's text and line comments, approved
  by the reviewer who asked. On a pull request your own account opened, where GitHub does not offer it, a comment
  review that starts with `/changes` does the same. See "Ask for changes on the pull request" in "Review and accept".
- `setup` under `[[repos]]`: commands that install what a fresh checkout needs (`setup = ["npm ci"]`), run before the
  agent starts, in a reviewer's checkout and in the merge queue's clone. A failure is a tooling block: no agent is
  started and no attempt is used. `work setup` writes it for a repo whose lock file it finds. Existing `team.toml`
  files do not change. See "Install dependencies in every checkout" in "Write a card".

### Changed
- **A run that changes a file its card's own `scope.forbid` names is now blocked**, whatever its checks say. It used to
  get a warning and verify, so a card could not keep its builder from loosening the tests it had to pass. Cards that
  list files there which the work has to touch need an edit. See "Lock the tests a card must pass" in "Write a card".
- A code repo's own files for Workcard live in `.workcard/`: `recipes/*.yml`, `director.md`, and for the Unity package
  `validation.json`. They used to live in `.foreman/`, which is also the folder every run works in and which a
  worker's clone ignores, so a card could not add a recipe. The old place is still read when the new one has none;
  `work doctor` names a repo that has not moved them (`git mv .foreman/recipes .workcard/recipes`). (#6)
- Only what a run itself puts into `.foreman/` is exempt from the scope rules. An edit to a file the repository tracks
  there, such as `.foreman/director.md`, now gets the scope warning of any other file, and makes a review that
  changed it void. (#6)
- A child a plan files gets its parent's code repo (`repo`) when it names none. A plan for cards kept in a repo of
  their own used to file children whose code repo was the cards repo. (#8)
- `AGENTS.md` and the skill tell an agent it is inside a run when `WORKCARD_RUN_DIR` is set, not when a `.foreman/`
  folder exists. Run `work integrate repo` again to update a repo's `AGENTS.md`. (#6)

### Fixed
- More places misread a file with a letter such as `å` in its name. Its deletion did not count toward the risk limit
  `max_deletes`. An out-of-scope change the agent did not make was reported as reverted and was not. A merge fix got a
  garbled path in its scope. A check's `report` with such a name made the run's evidence invalid.
- Required team checks (`[defaults] checks`) and generate steps with `when` could be skipped. The merge queue did not see
  the folder a moved file had left, and neither the queue nor a card's own run matched a file with a letter such as `å`
  in its name. Some cards now run checks they skipped before.
- The check for files the team forbids (`[defaults] forbid`) missed a file moved or renamed to a path no pattern
  matches, and any file with a letter such as `å` in its name. Both now block the card, unless `allow_binary` lists the
  path the file had.
- A reconcile pass no longer puts an old label back on a card another machine has just moved on. It read every record
  when it started and wrote the labels when it ended, so a card verified by another machine in between got
  `fm:claimed` written over `fm:verified` until the next pass. The state is now read again before a label is written.

## 0.2 (2026-12-16): the first public version

Workcard is now public at `SteffenVetrhus/workcard`. It was developed in a private repository under the name
Foreman; this section lists what changed since the last dated release note.

### Added
- `work approve` prints, for each card it releases, the commands the card lets a worker run and the paths an agent
  may change. `work approve <n> --show` prints it without releasing anything.
- `[adapters.<name>] effort` sets how hard a vendor's model works: `--effort` for Claude Code, `model_reasoning_effort`
  for Codex. A value written in `args` wins. (#128)
- `work stats --reviews`: per review role and risk tier, the commits reviewed, the defects found, how many of those no
  other role found, and what the reviews cost. (#128)
- `[reviews.<role>] min_tier` leaves a required review out below a risk tier; acceptance and ordered roles do not wait
  for it. Not allowed on `[reviews.lead]`. (#131)
- A warning to an agent that repeats the same tool call with nothing changed. (#129)
- `[flow]` settings to finish work before starting new work: a job limit and one pull request per job. Off by
  default. (#126)
- Merge queue settings that run the tests a merge affects and let a card update tests it makes stale. Off by
  default. (#127)
- `work gc` frees disk now, with `--dry-run`; finished worktrees are collected; faster task pages. (#118, #119)
- A person's own cards can be marked done, and show how long they have waited. (#120)
- Dashboard: an offline marker in wall mode and full screen. (#121)
- `tools/status_snapshot.py`: a snapshot of a team's state from a control repository checkout. (#114)
- Development: a Makefile (`make help`), ruff lint, GitHub Actions CI on Linux, Windows and macOS, a wheel smoke
  test, issue and pull request templates, package metadata and a `py.typed` marker. (#132, this change)

### Changed
- The repository is `SteffenVetrhus/workcard`, and its history starts at this version. Version numbers are
  `0.2.<commits on main>`, so the first one is 0.2.1.
- Development: `workcard/worker.py` (6,200 lines) is now the `workcard/worker/` package, one module per area of
  work, with the code moved unchanged. `from workcard.worker import ...` works as before. See
  [Architecture](docs/explanation/architecture.md).
- Budgets are calibrated per vendor, model and effort, from each vendor's latest setup only. Results now record the
  model and effort. Until a size has 5 passing runs on the new setup, its default budget applies. (#128)
- Agent briefs no longer tell the model how to reason or use all-caps emphasis. (#128)
- Review sessions record the commit they reviewed, so their cost can be matched to a risk tier. (#128)
- Allowed binary files count as medium risk only while some required role still reviews medium-risk work. (#131)

### Security
- An agent inside a run could act as a person. Claude's allow rule was every `work` command, and no command looked
  where it ran, so an agent could file a card with any check through `work task new` (filed, approved and run by a
  worker), or run `work approve` or `work accept`. The rule now names only the commands a run reports with, and
  inside a run `work` and the MCP server refuse every other command and tool.
- What acts on a card after its approval reads the approved text, which the control repo now keeps, and not the
  issue as it reads on GitHub. Before, the merge queue ran an accepted card's generate steps and checks from the
  issue, a correction copied the checks from the issue and was approved, and a backfilled review took its brief and
  allowed commands from it, so whoever could edit issues in the code repo could run commands on a worker.
- A card that Workcard files or rewrites (a correction, a merge fix, a lead's amendment, a scheduled card,
  `work task new`) is approved only when the issue still holds what was written. An edit that landed in between was
  approved in Workcard's name.
- `work approve` approved again every edited card under the card it was given, without showing one. It now prints
  each change and asks; without a terminal it needs `--yes`. The `foreman_approve` tool takes `reapprove_edited`.
- A card block inside an HTML comment, which GitHub does not show, was read as the card when it stood before the
  visible one. It is passed over.
- A review, triage or director session could read a result file an earlier agent left behind a link in its run
  folder. The folder is made new before each session, or the session does not start.
- The dashboard gave its page, action token included, to anything on the machine that asked for it, so any local
  process or other account could accept, cancel or approve as you. The page with the buttons now goes only to the
  browser that opened the link `work dashboard` prints (it carries a key, new at every start).
- A lead's or the automatic director's replacement for a check is now one command that fetches nothing from outside
  the repository; a leading `cd <folder> &&` is allowed. Any command was taken, approved and run. Replacements that
  prove nothing (`git --version`, `test 1 = 1`, `cd .`) are refused, and no longer count as a real check for risk.
- The automatic director releases a proposed card only when one of the team's people, or the machine's own account,
  opened it. Who filed it was never looked at.
- A review, a lead's review and a triage read the review bar, the role's procedure and the team's skills as
  committed on the base branch. They were read from the commit under review, which could rewrite them.
- With people configured, `work correct`, `work review`, `work rule add|remove`, `work feedback`, `work pause --all`,
  `work doctor --clear-suspect`, `work recipe new` with `--approve` and `work setup --repo` now follow the people rules;
  they asked nobody.
- A machine on the offline file queue, where your name is what `WORKCARD_USER` says, no longer accepts a card whose
  pull request is on GitHub.
- `work update` and the automatic update install the commit they resolved, not the source's branch as it stands when
  the installer runs.
- A run file an agent replaced by a link (`checkpoint.md`, `notes.md`) is no longer copied into the control repo or
  posted to the issue, and those files are size-limited and redacted.
- A defect review recorded while `work accept` is making the tag is no longer accepted over unseen.
- `work events --exec` on Windows ran part of a card's title as a command when the title held `&` and the like. Values
  are now made safe for cmd.exe there; the exact text is in `WORKCARD_EVENT_TITLE` and its siblings on every system.
- A glob that starts with `**/`, or has `/**/` in it, now also matches with no folder there: `high_risk =
  ["**/Migrations/**"]` did not cover `Migrations/001.sql` at the top of the repository.
- An open issue that says `fixes: N` in its text but is not on the board (no `fm:` label) no longer holds card N's
  merge or counts as its correction. Anyone who may open an issue could write that text.
- An issue whose card block is nested thousands of levels deep stopped every worker's pass. It is now an invalid
  card like any other, and only that card is left out.

### Fixed
- The merge queue's lease is renewed while a merge or a full check runs. It lasted 30 minutes and was renewed only
  between merges, so a second machine could take it in the middle of a long check and both filed fix cards.
- Under a protected base branch the merge queue merges the pull request only when the base is still the commit its
  checks ran on; when the base moved, it merges and checks again.
- A check that commits during the merged-result checks fails the merge: what would be pushed was not checked.
- A conflicted file with a space in its name is one file in the fix card's scope, not two wrong ones.
- A transaction on the control repo no longer pushes whatever lies in the clone under its own commit message. An
  uncommitted edit is kept as a commit of its own (and left out when team.toml would not parse), and a file git
  does not know is removed, also when nothing new had arrived from origin.
- `work accept` failed on a machine for every card once any tag had moved in the code repo, and a tag left by an
  acceptance that was refused blocked the next one. A listed reviewer whose login differs in case is accepted.
- Three backticks inside a card's text (a reviewer's note with a code sample, copied into a correction) cut the card
  off there: the correction was filed and approved and never parsed. The card block now ends at a fence that starts
  a line.
- `work approve` never returned, and `work tree` crashed, for cards that name themselves or each other as parent.
- A failed label removal on issue 404, 1404 and the like was taken for "already removed" and ignored.
- `work worker` on Python 3.11: a module used syntax only Python 3.12 accepts. (#132)
- A stale issue-list cache: the worker judges live card text, cache saves are merge-safe, and a lagging listing is
  probed again. (#124)
- The two `work update` tests on Windows. (#130)

### Upgrade notes
- A machine installed from the earlier private repository: set `[update] source` in team.toml to
  `"workcard[managed] @ git+https://github.com/SteffenVetrhus/workcard"` (or your own extras), then run
  `work update` on each machine. That first update cannot roll back by itself: the commit it would go back to is
  not in the new repository. If it fails, install again by hand with the same address.
- Open the dashboard with the link `work dashboard` prints. A bookmark of the plain address shows the board without
  buttons.
- `work approve` in a script no longer approves an edited card again by itself: it prints the change and exits 1.
  Add `--yes` where that is intended.
- Approvals recorded before this version hold no text. They keep working while the issue is unchanged. A card that
  already ran and whose issue was edited since is not merged, reviewed or corrected automatically until its text is
  approved again, or the approved text is put back.
- Update every worker together: an older worker records approvals without the text.
- An agent, a check or a job that started a `work` command other than `budget`, `checkpoint`, `note`, `done`,
  `verdict`, `triage`, `director`, `measure` or `unity test` from inside a run is now refused. Move such a step out
  of the card, or run it as a person.
- Update every worker together: a worker on an older version records runs without a model, which mixes old and new
  setups in budget calibration.
- Run `work integrate repo` (and reinstall the app integrations) to refresh the protocol text in code repositories'
  `AGENTS.md` and `CLAUDE.md` and in the skill.

# Coordinate parallel work

After this page you can keep cards that run at the same time from changing the same things, hold
files for your own work, send a card to a chosen machine, and hold every card to a decision you made
once.

## Pick the tool

| You want | Use | Set by |
|---|---|---|
| Two cards never to edit the same files at once | [Scope overlap](#scope-overlap) | Workcard, from `scope.paths` |
| A file that does not merge, such as a scene, kept free until the card is merged | [`exclusive`](#reserve-files-until-the-card-is-merged) | the card |
| Cards with different files that must still run one at a time | [`groups`](#run-one-card-of-a-group-at-a-time) | the card |
| A file held while you edit it yourself | [`work lock`](#hold-a-file-while-you-work-on-it) | you |
| A card to run only on named machines | [`work pin`](#run-a-card-on-chosen-machines) | you |
| Every unfinished card held to one decision | [Standing rule](#hold-every-card-to-a-decision) | you |
| Cards to share a fixed quantity, such as a triangle count | [Shared budget](#share-a-quantity-between-cards) | `team.toml` and the card |

Scopes, exclusive paths, groups, locks and shared budgets are checked when a worker claims a card,
in one change to the control repo, so they hold on every machine. A card that cannot start stays
ready and is tried again; `work why <n>` names what it waits for.

## Scope overlap

Two agent cards in one code repo do not run at the same time when their `scope.paths` can match the
same file. You set nothing: write narrow scopes. The reservation lasts only while a card runs.

Workcard compares the fixed part of each glob, the text before its first wildcard:

| Scopes | Overlap |
|---|---|
| `server/src/**` and `server/src/Game.Sim/**` | yes |
| `UI/**` and `UIKit/**` | no: folders are compared whole |
| `Art/**/*.png` and `Art/**/*.md` | no: different file extensions |
| `docs/handoff/741-*` and `docs/handoff/rock-3-*` | no: the file names start differently |
| `**` and anything | yes |

- Paths listed in `[defaults] derived` in `team.toml` reserve nothing.
- A job card reserves only its `exclusive` paths.
- `parallel_safe: false` on a card keeps every other agent card in the repo from running while it
  runs. Prefer one of the tools below.

`work doctor` warns when every ready card overlaps on one wide glob, because then only one of them can
run at a time: narrow the scopes to the files each card changes.

## Reserve files until the card is merged

`exclusive` on a card holds paths from the claim until the card is merged, done, cancelled or
superseded. In between, no other card in the repo starts if its exclusive paths overlap them, and no
agent card if its scope does.

```yaml
scope:
  paths: ["Assets/Scenes/Marsh.unity", "Assets/Tests/Marsh/FogVolumeTests.cs"]
exclusive: ["Assets/Scenes/Marsh.unity"]
allow_binary: ["Assets/Scenes/Marsh.unity"]
```

Use it for files where a second change would throw the first away: a scene, a lightmap bake, a
binary asset.

## Run one card of a group at a time

`groups` on a card names coordination groups. Only one card of a group is active at a time, on all
machines and across all repos, from the claim until the card is merged, done, cancelled or
superseded.

```yaml
groups: [content-generator]
```

Use it when cards touch different files and still collide: they run the same generator, or change
one schema. Cards of a group marked shared in `team.toml` may run together:

```toml
[groups.ui-copy]
shared = true
```

## What a waiting card still holds

A card that is not running can still hold files and groups, and a ready card then waits behind it.

| The holder is | Exclusive paths | Groups | Share of a shared budget |
|---|---|---|---|
| claimed (running) | held | held | held |
| verified | held | held | held |
| verified, and waiting for a person (see below) | held | free | held |
| accepted, not merged yet | held | held | held |
| accepted, and its merge needs a person | held | free | held |
| blocked | free | free | held |
| merged, done, cancelled or superseded | free | free | free |

A verified card counts as waiting for a person when a required review used up its attempts and was
not sent again, or when it belongs to a studio team whose lead may not accept its risk. A verified
card that no studio team owns keeps its groups until it is accepted and merged, or cancelled.

A correction never waits for the card it corrects. A new card that replaces an abandoned one does
wait, so cancel the abandoned card first. Cancelling releases everything it holds.

```bash
work cancel 42
```

When open cards depend on the cancelled card, `work cancel` lists them and asks for `--drop-deps` or
`--keep`.

What `work why <n>` prints for each kind of wait:

| Line | It ends when |
|---|---|
| `scope overlaps acme/game#42, running on WIN-2 until ...` | that run ends |
| `acme/game#42 (verified) holds exclusive paths ... that this card's scope overlaps` | #42 is merged or cancelled |
| `group content-generator is held by acme/game#42 (verified)` | #42 is merged, cancelled, or waits for a person |
| `locked by alice@WIN-1: Assets/Scenes/Marsh.unity (work unlock)` | the lock is released or expires |
| `budget triangles: 140,000 of 150,000 triangles reserved by live tasks; this card needs 12,000` | a holder is merged, done or cancelled |

## Hold a file while you work on it

1. Lock the file or glob before you open it in your editor. The lock lasts 4 hours unless you say
   otherwise.

   ```bash
   work lock Assets/Scenes/Marsh.unity --for 4h --reason "lighting pass"
   ```

   ```text
   locked Assets/Scenes/Marsh.unity until 2026-11-28T15:08:31+00:00
   ```

   `--for` takes minutes, hours or days: `30m`, `4h`, `2d`. With several repos configured, add
   `--repo acme/game`. The lock is refused when another person's lock overlaps it, or when a running
   card works there:
   `acme/game#42 is working there right now (on WIN-2); try again when it finishes`.

2. Work. A card whose scope or exclusive paths overlap the lock waits, on every machine:

   ```bash
   work why 8
   ```

   ```text
   #8  Marsh fog volumes
     next move: nobody yet: it cannot start: locked by alice@WIN-1: Assets/Scenes/Marsh.unity (work unlock)
     x locked by alice@WIN-1: Assets/Scenes/Marsh.unity (work unlock)
     label fm:ready, control state not started

   Next: work status (the machines)
   ```

3. See who holds what. Here a second lock is held as well.

   ```bash
   work locks
   ```

   ```text
   2 lock(s) held
     Assets/Scenes/BogWitchArena/**  alice@WIN-1  until Mon 30 Nov 11:08
     Assets/Scenes/Marsh.unity       alice@WIN-1  until 15:08             lighting pass

   Next: work unlock <pattern> (your own locks)
   ```

4. Release the lock when you have committed your work. Name the pattern exactly as you locked it, or
   name none to release all your locks in the repo.

   ```bash
   work unlock Assets/Scenes/Marsh.unity
   ```

   ```text
   unlocked: Assets/Scenes/Marsh.unity
   ```

A lock belongs to the user account and machine that took it, shown as `alice@WIN-1`. `work unlock`
releases only locks of that same account on that same machine; from anywhere else it answers
`nothing of yours was locked there`. A lock you cannot reach ends by itself at the time `work locks`
shows. Locking the same pattern again sets a new end time.

## Run a card on chosen machines

`work pin` restricts a card to machines by name without editing the card, so the card's text and its
approval stay as they are. It is the cheap way to move a card: for example off a machine where its
checks fail.

```bash
work pin 3 --host WIN-2
```

```text
acme/game#3 pinned to WIN-2; the card's text and its approval are unchanged
...
```

- Repeat `--host` for several machines. A name may be a glob, such as `LINUX-*`.
- The pin replaces the card's own `requires.host` while it is set.
- If no worker reports under that name, `work pin` warns and the card waits until one does.
- If the card is running, the pin applies from its next claim.
- A closed, merged, done or cancelled card cannot be pinned.
- With people configured, whoever may approve the card may pin it.

Remove the pin:

```bash
work pin 3 --clear
```

```text
acme/game#3 unpinned (was WIN-2); the card's text and its approval are unchanged
```

`work why <n>` shows a pin, who set it and when. Writing `requires.host` into the card has the same
effect on matching, but it is an edit: the card then needs
[approval again](plan-and-approve-work.md#approve-again-after-an-edit).

## Hold every card to a decision

A [standing rule](../reference/glossary.md) reaches the runs and reviews of every unfinished card
without anyone editing a card.

1. Add the rule. `--paths` limits it to cards whose scope overlaps those globs, and `--team` to
   cards of those teams.

   ```bash
   work rule add "Tiling joints must not show" --paths "Assets/Environment/**"
   ```

   ```text
   standing rule fde52bcb added: every run and review of a card it reaches is held to it
   it reaches 1 unfinished card(s); each got a comment
   ```

   Each card it reaches gets a comment on its issue. `--quiet` leaves the comments out.

2. List the rules, with their ids. Here two more rules were added.

   ```bash
   work rule list
   ```

   ```text
   fde52bcb  Tiling joints must not show  paths=Assets/Environment/**  (standing.json, alice)
   93980725  Quest text addresses the player as you, never as the hero  teams=content  (standing.json, alice)
   76bd888f  No new package references without a card that names them  (standing.json, alice)
   ```

3. Remove a rule by its id.

   ```bash
   work rule remove fde52bcb
   ```

   ```text
   removed
   ```

A rule is added to the brief of every run and of every review of a card it reaches, from the next
run on every machine. A card that was verified before the rule existed is reviewed against it, and a
change that breaks the rule is a defect.

Rules added with `work rule add` are stored in `standing.json` in the control repo. A rule can also
live in `team.toml`; remove that kind by editing the file.

```toml
[[standing]]
text = "Tiling joints must not show"
paths = ["Assets/Environment/**"]

[[standing]]
text = "Quest text addresses the player as you, never as the hero"
teams = ["content"]
```

## Share a quantity between cards

A shared budget is a total that cards reserve parts of, so that parallel cards cannot each assume
all of it.

1. Define the budget in `team.toml`. `unit` is only used in messages. The short form `[budgets]`
   with `triangles = 150000` sets the total alone.

   ```toml
   [budgets.triangles]
   total = 150000
   unit = "triangles"
   ```

2. Declare each card's share on the card.

   ```yaml
   reserves: {triangles: 12000}
   ```

The share is reserved when the card is claimed and held until the card is merged, done, cancelled or
superseded. A blocked card keeps its share. A card that does not fit waits, and `work why <n>` names
the budget. A correction does not count the share of the card it corrects. `work status --full` prints
a `BUDGETS` line with what is reserved of each total.

## See also

- [Write a card](write-a-card.md)
- [How a worker chooses a card](../explanation/scheduling.md)
- [Unity projects](unity-projects.md)
- [Troubleshoot](troubleshoot.md)
- [Configuration reference](../reference/configuration.md)

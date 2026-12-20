# Set milestones, file work from recipes and schedule nightly cards

After this page you can give work a due date, a freeze date and a priority, file a whole tree of cards
from a [recipe](../reference/glossary.md) without spending planning tokens, and have Workcard file a
card every night.

## Before you start

- A machine is set up and the repo is configured ([Add a machine](add-a-machine.md)).
- You may edit `team.toml` in the control repo (`work team edit`).

## Declare milestones and priorities

1. Add one `[[milestones]]` table per milestone to `team.toml`:

   ```toml
   [[milestones]]
   name = "Vertical slice"
   due = 2026-12-15
   freeze = 2026-12-08
   ```

   `due` and `freeze` are optional. Running workers and the dashboard pick the change up without a
   restart.

2. Put the milestone and a priority in each card's YAML:

   ```yaml
   milestone: Vertical slice
   priority: P1
   ```

   `priority` is `P0`, `P1`, `P2` or `P3`. A card with none counts as `P2`. When a plan or a recipe
   files children under a parent card, a child takes the parent's milestone and priority where it
   names none of its own.

3. Know what the freeze does. From the freeze date on (the date itself included), workers start a card
   of that milestone only if it is `P0` or has `hotfix: true` in its YAML. Every other card of the
   milestone stays ready, and `work status --board` lists it like this:

   ```text
   WAITING FOR YOU (1)
     #8  S  Nightly build (StandaloneLinux64) 2026-11-28  will not start: milestone 'Vertical slice' is frozen (only P0 or hotfix cards run)
   ```

   The worker reads the milestone from the card's own YAML for this.

4. Check cost and forecast:

   ```bash
   work stats --by milestone
   ```

   ```text
   ...
   forecast (capacity 1 agent slot(s), 8 h/day):
     Vertical slice               0/1 done  due 2026-12-15  p50 2026-11-29  p85 2026-11-29  on track
     (no milestone)               3/6 done  due -           p50 2026-11-29  p85 2026-11-29  no date
   ```

   `work stats --by feature` lists cost per top-level feature instead.

How Workcard uses these fields:

| Topic | Rule |
|---|---|
| Start order | Among ready cards, a worker tries the highest priority first, then the card the most unfinished cards wait on, then the lowest issue number. |
| Forecast | A simulation over how long past passing runs of each size took, divided by the agent slots that are up and `[forecast] hours_per_day` in `team.toml` (default 8). A size with no past run uses 60% of its default minutes budget. |
| Status | `on track`: the p85 date is on or before `due`. `at risk`: only the p50 date is. `late`: neither. `no date`: no `due`. `done`: it has cards and none is open. `empty`: it has no cards. |
| What counts | Size S and M cards with no children. Cancelled and superseded cards are left out. |
| Corrections | A [correction](../reference/glossary.md) that names no milestone counts under the milestone of the card it corrects, through a chain of corrections. Nothing is written to GitHub, and a [mandate](../reference/glossary.md) still covers only cards that carry the milestone themselves. |
| Finished milestones | The dashboard folds a `done` milestone into one collapsed "Finished (N)" line, with no forecast. |

### Lanes: milestone names that never finish

Name ongoing work, such as upkeep, as a lane at the top level of `team.toml`:

```toml
lanes = ["Upkeep"]
```

Cards use the name in `milestone` as usual. A lane shows its open cards and counts, and never a
percentage, a due date, a forecast, a burn-up line or a finished state. This `lanes` key is not the
`lanes` of a `[teams.<id>]` table, which lists issue labels.

## File repeatable work from a recipe

1. List the recipes:

   ```bash
   work recipe list
   ```

   ```text
     creature         A creature - art by a person, then stats, AI behaviour and a spawn-table entry by agents.
                      --name --zone --data_root? --tests_root?   [built-in]
     nightly-build    Build the player for one platform and gate on build size and errors. Usually run from a schedule.
                      --target? --max_build_mb?   [built-in]
     playtest-bot     Run a PlayMode route through a zone and gate on frame time, memory, failed tests and log errors.
                      --zone --frame_budget_ms? --memory_budget_mb?   [built-in]
     quest            A quest end to end - data asset with objectives and rewards, dialogue, and a playtest in its zone.
                      --name --zone --giver? --data_root? --tests_root?   [built-in]
     ui-screen        A UI Toolkit screen - presenter logic with tests, layout and styles, localised strings.
                      --name --data_root? --tests_root?   [built-in]
     zone             A new zone - validators first, a person's blockout, spawn tables, quests to plan, lighting bake and a performance playtest.
                      --name --levels? --frame_budget_ms? --data_root? --tests_root?   [built-in]
   ```

   A `?` marks an optional parameter. The bracket says where the recipe comes from.
   `work recipe show <name>` prints one recipe's parameters, defaults and help as JSON.

2. File one. Parameters are `--<name> <value>`:

   ```bash
   work recipe new nightly-build --target StandaloneLinux64 --milestone "Vertical slice" --priority P1
   ```

   ```text
   filed demo/ashen-marsh#8 (proposed)
   review it, then: work approve demo/ashen-marsh#8
   ```

   The cards are filed [proposed](../reference/states.md). A recipe with children files the whole
   tree, with checks, scopes and dependencies:

   ```bash
   work recipe new quest --name "The Drowned Lantern" --zone "Ashen Marsh"
   ```

   Workcard checks the whole tree first and files nothing unless every card is valid.

   | Flag | Effect |
   |---|---|
   | `--milestone <name>`, `--priority <P0-P3>` | Set on the top card; children inherit them. |
   | `--approve` | Approve what was filed at once, so workers start it without `work approve`. |
   | `--repo <owner/name>` | Needed when several repos are configured. |

   A missing or unknown parameter stops the command, for example
   `recipe not filed: recipe quest needs: --zone`.

3. Adapt a recipe to your project. The built-in recipes are starters for a Unity project: their paths
   default to `Assets/Game` (`--data_root`) and `Assets/Tests` (`--tests_root`), and their checks call
   `work unity test`. In a repo without an `Assets/` folder they are filed with the warning
   `the card creates a new top-level folder`. To change more than the two roots, copy
   `workcard/templates/recipes/<name>.yml` from the Workcard repository to `.workcard/recipes/` in your
   repo and edit its paths and checks. A recipe in the repo replaces a built-in one of the same name.

   Workcard looks for recipes in three places, and a later one wins on a name clash:

   1. the built-in recipes;
   2. `.workcard/recipes/` on the base branch, as the worker's clone of the repo last fetched it
      (`repos/<owner>__<repo>/` in the Workcard home), when the repo is known;
   3. `.workcard/recipes/` in the git checkout you run `work` from.

   In 2 and 3, a repo that still keeps its recipes in `.foreman/recipes/` is read from there while
   `.workcard/recipes/` holds none. Move them when you can (`git mv .foreman/recipes .workcard/recipes`):
   `.foreman/` is also the folder every run works in, and a card cannot add a recipe to it.

   A repo that is not a Unity project writes its own recipes the same way. This one, saved as
   `.workcard/recipes/screen.yml` in a pnpm monorepo, files a page of a web app as a view with its
   unit test and then a browser test against a built app. Change the paths and the checks to your
   repo's:

   ```yaml
   name: screen
   description: A page of the web app - the view with its unit test, then a browser test of the flow.
   params:
     name: {required: true, help: "Screen name, e.g. Order History"}
     app: {default: "apps/web"}
   parent:
     title: "Screen: {name}"
     goal: "A signed-in customer can open and use the {name} screen"
     size: L
   children:
     - title: "{name}: view and unit test"
       goal: "The {name_pascal} view shows its data, covered by a unit test"
       size: S
       scope: {paths: ["{app}/src/screens/{name_slug}/**"]}
       acceptance: ["pnpm --filter @app/web test {name_slug}"]
     - title: "{name}: browser test"
       goal: "A browser test opens the {name} screen, uses it and passes against a built app"
       size: M
       depends_on_local: [0]
       scope: {paths: ["{app}/e2e/{name_slug}.spec.ts"]}
       acceptance:
         - "pnpm --filter @app/web build"
         - "pnpm exec playwright test {app}/e2e/{name_slug}.spec.ts"
   ```

   ```bash
   work recipe new screen --name "Order History"
   ```

   The worker fetches its clone when it starts a run, so a recipe merged to the base branch is found
   from then on. To use one sooner, or on a machine with no worker, run `work recipe new` from an
   up-to-date checkout of your own.

In Claude Code and Codex the `/work-recipe` command does the same
([Use Workcard from Claude Code and Codex](use-from-claude-code-and-codex.md)). The recipe file format
and each built-in recipe are in [Recipes and job runners](../reference/recipes-and-runners.md).

## Schedule a nightly card

1. Add a `[[schedules]]` table to `team.toml`:

   ```toml
   [[schedules]]
   name = "nightly"
   at = "02:00"
   days = "weekdays"
   recipe = "nightly-build"
   params = { target = "StandaloneWindows64" }
   ```

2. Wait for the time. The first worker whose local clock passes `at` on a matching day files the
   card, and writes a marker in the control repo so that no other worker files it again that day. The
   card is approved as it is filed, because the schedule comes from the control repo. The worker log
   says `schedule nightly: filed <n>`.

| Key | Default | Meaning |
|---|---|---|
| `name` | `"schedule"` | Names the schedule and its once-a-day marker. Give every schedule its own name. |
| `at` | `"00:00"` | Local time of the worker, 24-hour `"HH:MM"` with a leading zero. |
| `days` | `"daily"` | `"daily"`, `"weekdays"`, `"weekends"`, or a list such as `"mon,wed,fri"`. |
| `repo` | the only configured repo | Required when several repos are configured. |
| `recipe` | none | The recipe to file. |
| `params` | none | The recipe's parameters, as a table. |
| `card` | none | Used when there is no `recipe`: one card as a table. |
| `title` | `"<name> <date>"` | Issue title of a `card` schedule. |

A schedule without a recipe carries the card itself:

```toml
[[schedules]]
name = "weekly-audit"
at = "06:30"
days = "mon"
title = "Weekly licence audit"

[schedules.card]
goal = "The licence list matches the installed packages"
acceptance = ["python tools/licence_audit.py --check"]
size = "S"
scope = { paths = ["docs/licences.md"] }
```

Three things to know:

- A scheduled recipe is looked up in the built-in recipes and on the base branch as the worker's
  clone of the repo last fetched it.
- `[cards] forbid_acceptance` is not applied to a scheduled recipe, so a nightly card may run the full
  test suite.
- The marker is written before the card is filed. If filing fails, the worker log says
  `schedule <name> failed: ...` and that day's card is not filed again.

## See also

- [Approve a milestone](approve-a-milestone.md)
- [Write a card](write-a-card.md)
- [Run Workcard on a Unity project](unity-projects.md)
- [Recipes and job runners](../reference/recipes-and-runners.md)
- [Configuration reference](../reference/configuration.md)

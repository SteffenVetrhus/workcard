# Work alone with a reviewing agent

After this page, an agent that did not build a change reviews it, and you can see what that agent would
have accepted before you let it accept anything.

## Before you start

- A machine runs a worker and has finished at least one card ([tutorial](../tutorial/3-first-card.md)).
- `team.toml` has no `[teams.*]` yet. If it has, skip step 1 and set `trial` on one of your teams:
  `work team set teams.<id>.trial true`. That team needs a `lead` and an `accept` level.

## 1. Apply the preset

```bash
work studio apply --preset solo
```

Workcard prints every change and asks before it saves. The preset adds one team, `solo`, that owns every
file:

| Setting | Value | What it does |
|---|---|---|
| `lead` | another agent than your builder | Reviews each low-risk result. |
| `accept` | `"low"` | The most the lead may accept, once the trial ends. |
| `trial` | `true` | The lead accepts nothing yet. |
| `require_reviews` | `["independent"]` | The same agent reviews medium and high risk, as advice. You accept those. |

The reviewer is the next vendor of another kind in `prefer`, run on your machine. With only one kind of
agent there, that agent reviews its own vendor's work in a new session, and Workcard says so. To use
another one, change `lead` and `[reviews.independent] vendor` with `work team edit`.

Each result now costs one review more.

## 2. Read the trial

When the lead would have accepted a result, Workcard says so on the card and leaves the card to you.
Accept it or ask for changes as before ([Review and accept](review-and-accept.md)). Then compare:

```bash
work stats --reviews
```

The last part lists what the lead would have accepted and what became of it:

```text
on trial: the Solo lead would have accepted 14 commit(s):
  low        11  you accepted
  low         1  you accepted, and a correction followed: acme/app#31
  low         1  a defect was found after the lead passed: acme/app#38
  low         1  waits for you: acme/app#44
  let it accept on its own: work team set teams.solo.trial false
```

Open the cards it names: those are where you and the lead may disagree. A line that only says you accepted
proves little if you accepted because the lead had passed it, so read those changes yourself during the trial.

## 3. End the trial

```bash
work team set teams.solo.trial false
```

The lead now accepts low-risk results, including verified ones that were waiting. Medium and high risk
still wait for you. Accepting does not merge: you do that, or the
[merge queue](enable-the-merge-queue.md) does if you turned it on.

To go back, set `trial` to `true` again.

## Related

- [Reviews and corrections](../explanation/reviews-and-corrections.md): what a review looks at.
- [Set up a studio](set-up-a-studio.md): several teams, risk limits and an automatic director.

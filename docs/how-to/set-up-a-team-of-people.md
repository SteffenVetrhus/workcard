# Set up a team of people

After this page, several people share one Workcard: each team's owners accept its verified cards by
hand, a coordinator keeps cards moving, and Workcard refuses a command from someone whose role does
not allow it.

This is the same Workcard with different settings, not a second mode. A studio where agent leads
accept work is described in [Set up a studio](set-up-a-studio.md).

## Before you start

- `team.toml` in the control repo has teams (`[teams.<id>]`). See
  [Set up a studio](set-up-a-studio.md), steps 1 and 2.
- Everyone has write access to the control repo and is logged in with `gh auth login` on their
  machine.
- You know each person's GitHub login.

## 1. Name the people

Add the people to `team.toml` with `work team edit`:

```toml
[studio]
director = "alice"                # one login or a list: signs off the rest, edits settings
coordinators = ["carol"]          # release, retry and cancel any card; accept none

[teams.engine]
owners = ["bob"]                  # the people who run this team: accept and release its cards
```

The people rules apply once at least one team has `owners` or `[studio] coordinators` is set. Until
then every command works for everyone, and nothing on this page refuses anything.

- A login is letters, digits and dashes, at most 39 characters. Anything else, and a login listed
  twice in one key, is refused when you save.
- Write each login exactly as GitHub shows it, including upper and lower case. The people rules
  compare logins without regard to case, but `work accept` matches the list exactly and answers
  `Alice is not a listed reviewer (...)` for `alice` written as `Alice`.
- Once the rules apply, only the director can save settings, so name the director in the same edit.

## 2. Choose who accepts: apply a preset

A preset sets the keys for one way of working. It writes ordinary `team.toml` keys and nothing else.

```bash
work studio preset list
```

```text
  game-studio    one owner directs; agent leads accept up to medium risk; an automatic director answers escalations
  kanban-team    a team of people: owners accept their team's work by hand, a coordinator releases; no agent accepts
  solo           one person: an agent reviews every result; a trial shows what it would accept before you let it
show one: work studio preset show <name>; use one: work studio apply --preset <name>
```

```bash
work studio preset show kanban-team
```

```text
# Preset "kanban-team": a team of people. A coordinator (the Scrum Master level) keeps the board moving, and each
# team's owners accept its finished work by hand. Agents still build, check and review; no agent accepts anything.
#
# Laid over team.toml with `work studio apply --preset kanban-team`: only the keys below change. Team ids, titles,
# missions, lanes, paths, skills and owners stay as they are. A preset never names people: add
#   [studio] coordinators = ["<login>"]
#   [teams.<id>] owners = ["<login>", ...]
# with `work team edit`. Until a team has owners, its cards wait for the director.
#
# Reviews stay on as advice: [reviews] roles and each team's require_reviews still run on every verified commit,
# and their verdicts are shown next to the card, but a person accepts it.

[preset]
summary = "a team of people: owners accept their team's work by hand, a coordinator releases; no agent accepts"
remove = ["director_agent", "director_fallback", "director_turns"]   # no automatic director

[studio]
lead_amends = 0                    # a lead never rewrites a card; the team's owners do

[team]                             # every existing team
accept = "none"                    # every verified card waits for a person
```

Apply it:

```bash
work studio apply --preset kanban-team
```

Workcard prints every change, then asks `Apply to team.toml in the control repo? [y/N]`. `--yes`
skips the question. In a demo sandbox with the teams Engine (owner `bob`) and Content (no owners):

```text
Preset kanban-team: a team of people: owners accept their team's work by hand, a coordinator releases; no agent accepts
Changes to team.toml:
  [studio] lead_amends: (not set) -> 0
  [teams.engine] accept: "medium" -> "none"
  [teams.content] accept: "high" -> "none"
warning: [teams.content] has no owners and its lead accepts nothing, so every one of its cards waits for the director; add owners = ["<login>"] if a person runs this team
still needed: owners = ["<login>", ...] on content (a preset never names people); until then their cards wait for the director
...
```

The `still needed` line comes before the question, for any preset, and names each team that has
neither owners nor a lead that accepts.

### What each preset changes

| | `kanban-team` | `game-studio` |
|---|---|---|
| `[studio] lead_amends` | set to `0` | set to `1` |
| `[studio] director_agent` | removed | set to `"claude"` only if not set |
| `[studio] director_turns` | removed | set to `2` only if not set |
| `[studio] director_fallback` | removed | not touched |
| `accept` on every existing team | set to `"none"` | raised to `"medium"` where it is lower or not set; `"high"` stays |
| `lead` on every existing team | not touched | set to `"claude"` on a team that has none |

With `kanban-team`:

- No agent accepts anything, and there is no automatic director.
- The roles in each team's `require_reviews` still review every verified commit. Their verdicts are
  advice for the person who accepts. The lead itself no longer reviews verified cards.
- A team's `lead` still diagnoses its blocked cards. It may retry a card, ask for a split or
  escalate, and it cannot rewrite the card.

`game-studio` is the setup that [Set up a studio](set-up-a-studio.md) builds by hand.
`solo` is for one person and a `team.toml` without teams: see
[Work alone with a reviewing agent](work-alone.md).

A preset never removes a team, adds one only when there is none (`solo`), and never touches a team's `title`, `mission`, `lanes`,
`paths`, `skills`, `owners` or `high_risk`. It edits `team.toml` line by line, so comments and every
other table stay, and it marks each line it writes with `# preset <name>`. If the result would not
say what the preset means, nothing is saved and Workcard says to apply it by hand with
`work team edit`. With no `[teams.*]` yet, only `[studio]` changes: add teams, then apply the preset
again.

## 3. Check who Workcard thinks you are

```bash
work whoami
```

In the sandbox, for the director, an owner, the coordinator and someone not named:

```text
alice  (from the WORKCARD_USER variable)
role: director
may: accept any card; approve, retry, cancel or send a review again for any card; change the settings
```

```text
bob  (from the WORKCARD_USER variable)
role: owner of Engine
may: approve, retry, cancel or send a review again for cards of Engine; accept cards of Engine
```

```text
carol  (from the WORKCARD_USER variable)
role: coordinator
may: approve, retry, cancel or send a review again for any card (accepting is not yours)
```

```text
dave  (from the WORKCARD_USER variable)
role: none (you are not named in team.toml)
may: nothing that changes a card
```

How Workcard finds your login:

1. The environment variable `WORKCARD_USER`, if set.
2. Otherwise the account `gh` is logged in as (`gh api user`). The answer is kept in `whoami.json`
   in the Workcard home for 12 hours. A failed lookup is not kept.

`work accept` does not read `WORKCARD_USER`: it asks `gh` who you are, checks that login against the
rules and records it. `work review` and `work correct` record the `gh` login in the same way. When the
two differ, `work whoami` adds
`note: work accept and work review record your GitHub login <login>, not WORKCARD_USER`.

Approvals, releases and cancels record your login. When Workcard cannot tell who you are and no
people are configured, they record `user@host`.

> **Offline queue.** With `[queue] backend = "file"` (demos and tests) there is no GitHub account:
> `work whoami` knows you only from `WORKCARD_USER`, and `work accept` takes `WORKCARD_USER`, else the
> operating-system user name.

## 4. Know what each role may do

| Who | Accept a verified card | Approve, retry, cancel, send a review again | Approve a milestone, pause another machine | Change settings |
|---|---|---|---|---|
| Director | any card | any card | yes | yes |
| Coordinator | no | any card | yes | no |
| Owner of the card's team | that team's cards | that team's cards | no | no |
| Anyone else | no | no | no | no |

The commands behind each column:

| Column | Commands |
|---|---|
| Accept | `work accept`, the dashboard's Accept button, `work land`, and a pull-request approval on GitHub |
| Approve, retry, cancel, send a review again | `work approve`, `work retry`, `work cancel`, `work review-again`, `work pin`, `work release`, and filing a card as ready with `work task new` |
| Approve a milestone, pause another machine | `work mandate approve`, `revoke`, `add-vendor` and `remove-vendor`; `work pause --host` and `work resume --host` |
| Change settings | `work team edit`, `work team set`, `work studio apply` |

Cases the table does not show:

- **A card of no team.** The director and the coordinators release it. Only the director accepts it.
- **A card with sub-cards.** `work approve <n>` releases every open card under it, so you must be
  allowed to release each one. Otherwise nothing is released and the refusal names each card.
- **`work task new`.** A size S or M card is filed ready only when you may release cards of its team.
  Otherwise it is filed `proposed` and the output says `not released: ...`.
- **Pull-request approvals.** An approval on GitHub accepts the card only when it comes from someone
  who may accept that card. Otherwise the worker logs `PR approval not taken: ...` once.
- **Several roles.** A person can be a coordinator and an owner. `work whoami` lists both.
- **No director named.** Without `[studio] director`, the top-level `reviewers` list in `team.toml`
  takes the director's place. With neither, nobody can accept a card of no team, and nobody is
  refused a settings change. `work team edit`, `work team set`, `work studio apply` and `work doctor` then
  warn that `people are configured but no [studio] director is named`.
- **A team without owners.** Its cards wait for the director, unless its lead accepts them.
- **Agents.** A lead's accept, the merge queue, the automatic director and the workers do not pass
  through the people rules.

## 5. Read a refusal

A command you may not run says who may and who Workcard thinks you are, and exits with status 1.
There is no override flag. From the sandbox, the coordinator trying to accept, and an owner trying
to change a setting:

```text
refused: only the director (alice) or an owner of the Engine team (bob) may accept #7 (team Engine); you are carol. Ask one of them, or see `work whoami`.
```

```text
refused: only the director (alice) may change the team settings; you are bob. Ask one of them, or see `work whoami`.
```

When Workcard cannot tell who you are:

```text
refused: Workcard cannot tell who you are, and people are configured in team.toml, so it must know before you approve, retry, cancel or send a review again for demo/ashen-marsh#6. Set WORKCARD_USER to your GitHub login, or run gh auth login.
```

## 6. Work from the split desk

With people configured, `work studio` splits the desk into what waits for you and what waits for
others. As `bob`, in the sandbox:

```bash
work studio
```

```text
Acme, director alice, billed this month $0.00

You are bob.

WAITING FOR YOU (1)
  [HIGH  ] #7 Document the fog contract  (Engine)
           high risk is above what the Engine lead may accept (medium); it waits for the Engine team's owners (bob)
           work accept 7 --sha b6a84eb5cd035134243051805965ab389b8d050a

WAITING FOR OTHERS (1)
  [LOW   ] #5 Marsh fog volumes  waits for alice

TEAMS
           lead           running  ready  blocked  with you  accepted  billed  plan
  Engine   demo (medium)        0      0        0         1         1   $0.00
  Content  demo (high)          0      0        0         0         2   $0.00

2 open task(s) belong to no team and come to you.

Full reasons: work studio -v, or work why <n> for one card
```

- A card waits for its team's owners when the team has any. Otherwise it waits for the director.
- The reason of a card that waits for owners ends with their logins. The reason of a card that waits
  for the director does not name the director: other people see that card under
  `WAITING FOR OTHERS` with `waits for <director>`.
- The Studio tab of `work dashboard` shows `waits for <logins>` on each desk row, and its Accept,
  Cancel, Retry and Approve buttons follow the same rules as the commands.

See [Set up a studio](set-up-a-studio.md), step 8, for what can be on the desk and how it is
ordered.

## 7. Mention people on Discord

Map GitHub logins to Discord user ids in `team.toml`:

```toml
[notify]
discord_users = { bob = "123456789012345678", alice = "234567890123456789" }
```

A `review` or `owner` notice about a card that waits for a person then mentions the people it waits
for: the team's owners, otherwise the director. Other notices mention nobody.

- The value is a Discord user id, 15 to 22 digits. In Discord, turn on Developer Mode, right-click
  the person and choose Copy User ID. A webhook address or anything that looks like a URL is refused
  when you save.
- Only the mapped ids can ping. An id typed into an issue title never does.

See [Get Discord notifications](get-discord-notifications.md) for the webhook and the events.

## What the people rules do not do

The people rules guard against mistakes, not against a hostile teammate.

- Anyone with write access to the control repo can edit `team.toml` or a card's record by hand.
- `WORKCARD_USER` is not checked against anything. Every command in step 4 except `work accept` takes
  it as who you are.
- Commands that step 4 does not list are open to everyone. Among them are `work correct`, `work review`,
  `work lock` and `work pause --all`.

Give write access to the control repo only to people you trust with every team.

## See also

- [Set up a studio](set-up-a-studio.md): teams, leads, risk, the desk and the automatic director.
- [Review and accept work](review-and-accept.md): `work accept`, `work review` and `work land`.
- [Approve a milestone](approve-a-milestone.md): `work mandate`.
- [Get Discord notifications](get-discord-notifications.md)
- [Security](../explanation/security.md): what the control repo's write access means.

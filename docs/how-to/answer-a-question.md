# Answer a question from an agent

After this page you know what happens when an agent stops a card on a question, how to answer it, and
how to limit how often a card may ask.

An agent that builds a card sometimes hits a decision that is not its own: a business rule, or a
requirement that reads two ways. It is told not to guess. It runs `work ask`, and the run ends there.

## What the agent does

```bash
work ask "Does the discount apply before or after the delivery fee?" --context "src/pricing/discount.ts" --option "Before: the fee is never discounted" --option "After: the discount covers the fee too"
```

Agents that work through MCP call the tool `foreman_ask` with the same fields. `--context` and
`--option` are optional; a question has at most 6 options.

## What happens to the card

- **Nothing is verified.** The worker runs no generate step and no check, so half-finished work can
  never look ready for review.
- **The card is `blocked`, on the question.** `work why` and the card's `blocked_reason` start with
  `question:`. It is no failure: it does not count toward a mandate's `max_attempts`, nothing retries
  it by itself, no team lead triages it, the automatic director is not asked and no correction card is
  filed.
- **You are told.** The question is posted as a comment on the issue with its options numbered, the
  issue gets the label `fm:question` next to `fm:blocked`, `work status` and the dashboard list the
  card under what waits for you, and the `question` notice goes to Discord (see
  [Get Discord notifications](get-discord-notifications.md)).
- **What the agent had written is kept for reference.** The worker commits it, unverified, and pushes
  it to the generation's branch, unless the card says `publish: none`. The comment names the branch.

## Answer it

Choose an option by its number, write the answer yourself, or do both:

```bash
work answer 42 --option 2
work answer 42 "After the fee, and never below zero."
work answer 42 --option 2 "Round down to whole cents."
```

`work answer` adds the question and your answer to the card's notes, the text below the card block
that every brief carries, approves that text in your name and sends the card back to `ready`. The
next run starts from the base branch with the question, the answer and the name of the kept branch in
its brief.

Only someone who may approve the card can answer it (see
[Who may do what](review-and-accept.md#who-may-do-what)). The command is refused inside a run, so an
agent lead or the automatic director never answers for you.

To run the card again without answering, use `work retry 42`. To drop it, `work cancel 42`.

## Limit the questions

A card may stop on at most 3 questions. Change that in `team.toml`:

```toml
[cards]
max_questions = 1
```

Past the limit `work ask` is refused, and the agent is told to decide with what the card and the
earlier answers say, to record what stays open with `work checkpoint`, and to finish. `0` turns
`work ask` off.

## Limits

- A [cloud session](run-on-cloud-sessions.md) has no `work` command, so it cannot ask. It ends its
  run blocked with a reason in its last commit message, as before.
- The next run does not continue from the kept branch. It starts from the base, so an agent should
  ask before it builds on the open decision.

## See also

- [Write a card](write-a-card.md#what-the-agent-is-told)
- [States](../reference/states.md#questions)
- [`[cards]` in the configuration reference](../reference/configuration.md#cards)

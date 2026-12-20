"""A card that stops on a question (issue 5).

An agent that hits a decision that is not its own (a business rule, an ambiguous requirement) had two bad endings:
guess, or stop with the question buried in a summary while the worker verified whatever was in the worktree. With
`work ask` the run ends blocked on the question, nothing is verified, and the card waits for a person:

    work ask "Does the discount apply before or after the delivery fee?" --context "src/pricing/discount.ts" \
        --option "Before: the fee is never discounted" --option "After: the discount covers the fee too"

    work answer acme/app#12 --option 1            (a person; never available inside a run)

A question is a kind of `blocked`, not a state of its own: every view that knows `blocked` shows the card, and the ones
that know questions show it as waiting for an answer. It is nobody's to fix: no automatic retry, no lead triage, no
director turn, no correction card, and its generation does not count toward a mandate's `max_attempts`.

The record: `questions` on the task, one entry per question asked, newest last ({generation, run_id, at, question,
context, options, kept, answer, answered_by, answered_at}). The open one is the last entry while the card is blocked on
that same generation and it has no answer (`open_question`). An answer is appended to the card's notes, the text below
the card block that every brief carries, and that text is approved by the person who answers.

`[cards] max_questions` (default 3) is how many questions one card may stop on. Past it `work ask` is refused, and a
question file an agent wrote by hand is ignored: the run is verified like any other.
"""
from __future__ import annotations

from .util import iso

FILE = "question.json"            # in the run folder, written by `work ask`
MAX_DEFAULT = 3
QUESTION_CHARS, CONTEXT_CHARS, OPTION_CHARS, MAX_OPTIONS, ANSWER_CHARS = 2000, 2000, 300, 6, 4000
PREFIX = "question: "             # how a question block's `blocked_reason` starts
HEADING = "## Question from the agent"


def max_questions(cfg) -> int:
    """`[cards] max_questions`: how many questions one card may stop on (0: `work ask` is off)."""
    try:
        value = (getattr(cfg, "cards", None) or {}).get("max_questions", MAX_DEFAULT)
        return MAX_DEFAULT if isinstance(value, bool) else max(0, int(value))
    except (TypeError, ValueError):
        return MAX_DEFAULT


def _text(value, limit: int) -> str:
    """One piece of what an agent or a person wrote, as text that cannot open a card block or a comment of its own
    in the issue body it is appended to."""
    text = "\n".join(line.rstrip() for line in str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    return text.replace("```", "'''").replace("<!--", "<!\u2011-")[:limit]


def normalize(data) -> dict | None:
    """The question in what `work ask` wrote (or None when there is none to act on): {question, context, options}."""
    if not isinstance(data, dict):
        return None
    question = _text(data.get("question"), QUESTION_CHARS)
    if not question:
        return None
    raw = data.get("options")
    options = [o for o in (_text(o, OPTION_CHARS) for o in (raw if isinstance(raw, list) else [])) if o][:MAX_OPTIONS]
    return {"question": question, "context": _text(data.get("context"), CONTEXT_CHARS), "options": options}


def entry(question: dict, generation: int, run_id: str, kept: str | None = None) -> dict:
    return {**question, "generation": generation, "run_id": run_id, "at": iso(), "kept": kept,
            "answer": None, "answered_by": None, "answered_at": None}


def open_question(rec: dict | None) -> dict | None:
    """The question the card waits on now: the last one asked, while the card is blocked on the generation that asked
    it and nobody has answered. A retry, a cancel or a new run leaves it behind unanswered."""
    rec = rec or {}
    asked = [q for q in rec.get("questions") or [] if isinstance(q, dict)]
    if not asked or rec.get("state") != "blocked":
        return None
    last = asked[-1]
    return last if last.get("generation") == rec.get("generation") and not last.get("answer") else None


def reason(question: dict) -> str:
    """The `blocked_reason` of a question block: one line a list can show."""
    return PREFIX + " ".join(question["question"].split())[:300]


def choose(question: dict, text: str | None, option: int | None) -> tuple[str | None, str]:
    """(the answer, "") from what the person gave: free text, an option's number, or both (the option, then the text);
    (None, why) when that is not an answer."""
    text = _text(text, ANSWER_CHARS)
    options = question.get("options") or []
    if option is None:
        return (text, "") if text else (None, "give the answer as text, or --option <number>")
    if not 1 <= option <= len(options):
        return None, (f"--option {option}: the question has {len(options)} option(s)" if options
                      else "the question has no options: give the answer as text")
    return options[option - 1] + (f"\n\n{text}" if text else ""), ""


def comment(key: str, question: dict, asked: int, limit: int) -> str:
    """The issue comment a question is asked with."""
    lines = [f"### ❓ Workcard: the agent stopped on a question (generation {question['generation']})", "",
             question["question"]]
    if question.get("context"):
        lines += ["", "**Context:** " + question["context"]]
    if question.get("options"):
        lines += ["", "**Options:**"] + [f"{n}. {o}" for n, o in enumerate(question["options"], 1)]
    how = f"`work answer {key} --option <number>` or " if question.get("options") else ""
    lines += ["", f"Nothing was verified, and the card waits for an answer: {how}`work answer {key} \"<answer>\"`. "
                  "The next run starts from the base with the answer in its brief."]
    if question.get("kept"):
        lines.append(f"What the agent had written so far is on `{question['kept']}`, unverified, for reference.")
    lines.append(f"Question {asked} of at most {limit} on this card.")
    return "\n".join(lines)


def notes_block(question: dict, answer: str, by: str) -> str:
    """What an answer adds to the card's notes: the question as asked and the answer, for the next brief."""
    lines = [f"{HEADING} (generation {question.get('generation')})", "", question["question"]]
    if question.get("context"):
        lines += ["", "Context: " + question["context"]]
    if question.get("options"):
        lines += ["", "Options:"] + [f"{n}. {o}" for n, o in enumerate(question["options"], 1)]
    lines += ["", f"**Answer** ({by}, {iso()[:10]}): {_text(answer, ANSWER_CHARS)}"]
    if question.get("kept"):
        lines += ["", f"The earlier run's unverified work is on the branch `{question['kept']}`, for reference."]
    return "\n".join(lines)

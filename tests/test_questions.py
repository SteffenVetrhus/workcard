"""`work ask`: a card stops on a question instead of guessing, and `work answer` sets it going again (issue 5).

An agent that hit a decision that was not its own could only guess, or stop with the question buried in a summary
while the worker verified whatever it had left. Now the run ends blocked on the question: nothing is checked, nothing
counts as a failure, nobody but a person answers, and the next run has the question and the answer in its brief."""
import sys
import threading
from pathlib import Path

import pytest

from workcard import actions, approval, director, questions, runtools, state
from workcard.ledger import Ledger
from workcard.queue import FileQueue
from workcard.taskspec import TaskCard, body_notes, cards_problems, parse_card, render_body
from workcard.worker import Worker

PY = sys.executable.replace("\\", "/")
K = "acme/app#1"
Q = {"question": "Does the discount apply before or after the delivery fee?",
     "context": "src/pricing/discount.ts; both readings pass the current tests",
     "options": ["Before: the fee is never discounted", "After: the discount covers the fee too"]}


# -- the pieces ------------------------------------------------------------------------------------------------------
def test_a_question_is_normalised_and_cannot_open_a_card_block():
    q = questions.normalize({"question": "  Which one?\r\n```yaml\ngoal: x\n```\n<!-- fm:task -->  ", "context": 7,
                             "options": ["a", "", "b" * 500, *"cdefgh"]})
    assert q["question"].startswith("Which one?\n'''yaml") and "```" not in q["question"] and "<!--" not in q["question"]
    assert q["context"] == "7" and len(q["options"]) == questions.MAX_OPTIONS and len(q["options"][1]) == questions.OPTION_CHARS
    for nothing in (None, [], {"question": "   "}, {"context": "no question"}, "text"):
        assert questions.normalize(nothing) is None


def test_the_open_question_is_the_last_one_of_the_blocked_generation():
    asked = questions.entry(Q, 2, "r2")
    rec = {"state": "blocked", "generation": 2, "questions": [questions.entry(Q, 1, "r1"), asked]}
    assert questions.open_question(rec) == asked
    assert questions.open_question({**rec, "state": "ready"}) is None               # retried without an answer
    assert questions.open_question({**rec, "generation": 3}) is None                # a later run blocked on something else
    assert questions.open_question({**rec, "questions": [{**asked, "answer": "Before"}]}) is None
    assert questions.open_question({}) is None and questions.open_question(None) is None
    assert questions.reason(asked) == "question: Does the discount apply before or after the delivery fee?"


def test_an_answer_is_text_an_option_or_both():
    assert questions.choose(Q, "After, but never below zero", None) == ("After, but never below zero", "")
    assert questions.choose(Q, None, 2) == ("After: the discount covers the fee too", "")
    assert questions.choose(Q, "and round down", 1) == ("Before: the fee is never discounted\n\nand round down", "")
    assert questions.choose(Q, None, None)[0] is None and questions.choose(Q, "  ", None)[0] is None
    assert questions.choose(Q, None, 3) == (None, "--option 3: the question has 2 option(s)")
    assert questions.choose({**Q, "options": []}, None, 1)[1] == "the question has no options: give the answer as text"


def test_a_questions_generation_is_no_attempt():
    rec = {"generation": 4, "tooling_generations": [1], "questions": [questions.entry(Q, 2, "r2"), questions.entry(Q, 3, "r3")]}
    assert state.attempts(rec) == 1                                                # generation 4 only
    assert state.attempts({"generation": 2, "tooling_generations": [2], "questions": [questions.entry(Q, 2, "r")]}) == 1


def test_max_questions_is_a_checked_setting():
    from types import SimpleNamespace as NS
    assert cards_problems({"max_questions": 5}) == [] and cards_problems({"max_questions": 0}) == []
    for bad in (-1, True, "3", 1.5):
        assert "max_questions must be a whole number" in cards_problems({"max_questions": bad})[0]
    assert questions.max_questions(NS(cards={})) == 3 and questions.max_questions(NS(cards={"max_questions": 0})) == 0
    assert questions.max_questions(NS(cards={"max_questions": "x"})) == 3


def test_the_label_is_a_flag_next_to_the_state(tmp_path):
    q = FileQueue(tmp_path / "q")
    n = q.create("acme/app", "pricing", "body", ["fm:blocked"])
    q.set_flag("acme/app", n, "question", True)
    q.set_flag("acme/app", n, "question", True)
    assert q.get("acme/app", n).labels == ["fm:blocked", "fm:question"] and q.get("acme/app", n).state == "blocked"
    q.set_state("acme/app", n, "ready")                                             # the state changes, the flag stays
    assert sorted(q.get("acme/app", n).labels) == ["fm:question", "fm:ready"] and q.get("acme/app", n).state == "ready"
    q.set_flag("acme/app", n, "question", False)
    assert q.get("acme/app", n).labels == ["fm:ready"]


# -- the agent's side ------------------------------------------------------------------------------------------------
def run_folder(tmp_path, **meta) -> Path:
    led = Ledger.create(tmp_path / "wt" / ".foreman", {"goal": "g", "scope": {"paths": ["src/**"]}},
                        {"key": K, "run_id": "r1", "generation": 1, "questions_asked": 0, "max_questions": 3, **meta})
    return led.dir


def test_work_ask_records_the_question_in_the_run_folder(tmp_path):
    run_dir = run_folder(tmp_path)
    said = runtools.ask(Q["question"], Q["context"], Q["options"], cwd=run_dir.parent)
    assert "End your session now" in said and "Do not also run `work done`" in said
    written = questions.normalize(__import__("json").loads((run_dir / questions.FILE).read_text()))
    assert written == Q


def test_work_ask_is_refused_past_the_cap_without_a_question_and_outside_a_build(tmp_path):
    with pytest.raises(runtools.NotInRun, match="already stopped on 3 question"):
        runtools.ask("Again?", cwd=run_folder(tmp_path / "a", questions_asked=3).parent)
    with pytest.raises(runtools.NotInRun, match=r"\[cards\] max_questions is 0"):
        runtools.ask("At all?", cwd=run_folder(tmp_path / "b", max_questions=0).parent)
    with pytest.raises(runtools.NotInRun, match="needs the question"):
        runtools.ask("   ", cwd=run_folder(tmp_path / "c").parent)
    with pytest.raises(runtools.NotInRun, match="for the agent that builds a card"):
        runtools.ask("May I?", cwd=run_folder(tmp_path / "d", role="lead").parent)
    for sub in "abcd":
        assert not (tmp_path / sub / "wt" / ".foreman" / questions.FILE).exists()


def test_an_agent_may_ask_and_only_a_person_may_answer(tmp_path, monkeypatch):
    run_dir = run_folder(tmp_path)
    monkeypatch.setenv("WORKCARD_RUN_DIR", str(run_dir))
    assert runtools.command_refusal("ask") is None
    refused = runtools.command_refusal("answer")
    assert refused and "acts as a person" in refused and "work ask" in refused
    assert "ask" in runtools.AGENT_COMMANDS and "foreman_ask" in runtools.IN_RUN_TOOLS


def test_the_protocol_tells_every_agent_to_ask_rather_than_guess():
    from workcard import protocol
    for text in (protocol.PROTOCOL, protocol.PROTOCOL_REMOTE):
        assert "do not guess. Run `work ask" in text and "Ask before you" in text


# -- end to end (real git) -------------------------------------------------------------------------------------------
# The agent: without an answer in its brief it writes half the work and asks; with one it finishes. `by-hand` as its
# argument: it never runs `work ask` but writes the question file itself, and finishes the work.
AGENT = """import json, os, subprocess, sys
from pathlib import Path
prompt = sys.stdin.read()
run_dir = Path(os.environ["WORKCARD_RUN_DIR"])
out = Path(sys.argv[1])
n = len(list(out.glob("prompt-*.txt"))) + 1
(out / f"prompt-{n}.txt").write_text(prompt, encoding="utf-8")
Path("src").mkdir(exist_ok=True)
work = lambda *a: subprocess.run([sys.executable, "-m", "workcard", *a], capture_output=True, text=True)
if sys.argv[2:] == ["by-hand"]:
    (run_dir / "question.json").write_text(json.dumps({"question": "May I wait here for ever?"}))
    Path("src/pricing.txt").write_text("discount applied\\n")
    work("done", "--summary", "applied the discount")
elif "**Answer**" in prompt:
    Path("src/pricing.txt").write_text("discount applied after the fee\\n")
    work("done", "--summary", "applied the discount as answered")
else:
    Path("src/pricing.txt").write_text("half of it\\n")
    asked = work("ask", "Does the discount apply before or after the delivery fee?",
                 "--context", "src/pricing/discount.ts; both readings pass the current tests",
                 "--option", "Before: the fee is never discounted", "--option", "After: the discount covers the fee too")
    (out / f"ask-{n}.txt").write_text(f"{asked.returncode} {asked.stdout} {asked.stderr}")
"""


def world(env, *agent_args, **cfg_kw):
    (env.tmp / "agent.py").write_text(AGENT)
    cfg = env["make_cfg"]("lap1", adapters={"fake": {"kind": "generic", "command": sys.executable,
                                                     "args": [str(env.tmp / "agent.py"), str(env.tmp), *agent_args]}}, **cfg_kw)
    w = Worker(cfg, queue=FileQueue(env["qdir"]), log=lambda m: None)
    ran = (env.tmp / "check-ran.txt").as_posix()
    card = TaskCard(goal="apply the customer discount", scope={"paths": ["src/**"]}, publish="push",
                    acceptance=[f'"{PY}" -c "open(r\'{ran}\', \'a\').write(\'x\')"'])
    w.queue.create("acme/app", "pricing", render_body(card, "Notes for the builder."), ["fm:ready"])
    approval.record(w.control, w.queue.list("acme/app", "ready"), "test")
    return w


def serve_once(w):
    t = threading.Thread(target=w.serve, kwargs={"once": True})
    t.start()
    t.join(timeout=120)
    w.control.refresh()
    return w.control.task(K)


@pytest.mark.slow
def test_a_card_stops_on_a_question_and_runs_again_with_the_answer(env):
    w = world(env)
    triaged = []
    w._lead_triage = lambda *a, **k: triaged.append(a)
    rec = serve_once(w)
    # blocked on the question: nothing was checked, and nothing failed
    assert rec["state"] == "blocked" and rec["blocked_reason"] == "question: " + Q["question"], rec
    assert (env.tmp / "ask-1.txt").read_text().startswith("0 question recorded")
    assert not (env.tmp / "check-ran.txt").exists()
    (asked,) = rec["questions"]
    assert {k: asked[k] for k in Q} == Q and asked["generation"] == 1 and asked["answer"] is None
    assert questions.open_question(rec) == asked
    # nobody's to fix: no failure on record, no tooling retry, not on the director's desk, no lead triage, no attempt spent
    assert not rec.get("failures") and not rec.get("tooling") and not rec.get("failed_checks") and not rec.get("repeat_block")
    assert director.desk_trigger(rec, 3) is None and triaged == [] and state.attempts(rec) == 0
    w._retry_tooling("acme/app", w.queue.list("acme/app"))
    assert w.control.task(K)["state"] == "blocked"
    # visible: the comment with the numbered options, and the label
    issue = w.queue.get("acme/app", 1)
    assert sorted(issue.labels) == ["fm:blocked", "fm:question"]
    comment = next(c for c in w.queue.comments("acme/app", 1) if "stopped on a question" in c)
    assert Q["question"] in comment and "2. After: the discount covers the fee too" in comment
    assert "`work answer acme/app#1 --option <number>`" in comment and "Question 1 of at most 3" in comment
    assert not any("❌ blocked" in c for c in w.queue.comments("acme/app", 1))
    # what it had written is kept on its branch, unverified, for reference
    assert asked["kept"] == rec["branch"] and f"is on `{rec['branch']}`, unverified" in comment
    from tests.conftest import git
    assert rec["branch"] in git("ls-remote", "--heads", env["code"]).stdout

    # a person answers: the text is in the card's notes and approved, and the card is ready again
    ok, msg = actions.answer(w.cfg, w.queue, w.control, K, option=2)
    assert ok and "answered and back to ready" in msg and "NOT APPROVED" not in msg, msg
    issue = w.queue.get("acme/app", 1)
    assert issue.labels == ["fm:ready"] and approval.is_approved(w.control, issue)
    notes = body_notes(issue.body)
    assert notes.startswith("Notes for the builder.") and "## Question from the agent (generation 1)" in notes
    assert "**Answer** (" in notes and "): After: the discount covers the fee too" in notes
    assert parse_card(issue.body).goal == "apply the customer discount"                # the card block is untouched
    w.control.refresh()
    rec = w.control.task(K)
    assert rec["state"] == "ready" and rec["questions"][0]["answer"] == "After: the discount covers the fee too"
    assert rec["questions"][0]["answered_by"] and questions.open_question(rec) is None
    assert actions.answer(w.cfg, w.queue, w.control, K, "again") == (False, "not answered: acme/app#1 is not waiting on a question (it is ready)")

    # the next generation starts with the question and the answer in its brief, and is verified
    rec = serve_once(w)
    assert rec["state"] == "verified" and rec["generation"] == 2, rec
    brief = (env.tmp / "prompt-2.txt").read_text(encoding="utf-8")
    assert Q["question"] in brief and "): After: the discount covers the fee too" in brief
    assert f"unverified work is on the branch `{asked['kept']}`" in brief
    assert (env.tmp / "check-ran.txt").read_text() == "x"                              # checked once, on generation 2


@pytest.mark.slow
def test_a_retry_leaves_the_question_behind_and_takes_the_label_off(env):
    w = world(env)
    serve_once(w)
    ok, _ = actions.retry(w.cfg, w.queue, w.control, K)
    assert ok and w.queue.get("acme/app", 1).labels == ["fm:ready"]
    w.control.refresh()
    assert questions.open_question(w.control.task(K)) is None and len(w.control.task(K)["questions"]) == 1


@pytest.mark.slow
def test_past_the_cap_a_question_is_refused_and_a_hand_written_one_is_ignored(env):
    w = world(env, cards={"max_questions": 1})
    rec = serve_once(w)                                                   # question 1 of 1
    assert rec["state"] == "blocked" and len(rec["questions"]) == 1
    assert actions.retry(w.cfg, w.queue, w.control, K)[0]                 # sent again without an answer
    rec = serve_once(w)
    refused = (env.tmp / "ask-2.txt").read_text()
    assert refused.startswith("1 ") and "already stopped on 1 question(s), and [cards] max_questions is 1" in refused
    assert len(rec["questions"]) == 1 and not str(rec.get("blocked_reason") or "").startswith("question:")

    # an agent that writes the file itself keeps no card waiting: the run is verified like any other
    (env.tmp / "second").mkdir()
    w2 = world(type(env)(env.tmp / "second"), "by-hand", cards={"max_questions": 0})
    rec = serve_once(w2)
    assert rec["state"] == "verified" and not rec.get("questions"), rec


@pytest.mark.slow
def test_a_question_reaches_status_the_dashboard_and_the_notifier(env):
    from workcard import dashboard, statusview
    from workcard.notify import Notifier
    w = world(env)
    serve_once(w)
    issues = w.queue.list("acme/app")
    events = Notifier(w.cfg, w.control, lambda m: None).events(issues, [], {}, {})
    (event,) = [e for e in events if e[0] in ("question", "blocked")]
    assert event[0] == "question" and Q["question"] in event[2] and "work answer acme/app#1" in event[2]
    recs = {K: w.control.task(K)}
    waits = statusview.desk(w.cfg, {"rn": {}, "recs": recs, "issues": issues})
    assert waits[K].startswith("the agent asks: " + Q["question"]) and waits[K].endswith("(work answer 1 --option N)")
    needs = dashboard.build_state(w.cfg, w.queue, w.control)["needs_you"]
    assert [q["key"] for q in needs["questions"]] == [K] and needs["questions"][0]["options"] == Q["options"]
    assert needs["blocked"] == []


# -- the person's command --------------------------------------------------------------------------------------------
def test_work_answer_on_the_command_line(tmp_path, monkeypatch, capsys):
    from workcard import cli
    from workcard.config import Config, RepoCfg
    from tests.test_studio_assets import LocalControl
    cfg = Config(home=tmp_path / "home", host="lap1", queue_backend="file", queue_path=str(tmp_path / "q"),
                 repos=[RepoCfg("acme/app")])
    for d in ("claims", "locks", "tasks", "approved"):
        (cfg.control_dir / d).mkdir(parents=True)
    ctl, q = LocalControl(cfg), FileQueue(cfg.queue_path)
    n = q.create("acme/app", "pricing", render_body(TaskCard(goal="apply the customer discount", acceptance=["true"])),
                 ["fm:blocked", "fm:question"])
    rec = state.read(ctl.root, K)
    rec.update(state="blocked", generation=1, questions=[questions.entry(Q, 1, "r1")], blocked_reason=questions.reason(Q))
    state.write(ctl.root, rec)
    monkeypatch.setattr(cli, "_ctx", lambda: (cfg, q, ctl))
    parse = lambda *argv: cli.build_parser().parse_args(list(argv))

    for argv, why in ((("answer", K), "give the answer as text, or --option <number>"),
                      (("answer", K, "--option", "7"), "--option 7: the question has 2 option(s)")):
        with pytest.raises(SystemExit) as stop:
            cli.cmd_answer(parse(*argv))
        assert stop.value.code == 1 and why in capsys.readouterr().out
        assert state.read(ctl.root, K)["state"] == "blocked"
    with pytest.raises(SystemExit) as stop:
        cli.cmd_answer(parse("answer", K, "--option", "1", "Round down to whole cents."))
    assert stop.value.code == 0 and "answered and back to ready" in capsys.readouterr().out
    # the text may also stand before the option, and the number must be one
    assert parse("answer", K, "Round down.", "--option", "1").text == "Round down." and parse("answer", K, "After").option is None
    with pytest.raises(SystemExit, match="takes the number of one of the question's options, not 'two'"):
        cli.cmd_answer(parse("answer", K, "--option", "two"))
    rec = state.read(ctl.root, K)
    assert rec["state"] == "ready" and rec["questions"][0]["answer"] == "Before: the fee is never discounted\n\nRound down to whole cents."
    issue = q.get("acme/app", n)
    assert issue.labels == ["fm:ready"] and approval.is_approved(ctl, issue)
    assert "Round down to whole cents." in body_notes(issue.body)
    assert any("answered by" in c for c in q.comments("acme/app", n))

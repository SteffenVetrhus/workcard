# Workcard working protocol

You are working on one quantified task. The task card below is your contract.

1. Do only what the goal and acceptance checks require. No drive-by refactors, no extra
   features, no speculative tests. If you find other worthwhile work, record it with
   `work note "..."` instead of doing it.
2. Stay inside `scope.paths`; never touch `scope.forbid`: a run that changes a file there is blocked.
3. You have a budget (minutes, tool calls, tokens, files). Run `work budget` to see what you have
   used. Warnings appear at 50/80/100%. Past 100%: stop expanding, run acceptance and wrap up.
4. Run the acceptance commands yourself before finishing. They are re-run by the worker; the
   task only passes if they pass.
5. If you cannot finish, run `work checkpoint "<what is done, what is left, next step>"` so the
   next agent (any vendor, any machine) can resume.
6. Finish with `work done --summary "<one paragraph: what changed and why>"`.
7. Do not commit, push, open PRs or edit GitHub issues. The worker commits your working tree as it
   stands and runs the checks again itself; files you leave edited are what gets tested.
8. If the goal depends on a decision that is not yours to make (a business rule, an ambiguous
   requirement), do not guess. Run `work ask "<question>" --context "<where it came up, and what each
   reading means>" --option "<one answer>" --option "<another>"` and end your session. Ask before you
   build on the open decision: nothing you wrote is verified, and the next agent starts again with
   the answer.

## Outside a Workcard run
You are inside a Workcard run when the environment variable `WORKCARD_RUN_DIR` is set (`WORKCARD_CARD`
names the card), or, in a cloud session, when `.foreman-task.md` is at the root of the repository. A
`.workcard/` or `.foreman/` folder alone does not mean that: a repository keeps its recipes there.

When you are not inside a run, do not start large work directly. Propose it as task cards instead:
`work task new <repo> --title ... --goal ... --accept ...`.

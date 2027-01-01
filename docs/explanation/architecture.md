# Architecture

How Workcard's code is laid out, for someone about to change it. For what Workcard does, read
[How Workcard works](how-workcard-works.md) first.

## Layers

The code follows the usual layering of domain-driven design. The arrows point from the code that calls to the code
it calls.

```mermaid
flowchart TD
    subgraph entry["Entry points"]
        cli["cli.py<br/>the work command"]
        mcp["mcp_server.py<br/>the apps' MCP tools"]
        dash["dashboard.py<br/>the web dashboard"]
        hooks["hooks.py<br/>agent CLI hooks"]
    end
    subgraph app["Application: the worker (workcard/worker/)"]
        daemon["daemon.py: Worker<br/>serve, tick, heartbeat, drain"]
        mixins["one mixin per area:<br/>scheduling, runs, reviews, leads,<br/>directing, acceptance, reconcile,<br/>workspace, vendors, notices, selfupdate"]
        pure["briefs.py, session_results.py"]
    end
    subgraph domain["Domain: rules with no I/O of their own"]
        cards["taskspec.py: the card"]
        rules["risk.py, verify.py, studio.py,<br/>mandate.py, approval.py, state.py,<br/>flow.py, amend.py, director.py,<br/>limits.py, testscope.py, testproof.py, reviewbar.py"]
    end
    subgraph infra["Infrastructure: the outside world"]
        control["control.py: the control repo (git)"]
        queue["queue.py: GitHub Issues, or a folder"]
        adapters["adapters/: agent CLIs and cloud sessions"]
        runners["runners/: Blender, Unity, shell jobs"]
        worktrees["worktrees.py, artifacts.py, ledger.py"]
    end
    cli --> daemon
    cli --> rules
    mcp --> rules
    dash --> rules
    hooks --> worktrees
    daemon --> mixins
    mixins --> pure
    mixins --> rules
    mixins --> cards
    mixins --> control
    mixins --> queue
    mixins --> adapters
    mixins --> runners
    mixins --> worktrees
    pure --> rules
    rules --> cards
```

- **Domain** modules decide: whether a card is valid, how risky a change is, who may accept it, which reviews a
  commit needs, when a correction chain stops. They take plain data (a card, a task record, the settings) and
  return a decision. Most can be tested without git, GitHub or an agent.
- **Infrastructure** modules talk to the outside world: git for the control repo and code repositories, the GitHub
  CLI for issues and pull requests, agent CLIs, job runners and the file system.
- **The worker** is the application layer. It reads state through infrastructure, asks the domain modules what
  should happen, and makes it happen: starting runs, recording verdicts, filing corrections, commenting.
- **Entry points** are thin: the command line, the MCP server the apps call, the dashboard and the agent hooks.

The layering is the direction the code follows, not a rule a tool enforces. No domain module imports
infrastructure at module level. Three reach into it inside a function: `mandate.py` and `planner.py` into the issue
queue and `approval.py` into the control repo.

## The worker package

`workcard/worker/` was one 6,200-line module until 2026-12-12. It is now split by area of work. The `Worker` class
in `daemon.py` holds the daemon's lifecycle and is composed of one mixin per area. Every method is still a method of
`Worker`, so a part calls another as `self.<method>`, and a test can replace any of them on an instance.

| Module | Holds |
|---|---|
| `daemon.py` | `Worker`: construction, `serve`, `tick`, the heartbeat, drain, pause and settings reload |
| `scheduling.py` | Choosing what to start: ready cards, flow limits, slots, matching a card to a vendor, what a card waits for |
| `runs.py` | One run: preflight, the agent or job, the checks re-run on the exact commit, the evidence, submitting |
| `workspace.py` | Clones, worktrees and review checkouts; building on accepted or upstream work; committing |
| `reviews.py` | Review rounds on a verified commit: dispatching roles and the lead's review, attempts, settling |
| `leads.py` | Team leads' sessions, lead triage of a blocked card, a lead's amendment |
| `directing.py` | The automatic director's turns and the idle alarm |
| `acceptance.py` | Accepting in a team's name, the merge queue, the report of a finished run |
| `reconcile.py` | Agreement between the board, the control repo and GitHub; retries; mandates; schedules |
| `vendors.py` | Adapters on this machine, usage limits, a vendor's environment, choosing and holding vendors |
| `notices.py` | Issue comments, notifications and owner notices |
| `selfupdate.py` | Updating Workcard on this machine without a person |
| `briefs.py` | The review, lead, triage and director briefs: text only, no side effects |
| `session_results.py` | Reading what a review, triage or director session left behind |
| `common.py` | Constants, the `Running` record, the worker's exceptions, small shared helpers |

Everything the old `workcard/worker.py` offered is importable from `workcard.worker` as before.

### Where to put a change

- A new rule about cards, risk, reviews or acceptance: a domain module, with a test that needs no worker. Call it
  from the worker.
- A new step in what the worker does: the mixin of that area. A method that two areas need goes where its data
  lives, and the other area calls it through `self`.
- A new brief or a change to one: `briefs.py`. A change to what is read back from a session: `session_results.py`.

### Known debt

- The mixins share the attributes `Worker.__init__` sets (`self.cfg`, `self.control`, `self.queue`, ...) without
  declaring them, so mypy cannot check the worker modules yet. They are listed as known failures in
  `pyproject.toml` (see "Type checking" in [CONTRIBUTING.md](../../CONTRIBUTING.md)). Declaring those attributes
  on a typed base class is the next step.
- `runs.py`, `reconcile.py` and `reviews.py` are still 700 to 1,100 lines. `_finish` in `runs.py` (about 240
  lines) is the largest single method.

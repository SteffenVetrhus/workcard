# Use the dashboard

After this page you can open Workcard's local web page, see what waits for you, accept, retry and
approve from it, and put the board on a spare monitor.

## Before you start

- This machine is set up and can reach the control repo ([Add a machine](add-a-machine.md)).
- To use the buttons with the GitHub queue, be logged in to `gh` as someone who may take the action.

## 1. Start it

```bash
work dashboard
```

The command prints `Workcard dashboard at http://127.0.0.1:8765/?key=...  -  Ctrl+C to stop`, opens
that link in your browser and serves the page until you press Ctrl+C.

The link carries a key that is new at every start. Opening it gives that browser the page with the
buttons and takes you to the plain address. `http://127.0.0.1:8765/` opened anywhere else (another
browser, another account on the machine, a script) shows the board without buttons, and says so in the
status line. After a restart, open the new link again.

| Flag | Default | Meaning |
|---|---|---|
| `--port <n>` | `8765` | The port on 127.0.0.1 |
| `--repo <owner/name>` | every configured repo | Show one repo only |
| `--root <issue number>` | none | Show feature progress for this one issue |
| `--refresh <seconds>` | `30` | How often the state is rebuilt while a page is open. The least is 5. |
| `--no-browser` | off | Do not open a browser |
| `--read-only` | off | Show everything without buttons (see the last section) |

The page updates itself. Each rebuild reads `team.toml` again, so a changed team lead or milestone
shows without a restart. A value that is missing is left out; the page does not print "not set".

![The Live tab of the dashboard, showing the demo sandbox](../images/dashboard-desktop.png)

## 2. Find the tab you need

The page opens on **Live**.

| Tab | Shown | Use it to |
|---|---|---|
| Live | always | Watch the work move: cards in the lanes Ready, Building, In review and Merged today, a graph of the cards and their dependencies, what is being built, milestones, machines and the newest events. |
| Studio | with a [studio](../reference/glossary.md) configured | Direct: plans that wait for your approval, your [desk](../reference/glossary.md), cloud sessions, each team's month, recent activity, and the form to plan a milestone. |
| Tasks | always | Look up any card: filter by Needs you, All, Running, Can start, Backlog or Shipped, search, and open a card's detail. Also milestone cards and a milestone's playable build. |
| Overview | always | Read throughput, quality, cost and machines (table below). |
| Production | always | Follow milestones: forecast and status, burn-up, the critical path, cost by feature and by milestone. |
| Build & QA | always | See failed quality gates and one trend chart per metric. |
| Assets | always | See the locks held and image previews from recent runs. |

Every card shows who has the next move: you, Workcard (retrying or rebuilding), the next free worker,
or the machine that runs it. A card number opens the card's own page.

![The Tasks tab](../images/dashboard-tasks.png)

The page also fits a phone-sized window:

![The Tasks tab in a narrow window](../images/dashboard-phone.png)

## 3. See what waits for you

The first tab (Studio, or Tasks without a studio) starts with these panels:

| Panel | What it shows |
|---|---|
| Since you last looked | Cards merged, cards that came to you and cards that blocked, grouped by milestone (a lane is its own group), from the last 7 days of events in the control repo. A card is listed only while it is still true: still on your desk, still blocked. **Mark as seen** moves the last-seen time, which is kept in this browser. Before the first click it shows the last day. |
| Health | One line per repo for the last full check on the base branch (result, when, on which machine, why it ran; "No full check has run yet" when one is set up and has not run; a note when the last one is over 36 hours old). One line per machine: online, silent or paused with the reason, version and commit, whether it is behind the newest in the fleet, vendors and capabilities. Then the queue estimate and the follow-up notes ("N follow-up notes collected on M cards"). |
| Queue estimate (a line in Health) | For cards still to build (ready or claimed): a range from the middle to the 85th percentile of a simulation over past passing runs of each size, divided by the agent slots that are up. Shown only when every size in the queue has at least 3 past runs; otherwise "not enough runs to estimate". Verified cards wait for a review and are counted apart. |
| Your desk (Studio) | Each card says how long it has waited and how many open cards wait behind it, directly or through a chain of `depends_on`, `after`, `base_from` and corrections. Rows are grouped by kind: merge failures, then limits and alerts (a vendor at 80% of a spending cap, a paused team, a low disk, a milestone at its limit), blocked cards, reviews, approvals. Within a kind, the card with the most cards behind it comes first, then the longest wait, then the higher risk. |
| Needs you (Tasks) | Without a studio, the same rows: the **Needs you** filter lists the cards, and "Also needs you" lists what is not a card. |

## 4. Act from the page

| Button | Where | Same as | Notes |
|---|---|---|---|
| Accept, or Accept despite defect | A verified card that is yours to decide | `work accept <n> --sha <sha>`, with `--override-defect` for the second | Accepts exactly the commit shown. |
| Retry | A blocked card that is yours to decide | `work retry <n>` | Only blocked cards can be retried. |
| Cancel | A blocked or verified card that is yours to decide | `work cancel <n>` | Refused when open cards depend on the card: run `work cancel` with `--drop-deps` or `--keep`. |
| Approve and start | A plan under "Plans waiting for you" | `work mandate approve "<milestone>"` | Takes a spend limit in dollars (the form starts at 25) and attempts per card (starts at 2). |
| Ask the leads to plan it | The "Plan a milestone" form | `work studio plan` | Takes a name, what the milestone delivers, criteria and the teams. The leads plan in the background and the page shows their progress. Nothing runs until you approve the plan. |

Each button asks for confirmation first. The buttons run the same code as the commands, so the same
rules decide who may use them: acceptance needs the person logged in to `gh` on this machine to be
allowed to accept that card, and with people configured the other buttons check that person too. See
[Review and accept work](review-and-accept.md) and
[Set up a team of people](set-up-a-team-of-people.md).

## 5. Put it on a spare monitor

- **Wall mode.** Open `http://127.0.0.1:8765/#wall`, or click **Wall mode** on the graph. The window
  shows one scene at a time with a clock and the headline counts, and moves on every 30 seconds: the
  work graph, what is being built, the board, milestones, what just happened. The left and right arrow
  keys step, space pauses, the pips at the bottom jump to a scene, and Esc leaves. A scene with nothing
  to show is skipped.
- **Fullscreen.** Click **Fullscreen** on the graph, or press F on the Live tab.
- **Themes.** The sidebar has a switcher: Deep space (the default), Synthwave, Terminal, Ember, Aurora
  (light) and Classic (the plain page, light or dark as the system asks). "a new one each day" rotates
  through the first five. The choice is kept in the browser.

On the Live tab the progress bar of a running card is an estimate against a fixed duration per size
(S 12, M 25, L 60, epic 120 minutes), not this team's history. In the graph each light is a card and a
line means one waits for the other: hover for the card, click to open it, drag to rearrange. A merge
throws confetti. Motion is off for people who ask their system for reduced motion.

## What the other tabs show

| Tab | Panel | What it shows |
|---|---|---|
| Overview | Key numbers | Cards shipped out of all (cancelled and superseded cards are not counted), first-try pass rate, tokens today against the daily caps, billed model cost this month against `monthly_usd`. |
| Overview | Tokens per day | The last 7 days by vendor, with a table view. |
| Overview | Cost by team | With a studio: this month's cost per team. |
| Overview | Vendors | Per vendor over 7 days: cards built, the share that passed their first review round with no defect (a review is matched to the build by commit), corrections filed against its builds, median build minutes, and tokens ("not recorded" when there are none). |
| Overview | Plan limits | Per vendor: tokens today and since Monday next to `daily_tokens` and `monthly_usd`, with a bar when a cap exists and "no cap set" when not. |
| Overview | Control repo traffic | Commits per day for 7 days, heartbeat or other, from one `git log` of the local clone, kept for 5 minutes. GitHub is not asked. |
| Overview | Running now | One row per run, by machine: time and tokens against the card's budget, the last event and the state. A bar changes colour at 80% of the budget and again at 100%. Empty rows are free agent slots. |
| Overview | Machines | Status (online, paused, or silent for N minutes), vendors, agent slots in use and what the machine is doing. Agent slots are never shown over full: a review that runs on a review slot, or beyond the agent slots, is counted as "+ N reviews". |
| Overview | Feature progress | Done and total cards per planned feature and per child, for features with open work. A correction is never a row: it counts inside the card it corrects. Finished and cancelled features are one collapsed count. |
| Production | Milestones | Open milestones and lanes with done counts, due and freeze dates, forecast and status. Finished ones are one collapsed "Finished (N)" line. |
| Production | Burn-up | Done against scope per day for one milestone. Lanes have none. |
| Production | Critical path | The open cards that the most other cards wait on. Hidden when there are none. |
| Production | Cost by feature, Cost by milestone | The ten most expensive features of the last 30 days, with the lifetime list behind "Show all". A correction's cost counts under the card it corrects. |
| Build & QA | Recent failed quality gates | The latest runs whose metrics missed a budget, with the value and the rule. |
| Build & QA | Trends | One chart per metric of a series with its budget line, over the last 30 runs. A series whose only metric is `exit_code` is not drawn. |
| Assets | Locks held, Previews | The locks from `work lock`, and up to 24 images recorded as artifacts of recent runs. One line says so when there are none. |

## What the dashboard exposes on the network

- **Address.** The server listens on 127.0.0.1 only, so other computers cannot connect to it.
- **Reading.** The page, its JSON and its images need no token: any program on this machine can read
  them. Every request must carry a `Host` header of `127.0.0.1:<port>` or `localhost:<port>`, which is
  what a browser sends when you open one of those two addresses. A request for the JSON (`/api/state`,
  `/api/task`, `/api/jobs`) that carries an `Origin` header must name the same address there. Anything
  else gets `403` with the message
  `not allowed: this dashboard answers only at http://127.0.0.1:<port>/ and http://localhost:<port>/`,
  so a page on another site cannot read the board through a browser on this machine. On port 80 a
  browser leaves the port out, and `127.0.0.1` and `localhost` are accepted as well.
- **Through a tunnel or a proxy.** A request that arrives under another host name or another port is
  refused for the same reason, unless you name that address with `--allow-host`. The flag is
  repeatable and takes the host exactly as the browser shows it in its address bar:
  `host` when the URL has no port (`https://` on 443, `http://` on 80) and `host:port` when it has
  one. A value matches that one `Host` header, in any letter case, and nothing else: `myhost` does
  not match `myhost:8765`. An empty value, `*`, a wildcard, a space, a scheme or a path is refused
  when the command starts, with one line that says so. A request under an allowed name can read
  every page, the JSON and the images, and its `Origin`, when present, must be an allowed name too.
  It cannot act: the page served there is the view-only page (no buttons, as with `--read-only`),
  and `POST /api/action` accepts only this machine's own two names. Two examples:

  ```text
  # read the board from a phone on your tailnet: `tailscale serve --bg 8765` publishes it over
  # HTTPS on 443, so the browser sends no port
  work dashboard --allow-host myhost.tailnet-name.ts.net

  # an SSH forward whose local port differs from the dashboard's:
  #   ssh -L 9000:127.0.0.1:8765 <host>      then open http://localhost:9000/
  work dashboard --allow-host localhost:9000
  ```

  Anyone who can reach that address can read the whole board, and the dashboard asks them for no
  token. Allow only an address you control, such as a tailnet name, and not a public one. An SSH
  forward that uses the same port number on both sides (`ssh -L 8765:127.0.0.1:8765 <host>`) needs
  no flag: the page is then at `http://127.0.0.1:8765/` on your side too, and its buttons work once
  you open the link with the key that `work dashboard` printed on the other machine.
- **Actions.** The only request that changes anything is a `POST` to `/api/action`. It needs a token
  that only the served page carries, the same `Host` header, and an `Origin` header that, when
  present, names the same address. Anything else gets `403 not allowed`.
- **Read-only.** With `--read-only` no token is issued, the page has no buttons, and every `POST` is
  answered with `405`. Reading is checked in the same way.
- **Content.** The page shows what Workcard already records in the control repo and the queue. It
  holds no environment values, `env_from` sources or keys, and the JSON is redacted before it is
  served. Images are served only from `[artifacts] path` and the Workcard home.
- **Offline.** The charts are inline SVG, and the page loads no scripts or styles from other sites. The
  one exception is an artifact stored as an `https://` link: the browser loads that image from its
  address.

For a demo, point the dashboard at synthetic data, such as a sandbox kept by `work demo --keep`, and not
at a client's repo.

## See also

- [Review and accept work](review-and-accept.md)
- [Approve a milestone](approve-a-milestone.md)
- [States, outcomes and event names](../reference/states.md)
- [Security](../explanation/security.md)

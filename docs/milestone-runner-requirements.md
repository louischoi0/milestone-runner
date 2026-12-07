# Milestone runner — requirements and architecture (draft)

Status: **DRAFT 2026-11-30, revised the same day** (dev branch landing at each milestone close, push ban on `main` only, kdbs 3.5.* store), written by CLA in a claude.ai session. Nothing
built. The repository facts below were read in a fresh clone of
`louischoi0/ckdbs` on `main` at `41da315b` (main checkout, no worktree).

**The system in one sentence:** a service on the operator's always-on host
reads the ckdbs milestone register, runs the milestones that are not yet
closed one at a time through Claude Code in workflow mode, and shows the
milestones, their stages, their issues and the gates waiting for the
operator on a web page that is easy to read.

---

## 1. Ground truth already in the repository

The runner adds no planning format of its own. It reads the formats the
repository already has.

| source | what it gives | tag |
|---|---|---|
| `instructions/milestones.md` | one row per milestone order: id, status, last, written, opened, closed, landed, tag, title, order path (113 rows) | [source-read] `instructions/milestones.md:56-65` @ `41da315b` |
| status vocabulary | `written`, `open`, `paused`, `closed`, `closed-narrow`, `closed-paper`, `abandoned`, `branch-only` | [source-read] same lines |
| each work order's `Status:` header | the status that wins over the register row ("each order's status header is the authority") | [source-read] `instructions/milestones.md:4-6` @ `41da315b` |
| work order `## 6. Stages` | planned stages `XX-S0..Sn`, each with its title and its operator items | [source-read] `instructions/v3.2.0/workorder-et-sync-only-what-was-written.md:265-298` @ `41da315b` |
| work order `## 8. Stage log` | the stages that have actually landed | [source-read] same file `:300` |
| operator items `XX-Q*`, `XX-R*` and `raft-marks-*.md` | open decisions and the marks that settled them | [design] (format differs between orders; the parser must accept that) |
| `docs/inflight/known-gaps.md` | known gaps, grouped under `###` headings | [source-read] 58 headings @ `41da315b` |
| `CLAUDE.md` Session Workflow | worktree, `critics-developer` per step, full suite per feature, overhead measured per milestone, **push only on the word** | [source-read] `CLAUDE.md:319-363` @ `41da315b` |
| `docs/rules/rule-workflow-mode.md` + `intermediary-agent`, `reporter-agent` | the existing outer loop over the `cws` task server: explicit activation only, **one milestone per run**, iteration 1 plans and does not build | [source-read] `rule-workflow-mode.md:13,26,34` @ `41da315b` |

At `41da315b`, 11 rows are not closed: `DY` open; `CH, CR, EC, ED, EI, EJ,
EK, EL, ES` written; `CM` branch-only.

---

## 2. Requirements

### 2.1 Functional

| id | requirement |
|---|---|
| F1 | Read the milestone register and every work order it points to from a fresh `git fetch` of **`origin/dev`**, never from a cached copy or from conversation memory. `main` is not read for progress (`docs/rules/rule-dev-branch.md` rule 7). |
| F2 | Build a **queue** of milestones that are not closed. The order of the queue is set by the operator (§6 Q1); the register's `last` order is only the default. |
| F3 | Run **one milestone at a time**. The next one does not start until the current one is closed, paused or abandoned (the half-landed rule). |
| F4 | Inside a milestone, run the stages in their written order, one Claude Code run per stage, in a worktree named for the milestone, on a work branch cut from `origin/dev`. |
| F4a | **Land on `dev` at every milestone close, without waiting.** A milestone's stages accumulate on its work branch `wf-<letter>` (pushable at any time as a backup). When the close gates pass — full suite green, reviews applied, overhead measured — the work branch is merged into `dev` with `--no-ff` and `origin dev` is pushed immediately. Nothing is cut from, synced with, merged into or pushed to `main`. A rejected push is resolved by merging `origin/dev`, re-running the gates and retrying; never a force push. Rule: ckdbs `docs/rules/rule-dev-branch.md` @ `4eb48a535`. |
| F5 | Start Claude Code in **workflow mode by explicit request**, naming the work order file, so `intermediary-agent` and the project's own subagents do the work. The runner does not write a second rulebook. |
| F6 | **Stop and wait for the operator** at every point the repository already reserves for the operator's word: opening a `written` order, an open operator item (`Q`/`R`) a stage depends on, a decision with quiet-wrong risk, Pushing `dev` is not one of them; merging into `main` is the operator's and is outside the runner. |
| F7 | Stop the chain on a failed `critics-developer` review, a red suite, an unrun suite or a measured regression. Report which. Never report an unrun step as a pass. |
| F8 | Accept the operator's answers from the web page (approve, reject, mark an item, pause, resume, skip, reorder) and pass them to the waiting run. |
| F9 | Record every run: session id, prompt, start/end, exit status, cost, turns, the commits it made, and the full event stream. |
| F10 | Resume an interrupted run from its session id after a crash or reboot of the host. |
| F11 | Notify the operator (phone push) when a run is waiting for a decision, has failed a gate, or has finished a milestone. |

### 2.2 Web page — what it must show

| id | requirement |
|---|---|
| W1 | **Board**: every milestone as a card grouped by status, with id, title, stage progress (`3 / 6`), and a badge when it waits for the operator. |
| W2 | **Milestone page**: the stages as a timeline (planned → running → review → suite → landed), the commit of each landed stage, the operator items with their state, and links to the work order on GitHub. |
| W3 | **Live run view**: the current stage's output streamed as it happens, folded by tool call, with the last error at the top. |
| W4 | **Issues**: one list with a type filter — known gaps, open operator items, review findings and gate failures from runs — each linked to its milestone and its source line. |
| W5 | **Inbox**: everything waiting for the operator, oldest first, each answerable on the page. |
| W6 | **History**: finished runs with duration, cost and outcome; filter by milestone. |
| W7 | Readable on a phone (one column, no horizontal scroll) as well as on a desktop. |

### 2.3 Non-functional

| id | requirement |
|---|---|
| N1 | The repository (`origin/dev`) is the single source of truth for milestones and stages. The runner's database is an index and a run log; it can be rebuilt from the repository plus the run log. |
| N1a | **All indexing and state storage uses kdbs 3.5.*.** No SQLite, no other database. The store is a separate kdbs server built from the newest `v3.5.z` tag on `main` (today `v3.5.1` @ `b95be2e86`), never from the `dev` tree the runner is changing, on its own port and data directory. Moving to a newer `v3.5.z` is the operator's act. |
| N2 | One host, one active run. Benchmarks need a quiet host, so a milestone close that measures runs with nothing else on the machine. |
| N3 | Every run has a turn limit, a cost limit and a wall-clock limit. Exceeding one stops the run and posts an inbox item. **Changed by the operator, 2026-12-02: the cost figure warns and stops nothing** (`RUNNER_COST_WARN_USD`, `docs/work-queues-and-workers.md` §9). An API key at its usage limit and a plan with no usage left are another matter and are not changed by this. |
| N4 | The Claude Code run gets only the tools the Session Workflow needs (`--allowedTools` / SDK permission callback). A push to `main` is refused by the permission callback on every path; any other ref may be pushed. |
| N5 | API key header on every request (the `cls` pattern); the page is not exposed without an access layer in front (§4.6). |
| N6 | No secrets in logs or on the page (API keys, tokens are masked before storage). |
| N7 | Agent SDK and `claude -p` usage on a subscription draws on a separate monthly Agent SDK credit from 2026-06-15; the page shows usage against that budget. [design] — verify the current terms before relying on them. |

---

## 3. Architecture

```
                ┌──────────────────────── host (always-on Linux) ─────────────────────────┐
                │                                                                         │
 GitHub  ◀──────┤  ① Repo sync ──▶ ② Parser ──▶ ③ State store (kdbs v3.5.z, KWP)          │
 (origin/dev)   │                                   ▲      │                              │
                │                                   │      ▼                              │
                │                        ④ Orchestrator (state machine, single worker)    │
                │                                   │      ▲                              │
                │                                   ▼      │ events                       │
                │                        ⑤ Executor ── Claude Agent SDK ── Claude Code    │
                │                                   (worktree per milestone)              │
                │                                                                         │
                │  ⑥ API + web (FastAPI, SSE) ◀── ③ ──▶ ⑦ Notifier (push)                  │
                └──────────────────────────────────┬──────────────────────────────────────┘
                                                   │ HTTPS (tunnel + access layer)
                                               browser / phone
```

### 3.1 ① Repo sync

- `git fetch origin` on a timer (60 s, provisional) and after every run.
- A read-only mirror of `origin/dev` for parsing; the executor works in its own worktree.
- A change to `origin/dev` triggers a re-parse; nothing else does. A move of `main` is ignored.

### 3.2 ② Parser

- Register: the table rows of `milestones.md` (columns 2-11 as the file's own
  query section numbers them).
- Work order: the `Status:` line, `## 6. Stages` bullets matching
  `**XX-Sn title**`, `## 8. Stage log` entries, operator item ids `XX-Q\d+`,
  `XX-R\d+` and their mark state.
- Known gaps: each `###` heading of `docs/inflight/known-gaps.md` with its
  owning milestone where the heading names one.
- **Parse failures are shown, not hidden.** An order whose sections do not
  match the patterns appears on the board with a "parse" badge and the raw
  section text, rather than being dropped.

### 3.3 ③ State store — kdbs v3.5.z

A dedicated kdbs server, reached over KWP/1 (`docs/spec/protocol.md`; the
Python client is `tools/kwp.py`). Tables:

| table | key | holds |
|---|---|---|
| `milestone` | id | status, dates, title, order path, queue position, parsed commit |
| `stage` | (milestone, stage) | title, planned order, state, landed commit |
| `item` | (milestone, item) | operator item text, state (open / marked), mark source |
| `issue` | id | type (gap / item / review / gate / store), title, source path:line, milestone |
| `run` | id | milestone, stage, session id, worktree, start, end, outcome, cost, turns |
| `event` | (run, seq, part) | the SDK message stream, one row per chunk |
| `approval` | id | what is asked, by which run, answer, who, when |

What the engine's surface obliges at `v3.5.1` (each to be re-checked at R0):

- **Every tuple is fixed-length** (invariant 13); a `varchar` spills to the
  var-heap past `inline_cell_width` (64 by default). Event payloads are
  stored as `varchar` chunks of a bounded size per row (`part`), the bound
  `[provisional]` until R0 measures it. [source-read]
  `docs/spec/heap-and-tuple.md:114-128` @ `41da315b`
- **No `FLOAT`**; cost is stored as `DECIMAL`, times as `TIMESTAMP`
  (microseconds, UTC). [source-read] `docs/spec/types.md:14-17` @ `41da315b`
- **`NOW()` is not accepted in an `INSERT` value**; the runner supplies
  timestamps. [source-read] `docs/spec/types.md:21` @ `41da315b`
- Ids are `int64` issued by the runner; no reliance on a sequence.
- Anything the runner needs that v3.5.z refuses or gets wrong is recorded as
  an `issue` of type `store` and reported as a kdbs finding, not worked
  around with a second database.

The store's server is a process on the same host. During a milestone
close that measures, the runner stops writing anything but the run's own
events, and §6 Q9 decides whether the store must be stopped altogether.

### 3.4 ④ Orchestrator

One worker, one active milestone. Per milestone:

```
queued ─▶ wait:open-word ─▶ planning ─▶ stage[k]:running ─▶ stage[k]:review ─▶ stage[k]:suite
   ▲                                          │   ▲                                 │
   │                                          ▼   │ next stage                      ▼
   │                                   wait:operator-item ◀──────────────── stage[k]:landed (wf-<letter>)
   │                                                                                │ last stage
   │                                                                                ▼
   │                                                             close:measure ─▶ merge+push dev ─▶ closed      
   │
   └── paused / blocked:gate-failed / blocked:budget  (all leave by operator action only)
```

- Every `wait:*` and `blocked:*` state creates an inbox item and a push
  notification.
- On start-up the orchestrator rebuilds its position from the DB and the
  repository (the stage log is the truth for what landed), then resumes the
  run by session id if it was mid-stage.
- Selection of the next milestone: the first queued row whose order is not
  `branch-only` and whose open items do not block S0.

### 3.5 ⑤ Executor

- **Claude Agent SDK (Python)** rather than `claude -p` text parsing: it gives
  structured messages for the live view, a permission callback for N4, and
  session resume for F10. [design]
- One worktree per milestone, created from `origin/main`, named for the
  milestone (`CLAUDE.md` step 1).
- The prompt for each stage is short and fixed: activate workflow mode, the
  work order path, the stage id, "stop and report at the land step". The
  work order and `CLAUDE.md` carry everything else.
- When the run asks the operator a question, the executor turns it into an
  inbox item and blocks the run until the answer comes back from the page.
- Limits per run: turns, cost, wall clock (N3).

### 3.6 ⑥ API and web

- FastAPI; Server-Sent Events for the live view and for board updates.
- Pages W1-W7, rendered server-side (htmx or plain templates) to keep the
  page light on a phone; no build step required.
- Access: Cloudflare Tunnel with Cloudflare Access in front, under the
  existing `kdbs.dev` zone (e.g. a `runner.` subdomain), plus the API key for
  scripted calls. [design]

### 3.7 ⑦ Notifier

- Push on: waiting for the operator, gate failed, budget exceeded,
  milestone closed.
- Channel left open (§6 Q6).

---

## 4. Relation to what already exists

| existing | role here |
|---|---|
| `cws` task server + `intermediary-agent` / `reporter-agent` | The loop **inside** a run. The runner is the loop **over** milestones: it chooses the milestone, starts workflow mode on it, and watches. Whether the runner reads milestone/task progress from `cws` instead of its own DB is §6 Q2. |
| `cls` (agent dispatch server, web UI, md work logs) | Same host, overlapping needs (session tracking, terminal output on the web, answering a question from the web). The runner could be built as a module of `cls` rather than as a new service — §6 Q3. |
| Claude Code GitHub Actions | Not used: milestone closes need the operator's host for build-release and benchmarks. |

---

## 5. Build order (proposal)

| step | delivers | exit |
|---|---|---|
| R0 | Parser + kdbs v3.5.z store (schema, KWP client, chunked events) + read-only board and milestone page (W1, W2, W4 for known gaps) | the board matches `milestones.md` row for row |
| R1 | Executor for one stage, started by hand from the page; live view (W3), run history (W6) | one stage of a `written` exploratory order run end to end, stopped at the land step |
| R2 | Orchestrator + inbox (W5) + approvals + resume after restart | a host reboot mid-stage resumes the same session |
| R3 | Queue across milestones, the milestone-close merge and push to `dev`, notifications | two milestones accumulate on `dev` in sequence with every operator gate answered from the phone |
| R4 | Budgets, cost view, access layer hardening | limits stop a run and post an inbox item |

---

## 6. Open questions for the operator

| id | question | CLA default |
|---|---|---|
| Q1 | Queue order: by the register's `last`, by letter, or a list the operator sets on the page? | operator-set list, register order as the initial fill |
| Q2 | `cws` keeps its own task store; does it move onto the kdbs store too, or does the runner only read it? | settled for the runner (kdbs, N1a); `cws` read-only for now |
| Q3 | New service, or a module of `cls`? | module of `cls` if its session/web layer is already running on the host; otherwise new |
| Q4 | Pushing `dev` needs no word (settled 2026-11-30). Opening a `written` order: with or without the word? | with the word, as the orders' status lines state today |
| Q5 | Host: the 24-hour development PC, the Fedora VM on the Mac, or EC2? Benchmarks at milestone close need the quiet host. | the 24-hour PC |
| Q6 | Notification channel: phone push, email, Slack, Telegram? | phone push |
| Q7 | Budget per run and per month? | set after R1 measures a real stage |
| Q8 | Do exploratory orders (`CH`, `EI`, `EJ`, `EK`) enter the queue, or only orders with build stages? | they enter; they stop at their first operator item |
| Q9 | During a measuring milestone close, does the store's kdbs server keep running (quiet but alive) or stop? | stop it; buffer events in memory and flush after |

---

## 7. Two work queues and worker processes (2026-12-01)

Supersedes F3 and N2 where they say "one": the unit is now a queue.
The specification as built is `docs/work-queues-and-workers.md`.

### 7.1 Decisions of the operator

| id | decision |
|---|---|
| D1 | The main process exists once, on the main server only. |
| D2 | The queue's scheduler runs as a worker on the main server and on another server at the same time. |
| D3 | A worker is its own process, on the main server too. |
| D4 | The web page has a dropdown, queue 0 or queue 1, chosen before the queue button. The default is queue 0, the main server's scheduler. |
| D5 | The queues are independent: one queue never blocks the other's work. |
| D6 | The form: the dropdown also applies to Go ahead; "Queue again" returns an item to its own queue; an item can be queued while its queue's worker is offline; a job is in one queue at a time. |
| D7 | Landing on `dev` from two queues: continuity of the work comes first; the policy is relaxed towards a separate merge gate. Direction only, the design is §7.4. |

### 7.2 What changes in §2

| id | now reads |
|---|---|
| F3 | One milestone at a time **per queue**. A queue's next milestone starts when its current one's run has ended. A run that ends asking for the operator is kept on its milestone as an alert and does not hold the queue, unless its item was queued as blocking (operator, 2026-12-05; docs/work-queues-and-workers.md §3.3); the other queue is not held. |
| N2 | One host, one active scheduler run: each queue's worker is on its own host, so a measuring milestone close still has a quiet host. |
| N1a | Only the main process reads and writes the kdbs store. A worker reaches main over HTTP and holds no store connection. |
| N5 | A worker shows a token of its queue, good for `/api/worker/` only; a session's `msync` shows a token derived from it, good for the milestone status API only. Neither is the web page's API key. |

### 7.3 Architecture as built [CLA's design, built]

```
 main server                                   other server
 ┌──────────────────────────────────────┐      ┌───────────────────────────┐
 │ main (runner serve)                  │      │                           │
 │  web, sync, store, queue state, hub  │◀─────┤ worker, queue 1           │
 │        ▲                             │ HTTP │  flow + executor + claude │
 │        │ HTTP (loopback)             │ (TCP)│  ckdbs clone, worktrees   │
 │ worker, queue 0                      │      └───────────────────────────┘
 │  flow + executor + claude            │
 └──────────────────────────────────────┘
```

- The connection is always opened by the worker (poll, ordered writes, queue
  calls); main opens none. A worker needs no listening port.
- `claim` in main is the only step that takes an item, under that queue's lock.
- Run, event and approval ids are issued by main only.
- A restart of main ends no session: workers keep their writes and send them
  when main is back; main rebuilds its view of a run from the store.
- A restart of a worker ends its queue's session; main marks it `lost` when
  the worker reports again, and that queue resumes it on the same host.
- A worker whose code differs from main's is refused (the tool policy is
  judged in the worker).

### 7.4 Merge gate for parallel landing [CLA's proposal, not built]

Today a run merges its work branch into `dev` and pushes `dev` itself (F4a).
With two queues the second push is rejected and the session has to merge
`origin/dev` and re-run its gates inside its own run. Proposal:

- A milestone run ends at "work branch `wf-<id>` complete, its own gates
  green, branch pushed". It does not merge into `dev`. The queue goes on to
  its next milestone at once (continuity, D7).
- Main keeps a **landing queue**: one entry per finished work branch, in the
  order the runs finished. One landing at a time, whatever the queue.
- The **merge gate** is its own run: merge `origin/dev` into the branch,
  build, run the suite on the merged tree, then `--no-ff` into `dev` and
  push. A red gate does not pause either work queue; it posts an inbox item
  for that milestone.
- Open: on which host the merge gate runs (a third worker role, or whichever
  worker is idle); whether a later milestone may be cut from an unlanded
  branch; whether the close measurement is the milestone run's or the gate's;
  the matching change to ckdbs `docs/rules/rule-dev-branch.md`, which is the
  operator's.

## 8. Projects, repositories, skills and the autopilot (2026-12-06)

### 8.1 What the operator asked for [operator, 2026-12-06]

- The runner is not ckdbs-only: the operator chooses the project from a dropdown in the header, a setting of
  the whole runner.
- A **Repos** tab: the project's main repository and its sub repositories, each named by its URL; a
  directory on this host, when one is set, is shown under the URL.
- Skills per repository, added and managed on that page; a repository's own skills are registered as they
  are found.
- The project's orchestration session (the assistant) coordinates with these skills.
- An **autopilot**: the operator writes a goal (the furthest aim), and the orchestration session works
  toward it with the skills: it places sessions on the workers, manages the queues and processes the
  milestones.

### 8.2 As built [CLA's design, built 2026-12-06; not deployed]

| Part | What |
|---|---|
| Store | `project`, `repo`, `skill`, `setting` (the whole store's). A project's own tables (`PROJECT_TABLES`: the index of its main repository, its milestones' status, history, alerts, memos) are the store's with the prefix `p<slot>_`; the first project (slot 0, made at the first start from `RUNNER_REPO_URL` / `RUNNER_BRANCH`) has no prefix and keeps every row the runner had. `queue_item.project`, `run.project`, `chat_msg.project` (NULL = the first project). |
| Scope | `runner/projects.py` `Sites`: one `Site` a project (its store view, mirror, syncer, status). A request works on the project the header chose, or on the one it names (`X-Runner-Project`: the assistant's reads, a session's msync via `RUNNER_PROJECT`). |
| Queues | A queue and its worker serve every project; an item and a run carry their project. A page shows the chosen project's items, and `others` (the assistant's `other_projects`) what else a queue holds. The milestone-id check across queues is per project. |
| Worker | A run of another project gets that project's repository: `RUNNER_REPO_DIR_<KEY>`, else the directory main has for it, else `~/workspaces/<name>`, else a clone made under `RUNNER_REPOS_DIR` (`~/bench-runs/orchestration/repos`); its worktree is `.claude/worktrees/wf-<id>` there, cut from the project's branch. The prompt names the integration branch and the sub repositories. |
| Repos page | `/repos`: repositories (URL, branch, directory on this host, Rescan, Remove for a sub), their skills (on/off, View, Edit and Remove for one added here), Add a sub repository, New project. A skill found in a repository (`.claude/skills/<name>/SKILL.md`, `.claude/commands/<name>.md`) is registered on; one gone is taken out; read every 5 min from a directory here, every 30 min through a fetch otherwise. A skill added on the page is a file under `<data>/skills/`. |
| Alerts | The bar lists every project's alerts; one of another project carries its name and switches the header when followed. |
| Assistant | One process for every project: main hands it the next question of any project, with the project's repositories and its skills that are on (id, name, description) in the system prompt. Tools added: `board`, `project`, `skill` (one skill's text). |
| Autopilot | On/off: the header's switch next to the project choice. Goals: the Goals page (`/goals`), a list in the operator's order (add, edit, move, done, drop, reopen, remove; table `goal`); the autopilot works on the first open goal, and `project.goal` holds its text. Settings on the Goals page: model, every (2–60 min), "Queue with auto gate"; the board shows the state and the goal worked on now. While on, main hands the assistant a tick when one is due; a tick reads the state and the skills, does `act` (allowed: `queue_add`, `queue_edit`, `queue_move`, `queue_dequeue`, `queue_requeue`, `queue_pause`, `session_prompt`, `run_prompt`, `run_interrupt`, `run_resume`, `ms_event` note, `sync_new`) and reports in the Assistant tab; `goal_done` closes the goal worked on now and the next tick works on the next open goal (none left: the autopilot is done); `goal_done` with `reached = false` keeps the goal open with why and switches the autopilot off. Refused: an approval, a milestone's status, an alert (no queueing of a milestone whose alert is open), a paused queue, a run's auto gate, a stop. `auto_gate` of what it queues is the panel's setting, `blocking` is off. |
| Publish | The first project's only (the header's Publish button is hidden for another). |

Constraint: the board reads `instructions/milestones.md` and the work orders it names, in the form ckdbs
uses, and a working session's prompt follows ckdbs's workflow-mode rules (CLAUDE.md, `docs/rules/`).
Effect: another project's board is empty unless its repository keeps that form; its skills, its
assistant and its autopilot work all the same, but the autopilot has no milestone to queue.

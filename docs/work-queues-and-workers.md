# Work queues and workers — specification

Status: **built 2026-12-01 (KST)**, commit `fb185df` on branch
`two-queue-workers`. Written by CLA. The decisions marked *operator* are the
operator's; everything else is CLA's design as built. What is not built or
not verified is listed in §11.

This document is the specification of the two-queue extension of the
milestone runner: the processes, the queue's rules, the protocol between the
main process and a worker, the tokens, the store changes, the configuration
and the set-up of a worker on another server. The requirements it comes from
are `docs/milestone-runner-requirements.md` §7.

---

## 1. Decisions of the operator

| id | decision |
|---|---|
| D1 | The main process exists once, on the main server only. |
| D2 | The queue's scheduler runs as a worker on the main server and on another server at the same time. |
| D3 | A worker is its own process, on the main server too. |
| D4 | The web page has a dropdown, queue 0 or queue 1, chosen before the queue button. The default is queue 0, the main server's scheduler. |
| D5 | The queues are independent: one queue never blocks the other's work. |
| D6 | The dropdown also applies to Go ahead; "Queue again" returns an item to its own queue; an item can be queued while its queue's worker is offline; a job is in one queue at a time. |
| D7 | Landing on `dev` from two queues: continuity of the work first, a separate merge gate. Direction only; not built (§11). |

---

## 2. Processes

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

| process | command | where | owns |
|---|---|---|---|
| main | `python -m runner serve` | main server, once | the web page and JSON API, the `origin/dev` sync, the only connection to the kdbs store, every queue's state, the ids, the workers' API |
| worker | `python -m runner worker` | one per queue; queues 0 and 1 on the main server, queue 2 on the other server | that queue's flow, the ckdbs worktrees on its host, the Claude Code sessions, the tool policy's judgement |

Rules:

- Main starts no Claude Code session.
- A worker holds no store connection. It reaches main over HTTP only.
- Every connection is opened by the worker. Main opens none, so a worker
  needs no listening port.
- One worker per queue. A queue's token identifies its worker (§6).

| module | role |
|---|---|
| `runner/scheduler.py` | `Scheduler`: one queue's state and the operator's operations (main). `QueueSet`: the queues of main. `QueueLoop`: the flow (worker). |
| `runner/hub.py` | `Hub`: main's side of the workers — run mirrors, commands, ids, the worker API's logic |
| `runner/worker.py` | `Worker`: the worker process — flow, executor, ordered outbox, command poll |
| `runner/wire.py` | the JSON codec, the code fingerprint, the msync token |
| `runner/executor.py` | `Executor`: sessions; belongs to one queue |
| `runner/web/app.py` | pages, the operator's API, `/api/worker/*`, the token checks |

---

## 3. Queues

### 3.1 Identity

Queues are numbered `0 .. RUNNER_QUEUES-1` (default 2). Queue 0 is the main
server's. Labels come from `RUNNER_QUEUE_LABELS` (default
`main server,server 1`).

### 3.2 Store

| table | column | type | meaning |
|---|---|---|---|
| `queue_item` | `queue` | `varchar(16) NULL` | the queue number as text; NULL = queue 0 |
| `run` | `worker` | `varchar(16) NULL` | the queue whose worker ran the run; NULL = queue 0 |
| `scheduler` | (row) | — | one row per queue, `id = queue + 1` |

Both columns are added by `Store.ensure_schema()` at the start of main
(`ALTER TABLE ... ADD COLUMN`, into a spare slot). Rows written before the
change have NULL and read as queue 0; the `scheduler` row `id = 1` is queue
0's. Nothing is migrated. A reader gets an int `queue` on every `queue_item`
and `run` row.

### 3.3 Rules of one queue

- One item runs at a time. The flow takes the head, starts a run for it and
  goes on when that run is finished.
- End marker `MILESTONE <id> closed` / `STAGE <id> landed` → the item is
  `done`, the session is stopped, the next item starts.
- End marker `stopped`, or a failed run → the item is `failed`, and its
  **milestone asks for the operator** (operator, 2026-12-05): that is kept
  on the milestone alone, as one row of `ms_attention` (the milestone, when,
  the item, its run and queue, the item's outcome as the reason), and every
  page shows it as an alert. The queue is **not** paused: its next item
  starts. A milestone works in its own worktree on its own branch, so the
  next one does not start over a half-landed one.
- A run the operator stopped → the item is `stopped`; no alert (it is the
  operator's own act), and the queue goes on.
- **Blocking** (an item's setting, beside auto gate; off unless set): an
  item queued with `blocking` on keeps the rule from before 2026-12-05.
  When it ends `failed` or `stopped`, **this queue** pauses until the
  operator resumes it. A failed one is flagged as well.
- The alert of a milestone goes when the operator answers it: the milestone
  is queued again (**Queue again**, or a new item), its status is set on its
  page, it is closed (by a session too), or the alert is dismissed.
- A run waiting for the operator with its session open (auto gate off, a
  held approval) holds this queue's flow: a worker runs one session at a
  time. It is in the alert as well (`waiting`), read live, not stored.
- Pause and resume are per queue.

### 3.4 Rules across queues

- Nothing a queue does holds another queue: its pause, its failure, its
  waiting run, its offline worker (D5).
- A job (milestone, scope) is in at most one queue (D6). `enqueue` refuses a
  job that is `queued` or `running` in any queue.
- A milestone has one active run across all workers: it has one worktree on
  one host. A head item whose milestone has an active run elsewhere waits
  (`waiting_on` says why); it does not start a second run.
- A run is resumed on the worker that ran it, and "Queue again" returns an
  item to its own queue: the session files and the worktree are on that
  host.

### 3.5 Item states

```
 queued ──claim──▶ running ──finish──▶ done | failed | stopped
    ▲                 │
    └── lost run / worker restart (resume_of, resume_mode = resume)
 failed | stopped | removed ──Queue again──▶ queued (resume_mode = handoff)
```

`claim` (main, under that queue's lock) is the only step that takes an item:
it marks the head `running` with `run_id` NULL and returns it. An edit, a
move or a dequeue therefore cannot race a start. The flow then starts the run
and records `run_id`.

---

## 4. The flow (`QueueLoop`)

Every `TICK_S` = 3 s, or at once when main wakes it:

1. The worker is stopping → nothing.
2. `running_item()` returns an item → watch it:
   - its run is not in this worker and it has no `run_id` → adopt the
     milestone's active run if there is one; otherwise back to `queued`;
   - its run is gone → `queued`, `resume_of = run_id`, `resume_mode = resume`;
   - idle or interrupted with an end marker → `finish(done | failed)`, then
     stop the session (the item ends first: a lost answer in between must
     not be read as a stop by the operator);
   - `lost` → `queued` to resume; `stopped` → `finish(stopped, pause)`;
     anything else not active → `finish(failed, pause)`. `pause` is the
     flow's word that the item did not end well; main pauses the queue for
     it only when the item is blocking (§3.3).
3. Otherwise `claim()`; with an item, start its run (`resume` session for
   `resume_mode = resume`, a handoff for `handoff`), then
   `item_update(run_id=...)`. A start that fails → `finish(failed, pause)`.

At its start a flow calls `recover_running()`: an item left `running` by the
previous worker process goes back to `queued` to resume.

---

## 5. Protocol between a worker and main

Transport: HTTP/1.1 over TCP, `POST`, JSON bodies. Base URL: the worker's
`RUNNER_MAIN_URL`. Header `X-Worker-Token: <the queue's token>` on every
request. Timestamps travel as `{"$dt": "<ISO 8601>"}` (`runner/wire.py`).

| status | meaning for the worker |
|---|---|
| 200 | done |
| 400 | malformed request (a defect in the worker or a version skew) |
| 401 | missing or wrong token |
| 409 | refused: other code than main's, a run of another queue, an unknown method |
| 503 | main's store is unavailable; retried |
| transport error, 5xx | main unreachable; retried with backoff (≤ 10 s) |

### 5.1 `POST /api/worker/poll`

Presence, reconciliation and commands. Held open by main for up to `wait`
seconds (≤ 15) until a command exists; released at once when main stops.

Request:

| field | meaning |
|---|---|
| `boot` | a random id of this worker process |
| `fingerprint` | SHA-256 over the worker's `runner/*.py`, 16 hex digits |
| `name`, `host` | shown on the page |
| `wait` | seconds to hold the poll |
| `api_billing` | is a usable API key file on this host |
| `status` | `{last_tick, last_error}` of the flow |
| `runs` | `{run id: summary}` of the worker's active runs |

Main, in order:

1. `fingerprint` differs from main's → 409. A worker must run main's commit:
   the tool policy is judged in the worker.
2. Every run in `runs` gets a mirror; a missing one is rebuilt from the
   store (its row and its stored events).
3. `boot` differs from the one main knew (a new worker process, or main
   itself restarted) → reconcile: every run of this queue the store holds as
   active and `runs` does not list becomes `lost`, resumable.
4. The worker is online. Offline = no poll for `STALE_S` = 40 s.

Response: `{"commands": [...]}`.

| command | fields | the worker does |
|---|---|---|
| `wake` | — | runs a tick of its flow now |
| `start` | `id`, `args` (mkey, mid, sid, order_path, note, resume_of, handoff_of, auto_gate, model, billing) | starts a run; answers with a `result` op |
| `send` | `run`, `text` | a prompt to the session |
| `interrupt` | `run`, `then` (optional) | interrupts the turn. With `then` ("interrupt and say", 2026-12-05): the text is given to the session as a prompt once the interrupted turn has ended (the worker waits up to 15 s for that end); with no turn running nothing is interrupted and the text is a plain prompt |
| `stop` | `run` | stops the session |
| `auto_gate` | `run`, `on` | switches auto gate |
| `answer` | `run`, `aid`, `allow`, `note` | answers an approval |

A command is delivered once. Main refuses a command for a run that is not
active or whose worker is offline (the operator's request gets 409).

### 5.2 `POST /api/worker/ops`

The worker's writes, in order. Request: `{"ops": [[name, ...args], ...],
"runs": {run id: summary}}`. Response: `{"applied": n, "error": text | null}`.

Main applies the ops in order and stops at the first one its store cannot
take now; the worker removes the `n` applied ones and sends the rest again.
Every op is safe to repeat. An op that is malformed or not this queue's is
dropped and counted as applied.

| op | args | main does | repeat |
|---|---|---|---|
| `run_insert` | run row | inserts the run with this queue as its worker; creates the mirror | skipped when the row exists |
| `run_update` | run id, fields | updates the row and the mirror (`session_id, state, outcome, ended_at, cost, turns, errors, auto_gate, model, model_used, events`) | idempotent |
| `run_set_model` | run id, model, model used | updates both | idempotent |
| `event` | run id, seq, body | issues the event ids, stores the event, appends it to the mirror, sends it to the page's streams | skipped when `seq` ≤ the mirror's last seq |
| `run_end` | run id | ends the page's streams of that run | idempotent |
| `approval_insert` | approval row | inserts it | skipped when the id exists |
| `approval_answer` | id, answer, note, at | updates the row | idempotent |
| `ms_apply` | mkey, kind, fields | records a milestone status event (`MsState.apply`) | may record a second history row |
| `result` | command id, ok, payload | answers a `start` command: `{run}` or `{error, type}` | ignored when nobody waits |

After the ops, `runs` updates the mirrors' fields that have no column:
`finished_marker`, pending approvals, `last_error`, `auto_continues`,
`billing`.

Worker side (`Outbox`): batches of ≤ 200 ops; kept in memory while main is
unreachable, up to 200 000 ops, beyond which the oldest events are dropped
and counted; a head op main's store refuses 30 times in a row is dropped and
logged. Before the flow says something about a run (`item_update`, `finish`)
it waits up to 2 s for the outbox to empty, so a run's own rows precede it.

### 5.3 `POST /api/worker/rpc`

Request `{"m": method, "a": {args}}`. The queue is the token's.

| method | args | result |
|---|---|---|
| `new_id` | `kind`: `run` \| `approval` (`event` ids are issued inside the `event` op) | `{id}` — ids are issued by main only; a run id is its start time in ms, never reused |
| `running_item` | — | `{item}` — this queue's `running` item or null |
| `claim` | — | `{}` (paused, empty, one already running), `{waiting: why}`, or `{item, milestone: {mid, order_path}, resume: {id, session_id}}` |
| `item_update` | `qid`, `fields` (`run_id, started_at, outcome, state=queued, resume_of, resume_mode`) | `{}`; only on this queue's running item |
| `finish` | `qid`, `state` (`done` \| `failed` \| `stopped`), `outcome`, `pause` | `{}`; `pause` says the item did not end well: main pauses this queue only, and only for a blocking item; `failed` raises the milestone's alert; a repeated call is ignored |
| `recover_running` | — | `{requeued: n}` |

---

## 6. Tokens

| credential | who holds it | header | opens |
|---|---|---|---|
| web API key (`RUNNER_API_KEY`) | the operator, the browser's session cookie, scripts | `X-API-Key` / cookie | the pages and the operator's API. Not `/api/worker/*`. |
| worker token (one per queue) | main (`RUNNER_WORKER_TOKEN_<n>`) and that queue's worker (`RUNNER_WORKER_TOKEN`) | `X-Worker-Token` | `/api/worker/*` only, as that queue |
| msync token | a worker's sessions, in their environment | `X-Msync-Token` | `/api/ms`, `/api/ms/*` and `GET /api/queue` only |

- A worker token is at least 24 characters and differs from the web API key;
  one that is not is ignored by main.
- The msync token is `HMAC-SHA256(worker token, "msync-v1")`. A session never
  sees its worker's token. The worker sets `RUNNER_URL` (main) and
  `RUNNER_MSYNC_TOKEN` in every session's environment; `bin/msync` uses the
  token when it is set and the web API key otherwise.
- A queue without a token on main has no worker: nothing can connect for it.

---

## 7. Web

| place | behaviour |
|---|---|
| milestone page, form | **Queue** dropdown: `Queue 0 — <label>` selected, `Queue 1 — <label>`; an offline worker is marked `(worker offline)` and stays selectable |
| **Into queue** | `POST /m/{key}/queue`, form field `queue` (missing = 0; outside the range = 400); the job joins that queue; a job already in a queue = 409 |
| **Go ahead** | `POST /m/{key}/run`, same field; starts now on that queue's worker; worker offline = 409. The milestone page has no button for it since 2026-12-03 (operator): a run started beside a queue does not hold that queue back, so two sessions ran on one host; the page starts work with **Into queue** only |
| **Resume** (run page) | on the worker that ran the run, whatever the form says |
| **Queue again** | back to the head of the item's own queue |
| board | a panel per queue: worker online/offline, state, pause banner with its own resume button, the sessions of that queue's worker, its queued items |
| queue page | a section per queue with its own pause/resume and items; one history list, each item with its queue |
| milestone page, **Change status** | `POST /api/milestones/{key}/status`, `{"status", "note"}` (operator, 2026-12-03). The status is recorded as the operator's event, and the queues follow it: `paused`, `closed`, `closed-narrow`, `closed-paper` and `abandoned` stop the milestone's active run (its session is kept) and take its items out of the queues - `removed` for `paused` and `abandoned`, `done` for a closed one - **without pausing the queue**, so its next item starts; `open`, `written` and `branch-only` leave the queues as they are. Nothing is changed when the run's worker is offline or the item is only being started (409). Which statuses take a milestone out is CLA's reading of "the milestone moves to match the input" |
| header, publish icon | a dialog of what origin holds that `main` lacks, to tick (operator, 2026-12-03): `dev`; each branch merged into `dev` since `main` (the commit that was merged); each `wf-*` head not on `dev`; other heads not on `dev`. A branch merges whole, so a row names the other rows it contains. **Hook**: a tag name (and message) - the tag is made annotated on the merged `main`, and `main` and the tag go in one `git push --atomic`. `GET /api/publish/preview`, `POST /api/publish` `{"picks": [{"id", "sha"}], "tag", "message"}`; a row that moved on origin since it was shown, or a tag origin already has, is refused (400). `main` is merged back into `dev` only when `main` had commits `dev` lacked and everything ticked is on `dev` (`runner/web/publish.py`) |
| board, **Prompt** box | tabs choose where a prompt goes (operator, 2026-12-05): **Assistant** - the conversation with the assistant (`runner/chat.py`); one tab per **working session** open now, named by its milestone. In a session's tab the box shows that session's latest lines (its run's stream, the last 200 events, then the new ones), the tool calls it holds for the operator (Allow / Deny), its state, auto gate, **Interrupt** and **Stop run**; what is typed goes straight to the session, no model in between. A session at work reads a prompt between two tool calls and nothing is cut (`docs/session-handoff.md`); with **Interrupt the running turn first** the turn is cut and the prompt starts the next one. A handoff gives the milestone a new run: the tab stays on the milestone and follows it. The milestone page's live banner links to its tab (`/?s=<key>#chat`) |
| `GET /api/sessions` | `{"sessions": [{mkey, run, sid, queue, label, online, state, outcome, auto_gate, model, finished, started_at, pending}]}`: every working session open now, across the workers |
| `POST /api/sessions/{key}/prompt` | `{"text", "interrupt": bool}` to the milestone's active run, whichever run that is; no active run, or its worker offline = 409. `POST /api/sessions/{key}/interrupt` interrupts it. The operator's key or cookie only: not a worker's, a session's msync or the assistant's token |
| `POST /api/runs/{id}/interrupt` | optional `{"text"}`: interrupt and say |
| `GET /runs/{id}/stream` | `tail=n`: only the last n events that exist now, then the new ones |
| the assistant | reads: `queues` (each with its worker), `sessions`, `progress`, `milestone`, `run` (with its pending approvals), `out_of_queue`. It changes nothing itself: each change is a proposal the operator confirms. Proposals (`chat.ACTIONS`): the queue ones (`queue_pause`, `queue_resume`, `queue_requeue`, `queue_dequeue`, `queue_move`, `queue_add`, `queue_edit`), the session ones (`run_prompt`, `run_interrupt` with an optional prompt, `session_prompt` by milestone with an optional interrupt, `run_stop`, `run_auto_gate`, `run_approval`, `run_resume`), `ms_event`, `ms_status`, `sync_new`. Not publishing to main. A prompt in a proposal is at most 700 bytes (the proposals of an answer share one 1400-byte cell); a longer one is typed in the session's tab |
| every page, the alert | a bar under the header (operator, 2026-12-05): the milestones that ask for the operator now, each with its kind (`stopped`: a failed item, stored; `waiting`: an open session that waits for an answer or an approval, read live), the time in KST and the reason. It is served with the page and polled every 10 s (`static/attn.js`); the tab's title carries the count. The board's card and the milestone page's head carry a badge |
| milestone page, **Needs you** | above the work status: when, which queue and run, the reason (the item's outcome), and the last text the run's session wrote (its report, with what it asks), read from the stored events. **Queue again** puts the item back at the head of its queue; **Dismiss** clears the alert and changes nothing else |
| `GET /api/attention` | `{"attention": [{mkey, kind, at, at_kst, reason, run, item, queue, label}]}` |
| `POST /api/attention/{key}/clear` | the operator dismisses a milestone's alert; none open = 409. The operator's key or cookie only |
| **Blocking** | a checkbox beside **Auto gate** in the milestone page's **Into queue** form (`blocking=on`), and in a queued item's settings on the milestone and queue pages (`POST /api/queue/{id}/edit`, `{"blocking": bool}`). Stored in `queue_item.blocking` (`on` or NULL). Queued items and the running one show a `blocking` badge |
| milestone page, times | the tags carry their time in KST (operator, 2026-12-05): a stage's `landed` and `in progress` (the first `stage-landed` / `stage-started` event), the milestone's `opened`, `closed` and `landed` in the work status line and in Facts (the latest event of that kind), an operator item's `marked` or `open` (the author time of the commit that last changed its row in the work order, `git blame` at the snapshot's commit), and the History list |
| `POST /api/scheduler` | `{"paused": bool, "queue": n}`; `queue` missing = 0 |
| `GET /api/queue` | `{"queues": [status, ...]}`; queue 0's fields also at the top level (msync ping, older scripts) |

---

## 8. Failures

| event | what happens |
|---|---|
| main restarts or is deployed | No session ends. Workers keep their writes and retry; at their next poll main rebuilds its view of each live run from the store and the worker's summary. |
| main is unreachable for a while | Sessions go on. No new item is claimed. An approval waits. Writes are kept in the outbox (§5.2). |
| the store's process is killed or exits (2026-12-01: a session's `pkill -x kds_server`, meant for its own test servers) | Its unit restarts it after 2 s (`Restart=always`). Main answers 503 meanwhile; workers keep their writes and send them when it is back; no session ends. The policy refuses a `pkill`, `killall` or `kill $(pgrep ...)` whose name or pattern the store matches, and tells the session to kill by pid or by its own path. |
| a worker restarts or is deployed | Its active runs end as `lost` (the session is saved on that host). Its flow puts the running item back to `queued`; the same queue resumes the session. The other queue and main are not touched. |
| a worker's host is away | Its queue shows `worker offline`. Its items stay queued and its running item stays as it is; nothing moves to another queue. When the worker reports again, the rule above applies. |
| a worker runs other code than main | Refused (409); the queue's panel shows why. |
| main's store refuses a write | The worker retries the same op; after 30 refusals it drops that op and logs it. |

---

## 9. Configuration

Main (`~/.config/milestone-runner/web.env`, mode 0600, and the unit):

| variable | default | meaning |
|---|---|---|
| `RUNNER_QUEUES` | 2 | number of queues (1..8) |
| `RUNNER_QUEUE_LABELS` | `main server,server 1` (deployed: `renoir,gogh,mone`) | labels, comma separated |
| `RUNNER_MEASURE_LOCK` | — | worker: path of `bin/mlock`; stated in every session's prompt (§12) |
| `RUNNER_WORKER_TOKEN_<n>` | — | queue n's token |

Worker (`~/.config/milestone-runner/worker-<queue>.env`, mode 0600, and the unit):

| variable | default | meaning |
|---|---|---|
| `RUNNER_QUEUE` | 0 | the queue; the unit sets it from the instance name |
| `RUNNER_MAIN_URL` | `http://127.0.0.1:8740` | how this host reaches main |
| `RUNNER_WORKER_TOKEN` | — (required) | this queue's token |
| `RUNNER_WORKER_NAME` | the host name | shown on the page |
| `RUNNER_CKDBS_DIR` | `~/workspaces/ckdbs` | the ckdbs clone the worktrees are added to |
| `RUNNER_ANTHROPIC_KEY_FILE` | `~/.config/milestone-runner/anthropic.key` | API billing on this host |
| `RUNNER_ANTHROPIC_FALLBACK_KEY_FILE` | `~/.config/milestone-runner/anthropic-fallback.key` | optional second key, 0600 like the first. A session on API billing whose credit runs out (the CLI's `billing_error`) is closed and handed off to a new session on the next credential: main key -> fallback key -> the subscription. The old session cannot write its handoff without credit, so the new one asks it by resuming it on the new credential (`docs/session-handoff.md`'s resumed handoff) |
| `RUNNER_MAX_TURNS`, `RUNNER_MAX_WALL_S` | 300, 14400 | limits per session. At the wall-clock limit a turn that is running is interrupted and the run stays, waiting for the operator; a session whose work already ended with its marker and that only waits (a run resumed from the run page, which no queue's flow stops) is closed instead, as `stopped` with its `finished: ...` outcome |
| `RUNNER_COST_WARN_USD` | 30 | a session's cost past this, and past each multiple of it, is a warning in the run's events (the run page's issue list, the worker's log), read at a turn's end. It stops nothing and the session is not told (operator, 2026-12-02); `0` = no warning. `RUNNER_MAX_BUDGET_USD`, the name from when the figure ended a session, is still read when this one is not set |
| `RUNNER_CLI_BUFFER_MB` | 64 | the largest single message read from the claude CLI, MiB. The SDK's default is 1, and the CLI's answer to an Edit carries the whole file: an edit of a file over 1 MiB ended the run (`unreadable output from the claude CLI`, 2026-12-02) |
| `RUNNER_SESSION_MAX_S`, `RUNNER_SESSION_WAIT_S`, `RUNNER_MAX_SESSIONS` | 7200, 5400, 8 | a session older than 2 h is handed off to a new one; what is running then is waited for; sessions in a row on one job (`docs/session-handoff.md`) |
| `RUNNER_STAGE_TEST_MIN`, `RUNNER_MILESTONE_TEST_MIN` | 25, 80 | the time budget for tests and measurements stated in every session's prompt, minutes per stage and per milestone |

Units: `deploy/systemd/milestone-runner.service` (main),
`deploy/systemd/milestone-runner-worker@.service` (instance = queue).

---

## 10. Set-up

### 10.1 Main server

```sh
# ~/.config/milestone-runner/web.env: RUNNER_WORKER_TOKEN_0, _1, _2
# ~/.config/milestone-runner/worker-0.env: RUNNER_WORKER_TOKEN=<queue 0's>
ln -s ~/workspaces/orchestration/deploy/systemd/milestone-runner-worker@.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart milestone-runner            # adds the two store columns at its start
systemctl --user enable --now milestone-runner-worker@0
```

A restart of the old single-process main ends its active session
(resumable); worker 0 resumes it when it connects. From then on a restart of
main ends none.

### 10.2 The other server (queue 2)

Paths are fixed by the unit, relative to the home directory.

1. **The same commit of this repository** at `~/workspaces/orchestration`
   (a worker with other `runner/*.py` is refused), Python ≥ 3.11:
   ```sh
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
2. **What a session uses:**
   - a ckdbs clone at `~/workspaces/ckdbs` with its toolchain on the unit's
     PATH (`~/.local/bin`, `~/.cargo/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`);
   - the `claude` CLI at `~/.local/bin/claude`, logged in;
   - the operator's `~/.claude/CLAUDE.md` and `~/.claude/settings.json`,
     copied from the main server (a session there otherwise runs under other
     global rules);
   - `ln -s ~/workspaces/orchestration/bin/msync ~/.local/bin/msync`;
   - git credentials for ckdbs that work without a prompt (sessions push
     `wf-<id>` and `dev`): check with
     `GIT_TERMINAL_PROMPT=0 git -C ~/workspaces/ckdbs push --dry-run origin dev`;
   - `~/bench-runs` on a disk path (`df -T ~/bench-runs`);
   - for API billing on this host, `~/.config/milestone-runner/anthropic.key` (0600).
3. **A path to main.** Main listens on `127.0.0.1:8740` only. CLA's proposal
   (not run): an ssh forward from the other server, so the unit's default
   URL holds and the token travels encrypted.
   ```ini
   # ~/.config/systemd/user/milestone-runner-link.service
   [Unit]
   Description=ssh forward to the milestone runner main
   After=network-online.target
   [Service]
   ExecStart=/usr/bin/ssh -N -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -L 127.0.0.1:8740:127.0.0.1:8740 <user>@<main server>
   Restart=always
   RestartSec=5
   [Install]
   WantedBy=default.target
   ```
   Any other path works by setting `RUNNER_MAIN_URL` in `worker-2.env`; over
   an untrusted network it must be `https://`.
4. **The token**, moved without printing it:
   ```sh
   mkdir -p ~/.config/milestone-runner
   ssh <user>@<main server> "grep '^RUNNER_WORKER_TOKEN_2=' ~/.config/milestone-runner/web.env | cut -d= -f2-" \
     | (umask 077; sed 's/^/RUNNER_WORKER_TOKEN=/' > ~/.config/milestone-runner/worker-2.env)
   ```
5. **The units:**
   ```sh
   ln -s ~/workspaces/orchestration/deploy/systemd/milestone-runner-worker@.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now milestone-runner-link        # with the ssh forward
   systemctl --user enable --now milestone-runner-worker@1
   loginctl enable-linger $USER
   ```
6. **Check:** `journalctl --user -u milestone-runner-worker@1 -f` shows
   `connected to main at ... as queue 2`; the board's Queue 2 panel is online
   with the worker's name.

| the worker's log / the panel says | cause | do |
|---|---|---|
| `HTTP 401` | wrong token | step 4 again |
| `HTTP 409 ... its code (x) is not main's (y)` | another commit | the same commit on both |
| `ConnectError` | no path to main | step 3 |

### 10.3 Updating the code

Main and every worker move to the same commit together; a worker left on the
old one is refused. Restarting main ends no session; restarting a worker
ends its queue's session, which that queue resumes.

---

## 11. Verified, not verified, not built

Verified on 2026-12-01 (KST), on the main server, against a throwaway kdbs
v3.5.2 store:

| what | how | result |
|---|---|---|
| queues, protocol, tokens | `pytest` with `RUNNER_TEST_STORE_PORT` | 170 passed (159 passed, 11 skipped without a store) |
| two sessions at once, one per queue | real processes over TCP, real Claude sessions in two scratch clones | runs 1796113477965 (queue 1) and 1796113477968 (queue 0) in parallel; 9 events each stored |
| main restarted under two live workers | SIGTERM, start | both workers reconnected; main's stop took 0.21 s |
| a worker restarted under a real session | SIGTERM, start | run 1796114909403 `lost`; run 1796114950139 resumed the same session |
| the store columns on real data | a copy of the live store | `queue_item.queue`, `run.worker` added; 28 items and 25 runs read as queue 0 |

Not verified:

- a worker on another host (both workers ran on the main server's loopback);
- a poll held open through the public tunnel, and whether an access layer in
  front of it lets a worker through;
- the ssh forward unit of §10.2.

Not built:

- **The merge gate** (D7). CLA's proposal is in
  `docs/milestone-runner-requirements.md` §7.4: a milestone run ends at its
  work branch complete and pushed; main keeps a landing queue; a merge gate
  run merges `origin/dev`, builds, runs the suite and pushes `dev`, one
  landing at a time; a red gate pauses no work queue. Until it is built each
  run merges and pushes `dev` itself, and the later of two is rejected and
  merges `origin/dev` inside its own run.
- A disk spool for the outbox: writes kept while main is away are in the
  worker's memory and are lost if the worker process dies (its session ends
  with it, and is resumed).
- Moving an item to another queue.
- Sending an access layer's service token from a worker.


---

## 12. Three queues (2026-12-02, operator)

The operator's order: queues 0 and 1 are workers on the main server, the
queue that was 1 (the other server, no worker yet) is 2. Names, the
operator's: 0 `renoir`, 1 `gogh`, 2 `mone` (`RUNNER_QUEUE_LABELS`).
Deploying it renumbers the stored rows of the old queue 1 to queue 2
(`queue_item.queue`, `run.worker`, the `scheduler` row `id` 2 to 3), so the
items waiting for the other server stay there.

Two workers share one host, which conflicts with N2 (a worker per host; a
measurement needs a quiet host). The operator chose to add the second worker
with a measurement lock (stage 2):

- `bin/mlock measure -- <cmd>` takes the host exclusively; `bin/mlock build -- <cmd>`
  takes it shared (builds and tests together, never during a measurement).
  A kernel `flock` on `~/bench-runs/orchestration/mlock/`; a second file
  orders the waiters, so a measurement is not starved by builds that keep
  arriving. Waiting never fails (operator): every `--wait-s` (1800) without the lock, a warning goes to stderr and the wait goes on.
- Every session's prompt states it (`RUNNER_MEASURE_LOCK`), with 10% of the waiting
  time counted against the time budget (operator, 2026-12-02).
- Advisory: a command not run through `mlock` takes no part, and a session
  that ignores the prompt can still disturb a measurement. The policy does not
  enforce it.
- Both workers use one ckdbs clone (one local `dev`); their fetches and
  worktree adds take turns (a flock in the clone's git dir).

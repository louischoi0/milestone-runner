# Milestone runner

Reads the ckdbs milestone register and its work orders from `origin/dev`,
indexes them in a dedicated kdbs v3.5.2 store, and shows them on a web page.
Design: [`docs/milestone-runner-requirements.md`](docs/milestone-runner-requirements.md).

**Built: R0 only** (§5): parser, kdbs store, read-only board (W1),
milestone page (W2), issues (W4: known gaps, open operator items, parse
problems, store findings). No Claude Code run is started and nothing is
pushed to ckdbs; R1-R4 are not built.

## Layout

| path | role |
|---|---|
| `runner/repo.py` | ① bare mirror holding only `refs/remotes/origin/dev`; files read with `git show` |
| `runner/parser.py` | ② register, work orders (Status header, Stages, Stage log, Q/R items, Marks), known gaps |
| `runner/store.py` | ③ kdbs store over KWP/1: schema, snapshots, chunked text, escaping |
| `runner/kwp.py` | KWP/1 client, vendored verbatim from ckdbs `tools/kwp.py` @ `v3.5.2` |
| `runner/sync.py` | fetch every 60 s; re-parse only when `origin/dev` moved |
| `runner/web/` | ⑥ FastAPI + Jinja templates, SSE board refresh, API key (N5) |
| `scripts/store.sh` | build / start / stop the store server (development) |
| `deploy/` | store config and systemd user units |

## Run

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
scripts/store.sh build          # kds_server from ckdbs tag v3.5.2, on disk under ~/bench-runs/orchestration
scripts/store.sh start          # 127.0.0.1:15440
.venv/bin/python -m runner sync # first fetch + parse + snapshot
.venv/bin/python -m runner check   # R0 exit: board matches milestones.md row for row
.venv/bin/python -m runner serve   # http://127.0.0.1:8740
```

As services: link `deploy/systemd/*.service` into `~/.config/systemd/user/`
and `systemctl --user enable --now milestone-runner-store milestone-runner`.

Environment: `RUNNER_DATA_DIR` (default `~/bench-runs/orchestration/runtime`),
`RUNNER_STORE_PORT` (15440), `RUNNER_WEB_HOST` (127.0.0.1), `RUNNER_WEB_PORT`
(8740), `RUNNER_API_KEY` (required for a non-loopback bind),
`RUNNER_FETCH_INTERVAL_S` (60), `RUNNER_KEEP_SNAPSHOTS` (3).

## Work queues and workers

Specification (processes, queue rules, the worker protocol, tokens, set-up of
the other server): [`docs/work-queues-and-workers.md`](docs/work-queues-and-workers.md).
A session older than 2 hours is handed off to a new one, and every session's
prompt states the time budget for tests (25 minutes per stage, 80 per
milestone): [`docs/session-handoff.md`](docs/session-handoff.md).

There are two work queues. The **main process** (`runner serve`) exists once,
on the main server: the web page, the store, the queues' state. It starts no
Claude Code session. Each queue has a **worker process** (`runner worker`):
queue 0's on the main server, queue 1's on the other server. A worker runs
its queue's scheduler flow and its sessions, one milestone at a time, and the
two queues are independent: a queue that is paused, waiting for the operator
or whose worker is offline does not hold the other.

On a milestone's page the **Queue** dropdown chooses queue 0 (the default,
the main server's) or queue 1; **Into queue** puts the job in that queue and
**Go ahead** starts it at once on that queue's server.

A worker connects to main over HTTP (TCP, opened by the worker): it polls
for commands, sends its runs' events and asks for the head of its queue.
Main never connects to a worker, and only main touches the kdbs store. A
restart of main ends no session; a restart of a worker ends its own queue's
session, which that queue resumes.

| path | role |
|---|---|
| `runner/scheduler.py` | `Scheduler` (a queue's state and the operator's operations, in main) and `QueueLoop` (the flow, in the worker) |
| `runner/hub.py` | main's side of the workers: run mirrors, commands, ids, `/api/worker/*` |
| `runner/worker.py` | the worker process: flow, executor, ordered outbox, command poll |
| `runner/wire.py` | JSON with timestamps, the code fingerprint, the msync token |

```sh
# main server: ~/.config/milestone-runner/web.env (0600)
RUNNER_API_KEY=...
RUNNER_WORKER_TOKEN_0=<random, 24+ characters>
RUNNER_WORKER_TOKEN_1=<another>
# each server: ~/.config/milestone-runner/worker-<queue>.env (0600)
RUNNER_WORKER_TOKEN=<that queue's token>
RUNNER_MAIN_URL=<how this server reaches main>     # the other server only
```

```sh
systemctl --user enable --now milestone-runner-worker@0     # main server
systemctl --user enable --now milestone-runner-worker@1     # the other server
```

The other server needs the same commit of this repository (a worker running
other code is refused), a ckdbs clone at `RUNNER_CKDBS_DIR` with its
toolchain, a logged-in `claude` CLI, and `bin/msync` on the sessions' PATH.
Environment: `RUNNER_QUEUES` (2), `RUNNER_QUEUE_LABELS` (`main server,server 1`),
`RUNNER_WORKER_TOKEN_<n>` (main), `RUNNER_QUEUE`, `RUNNER_MAIN_URL`,
`RUNNER_WORKER_TOKEN`, `RUNNER_WORKER_NAME` (worker).

## Tests

```sh
.venv/bin/python -m pytest -q                               # parser + pure store helpers
RUNNER_TEST_STORE_PORT=<throwaway kdbs port> .venv/bin/python -m pytest -q   # + live store, queues, workers
```

## kdbs v3.5.2 limits met (recorded as `store` issues)

- A text parameter containing `'` cannot be bound: text is stored with `%`
  and `'` percent-escaped.
- A value over 8144 bytes is refused: long text is split into `text_chunk` rows.
- A deleted key is not reusable before a `PURGE`: snapshot keys are never reused.

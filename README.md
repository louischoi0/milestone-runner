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

## Tests

```sh
.venv/bin/python -m pytest -q                               # parser + pure store helpers
RUNNER_TEST_STORE_PORT=<throwaway kdbs port> .venv/bin/python -m pytest -q   # + live store round trip
```

## kdbs v3.5.2 limits met (recorded as `store` issues)

- A text parameter containing `'` cannot be bound: text is stored with `%`
  and `'` percent-escaped.
- A value over 8144 bytes is refused: long text is split into `text_chunk` rows.
- A deleted key is not reusable before a `PURGE`: snapshot keys are never reused.

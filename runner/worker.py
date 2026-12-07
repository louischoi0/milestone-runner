"""WORKER: one work queue's scheduler flow and its Claude Code sessions.

A worker is its own process, one per queue: queue 0's on the main server,
queue 1's on the other server. It is the only place a session runs. It
reaches the main process over HTTP (TCP, opened by the worker; see hub.py)
and never touches the kdbs store:

- the queue's flow (scheduler.QueueLoop) asks main for the head of its
  queue and reports how each item ended;
- the executor's writes (runs, events, approvals, milestone status) go into
  an ordered outbox that is sent in batches. While main is unreachable the
  sessions go on and the outbox grows; it is sent when main is back, so a
  restart or a deploy of main ends no session;
- a poll, held open by main, brings the operator's commands: a Go ahead
  start, a prompt, an interrupt, a stop, an approval's answer.

Environment: RUNNER_QUEUE (0), RUNNER_MAIN_URL (http://127.0.0.1:8740),
RUNNER_WORKER_TOKEN (required; the same value main holds as
RUNNER_WORKER_TOKEN_<queue>), RUNNER_WORKER_NAME (the host name),
RUNNER_CKDBS_DIR, RUNNER_ANTHROPIC_KEY_FILE and the run limits
(RUNNER_MAX_TURNS, RUNNER_COST_WARN_USD, RUNNER_MAX_WALL_S, RUNNER_SESSION_MAX_S,
RUNNER_SESSION_WAIT_S, RUNNER_MAX_SESSIONS, RUNNER_STAGE_TEST_MIN, RUNNER_MILESTONE_TEST_MIN,
RUNNER_CLI_BUFFER_MB).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx

from . import wire
from .billing import ApiKey
from .executor import ACTIVE_STATES, Executor, default_cli_path, limits_from_env
from .scheduler import QueueLoop

log = logging.getLogger("runner.worker")
BATCH_OPS = 200
POLL_WAIT_S = 15
OUTBOX_MAX = 200_000        # ops kept while main is away; beyond it the oldest events are dropped
HEAD_RETRIES = 30           # a write main's store keeps refusing is dropped after this many tries


class LinkError(Exception):
    """Main could not be reached, or answered with a server error."""


class LinkRefused(Exception):
    """Main refused the request (4xx): repeating it does not help."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status, self.detail = status, detail


@dataclass
class WorkerConfig:
    queue: int
    main_url: str
    token: str
    name: str
    ckdbs_dir: Path
    key_file: Path
    fallback_key_file: Optional[Path] = None

    @staticmethod
    def load() -> "WorkerConfig":
        token = os.environ.get("RUNNER_WORKER_TOKEN") or ""
        if len(token) < 24:
            raise SystemExit("RUNNER_WORKER_TOKEN is required (at least 24 characters): the value main holds "
                             "as RUNNER_WORKER_TOKEN_<queue>")
        home = Path.home()
        port = os.environ.get("RUNNER_WEB_PORT") or "8740"
        return WorkerConfig(
            queue=int(os.environ.get("RUNNER_QUEUE") or "0"),
            main_url=(os.environ.get("RUNNER_MAIN_URL") or f"http://127.0.0.1:{port}").rstrip("/"),
            token=token,
            name=os.environ.get("RUNNER_WORKER_NAME") or socket.gethostname(),
            ckdbs_dir=Path(os.environ.get("RUNNER_CKDBS_DIR") or str(home / "workspaces" / "ckdbs")),
            key_file=Path(os.environ.get("RUNNER_ANTHROPIC_KEY_FILE")
                          or str(home / ".config" / "milestone-runner" / "anthropic.key")),
            fallback_key_file=Path(os.environ.get("RUNNER_ANTHROPIC_FALLBACK_KEY_FILE")
                                   or str(home / ".config" / "milestone-runner" / "anthropic-fallback.key")),
        )


class Link:
    """HTTP to main, with the worker's token."""

    def __init__(self, url: str, token: str, client: Optional[httpx.AsyncClient] = None):
        self.url = url
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0))
        self.headers = {wire.TOKEN_HEADER: token, "content-type": "application/json",
                        "accept": "application/json"}

    async def call(self, path: str, payload: dict, timeout: Optional[float] = None) -> Any:
        try:
            r = await self.client.post(self.url + path, content=wire.dumps(payload).encode(),
                                       headers=self.headers, **({"timeout": timeout} if timeout else {}))
        except (httpx.HTTPError, OSError) as e:
            raise LinkError(f"{type(e).__name__}: {e}") from e
        if r.status_code >= 500:
            raise LinkError(f"HTTP {r.status_code} from main")
        if r.status_code >= 400:
            try:
                detail = str(wire.loads(r.text).get("error", ""))
            except ValueError:
                detail = r.text[:200]
            raise LinkRefused(r.status_code, detail)
        return wire.loads(r.text) if r.text else {}

    async def rpc(self, method: str, **args) -> Any:
        return await self.call("/api/worker/rpc", {"m": method, "a": args})

    async def close(self) -> None:
        await self.client.aclose()


class Outbox:
    """The worker's writes to main, in order. `put` is called from the
    event loop and from the executor's threads."""

    def __init__(self, link: Link):
        self.link = link
        self.ops: deque = deque()
        self.dropped = 0
        self.last_error: Optional[str] = None
        self.summaries = lambda ids: {}     # set by the worker: run id -> summary
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake = asyncio.Event()
        self._head_fails = 0

    def put(self, name: str, *args) -> None:
        self.ops.append([name, *args])
        if len(self.ops) > OUTBOX_MAX:
            self._trim()
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._wake.set)

    def _trim(self) -> None:
        """Main has been away long: drop the oldest events, keep the rest."""
        kept, n = deque(), 0
        for op in self.ops:
            if op[0] == "event" and n < OUTBOX_MAX // 10:
                n += 1
            else:
                kept.append(op)
        self.ops, self.dropped = kept, self.dropped + n
        log.error("outbox over %d ops with main unreachable: dropped %d event(s)", OUTBOX_MAX, n)

    async def flush(self) -> bool:
        """Sends one batch. False when nothing could be sent."""
        if not self.ops:
            return True
        n = min(len(self.ops), BATCH_OPS)
        batch = [self.ops[i] for i in range(n)]
        touched = {op[1] if op[0] != "run_insert" else op[1]["id"] for op in batch
                   if op[0] in ("event", "run_update", "run_insert", "run_set_model")}
        r = await self.link.call("/api/worker/ops", {"ops": batch, "runs": self.summaries(touched)})
        done = int(r.get("applied", 0))
        for _ in range(done):
            self.ops.popleft()
        if done < n:        # main's store did not take the next one now
            self.last_error = r.get("error") or "main did not apply every write"
            self._head_fails = self._head_fails + 1 if done == 0 else 1
            if self._head_fails >= HEAD_RETRIES and self.ops:
                bad = self.ops.popleft()
                self.dropped += 1
                self._head_fails = 0
                log.error("write %s dropped after %d refusals by main's store: %s", bad[0], HEAD_RETRIES,
                          self.last_error)
            return False
        self._head_fails = 0
        self.last_error = None
        return True

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        delay = 0.5
        while True:
            try:
                ok = await self.flush()
            except LinkRefused as e:
                self.last_error, ok = str(e), False
                log.error("main refused the worker's writes: %s", e)
            except LinkError as e:
                self.last_error, ok = str(e), False
            if not ok:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10.0)
                continue
            delay = 0.5
            if self.ops:
                continue
            self._wake.clear()
            if self.ops:
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def settle(self, timeout: float = 2.0) -> bool:
        """Waits, briefly, until main has every write so far: what the flow
        says next about a run (its item's run id, its end) then follows the
        run's own rows instead of preceding them."""
        end = asyncio.get_running_loop().time() + timeout
        while self.ops and asyncio.get_running_loop().time() < end:
            self._wake.set()
            await asyncio.sleep(0.02)
        return not self.ops

    async def drain(self, timeout: float) -> bool:
        """Before the worker exits: send what is left, for at most `timeout` s."""
        try:
            async with asyncio.timeout(timeout):
                while self.ops:
                    try:
                        if not await self.flush():
                            await asyncio.sleep(0.3)
                    except (LinkError, LinkRefused):
                        await asyncio.sleep(0.3)
        except TimeoutError:
            pass
        return not self.ops


class WorkerStore:
    """The executor's store in a worker: every write goes to main through
    the outbox; nothing is read (ids come from main, and main reconciles
    the runs of a restarted worker itself)."""

    def __init__(self, outbox: Outbox):
        self.outbox = outbox

    def run_insert(self, r: dict) -> None:
        self.outbox.put("run_insert", r)

    def run_update(self, run_id: int, **f) -> None:
        self.outbox.put("run_update", run_id, f)

    def run_set_model(self, run_id: int, model: Optional[str], used: Optional[str] = None) -> None:
        self.outbox.put("run_set_model", run_id, model, used)

    def event_insert(self, eid_start: int, run_id: int, seq: int, body: str) -> int:
        self.outbox.put("event", run_id, seq, body)
        return 0

    def approval_insert(self, a: dict) -> None:
        self.outbox.put("approval_insert", a)

    def approval_answer(self, aid: int, answer: str, note: str, at) -> None:
        self.outbox.put("approval_answer", aid, answer, note, at)

    def runs(self, mkey: Optional[str] = None, limit: int = 200) -> list:
        return []

    def max_id(self, table: str) -> int:
        return 0


class WorkerMs:
    """Milestone status events of the worker's runs (executor._record)."""

    def __init__(self, outbox: Outbox):
        self.outbox = outbox

    def apply(self, mkey: str, kind: str, **kw) -> None:
        self.outbox.put("ms_apply", mkey, kind, kw)


class WorkerIds:
    """Run and approval ids, issued by main."""

    def __init__(self, link: Link):
        self.link = link

    async def run(self) -> int:
        return int((await self.link.rpc("new_id", kind="run"))["id"])

    async def approval(self) -> int:
        # An approval cannot be answered without main: wait for it.
        delay = 1.0
        while True:
            try:
                return int((await self.link.rpc("new_id", kind="approval"))["id"])
            except LinkError as e:
                log.warning("approval id: main unreachable (%s); retrying", e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)


class RemoteQueue:
    """The queue as the flow sees it (scheduler.QueueLoop's backend)."""

    def __init__(self, link: Link, outbox: Optional[Outbox] = None):
        self.link = link
        self.outbox = outbox

    async def _settle(self) -> None:
        if self.outbox is not None:
            await self.outbox.settle()

    async def running_item(self) -> Optional[dict]:
        return (await self.link.rpc("running_item")).get("item")

    async def claim(self) -> dict:
        return await self.link.rpc("claim")

    async def item_update(self, qid: int, **f) -> None:
        await self._settle()
        await self.link.rpc("item_update", qid=qid, fields=f)

    async def finish(self, qid: int, state: str, outcome: str, pause: bool) -> None:
        await self._settle()
        await self.link.rpc("finish", qid=qid, state=state, outcome=outcome, pause=pause)

    async def recover_running(self) -> int:
        return int((await self.link.rpc("recover_running")).get("requeued", 0))


class Worker:
    def __init__(self, cfg: WorkerConfig, executor: Optional[Executor] = None, link: Optional[Link] = None):
        self.cfg = cfg
        self.boot = uuid.uuid4().hex
        self.link = link or Link(cfg.main_url, cfg.token)
        self.outbox = Outbox(self.link)
        if executor is None:
            executor = Executor(WorkerStore(self.outbox), cfg.ckdbs_dir, limits_from_env(),
                                cli_path=default_cli_path(), queue=cfg.queue)
            executor.apikey = ApiKey(cfg.key_file, cfg.fallback_key_file)
        self.ex = executor
        self.ex.queue = cfg.queue
        self.ex.store = WorkerStore(self.outbox)
        self.ex.ms = WorkerMs(self.outbox)
        self.ex.ids = WorkerIds(self.link)
        self.ex.on_end = lambda run: self.outbox.put("run_end", run.id)
        # A session's msync reports to main, with a token good for that only.
        self.ex.extra_env = {"RUNNER_URL": cfg.main_url, "RUNNER_MSYNC_TOKEN": wire.msync_token(cfg.token)}
        self.outbox.summaries = self._summaries
        self.loop = QueueLoop(RemoteQueue(self.link, self.outbox), self.ex, cfg.queue)
        # A session handed off at its limit: the flow moves its item to the next run at once.
        self.ex.on_handoff = lambda run, succ: self.loop.wake()
        self.connected = False
        self.refused: Optional[str] = None
        self._tasks: list[asyncio.Task] = []
        self._starts: set = set()
        self.poll_wait = POLL_WAIT_S

    def _summaries(self, ids) -> dict:
        return {str(i): self.ex.runs[i].summary() for i in ids if i in self.ex.runs}

    def _api_billing(self) -> bool:
        key = getattr(self.ex, "apikey", None)
        try:
            return bool(key and key.status()["available"])
        except Exception:
            return False

    # -- commands from main --------------------------------------------------

    async def _start(self, cid: int, args: dict) -> None:
        try:
            run = await self.ex.start(**args)
            self.outbox.put("result", cid, True, {"run": run.id})
        except Exception as e:
            log.warning("start refused: %s: %s", type(e).__name__, e)
            self.outbox.put("result", cid, False, {"error": str(e), "type": type(e).__name__})

    async def handle(self, c: dict) -> None:
        op = c.get("op")
        if op == "wake":
            self.loop.wake()
            return
        if op == "start":       # may fetch and add a worktree: not in the way of the next command
            t = asyncio.create_task(self._start(int(c["id"]), dict(c.get("args") or {})))
            self._starts.add(t)
            t.add_done_callback(self._starts.discard)
            return
        run = self.ex.runs.get(int(c.get("run") or 0))
        if run is None:
            log.warning("command %s for run %s, which this worker does not have", op, c.get("run"))
            return
        try:
            if op == "send":
                await self.ex.send(run, str(c.get("text") or ""))
            elif op == "interrupt":
                await self.ex.interrupt(run, str(c["then"]) if c.get("then") else None)
            elif op == "stop":
                await self.ex.stop(run)
            elif op == "auto_gate":
                await self.ex.set_auto_gate(run, bool(c.get("on")))
            elif op == "answer":
                self.ex.answer(run, int(c["aid"]), bool(c.get("allow")), str(c.get("note") or ""))
            else:
                log.warning("unknown command %s", op)
        except (RuntimeError, KeyError) as e:
            log.warning("command %s on run %s not applied: %s", op, run.id, e)

    async def poll_once(self, wait: Optional[float] = None) -> list:
        wait = self.poll_wait if wait is None else wait
        live = [r for r in self.ex.runs.values() if r.state in ACTIVE_STATES]
        body = {"boot": self.boot, "fingerprint": wire.fingerprint(), "name": self.cfg.name,
                "host": socket.gethostname(), "wait": wait, "api_billing": self._api_billing(),
                "status": {"last_tick": self.loop.last_tick,
                           "last_error": self.loop.last_error or self.outbox.last_error},
                "runs": {str(r.id): r.summary() for r in live}}
        r = await self.link.call("/api/worker/poll", body, timeout=wait + 15)
        return r.get("commands") or []

    async def _poll(self) -> None:
        delay = 1.0
        while True:
            try:
                cmds = await self.poll_once()
            except LinkRefused as e:
                self.connected, self.refused = False, str(e)
                log.error("main refused this worker: %s", e)
                await asyncio.sleep(30)
                continue
            except LinkError as e:
                if self.connected:
                    log.warning("main unreachable: %s (the sessions go on; writes are kept)", e)
                self.connected = False
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10.0)
                continue
            if not self.connected:
                log.info("connected to main at %s as queue %s (%s)", self.cfg.main_url, self.cfg.queue, self.cfg.name)
            self.connected, self.refused, delay = True, None, 1.0
            for c in cmds:
                try:
                    await self.handle(c)
                except Exception:
                    log.exception("command %s failed", c.get("op"))

    # -- life ------------------------------------------------------------------

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self.outbox.run(), name="outbox"),
                       asyncio.create_task(self._poll(), name="poll")]
        self.loop.start()

    async def stop(self, drain_s: float = 8.0) -> None:
        """The worker is stopping: its active runs end as `lost` (their
        sessions stay resumable, on this host), and main is told."""
        await self.ex.shutdown()
        if self.loop.task is not None:
            self.loop.task.cancel()
        for t in list(self._starts):
            t.cancel()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, *( [self.loop.task] if self.loop.task else [] ), return_exceptions=True)
        if not await self.outbox.drain(drain_s):
            log.error("%d write(s) not sent to main before the stop", len(self.outbox.ops))
        await self.link.close()


async def serve(cfg: WorkerConfig) -> int:
    w = Worker(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker %s: queue %s, main %s, ckdbs %s, code %s", cfg.name, cfg.queue, cfg.main_url,
             cfg.ckdbs_dir, wire.fingerprint())
    w.start()
    await stop.wait()
    log.info("worker stopping")
    await w.stop()
    return 0


def main() -> int:
    return asyncio.run(serve(WorkerConfig.load()))

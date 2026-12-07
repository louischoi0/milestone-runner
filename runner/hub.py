"""HUB: the main process's side of its workers.

The main process starts no Claude Code session. Each work queue has a worker
process (worker.py), on this host or another one, and the worker comes to
main: it polls for commands, sends what its runs did, and asks for the head
of its queue. Main never opens a connection to a worker, so a worker needs
no listening port, and only main reads and writes the kdbs store.

To the web the hub looks like the executor it replaced: `runs` holds a
mirror of every run a worker reported (state, events, pending approvals),
and `start`, `send`, `interrupt`, `stop`, `answer` become commands for the
worker that owns the run.

  worker -> main   POST /api/worker/poll   presence, its live runs; answer: commands
                   POST /api/worker/ops    ordered writes: runs, events, approvals, status
                   POST /api/worker/rpc    its queue (claim, finish, ...), new ids
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import wire
from .billing import check_mode
from .executor import ACTIVE_STATES, check_model
from .msstate import EventError
from .scheduler import queue_label
from .store import Store, StoreError, chunks

log = logging.getLogger("runner.hub")
POLL_WAIT_S = 15.0          # how long a worker's poll is held open
STALE_S = 40.0              # no poll for this long: the worker is offline
START_TIMEOUT_S = 180.0     # a start fetches origin and may add a worktree
RUN_FIELDS = ("session_id", "state", "outcome", "ended_at", "cost", "turns", "errors", "auto_gate",
              "model", "model_used")
SUMMARY_FIELDS = ("session_id", "state", "outcome", "cost", "turns", "errors", "auto_gate", "billing",
                  "auto_continues", "model", "model_used", "finished_marker", "last_error")


class Refused(Exception):
    """A worker's request main does not accept (HTTP 409)."""


class MirrorRun:
    """A worker's run as main knows it. The attribute names are the
    executor's Run, which the pages and the API read."""

    def __init__(self, summary: dict, queue: int):
        self.id = int(summary["id"])
        self.queue = queue
        self.mkey = summary.get("mkey", "")
        self.project = summary.get("project") or None      # the project's key; None = the first project
        self.mid = summary.get("mid") or self.mkey.split(".")[0]
        self.sid = summary.get("sid", "")
        self.branch = summary.get("branch", "")
        self.worktree = summary.get("worktree", "")
        self.session_id = None
        self.state = "starting"
        self.outcome = None
        self.cost = None
        self.turns = None
        self.errors = 0
        self.auto_gate = False
        self.billing = "subscription"
        self.auto_continues = 0
        self.model = None
        self.model_used = None
        self.finished_marker = None
        self.last_error = None
        self.started_at = summary.get("started_at")
        self.ended_at = None
        self.pending: list[dict] = []
        self.events: list[dict] = []
        self.last_seq = -1
        self.subscribers: set = set()
        self.sync(summary)

    def sync(self, s: dict) -> None:
        for k in SUMMARY_FIELDS:
            if k in s:
                setattr(self, k, s[k])
        if "pending" in s:
            self.pending = list(s["pending"] or [])

    def update(self, f: dict) -> None:
        for k in RUN_FIELDS:
            if k in f:
                setattr(self, k, f[k])

    def end_stream(self) -> None:
        for q in list(self.subscribers):
            q.put_nowait(None)

    def summary(self) -> dict:
        iso = lambda v: v.isoformat() if hasattr(v, "isoformat") else v
        return {
            "id": self.id, "mkey": self.mkey, "mid": self.mid, "sid": self.sid, "branch": self.branch,
            "queue": self.queue, "project": self.project, "worktree": self.worktree,
            "session_id": self.session_id, "state": self.state,
            "outcome": self.outcome, "cost": self.cost, "turns": self.turns, "errors": self.errors,
            "auto_gate": self.auto_gate, "billing": self.billing, "auto_continues": self.auto_continues,
            "model": self.model, "model_used": self.model_used, "finished_marker": self.finished_marker,
            "started_at": iso(self.started_at), "ended_at": iso(self.ended_at),
            "pending": list(self.pending), "last_error": self.last_error, "events": len(self.events),
        }


class WorkerLink:
    """What main knows of one queue's worker."""

    def __init__(self, queue: int):
        self.queue = queue
        self.boot: Optional[str] = None         # the worker process main last spoke to
        self.name: Optional[str] = None
        self.host: Optional[str] = None
        self.seen: Optional[float] = None       # monotonic
        self.seen_at: Optional[datetime] = None
        self.last_tick: Optional[datetime] = None
        self.last_error: Optional[str] = None
        self.api_billing = False
        self.refused: Optional[str] = None      # why its last poll was refused
        self.commands: asyncio.Queue = asyncio.Queue()

    @property
    def online(self) -> bool:
        return self.seen is not None and time.monotonic() - self.seen < STALE_S


class _AnyKey:
    """`executor.apikey` for the pages: is API billing usable on some worker."""

    def __init__(self, hub: "Hub"):
        self.hub = hub

    def status(self) -> dict:
        ok = any(l.online and l.api_billing for l in self.hub.links)
        return {"available": ok, "problem": None if ok else "no online worker has a key file"}


class Hub:
    def __init__(self, store: Store, queues: int = 2, labels: Optional[list] = None):
        self.store = store
        self.links = [WorkerLink(q) for q in range(queues)]
        self.labels = [queue_label(q, labels) for q in range(queues)]
        self.runs: dict[int, MirrorRun] = {}
        self.ms = None              # MsState, set by the web app
        self.sites = None           # projects.Sites, set by the web app: a run's status goes to its project
        self.schedulers = None      # QueueSet, set by `serve`
        self.apikey = _AnyKey(self)
        self.closing = None         # the executor's flag; main's stop ends no session
        self.stopping = lambda: False       # is main shutting down (held polls are released at once)
        self._ids: dict[str, int] = {}
        self._ids_lock = asyncio.Lock()
        self._cmd = 0
        self._waiting: dict[int, asyncio.Future] = {}

    def attach(self, queues) -> None:
        """Joins the hub and the queues (a scheduler.QueueSet): a queue's
        status shows its worker, and a change to a queue wakes that worker."""
        self.schedulers = queues
        for s in queues.schedulers:
            q = s.queue
            s.presence = lambda q=q: self.presence(q)
            s.notify = lambda q=q: self.wake(q)

    # -- what the web and the queues ask (the executor's interface) ----------

    def active_runs(self) -> list[MirrorRun]:
        return [r for r in self.runs.values() if r.state in ACTIVE_STATES]

    def active_for(self, mkey: str, project: Optional[str] = None) -> Optional[MirrorRun]:
        """Across every worker: a milestone (of one project) has one worktree on one host."""
        for r in self.active_runs():
            if r.mkey == mkey and (r.project or None) == (project or None):
                return r
        return None

    def link(self, queue) -> WorkerLink:
        try:
            q = int(queue or 0)
        except (TypeError, ValueError):
            raise ValueError(f"queue must be a number 0..{len(self.links) - 1}")
        if not 0 <= q < len(self.links):
            raise ValueError(f"no queue {q}; the queues are 0..{len(self.links) - 1}")
        return self.links[q]

    def presence(self, queue: int) -> dict:
        l = self.link(queue)
        err = l.last_error
        if l.refused:
            err = f"worker refused: {l.refused}"
        elif not l.online:
            err = ("no worker has connected for this queue since main started" if l.seen is None
                   else f"worker {l.name or '?'} offline since {l.seen_at.astimezone(timezone(timedelta(hours=9))):%m-%d %H:%M:%S} KST")
        return {"online": l.online, "last_tick": l.last_tick, "last_error": err,
                "worker": l.name and (l.name if l.host in (None, l.name) else f"{l.name}@{l.host}")}

    def check_billing(self, billing: Optional[str], queue: Optional[int] = None) -> str:
        """A valid billing mode, and for api, a key file on that queue's host
        as its worker last reported it."""
        mode = check_mode(billing)
        if mode == "api":
            l = self.link(queue)
            if not l.online:
                raise ValueError(f"api billing is not available: queue {l.queue}'s worker is offline, "
                                 "so its key file cannot be checked")
            if not l.api_billing:
                raise ValueError(f"api billing is not available: no usable key file on queue {l.queue}'s host")
        return mode

    def _push(self, queue: int, op: str, **args) -> int:
        self._cmd += 1
        self.links[queue].commands.put_nowait({"id": self._cmd, "op": op, **args})
        return self._cmd

    def wake(self, queue: int) -> None:
        if self.links[queue].online:
            self._push(queue, "wake")

    def _online_or_raise(self, queue: int) -> WorkerLink:
        l = self.link(queue)
        if not l.online:
            raise RuntimeError(f"queue {queue}'s worker ({self.labels[queue]}) is offline: "
                               + (self.presence(queue)["last_error"] or ""))
        return l

    async def start(self, *, mkey: str, mid: str, sid: str, order_path: str, note: str = "",
                    resume_of: Optional[dict] = None, handoff_of: Optional[dict] = None,
                    auto_gate: bool = False, model: Optional[str] = None, billing: Optional[str] = None,
                    queue: Optional[int] = None, repo: Optional[dict] = None) -> MirrorRun:
        """Starts a run now on a queue's worker (Go ahead, Resume). A resumed
        run goes to the worker that ran it: its session is on that host.
        `repo`: the project's repositories (projects.describe); None = the first project."""
        if resume_of is not None:
            queue = resume_of.get("queue", 0)
        l = self._online_or_raise(queue or 0)
        model = check_model(model)
        billing = self.check_billing(billing, l.queue)
        project = repo.get("project") if repo and not repo.get("first") else None
        busy = self.active_for(mkey, project)
        if busy is not None:
            raise RuntimeError(f"run {busy.id} is already active on {mkey} (queue {busy.queue}); "
                               "its worktree takes one session at a time")
        row = lambda r: r and {"id": r["id"], "session_id": r.get("session_id")}
        cid = self._push(l.queue, "start", args={
            "mkey": mkey, "mid": mid, "sid": sid, "order_path": order_path, "note": note,
            "resume_of": row(resume_of), "handoff_of": row(handoff_of), "auto_gate": bool(auto_gate),
            "model": model, "billing": billing, **({"repo": repo} if project else {})})
        fut = asyncio.get_running_loop().create_future()
        self._waiting[cid] = fut
        try:
            ok, payload = await asyncio.wait_for(fut, START_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise RuntimeError(f"queue {l.queue}'s worker did not answer the start within {START_TIMEOUT_S:.0f} s")
        finally:
            self._waiting.pop(cid, None)
        if not ok:
            err = payload.get("error", "the worker could not start the run")
            raise (ValueError if payload.get("type") == "ValueError" else RuntimeError)(err)
        run = self.runs.get(int(payload["run"]))
        if run is None:
            raise RuntimeError(f"the worker started run {payload['run']} but did not report it")
        return run

    def _command(self, run: MirrorRun, op: str, **args) -> None:
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        self._online_or_raise(run.queue)
        self._push(run.queue, op, run=run.id, **args)

    async def send(self, run: MirrorRun, text: str) -> None:
        self._command(run, "send", text=text)

    async def interrupt(self, run: MirrorRun, then: Optional[str] = None) -> None:
        self._command(run, "interrupt", **({"then": then} if then else {}))

    async def stop(self, run: MirrorRun) -> None:
        self._command(run, "stop")

    async def set_auto_gate(self, run: MirrorRun, on: bool) -> None:
        self._command(run, "auto_gate", on=bool(on))

    def answer(self, run: MirrorRun, aid: int, allow: bool, note: str) -> None:
        if not any(a["id"] == aid for a in run.pending):
            raise KeyError("no pending approval with that id")
        self._command(run, "answer", aid=aid, allow=bool(allow), note=note)
        run.pending = [a for a in run.pending if a["id"] != aid]

    def recover(self) -> int:
        return 0        # runs are reconciled when their worker reports (poll), not when main starts

    async def shutdown(self) -> None:
        for r in self.runs.values():
            r.end_stream()      # the sessions go on in their workers; only the page streams end

    # -- ids -----------------------------------------------------------------

    async def _init_ids(self) -> None:
        async with self._ids_lock:
            if not self._ids:
                ids = {}
                for t in ("run", "event", "approval"):
                    ids[t] = await asyncio.to_thread(self.store.max_id, t)
                self._ids.update(ids)

    async def new_id(self, kind: str, n: int = 1) -> int:
        """The first of `n` new ids of a run, an event or an approval. Only
        main issues them, so two workers never issue the same one."""
        if kind not in ("run", "event", "approval"):
            raise ValueError(f"no ids of kind {kind}")
        if not self._ids:
            await self._init_ids()
        first = self._ids[kind] + 1
        if kind == "run":       # a run id is its start time in ms, as before
            first = max(first, int(time.time() * 1000))
        self._ids[kind] = first + n - 1
        return first

    # -- worker -> main: poll ------------------------------------------------

    async def poll(self, queue: int, body: dict) -> dict:
        l = self.links[queue]
        if body.get("fingerprint") != wire.fingerprint():
            l.refused = (f"its code ({body.get('fingerprint')}) is not main's ({wire.fingerprint()}); "
                         "deploy the same commit on the worker")
            raise Refused(l.refused)
        l.refused = None
        l.name, l.host = body.get("name"), body.get("host")
        st = body.get("status") or {}
        l.last_tick, l.last_error = st.get("last_tick"), st.get("last_error")
        l.api_billing = bool(body.get("api_billing"))
        live = {int(k): v for k, v in (body.get("runs") or {}).items()}
        for rid, s in live.items():
            await self._mirror(queue, rid, s)
        if l.boot != body.get("boot"):
            # Another worker process than the one main knew (or main itself
            # restarted): every run of this queue the store holds as active
            # and the worker does not have is lost, and resumable.
            await self._reconcile(queue, set(live))
            l.boot = body.get("boot")
            log.info("queue %s: worker %s@%s connected (%d live run(s))", queue, l.name, l.host, len(live))
        l.seen, l.seen_at = time.monotonic(), datetime.now(timezone.utc)
        wait = min(float(body.get("wait") or 0), POLL_WAIT_S)
        cmds: list[dict] = []
        end = time.monotonic() + wait
        while l.commands.empty() and not self.stopping():
            left = end - time.monotonic()
            if left <= 0:
                break
            try:    # in slices: a stop of main is not held up by an open poll
                cmds.append(await asyncio.wait_for(l.commands.get(), min(left, 0.5)))
                break
            except asyncio.TimeoutError:
                pass
        while not l.commands.empty():
            cmds.append(l.commands.get_nowait())
        l.seen = time.monotonic()
        return {"commands": cmds}

    async def _mirror(self, queue: int, rid: int, summary: Optional[dict] = None) -> Optional[MirrorRun]:
        """The mirror of a run, rebuilt from the store when main has none
        (main restarted while the run went on in its worker)."""
        run = self.runs.get(rid)
        if run is None:
            row = await asyncio.to_thread(self.store.run, rid)
            if row is None and summary is None:
                return None
            if row is not None and row.get("queue", 0) != queue:
                raise Refused(f"run {rid} belongs to queue {row.get('queue', 0)}, not queue {queue}")
            base = dict(row or {})
            base.update(summary or {})
            base["id"] = rid
            run = MirrorRun(base, queue)
            if row is not None:
                run.started_at = row["started_at"]
                run.update(row)
                bodies = await asyncio.to_thread(self.store.events, rid)
                for b in bodies:
                    try:
                        run.events.append(json.loads(b))
                    except ValueError:
                        continue
                run.last_seq = max((e.get("seq", -1) for e in run.events), default=-1)
            self.runs.setdefault(rid, run)
            run = self.runs[rid]
        elif run.queue != queue:
            raise Refused(f"run {rid} belongs to queue {run.queue}, not queue {queue}")
        if summary:
            run.sync(summary)
        return run

    async def _reconcile(self, queue: int, live: set) -> None:
        t = datetime.now(timezone.utc)
        for r in await asyncio.to_thread(self.store.runs, None, 200):
            if r["state"] in ACTIVE_STATES and r.get("queue", 0) == queue and r["id"] not in live:
                why = "its worker restarted while this run was active; the session is saved: resume it"
                await asyncio.to_thread(self.store.run_update, r["id"], state="lost", ended_at=t, outcome=why)
                m = self.runs.get(r["id"])
                if m is not None:
                    m.update({"state": "lost", "ended_at": t, "outcome": why})
                    m.end_stream()

    # -- worker -> main: ordered writes --------------------------------------

    async def apply(self, queue: int, body: dict) -> dict:
        """Applies a worker's writes in order. Stops at the first one the
        store cannot take now and says how many were applied, so the worker
        sends the rest again; every write is safe to repeat."""
        applied = 0
        error = None
        for op in body.get("ops") or []:
            try:
                await self._apply(queue, op[0], op[1:])
            except StoreError as e:
                error = f"store: {e}"
                log.warning("queue %s: op %s not applied: %s", queue, op[0], e)
                break
            except (Refused, EventError, KeyError, ValueError, TypeError) as e:
                log.warning("queue %s: op %s dropped: %s: %s", queue, op[0], type(e).__name__, e)
            applied += 1
        for rid, s in (body.get("runs") or {}).items():
            run = self.runs.get(int(rid))
            if run is not None and run.queue == queue:
                run.sync(s)
        return {"applied": applied, "error": error}

    async def _apply(self, queue: int, name: str, a: list) -> None:
        store = self.store
        if name == "run_insert":
            r = dict(a[0], queue=queue)
            if await asyncio.to_thread(store.run, r["id"]) is None:
                await asyncio.to_thread(store.run_insert, r)
            if r["id"] not in self.runs:
                self.runs[r["id"]] = MirrorRun(r, queue)
            self.runs[r["id"]].started_at = r.get("started_at") or self.runs[r["id"]].started_at
        elif name == "run_update":
            run = await self._mirror(queue, int(a[0]))
            if run is None:
                raise KeyError(f"no run {a[0]}")
            f = {k: v for k, v in a[1].items() if k in RUN_FIELDS or k == "events"}
            await asyncio.to_thread(store.run_update, run.id, **f)
            run.update(f)
        elif name == "run_set_model":
            run = await self._mirror(queue, int(a[0]))
            if run is None:
                raise KeyError(f"no run {a[0]}")
            await asyncio.to_thread(store.run_set_model, run.id, a[1], a[2])
            run.model, run.model_used = a[1], a[2] or run.model_used
        elif name == "event":
            run = await self._mirror(queue, int(a[0]))
            if run is None:
                raise KeyError(f"no run {a[0]}")
            seq, text = int(a[1]), a[2]
            if seq <= run.last_seq:
                return                      # sent again after a lost answer
            ev = json.loads(text)
            first = await self.new_id("event", len(chunks(text)))
            await asyncio.to_thread(store.event_insert, first, run.id, seq, text)
            run.events.append(ev)
            run.last_seq = seq
            for q in list(run.subscribers):
                q.put_nowait(ev)
        elif name == "run_end":
            run = self.runs.get(int(a[0]))
            if run is not None and run.queue == queue:
                run.end_stream()
        elif name == "approval_insert":
            ap = a[0]
            run = await self._mirror(queue, int(ap["run"]))
            if run is None:
                raise KeyError(f"no run {ap['run']}")
            have = await asyncio.to_thread(store.approvals, run.id)
            if not any(x["id"] == ap["id"] for x in have):
                await asyncio.to_thread(store.approval_insert, ap)
        elif name == "approval_answer":
            await asyncio.to_thread(store.approval_answer, int(a[0]), a[1], a[2], a[3])
        elif name == "ms_apply":
            if self.ms is not None:
                project = await self._project_of((a[2] or {}).get("run_id"))

                def record():
                    if self.sites is None:
                        return self.ms.apply(a[0], a[1], **a[2])
                    with self.sites.scope(project):         # the status and history of the run's own project
                        return self.ms.apply(a[0], a[1], **a[2])
                await asyncio.to_thread(record)
        elif name == "result":
            fut = self._waiting.get(int(a[0]))
            if fut is not None and not fut.done():
                fut.set_result((bool(a[1]), a[2] or {}))
        else:
            raise ValueError(f"unknown op {name}")

    async def _project_of(self, run_id) -> Optional[str]:
        """The project a run is of (None = the first), from the mirror or the store."""
        try:
            rid = int(run_id)
        except (TypeError, ValueError):
            return None
        run = self.runs.get(rid)
        if run is not None:
            return run.project
        row = await asyncio.to_thread(self.store.run, rid)
        return (row or {}).get("project") or None

    # -- worker -> main: its queue, ids --------------------------------------

    async def rpc(self, queue: int, method: str, args: dict) -> Any:
        if method == "new_id":
            return {"id": await self.new_id(args.get("kind"))}
        if self.schedulers is None:
            raise Refused("main has no queues")
        sc = self.schedulers.get(queue)
        if method == "running_item":
            return {"item": await sc.running_item()}
        if method == "claim":
            return await sc.claim()
        if method == "item_update":
            await sc.item_update(int(args["qid"]), **(args.get("fields") or {}))
            return {}
        if method == "finish":
            await sc.finish(int(args["qid"]), args["state"], args.get("outcome") or "", bool(args.get("pause")))
            return {}
        if method == "recover_running":
            return {"requeued": await sc.recover_running()}
        raise Refused(f"unknown method {method}")

"""SCHEDULER: one flow per work queue, one milestone at a time in each.

There are several work queues (queue 0 is the main server's, queue 1 the
other server's); each has its own worker process, and the queues are
independent: a queue that is paused, failed, waiting for the operator or
whose worker is offline never holds another queue's work.

A queue holds milestone jobs (scope: the whole milestone or one stage, auto
gate on or off, a note). Its flow takes the head of the queue, starts a run
for it, and moves on when that run is finished:

- the run wrote its end marker (`MILESTONE <id> closed` / `STAGE <id>
  landed`) -> the item is `done`, the session is stopped, the next starts;
- the end marker says `stopped`, or the run failed -> the item is `failed`
  and its **milestone** is flagged as asking for the operator's word (the
  store's `ms_attention`, the pages' alert). The queue goes on with its
  next item: a milestone works in its own worktree, on its own branch
  (operator, 2026-12-05);
- the operator stopped the run -> the item is `stopped`; the queue goes on;
- an item queued with `blocking` on keeps the rule from before that date:
  when it ends `failed` or `stopped`, **that queue** pauses until the
  operator resumes it;
- a run waiting for the operator with its session open (auto gate off, an
  approval) holds its queue's flow: a worker runs one session at a time.

Two halves, so the flow can run in another process and on another host:

- `Scheduler` (the main process, one per queue): the queue's state in the
  kdbs store (`queue_item`, `scheduler`), the operator's operations from the
  web, and `claim`, the one step that hands the head item to the flow.
- `QueueLoop` (the worker process): the flow itself. It reaches the queue
  only through a backend - the `Scheduler` directly when both are in one
  process (tests), the main process's worker API otherwise (worker.py).

Go ahead runs from the page are not the scheduler's: they start at once on
the chosen queue's worker. A milestone has one worktree on one host, so a
job is in at most one queue, and a queued milestone with an active run waits
for it. State lives in the store, so a restart resumes the item that was
running (F10).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Callable, Optional

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)

from .executor import ACTIVE_STATES
from .store import Store

log = logging.getLogger("runner.scheduler")
TICK_S = 3.0
# What the flow may change on its own running item (worker API).
LOOP_FIELDS = ("run_id", "started_at", "outcome", "state", "resume_of", "resume_mode")


def now() -> datetime:
    return datetime.now(timezone.utc)


def active_of(ex, mkey: str, project: Optional[str] = None):
    """A milestone's active run. `project` is what a queue item or a run carries (None = the first
    project): two projects may name a milestone alike."""
    return ex.active_for(mkey, project) if project else ex.active_for(mkey)


def queue_label(queue: int, labels: Optional[list] = None) -> str:
    if labels and 0 <= queue < len(labels) and labels[queue]:
        return labels[queue]
    return "main server" if queue == 0 else f"server {queue}"


class Scheduler:
    """One queue's state and the operator's operations on it (main process)."""

    def __init__(self, store: Store, executor, queue: int = 0, label: Optional[str] = None,
                 enqueue_lock: Optional[asyncio.Lock] = None):
        self.store = store
        self.ex = executor
        self.queue = int(queue)
        self.label = label or queue_label(self.queue)
        self.waiting_on: Optional[str] = None      # why the head item has not started
        self._lock = asyncio.Lock()
        self._enqueue_lock = enqueue_lock or self._lock     # shared by the queues: one job, one queue
        # The flow. In one process it is this object's own loop; with a
        # worker process, `presence` reports that worker instead.
        self.loop = QueueLoop(self, executor, self.queue)
        self.on_pause = None    # called (queue, paused, by, detail) when this queue's pause changes
        self.presence: Optional[Callable[[], dict]] = None
        self.notify: Optional[Callable[[], None]] = None    # wakes the worker's flow
        self.sites = None       # projects.Sites, set by the web app: a project's milestones are in its own tables

    # in-process flow (tests, a single-process setup)

    @property
    def task(self) -> Optional[asyncio.Task]:
        return self.loop.task

    @property
    def last_error(self) -> Optional[str]:
        return self.loop.last_error

    def start(self) -> None:
        self.loop.start()

    async def tick(self) -> None:
        await self.loop.tick()

    def wake(self) -> None:
        self.loop.wake()
        if self.notify is not None:
            self.notify()

    # -- queue operations (called from the web) -----------------------------

    def _check_billing(self, billing: Optional[str]) -> str:
        return self.ex.check_billing(billing, queue=self.queue)     # the key file is on the queue's host

    def _mine(self, item: Optional[dict]) -> dict:
        if item is None or item.get("queue", 0) != self.queue:
            raise KeyError("no such item in this queue")
        return item

    def _next_position(self) -> int:
        items = self.store.queue_items()
        return (max((i["position"] for i in items), default=0)) + 1

    def _pstore(self, project: Optional[str] = None):
        """The store of a queue item's project: where its milestone, its status and its alert are."""
        return self.store if self.sites is None else self.sites.site_for(project).store

    async def _answered(self, mkey: str, by: str, project: Optional[str] = None) -> None:
        """The operator's answer to a milestone's alert (queued again, a status, a dismissal): the alert goes."""
        try:
            if await asyncio.to_thread(self._pstore(project).ms_attention_clear, mkey, by, now()):
                log.info("the alert of %s is answered: %s", mkey, by)
        except Exception:
            log.exception("queue %s: the alert of %s was not cleared", self.queue, mkey)

    async def enqueue(self, *, mkey: str, mid: str, scope: str, auto_gate: bool, note: str,
                      model: Optional[str] = None, billing: Optional[str] = None,
                      blocking: bool = False, project: Optional[str] = None) -> dict:
        from .executor import check_model
        model = check_model(model)
        billing = self._check_billing(billing)
        project = project or None           # the project's key; None = the first project
        async with self._enqueue_lock:
            # Across every queue: a milestone has one worktree on one host.
            for i in await asyncio.to_thread(self.store.queue_items, ("queued", "running")):
                if i["mkey"] == mkey and i["scope"] == scope and (i.get("project") or None) == project:
                    raise ValueError(f"{mkey} ({scope}) is already {i['state']} in queue {i.get('queue', 0)} "
                                     f"(item {i['id']})")
            qid = max(int(time.time() * 1000), await asyncio.to_thread(self.store.max_id, "queue_item") + 1)
            item = {"id": qid, "mkey": mkey, "mid": mid, "scope": scope,
                    "auto_gate": auto_gate, "note": note, "added_at": now(),
                    "position": await asyncio.to_thread(self._next_position), "queue": self.queue,
                    "blocking": bool(blocking), "project": project}
            await asyncio.to_thread(self.store.queue_insert, item)
            if model:
                await asyncio.to_thread(self.store.queue_update, qid, model=model)
            if billing != "subscription":
                await asyncio.to_thread(self.store.queue_update, qid, billing=billing)
            item["model"], item["billing"] = model, billing
        await self._answered(mkey, "queued again", project)
        self.wake()
        return item

    EDITABLE = ("model", "billing", "note", "auto_gate", "blocking")

    async def edit(self, qid: int, changes: dict) -> dict:
        """Changes the settings of a queued item (not a running or finished
        one: a running session keeps what it started with). Takes effect when
        the item starts."""
        from .executor import check_model
        upd: dict = {}
        if "model" in changes:
            upd["model"] = check_model(changes["model"])
        if "billing" in changes:
            upd["billing"] = self._check_billing(changes["billing"])
        if "note" in changes:
            note = str(changes["note"] or "")
            if len(note) > 4000:
                raise ValueError("note is at most 4000 characters")
            upd["note"] = note
        if "auto_gate" in changes:
            upd["auto_gate"] = bool(changes["auto_gate"])
        if "blocking" in changes:
            upd["blocking"] = bool(changes["blocking"])
        if not upd:
            raise ValueError("nothing to change (model, billing, note, auto_gate, blocking)")
        async with self._lock:
            item = self._mine(await asyncio.to_thread(self.store.queue_item, qid))
            if item["state"] != "queued":
                raise ValueError(f"the item is {item['state']}; only a queued item can be edited")
            await asyncio.to_thread(self.store.queue_update, qid, **upd)
            return await asyncio.to_thread(self.store.queue_item, qid)

    async def move(self, qid: int, direction: int) -> None:
        async with self._lock:
            queued = await asyncio.to_thread(self.store.queue_items, ("queued",), self.queue)
            me = next((i for i in queued if i["id"] == qid), None)
            if me is None:
                raise KeyError("no queued item with that id")
            # Among its own project's items, as the page shows them: another project's keep their places.
            queued = [i for i in queued if (i.get("project") or None) == (me.get("project") or None)]
            idx = next(k for k, i in enumerate(queued) if i["id"] == qid)
            j = idx + (-1 if direction < 0 else 1)
            if not 0 <= j < len(queued):
                return
            a, b = queued[idx], queued[j]
            await asyncio.to_thread(self.store.queue_update, a["id"], position=b["position"])
            await asyncio.to_thread(self.store.queue_update, b["id"], position=a["position"])

    async def remove(self, qid: int) -> None:
        async with self._lock:
            item = self._mine(await asyncio.to_thread(self.store.queue_item, qid))
            if item["state"] == "running":
                raise ValueError("the item is running; stop its run first")
            await asyncio.to_thread(self.store.queue_update, qid, state="removed", ended_at=now(),
                                    outcome="removed by the operator")

    async def take_out(self, qid: int, state: str, outcome: str) -> Optional[dict]:
        """Ends an item for a status the operator set on its milestone (the milestone page): a queued one or
        the running one, as `done` (the operator closed the milestone) or `removed`. It never pauses the queue,
        blocking or not: it is the operator's act, and the next item starts. The caller stops the running
        item's run. Returns the item as it was; None when it had already ended."""
        if state not in ("done", "removed"):
            raise ValueError("an item is taken out done or removed")
        async with self._lock:
            item = self._mine(await asyncio.to_thread(self.store.queue_item, qid))
            if item["state"] not in ("queued", "running"):
                return None
            await asyncio.to_thread(self.store.queue_update, qid, state=state, ended_at=now(), outcome=outcome)
        log.info("queue %s item %s (%s) %s: %s", self.queue, qid, item.get("mkey"), state, outcome)
        self.wake()
        return item

    async def requeue(self, qid: int) -> None:
        """Puts a failed, stopped or removed item back at the head of its
        own queue (its last session and its worktree are on that queue's
        host). It came out of the queue, so its last session is not resumed
        to go on working: that session writes a handoff, and a new session
        takes the handoff over and does the work."""
        async with self._lock:
            item = await asyncio.to_thread(self.store.queue_item, qid)
            if item is None or item.get("queue", 0) != self.queue \
                    or item["state"] not in ("failed", "stopped", "removed"):
                raise ValueError("only a failed, stopped or removed item can be queued again")
            queued = await asyncio.to_thread(self.store.queue_items, ("queued",), self.queue)
            pos = min((i["position"] for i in queued), default=1) - 1
            await asyncio.to_thread(self.store.queue_update, qid, state="queued", position=pos,
                                    resume_of=item["run_id"], resume_mode="handoff" if item["run_id"] else None,
                                    ended_at=None, outcome=None)
        await self._answered(item["mkey"], "queued again", item.get("project"))
        self.wake()

    async def set_paused(self, paused: bool) -> None:
        await asyncio.to_thread(self.store.scheduler_set, paused, now(), self.queue)
        self.wake()

    def pause_info(self, items: list[dict]) -> Optional[dict]:
        """When and why the scheduler is paused. A blocking item that failed or was
        stopped pauses it in the same step that ends the item, so the item that
        ended at the pause's own timestamp is its cause (older rows: within
        a few seconds); with none, the operator paused it."""
        row = self.store.scheduler_row(self.queue)
        if not row or not row["paused"]:
            return None
        at = row["updated_at"]
        cause = None
        for i in items:
            if i["state"] in ("failed", "stopped"):
                end = i.get("ended_at")
                if end is not None and at is not None and end == at:
                    cause = i
        if cause is None and at is not None:
            # the item may have been queued again since (its ended_at cleared):
            # fall back to the run it resumes, which ended at the pause
            for i in items:
                rid = i.get("resume_of")
                if rid and i["state"] == "queued":
                    r = self.store.run(rid)
                    if r and r.get("ended_at") and abs((at - r["ended_at"]).total_seconds()) <= 10:
                        cause = {**i, "state": r["state"], "outcome": r.get("outcome"), "requeued": True}
        return {"at": at, "item": cause, "by": "failure" if cause else "operator"}

    def status(self) -> dict:
        paused = self.store.scheduler_paused(self.queue)
        items = self.store.queue_items(None, self.queue)
        running = next((i for i in items if i["state"] == "running"), None)
        queued = [i for i in items if i["state"] == "queued"]
        state = "paused" if paused else ("running" if running else ("waiting" if queued else "idle"))
        if self.presence is not None:
            pr = self.presence()
        else:
            pr = {"online": self.task is not None and not self.task.done(), "last_tick": self.loop.last_tick,
                  "last_error": self.loop.last_error, "worker": None}
        return {"queue": self.queue, "label": self.label, "worker": pr.get("worker"),
                "state": state, "paused": paused, "online": bool(pr.get("online")),
                "last_tick": pr.get("last_tick"), "current": running, "queued": queued,
                "history": sorted((i for i in items if i["state"] in ("done", "failed", "stopped", "removed")),
                                  key=lambda i: (i.get("ended_at") or i.get("added_at") or _EPOCH, i.get("id") or 0),
                                  reverse=True),
                "waiting_on": self.waiting_on if not running else None, "last_error": pr.get("last_error"),
                "pause": self.pause_info(items) if paused else None}

    # -- the flow's side (the worker API; the same calls in one process) -----

    async def running_item(self) -> Optional[dict]:
        items = await asyncio.to_thread(self.store.queue_items, ("running",), self.queue)
        return items[0] if items else None

    async def claim(self) -> dict:
        """Hands the head of this queue to its flow: marks it `running` and
        returns it with what a start needs (`item`, `milestone`, `resume`).
        Returns `{}` when nothing is to start (paused, empty, one already
        running) and `{"waiting": why}` when the head has to wait. This is
        the only step that takes an item, and it runs under the queue's
        lock, so an edit, a move or a dequeue cannot race a start."""
        async with self._lock:
            if await asyncio.to_thread(self.store.scheduler_paused, self.queue):
                self.waiting_on = None
                return {}
            items = await asyncio.to_thread(self.store.queue_items, ("running", "queued"), self.queue)
            if any(i["state"] == "running" for i in items):
                return {}
            head = next((i for i in items if i["state"] == "queued"), None)
            if head is None:
                self.waiting_on = None
                return {}
            busy = active_of(self.ex, head["mkey"], head.get("project"))
            if busy is not None:
                where = getattr(busy, "queue", self.queue)
                self.waiting_on = (f"{head['mkey']} has an active Go ahead run ({busy.id}"
                                   + (f", on queue {where}" if where != self.queue else "") + "); waiting for it")
                return {"waiting": self.waiting_on}
            self.waiting_on = None
            pstore = self._pstore(head.get("project"))
            snap = await asyncio.to_thread(pstore.latest)
            m = snap and await asyncio.to_thread(pstore.milestone, snap["id"], head["mkey"])
            resume = None
            if head.get("resume_of"):
                resume = await asyncio.to_thread(self.store.run, head["resume_of"])
            t = now()
            await asyncio.to_thread(self.store.queue_update, head["id"], state="running", run_id=None,
                                    started_at=t, outcome=None)
            head = {**head, "state": "running", "run_id": None, "started_at": t, "outcome": None}
            repo = None
            if self.sites is not None and not self.sites.legacy:
                repo = await asyncio.to_thread(self.sites.describe, self.sites.site_for(head.get("project")).key)
            return {"item": head,
                    "milestone": m and {"mid": m["mid"], "order_path": m["order_path"]},
                    "resume": resume and {"id": resume["id"], "session_id": resume.get("session_id")},
                    **({"repo": repo} if repo else {})}

    async def item_update(self, qid: int, **f) -> None:
        """The flow's changes to its own running item: the run it started,
        or back to `queued` to resume a lost run."""
        f = {k: v for k, v in f.items() if k in LOOP_FIELDS}
        if f.get("state") not in (None, "queued"):
            raise ValueError("the flow ends an item with finish()")
        async with self._lock:
            item = self._mine(await asyncio.to_thread(self.store.queue_item, qid))
            if item["state"] != "running":
                raise ValueError(f"the item is {item['state']}, not running")
            await asyncio.to_thread(self.store.queue_update, qid, **f)

    async def finish(self, qid: int, state: str, outcome: str, pause: bool) -> None:
        """Ends the running item. `pause` is the flow's word that the item did not end well (failed, or stopped
        before its marker). What follows is decided here, in the main process:

        - `failed`: the milestone asks for the operator's word. That is recorded on the milestone alone
          (`ms_attention`: the pages' alert), with the item's outcome as the reason.
        - the queue pauses only when the item was queued with `blocking` on; otherwise its next item starts."""
        if state not in ("done", "failed", "stopped"):
            raise ValueError("an item ends done, failed or stopped")
        async with self._lock:
            item = self._mine(await asyncio.to_thread(self.store.queue_item, qid))
            if item["state"] != "running":
                return                      # already ended (a repeated call after a lost answer)
            pause = bool(pause) and bool(item.get("blocking"))
            t = now()       # one timestamp: the pause names the item that caused it (pause_info)
            await asyncio.to_thread(self.store.queue_update, qid, state=state, ended_at=t, outcome=outcome)
            if pause:       # this queue only: the other queues go on
                await asyncio.to_thread(self.store.scheduler_set, True, t, self.queue)
            if state == "failed":
                try:
                    await asyncio.to_thread(self._pstore(item.get("project")).ms_attention_put, {
                        "mkey": item["mkey"], "at": t, "state": state, "run_id": item.get("run_id"),
                        "item": qid, "queue": self.queue, "reason": outcome or ""})
                except Exception:       # the item has ended all the same: its outcome says why
                    log.exception("queue %s: the alert of %s was not recorded", self.queue, item.get("mkey"))
        log.info("queue %s item %s %s%s: %s", self.queue, qid, state,
                 " (blocking: the queue pauses)" if pause else "", outcome)
        if pause and self.on_pause:
            self.on_pause(self.queue, True, "auto", f"item {qid} ({item.get('mkey')}) {state}: {outcome}")

    async def recover_running(self) -> int:
        """After the flow's process restarted: the item that was running is
        queued again at the head, to resume its session."""
        n = 0
        async with self._lock:
            for i in await asyncio.to_thread(self.store.queue_items, ("running",), self.queue):
                f = {"state": "queued", "outcome": "the worker restarted during this item; it resumes"}
                if i.get("run_id"):
                    f.update(resume_of=i["run_id"], resume_mode="resume")
                await asyncio.to_thread(self.store.queue_update, i["id"], **f)
                n += 1
        return n


class QueueSet:
    """The queues of the main process: routes the operator's operations to
    the queue an item is in. `status()` lists every queue."""

    def __init__(self, schedulers: list):
        self.schedulers = list(schedulers)
        if [s.queue for s in self.schedulers] != list(range(len(self.schedulers))):
            raise ValueError("queues are numbered 0..n-1 in order")
        shared = asyncio.Lock()
        for s in self.schedulers:
            s._enqueue_lock = shared
        self.store = self.schedulers[0].store

    def __len__(self) -> int:
        return len(self.schedulers)

    def get(self, queue) -> Scheduler:
        try:
            q = int(queue)
        except (TypeError, ValueError):
            raise ValueError(f"queue must be a number 0..{len(self.schedulers) - 1}")
        if not 0 <= q < len(self.schedulers):
            raise ValueError(f"no queue {q}; the queues are 0..{len(self.schedulers) - 1}")
        return self.schedulers[q]

    async def _of(self, qid: int) -> Scheduler:
        item = await asyncio.to_thread(self.store.queue_item, qid)
        if item is None:
            raise KeyError("no such item")
        return self.get(item.get("queue", 0))

    def status(self) -> dict:
        return {"queues": [s.status() for s in self.schedulers]}

    async def enqueue(self, *, queue: int = 0, **kw) -> dict:
        return await self.get(queue).enqueue(**kw)

    async def edit(self, qid: int, changes: dict) -> dict:
        return await (await self._of(qid)).edit(qid, changes)

    async def move(self, qid: int, direction: int) -> None:
        await (await self._of(qid)).move(qid, direction)

    async def remove(self, qid: int) -> None:
        await (await self._of(qid)).remove(qid)

    async def take_out(self, qid: int, state: str, outcome: str) -> Optional[dict]:
        return await (await self._of(qid)).take_out(qid, state, outcome)

    async def answered(self, mkey: str, by: str, project: Optional[str] = None) -> None:
        """The operator answered a milestone's alert outside a queue operation (a status, a dismissal)."""
        await self.schedulers[0]._answered(mkey, by, project)

    async def requeue(self, qid: int) -> None:
        try:
            sc = await self._of(qid)
        except KeyError:
            raise ValueError("only a failed, stopped or removed item can be queued again")
        await sc.requeue(qid)

    async def set_paused(self, paused: bool, queue: int = 0) -> None:
        await self.get(queue).set_paused(paused)

    def start(self) -> None:
        for s in self.schedulers:
            s.start()

    @property
    def tasks(self) -> list:
        return [s.task for s in self.schedulers if s.task is not None]


class QueueLoop:
    """The flow of one queue. `backend` is the queue as the flow sees it:
    running_item(), claim(), item_update(), finish(), recover_running()."""

    def __init__(self, backend, executor, queue: int = 0):
        self.backend = backend
        self.ex = executor
        self.queue = queue
        self.task: Optional[asyncio.Task] = None
        self.last_error: Optional[str] = None
        self.last_tick: Optional[datetime] = None
        self._wake = asyncio.Event()

    def start(self) -> None:
        self.task = asyncio.create_task(self._loop(), name=f"queue-{self.queue}")

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        recovered = False
        while True:
            try:
                if not recovered:
                    await self.backend.recover_running()
                    recovered = True
                await self.tick()
                self.last_tick = now()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                if err != self.last_error:      # main being away repeats every tick: say it once
                    log.exception("queue %s tick failed", self.queue)
                self.last_error = err
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=TICK_S)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        if self.ex.closing:
            return                          # the worker is stopping: leave the items as they are
        running = await self.backend.running_item()
        if running is not None:
            await self._watch(running)
            return
        got = await self.backend.claim()
        if got.get("item"):
            await self._launch(got)

    async def _launch(self, got: dict) -> None:
        item, m, r = got["item"], got.get("milestone"), got.get("resume")
        if not m or not m.get("order_path"):
            await self.backend.finish(item["id"], "failed",
                                      "the milestone or its work order is not in the current snapshot", True)
            return
        resume_row = handoff_row = None
        if r and r.get("session_id"):
            if item.get("resume_mode") == "handoff":
                handoff_row = r         # back in the queue: hand off to a new session
            else:
                resume_row = r          # a lost run: its own session goes on
        # A project's item carries where its repositories are (the first project's needs nothing: the
        # worker's own configured clone).
        where = {"repo": got["repo"]} if got.get("repo") and not got["repo"].get("first") else {}
        try:
            run = await self.ex.start(mkey=item["mkey"], mid=m["mid"], sid=item["scope"],
                                      order_path=m["order_path"], note=item.get("note") or "",
                                      resume_of=resume_row, handoff_of=handoff_row,
                                      auto_gate=bool(item["auto_gate"]),
                                      model=item.get("model"), billing=item.get("billing"), **where)
        except Exception as e:
            await self.backend.finish(item["id"], "failed", f"could not start: {e}", True)
            return
        await self.backend.item_update(item["id"], run_id=run.id, started_at=now(), outcome=None)

    async def _watch(self, item: dict) -> None:
        run = self.ex.runs.get(item["run_id"]) if item.get("run_id") else None
        if run is None and not item.get("run_id"):
            # Claimed, and the run id never got recorded (the call was lost
            # after the start): the milestone's active run is that run.
            run = active_of(self.ex, item["mkey"], item.get("project"))
            if run is not None:
                await self.backend.item_update(item["id"], run_id=run.id)
        while run is not None and getattr(run, "rotation", None):
            # Its session reached the limit per session and was handed off
            # (executor._hand_over): the item goes on with the next run.
            if run.rotation == "started" and run.successor in self.ex.runs:
                nxt = self.ex.runs[run.successor]
                await self.backend.item_update(item["id"], run_id=nxt.id,
                                               outcome=f"run {run.id} handed off to run {nxt.id}"
                                                       + (f" (stage {run.stage_done} landed)"
                                                          if getattr(run, "rotate_why", "") == "stage"
                                                          else " at the session limit"))
                item, run = {**item, "run_id": nxt.id}, nxt
            elif run.rotation.startswith("failed"):
                await self.backend.finish(item["id"], "failed", f"run {run.id}: {run.rotation[8:]}"[:400], True)
                return
            else:
                return                      # the next session is being started
        if run is None:
            # Not in this process (a restart, or a start that never happened).
            f = {"state": "queued", "outcome": "its run is gone; it resumes"}
            if item.get("run_id"):
                f.update(resume_of=item["run_id"], resume_mode="resume")
            await self.backend.item_update(item["id"], **f)
            return
        marker = run.finished_marker
        if run.state in ("idle", "interrupted", "stopped") and marker is not None:
            ok = not marker.startswith("stopped")
            # The item ends before its session is stopped: were the answer
            # lost in between, the next tick must not read a run this flow
            # stopped as one the operator stopped.
            # A run already stopped with its marker (closed at the wall-clock limit, or the
            # operator's stop after the marker) ended its work all the same: the marker decides.
            await self.backend.finish(item["id"], "done" if ok else "failed", f"run {run.id}: {marker}", not ok)
            if run.state == "stopped":
                return
            try:
                await self.ex.stop(run)
            except Exception:
                log.exception("queue %s: stopping the finished run %s failed", self.queue, run.id)
            return
        if run.state in ACTIVE_STATES:
            return                          # working, or waiting for the operator: this queue's flow waits
        if run.state == "lost":
            # The worker stopped under it (a restart): resume its session.
            await self.backend.item_update(item["id"], state="queued", resume_of=run.id, resume_mode="resume",
                                           outcome=f"run {run.id} lost: {run.outcome}; it resumes")
            return
        if run.state == "stopped":
            await self.backend.finish(item["id"], "stopped",
                                      f"run {run.id} stopped by the operator before its end marker", True)
        else:
            await self.backend.finish(item["id"], "failed",
                                      f"run {run.id} {run.state}: {run.outcome or run.last_error}", True)

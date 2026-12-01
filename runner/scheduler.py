"""SCHEDULER: one flow over the work queue, one milestone at a time.

The queue holds milestone jobs (scope: the whole milestone or one stage,
auto gate on or off, a note). The scheduler takes the head of the queue,
starts a run for it, and moves on when that run is finished:

- the run wrote its end marker (`MILESTONE <id> closed` / `STAGE <id>
  landed`) -> the item is `done`, the session is stopped, the next starts;
- the end marker says `stopped`, the run failed, or the operator stopped
  it -> the item is `failed` / `stopped` and the scheduler **pauses**: the
  next milestone does not start over a half-landed one (F3) until the
  operator resumes it;
- a run waiting for the operator (auto gate off) holds the flow: that is
  the point of one flow.

Go ahead runs from the page are not the scheduler's: they start at once.
A queued milestone whose worktree already has an active run waits for it.
State lives in the kdbs store (`queue_item`, `scheduler`), so a restart
resumes the item that was running (F10).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)

from .executor import ACTIVE_STATES, Executor
from .store import Store

log = logging.getLogger("runner.scheduler")
TICK_S = 3.0


def now() -> datetime:
    return datetime.now(timezone.utc)


class Scheduler:
    def __init__(self, store: Store, executor: Executor):
        self.store = store
        self.ex = executor
        self.task: Optional[asyncio.Task] = None
        self.last_error: Optional[str] = None
        self.waiting_on: Optional[str] = None      # why the head item has not started
        self.last_tick: Optional[datetime] = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()

    # -- queue operations (called from the web) -----------------------------

    def _next_position(self) -> int:
        items = self.store.queue_items()
        return (max((i["position"] for i in items), default=0)) + 1

    async def enqueue(self, *, mkey: str, mid: str, scope: str, auto_gate: bool, note: str,
                      model: Optional[str] = None, billing: Optional[str] = None) -> dict:
        from .executor import check_model
        model = check_model(model)
        billing = self.ex.check_billing(billing)
        async with self._lock:
            for i in await asyncio.to_thread(self.store.queue_items, ("queued", "running")):
                if i["mkey"] == mkey and i["scope"] == scope:
                    raise ValueError(f"{mkey} ({scope}) is already {i['state']} in the queue (item {i['id']})")
            qid = max(int(time.time() * 1000), await asyncio.to_thread(self.store.max_id, "queue_item") + 1)
            item = {"id": qid, "mkey": mkey, "mid": mid, "scope": scope,
                    "auto_gate": auto_gate, "note": note, "added_at": now(),
                    "position": await asyncio.to_thread(self._next_position)}
            await asyncio.to_thread(self.store.queue_insert, item)
            if model:
                await asyncio.to_thread(self.store.queue_update, qid, model=model)
            if billing != "subscription":
                await asyncio.to_thread(self.store.queue_update, qid, billing=billing)
            item["model"], item["billing"] = model, billing
        self._wake.set()
        return item

    EDITABLE = ("model", "billing", "note", "auto_gate")

    async def edit(self, qid: int, changes: dict) -> dict:
        """Changes the settings of a queued item (not a running or finished
        one: a running session keeps what it started with). Takes effect when
        the item starts."""
        from .executor import check_model
        upd: dict = {}
        if "model" in changes:
            upd["model"] = check_model(changes["model"])
        if "billing" in changes:
            upd["billing"] = self.ex.check_billing(changes["billing"])
        if "note" in changes:
            note = str(changes["note"] or "")
            if len(note) > 4000:
                raise ValueError("note is at most 4000 characters")
            upd["note"] = note
        if "auto_gate" in changes:
            upd["auto_gate"] = bool(changes["auto_gate"])
        if not upd:
            raise ValueError("nothing to change (model, billing, note, auto_gate)")
        async with self._lock:
            item = await asyncio.to_thread(self.store.queue_item, qid)
            if item is None:
                raise KeyError("no such item")
            if item["state"] != "queued":
                raise ValueError(f"the item is {item['state']}; only a queued item can be edited")
            await asyncio.to_thread(self.store.queue_update, qid, **upd)
            return await asyncio.to_thread(self.store.queue_item, qid)

    async def move(self, qid: int, direction: int) -> None:
        async with self._lock:
            queued = await asyncio.to_thread(self.store.queue_items, ("queued",))
            idx = next((k for k, i in enumerate(queued) if i["id"] == qid), None)
            if idx is None:
                raise KeyError("no queued item with that id")
            j = idx + (-1 if direction < 0 else 1)
            if not 0 <= j < len(queued):
                return
            a, b = queued[idx], queued[j]
            await asyncio.to_thread(self.store.queue_update, a["id"], position=b["position"])
            await asyncio.to_thread(self.store.queue_update, b["id"], position=a["position"])

    async def remove(self, qid: int) -> None:
        async with self._lock:
            item = await asyncio.to_thread(self.store.queue_item, qid)
            if item is None:
                raise KeyError("no such item")
            if item["state"] == "running":
                raise ValueError("the item is running; stop its run first")
            await asyncio.to_thread(self.store.queue_update, qid, state="removed", ended_at=now(),
                                    outcome="removed by the operator")

    async def requeue(self, qid: int) -> None:
        """Puts a failed, stopped or removed item back at the head of the
        queue. It came out of the queue, so its last session is not resumed
        to go on working: that session writes a handoff, and a new session
        takes the handoff over and does the work."""
        async with self._lock:
            item = await asyncio.to_thread(self.store.queue_item, qid)
            if item is None or item["state"] not in ("failed", "stopped", "removed"):
                raise ValueError("only a failed, stopped or removed item can be queued again")
            queued = await asyncio.to_thread(self.store.queue_items, ("queued",))
            pos = min((i["position"] for i in queued), default=1) - 1
            await asyncio.to_thread(self.store.queue_update, qid, state="queued", position=pos,
                                    resume_of=item["run_id"], resume_mode="handoff" if item["run_id"] else None,
                                    ended_at=None, outcome=None)
        self._wake.set()

    async def set_paused(self, paused: bool) -> None:
        await asyncio.to_thread(self.store.scheduler_set, paused, now())
        self._wake.set()

    def pause_info(self, items: list[dict]) -> Optional[dict]:
        """When and why the scheduler is paused. A failed or stopped item
        pauses it in the same step that ends the item, so the item that
        ended at the pause's own timestamp is its cause (older rows: within
        a few seconds); with none, the operator paused it."""
        row = self.store.scheduler_row()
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
        paused = self.store.scheduler_paused()
        items = self.store.queue_items()
        running = next((i for i in items if i["state"] == "running"), None)
        queued = [i for i in items if i["state"] == "queued"]
        state = "paused" if paused else ("running" if running else ("waiting" if queued else "idle"))
        online = self.task is not None and not self.task.done()
        return {"state": state, "paused": paused, "online": online, "last_tick": self.last_tick, "current": running, "queued": queued,
                "history": sorted((i for i in items if i["state"] in ("done", "failed", "stopped", "removed")),
                                  key=lambda i: (i.get("ended_at") or i.get("added_at") or _EPOCH, i.get("id") or 0),
                                  reverse=True),
                "waiting_on": self.waiting_on if not running else None, "last_error": self.last_error,
                "pause": self.pause_info(items) if paused else None}

    # -- the loop ------------------------------------------------------------

    def start(self) -> None:
        self.task = asyncio.create_task(self._loop(), name="scheduler")

    async def recover(self) -> None:
        """After a restart the item that was running is queued again at the
        head, to resume its session."""
        for i in await asyncio.to_thread(self.store.queue_items, ("running",)):
            await asyncio.to_thread(self.store.queue_update, i["id"], state="queued", resume_of=i["run_id"], resume_mode="resume",
                                    outcome="the runner restarted during this item; it resumes")

    async def _loop(self) -> None:
        try:
            await self.recover()
        except Exception:
            log.exception("scheduler recover failed")
        while True:
            try:
                await self.tick()
                self.last_tick = now()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("scheduler tick failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=TICK_S)
            except asyncio.TimeoutError:
                pass

    async def _finish(self, item: dict, state: str, outcome: str, pause: bool) -> None:
        t = now()       # one timestamp: the pause names the item that caused it (pause_info)
        await asyncio.to_thread(self.store.queue_update, item["id"], state=state, ended_at=t, outcome=outcome)
        if pause:
            await asyncio.to_thread(self.store.scheduler_set, True, t)
        log.info("queue item %s %s: %s", item["id"], state, outcome)

    async def tick(self) -> None:
        if self.ex.closing:
            return                          # the service is stopping: leave the items as they are
        async with self._lock:
            items = await asyncio.to_thread(self.store.queue_items, ("running", "queued"))
            running = next((i for i in items if i["state"] == "running"), None)
            if running is not None:
                await self._watch(running)
                return
            if await asyncio.to_thread(self.store.scheduler_paused):
                return
            head = next((i for i in items if i["state"] == "queued"), None)
            if head is None:
                self.waiting_on = None
                return
            busy = self.ex.active_for(head["mkey"])
            if busy is not None:
                self.waiting_on = f"{head['mkey']} has an active Go ahead run ({busy.id}); waiting for it"
                return
            self.waiting_on = None
            await self._launch(head)

    async def _launch(self, item: dict) -> None:
        snap = await asyncio.to_thread(self.store.latest)
        m = snap and await asyncio.to_thread(self.store.milestone, snap["id"], item["mkey"])
        if not m or not m["order_path"]:
            await self._finish(item, "failed", "the milestone or its work order is not in the current snapshot",
                               pause=True)
            return
        resume_row = handoff_row = None
        if item.get("resume_of"):
            r = await asyncio.to_thread(self.store.run, item["resume_of"])
            if r and r.get("session_id"):
                if item.get("resume_mode") == "handoff":
                    handoff_row = r         # back in the queue: hand off to a new session
                else:
                    resume_row = r          # a lost run: its own session goes on
        try:
            run = await self.ex.start(mkey=item["mkey"], mid=m["mid"], sid=item["scope"],
                                      order_path=m["order_path"], note=item.get("note") or "",
                                      resume_of=resume_row, handoff_of=handoff_row,
                                      auto_gate=bool(item["auto_gate"]),
                                      model=item.get("model"), billing=item.get("billing"))
        except Exception as e:
            await self._finish(item, "failed", f"could not start: {e}", pause=True)
            return
        await asyncio.to_thread(self.store.queue_update, item["id"], state="running", run_id=run.id,
                                started_at=now(), outcome=None)

    async def _watch(self, item: dict) -> None:
        run = self.ex.runs.get(item["run_id"]) if item.get("run_id") else None
        if run is None:
            # Not in this process (a restart without recover, or a lost run).
            await asyncio.to_thread(self.store.queue_update, item["id"], state="queued",
                                    resume_of=item.get("run_id"), resume_mode="resume",
                                    outcome="its run is gone; it resumes")
            return
        marker = run.finished_marker
        if run.state in ("idle", "interrupted") and marker is not None:
            ok = not marker.startswith("stopped")
            await self.ex.stop(run)
            await self._finish(item, "done" if ok else "failed",
                               f"run {run.id}: {marker}", pause=not ok)
            return
        if run.state in ACTIVE_STATES:
            return                          # working, or waiting for the operator: the flow waits
        if run.state == "lost":
            # The runner stopped under it (a restart): resume its session.
            await asyncio.to_thread(self.store.queue_update, item["id"], state="queued", resume_of=run.id,
                                    resume_mode="resume", outcome=f"run {run.id} lost: {run.outcome}; it resumes")
            return
        if run.state == "stopped":
            await self._finish(item, "stopped", f"run {run.id} stopped by the operator before its end marker",
                               pause=True)
        else:
            await self._finish(item, "failed", f"run {run.id} {run.state}: {run.outcome or run.last_error}",
                               pause=True)

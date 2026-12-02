"""Scheduler flow against a live kdbs store with a fake executor (no Claude
session). Skipped unless RUNNER_TEST_STORE_PORT names a throwaway server."""

import asyncio
import os
from dataclasses import dataclass, field
from typing import Optional

import pytest

from runner.parser import Milestone, Snapshot
from runner.scheduler import Scheduler
from runner.store import Store

PORT = os.environ.get("RUNNER_TEST_STORE_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")


@dataclass
class FakeRun:
    id: int
    mkey: str
    sid: str
    auto_gate: bool
    state: str = "running"
    finished_marker: Optional[str] = None
    outcome: Optional[str] = None
    last_error: Optional[str] = None


@dataclass
class FakeExecutor:
    runs: dict = field(default_factory=dict)
    started: list = field(default_factory=list)
    stopped: list = field(default_factory=list)
    models: list = field(default_factory=list)
    billings: list = field(default_factory=list)
    api_ok: bool = False
    n: int = 0
    closing: object = None

    def active_for(self, mkey):
        return next((r for r in self.runs.values() if r.mkey == mkey and r.state in
                     ("starting", "running", "waiting", "interrupted", "idle")), None)

    def check_billing(self, billing, queue=None):
        mode = billing or "subscription"
        if mode not in ("subscription", "api") or (mode == "api" and not self.api_ok):
            raise ValueError("billing not available")
        return mode

    async def start(self, *, mkey, mid, sid, order_path, note="", resume_of=None, handoff_of=None,
                    auto_gate=False, model=None, billing=None):
        self.n += 1
        self.billings.append(billing)
        r = FakeRun(10_000 + self.n, mkey, sid, auto_gate)
        self.runs[r.id] = r
        self.models.append(model)
        self.started.append((mkey, sid, auto_gate, resume_of and resume_of["id"]))
        return r

    async def stop(self, run):
        run.state = "stopped"
        self.stopped.append(run.id)


def ms(key):
    return Milestone(key=key, mid=key, ordinal=1, line=1, status="written", last="", written="", opened="",
                     closed="", landed="", tag="", title=key + " title", order=f"v3/workorder-{key.lower()}.md")


def test_one_flow_in_order_pause_on_failure_and_wait_for_go_ahead():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    for i in st.queue_items(("queued", "running")):
        st.queue_update(i["id"], state="removed")
    st.scheduler_set(False, __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    st.write_snapshot(Snapshot("c" * 40, [ms("QA"), ms("QB"), ms("QC")], [], []))
    ex = FakeExecutor()
    sc = Scheduler(st, ex)

    async def flow():
        a = await sc.enqueue(mkey="QA", mid="QA", scope="ALL", auto_gate=True, note="", model="opus")
        z = await sc.enqueue(mkey="QZ", mid="QZ", scope="ALL", auto_gate=False, note="", model="gpt-4")
        assert z["model"] == "claude-opus-5-5"            # a model off the allowlist falls back, never raises
        await sc.remove(z["id"])
        await sc.enqueue(mkey="QB", mid="QB", scope="ALL", auto_gate=False, note="")
        with pytest.raises(ValueError):
            await sc.enqueue(mkey="QA", mid="QA", scope="ALL", auto_gate=False, note="")
        with pytest.raises(ValueError):                  # api billing without a server key
            await sc.edit(a["id"], {"billing": "api"})
        ex.api_ok = True
        edited = await sc.edit(a["id"], {"billing": "api", "model": "sonnet", "note": "go", "auto_gate": False})
        assert (edited["billing"], edited["model"], edited["note"], bool(edited["auto_gate"])) == ("api", "claude-opus-5-5", "go", False)
        await sc.edit(a["id"], {"model": "opus", "auto_gate": True})
        await sc.tick()
        assert ex.started == [("QA", "ALL", True, None)] and ex.models == ["opus"] and ex.billings == ["api"]
        with pytest.raises(ValueError):                  # a running item is not editable
            await sc.edit(a["id"], {"note": "late"})
        await sc.tick()                                  # QA still working: nothing new
        assert len(ex.started) == 1
        ra = next(iter(ex.runs.values()))
        ra.state, ra.finished_marker = "idle", "closed"
        await sc.tick()                                  # QA done, its session stopped
        assert ex.stopped == [ra.id] and st.queue_item(a["id"])["state"] == "done"
        await sc.tick()
        assert ex.started[-1] == ("QB", "ALL", False, None) and ex.models[-1] == "claude-opus-5-5"
        rb = ex.runs[max(ex.runs)]
        rb.state = "idle"                                # waiting for the operator: the flow waits
        await sc.tick()
        assert len(ex.started) == 2
        rb.finished_marker = "stopped: suite red"
        await sc.tick()                                  # failed -> paused
        assert st.scheduler_paused() and sc.status()["history"][0]["state"] == "failed"
        c = await sc.enqueue(mkey="QC", mid="QC", scope="QC-S1", auto_gate=False, note="")
        await sc.tick()
        assert len(ex.started) == 2                      # paused: nothing starts
        busy = await ex.start(mkey="QC", mid="QC", sid="ALL", order_path="x")   # a Go ahead run on QC
        ex.started.pop()
        await sc.set_paused(False)
        await sc.tick()
        assert len(ex.started) == 2 and "Go ahead" in sc.status()["waiting_on"]
        busy.state = "stopped"
        await sc.tick()
        assert ex.started[-1] == ("QC", "QC-S1", False, None)
        failed = sc.status()["history"][0]
        assert failed["mkey"] == "QB"
        await sc.requeue(failed["id"])
        q = sc.status()["queued"]
        assert q[0]["mkey"] == "QB" and q[0]["resume_of"] == rb.id
        assert q[0]["resume_mode"] == "handoff"          # back in the queue: a new session takes a handoff
        await sc.remove(q[0]["id"])
        assert all(i["mkey"] != "QB" for i in sc.status()["queued"])
        del c

    asyncio.run(flow())


def test_a_run_lost_to_a_restart_is_resumed_not_failed():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    for i in st.queue_items(("queued", "running")):
        st.queue_update(i["id"], state="removed")
    st.scheduler_set(False, __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    st.write_snapshot(Snapshot("d" * 40, [ms("QD")], [], []))
    ex = FakeExecutor()
    sc = Scheduler(st, ex)

    async def flow():
        a = await sc.enqueue(mkey="QD", mid="QD", scope="ALL", auto_gate=True, note="")
        await sc.tick()
        r = ex.runs[max(ex.runs)]
        ex.closing = True                       # the service is stopping
        r.state = "failed"
        await sc.tick()                         # nothing is decided while it stops
        assert st.queue_item(a["id"])["state"] == "running"
        ex.closing = None
        r.state, r.outcome = "lost", "the runner service stopped"
        await sc.tick()
        it = st.queue_item(a["id"])
        assert it["state"] == "queued" and it["resume_of"] == r.id and not st.scheduler_paused()

    asyncio.run(flow())


def test_pause_info_names_the_job_that_paused_it():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    for i in st.queue_items(("queued", "running")):
        st.queue_update(i["id"], state="removed")
    st.scheduler_set(False, __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    st.write_snapshot(Snapshot("e" * 40, [ms("QE")], [], []))
    ex = FakeExecutor()
    sc = Scheduler(st, ex)

    async def flow():
        a = await sc.enqueue(mkey="QE", mid="QE", scope="ALL", auto_gate=False, note="")
        await sc.tick()
        r = ex.runs[max(ex.runs)]
        r.state, r.outcome = "failed", "boom"
        await sc.tick()
        p = sc.status()["pause"]
        assert p["by"] == "failure" and p["item"]["id"] == a["id"] and p["item"]["state"] == "failed"
        await sc.set_paused(False)
        assert sc.status()["pause"] is None
        await sc.set_paused(True)
        assert sc.status()["pause"]["by"] == "operator"
        await sc.set_paused(False)

    asyncio.run(flow())


def test_a_pause_by_a_failed_job_is_reported_to_on_pause():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    for i in st.queue_items(("queued", "running")):
        st.queue_update(i["id"], state="removed")
    st.scheduler_set(False, __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    st.write_snapshot(Snapshot("f" * 40, [ms("QF")], [], []))
    ex = FakeExecutor()
    sc = Scheduler(st, ex)
    seen = []
    sc.on_pause = lambda q, paused, by, detail: seen.append((q, paused, by, detail))

    async def flow():
        await sc.enqueue(mkey="QF", mid="QF", scope="ALL", auto_gate=False, note="")
        await sc.tick()
        r = ex.runs[max(ex.runs)]
        r.state, r.outcome = "failed", "boom"
        await sc.tick()
        assert len(seen) == 1 and seen[0][:3] == (0, True, "auto") and "QF" in seen[0][3] and "failed" in seen[0][3]
        await sc.set_paused(False)

    asyncio.run(flow())

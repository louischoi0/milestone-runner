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


def test_one_flow_in_order_a_failed_job_is_flagged_and_the_queue_goes_on():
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
        b = await sc.enqueue(mkey="QB", mid="QB", scope="ALL", auto_gate=False, note="")
        assert not b["blocking"] and not st.queue_item(b["id"])["blocking"]       # off unless asked for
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
        await sc.tick()                                  # failed: kept on QB as an alert; the queue is not paused
        assert not st.scheduler_paused() and sc.status()["history"][0]["state"] == "failed"
        al = st.ms_attention("QB")
        assert al["cleared_at"] is None and "stopped: suite red" in al["reason"] and al["state"] == "failed"
        assert (al["item"], al["run_id"], al["queue"]) == (b["id"], rb.id, 0)
        assert [x["mkey"] for x in st.ms_attentions()].count("QB") == 1
        await sc.set_paused(True)                        # the operator's own pause still holds the queue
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
        al = st.ms_attention("QB")                       # queued again: the operator has answered the alert
        assert al["cleared_at"] is not None and al["cleared_by"] == "queued again"
        assert all(x["mkey"] != "QB" for x in st.ms_attentions())
        assert st.ms_attention_clear("QB", "again", al["cleared_at"]) is False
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
        a = await sc.enqueue(mkey="QE", mid="QE", scope="ALL", auto_gate=False, note="", blocking=True)
        assert st.queue_item(a["id"])["blocking"] is True
        await sc.tick()
        r = ex.runs[max(ex.runs)]
        r.state, r.outcome = "failed", "boom"
        await sc.tick()                         # a blocking item: its queue pauses, and the milestone is flagged too
        assert st.ms_attention("QE")["cleared_at"] is None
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
        f = await sc.enqueue(mkey="QF", mid="QF", scope="ALL", auto_gate=False, note="")
        await sc.edit(f["id"], {"blocking": True})        # the setting is editable while the item is queued
        await sc.tick()
        r = ex.runs[max(ex.runs)]
        r.state, r.outcome = "failed", "boom"
        await sc.tick()
        assert len(seen) == 1 and seen[0][:3] == (0, True, "auto") and "QF" in seen[0][3] and "failed" in seen[0][3]
        await sc.set_paused(False)

    asyncio.run(flow())


def fresh(commit, *keys):
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    for i in st.queue_items(("queued", "running")):
        st.queue_update(i["id"], state="removed")
    st.scheduler_set(False, __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    for a in st.ms_attentions():                # the alerts other tests left open
        st.ms_attention_clear(a["mkey"], "test", a["at"])
    st.write_snapshot(Snapshot(commit * 40, [ms(k) for k in keys], [], []))
    ex = FakeExecutor()
    return st, ex, Scheduler(st, ex)


def test_a_job_that_asks_for_the_operator_does_not_hold_the_next_one():
    """The policy of 2026-12-05: the need is kept on the milestone, and the queue starts its next item."""
    st, ex, sc = fresh("1", "QG", "QH", "QI")
    seen = []
    sc.on_pause = lambda *a: seen.append(a)

    async def flow():
        g = await sc.enqueue(mkey="QG", mid="QG", scope="ALL", auto_gate=True, note="")
        h = await sc.enqueue(mkey="QH", mid="QH", scope="ALL", auto_gate=True, note="")
        i = await sc.enqueue(mkey="QI", mid="QI", scope="ALL", auto_gate=True, note="")
        await sc.tick()
        rg = ex.runs[max(ex.runs)]
        rg.state, rg.finished_marker = "idle", "stopped: the close measured a regression"
        await sc.tick()                         # QG ends failed
        assert st.queue_item(g["id"])["state"] == "failed" and not st.scheduler_paused() and seen == []
        assert sc.status()["state"] == "waiting" and sc.status()["pause"] is None
        await sc.tick()                         # ... and QH starts on the next tick, with nobody resuming anything
        assert ex.started[-1][0] == "QH" and st.queue_item(h["id"])["state"] == "running"
        assert [a["mkey"] for a in st.ms_attentions()] == ["QG"]
        rh = ex.runs[max(ex.runs)]
        rh.state, rh.outcome = "failed", "the CLI exited"       # a run that fails is flagged the same way
        await sc.tick()
        await sc.tick()
        assert ex.started[-1][0] == "QI" and st.queue_item(i["id"])["state"] == "running"
        assert {a["mkey"] for a in st.ms_attentions()} == {"QG", "QH"} and not st.scheduler_paused()
        assert "the CLI exited" in st.ms_attention("QH")["reason"]
        ri = ex.runs[max(ex.runs)]
        ri.state = "stopped"                    # the operator's own stop: no alert, and no pause either
        await sc.tick()
        assert st.queue_item(i["id"])["state"] == "stopped" and st.ms_attention("QI") is None
        assert not st.scheduler_paused() and seen == []
        # a new item of a flagged milestone is the operator's answer too
        await sc.enqueue(mkey="QH", mid="QH", scope="ALL", auto_gate=True, note="go on with (b)")
        assert st.ms_attention("QH")["cleared_by"] == "queued again"
        assert [a["mkey"] for a in st.ms_attentions()] == ["QG"]
        # a later failure of the same milestone raises its alert again, in the same row
        await sc.tick()
        r2 = ex.runs[max(ex.runs)]
        r2.state, r2.finished_marker = "idle", "stopped: again"
        await sc.tick()
        al = st.ms_attention("QH")
        assert al["cleared_at"] is None and al["cleared_by"] is None and "again" in al["reason"]
        for k in ("QG", "QH"):
            st.ms_attention_clear(k, "test", al["at"])

    asyncio.run(flow())


def test_a_blocking_job_pauses_its_queue_when_it_fails_or_is_stopped():
    st, ex, sc = fresh("2", "QJ", "QK", "QL")

    async def flow():
        j = await sc.enqueue(mkey="QJ", mid="QJ", scope="ALL", auto_gate=True, note="", blocking=True)
        k = await sc.enqueue(mkey="QK", mid="QK", scope="ALL", auto_gate=True, note="", blocking=True)
        await sc.enqueue(mkey="QL", mid="QL", scope="ALL", auto_gate=True, note="")
        await sc.tick()
        rj = ex.runs[max(ex.runs)]
        rj.state, rj.finished_marker = "idle", "stopped: needs a decision"
        await sc.tick()
        assert st.scheduler_paused() and sc.status()["pause"]["item"]["id"] == j["id"]
        await sc.tick()
        assert len(ex.started) == 1             # nothing starts until the operator resumes
        assert st.ms_attention("QJ")["cleared_at"] is None
        await sc.set_paused(False)
        await sc.tick()
        rk = ex.runs[max(ex.runs)]
        assert rk.mkey == "QK"
        rk.state = "stopped"                    # stopped by the operator: a blocking item pauses here as well
        await sc.tick()
        assert st.scheduler_paused() and st.queue_item(k["id"])["state"] == "stopped"
        assert st.ms_attention("QK") is None
        await sc.requeue(k["id"])               # queued again, it is still blocking
        assert st.queue_item(k["id"])["blocking"] is True
        await sc.edit(k["id"], {"blocking": False})
        assert st.queue_item(k["id"])["blocking"] is False
        await sc.set_paused(False)
        await sc.tick()
        r2 = ex.runs[max(ex.runs)]
        r2.state, r2.finished_marker = "idle", "closed"
        await sc.tick()                         # done: nothing pauses, nothing is flagged
        assert st.queue_item(k["id"])["state"] == "done" and not st.scheduler_paused()
        st.ms_attention_clear("QJ", "test", st.ms_attention("QJ")["at"])

    asyncio.run(flow())


def test_the_step_times_of_a_milestone_come_from_its_events():
    from runner.msstate import MsState
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    m = MsState(st)
    key = "QM"
    before = st.ms_stamps(key)
    m.apply(key, "opened", source="session", session="s1")
    m.apply(key, "stage-started", source="runner", stage="QM-S0", run_id=1)
    m.apply(key, "stage-landed", source="runner", stage="QM-S0", run_id=1)
    m.apply(key, "stage-landed", source="runner", stage="QM-S1", run_id=1)
    m.apply(key, "stage-unlanded", source="operator", stage="QM-S1", note="a mistake")
    got = st.ms_stamps(key)
    assert got["opened"] is not None and got["opened"] != before["opened"]
    assert got["stages"]["QM-S0"]["started"] <= got["stages"]["QM-S0"]["landed"]
    assert got["stages"]["QM-S1"]["landed"] is None             # un-landed: it has no landed time
    # a close answers the milestone's alert
    st.ms_attention_put({"mkey": key, "at": got["opened"], "state": "failed", "run_id": 1, "item": 2, "queue": 1,
                         "reason": "stopped: it's 100 % a question"})
    a = st.ms_attention(key)
    assert a["queue"] == 1 and a["reason"] == "stopped: it's 100 % a question" and a["cleared_at"] is None
    m.apply(key, "closed", source="session", session="s1")
    a = st.ms_attention(key)
    assert a["cleared_at"] is not None and a["cleared_by"] == "closed (session)"
    assert st.ms_stamps(key)["closed"] is not None


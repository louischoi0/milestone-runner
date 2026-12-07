"""The milestone page's status control (POST /api/milestones/<key>/status): the operator sets the work status,
and a status that says "not to be worked on now" stops the milestone's run and takes it out of its queue,
without pausing the queue. The store is in memory; the scheduler, the status events and the route are real."""

import asyncio
import dataclasses
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from runner import config as config_mod, wire
from runner.scheduler import QueueSet, Scheduler
from runner.web.app import LEAVES_QUEUE, create_app
from tests.test_web_security import FakeStore

KEY = "k" * 24
BROWSER = {"x-api-key": KEY, "host": "127.0.0.1:8740"}


class MemStore(FakeStore):
    def __init__(self):
        self.items: dict[int, dict] = {}
        self.states: dict[str, dict] = {}
        self.events: list[dict] = []
        self.paused: dict[int, bool] = {}

    # milestones
    def milestone(self, snap, key):
        if key not in ("ZA", "ZB", "ZC"):
            return None
        return {"key": key, "mid": key, "eff_status": "written", "title": key, "order_path": f"o/{key}.md"}

    # queue
    def add(self, qid, mkey, state, queue=0, run_id=None):
        self.items[qid] = {"id": qid, "mkey": mkey, "mid": mkey, "scope": "ALL", "state": state, "queue": queue,
                           "position": qid, "run_id": run_id, "auto_gate": True, "note": "", "added_at": None,
                           "ended_at": None, "outcome": None, "resume_of": None}

    def queue_items(self, states=None, queue=None):
        return [dict(i) for i in sorted(self.items.values(), key=lambda i: i["position"])
                if (states is None or i["state"] in states) and (queue is None or i["queue"] == queue)]

    def queue_item(self, qid):
        return dict(self.items[qid]) if qid in self.items else None

    def queue_update(self, qid, **f):
        self.items[qid].update(f)

    def scheduler_paused(self, queue=0):
        return self.paused.get(queue, False)

    def scheduler_set(self, paused, at, queue=0):
        self.paused[queue] = paused

    def scheduler_row(self, queue=0):
        return {"paused": self.paused.get(queue, False), "updated_at": None}

    # milestone status
    def max_id(self, table):
        return max([e["id"] for e in self.events], default=0)

    def ms_state(self, mkey):
        return dict(self.states[mkey]) if mkey in self.states else None

    def ms_states(self):
        return {k: dict(v) for k, v in self.states.items()}

    def ms_state_put(self, st):
        self.states[st["mkey"]] = {**st, "landed": ",".join(st.get("landed") or [])}

    def ms_event_insert(self, e):
        self.events.append(e)

    def ms_events(self, mkey=None, limit=200):
        return [{"stage": None, "commit": None, "ref": None, "status": None, "run_id": None, "session": None,
                 "note": None, **e} for e in reversed(self.events) if mkey is None or e["mkey"] == mkey][:limit]


class Runs:
    """The executor as the routes see it: the active runs, and stop."""

    def __init__(self):
        self.runs, self.stopped, self.offline, self.apikey, self.ms = {}, [], False, None, None

    def add(self, rid, mkey, state="running"):
        self.runs[rid] = SimpleNamespace(id=rid, mkey=mkey, state=state, queue=0, finished_marker=None)

    def active_runs(self):
        return [r for r in self.runs.values() if r.state in ("starting", "running", "waiting", "interrupted", "idle")]

    def active_for(self, mkey):
        return next((r for r in self.active_runs() if r.mkey == mkey), None)

    def check_billing(self, billing, queue=None):
        return billing or "subscription"

    async def stop(self, run):
        if self.offline:
            raise RuntimeError("queue 0's worker is offline")
        run.state = "stopped"
        self.stopped.append(run.id)


@pytest.fixture
def world():
    store, ex = MemStore(), Runs()
    sched = QueueSet([Scheduler(store, ex, 0), Scheduler(store, ex, 1)])
    cfg = dataclasses.replace(config_mod.load(), api_key=KEY, web_host="127.0.0.1")
    c = TestClient(create_app(cfg, store, None, start_sync=False, executor=ex, scheduler=sched))
    return c, store, ex


def put(c, key, status, note=""):
    return c.post(f"/api/milestones/{key}/status", headers=BROWSER, json={"status": status, "note": note})


def test_the_statuses_that_take_a_milestone_out_of_the_queue():
    assert LEAVES_QUEUE == ("paused", "closed", "closed-narrow", "closed-paper", "abandoned")


def test_a_running_milestone_set_closed_is_stopped_and_its_queue_goes_on(world):
    c, store, ex = world
    store.add(1, "ZA", "running", run_id=71)
    store.add(2, "ZB", "queued")
    ex.add(71, "ZA")
    r = put(c, "ZA", "closed-narrow", "closed by hand")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "closed-narrow" and r.json()["was"] == "written" and len(r.json()["effects"]) == 2
    assert ex.stopped == [71]
    it = store.items[1]
    assert it["state"] == "done" and it["ended_at"] is not None
    assert it["outcome"] == "status set to closed-narrow by the operator; run 71 stopped"
    assert store.paused.get(0, False) is False and store.items[2]["state"] == "queued"     # the queue is not paused
    e = store.events[-1]
    assert (e["kind"], e["status"], e["source"], e["run_id"], e["note"]) == ("closed", "closed-narrow", "operator", 71,
                                                                             "closed by hand")
    assert store.states["ZA"]["status"] == "closed-narrow"

    sc = Scheduler(store, ex, 0)                        # the worker's flow, a tick later: the item has ended already
    asyncio.run(sc.finish(1, "stopped", "run 71 stopped by the operator before its end marker", True))
    assert store.items[1]["state"] == "done" and store.paused.get(0, False) is False


def test_a_queued_milestone_set_paused_or_abandoned_leaves_the_queue_as_removed(world):
    c, store, ex = world
    store.add(1, "ZA", "queued", queue=1)
    store.add(2, "ZB", "queued")
    assert put(c, "ZA", "paused").json()["effects"] == ["queue 1: the queued item (ALL) taken out as removed"]
    assert store.items[1]["state"] == "removed" and store.items[1]["outcome"] == "status set to paused by the operator"
    assert store.states["ZA"]["status"] == "paused" and store.events[-1]["kind"] == "status"
    assert store.events[-1]["note"] == "set on the milestone page (was written)"
    assert put(c, "ZB", "abandoned").status_code == 200
    assert store.items[2]["state"] == "removed" and store.events[-1]["kind"] == "closed" and ex.stopped == []


def test_open_written_and_branch_only_leave_the_queue_as_it_is(world):
    c, store, ex = world
    store.add(1, "ZA", "running", run_id=71)
    store.add(2, "ZB", "queued")
    ex.add(71, "ZA")
    for key, status in (("ZA", "open"), ("ZB", "open"), ("ZB", "branch-only"), ("ZB", "written")):
        r = put(c, key, status)
        assert r.status_code == 200 and r.json()["effects"] == [], (key, status)
    assert ex.stopped == [] and store.items[1]["state"] == "running" and store.items[2]["state"] == "queued"
    assert store.states["ZA"]["status"] == "open" and store.states["ZB"]["status"] == "written"
    n = len(store.events)
    assert put(c, "ZB", "written").json() == {"status": "written", "changed": False, "effects": []}
    assert len(store.events) == n                                                      # the same status: no event


def test_a_run_outside_the_queues_is_stopped_too(world):
    c, store, ex = world
    ex.add(72, "ZC", state="idle")
    assert put(c, "ZC", "paused").json()["effects"] == ["run 72 stopped (its session is kept)"]
    assert ex.stopped == [72] and store.states["ZC"]["status"] == "paused"


def test_nothing_changes_when_the_run_cannot_be_stopped_or_is_only_starting(world):
    c, store, ex = world
    store.add(1, "ZA", "running", run_id=71)
    ex.add(71, "ZA")
    ex.offline = True
    r = put(c, "ZA", "closed")
    assert r.status_code == 409 and "offline" in r.text
    assert store.items[1]["state"] == "running" and "ZA" not in store.states and store.events == []
    store.add(2, "ZB", "running")                       # claimed by its queue, its run not started yet
    r = put(c, "ZB", "paused")
    assert r.status_code == 409 and "being started" in r.text and store.items[2]["state"] == "running"


def test_what_is_refused(world):
    c, store, ex = world
    assert put(c, "ZA", "done").status_code == 400
    assert put(c, "NOPE", "closed").status_code == 404
    assert c.post("/api/milestones/ZA/status", json={"status": "closed"}).status_code == 401
    # a session's msync token opens the status API under /api/ms/ only, never this route
    assert c.post("/api/milestones/ZA/status", headers={wire.MSYNC_HEADER: "x" * 64, "host": "127.0.0.1:8740"},
                  json={"status": "closed"}).status_code == 401
    assert store.events == []


def test_an_item_is_taken_out_once_and_only_as_done_or_removed(world):
    c, store, ex = world
    store.add(1, "ZA", "running", run_id=71)
    ex.add(71, "ZA")
    sc = Scheduler(store, ex, 0)
    with pytest.raises(ValueError):
        asyncio.run(sc.take_out(1, "failed", "x"))
    assert asyncio.run(sc.take_out(1, "removed", "x"))["state"] == "running"
    assert asyncio.run(sc.take_out(1, "removed", "again")) is None and store.items[1]["outcome"] == "x"


# -- the operator's memo (POST /api/milestones/<key>/memo) ---------------------------------------------

class MemoStore(MemStore):
    def __init__(self):
        super().__init__()
        self.memos: dict[str, dict] = {}

    def ms_memo(self, mkey):
        return dict(self.memos[mkey]) if mkey in self.memos else None

    def ms_memo_put(self, mkey, text, at):
        self.memos[mkey] = {"text": text, "updated_at": at}


@pytest.fixture
def memo_world():
    store, ex = MemoStore(), Runs()
    cfg = dataclasses.replace(config_mod.load(), api_key=KEY, web_host="127.0.0.1")
    return TestClient(create_app(cfg, store, None, start_sync=False, executor=ex)), store


def memo(c, key, text, headers=BROWSER):
    return c.post(f"/api/milestones/{key}/memo", headers=headers, json={"text": text})


def test_the_memo_is_kept_whole_replaced_and_cleared(memo_world):
    c, store = memo_world
    r = memo(c, "ZA", "  sort: WAL family\r\nnext quarter  ")
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "sort: WAL family\nnext quarter" and store.memos["ZA"]["text"] == r.json()["text"]
    assert memo(c, "ZA", "B").json()["text"] == "B" and store.memos["ZA"]["text"] == "B"
    assert memo(c, "ZA", "").status_code == 200 and store.memos["ZA"]["text"] == ""
    assert store.events == [] and store.states == {}            # no status, history or session record is touched


def test_a_memo_too_long_or_for_no_milestone_is_refused_and_a_key_in_it_is_masked(memo_world):
    c, store = memo_world
    assert memo(c, "ZQ", "x").status_code == 404
    assert memo(c, "ZA", "가" * 1100).status_code == 400 and "ZA" not in store.memos     # 3300 bytes
    assert memo(c, "ZA", "가" * 1000).status_code == 200
    r = memo(c, "ZA", "key sk-ant-api03-" + "a" * 30)
    assert "sk-ant-api03-aaaa" not in store.memos["ZA"]["text"] and "[masked]" in r.json()["text"]


def test_the_memo_needs_the_operators_key(memo_world):
    c, store = memo_world
    assert memo(c, "ZA", "x", headers={"host": "127.0.0.1:8740"}).status_code in (401, 403)
    assert store.memos == {}

"""Two queues, each with its own worker process, against a live kdbs store.

The workers here are real `Worker` objects talking to the real web app over
its HTTP API (an in-process ASGI transport instead of a socket); only the
Claude session is replaced by a scripted one. Skipped unless
RUNNER_TEST_STORE_PORT names a throwaway server."""

import asyncio
import dataclasses
import os
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from runner import config as config_mod
from runner import hub as hub_mod
from runner import scheduler as scheduler_mod
from runner.executor import Executor, Limits
from runner.hub import Hub
from runner.parser import Milestone, Snapshot
from runner.scheduler import QueueSet, Scheduler
from runner.store import Store
from runner.web.app import create_app
from runner.worker import Link, Worker, WorkerConfig

PORT = os.environ.get("RUNNER_TEST_STORE_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")
KEY = "k" * 32
TOKENS = {0: "worker-zero-" + "0" * 24, 1: "worker-one-" + "1" * 24}
ASK = "sudo reboot"          # a command the policy holds for the operator


def ms(key):
    return Milestone(key=key, mid=key, ordinal=1, line=1, status="written", last="", written="", opened="",
                     closed="", landed="", tag="", title=key + " title", order=f"v3/workorder-{key.lower()}.md")


class ScriptedExecutor(Executor):
    """An executor whose session is a script: it follows the operator's
    prompts instead of Claude. Everything else is the real executor."""

    def prepare_worktree(self, mid):
        return f"wf-{mid.lower()}", Path(f"/nonexistent/wf-{mid.lower()}")

    async def _main(self, run):
        try:
            await self._emit(run, "operator", text=run.prompt, first=True)
            await self._set(run, state="running", session_id=f"sess-{run.id}")
            while True:
                cmd, arg = await run.commands.get()
                if cmd == "stop":
                    break
                if cmd != "prompt":
                    continue
                await self._emit(run, "operator", text=arg)
                if arg == "finish":
                    await self._emit(run, "text", text=f"MILESTONE {run.mid} closed")
                    run.finished_marker = "closed"
                    await self._set(run, state="idle", outcome="finished: closed")
                elif arg == "give up":
                    await self._emit(run, "text", text=f"MILESTONE {run.mid} stopped: no way on")
                    run.finished_marker = "stopped: no way on"
                    await self._set(run, state="idle", outcome="finished: stopped: no way on")
                elif arg == "ask":
                    res = await self._can_use_tool(run)("Bash", {"command": ASK}, None)
                    await self._emit(run, "text", text="allowed" if type(res).__name__.endswith("Allow") else "denied")
                else:
                    await self._emit(run, "text", text="echo " + arg)
            await self._set(run, state="stopped", ended_at=datetime.now(timezone.utc),
                            outcome=run.outcome or "stopped by the operator")
        except asyncio.CancelledError:
            await self._set(run, state="lost", ended_at=datetime.now(timezone.utc), outcome="the worker stopped")
            raise
        finally:
            for q in list(run.subscribers):
                q.put_nowait(None)
            if self.on_end is not None:
                self.on_end(run)


class Main:
    """The main process: the store, the hub, the queues and the web app."""

    def __init__(self, store):
        self.hub = Hub(store, queues=2)
        self.queues = QueueSet([Scheduler(store, self.hub, q) for q in (0, 1)])
        self.hub.attach(self.queues)
        cfg = dataclasses.replace(config_mod.load(), api_key=KEY, web_host="127.0.0.1", queues=2,
                                  worker_tokens=dict(TOKENS))
        self.app = create_app(cfg, store, None, start_sync=False, executor=self.hub, scheduler=self.queues)
        self.transport = httpx.ASGITransport(app=self.app)
        self.web = httpx.AsyncClient(transport=self.transport, base_url="http://main",
                                     headers={"x-api-key": KEY})

    def client(self):
        return httpx.AsyncClient(transport=self.transport, base_url="http://main")


def worker(main, queue, token=None):
    cfg = WorkerConfig(queue=queue, main_url="http://main", token=token or TOKENS[queue], name=f"w{queue}",
                       ckdbs_dir=Path("/nonexistent"), key_file=Path("/nonexistent"))
    ex = ScriptedExecutor(None, cfg.ckdbs_dir, Limits(), queue=queue)
    w = Worker(cfg, executor=ex, link=Link("http://main", cfg.token, main.client()))
    w.poll_wait = 0.2
    return w


async def until(cond, what, timeout=10.0):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        v = cond()
        if asyncio.iscoroutine(v):
            v = await v
        if v:
            return v
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for: {what}")


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(scheduler_mod, "TICK_S", 0.1)
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    now = datetime.now(timezone.utc)
    for i in st.queue_items(("queued", "running")):
        st.queue_update(i["id"], state="removed")
    for r in st.runs(limit=200):
        if r["state"] in ("starting", "running", "waiting", "interrupted", "idle"):
            st.run_update(r["id"], state="stopped", ended_at=now)
    for q in (0, 1):
        st.scheduler_set(False, now, q)
    st.write_snapshot(Snapshot("f" * 40, [ms(k) for k in ("WA", "WB", "WC", "WD")], [], []))
    return st


def running(st, queue):
    items = st.queue_items(("running",), queue)
    return items[0] if items and items[0].get("run_id") else None


def test_two_queues_run_in_parallel_and_do_not_block_each_other(store):
    st = store

    async def flow():
        main = Main(st)
        w0, w1 = worker(main, 0), worker(main, 1)
        w0.start(); w1.start()
        try:
            await until(lambda: all(l.online for l in main.hub.links), "both workers online")
            # The form: no queue field is queue 0 (the default, the main server's); queue=1 is the other server's.
            r = await main.web.post("/m/WA/queue", data={"sid": "ALL", "auto_gate": "on"})
            assert r.status_code == 303 and r.headers["location"] == "/queue#queue-0"
            r = await main.web.post("/m/WB/queue", data={"sid": "ALL", "queue": "1"})
            assert r.status_code == 303 and r.headers["location"] == "/queue#queue-1"
            assert (await main.web.post("/m/WC/queue", data={"sid": "ALL", "queue": "7"})).status_code == 400
            # one job, one queue: WA is in queue 0, so queue 1 refuses it
            assert (await main.web.post("/m/WA/queue", data={"sid": "ALL", "queue": "1"})).status_code == 409
            a = await until(lambda: running(st, 0), "queue 0 runs WA")
            b = await until(lambda: running(st, 1), "queue 1 runs WB")          # at the same time
            assert (a["mkey"], b["mkey"]) == ("WA", "WB")
            ra, rb = st.run(a["run_id"]), st.run(b["run_id"])
            assert (ra["queue"], rb["queue"]) == (0, 1) and ra["id"] != rb["id"]
            assert a["run_id"] in w0.ex.runs and b["run_id"] in w1.ex.runs      # each on its own worker
            await until(lambda: getattr(main.hub.runs.get(b["run_id"]), "state", "") == "running", "main mirrors the run")
            j = (await main.web.get("/api/queue")).json()
            assert [q["state"] for q in j["queues"]] == ["running", "running"] and j["state"] == "running"
            assert all(q["online"] for q in j["queues"]) and j["queues"][1]["worker"] == "w1" + "@" + os.uname().nodename

            # queue 1's run finishes: its next item starts; queue 0 is untouched
            await main.web.post("/m/WC/queue", data={"sid": "ALL", "queue": "1"})
            assert (await main.web.post(f"/api/runs/{b['run_id']}/prompt", json={"text": "finish"})).status_code == 200
            c = await until(lambda: (running(st, 1) or {}).get("mkey") == "WC" and running(st, 1), "queue 1 goes on to WC")
            assert st.queue_item(b["id"])["state"] == "done" and st.run(b["run_id"])["state"] == "stopped"
            assert running(st, 0)["id"] == a["id"]
            evs = [e for e in main.hub.runs[b["run_id"]].events]
            assert [e["seq"] for e in evs] == list(range(len(evs)))             # in order, none twice
            assert any(e.get("text") == "MILESTONE WB closed" for e in evs)
            assert len(st.events(b["run_id"])) == len(evs)                      # main stored what the worker sent

            # queue 0's run is stopped by the operator: no queue pauses for it (the item was not blocking)
            assert (await main.web.post(f"/api/runs/{a['run_id']}/stop")).status_code == 200
            await until(lambda: st.queue_item(a["id"])["state"] == "stopped", "queue 0's item stopped")
            assert not st.scheduler_paused(0) and not st.scheduler_paused(1)
            # the operator pauses queue 0: an item queued there waits, and queue 1 goes on
            assert (await main.web.post("/api/scheduler", json={"paused": True, "queue": 0})).status_code == 200
            await main.web.post("/m/WD/queue", data={"sid": "ALL", "blocking": "on"})
            await asyncio.sleep(0.5)
            assert running(st, 0) is None and st.run(c["run_id"])["state"] == "running"

            # an approval held on queue 1 is answered from the web
            await main.web.post(f"/api/runs/{c['run_id']}/prompt", json={"text": "ask"})
            mc = main.hub.runs[c["run_id"]]
            await until(lambda: mc.pending and mc.state == "waiting", "the approval reaches main")
            aid = mc.pending[0]["id"]
            assert (await main.web.get(f"/api/runs/{c['run_id']}")).json()["pending"][0]["id"] == aid
            assert (await main.web.post(f"/api/runs/{c['run_id']}/approvals/{aid}", json={"allow": True})).status_code == 200
            await until(lambda: any(e.get("text") == "allowed" for e in mc.events), "the answer reaches the session")
            assert st.approvals(c["run_id"])[0]["answer"] == "allow"

            # pause and resume are per queue
            assert (await main.web.post("/api/scheduler", json={"paused": False, "queue": 0})).status_code == 200
            d = await until(lambda: running(st, 0), "queue 0 resumes with WD")
            assert d["mkey"] == "WD" and d["blocking"] is True                  # the form's Blocking box

            # WD's session ends with the stopped marker: a blocking item, so queue 0 pauses, through the worker
            await until(lambda: running(st, 0).get("run_id"), "WD's run is recorded")
            d = running(st, 0)
            await main.web.post(f"/api/runs/{d['run_id']}/prompt", json={"text": "give up"})
            await until(lambda: st.queue_item(d["id"])["state"] == "failed", "WD ends failed")
            assert st.scheduler_paused(0) and not st.scheduler_paused(1)
            al = (await main.web.get("/api/attention")).json()["attention"]
            mine = [x for x in al if x["mkey"] == "WD"]
            assert mine and mine[0]["kind"] == "stopped" and mine[0]["item"] == d["id"] and mine[0]["queue"] == 0
            assert "stopped: no way on" in mine[0]["reason"]
            assert (await main.web.post("/api/attention/WD/clear")).status_code == 200
            assert (await main.web.post("/api/attention/WD/clear")).status_code == 409
            assert not [x for x in (await main.web.get("/api/attention")).json()["attention"] if x["mkey"] == "WD"]
        finally:
            await w0.stop(drain_s=3); await w1.stop(drain_s=3)

    asyncio.run(flow())


def test_main_restart_keeps_the_session_and_a_worker_restart_resumes_it(store, monkeypatch):
    st = store

    async def flow():
        main = Main(st)
        w1 = worker(main, 1)
        w1.start()
        try:
            await until(lambda: main.hub.links[1].online, "worker 1 online")
            await main.web.post("/m/WA/queue", data={"sid": "ALL", "queue": "1"})
            a = await until(lambda: running(st, 1), "queue 1 runs WA")
            rid = a["run_id"]
            await main.web.post(f"/api/runs/{rid}/prompt", json={"text": "one"})
            await until(lambda: any(e.get("text") == "echo one" for e in main.hub.runs[rid].events), "event at main")

            # main restarts: a new hub and app over the same store. The worker and its session go on.
            main2 = Main(st)
            w1.link.client = main2.client()
            await main2.web.get("/api/queue")
            await until(lambda: main2.hub.links[1].online and rid in main2.hub.runs, "the worker reconnects")
            m2 = main2.hub.runs[rid]
            assert st.run(rid)["state"] == "running" and m2.state == "running"      # not lost
            assert any(e.get("text") == "echo one" for e in m2.events)              # the mirror is rebuilt
            await main2.web.post(f"/api/runs/{rid}/prompt", json={"text": "two"})
            await until(lambda: any(e.get("text") == "echo two" for e in m2.events), "a command after the restart")
            assert [e["seq"] for e in m2.events] == list(range(len(m2.events)))
            assert w1.ex.runs[rid].state == "running"

            # main is away for a while: the session's writes are kept and arrive later
            w1.link.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
            await w1.ex._emit(w1.ex.runs[rid], "text", text="written while main was away")
            await asyncio.sleep(0.4)
            assert not any(e.get("text") == "written while main was away" for e in m2.events)
            w1.link.client = main2.client()
            await until(lambda: any(e.get("text") == "written while main was away" for e in m2.events),
                        "the kept write arrives")

            # the worker restarts: its run is lost, and its queue resumes that session on the new worker
            await w1.stop(drain_s=3)
            assert st.run(rid)["state"] == "lost"
            w1b = worker(main2, 1)
            w1b.start()
            try:
                b = await until(lambda: running(st, 1) if (running(st, 1) or {}).get("run_id") != rid else None,
                                "queue 1 resumes WA")
                r2 = w1b.ex.runs[b["run_id"]]
                assert b["id"] == a["id"] and r2.resumed_from == rid and r2.resume_session == f"sess-{rid}"
                assert not st.scheduler_paused(1)
            finally:
                await w1b.stop(drain_s=3)
        finally:
            if w1.loop.task and not w1.loop.task.done():
                await w1.stop(drain_s=3)

    asyncio.run(flow())


def test_an_offline_worker_refuses_a_go_ahead_but_takes_queue_items(store, monkeypatch):
    st = store
    monkeypatch.setattr(hub_mod, "STALE_S", 0.6)

    async def flow():
        main = Main(st)
        w0 = worker(main, 0)
        w0.start()
        try:
            await until(lambda: main.hub.links[0].online, "worker 0 online")
            # queue 1 has no worker: a Go ahead there is refused, an item is accepted and waits
            r = await main.web.post("/m/WB/run", data={"sid": "ALL", "queue": "1"})
            assert r.status_code == 409 and "offline" in r.text
            assert (await main.web.post("/m/WB/queue", data={"sid": "ALL", "queue": "1"})).status_code == 303
            html = (await main.web.get("/m/WC")).text
            sel = html.split('name="queue"')[1].split("</select>")[0]
            assert 'value="0" selected' in sel and "Queue 0 — main server" in sel
            assert "Queue 1 — server 1 (worker offline)" in sel and 'value="1" selected' not in sel
            # queue 0 works meanwhile: a Go ahead with the default queue starts on worker 0
            r = await main.web.post("/m/WA/run", data={"sid": "ALL"})
            assert r.status_code == 303
            rid = int(r.headers["location"].rsplit("/", 1)[1])
            assert st.run(rid)["queue"] == 0 and rid in w0.ex.runs
            page = (await main.web.get("/queue")).text
            q1 = page.split('id="queue-1"')[1].split("</section>")[0]
            assert "worker offline" in q1 and "WB" in q1
            # the other server's worker connects: its queued item starts
            w1 = worker(main, 1)
            w1.start()
            try:
                b = await until(lambda: running(st, 1), "queue 1 starts when its worker connects")
                assert b["mkey"] == "WB" and st.run(b["run_id"])["queue"] == 1
                # a run is resumed on the worker that ran it, whatever the form says
                await main.web.post(f"/api/runs/{rid}/stop")
                await until(lambda: st.run(rid)["state"] == "stopped", "run stopped")
                r = await main.web.post(f"/api/runs/{rid}/resume", json={"text": "go on"})
                assert r.status_code == 200 and st.run(r.json()["run"])["queue"] == 0
            finally:
                await w1.stop(drain_s=3)
        finally:
            await w0.stop(drain_s=3)

    asyncio.run(flow())


def test_a_worker_with_other_code_or_a_wrong_token_is_refused(store, monkeypatch):
    st = store

    async def flow():
        main = Main(st)
        bad = worker(main, 1, token="x" * 40)
        with pytest.raises(Exception) as e:
            await bad.poll_once(wait=0)
        assert "401" in str(e.value)
        await bad.link.close()
        w1 = worker(main, 1)
        with pytest.raises(Exception) as e:      # a worker running other code than main
            await w1.link.call("/api/worker/poll", {"boot": "b", "fingerprint": "0" * 16, "wait": 0})
        assert "409" in str(e.value) and "not main's" in str(e.value)
        assert not main.hub.links[1].online and "refused" in main.hub.presence(1)["last_error"]
        # a queue's token is that queue's only: worker 1's token cannot act for queue 0
        c = main.client()
        r = await c.post("/api/worker/rpc", json={"m": "claim"}, headers={"x-worker-token": TOKENS[1]})
        assert r.status_code == 200
        # the web key does not open the worker API, and a worker token opens nothing else
        assert (await c.post("/api/worker/rpc", json={"m": "claim"}, headers={"x-api-key": KEY})).status_code == 401
        assert (await c.get("/api/queue", headers={"x-worker-token": TOKENS[1]})).status_code == 401
        assert (await c.get("/", headers={"x-worker-token": TOKENS[1]}, follow_redirects=False)).status_code == 303
        # a session's msync token: the status API only
        from runner import wire
        mt = {"x-msync-token": wire.msync_token(TOKENS[1])}
        assert (await c.get("/api/queue", headers=mt)).status_code == 200
        r = await c.post("/api/ms/WA/events", json={"kind": "note", "note": "from a session"}, headers=mt)
        assert r.status_code == 200
        assert (await c.post("/api/scheduler", json={"paused": True}, headers=mt)).status_code == 401
        assert (await c.post("/api/worker/rpc", json={"m": "claim"}, headers=mt)).status_code == 401
        assert (await c.get("/runs", headers=mt, follow_redirects=False)).status_code == 303
        await w1.link.close(); await c.aclose()

    asyncio.run(flow())

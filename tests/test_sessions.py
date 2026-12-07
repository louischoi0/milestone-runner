"""The prompt box's session tabs (the board): a prompt straight to a milestone's working session
(/api/sessions/), "interrupt and say" through the executor, the hub and a worker, and what the assistant
may propose beyond the queues (runner/chat.py ACTIONS).

The web tests use a recording stand-in for the executor; the executor tests use test_handoff's scripted
Claude session with the real executor."""

import asyncio
import dataclasses
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from runner import chat, config as config_mod, wire
from runner.executor import Limits
from runner.hub import Hub, MirrorRun
from runner.web.app import create_app
from runner.worker import Link, Worker, WorkerConfig
from tests.test_chat import ASSISTANT, BROWSER, TOKEN, ChatStore, Sched, propose
from tests.test_handoff import Session, end, result, say, start, until, world  # noqa: F401  (world: a fixture)

AT = datetime(2026, 12, 5, 1, 0, 0, tzinfo=timezone.utc)


def a_run(rid, mkey, state="running", queue=0, pending=None, events=None):
    return SimpleNamespace(id=rid, mkey=mkey, sid="ALL", state=state, queue=queue, auto_gate=False, model="opus",
                           model_used=None, outcome=None, finished_marker=None, started_at=AT,
                           pending=list(pending or []), events=list(events or []), subscribers=set())


class Ex:
    """What main asks of its executor (the hub), recorded."""

    apikey = None

    def __init__(self):
        self.calls = []
        self.offline = False
        self.runs = {
            7: a_run(7, "GB", pending=[{"id": 3, "tool": "Bash", "ask": "sudo reboot", "reason": "held for the operator"}],
                     events=[{"seq": 0, "ts": AT.isoformat(), "kind": "operator", "text": "the run's prompt", "first": True},
                             {"seq": 1, "ts": AT.isoformat(), "kind": "text", "text": "building"},
                             {"seq": 2, "ts": AT.isoformat(), "kind": "tool", "id": "t1", "name": "Bash", "what": "make"},
                             {"seq": 3, "ts": AT.isoformat(), "kind": "approval", "id": 3, "ask": "sudo reboot"}]),
            8: a_run(8, "WAL-AB-002", state="idle", queue=1),
            9: a_run(9, "DY", state="stopped"),
        }

    def active_runs(self):
        return [r for r in self.runs.values() if r.state not in ("stopped", "failed", "lost")]

    def active_for(self, mkey):
        return next((r for r in self.active_runs() if r.mkey == mkey), None)

    def _do(self, *call):
        if self.offline:
            raise RuntimeError("queue 0's worker (renoir) is offline")
        self.calls.append(call)

    async def send(self, run, text):
        self._do("send", run.id, text)

    async def interrupt(self, run, then=None):
        self._do("interrupt", run.id, then)

    async def stop(self, run):
        self._do("stop", run.id)

    async def set_auto_gate(self, run, on):
        self._do("auto_gate", run.id, on)

    def answer(self, run, aid, allow, note):
        if not any(a["id"] == aid for a in run.pending):
            raise KeyError("no pending approval with that id")
        self._do("answer", run.id, aid, allow, note)

    async def start(self, **kw):
        self._do("start", kw)
        return SimpleNamespace(id=99)


class Store(ChatStore):
    def run(self, rid):
        row = lambda rid, mkey, state: {"id": rid, "mkey": mkey, "sid": "ALL", "state": state, "auto_gate": False,
                                        "session_id": f"sess-{rid}", "model": "opus", "queue": 0}
        return {7: row(7, "GB", "running"), 9: row(9, "DY", "stopped")}.get(rid)

    def milestone(self, snap, key):
        return {"key": key, "mid": key, "order_path": f"v3/workorder-{key.lower()}.md", "eff_status": "open",
                "title": key} if key in ("GB", "DY") else None

    def events(self, run_id, after=-1):
        return [json.dumps({"seq": n, "kind": "text", "text": f"line {n}"}) for n in range(10) if n > after]


class EditSched(Sched):
    async def edit(self, qid, changes):
        self.calls.append(("edit", qid, changes))
        if qid == 99:
            raise ValueError("only a queued item can be changed")
        return {"id": qid, **changes}


def make():
    store, sched, ex = Store(), EditSched(), Ex()
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token=TOKEN,
                              queues=2, queue_labels=("renoir", "gogh"), worker_tokens={0: "w" * 32})
    c = TestClient(create_app(cfg, store, None, start_sync=False, executor=ex, scheduler=sched))
    return c, ex, sched


# -- the sessions, by milestone ------------------------------------------------------

def test_the_open_sessions_are_listed_one_per_milestone_with_what_they_wait_for():
    c, ex, _ = make()
    assert c.get("/api/sessions").status_code == 401
    d = c.get("/api/sessions", headers=BROWSER).json()["sessions"]
    assert [(s["mkey"], s["run"], s["state"], s["queue"]) for s in d] == [("GB", 7, "running", 0), ("WAL-AB-002", 8, "idle", 1)]
    assert d[0]["pending"][0]["id"] == 3 and d[0]["pending"][0]["ask"] == "sudo reboot" and d[1]["pending"] == []
    assert d[0]["started_at"].startswith("2026-12-05T01:00:00") and d[0]["model"] == "opus"    # the page shows KST


def test_a_prompt_goes_straight_to_the_milestones_session_and_can_cut_the_turn():
    c, ex, _ = make()
    r = c.post("/api/sessions/gb/prompt", json={"text": " use the smaller buffer "}, headers=BROWSER)
    assert r.status_code == 200 and r.json() == {"ok": True, "run": 7}                # the key's active run, whichever it is
    r = c.post("/api/sessions/WAL-AB-002/prompt", json={"text": "stop the benchmark", "interrupt": True}, headers=BROWSER)
    assert r.json()["run"] == 8
    assert c.post("/api/sessions/GB/interrupt", headers=BROWSER).json()["run"] == 7
    assert ex.calls == [("send", 7, "use the smaller buffer"), ("interrupt", 8, "stop the benchmark"), ("interrupt", 7, None)]


def test_a_prompt_is_refused_with_its_reason():
    c, ex, _ = make()
    assert c.post("/api/sessions/GB/prompt", json={"text": "  "}, headers=BROWSER).status_code == 400
    assert c.post("/api/sessions/GB/prompt", json={"text": "x" * 20001}, headers=BROWSER).status_code == 400
    r = c.post("/api/sessions/DY/prompt", json={"text": "hi"}, headers=BROWSER)         # its run has ended
    assert r.status_code == 409 and "no working session is open on DY" in r.json()["error"]
    assert c.post("/api/sessions/ZZ/interrupt", headers=BROWSER).status_code == 409
    ex.offline = True
    r = c.post("/api/sessions/GB/prompt", json={"text": "hi"}, headers=BROWSER)
    assert r.status_code == 409 and "offline" in r.json()["error"] and ex.calls == []


def test_only_the_operator_reaches_a_session():
    c, ex, _ = make()
    msync = {"x-msync-token": wire.msync_token("w" * 32), "host": "127.0.0.1:8740"}
    for h in (ASSISTANT, msync, {"x-worker-token": "w" * 32, "host": "127.0.0.1:8740"}, {"host": "127.0.0.1:8740"}):
        assert c.post("/api/sessions/GB/prompt", json={"text": "hi"}, headers=h).status_code == 401
        assert c.post("/api/sessions/GB/interrupt", headers=h).status_code == 401
        assert c.get("/api/sessions", headers=h).status_code == 401
    r = c.post("/api/sessions/GB/prompt", json={"text": "hi"}, headers={**BROWSER, "origin": "https://evil.example"})
    assert r.status_code == 403 and ex.calls == []                                     # another site's page cannot prompt


def test_the_run_pages_interrupt_takes_a_word_too():
    c, ex, _ = make()
    assert c.post("/api/runs/7/interrupt", headers=BROWSER).status_code == 200          # as before: no body
    assert c.post("/api/runs/7/interrupt", json={"text": "then say this"}, headers=BROWSER).status_code == 200
    assert ex.calls == [("interrupt", 7, None), ("interrupt", 7, "then say this")]


def test_the_stream_gives_a_tail_of_what_exists_then_what_is_new():
    c, ex, _ = make()

    class EndsAtOnce(set):                       # the stream's own queue gets the end mark as soon as it subscribes
        def add(self, q):
            q.put_nowait(None)

    ex.runs[7].subscribers = EndsAtOnce()
    del ex.runs[9]                               # an ended run main no longer holds: read from the store
    seqs = lambda body: [json.loads(l[6:])["seq"] for l in body.splitlines() if l.startswith("data: {\"seq\"")]
    assert seqs(c.get("/runs/7/stream", headers=BROWSER).text) == [0, 1, 2, 3]
    assert seqs(c.get("/runs/7/stream?tail=2", headers=BROWSER).text) == [2, 3]
    assert seqs(c.get("/runs/7/stream?tail=50", headers=BROWSER).text) == [0, 1, 2, 3]
    assert seqs(c.get("/runs/7/stream?tail=3&after=2", headers=BROWSER).text) == [3]
    assert seqs(c.get("/runs/9/stream?tail=3", headers=BROWSER).text) == [7, 8, 9]       # an ended run: from the store


def test_the_board_has_a_tab_per_destination_and_the_milestone_page_links_to_its_session():
    c, ex, _ = make()
    html = c.get("/", headers=BROWSER).text
    box = html.split('id="chat"')[1].split("</section>")[0]
    assert 'id="chat-tabs"' in box and 'data-target="assistant"' in box and 'id="session-log"' in box
    assert 'id="chat-cut"' in box and 'id="cs-interrupt"' in box and 'id="session-approvals"' in box
    js = c.get("/static/chat.js", headers=BROWSER).text
    for part in ("/api/sessions", "/prompt", "interrupt: cut.checked", "/stream?tail=", "/approvals/"):
        assert part in js, part
    assert "innerHTML" not in js                                                        # session text is never markup


# -- what the assistant may propose ----------------------------------------------------

def test_the_new_actions_are_typed_and_checked():
    ok = chat.check_action
    assert ok("session_prompt", {"mkey": "gb", "text": "go on", "interrupt": "true"}) == {"mkey": "gb", "text": "go on", "interrupt": True}
    assert ok("session_prompt", {"mkey": "gb", "text": "go on", "interrupt": "false"})["interrupt"] is False
    assert ok("run_interrupt", {"run": "7"}) == {"run": 7}
    assert ok("run_auto_gate", {"run": 7, "on": False}) == {"run": 7, "on": False}      # false is a value, not a gap
    assert ok("run_approval", {"run": 7, "approval": "3", "allow": True, "note": "ok"})["approval"] == 3
    assert ok("queue_edit", {"item": 5, "model": "opus", "auto_gate": 0}) == {"item": 5, "model": "opus", "auto_gate": False}
    assert ok("ms_status", {"mkey": "GB", "status": "paused"})["status"] == "paused"
    assert ok("sync_new", {}) == {}
    for bad in [("session_prompt", {"mkey": "GB"}), ("run_auto_gate", {"run": 7}), ("queue_edit", {"item": 5}),
                ("ms_status", {"mkey": "GB", "status": "done"}), ("run_approval", {"run": 7, "allow": True}),
                ("run_prompt", {"run": 7, "text": "가" * 300}),                           # 900 bytes: too long to keep
                ("publish", {})]:
        with pytest.raises(ValueError):
            ok(*bad)
    assert chat.describe_action("session_prompt", {"mkey": "gb", "text": "go on", "interrupt": True}) == \
        "Interrupt GB's session, then say: go on"
    assert chat.describe_action("run_approval", {"run": 7, "approval": 3, "allow": False}) == "Deny approval 3 of run 7"
    assert set(chat.ACTIONS) >= {"queue_pause", "queue_resume", "queue_requeue", "queue_dequeue", "queue_move", "queue_add",
                                 "queue_edit", "run_stop", "run_prompt", "run_interrupt", "session_prompt",
                                 "run_auto_gate", "run_approval", "run_resume", "ms_event", "ms_status", "sync_new"}


def test_a_confirmed_proposal_reaches_the_session_and_nothing_happens_before():
    c, ex, sched = make()
    mid, acts = propose(c, [
        {"kind": "session_prompt", "args": {"mkey": "gb", "text": "측정은 건너뛰고 S3로", "interrupt": True}, "reason": "r"},
        {"kind": "run_interrupt", "args": {"run": 7}, "reason": "r"},
        {"kind": "run_auto_gate", "args": {"run": 8, "on": True}, "reason": "r"},
        {"kind": "run_approval", "args": {"run": 7, "approval": 3, "allow": False, "note": "not on this host"}, "reason": "r"},
        {"kind": "run_approval", "args": {"run": 7, "approval": 44, "allow": True}, "reason": "r"},
        {"kind": "queue_edit", "args": {"item": 5, "model": "opus"}, "reason": "r"},
        {"kind": "session_prompt", "args": {"mkey": "DY", "text": "hi"}, "reason": "r"}])
    assert len(acts) == 7 and ex.calls == [] and sched.calls == []
    assert acts[0]["label"] == "Interrupt GB's session, then say: 측정은 건너뛰고 S3로"
    done = [c.post(f"/api/chat/{mid}/actions/{n}", json={"do": "confirm"}, headers=BROWSER).json()["action"] for n in range(7)]
    assert [a["state"] for a in done] == ["done", "done", "done", "done", "failed", "done", "failed"]
    assert "run 7" in done[0]["result"] and "no pending approval" in done[4]["result"] and "no working session" in done[6]["result"]
    assert ex.calls == [("interrupt", 7, "측정은 건너뛰고 S3로"), ("interrupt", 7, None), ("auto_gate", 8, True),
                        ("answer", 7, 3, False, "not on this host")]
    assert sched.calls == [("edit", 5, {"model": "opus"})]
    assert c.post(f"/api/chat/{mid}/actions/0", json={"do": "confirm"}, headers=BROWSER).status_code == 409    # once


def test_resume_status_and_sync_go_through_the_pages_own_code(monkeypatch):
    import runner.web.app as app_mod
    seen = []

    class Ms:
        def __init__(self, *a, **k): pass
        def apply(self, key, kind, **kw): seen.append((key, kind, kw)); return {"status": kw.get("status")}
        def view(self, key): return {"status": "paused", "history": [], "landed": [], "stage": None}
        def states(self): return {}
    monkeypatch.setattr(app_mod, "MsState", Ms)
    c, ex, _ = make()
    mid, acts = propose(c, [{"kind": "run_resume", "args": {"run": 9, "text": "continue", "auto_gate": True}, "reason": "r"},
                            {"kind": "run_resume", "args": {"run": 7}, "reason": "r"},
                            {"kind": "ms_status", "args": {"mkey": "dy", "status": "open", "note": "back to work"}, "reason": "r"},
                            {"kind": "sync_new", "args": {}, "reason": "r"}])
    done = [c.post(f"/api/chat/{mid}/actions/{n}", json={"do": "confirm"}, headers=BROWSER).json()["action"] for n in range(4)]
    assert [a["state"] for a in done] == ["done", "failed", "done", "failed"]
    kw = ex.calls[0][1]
    assert ex.calls[0][0] == "start" and kw["resume_of"]["id"] == 9 and kw["note"] == "continue" and kw["auto_gate"] is True
    assert done[0]["result"] == "run 99 resumes run 9" and "still active" in done[1]["result"]
    assert seen == [("DY", "status", {"source": "operator", "status": "open", "run_id": None,
                                      "note": "back to work (via the assistant)"})]
    assert done[2]["result"].startswith("DY is open") and "no syncer" in done[3]["result"]


def test_a_proposal_too_long_to_keep_is_dropped_and_said():
    c, ex, _ = make()
    long = {"kind": "run_prompt", "args": {"run": 7, "text": "x" * 690}, "reason": "y" * 290}
    mid, acts = propose(c, [long, long])
    m = c.get("/api/chat", headers=BROWSER).json()["messages"][1]
    assert len(acts) == 1 and "a proposal was dropped, too long to keep" in m["text"]


def test_the_assistant_reads_the_sessions_and_a_runs_pending_approvals():
    c, ex, _ = make()
    ex.runs[7].summary = lambda: {"id": 7, "mkey": "GB", "state": "running", "started_at": AT.isoformat(),
                                  "pending": ex.runs[7].pending, "finished_marker": None}
    d = c.get("/api/assistant/read/sessions", headers=ASSISTANT).json()["sessions"]
    assert [s["mkey"] for s in d] == ["GB", "WAL-AB-002"] and d[0]["started_at"] == "12-05 10:00:00 KST"
    assert d[0]["pending"][0]["id"] == 3 and d[0]["label"] == "renoir" and d[1]["queue"] == 1
    assert [l["kind"] for l in d[0]["last_lines"]] == ["text", "approval"]               # not the run's own prompt, not tools
    r = c.get("/api/assistant/read/run/7", headers=ASSISTANT).json()
    assert r["pending"][0]["id"] == 3 and r["started_at"] == "12-05 10:00:00 KST"
    assert c.get("/api/assistant/read/sessions", headers=BROWSER).status_code == 401


# -- "interrupt and say": the executor, the hub, a worker ---------------------------------

def texts(run, kind="operator"):
    return [e.get("text") for e in run.events if e["kind"] == kind and not e.get("first")]


def test_interrupt_and_say_cuts_the_turn_and_the_prompt_starts_the_next_one(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        ex = world()
        run = await start(ex, auto_gate=False)
        await until(lambda: Session.made)
        s = Session.made[0]
        await until(lambda: run.state == "running" and any(e["kind"] == "system" for e in run.events))
        await ex.interrupt(run, "do the small case first")
        await until(lambda: len(s.queries) == 2)
        assert len(s.interrupts) == 1 and s.queries[1][1] == "do the small case first"
        await until(lambda: run.state == "idle")                    # the new turn's end: not left `interrupted`
        assert texts(run) == ["(interrupt)", "do the small case first"]
        kinds = [(e["kind"], e.get("reason")) for e in run.events if e["kind"] in ("operator", "turn-end") and not e.get("first")]
        assert kinds == [("operator", None), ("turn-end", "aborted_tools"), ("operator", None), ("turn-end", None)]
        assert texts(run, "text")[-1] == "continuing" and run.outcome == "turn ended; waiting for the operator"
        await end(ex)
    asyncio.run(go())


def test_with_no_turn_running_it_is_a_plain_prompt_and_a_bare_interrupt_is_as_before(world):
    async def work(s):
        await s.out.put(say("ready"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world()
        run = await start(ex, auto_gate=False)
        await until(lambda: Session.made)
        s = Session.made[0]
        await until(lambda: run.state == "idle" and not run.turn_open)
        await ex.interrupt(run, "next step")
        await until(lambda: len(s.queries) == 2)
        assert s.interrupts == [] and texts(run) == ["next step"]    # nothing to cut: no interrupt, no "(interrupt)" line
        await until(lambda: run.state == "idle" and texts(run, "text")[-1] == "continuing")
        await ex.interrupt(run)                                      # the run page's button, unchanged
        await until(lambda: len(s.interrupts) == 1)
        await asyncio.sleep(0.1)
        assert len(s.queries) == 2
        await end(ex)
    asyncio.run(go())


def test_the_word_travels_from_main_to_the_worker_with_the_interrupt():
    async def go():
        hub = Hub(None, queues=1)
        hub.links[0].seen = time.monotonic()                          # the worker is online
        run = MirrorRun({"id": 5, "mkey": "GB", "state": "running"}, 0)
        await hub.interrupt(run, "say this")
        await hub.interrupt(run)
        cmds = [hub.links[0].commands.get_nowait() for _ in range(2)]
        assert [(c["op"], c["run"], c.get("then")) for c in cmds] == [("interrupt", 5, "say this"), ("interrupt", 5, None)]
        assert "then" not in cmds[1]

        seen = []
        cfg = WorkerConfig(queue=0, main_url="http://main", token="w" * 32, name="w0", ckdbs_dir=Path("/nonexistent"),
                           key_file=Path("/nonexistent"))

        async def interrupt(r, then=None):
            seen.append((r.id, then))
        ex = SimpleNamespace(runs={5: SimpleNamespace(id=5)}, interrupt=interrupt)
        w = Worker(cfg, executor=ex, link=Link("http://main", cfg.token))
        for c in cmds:
            await w.handle(wire.loads(wire.dumps(c)))                # as it arrives over HTTP
        assert seen == [(5, "say this"), (5, None)]
        await w.link.close()
    asyncio.run(go())

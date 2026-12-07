"""The board's assistant (runner/chat.py, runner/assistant.py, the /api/chat and /api/assistant/ routes).
The Claude session is a scripted stand-in; main's routes, the tools and the store calls are the real ones."""

import asyncio
import dataclasses
import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from runner import chat, config as config_mod
from runner.web.app import create_app
from tests.test_web_security import FakeStore

TOKEN = "t" * 32
PORT = os.environ.get("RUNNER_TEST_STORE_PORT")


class ChatStore(FakeStore):
    """FakeStore plus an in-memory chat_msg and a milestone list."""

    def __init__(self):
        self.rows = {}

    def chat_messages(self):
        return [dict(self.rows[k]) for k in sorted(self.rows)]

    def chat_get(self, mid):
        return dict(self.rows[mid]) if mid in self.rows else None

    def chat_insert(self, m):
        self.rows[m["id"]] = {"actions": None, **m}

    def chat_update(self, mid, **f):
        if mid in self.rows:
            self.rows[mid].update(f)

    def chat_clear(self):
        n = len(self.rows)
        self.rows.clear()
        return n


class Sched:
    def __init__(self):
        self.calls = []

    def status(self):
        return {"state": "paused", "paused": True, "online": True, "last_tick": None, "current": None,
                "history": [], "queued": [{"id": 5, "mkey": "DY", "scope": "ALL", "auto_gate": True, "model": "fable"}],
                "waiting_on": None, "last_error": None, "label": "renoir",
                "pause": {"at": datetime(2026, 12, 2, 1, 5, tzinfo=timezone.utc), "item": {"mkey": "GB", "state": "stopped"}}}

    async def set_paused(self, paused, queue=0):
        self.calls.append(("pause" if paused else "resume", queue))

    async def requeue(self, qid):
        self.calls.append(("requeue", qid))
        if qid == 99:
            raise ValueError("only a failed, stopped or removed item can be queued again")

    async def remove(self, qid):
        self.calls.append(("remove", qid))

    async def move(self, qid, d):
        self.calls.append(("move", qid, d))


def make(token=TOKEN):
    store, sched = ChatStore(), Sched()
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token=token)
    c = TestClient(create_app(cfg, store, None, start_sync=False, scheduler=sched))
    return c, store, sched


BROWSER = {"x-api-key": "k" * 24, "host": "127.0.0.1:8740"}
ASSISTANT = {"x-assistant-token": TOKEN, "host": "127.0.0.1:8740"}


# -- the actions -------------------------------------------------------------

def test_check_action_types_and_refuses():
    assert chat.check_action("queue_move", {"item": "5", "dir": "up"}) == {"item": 5, "dir": "up"}
    assert chat.check_action("queue_add", {"mkey": "gb", "queue": 1, "auto_gate": 1})["auto_gate"] is True
    assert chat.check_action("ms_event", {"mkey": "GB", "kind": "stage-unlanded", "stage": "GB-S4", "note": "n"})
    for bad in [("queue_move", {"item": 1, "dir": "sideways"}), ("nope", {}), ("queue_pause", {}),
                ("run_stop", {"run": 1, "x": 2}), ("queue_pause", {"queue": "a"}),
                ("ms_event", {"mkey": "GB", "kind": "closed", "note": "n"}),
                ("ms_event", {"mkey": "GB", "kind": "stage-unlanded", "note": "n"})]:
        with pytest.raises(ValueError):
            chat.check_action(*bad)
    assert chat.describe_action("queue_pause", {"queue": 1}) == "Pause queue 1"


# -- main's routes -------------------------------------------------------------

def test_the_conversation_is_kept_and_clear_deletes_it_all():
    c, store, _ = make()
    assert c.get("/api/chat").status_code == 401                                   # a page needs the key
    d = c.get("/api/chat", headers=BROWSER).json()
    assert d["messages"] == [] and d["default"] == "sonnet" and [m["id"] for m in d["models"]][0] == "sonnet"
    r = c.post("/api/chat", json={"text": "why is GB paused?", "model": "opus"}, headers=BROWSER)
    assert r.status_code == 200
    msgs = c.get("/api/chat", headers=BROWSER).json()
    assert [(m["role"], m["state"], m["model"]) for m in msgs["messages"]] == [("user", "done", "opus"), ("assistant", "pending", "opus")]
    assert msgs["busy"] is True
    assert c.post("/api/chat", json={"text": "again"}, headers=BROWSER).status_code == 409    # one question at a time
    assert c.delete("/api/chat", headers=BROWSER).json()["deleted"] == 2
    assert c.get("/api/chat", headers=BROWSER).json()["messages"] == []


def test_a_question_is_checked_and_the_model_defaults_to_sonnet():
    c, _, _ = make()
    assert c.post("/api/chat", json={"text": "  "}, headers=BROWSER).status_code == 400
    assert c.post("/api/chat", json={"text": "x" * 2001}, headers=BROWSER).status_code == 400
    assert c.post("/api/chat", json={"text": "😀" * 2000}, headers=BROWSER).status_code == 400    # 4 bytes each: too many once stored
    assert c.post("/api/chat", json={"text": "hi", "model": "gpt"}, headers=BROWSER).status_code == 400
    assert c.post("/api/chat", json={"text": "hi"}, headers=BROWSER).status_code == 200
    assert c.get("/api/chat", headers=BROWSER).json()["messages"][1]["model"] == "sonnet"
    c2, _, _ = make(token="")
    assert c2.post("/api/chat", json={"text": "hi"}, headers=BROWSER).status_code == 503      # no assistant set up


def test_the_assistants_token_opens_its_routes_only_and_the_key_does_not_open_them():
    c, _, _ = make()
    assert c.post("/api/assistant/next", headers=BROWSER).status_code == 401
    assert c.post("/api/assistant/next", headers={**ASSISTANT, "x-assistant-token": "w" * 32}).status_code == 401
    assert c.post("/api/assistant/next", headers=ASSISTANT).json() == {}
    for path in ("/api/queue", "/api/ms", "/", "/api/chat"):                                  # nothing else
        assert c.get(path, headers=ASSISTANT, follow_redirects=False).status_code in (401, 303), path
    assert c.post("/api/scheduler", json={"paused": False}, headers=ASSISTANT).status_code == 401
    assert c.delete("/api/chat", headers=ASSISTANT).status_code == 401


def test_a_question_goes_to_the_assistant_with_its_history_and_the_answer_comes_back():
    c, store, _ = make()
    c.post("/api/chat", json={"text": "first"}, headers=BROWSER)
    job = c.post("/api/assistant/next", headers=ASSISTANT).json()
    assert job["model"] == "sonnet" and job["history"] == [{"role": "user", "text": "first"}]
    assert c.post("/api/assistant/next", headers=ASSISTANT).json() == {}                       # taken: not offered twice
    aid = job["id"]
    assert c.post(f"/api/assistant/{aid}/progress", json={"text": "partial"}, headers=ASSISTANT).json()["ok"]
    assert c.get("/api/chat", headers=BROWSER).json()["messages"][1]["text"] == "partial"
    assert c.post(f"/api/assistant/{aid}/done", json={"text": "final"}, headers=ASSISTANT).json()["ok"]
    m = c.get("/api/chat", headers=BROWSER).json()["messages"][1]
    assert m["state"] == "done" and m["text"] == "final" and m["actions"] == []
    c.post("/api/chat", json={"text": "second"}, headers=BROWSER)
    job2 = c.post("/api/assistant/next", headers=ASSISTANT).json()
    assert [h["text"] for h in job2["history"]] == ["first", "final", "second"]
    c.delete("/api/chat", headers=BROWSER)                                                      # cleared while it works
    assert c.post(f"/api/assistant/{job2['id']}/progress", json={"text": "x"}, headers=ASSISTANT).json()["ok"] is False
    assert c.post(f"/api/assistant/{job2['id']}/done", json={"text": "x"}, headers=ASSISTANT).json()["ok"] is False
    assert c.get("/api/chat", headers=BROWSER).json()["messages"] == []


def test_recover_closes_an_answer_the_assistant_left_working():
    c, _, _ = make()
    c.post("/api/chat", json={"text": "q"}, headers=BROWSER)
    c.post("/api/assistant/next", headers=ASSISTANT)
    assert c.post("/api/assistant/recover", headers=ASSISTANT).json()["closed"] == 1
    m = c.get("/api/chat", headers=BROWSER).json()["messages"][1]
    assert m["state"] == "error" and "restarted" in m["text"]
    assert c.post("/api/chat", json={"text": "again"}, headers=BROWSER).status_code == 200


def test_reads_are_in_kst_and_name_the_queues():
    c, _, _ = make()
    q = c.get("/api/assistant/read/queues", headers=ASSISTANT).json()["queues"][0]
    assert q["name"] == "renoir" and q["paused"] and q["queued"][0]["mkey"] == "DY" and q["queued"][0]["id"] == 5
    assert q["pause"]["since"] == "12-02 10:05:00 KST" and q["pause"]["caused_by"] == "GB"


# -- proposals: Confirm does it, once ------------------------------------------

def propose(c, actions):
    c.post("/api/chat", json={"text": "do it"}, headers=BROWSER)
    job = c.post("/api/assistant/next", headers=ASSISTANT).json()
    c.post(f"/api/assistant/{job['id']}/done", json={"text": "I propose:", "actions": actions}, headers=ASSISTANT)
    return job["id"], c.get("/api/chat", headers=BROWSER).json()["messages"][1]["actions"]


def test_a_proposal_waits_for_confirm_and_runs_once():
    c, store, sched = make()
    mid, acts = propose(c, [{"kind": "queue_resume", "args": {"queue": 0}, "reason": "paused by you"},
                            {"kind": "queue_requeue", "args": {"item": 99}, "reason": "r"},
                            {"kind": "queue_pause", "args": {}, "reason": "bad"},          # dropped: no queue
                            {"kind": "rm_rf", "args": {}}])                                 # dropped: unknown
    assert [a["kind"] for a in acts] == ["queue_resume", "queue_requeue"] and all(a["state"] == "proposed" for a in acts)
    assert acts[0]["label"] == "Resume queue 0" and sched.calls == []                       # nothing happened yet
    assert "dropped" in c.get("/api/chat", headers=BROWSER).json()["messages"][1]["text"]
    r = c.post(f"/api/chat/{mid}/actions/0", json={"do": "confirm"}, headers=BROWSER).json()["action"]
    assert r["state"] == "done" and "resumed" in r["result"] and sched.calls == [("resume", 0)]
    assert c.post(f"/api/chat/{mid}/actions/0", json={"do": "confirm"}, headers=BROWSER).status_code == 409   # once
    r = c.post(f"/api/chat/{mid}/actions/1", json={"do": "confirm"}, headers=BROWSER).json()["action"]
    assert r["state"] == "failed" and "only a failed" in r["result"]                          # the reason is shown
    assert c.post(f"/api/chat/{mid}/actions/7", json={"do": "confirm"}, headers=BROWSER).status_code == 404
    assert c.post(f"/api/chat/{mid}/actions/0", json={"do": "maybe"}, headers=BROWSER).status_code == 400


def test_dismiss_does_nothing_and_the_assistant_cannot_confirm():
    c, store, sched = make()
    mid, acts = propose(c, [{"kind": "queue_pause", "args": {"queue": 0}, "reason": "r"}])
    assert c.post(f"/api/chat/{mid}/actions/0", json={"do": "confirm"}, headers=ASSISTANT).status_code == 401
    r = c.post(f"/api/chat/{mid}/actions/0", json={"do": "dismiss"}, headers=BROWSER).json()["action"]
    assert r["state"] == "dismissed" and sched.calls == []


def test_a_milestone_correction_is_recorded_as_the_operators_through_the_assistant():
    c, store, sched = make()
    seen = []
    import runner.web.app as app_mod

    class Ms:
        def __init__(self, *a, **k): pass
        def apply(self, key, kind, **kw): seen.append((key, kind, kw)); return {}
        def view(self, key): return {"status": None, "history": [], "landed": [], "stage": None}
        def states(self): return {}
    orig = app_mod.MsState
    app_mod.MsState = Ms
    try:
        c, store, sched = make()
        mid, acts = propose(c, [{"kind": "ms_event", "args": {"mkey": "gb", "kind": "stage-unlanded", "stage": "GB-S4",
                                                              "note": "recorded as landed by a misread handoff"}, "reason": "r"}])
        r = c.post(f"/api/chat/{mid}/actions/0", json={"do": "confirm"}, headers=BROWSER).json()["action"]
    finally:
        app_mod.MsState = orig
    assert r["state"] == "done" and seen[0][:2] == ("GB", "stage-unlanded")
    assert seen[0][2]["source"] == "operator" and seen[0][2]["stage"] == "GB-S4" and "via the assistant" in seen[0][2]["note"]


# -- the assistant process -------------------------------------------------------

def test_the_prompt_carries_the_conversation_and_ends_with_the_new_message():
    from runner.assistant import render_prompt
    p = render_prompt([{"role": "user", "text": "a"}, {"role": "assistant", "text": "b"}, {"role": "user", "text": "c"}])
    assert p.index("[operator] a") < p.index("[assistant] b") < p.index("The operator's new message:\nc")
    assert render_prompt([{"role": "user", "text": "only"}]) == "The operator's new message:\nonly"


class FakeApi:
    def __init__(self, reads=None):
        self.posts, self.reads = [], reads or {}

    async def post(self, path, body=None):
        self.posts.append((path, body))
        return {}

    async def get(self, path):
        return self.reads[path]


def run(coro):
    return asyncio.run(coro)


def test_the_conversation_survives_a_reload_and_only_clear_deletes_it():
    """A new connection (a reload, another browser, main restarted over the same store) sees every message."""
    c, store, _ = make()
    for q in ("one", "two"):
        c.post("/api/chat", json={"text": q}, headers=BROWSER)
        job = c.post("/api/assistant/next", headers=ASSISTANT).json()
        c.post(f"/api/assistant/{job['id']}/done", json={"text": f"answer to {q}"}, headers=ASSISTANT)
    c.post("/api/chat", json={"text": "three"}, headers=BROWSER)          # still unanswered
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token=TOKEN)
    again = TestClient(create_app(cfg, store, None, start_sync=False, scheduler=Sched()))      # a fresh app, the same store
    texts = [m["text"] for m in again.get("/api/chat", headers=BROWSER).json()["messages"]]
    assert texts == ["one", "answer to one", "two", "answer to two", "three", ""]               # all of it, in order, no limit
    assert again.post("/api/assistant/recover", headers=ASSISTANT).json()["closed"] == 0         # a restart deletes nothing
    assert len(store.chat_messages()) == 6
    assert again.delete("/api/chat", headers=BROWSER).json()["deleted"] == 6                    # only Clear
    assert c.get("/api/chat", headers=BROWSER).json()["messages"] == []


def test_no_other_code_deletes_chat_rows():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "runner"
    users = [f.name for f in root.rglob("*.py") if "chat_clear" in f.read_text()]
    assert sorted(users) == ["app.py", "store.py"]                                              # the route and the method


def test_the_tools_read_main_and_a_proposal_is_recorded_not_done():
    from runner.assistant import make_tools
    api, proposals = FakeApi({"/api/assistant/read/queues": {"queues": []}, "/api/assistant/read/milestone/GB": {"milestone": "GB"}}), []
    tools = {t.name: t for t in make_tools(api, proposals)}
    assert set(tools) == {"queues", "sessions", "progress", "board", "milestone", "run", "out_of_queue", "project",
                          "skill", "propose_action"}
    out = run(tools["queues"].handler({}))
    assert json.loads(out["content"][0]["text"]) == {"queues": []}
    assert json.loads(run(tools["milestone"].handler({"key": "gb"}))["content"][0]["text"]) == {"milestone": "GB"}
    assert run(tools["milestone"].handler({"key": "../etc"}))["is_error"]                         # the key is letters only
    assert run(tools["run"].handler({"run": "x"}))["is_error"]
    ok = run(tools["propose_action"].handler({"kind": "queue_pause", "args": {"queue": 1}, "reason": "r"}))
    assert "not done" in ok["content"][0]["text"] and proposals == [{"kind": "queue_pause", "args": {"queue": 1}, "reason": "r"}]
    bad = run(tools["propose_action"].handler({"kind": "queue_pause", "args": {}}))
    assert bad["is_error"] and len(proposals) == 1


def test_a_failed_read_is_reported_to_the_model_not_raised():
    import httpx
    from runner.assistant import make_tools

    class Down(FakeApi):
        async def get(self, path):
            raise httpx.ConnectError("main is down")
    tools = {t.name: t for t in make_tools(Down(), [])}
    out = run(tools["queues"].handler({}))
    assert out["is_error"] and "ConnectError" in out["content"][0]["text"]


def result_message(text="", error=False):
    import claude_agent_sdk as sdk
    return sdk.ResultMessage(subtype="error_during_execution" if error else "success", duration_ms=1, duration_api_ms=1,
                             is_error=error, num_turns=2, session_id="s", total_cost_usd=0.01, result=text,
                             terminal_reason=None)


def test_answer_asks_claude_with_no_builtin_tool_and_posts_progress_and_the_proposals(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk
    import runner.assistant as asst

    seen = {}

    class Client:
        def __init__(self, options):
            seen["options"] = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, prompt):
            seen["prompt"] = prompt

        async def receive_response(self):
            seen["proposals"].append({"kind": "queue_resume", "args": {"queue": 0}, "reason": "r"})
            yield sdk.AssistantMessage(content=[sdk.TextBlock(text="Looking.")], model="m")
            yield sdk.AssistantMessage(content=[sdk.TextBlock(text="Queue 0 is paused by you.")], model="m")
            yield result_message("Queue 0 is paused by you.")

    def fake_build(api, proposals):
        seen["proposals"] = proposals
        return {"type": "sdk"}, ["mcp__runner__queues"]

    monkeypatch.setattr(sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(asst, "build_tools", fake_build)
    api = FakeApi()
    a = asst.Assistant(api, tmp_path, cli_path="/bin/claude")
    run(a.answer({"id": "77", "model": "haiku", "history": [{"role": "user", "text": "is queue 0 paused?"}]}))
    o = seen["options"]
    assert o.model == "haiku" and o.tools == [] and o.setting_sources == [] and o.allowed_tools == ["mcp__runner__queues"]
    assert o.env == {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""} and o.system_prompt == chat.SYSTEM_PROMPT
    allow = run(o.can_use_tool("mcp__runner__queues", {}, None))
    deny = run(o.can_use_tool("Bash", {"command": "ls"}, None))
    assert type(allow).__name__ == "PermissionResultAllow" and type(deny).__name__ == "PermissionResultDeny"
    assert seen["prompt"] == "The operator's new message:\nis queue 0 paused?"
    done = [b for p, b in api.posts if p == "/api/assistant/77/done"][0]
    assert done["text"] == "Queue 0 is paused by you." and done["error"] is None
    assert done["actions"] == [{"kind": "queue_resume", "args": {"queue": 0}, "reason": "r"}]
    assert any(p == "/api/assistant/77/progress" for p, _ in api.posts)


def test_a_failing_session_posts_the_error(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk
    import runner.assistant as asst

    class Boom:
        def __init__(self, options): pass
        async def __aenter__(self): raise RuntimeError("cli missing")
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(sdk, "ClaudeSDKClient", Boom)
    api = FakeApi()
    run(asst.Assistant(api, tmp_path).answer({"id": "5", "model": "sonnet", "history": [{"role": "user", "text": "q"}]}))
    done = [b for p, b in api.posts if p == "/api/assistant/5/done"][0]
    assert "RuntimeError: cli missing" in done["error"] and done["text"] == ""


@pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")
def test_chat_rows_in_the_real_store():
    from runner.store import Store
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    st.chat_clear()
    now = datetime.now(timezone.utc)
    import time
    base = int(time.time() * 1000)                # a key is at most 2**48-1 and a deleted one is not reusable before a PURGE: fresh ms ids
    st.chat_insert({"id": base, "role": "user", "text": "it's 100% 한글 '", "model": "sonnet", "state": "done", "created_at": now})
    st.chat_insert({"id": base + 1, "role": "assistant", "text": "", "model": "sonnet", "state": "pending", "created_at": now})
    st.chat_update(base + 1, text="가" * 2100 + "x'" * 1500, state="working", actions="a" * 1390)       # two cells; the row fits a page
    rows = st.chat_messages()
    assert [r["id"] for r in rows] == [base, base + 1] and rows[0]["text"] == "it's 100% 한글 '" and rows[1]["text"].startswith("가")
    assert len(rows[1]["text"]) > 2000 and len(rows[1]["actions"]) == 1390
    st.chat_update(base + 1, text="short", state="done", actions=None)
    assert st.chat_get(base + 1)["text"] == "short" and st.chat_get(base + 99) is None
    assert st.chat_clear() == 2 and st.chat_messages() == []
    st.chat_insert({"id": base + 2, "role": "user", "text": "after clear", "model": None, "state": "done", "created_at": now})
    assert [r["text"] for r in st.chat_messages()] == ["after clear"]
    st.chat_clear()


def test_every_pause_change_is_recorded_with_who_did_it(tmp_path):
    store, sched = ChatStore(), Sched()
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token=TOKEN,
                              data_dir=tmp_path)
    c = TestClient(create_app(cfg, store, None, start_sync=False, scheduler=sched))
    assert c.get("/api/scheduler/log", headers=BROWSER).json()["entries"] == []
    assert c.post("/api/scheduler", json={"paused": True, "queue": 0}, headers=BROWSER).status_code == 200
    assert c.post("/api/scheduler", json={"paused": False, "queue": 0}, headers=BROWSER).status_code == 200
    mid, acts = propose(c, [{"kind": "queue_pause", "args": {"queue": 0}, "reason": "r"}])
    c.post(f"/api/chat/{mid}/actions/0", json={"do": "confirm"}, headers=BROWSER)
    e = c.get("/api/scheduler/log", headers=BROWSER).json()["entries"]
    assert [(x["queue"], x["paused"], x["by"]) for x in e] == [
        (0, True, "assistant (operator's Confirm)"), (0, False, "operator (web)"), (0, True, "operator (web)")]
    assert e[1]["client"] and e[1]["at"].endswith("+00:00")
    assert c.get("/api/scheduler/log?queue=1", headers=BROWSER).json()["entries"] == []
    assert len(c.get("/api/scheduler/log?queue=0&limit=2", headers=BROWSER).json()["entries"]) == 2
    assert len((tmp_path / "queue-pauses.jsonl").read_text().splitlines()) == 3        # kept on disk across restarts
    again = TestClient(create_app(cfg, store, None, start_sync=False, scheduler=Sched()))
    assert len(again.get("/api/scheduler/log", headers=BROWSER).json()["entries"]) == 3
    assert c.get("/api/scheduler/log", headers=ASSISTANT).status_code == 401


def test_tests_do_not_write_into_the_live_runtime():
    from pathlib import Path
    assert Path(config_mod.load().data_dir).resolve() != (Path.home() / "bench-runs/orchestration/runtime").resolve()

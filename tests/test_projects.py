"""Projects: the header's choice, the Repos page (repositories by URL, a directory on this host, skills found
in a repository and added on the page), a project's own tables, and the autopilot (a goal the project's
orchestration session works toward on its own, within what stays the operator's).

The first tests need no store. The rest run against a throwaway kdbs server (RUNNER_TEST_STORE_PORT)."""

import asyncio
import dataclasses
import os
import random
import string
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from runner import chat, config as config_mod, projects
from runner.parser import Milestone, Snapshot
from runner.scheduler import QueueSet, Scheduler
from runner.store import Store, _TABLE_REF
from runner.web.app import create_app

PORT = os.environ.get("RUNNER_TEST_STORE_PORT")
TOKEN = "a" * 32
BROWSER = {"Origin": "http://testserver", "X-API-Key": "k" * 24}
ASSISTANT = {"X-Assistant-Token": TOKEN}
needs_store = pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")


# ---- no store ----------------------------------------------------------------

def test_a_repository_is_named_by_a_url_git_may_fetch_and_nothing_else():
    for ok in ("https://github.com/o/r.git", "git@github.com:o/r.git", "ssh://git@host:2222/o/r"):
        assert projects.check_url(ok) == ok
    for bad in ("file:///etc", "ext::sh -c id", "--upload-pack=x", "/home/x/r", "https://h/../x", "http://h/r"):
        with pytest.raises(ValueError):
            projects.check_url(bad)
    assert projects.repo_name("git@github.com:o/my-repo.git") == "my-repo"
    assert projects.web_url("git@github.com:o/r.git") == "https://github.com/o/r"
    with pytest.raises(ValueError):
        projects.check_local_dir("relative/path")


def test_a_skill_file_gives_its_name_and_description(tmp_path):
    (tmp_path / ".claude" / "skills" / "plan-next").mkdir(parents=True)
    (tmp_path / ".claude" / "skills" / "plan-next" / "SKILL.md").write_text(
        "---\nname: plan-next\ndescription: Pick the next milestones\n  by their open items.\n---\n\n# Plan\nbody\n")
    (tmp_path / ".claude" / "commands").mkdir(parents=True)
    (tmp_path / ".claude" / "commands" / "ship.md").write_text("Ship the branch.\n")
    (tmp_path / ".claude" / "skills" / "no-file").mkdir()
    out = projects.scan_dir(str(tmp_path))
    assert sorted((k["name"], k["kind"], k["descr"]) for k in out) == [
        ("plan-next", "skill", "Pick the next milestones by their open items."), ("ship", "command", "Ship the branch.")]
    # a link out of the tree is not read
    (tmp_path / ".claude" / "commands" / "leak.md").symlink_to("/etc/hostname")
    assert sorted(k["name"] for k in projects.scan_dir(str(tmp_path))) == ["plan-next", "ship"]


def test_a_project_view_rewrites_its_own_tables_only():
    sql = ("UPDATE ms_attention SET at = ? WHERE id = ?; SELECT * FROM item; INSERT INTO milestone (id) VALUES (?); "
           "CREATE TABLE stage (id int64); SELECT * FROM run; UPDATE queue_item SET project = ?; "
           "SELECT * FROM chat_msg")
    out = _TABLE_REF.sub(lambda m: f"{m.group(1)} p3_{m.group(2)}", sql)
    for t in ("ms_attention", "item", "milestone", "stage"):
        assert f"p3_{t}" in out
    for t in ("run", "queue_item", "chat_msg"):
        assert f"p3_{t}" not in out


def test_the_autopilot_may_not_do_what_stays_the_operators():
    for kind in ("run_approval", "ms_status", "attention_clear", "queue_resume", "run_auto_gate", "run_stop"):
        assert kind not in chat.AUTOPILOT_ACTIONS
    assert "queue_add" in chat.AUTOPILOT_ACTIONS and "session_prompt" in chat.AUTOPILOT_ACTIONS
    block = chat.project_block({"project": "p", "name": "P", "repos": [], "goal": "close WAL",
                                "skills": [{"id": 7, "name": "plan", "repo": "r", "description": "pick"}]})
    assert "[7] plan (r): pick" in block and "close WAL" in block
    block = chat.project_block({"project": "p", "name": "P", "repos": [], "goal": "close WAL",
                                "goals_next": ["measure IO"], "skills": []})
    assert "worked on now" in block and "- measure IO" in block and "not to be worked on before" in block


# ---- a live store ----------------------------------------------------------------

class Ex:
    apikey = None
    closing = None

    def __init__(self):
        self.runs = {}

    def active_runs(self):
        return []

    def active_for(self, mkey, project=None):
        return None

    def check_billing(self, billing, queue=None):
        return billing or "subscription"


def ms(key):
    return Milestone(key=key, mid=key, ordinal=1, line=1, status="written", last="", written="", opened="",
                     closed="", landed="", tag="", title=key + " title", order=f"v3/workorder-{key.lower()}.md")


def a_clone(base: Path) -> Path:
    """A git clone with one skill, on disk (the tests' data directory, not /tmp)."""
    d = base / "".join(random.choices(string.ascii_lowercase, k=8))
    (d / ".claude" / "skills" / "close-check").mkdir(parents=True)
    (d / ".claude" / "skills" / "close-check" / "SKILL.md").write_text(
        "---\nname: close-check\ndescription: What a close needs before it is queued\n---\n\nRead the order.\n")
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    return d


def make():
    root = Store("127.0.0.1", int(PORT))
    root.ensure_schema()
    ex = Ex()
    qs = QueueSet([Scheduler(root, ex, 0, label="renoir"), Scheduler(root, ex, 1, label="gogh")])
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token=TOKEN,
                              queues=2, queue_labels=("renoir", "gogh"), store_port=int(PORT))
    app = create_app(cfg, root, None, start_sync=False, executor=ex, scheduler=qs)
    return TestClient(app), app.state.sites, root, qs


@needs_store
def test_the_first_project_is_the_configured_repository_and_keeps_its_rows():
    c, sites, root, _ = make()
    first = sites.sites[sites.first_key]
    assert first.slot == 0 and first.first
    main = sites.main_repo(sites.first_key)
    assert main["url"] == config_mod.load().repo_url and main["role"] == "main"
    # its view reads the store's own tables, and the rows that carry no project are its own
    assert first.store.prefix == "" and first.store.owns({"project": None}) and not first.store.owns({"project": "x"})
    assert root.query("SELECT key FROM project WHERE slot = 0")[0]["key"] == sites.first_key


@needs_store
def test_a_new_project_has_its_own_tables_skills_alerts_and_queue_items():
    c, sites, root, qs = make()
    first = sites.first_key
    key = "t" + "".join(random.choices(string.ascii_lowercase, k=7))
    clone = a_clone(Path(os.environ["RUNNER_DATA_DIR"]))
    try:
        r = c.post("/api/projects", json={"key": key, "name": "Side", "url": f"https://example.invalid/{key}.git",
                                          "branch": "main", "local_dir": str(clone)}, headers=BROWSER)
        assert r.status_code == 200, r.text
        assert c.get("/api/projects", headers=BROWSER).json()["current"] == key
        site = sites.sites[key]
        assert site.store.prefix == f"p{site.slot}_" and f"p{site.slot}_milestone" in root.tables()

        # the repository's skill was found when the project was made
        repos = c.get("/api/repos", headers=BROWSER).json()["repos"]
        assert [(x["role"], x["local_dir"]) for x in repos] == [("main", str(clone))]
        assert [k["name"] for k in repos[0]["skills"]] == ["close-check"]
        page = c.get("/repos", headers=BROWSER)
        assert page.status_code == 200 and "close-check" in page.text and 'id="project-pick"' in page.text

        # a skill added on the page; switched off it is not told to the orchestration session
        rid = repos[0]["id"]
        r = c.post(f"/api/repos/{rid}/skills", json={"name": "queue-order", "description": "Which milestone first",
                                                     "body": "Oldest written first."}, headers=BROWSER)
        assert r.status_code == 200, r.text
        sid = r.json()["skill"]["id"]
        assert "Oldest written first." in c.get(f"/api/skills/{sid}", headers=BROWSER).json()["body"]
        assert {k["name"] for k in sites.catalog(key)} == {"close-check", "queue-order"}
        assert c.post(f"/api/skills/{sid}", json={"enabled": False}, headers=BROWSER).status_code == 200
        assert {k["name"] for k in sites.catalog(key)} == {"close-check"}
        repo_skill = next(k for k in sites.skills(key) if k["source"] == "repo")
        assert c.post(f"/api/skills/{repo_skill['id']}/remove", headers=BROWSER).status_code == 400   # the repo's own
        # a removed file is taken out at the next read
        (clone / ".claude" / "skills" / "close-check" / "SKILL.md").unlink()
        assert c.post(f"/api/repos/{rid}/scan", headers=BROWSER).json()["scan"]["removed"] == ["close-check"]

        # the project's own milestones and alert; the first project does not see them, the bar shows both
        site.store.write_snapshot(Snapshot("e" * 40, [ms("SA"), ms("SB")], [], []))
        site.ms.seed_latest()
        site.store.ms_attention_put({"mkey": "SA", "at": datetime.now(timezone.utc), "state": "failed",
                                     "reason": "stopped: needs the operator", "queue": 0})
        board = c.get("/", headers=BROWSER).text
        assert 'href="/m/SA"' in board and 'id="autopilot"' in board
        att = c.get("/api/attention", headers=BROWSER).json()["attention"]
        assert ("SA", key) in {(a["mkey"], a["project"]) for a in att}

        # a queued job carries its project; the first project's pages leave it out and say the queue is busy
        r = c.post("/m/SB/queue", data={"sid": "ALL", "queue": "1", "model": "", "note": ""},
                   headers=BROWSER, follow_redirects=False)
        assert r.status_code in (200, 303), r.text
        item = next(i for i in root.queue_items(("queued",)) if i["mkey"] == "SB" and i.get("project") == key)
        assert item["queue"] == 1
        assert c.post("/api/projects/current", json={"key": first}, headers=BROWSER).status_code == 200
        q1 = next(s for s in c.get("/api/assistant/read/queues", headers=ASSISTANT).json()["queues"] if s["queue"] == 1)
        assert not any(i["mkey"] == "SB" for i in q1["queued"])
        assert {"project": key, "mkey": "SB", "state": "queued"} in q1["other_projects"]
        att = c.get("/api/attention", headers=BROWSER).json()["attention"]
        assert any(a["mkey"] == "SA" and a["project"] == key and a["project_name"] == "Side" for a in att)
        assert c.get("/m/SA", headers=BROWSER).status_code == 404       # not a milestone of the first project
        # the assistant names its project on each read
        names = lambda h: {m["milestone"] for m in c.get("/api/assistant/read/board", headers=h).json()["milestones"]}
        assert {"SA", "SB"} <= names({**ASSISTANT, "X-Runner-Project": key})
        assert not {"SA", "SB"} & names(ASSISTANT)
        qs.schedulers[1].store.queue_update(item["id"], state="removed")
    finally:
        root.setting_put("project", first, datetime.now(timezone.utc))
        if key in sites.sites:          # the next run's project must not find this one's alert open
            sites.sites[key].store.ms_attention_clear("SA", "test", datetime.now(timezone.utc))


@needs_store
def test_the_autopilot_ticks_acts_within_its_bounds_and_stops_when_the_goal_is_done():
    c, sites, root, qs = make()
    first = sites.first_key
    key = "a" + "".join(random.choices(string.ascii_lowercase, k=7))
    try:
        assert c.post("/api/projects", json={"key": key, "url": f"https://example.invalid/{key}.git"},
                      headers=BROWSER).status_code == 200
        site = sites.sites[key]
        site.store.write_snapshot(Snapshot("d" * 40, [ms("AA"), ms("AB")], [], []))
        site.ms.seed_latest()
        site.store.ms_attention_put({"mkey": "AA", "at": datetime.now(timezone.utc), "state": "failed",
                                     "reason": "stopped", "queue": 0})
        # no goal, no start
        assert c.post("/api/autopilot", json={"state": "on", "goal": ""}, headers=BROWSER).status_code == 400
        r = c.post("/api/autopilot", json={"state": "on", "goal": "close AB", "model": "sonnet", "every": 300,
                                           "gate": True}, headers=BROWSER)
        assert r.status_code == 200 and r.json()["autopilot"]["state"] == "on"
        for m in root.chat_messages():          # questions other tests left pending come first
            if m["state"] in ("pending", "working"):
                root.chat_update(m["id"], state="done")

        job = c.post("/api/assistant/next", headers=ASSISTANT).json()
        assert job["kind"] == "autopilot" and job["project"] == key and job["goal"] == "close AB"
        assert job["info"]["project"] == key and job["info"]["goal"] == "close AB"
        assert c.post("/api/assistant/next", headers=ASSISTANT).json() == {}     # the next tick is not due yet
        tick = job["id"]
        act = lambda kind, args: c.post(f"/api/assistant/{tick}/act", json={"kind": kind, "args": args,
                                                                             "reason": "toward the goal"},
                                        headers={**ASSISTANT, "X-Runner-Project": key}).json()
        assert act("queue_add", {"mkey": "AA", "queue": 0})["state"] == "refused"        # AA asks for the operator
        assert act("run_approval", {"run": 1, "approval": 1, "allow": True})["state"] == "refused"
        assert act("ms_status", {"mkey": "AB", "status": "abandoned"})["state"] == "refused"
        done = act("queue_add", {"mkey": "AB", "queue": 1, "auto_gate": False, "blocking": True})
        assert done["state"] == "done", done
        item = next(i for i in root.queue_items(("queued",)) if i["mkey"] == "AB" and i.get("project") == key)
        assert item["auto_gate"] is True and item["blocking"] is False      # the operator's setting, not the model's
        assert c.post(f"/api/assistant/{tick}/goal", json={"why": "AB is queued; the rest is the operator's"},
                      headers=ASSISTANT).status_code == 200
        assert c.post(f"/api/assistant/{tick}/done", json={"text": "Queued AB on gogh. AA waits for you."},
                      headers=ASSISTANT).json()["ok"]
        ap = c.get("/api/autopilot", headers=BROWSER).json()
        assert ap["state"] == "done" and "AB is queued" in ap["note"]
        msgs = c.get("/api/chat", headers=BROWSER).json()["messages"]
        mine = [m for m in msgs if m["id"] == tick][0]
        assert mine["role"] == "autopilot" and [a["state"] for a in mine["actions"]] == ["refused", "refused", "refused", "done"]
        # the first project's conversation does not carry it
        c.post("/api/projects/current", json={"key": first}, headers=BROWSER)
        assert not any(m["id"] == tick for m in c.get("/api/chat", headers=BROWSER).json()["messages"])
        root.queue_update(item["id"], state="removed")
    finally:
        root.setting_put("project", first, datetime.now(timezone.utc))
        if key in sites.sites:
            sites.sites[key].store.ms_attention_clear("AA", "test", datetime.now(timezone.utc))
            sites.autopilot_set(key, state="off")


def test_an_autopilot_tick_runs_with_act_and_goal_done_names_its_project_and_reads_its_skills(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk
    import httpx
    import runner.assistant as asst
    from tests.test_chat import result_message

    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, request.headers.get("x-runner-project")))
        if request.url.path.endswith("/act"):
            return httpx.Response(200, json={"ok": True, "state": "done", "result": "AB is queued in queue 1"})
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(base_url="http://main", transport=httpx.MockTransport(handler))
    api = asst.Api("http://main", TOKEN, client=client)
    tools = {t.name: t for t in asst.make_tools(api.of("side"), [], tick="91")}
    assert {"act", "goal_done", "skill", "board", "project"} <= set(tools) and "propose_action" not in tools
    out = asyncio.run(tools["act"].handler({"kind": "queue_add", "args": {"mkey": "AB", "queue": 1}, "reason": "r"}))
    assert "done: AB is queued" in out["content"][0]["text"]
    asyncio.run(tools["skill"].handler({"id": 7}))
    assert ("POST", "/api/assistant/91/act", "side") in calls and ("GET", "/api/assistant/read/skill/7", "side") in calls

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
            yield result_message("Queued AB.")

    monkeypatch.setattr(sdk, "ClaudeSDKClient", Client)
    a = asst.Assistant(api, tmp_path, cli_path="/bin/claude")
    asyncio.run(a.answer({"id": "91", "kind": "autopilot", "project": "side", "model": "sonnet", "goal": "close AB",
                          "history": [{"role": "autopilot", "text": "Queued AA."}],
                          "info": {"project": "side", "name": "Side", "repos": [], "goal": "close AB",
                                   "skills": [{"id": 7, "name": "close-check", "repo": "side", "description": "d"}]}}))
    o = seen["options"]
    assert o.system_prompt.startswith(chat.AUTOPILOT_PROMPT) and "[7] close-check" in o.system_prompt
    assert o.max_turns >= chat.AUTOPILOT_MAX_TURNS and "mcp__runner__act" in o.allowed_tools
    assert "The goal:\nclose AB" in seen["prompt"] and "[autopilot] Queued AA." in seen["prompt"]
    assert ("POST", "/api/assistant/91/done", "side") in calls


@needs_store
def test_goals_are_kept_in_order_and_the_autopilot_goes_through_them():
    c, sites, root, qs = make()
    first = sites.first_key
    key = "g" + "".join(random.choices(string.ascii_lowercase, k=7))
    try:
        assert c.post("/api/projects", json={"key": key, "url": f"https://example.invalid/{key}.git"},
                      headers=BROWSER).status_code == 200
        # no goal: the header's switch cannot start it, and says so
        page = c.get("/", headers=BROWSER).text
        assert 'id="ap-toggle"' in page and 'href="/goals"' in page and "no goal" in page
        assert c.post("/api/autopilot", json={"state": "on"}, headers=BROWSER).status_code == 400
        assert c.post("/api/goals", json={"text": "  "}, headers=BROWSER).status_code == 400
        ids = [c.post("/api/goals", json={"text": t}, headers=BROWSER).json()["id"] for t in ("close AA", "close AB")]
        top = c.post("/api/goals", json={"text": "sync first", "first": True}, headers=BROWSER).json()["id"]
        order = lambda: [(g["text"], g["state"], g["active"]) for g in c.get("/api/goals", headers=BROWSER).json()["goals"]]
        assert order() == [("sync first", "open", True), ("close AA", "open", False), ("close AB", "open", False)]
        assert sites.row(key)["goal"] == "sync first"           # what the autopilot and the assistant are told
        # moved, edited, dropped
        assert c.post(f"/api/goals/{top}/move", json={"to": 2}, headers=BROWSER).status_code == 200
        assert [t for t, _, _ in order()] == ["close AA", "close AB", "sync first"]
        assert c.post(f"/api/goals/{ids[0]}", json={"text": "close AA, measured"}, headers=BROWSER).status_code == 200
        assert c.post(f"/api/goals/{top}", json={"state": "dropped"}, headers=BROWSER).status_code == 200
        assert c.post(f"/api/goals/{top}/move", json={"to": 0}, headers=BROWSER).status_code == 400   # closed
        page = c.get("/goals", headers=BROWSER)
        assert page.status_code == 200 and "close AA, measured" in page.text and "Closed goals" in page.text

        # on: a tick names the goal worked on now; the later one is told as waiting
        assert c.post("/api/autopilot", json={"state": "on", "every": 300}, headers=BROWSER).status_code == 200
        for m in root.chat_messages():
            if m["state"] in ("pending", "working"):
                root.chat_update(m["id"], state="done")
        job = c.post("/api/assistant/next", headers=ASSISTANT).json()
        assert job["project"] == key and job["goal"] == "close AA, measured" and job["goal_id"] == ids[0]
        assert job["info"]["goals_next"] == ["close AB"]
        # reached: the next goal is worked on at once, the autopilot stays on
        r = c.post(f"/api/assistant/{job['id']}/goal", json={"why": "AA closed", "goal": job["goal_id"]},
                   headers=ASSISTANT).json()
        assert r == {"ok": True, "next": "close AB", "stopped": False}
        c.post(f"/api/assistant/{job['id']}/done", json={"text": "AA closed."}, headers=ASSISTANT)
        ap = c.get("/api/autopilot", headers=BROWSER).json()
        assert ap["state"] == "on" and ap["goal"] == "close AB" and ap["goals_open"] == 1 and ap["goals_done"] == 1
        job = c.post("/api/assistant/next", headers=ASSISTANT).json()
        assert job["goal"] == "close AB"
        # not reached without the operator: the goal stays open with why, the autopilot stops
        r = c.post(f"/api/assistant/{job['id']}/goal", json={"why": "AB asks for you", "reached": False},
                   headers=ASSISTANT).json()
        assert r["stopped"] is True
        c.post(f"/api/assistant/{job['id']}/done", json={"text": "AB waits."}, headers=ASSISTANT)
        ap = c.get("/api/autopilot", headers=BROWSER).json()
        assert ap["state"] == "off" and "AB asks for you" in ap["note"] and ap["goal"] == "close AB"
        ab = next(g for g in c.get("/api/goals", headers=BROWSER).json()["goals"] if g["text"] == "close AB")
        assert ab["state"] == "open" and "AB asks for you" in ab["note"]
        # the last goal reached: the autopilot is done
        assert c.post("/api/autopilot", json={"state": "on"}, headers=BROWSER).status_code == 200
        job = c.post("/api/assistant/next", headers=ASSISTANT).json()
        r = c.post(f"/api/assistant/{job['id']}/goal", json={"why": "AB closed"}, headers=ASSISTANT).json()
        assert r == {"ok": True, "next": None, "stopped": True}
        c.post(f"/api/assistant/{job['id']}/done", json={"text": "done"}, headers=ASSISTANT)
        assert c.get("/api/autopilot", headers=BROWSER).json()["state"] == "done"
        assert sites.row(key)["goal"] == ""
        # reopened goes last; removed is gone; another project's goal is not this one's
        assert c.post(f"/api/goals/{top}", json={"state": "open"}, headers=BROWSER).status_code == 200
        assert c.post(f"/api/goals/{ids[1]}/remove", headers=BROWSER).status_code == 200
        assert [(t, st) for t, st, _ in order()] == [("close AA, measured", "done"), ("sync first", "open")]
        c.post("/api/projects/current", json={"key": first}, headers=BROWSER)
        assert c.post(f"/api/goals/{top}", json={"state": "done"}, headers=BROWSER).status_code == 404
    finally:
        root.setting_put("project", first, datetime.now(timezone.utc))
        if key in sites.sites:
            sites.autopilot_set(key, state="off")


@needs_store
def test_a_goal_from_before_the_goal_list_becomes_the_first_goal():
    c, sites, root, _ = make()
    key = "m" + "".join(random.choices(string.ascii_lowercase, k=7))
    first = sites.first_key
    try:
        assert c.post("/api/projects", json={"key": key, "url": f"https://example.invalid/{key}.git"},
                      headers=BROWSER).status_code == 200
        root.project_update(key, goal="the old single goal")
        c2, sites2, _, _ = make()           # the next start reads it
        assert [(g["text"], g["state"]) for g in sites2.goals(key)] == [("the old single goal", "open")]
        c3, sites3, _, _ = make()           # once
        assert len(sites3.goals(key)) == 1
    finally:
        root.setting_put("project", first, datetime.now(timezone.utc))

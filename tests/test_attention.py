"""A milestone that asks for the operator (operator, 2026-12-05): the need is kept on the milestone and shown
as an alert on every page, the queue goes on unless the item was queued as blocking, and the tags of a
milestone's page carry their time in KST.

The scheduler's side of it (the flow, the store's rows) is in test_scheduler.py and test_workers.py, against
a live store. Here: the web's routes and pages over stand-ins, and the git read behind an item's time."""

import dataclasses
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from runner import chat, config as config_mod
from runner.executor import MAX_AUTO_CONTINUES
from runner.repo import Mirror
from runner.web.app import create_app
from tests.test_chat import ASSISTANT, BROWSER, TOKEN, ChatStore, Sched, propose

AT = datetime(2026, 12, 5, 12, 58, 31, tzinfo=timezone.utc)         # 21:58 KST
ORDER = "v3/workorder-gb.md"


def a_run(rid, mkey, state="running", queue=0, pending=None, auto_gate=False, auto_continues=0, marker=None, outcome=None):
    return SimpleNamespace(id=rid, mkey=mkey, sid="ALL", state=state, queue=queue, auto_gate=auto_gate, model="opus",
                           model_used=None, outcome=outcome, finished_marker=marker, started_at=AT,
                           auto_continues=auto_continues, pending=list(pending or []), events=[], subscribers=set())


class Ex:
    apikey = None

    def __init__(self, runs=()):
        self.runs = {r.id: r for r in runs}

    def active_runs(self):
        return [r for r in self.runs.values() if r.state not in ("stopped", "failed", "lost")]

    def active_for(self, mkey):
        return next((r for r in self.active_runs() if r.mkey == mkey), None)


class Store(ChatStore):
    """The alerts in memory, one milestone (GB) with two stages and two operator items, and one ended run."""

    def __init__(self):
        super().__init__()
        self.alerts = {"GB": {"mkey": "GB", "at": AT, "state": "failed", "run_id": 41, "item": 6, "queue": 1,
                              "reason": "run 41: stopped: the close measured a p99 regression <b>", "cleared_at": None,
                              "cleared_by": None}}

    def ms_attentions(self, open_only=True):
        return [dict(a) for a in self.alerts.values() if not open_only or a["cleared_at"] is None]

    def ms_attention_clear(self, mkey, by, at):
        a = self.alerts.get(mkey)
        if a is None or a["cleared_at"] is not None:
            return False
        a.update(cleared_at=at, cleared_by=by)
        return True

    def ms_stamps(self, mkey):
        t = lambda h, m: datetime(2026, 12, 5, h, m, tzinfo=timezone.utc)
        return {"opened": t(6, 30), "landed": None, "closed": None,
                "stages": {"GB-S0": {"started": t(6, 31), "landed": t(8, 15)}, "GB-S1": {"started": t(8, 16), "landed": None}}}

    def milestones(self, snap):
        return [dict(super().milestones(snap)[0], key="GB", mid="GB", title="the GB milestone")]

    def milestone(self, snap, key):
        if key != "GB":
            return None
        return dict(self.milestones(snap)[0], order_path=ORDER, reg_line=3, header_line=3, written="2026-12-05",
                    opened="2026-12-05", closed="-", landed="-", tag="-")

    def stages(self, snap, key):
        st = lambda n, landed: {"sid": f"GB-S{n}", "title": f"stage {n}", "line": 10 + n, "planned": True,
                                "landed": landed, "landed_commit": None, "log_line": None}
        return [st(0, True), st(1, False)]

    def items(self, snap, key):
        return [{"iid": "GB-Q0", "kind": "Q", "text": "which way", "line": 21, "state": "marked", "mark": "(a), 2026-12-05"},
                {"iid": "GB-Q1", "kind": "Q", "text": "how far", "line": 22, "state": "open", "mark": "open"}]

    def runs(self, mkey=None, limit=20):
        return []

    def run(self, rid):
        return {"id": rid, "mkey": "GB", "state": "stopped", "ended_at": AT} if rid == 41 else None

    def ms_state(self, key):
        return {"mkey": "GB", "status": "open", "stage": "GB-S1", "landed": "GB-S0", "updated_at": AT,
                "source": "runner", "seeded_from": None} if key == "GB" else None

    def ms_events(self, key=None, limit=50):
        return [{"id": 1, "mkey": "GB", "at": AT, "kind": "stage-stopped", "stage": "GB-S1", "commit": None, "ref": None,
                 "status": None, "run_id": 41, "session": None, "source": "runner", "note": "a regression"}]

    def max_event_seq(self, run_id):
        return 3

    def events(self, run_id, after_seq=-1):
        evs = [{"seq": 0, "kind": "operator", "text": "the run's prompt", "first": True},
               {"seq": 1, "kind": "text", "text": "an agent's note", "sub": True},
               {"seq": 2, "kind": "text", "text": "**Needs your decision**\n1. Lift the budget <i>or</i> adopt B.\n\n"
                                                  "MILESTONE GB stopped: the close measured a p99 regression"},
               {"seq": 3, "kind": "turn-end", "reason": "completed"}]
        return [json.dumps(e) for e in evs if e["seq"] > after_seq]


class QSched(Sched):
    def status(self):
        st = super().status()
        st["queued"] = [{"id": 5, "mkey": "DY", "scope": "ALL", "auto_gate": True, "model": "fable", "blocking": True,
                         "added_at": AT}]
        return {**st, "paused": False, "state": "waiting", "pause": None}

    async def enqueue(self, **kw):
        self.calls.append(("enqueue", kw))
        return {"id": 1, **kw}

    async def edit(self, qid, changes):
        self.calls.append(("edit", qid, changes))
        return {"id": qid, **changes}


def make(runs=(), mirror=None):
    store, sched, ex = Store(), QSched(), Ex(runs)
    cfg = dataclasses.replace(config_mod.load(), api_key="k" * 24, web_host="127.0.0.1", assistant_token=TOKEN,
                              queues=2, queue_labels=("renoir", "gogh"), worker_tokens={0: "w" * 32})
    syncer = SimpleNamespace(mirror=mirror, state=None) if mirror is not None else None
    c = TestClient(create_app(cfg, store, syncer, start_sync=False, executor=ex, scheduler=sched))
    return c, store, sched


# -- the alert ---------------------------------------------------------------------------

def test_the_alert_lists_stopped_milestones_and_sessions_that_wait():
    held = [{"id": 3, "tool": "Bash", "ask": "sudo reboot", "reason": "held for the operator"}]
    c, store, _ = make([
        a_run(7, "WAL-AB-002", state="waiting", pending=held),                          # an approval is held
        a_run(8, "DY", state="idle", queue=1, outcome="turn ended; waiting for the operator"),     # auto gate off: it waits
        a_run(9, "TXN-AA-003", state="idle", auto_gate=True, auto_continues=2),         # auto gate goes on by itself
        a_run(10, "KEY-AA-001", state="idle", auto_gate=True, auto_continues=MAX_AUTO_CONTINUES),  # ... until it gives up
        a_run(11, "ZA", state="idle", marker="closed"),                                 # finished: its queue ends it
        a_run(12, "ZB", state="running"),
        a_run(13, "GB", state="idle"),                                                  # GB is listed once, as stopped
    ])
    assert c.get("/api/attention").status_code == 401
    d = c.get("/api/attention", headers=BROWSER).json()["attention"]
    assert [(a["mkey"], a["kind"]) for a in d] == [("GB", "stopped"), ("WAL-AB-002", "waiting"), ("DY", "waiting"),
                                                    ("KEY-AA-001", "waiting")]
    gb = d[0]
    assert gb["at_kst"] == "12-05 21:58" and gb["run"] == 41 and gb["item"] == 6 and gb["queue"] == 1
    assert "p99 regression" in gb["reason"]
    assert d[1]["reason"] == "1 tool call held for your approval" and d[1]["run"] == 7 and d[1]["at"] is None
    assert d[2]["reason"] == "turn ended; waiting for the operator" and d[2]["queue"] == 1


def test_the_operator_dismisses_an_alert_and_nobody_else_can():
    c, store, _ = make()
    for h in (ASSISTANT, {"x-runner-worker": "w" * 32, "host": "127.0.0.1:8740"}, {"host": "127.0.0.1:8740"},
              {**BROWSER, "origin": "https://evil.example"}):
        assert c.post("/api/attention/GB/clear", headers=h).status_code in (401, 403)
    assert store.alerts["GB"]["cleared_at"] is None
    assert c.post("/api/attention/gb/clear", headers=BROWSER).json() == {"ok": True}
    assert store.alerts["GB"]["cleared_by"] == "dismissed by the operator"
    assert c.get("/api/attention", headers=BROWSER).json()["attention"] == []
    r = c.post("/api/attention/GB/clear", headers=BROWSER)
    assert r.status_code == 409 and "no open alert" in r.json()["error"]


def test_every_page_carries_the_alert_and_the_board_marks_the_card():
    c, store, _ = make([a_run(8, "DY", state="idle", queue=1)])
    html = c.get("/", headers=BROWSER).text
    ban = html.split('id="attn"')[1].split("</div>")[0]
    assert "2 milestones need you" in ban and 'role="alert"' in ban and " hidden" not in ban.split(">")[0]
    assert 'href="/m/GB#needs-you"' in ban and "stopped, asks for you" in ban and "12-05 21:58 KST" in ban
    assert "p99 regression &lt;b&gt;" in ban and "<b>" not in ban.split("attn-why")[1]         # the reason is text
    assert 'href="/?s=DY#chat"' in ban and "session waiting" in ban
    card = html.split('<a class="card" href="/m/GB"')[1].split("</a>")[0]
    assert "attn-badge" in card and "needs you" in card
    assert "/static/attn.js" in html
    q = c.get("/queue", headers=BROWSER).text
    assert 'id="attn"' in q and "blocking</span>" in q.split('data-id="5"')[1].split("</li>")[0]
    assert 'name="blocking" checked' in q                                # the queued item's own setting, editable
    assert "Only an item queued with <b>Blocking</b> on pauses its own queue" in q
    c, store, _ = make()
    store.alerts.clear()
    html = c.get("/queue", headers=BROWSER).text
    assert re.search(r'id="attn" role="alert" aria-live="assertive"[^>]* hidden>', html)         # nothing asks: the bar is there, hidden
    assert 'id="attn"' not in c.get("/login").text
    for name in ("attn.js", "needs.js"):
        js = c.get(f"/static/{name}").text
        assert "innerHTML" not in js and "eval(" not in js


def test_the_milestone_page_keeps_what_the_session_asked_and_shows_the_times_in_kst():
    mirror = SimpleNamespace(show=lambda sha, path: "# GB\n", _git=lambda *a, **k: None,
                             line_times=lambda sha, path: {21: datetime(2026, 12, 5, 7, 2, tzinfo=timezone.utc),
                                                           22: datetime(2026, 12, 5, 6, 40, tzinfo=timezone.utc)}
                             if path == ORDER else {})
    c, store, _ = make(mirror=mirror)
    html = c.get("/m/GB", headers=BROWSER).text
    box = html.split('<section class="panel needs-you"')[1].split("</section>")[0]
    assert 'data-key="GB" data-item="6"' in box and "2026-12-05 21:58 KST" in box and "queue 1 (" in box
    assert 'href="/runs/41"' in box and "the close measured a p99 regression &lt;b&gt;" in box
    assert "**Needs your decision**" in box and "&lt;i&gt;or&lt;/i&gt; adopt B" in box      # the report, as text
    assert "an agent's note" not in box and "the run's prompt" not in box
    assert 'id="needs-requeue"' in box and 'id="needs-clear"' in box
    assert html.index('id="needs-you"') < html.index('id="work-status"')
    assert "/static/needs.js" in html and 'class="badge attn-badge" href="#needs-you">needs you<' in html
    # the times beside the tags
    stages = html.split('id="stages"')[1].split("</section>")[0]
    s0, s1 = stages.split("<li")[1], stages.split("<li")[2]
    assert ">landed</span>" in s0 and "12-05 17:15 KST" in s0
    assert ">in progress</span>" in s1 and "since 12-05 17:16 KST" in s1 and "17:15" not in s1
    items = html.split('id="items"')[1].split("</section>")[0]
    assert items.index("marked</span>") < items.index("12-05 16:02 KST") < items.index("open</span>") < items.index("12-05 15:40 KST")
    facts = html.split("<dt>opened</dt>")[1].split("</div>")[0]
    assert "2026-12-05" in facts and "12-05 15:30 KST" in facts
    assert "opened 12-05 15:30 KST" in html.split('id="work-status"')[1].split("</p>")[0]
    hist = html.split("History (1)")[1].split("</ul>")[0]
    assert "2026-12-05 21:58" in hist and "12:58" not in hist                   # KST, not the stored UTC
    # the Into queue form: Blocking beside Auto gate, off unless ticked
    form = html.split('action="/m/GB/queue"')[1].split("</form>")[0]
    assert form.index('name="auto_gate"') < form.index('name="blocking" value="on"') and 'name="blocking" value="on" checked' not in form
    # dismissed: the panel and the badge go
    store.alerts["GB"]["cleared_at"] = AT
    html = c.get("/m/GB", headers=BROWSER).text
    assert 'id="needs-you"' not in html and "needs.js" not in html and "attn-badge" not in html


def test_a_session_that_waits_is_shown_on_its_milestone_without_a_stored_alert():
    c, store, _ = make([a_run(13, "GB", state="waiting", pending=[{"id": 1, "tool": "Bash", "ask": "x", "reason": "r"}])])
    store.alerts.clear()
    html = c.get("/m/GB", headers=BROWSER).text
    box = html.split('<section class="panel needs-you"')[1].split("</section>")[0]
    assert "session waiting" in box and "1 tool call held for your approval" in box and 'href="/?s=GB#chat"' in box
    assert 'id="needs-requeue"' not in box and 'id="needs-clear"' not in box


# -- blocking ------------------------------------------------------------------------------

def test_blocking_is_set_from_the_form_the_queue_page_and_a_proposal():
    c, store, sched = make()
    form = {"sid": "ALL", "queue": "0", "auto_gate": "on", "model": "opus"}
    assert c.post("/m/GB/queue", data=form, headers=BROWSER, follow_redirects=False).status_code == 303
    assert c.post("/m/GB/queue", data={**form, "blocking": "on"}, headers=BROWSER, follow_redirects=False).status_code == 303
    kws = [k for name, k in (x for x in sched.calls if x[0] == "enqueue")]
    assert [(k["queue"], k["blocking"], k["auto_gate"]) for k in kws] == [(0, False, True), (0, True, True)]
    r = c.post("/api/queue/5/edit", json={"blocking": True, "bogus": 1}, headers=BROWSER)
    assert r.status_code == 200 and sched.calls[-1] == ("edit", 5, {"blocking": True})
    # the assistant may propose it, and the alert's dismissal; the operator's Confirm does it
    ok = chat.check_action
    assert ok("queue_add", {"mkey": "GB", "queue": "0", "blocking": "true"}) == {"mkey": "GB", "queue": 0, "blocking": True}
    assert ok("queue_edit", {"item": 5, "blocking": "false"}) == {"item": 5, "blocking": False}
    assert ok("attention_clear", {"mkey": "gb"}) == {"mkey": "gb"}
    assert chat.describe_action("attention_clear", {"mkey": "gb"}) == "Dismiss the alert of GB"
    with pytest.raises(ValueError):
        ok("attention_clear", {})
    mid, acts = propose(c, [{"kind": "queue_add", "args": {"mkey": "GB", "queue": 0, "blocking": True}, "reason": "r"},
                            {"kind": "attention_clear", "args": {"mkey": "GB"}, "reason": "r"},
                            {"kind": "attention_clear", "args": {"mkey": "DY"}, "reason": "r"}])
    assert store.alerts["GB"]["cleared_at"] is None                      # proposed, not done
    done = [c.post(f"/api/chat/{mid}/actions/{n}", json={"do": "confirm"}, headers=BROWSER).json() for n in range(3)]
    assert sched.calls[-1][0] == "enqueue" and sched.calls[-1][1]["blocking"] is True
    assert store.alerts["GB"]["cleared_by"] == "dismissed (assistant, operator's Confirm)"
    assert done[1]["action"]["state"] == "done" and done[2]["action"]["state"] == "failed"
    assert "no open alert" in done[2]["action"]["result"]


def test_the_assistant_reads_who_needs_the_operator_and_which_items_block():
    c, store, _ = make([a_run(8, "DY", state="idle", queue=1)])
    d = c.get("/api/assistant/read/queues", headers=ASSISTANT).json()
    assert d["queues"][0]["queued"][0]["blocking"] is True and d["queues"][0]["paused"] is False
    assert [(n["milestone"], n["kind"], n["since"]) for n in d["needs_operator"]] == [
        ("GB", "stopped", "12-05 21:58 KST"), ("DY", "waiting", None)]
    assert d["needs_operator"][0]["item"] == 6 and "p99" in d["needs_operator"][0]["reason"]
    assert "needs_operator" in chat.SYSTEM_PROMPT and "blocking = true" in chat.SYSTEM_PROMPT


# -- an item's time: the last change of its row -----------------------------------------------

def test_line_times_reads_when_each_line_last_changed(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()

    def git(*a, when=None):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        if when:
            env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env).stdout.decode().strip()

    git("init", "-q")
    f = repo / "o.md"
    f.write_text("| Q0 | open |\n| Q1 | open |\n\ttabbed line\n")
    git("add", "o.md")
    git("commit", "-q", "-m", "written", when="2026-12-05T06:40:00+00:00")
    f.write_text("| Q0 | (a), marked |\n| Q1 | open |\n\ttabbed line\n")
    git("commit", "-q", "-am", "Q0 marked", when="2026-12-05T16:02:00+09:00")
    sha = git("rev-parse", "HEAD")
    got = Mirror(repo / ".git", "", "dev").line_times(sha, "o.md")
    assert got == {1: datetime(2026, 12, 5, 7, 2, tzinfo=timezone.utc), 2: datetime(2026, 12, 5, 6, 40, tzinfo=timezone.utc),
                   3: datetime(2026, 12, 5, 6, 40, tzinfo=timezone.utc)}
    assert Mirror(repo / ".git", "", "dev").line_times(sha, "missing.md") == {}

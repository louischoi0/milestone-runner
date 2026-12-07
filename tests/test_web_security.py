import dataclasses
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from runner import config as config_mod
from runner.web.app import COOKIE, create_app

KEY = "k" * 32


class FakeStore:
    def work_summaries(self, mkey):
        return []

    def work_summary_put(self, row):
        pass

    def latest(self):
        return {"id": 1, "commit": "a" * 40, "parsed_at": datetime.now(timezone.utc), "milestones": 1,
                "stages": 0, "items": 0, "gaps": 0, "problems": 0, "duration_ms": 0}

    def milestones(self, snap):
        return [{"key": "ZZ", "mid": "ZZ", "status": "open", "eff_status": "open", "title": "<script>x</script>",
                 "stages_planned": 2, "stages_landed": 1, "open_items": 0, "problems": 0,
                 "status_conflict": False, "header_status": None, "last": "2026-11-29"}]

    def issues(self, snap, type_=None, mkey=None):
        return []

    def ms_states(self):
        return {}

    def queue_items(self, states=None):
        return []

    def ms_sessions(self, open_only=True):
        return []

    def ms_memo(self, mkey):
        return None

    def ms_attentions(self, open_only=True):
        return []

    def ms_attention_put(self, a):
        pass

    def ms_attention_clear(self, mkey, by, at):
        return False

    def ms_stamps(self, mkey):
        return {"opened": None, "landed": None, "closed": None, "stages": {}}


def client(api_key=KEY):
    cfg = dataclasses.replace(config_mod.load(), api_key=api_key, web_host="127.0.0.1")
    return TestClient(create_app(cfg, FakeStore(), None, start_sync=False), base_url="https://testserver")


def test_unauthenticated_is_refused_everywhere():
    c = client()
    assert c.get("/", follow_redirects=False).status_code == 303
    for path in ("/api/status", "/api/milestones", "/events"):
        assert c.get(path).status_code == 401, path
    assert c.post("/api/sync").status_code == 401
    assert c.get("/loginx", follow_redirects=False).status_code == 303   # only /login is public
    assert c.get("/openapi.json", headers={"x-api-key": KEY}).status_code == 404
    assert c.get("/docs", headers={"x-api-key": KEY}).status_code == 404


def test_security_headers():
    r = client().get("/login")
    h = r.headers
    assert "frame-ancestors 'none'" in h["content-security-policy"]
    assert "script-src 'self'" in h["content-security-policy"]
    assert h["x-frame-options"] == "DENY"
    assert h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "same-origin"
    assert h["strict-transport-security"].startswith("max-age=")
    assert h["cache-control"] == "no-store"


def test_cookie_is_a_session_token_not_the_key():
    c = client()
    r = c.post("/login", data={"key": KEY}, follow_redirects=False)
    assert r.status_code == 303
    token = r.cookies.get(COOKIE)
    assert token and token != KEY
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "secure" in sc and "samesite=strict" in sc
    assert c.get("/").status_code == 200
    # the token is not accepted as an API key
    assert client().get("/api/status", headers={"x-api-key": token}).status_code == 401


def test_board_escapes_repository_text():
    body = client().get("/", headers={"x-api-key": KEY}).text
    assert "<script>x</script>" not in body
    assert "&lt;script&gt;x&lt;/script&gt;" in body
    assert "<script>" not in body.replace('<script src="/static/app.js" defer></script>', "")


def test_login_rate_limit():
    c = client()
    for _ in range(10):
        assert c.post("/login", data={"key": "wrong"}).status_code == 401
    assert c.post("/login", data={"key": "wrong"}).status_code == 429
    assert c.post("/login", data={"key": KEY}).status_code == 429   # locked out for the window


def test_plain_http_behind_the_proxy_is_redirected_to_https():
    r = client().post("/login", data={"key": KEY}, headers={"x-forwarded-proto": "http", "host": "workflow.kdbs.dev"},
                      follow_redirects=False)
    assert r.status_code == 308
    assert r.headers["location"] == "https://workflow.kdbs.dev/login"
    assert COOKIE not in r.cookies


def test_board_tags_queued_and_running_milestones():
    import dataclasses
    from types import SimpleNamespace
    from runner import config as config_mod
    from runner.web.app import create_app

    class Sched:
        def status(self):
            return {"state": "running", "paused": False, "online": True, "last_tick": None,
                    "current": {"mkey": "ZZ", "run_id": 2}, "history": [],
                    "queued": [{"mkey": "YY", "scope": "ALL", "auto_gate": True}, {"mkey": "XX", "scope": "XX-S1", "auto_gate": False}],
                    "waiting_on": None, "last_error": None}

    class Store2(FakeStore):
        def milestones(self, snap):
            base = FakeStore().milestones(snap)[0]
            return [dict(base, key=k, mid=k, title=k) for k in ("ZZ", "YY", "XX", "WW")]

    class Ex:
        def active_runs(self):
            return [SimpleNamespace(mkey="WW", id=1, sid="ALL", state="running", auto_gate=False,
                                    model=None, model_used="claude-fable-5-2"),
                    SimpleNamespace(mkey="ZZ", id=2, sid="ALL", state="idle", auto_gate=True,
                                    model="opus", model_used=None)]

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    app = create_app(cfg, Store2(), None, start_sync=False, executor=Ex(), scheduler=Sched())
    html = TestClient(app).get("/").text
    card = lambda k: html.split(f'data-key="{k}"')[1].split("</a>")[0]
    assert "queue · running" in card("ZZ")
    assert "queued #1" in card("YY") and "queued #2" in card("XX")
    assert "session open" in card("WW") and "queued #" not in card("WW")
    panel = html.split('id="scheduler"')[1].split("</section>")[0]
    assert "online" in panel and "In progress" in panel
    prog = panel.split("<h3>In progress")[1].split("Queue")[0]
    assert "WW" in prog and "go ahead" in prog and "ZZ" in prog and "scheduler" in prog
    assert "claude-fable-5-2" in prog and "opus" in prog          # the model of each session in progress
    q = panel.split("<h3>Queue")[1]
    assert q.index("YY") < q.index("XX") and "auto gate" in q


def test_same_origin_post_behind_the_tunnel_is_accepted():
    c = client()
    h = {"x-api-key": KEY, "host": "127.0.0.1:8740"}
    r = c.post("/api/sync", headers={**h, "origin": "https://workflow.kdbs.dev"})
    assert r.status_code != 403                       # the public name is the same origin
    r = c.post("/api/sync", headers={**h, "origin": "https://evil.example"})
    assert r.status_code == 403
    r = c.post("/api/sync", headers={**h, "origin": "http://127.0.0.1:8740"})
    assert r.status_code != 403                       # the local address too


def test_browser_form_post_with_origin_null_is_judged_by_sec_fetch_site():
    c = client()
    h = {"x-api-key": KEY, "host": "127.0.0.1:8740"}
    assert c.post("/api/sync", headers={**h, "origin": "null", "sec-fetch-site": "same-origin"}).status_code != 403
    assert c.post("/api/sync", headers={**h, "origin": "https://workflow.kdbs.dev",
                                        "sec-fetch-site": "same-origin"}).status_code != 403
    r = c.post("/api/sync", headers={**h, "origin": "https://evil.example", "sec-fetch-site": "cross-site"})
    assert r.status_code == 403 and "cross-site" in r.json()["error"]
    assert c.post("/api/sync", headers={**h, "sec-fetch-site": "same-site"}).status_code == 403
    assert c.post("/api/sync", headers={**h, "origin": "null"}).status_code == 403


def test_board_lists_jobs_that_left_the_queue():
    import dataclasses
    from datetime import datetime, timedelta, timezone
    from runner import config as config_mod
    from runner.web.app import create_app

    t0 = datetime(2026, 11, 29, tzinfo=timezone.utc)
    item = lambda id, mkey, state, m, scope="ALL": {"id": id, "mkey": mkey, "scope": scope, "state": state,
                                                    "added_at": t0, "ended_at": t0 + timedelta(minutes=m),
                                                    "run_id": id, "outcome": f"o{id}", "model": None}
    rows = [item(1, "AA", "done", 1), item(2, "BB", "failed", 2), item(3, "CC", "removed", 3),
            item(4, "BB", "done", 1),            # older than BB's failure: not shown
            item(5, "DD", "stopped", 5)]         # DD is queued again: not shown

    class Sched:
        def status(self):
            return {"state": "waiting", "paused": True, "online": True, "last_tick": None, "current": None,
                    "history": [], "queued": [{"mkey": "DD", "scope": "ALL", "auto_gate": False}],
                    "waiting_on": None, "last_error": None}

    class Store2(FakeStore):
        def queue_items(self, states=None):
            return [r for r in rows if states is None or r["state"] in states]

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    html = TestClient(create_app(cfg, Store2(), None, start_sync=False, scheduler=Sched())).get("/").text
    sec = html.split('id="queue-left"')[1].split("</section>")[0]
    assert html.index('id="scheduler"') < html.index('id="queue-left"') < html.index('class="summary"')
    done, pend, rem = sec.split("<h3>")[1:]
    assert "AA" in done and "BB" not in done
    assert "BB" in pend and "Queue again" in pend and "DD" not in sec
    assert "CC" in rem


def test_run_page_says_why_a_run_failed():
    import dataclasses
    import json as _json
    from datetime import datetime, timezone
    from runner import config as config_mod
    from runner.web.app import create_app

    t = datetime(2026, 11, 30, 2, 41, tzinfo=timezone.utc)
    row = {"id": 7, "mkey": "EK", "sid": "ALL", "branch": "wf-ek", "worktree": "/w", "prompt": "p",
           "session_id": "s-1", "resumed_from": None, "started_at": t, "ended_at": t, "state": "failed",
           "outcome": "ProcessError: Command failed with exit code 143 (exit code: 143)", "cost": None,
           "turns": None, "errors": 1, "auto_gate": True, "model": None, "model_used": None}

    class Store2(FakeStore):
        def run(self, rid):
            return dict(row) if rid == 7 else None

        def events(self, rid, after=-1):
            return [_json.dumps({"seq": 0, "ts": "t0", "kind": "tool", "name": "Bash"})]

        def approvals(self, rid):
            return []

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    html = TestClient(create_app(cfg, Store2(), None, start_sync=False)).get("/runs/7").text
    sec = html.split('id="failure"')[1].split("</section>")[0]
    assert "hidden" not in sec.split(">")[0]
    assert "SIGTERM" in sec and "143" in sec and "Bash" in sec and "Resume" in sec


def test_resume_panel_offers_presets_model_and_auto_gate():
    import dataclasses
    from datetime import datetime, timezone
    from runner import config as config_mod
    from runner.web.app import create_app

    t = datetime(2026, 11, 30, 2, 41, tzinfo=timezone.utc)
    row = {"id": 8, "mkey": "EK", "sid": "ALL", "branch": "wf-ek", "worktree": "/w", "prompt": "p",
           "session_id": "c2c18f1c-ece6", "resumed_from": None, "started_at": t, "ended_at": t, "state": "stopped",
           "outcome": "stopped by the operator", "cost": 0.4, "turns": 3, "errors": 0, "auto_gate": True,
           "model": "opus", "model_used": "claude-opus-5-5"}

    class Store2(FakeStore):
        def run(self, rid):
            return dict(row)

        def events(self, rid, after=-1):
            return []

        def approvals(self, rid):
            return []

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    html = TestClient(create_app(cfg, Store2(), None, start_sync=False)).get("/runs/8").text
    sec = html.split('id="resume-panel"')[1].split("</section>")[0]
    assert "c2c18f1c" in sec and "stopped by the operator" in sec
    assert sec.count('data-preset="') == 4
    assert "Same as before — claude-opus-5-5" in sec
    ag = sec.split('id="resume-autogate"')[1].split(">")[0]
    assert "checked" in ag and 'type="radio"' not in sec                                    # the run's auto gate is the default
    assert "claude --resume c2c18f1c-ece6" in sec
    assert "style=" not in sec and "<script" not in sec        # CSP: no inline style or script


def test_board_shows_why_the_scheduler_is_paused_and_a_resume_button():
    import dataclasses
    from datetime import datetime, timezone
    from runner import config as config_mod
    from runner.web.app import create_app

    at = datetime(2026, 11, 30, 2, 41, 59, tzinfo=timezone.utc)
    q = [{"id": 1, "mkey": "EK", "scope": "ALL", "auto_gate": True, "resume_of": 77},
         {"id": 2, "mkey": "EC", "scope": "ALL", "auto_gate": False, "resume_of": None}]

    def sched(pause):
        class S:
            def status(self):
                return {"state": "paused", "paused": True, "online": True, "last_tick": None, "current": None,
                        "history": [], "queued": q, "waiting_on": None, "last_error": None, "pause": pause}
        return S()

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    get = lambda p: TestClient(create_app(cfg, FakeStore(), None, start_sync=False, scheduler=sched(p))).get("/").text
    html = get({"at": at, "by": "failure", "item": {"mkey": "EK", "state": "failed", "run_id": 77, "requeued": True}})
    ban = html.split('id="pause-banner"')[1].split('id="sched-resume"')[0]
    assert "paused since 11-30 11:41 KST" in ban and "EK" in ban and "run 77" in ban and "queued again" in ban
    assert "2 jobs waiting" in ban and "resumes run 77" in ban
    assert 'data-next="EK (resumes run 77)"' in html and "/static/board.js" in html
    assert 'id="sched-cancel"' in html and 'id="sched-msg"' in html
    html = get({"at": at, "by": "operator", "item": None})
    assert "paused by the operator" in html


def test_static_files_revalidate_and_board_js_has_no_dialog():
    r = client().get("/static/board.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache" and "etag" in r.headers
    assert "confirm(" not in r.text            # a suppressed dialog would make the button a silent no-op
    assert client().get("/login").headers["cache-control"] == "no-store"


def test_milestone_page_shows_the_overview_above_work_status():
    from types import SimpleNamespace
    from tests.test_overview import ORDER

    class Store2(FakeStore):
        def milestone(self, snap, key):
            return dict(FakeStore().milestones(snap)[0], order_path="v/workorder-zz.md", reg_line=3, header_line=3,
                        written="", opened="", closed="", landed="", tag="")

        def stages(self, snap, key):
            return []

        def items(self, snap, key):
            return []

        def runs(self, mkey=None, limit=20):
            return []

        def ms_state(self, key):
            return None

        def ms_events(self, key, limit=50):
            return []

    shown = []
    mirror = SimpleNamespace(show=lambda sha, path: shown.append((sha, path)) or ORDER, _git=lambda *a, **k: None)
    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    c = TestClient(create_app(cfg, Store2(), SimpleNamespace(mirror=mirror, state=None), start_sync=False))
    html = c.get("/m/ZZ").text
    assert html.index('id="overview"') < html.index('id="work-status"')
    ov = html.split('id="overview"')[1].split("</section>")[0]
    assert "What ZZ is" in ov and "<b>no <code>SERIALIZABLE</code>; still</b>" in ov
    assert "Read the rest of this section (2 more)" in ov and "<script>x" not in ov
    assert "workorder-zz.md#L7" in ov and ov.count('class="outline"') == 1
    assert html.index('id="overview"') < html.index('id="memo"') < html.index('id="work-status"')
    assert '<div id="memo-view" class="memo-view" hidden></div>' in html          # no memo: nothing shown
    assert '<form id="memo-form" data-key="ZZ" hidden>' in html and 'id="memo-edit"' in html
    assert ">Save<" not in html.split('id="memo"')[1].split("</section>")[0]       # icons only
    c.get("/m/ZZ")
    assert ("a" * 40, "v/workorder-zz.md") in shown

    class Store3(Store2):
        def ms_memo(self, mkey):
            from datetime import datetime, timezone
            return {"text": "sort: <b>WAL</b>", "updated_at": datetime(2026, 12, 4, 1, 30, tzinfo=timezone.utc)}

    html = TestClient(create_app(cfg, Store3(), SimpleNamespace(mirror=mirror, state=None), start_sync=False)).get("/m/ZZ").text
    memo = html.split('id="memo"')[1].split("</section>")[0]
    assert '<div id="memo-view" class="memo-view">sort: &lt;b&gt;WAL&lt;/b&gt;</div>' in memo
    assert "sort: &lt;b&gt;WAL&lt;/b&gt;</textarea>" in memo and "2026-12-04 10:30 KST" in memo


def test_milestone_page_offers_edit_and_dequeue_for_a_queued_item_and_into_queue_otherwise():
    from types import SimpleNamespace

    qitem = {"id": 5, "mkey": "ZZ", "mid": "ZZ", "scope": "ALL", "auto_gate": True, "model": "", "billing": "subscription",
             "note": "keep <b>this</b>", "state": "queued"}
    items = []

    class Store2(FakeStore):
        def milestone(self, snap, key):
            return dict(FakeStore().milestones(snap)[0], order_path="v/workorder-zz.md", reg_line=3, header_line=3,
                        written="", opened="", closed="", landed="", tag="")

        def stages(self, snap, key):
            return []

        def items(self, snap, key):
            return []

        def runs(self, mkey=None, limit=20):
            return []

        def ms_state(self, key):
            return None

        def ms_events(self, key, limit=50):
            return []

        def queue_items(self, states=None):
            return [i for i in items if states is None or i["state"] in states]

    ex = SimpleNamespace(active_for=lambda k: None, apikey=None, active_runs=lambda: [])
    sc = SimpleNamespace(status=lambda: {"state": "running", "queued": [], "current": None, "history": [],
                                         "last_tick": None, "waiting_on": None, "last_error": None, "pause": None})
    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    c = TestClient(create_app(cfg, Store2(), SimpleNamespace(mirror=SimpleNamespace(show=lambda s, p: ""), state=None),
                              start_sync=False, executor=ex, scheduler=sc))
    items.append(qitem)
    html = c.get("/m/ZZ").text
    assert 'data-act="remove"' in html and "Save changes" in html and "/static/mqueue.js" in html
    assert "Into queue</button>" not in html
    assert "keep &lt;b&gt;this&lt;/b&gt;" in html
    items[0] = dict(qitem, state="running")                    # a running item is not editable here
    html = c.get("/m/ZZ").text
    assert 'data-act="remove"' not in html and "Into queue</button>" in html
    items.clear()
    html = c.get("/m/ZZ").text
    # the page starts work through a queue only (operator, 2026-12-03): no button starts a run beside the queues
    assert "Into queue</button>" in html and 'action="/m/ZZ/queue"' in html
    assert "Go ahead" not in html and "/m/ZZ/run" not in html
    assert "Dequeue" in c.get("/static/mqueue.js").text and "/api/queue/" in c.get("/static/mqueue.js").text


def test_board_and_queue_page_show_each_queue_with_its_own_pause():
    """Two queues: a panel each, the paused one with its own resume button,
    each run under the queue whose worker runs it."""
    from types import SimpleNamespace

    at = datetime(2026, 12, 1, 3, 0, 0, tzinfo=timezone.utc)

    class Sched:
        def status(self):
            base = {"last_tick": None, "history": [], "waiting_on": None, "last_error": None}
            return {"queues": [
                {**base, "queue": 0, "label": "main server", "worker": "pc", "state": "running", "paused": False,
                 "online": True, "current": {"id": 7, "mkey": "ZZ", "run_id": 2, "scope": "ALL", "auto_gate": False},
                 "queued": [{"id": 8, "mkey": "YY", "scope": "ALL", "auto_gate": True, "added_at": at}], "pause": None},
                {**base, "queue": 1, "label": "server 1", "worker": None, "state": "paused", "paused": True,
                 "online": False, "current": None, "last_error": "no worker has connected for this queue",
                 "queued": [{"id": 9, "mkey": "XX", "scope": "XX-S1", "auto_gate": False, "resume_of": None,
                             "added_at": at}],
                 "pause": {"at": at, "by": "operator", "item": None}}]}

    class Store2(FakeStore):
        def milestones(self, snap):
            base = FakeStore().milestones(snap)[0]
            return [dict(base, key=k, mid=k, title=k) for k in ("ZZ", "YY", "XX", "WW")]

    runs = {1: SimpleNamespace(mkey="WW", id=1, sid="ALL", state="running", auto_gate=False, model=None,
                               model_used=None, queue=1, finished_marker=None),
            2: SimpleNamespace(mkey="ZZ", id=2, sid="ALL", state="idle", auto_gate=False, model="opus",
                               model_used=None, queue=0, finished_marker=None)}
    ex = SimpleNamespace(active_runs=lambda: list(runs.values()), runs=runs, apikey=None)
    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    c = TestClient(create_app(cfg, Store2(), None, start_sync=False, executor=ex, scheduler=Sched()))
    html = c.get("/").text
    p0 = html.split('id="scheduler"')[1].split("</section>")[0]
    assert "Queue 0" in p0 and "main server" in p0 and "online" in p0 and "pause-banner" not in p0
    assert "ZZ" in p0.split("In progress")[1] and "WW" not in p0             # queue 0's session only
    # queue 1's worker is offline: no card (no pause banner, no resume button), only the warning
    assert 'id="scheduler-1"' not in html and 'id="pause-banner-1"' not in html and 'id="sched-resume-1"' not in html
    w = html.split('id="worker-offline-1"')[1].split("</p>")[0]
    assert "Queue 1" in w and "server 1" in w and "worker not connected" in w and 'role="alert"' in html
    assert "worker-offline" not in p0                                       # an online queue has no warning
    card = lambda k: html.split(f'data-key="{k}"')[1].split("</a>")[0]
    assert "queued #1" in card("YY") and "queued #1 · queue 1" in card("XX")
    js = c.get("/static/board.js").text
    assert "queue: queue" in js and "confirm(" not in js                     # the resume names its queue
    page = c.get("/queue").text
    q0 = page.split('id="queue-0"')[1].split("</section>")[0]
    q1 = page.split('id="queue-1"')[1].split("</section>")[0]
    assert 'data-sched="pause"' in q0 and "waiting for you" in q0 and "YY" in q0 and "XX" not in q0
    assert 'data-sched="resume"' in q1 and "worker is offline" in q1 and "XX" in q1
    j = c.get("/api/queue").json()
    assert [q["queue"] for q in j["queues"]] == [0, 1] and j["state"] == "running"   # queue 0 stays at the top level


def test_out_of_the_queue_shows_two_then_pages_of_five_in_place():
    import dataclasses
    from datetime import datetime, timedelta, timezone
    from runner import config as config_mod
    from runner.web.app import create_app

    t0 = datetime(2026, 11, 29, tzinfo=timezone.utc)
    names = ["A%d" % n for n in range(7)]
    rows = [{"id": n + 1, "mkey": k, "scope": "ALL", "state": "done", "added_at": t0,
             "ended_at": t0 + timedelta(minutes=n), "run_id": n + 1, "outcome": None, "model": None}
            for n, k in enumerate(names)]                       # A6 is the newest

    class Sched:
        def status(self):
            return {"state": "waiting", "paused": False, "online": True, "last_tick": None, "current": None,
                    "history": [], "queued": [], "waiting_on": None, "last_error": None}

    class Store2(FakeStore):
        def queue_items(self, states=None):
            return [r for r in rows if states is None or r["state"] in states]

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    c = TestClient(create_app(cfg, Store2(), None, start_sync=False, scheduler=Sched()))
    sec = c.get("/").text.split('id="queue-left"')[1].split("</section>")[0]
    assert 'data-id="7"' in sec and 'data-id="6"' in sec and 'data-id="5"' not in sec     # 2 first, newest first
    assert 'class="left-more"' in sec and 'Show more →' in sec and 'data-group="done"' in sec
    p1 = c.get("/queue/left/done?page=1").text
    assert [f'data-id="{i}"' in p1 for i in (7, 6, 5, 4, 3, 2, 1)] == [True] * 5 + [False] * 2
    assert 'data-page="1" data-pages="2"' in p1 and "Page 1 of 2" in p1
    p2 = c.get("/queue/left/done?page=2").text
    assert [f'data-id="{i}"' in p2 for i in (2, 1, 3)] == [True, True, False] and "Next ›</button>" in p2
    assert 'data-page="2"' in c.get("/queue/left/done?page=99").text          # clamped
    assert c.get("/queue/left/nope").status_code == 404


def test_queue_card_is_folded_to_one_line_with_show_more():
    import dataclasses
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from runner import config as config_mod
    from runner.web.app import create_app

    class Sched:
        def status(self):
            return {"state": "running", "paused": False, "online": True, "last_tick": None,
                    "current": {"mkey": "GB", "run_id": 9}, "history": [], "waiting_on": None, "last_error": None,
                    "queued": [{"mkey": m, "scope": "ALL", "auto_gate": False} for m in ("DY", "FY")]}

    run = SimpleNamespace(id=9, mkey="GB", sid="ALL", state="running", auto_gate=True, model="fable",
                          model_used=None, queue=0, started_at=datetime(2026, 12, 2, 1, 16, tzinfo=timezone.utc))

    class Ex:
        def active_runs(self):
            return [run]

    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    html = TestClient(create_app(cfg, FakeStore(), None, start_sync=False, executor=Ex(), scheduler=Sched())).get("/").text
    card = html.split('id="scheduler"')[1].split("</section>")[0]
    line = card.split('id="sched-line"')[1].split('id="sched-fold"')[0]
    assert "GB" in line and "running" in line and "since 10:16 KST" in line
    assert "DY" in line and "FY" in line and 'aria-expanded="false"' in line and "Show more" not in card
    assert 'class="mid" href="/m/GB"' in line and 'class="mid" href="/m/DY"' in line      # a letter links to its milestone
    assert 'id="sched-fold" hidden' in card and "In progress <span" in card.split('id="sched-fold"')[1]


def test_every_clickable_element_has_a_pointer_cursor():
    from pathlib import Path
    css = (Path(__file__).resolve().parent.parent / "runner" / "web" / "static" / "style.css").read_text()
    rule = css[css.rindex("Everything that takes a click"):]
    sel, body = rule.split("{", 1)[0], rule.split("{", 1)[1].split("}")[0]
    assert "cursor: pointer" in body
    for s in ("a[href]", "button:not([disabled])", "select:not([disabled])", "summary", "[role=\"button\"]",
              "[data-act]:not([disabled])", "[data-pg]:not([disabled])", ".sched-panel.foldable", "label[for]"):
        assert s in sel, s


def test_board_has_a_progress_area_above_the_queue_cards():
    import dataclasses
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from runner import config as config_mod
    from runner.web.app import create_app

    at = datetime(2026, 12, 2, 1, 25, tzinfo=timezone.utc)

    class Sched:
        def status(self):
            return {"state": "running", "paused": False, "online": True, "last_tick": None, "label": "renoir",
                    "current": {"mkey": "ZZ", "run_id": 2}, "history": [], "waiting_on": None, "last_error": None,
                    "queued": [{"mkey": "YY", "scope": "ALL", "auto_gate": False}]}

    class Store2(FakeStore):
        def milestones(self, snap):
            base = FakeStore().milestones(snap)[0]
            return [dict(base, key="ZZ", mid="ZZ", title="Zed", stages_planned=5),
                    dict(base, key="YY", mid="YY", title="Why"), dict(base, key="XX", mid="XX", title="Ex")]

        def ms_states(self):
            return {"ZZ": {"status": "open", "stage": "ZZ-S4", "landed": "ZZ-S0,ZZ-S1,ZZ-S2,ZZ-S3", "updated_at": at, "source": "session", "seeded_from": None}}

        def ms_events(self, mkey=None, limit=200):
            return [{"kind": "session-start", "stage": None, "at": at},
                    {"kind": "stage-landed", "stage": "ZZ-S3", "at": at}] if mkey == "ZZ" else []

    ex = SimpleNamespace(active_runs=lambda: [SimpleNamespace(mkey="ZZ", id=2, sid="ALL", state="running", auto_gate=False,
                         model=None, model_used=None, queue=0, finished_marker=None)], runs={}, apikey=None)
    cfg = dataclasses.replace(config_mod.load(), api_key=None, web_host="127.0.0.1")
    html = TestClient(create_app(cfg, Store2(), None, start_sync=False, executor=ex, scheduler=Sched())).get("/").text
    assert html.index('id="scheduler"') < html.index('id="chat"') < html.index('id="progress"')   # queues, the assistant, then Progress
    sec = html.split('id="progress"')[1].split("</section>")[0]
    lines = [l for l in sec.split("<li>")[1:]]
    assert len(lines) == 2 and "XX" not in sec
    assert "ZZ" in lines[0] and "YY" in lines[1]                                  # newest record first
    assert "12-02 10:25" in lines[0] and 'pl-stage">ZZ-S4<' in lines[0] and "Zed" in lines[0]    # name and stage as text
    assert "badge" not in sec and "renoir" not in sec and "times in UTC" not in sec and "latest record per" not in sec
    assert "pl-stage" not in lines[1] and "—" in lines[1] and "Why" in lines[1]    # no record, no stage


def test_every_displayed_time_is_kst():
    import re
    from datetime import datetime, timezone
    from pathlib import Path
    from runner.web.app import kst
    t = datetime(2026, 12, 2, 1, 16, 41, tzinfo=timezone.utc)
    assert kst(t, "%Y-%m-%d %H:%M:%S") == "2026-12-02 10:16:41"
    assert kst(datetime(2026, 12, 2, 20, 0), "%m-%d %H:%M") == "12-03 05:00"          # naive = UTC; the date rolls over
    assert kst("2026-12-02T01:16:41+00:00", "%H:%M") == "10:16" and kst(None) == "" and kst("x") == "x"
    web = Path(__file__).resolve().parent.parent / "runner" / "web"
    for f in list((web / "templates").glob("*.html")) + [web / "static" / "run.js"]:
        txt = f.read_text()
        assert "UTC" not in txt, f.name                                              # no time is labelled UTC any more
        assert not re.search(r"\.strftime\(", txt), f.name                          # none is formatted without the filter

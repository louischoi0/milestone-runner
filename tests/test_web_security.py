import dataclasses
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from runner import config as config_mod
from runner.web.app import COOKIE, create_app

KEY = "k" * 32


class FakeStore:
    def latest(self):
        return {"id": 1, "commit": "a" * 40, "parsed_at": datetime.now(timezone.utc), "milestones": 1,
                "stages": 0, "items": 0, "gaps": 0, "problems": 0, "duration_ms": 0}

    def milestones(self, snap):
        return [{"key": "ZZ", "mid": "ZZ", "status": "open", "eff_status": "open", "title": "<script>x</script>",
                 "stages_planned": 2, "stages_landed": 1, "open_items": 0, "problems": 0,
                 "status_conflict": False, "header_status": None, "last": "2026-11-29"}]

    def issues(self, snap, type_=None, mkey=None):
        return []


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
    assert h["referrer-policy"] == "no-referrer"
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

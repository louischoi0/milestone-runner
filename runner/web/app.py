"""⑥ API and web: server-rendered pages (W1 board, W2 milestone, W4 issues)
plus a small JSON API. No build step."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Config
from ..parser import NOT_CLOSED, STATUSES
from ..store import Store, StoreError
from ..sync import Syncer

HERE = Path(__file__).parent
COOKIE = "runner_session"
LOGIN_WINDOW_S, LOGIN_MAX_FAILS = 600, 10      # per client address
SYNC_COOLDOWN_S = 30                             # between forced syncs
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
       "object-src 'none'")
ISSUE_TYPES = ("gap", "item", "parse", "store", "review", "gate")
CLOSED_GROUPS = ("closed", "closed-narrow", "closed-paper", "abandoned")


def create_app(cfg: Config, store: Store, syncer: Optional[Syncer] = None, start_sync: bool = True) -> FastAPI:
    if cfg.api_key is None and not cfg.web_is_loopback:
        raise RuntimeError("RUNNER_API_KEY is required when the web server binds a non-loopback "
                           "address (N5)")
    app = FastAPI(title="Milestone runner", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(github=cfg.github_web, branch=cfg.branch)

    def short(sha):
        return (sha or "")[:9]

    templates.env.filters["short"] = short

    # -- N5: API key on every request -------------------------------------
    # The browser holds a session token derived from the key, never the key
    # itself: a stolen cookie is not an X-API-Key, and rotating the key in
    # web.env invalidates every cookie.

    session_token = (hmac.new(cfg.api_key.encode(), b"runner-session-v1", hashlib.sha256).hexdigest()
                     if cfg.api_key else "")
    fails: dict[str, deque] = defaultdict(deque)
    fails_lock = threading.Lock()
    last_forced = [0.0]

    def client_addr(request: Request) -> str:
        # Every request arrives from cloudflared on loopback; Cloudflare names the client.
        return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")

    def authorised(request: Request) -> bool:
        if not cfg.api_key:
            return True
        key = request.headers.get("x-api-key")
        if key is not None:
            return hmac.compare_digest(key.encode(), cfg.api_key.encode())
        return hmac.compare_digest((request.cookies.get(COOKIE) or "").encode(), session_token.encode())

    def is_https(request: Request) -> bool:
        return request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if request.headers.get("x-forwarded-proto") == "http" and request.headers.get("host"):
            # The zone does not force HTTPS; a key typed over http would travel in clear.
            return RedirectResponse(f"https://{request.headers['host']}{request.url.path}"
                                    + (f"?{request.url.query}" if request.url.query else ""),
                                    status_code=308)
        public = path == "/login" or path.startswith("/static/")
        if not public and not authorised(request):
            if path.startswith("/api/") or path == "/events" or \
                    request.headers.get("accept", "").startswith("application/json"):
                resp = JSONResponse({"error": "missing or wrong X-API-Key"}, status_code=401)
            else:
                resp = RedirectResponse("/login", status_code=303)
        else:
            resp = await call_next(request)
        h = resp.headers
        h["Content-Security-Policy"] = CSP
        h["X-Frame-Options"] = "DENY"
        h["X-Content-Type-Options"] = "nosniff"
        h["Referrer-Policy"] = "no-referrer"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        h["Cross-Origin-Opener-Policy"] = "same-origin"
        if is_https(request):
            h["Strict-Transport-Security"] = "max-age=31536000"
        if not path.startswith("/static/"):
            h["Cache-Control"] = "no-store"
        return resp

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return templates.TemplateResponse(request, "login.html", {"error": None})

    @app.post("/login")
    def login(request: Request, key: str = Form(..., max_length=256)):
        addr, now = client_addr(request), time.monotonic()
        with fails_lock:
            q = fails[addr]
            while q and now - q[0] > LOGIN_WINDOW_S:
                q.popleft()
            if len(q) >= LOGIN_MAX_FAILS:
                return templates.TemplateResponse(request, "login.html",
                                                  {"error": "too many attempts; try again later"},
                                                  status_code=429)
        if not cfg.api_key or not hmac.compare_digest(key.encode(), cfg.api_key.encode()):
            with fails_lock:
                fails[addr].append(now)
            return templates.TemplateResponse(request, "login.html", {"error": "wrong key"}, status_code=401)
        with fails_lock:
            fails.pop(addr, None)
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, session_token, httponly=True, samesite="strict",
                        secure=is_https(request) or not cfg.web_is_loopback, max_age=30 * 86400)
        return resp

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # -- shared ------------------------------------------------------------

    def snapshot() -> dict:
        try:
            latest = store.latest()
        except StoreError as e:
            raise HTTPException(503, f"store unavailable: {e}")
        if latest is None:
            raise HTTPException(503, "no snapshot yet: the first sync has not finished")
        return latest

    def page(request: Request, name: str, ctx: dict, status_code: int = 200):
        st = syncer.state if syncer else None
        ctx = {"sync": st, **ctx}
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        return page(request, "error.html", {"code": exc.status_code, "detail": exc.detail, "snap": None},
                    status_code=exc.status_code)

    # -- W1 board ----------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def board(request: Request):
        snap = snapshot()
        ms = store.milestones(snap["id"])
        groups = {s: [] for s in STATUSES}
        for m in ms:
            groups.setdefault(m["eff_status"], []).append(m)
        waiting = sum(1 for m in ms if m["eff_status"] in NOT_CLOSED and m["open_items"])
        return page(request, "board.html", {
            "snap": snap, "groups": groups, "closed_groups": CLOSED_GROUPS,
            "total": len(ms), "waiting": waiting,
            "not_closed": sum(1 for m in ms if m["eff_status"] in NOT_CLOSED),
        })

    # -- W2 milestone ------------------------------------------------------

    @app.get("/m/{key}", response_class=HTMLResponse)
    def milestone(request: Request, key: str):
        snap = snapshot()
        m = store.milestone(snap["id"], key)
        if m is None:
            raise HTTPException(404, f"no milestone {key} at {snap['commit'][:9]}")
        stages = store.stages(snap["id"], key)
        items = store.items(snap["id"], key)
        issues = store.issues(snap["id"], mkey=key)
        gaps = [i for i in store.issues(snap["id"], "gap") if i["mkey"] == m["mid"]]
        return page(request, "milestone.html", {
            "snap": snap, "m": m, "stages": stages, "items": items,
            "problems": [i for i in issues if i["type"] == "parse"], "gaps": gaps,
        })

    # -- W4 issues ---------------------------------------------------------

    @app.get("/issues", response_class=HTMLResponse)
    def issues(request: Request, type: Optional[str] = None, m: Optional[str] = None):
        snap = snapshot()
        if type and type not in ISSUE_TYPES:
            raise HTTPException(400, f"unknown issue type {type}")
        rows = store.issues(snap["id"])
        counts = {t: sum(1 for r in rows if r["type"] == t) for t in ISSUE_TYPES}
        if type:
            rows = [r for r in rows if r["type"] == type]
        if m:
            rows = [r for r in rows if r["mkey"] == m]
        return page(request, "issues.html", {
            "snap": snap, "rows": rows, "counts": counts, "type": type, "mfilter": m,
            "types": ISSUE_TYPES,
        })

    @app.get("/issues/{iid}", response_class=HTMLResponse)
    def issue(request: Request, iid: int):
        snap = snapshot()
        rows = [r for r in store.issues(snap["id"]) if r["id"] == iid]
        if not rows:
            raise HTTPException(404, "no such issue in the current snapshot")
        return page(request, "issue.html", {"snap": snap, "r": rows[0],
                                            "raw": store.text(snap["id"], f"issue:{iid}")})

    # -- JSON API ----------------------------------------------------------

    @app.get("/api/status")
    def api_status():
        st = syncer.state if syncer else None
        latest = None
        try:
            latest = store.latest()
            store_ok = True
        except StoreError:
            store_ok = False
        return {
            "store": "ok" if store_ok else "unreachable",
            "snapshot": latest and {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                                    for k, v in latest.items()},
            "sync": st and {
                "last_fetch_at": st.last_fetch_at and st.last_fetch_at.isoformat(),
                "last_commit": st.last_commit, "last_error": st.last_error,
                "fetches": st.fetches, "parses": st.parses,
            },
        }

    @app.get("/api/milestones")
    def api_milestones():
        snap = snapshot()
        return {"commit": snap["commit"], "milestones": store.milestones(snap["id"])}

    @app.get("/api/milestones/{key}")
    def api_milestone(key: str):
        snap = snapshot()
        m = store.milestone(snap["id"], key)
        if m is None:
            raise HTTPException(404, "no such milestone")
        return {"commit": snap["commit"], "milestone": m, "stages": store.stages(snap["id"], key),
                "items": store.items(snap["id"], key)}

    @app.post("/api/sync")
    def api_sync(force: bool = False):
        if syncer is None:
            raise HTTPException(409, "no syncer in this process")
        now = time.monotonic()
        if now - last_forced[0] < SYNC_COOLDOWN_S:
            raise HTTPException(429, f"one sync per {SYNC_COOLDOWN_S} s")
        last_forced[0] = now
        return syncer.run_once(force=force)

    # -- SSE: board updates ------------------------------------------------

    @app.get("/events")
    async def events(request: Request):
        async def gen():
            last = None
            yield ": open\n\n"   # headers out at once; a proxy holds an empty stream
            while not await request.is_disconnected():
                try:
                    latest = await asyncio.to_thread(store.latest)
                    cur = latest and latest["id"]
                except StoreError:
                    cur = None
                if cur != last:
                    if last is not None:
                        yield f"event: snapshot\ndata: {cur}\n\n"
                    last = cur
                else:
                    yield ": keepalive\n\n"
                await asyncio.sleep(5)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store"})

    if syncer is not None and start_sync:
        @app.on_event("startup")
        def _start_sync():
            app.state.sync_thread, app.state.sync_stop = syncer.start()

        @app.on_event("shutdown")
        def _stop_sync():
            app.state.sync_stop.set()

    return app

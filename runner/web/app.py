"""⑥ API and web: server-rendered pages (W1 board, W2 milestone, W4 issues)
plus a small JSON API. No build step."""

from __future__ import annotations

import asyncio
import hashlib
import json
import hmac
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Config
from ..parser import NOT_CLOSED, STATUSES
from ..store import Store, StoreError, escape
from ..sync import Syncer
from ..executor import ACTIVE_STATES, ALL_STAGES, MODEL_ALIASES, Executor, check_model
from ..scheduler import QueueSet, Scheduler, queue_label
from ..hub import Refused
from .. import chat, wire
from ..overview import overview as overview_of
from ..msstate import EventError, MsState
from .publish import Publisher
from .worksum import WorkSummarizer

HERE = Path(__file__).parent
log = logging.getLogger("runner.web")
COOKIE = "runner_session"
LOGIN_WINDOW_S, LOGIN_MAX_FAILS = 600, 10      # per client address
SYNC_COOLDOWN_S = 30                             # between forced syncs
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
       "object-src 'none'")
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
ISSUE_TYPES = ("gap", "item", "parse", "store", "review", "gate")
QUEUE_LEFT_FIRST = 2  # newest items per group of "Out of the queue" shown first on the board
QUEUE_LEFT_PAGE = 5   # items per page once "Show more" is pressed (loaded in place; /queue lists all)
CLOSED_GROUPS = ("closed", "closed-narrow", "closed-paper", "abandoned")


def default_model() -> str:
    """The CLI's default model, for the form's first option."""
    try:
        data = json.loads((Path.home() / ".claude" / "settings.json").read_text())
        return str(data.get("model") or "the CLI's default")
    except Exception:
        return "the CLI's default"


KST = timezone(timedelta(hours=9))


def kst(value, fmt: str = "%m-%d %H:%M"):
    """A time as KST (UTC+9), for display. Takes a datetime (naive = UTC) or an ISO string; "" for None."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(KST).strftime(fmt)


# A status that says the milestone is not to be worked on now: set on the milestone page, it stops the
# milestone's run and takes it out of the queues (api_milestone_status).
LEAVES_QUEUE = ("paused",) + tuple(x for x in STATUSES if x not in NOT_CLOSED)


def create_app(cfg: Config, store: Store, syncer: Optional[Syncer] = None, start_sync: bool = True,
               executor: Optional[Executor] = None, scheduler: Optional[Scheduler] = None,
               publisher: Optional[Publisher] = None, summarizer: Optional[WorkSummarizer] = None) -> FastAPI:
    if cfg.api_key is None and not cfg.web_is_loopback:
        raise RuntimeError("RUNNER_API_KEY is required when the web server binds a non-loopback "
                           "address (N5)")
    app = FastAPI(title="Milestone runner", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["kst"] = kst
    templates.env.globals.update(github=cfg.github_web, branch=cfg.branch, model_aliases=MODEL_ALIASES,
                                 default_model=default_model())
    ms = MsState(store)
    if executor is not None:
        executor.ms = ms
    # With worker processes the executor is the hub (hub.py): it starts no
    # session itself, and the queues' flows run in the workers.
    is_hub = hasattr(executor, "poll")
    if isinstance(scheduler, Scheduler):
        scheduler = QueueSet([scheduler])
    n_queues = len(scheduler) if isinstance(scheduler, QueueSet) else (len(executor.links) if is_hub else 1)
    labels = [queue_label(q, list(cfg.queue_labels)) for q in range(n_queues)]

    def scheds() -> Optional[list]:
        """Every queue's status, queue 0 first (None without a scheduler)."""
        if scheduler is None:
            return None
        st = scheduler.status()
        qs = st["queues"] if "queues" in st else [st]
        for n, s in enumerate(qs):
            s.setdefault("queue", n)
            s.setdefault("label", labels[n] if n < len(labels) else queue_label(n))
            s.setdefault("worker", None)
            s.setdefault("pause", None)
        return qs

    def queue_choices(qs: Optional[list] = None) -> list:
        """The queue dropdown: queue 0 (the main server's) first and selected."""
        qs = qs if qs is not None else (scheds() or [])
        online = {s["queue"]: s.get("online") for s in qs}
        return [{"n": q, "label": labels[q], "online": online.get(q, True)} for q in range(n_queues)]

    def parse_queue(value) -> int:
        try:
            q = int(str(value).strip() or "0")
        except ValueError:
            raise HTTPException(400, f"queue must be a number 0..{n_queues - 1}")
        if not 0 <= q < n_queues:
            raise HTTPException(400, f"no queue {q}; the queues are 0..{n_queues - 1}")
        return q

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

    # Workers and their sessions are not operators: a worker's token opens
    # /api/worker/ only, and the token derived from it for a session's msync
    # opens the milestone status API only. Neither opens a page.
    worker_tokens = {q: tok for q, tok in cfg.worker_tokens.items()
                     if len(tok) >= 24 and tok != cfg.api_key and 0 <= q < n_queues}
    msync_tokens = [wire.msync_token(tok) for tok in worker_tokens.values()]
    # The assistant process (runner/assistant.py) is not an operator either: its token opens /api/assistant/ only.
    assistant_token = cfg.assistant_token if len(cfg.assistant_token) >= 24 and cfg.assistant_token != cfg.api_key else ""

    def assistant_ok(request: Request) -> bool:
        tok = (request.headers.get("x-assistant-token") or "").encode()
        return bool(tok and assistant_token) and hmac.compare_digest(tok, assistant_token.encode())

    def worker_queue(request: Request) -> Optional[int]:
        tok = (request.headers.get(wire.TOKEN_HEADER) or "").encode()
        if not tok:
            return None
        found = None
        for q, good in worker_tokens.items():
            if hmac.compare_digest(tok, good.encode()):
                found = q
        return found

    def msync_ok(request: Request) -> bool:
        tok = (request.headers.get(wire.MSYNC_HEADER) or "").encode()
        path = request.url.path
        if not tok or not (path.startswith("/api/ms/") or path == "/api/ms" or
                           (path == "/api/queue" and request.method == "GET")):
            return False
        return any([hmac.compare_digest(tok, good.encode()) for good in msync_tokens])

    def authorised(request: Request) -> bool:
        if msync_ok(request):
            return True
        if not cfg.api_key:
            return True
        key = request.headers.get("x-api-key")
        if key is not None:
            return hmac.compare_digest(key.encode(), cfg.api_key.encode())
        return hmac.compare_digest((request.cookies.get(COOKIE) or "").encode(), session_token.encode())

    # Behind the tunnel the request's Host is the local address cloudflared
    # forwards to, not the name the browser used, so the public names are
    # listed (RUNNER_PUBLIC_HOSTS) beside the Host and X-Forwarded-Host.
    public_hosts = {h.strip().lower() for h in
                    os.environ.get("RUNNER_PUBLIC_HOSTS", "workflow.kdbs.dev").split(",") if h.strip()}

    def same_origin_hosts(request: Request) -> set[str]:
        hs = set(public_hosts)
        for h in (request.headers.get("host"), request.headers.get("x-forwarded-host")):
            if h:
                hs.add(h.lower())
        return hs

    def cross_origin(request: Request) -> Optional[str]:
        """Why a state-changing request is cross-origin, or None. A browser's
        Sec-Fetch-Site is the answer where it sends one; Origin is the
        fallback. "null" (a browser hiding the origin) is decided by
        Sec-Fetch-Site alone; a script without either header is not a
        browser, and its API key is its authority."""
        site = request.headers.get("sec-fetch-site")
        if site is not None:
            return None if site in ("same-origin", "none") else f"Sec-Fetch-Site: {site}"
        origin = request.headers.get("origin")
        if not origin or origin == "null":
            return None if not origin else "Origin: null without Sec-Fetch-Site"
        host = origin.split("://", 1)[-1].lower()
        return None if host in same_origin_hosts(request) else f"Origin: {origin}"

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
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            why = cross_origin(request)
            if why:
                log.warning("refused %s %s: %s", request.method, path, why)
                return JSONResponse({"error": f"cross-origin request refused ({why})"}, status_code=403)
        if path.startswith("/api/worker/"):
            q = worker_queue(request)
            if q is None:
                resp = JSONResponse({"error": "missing or wrong worker token"}, status_code=401)
            else:
                request.state.queue = q
                resp = await call_next(request)
        elif path.startswith("/api/assistant/"):
            if assistant_ok(request):
                resp = await call_next(request)
            else:
                resp = JSONResponse({"error": "missing or wrong assistant token"}, status_code=401)
        elif not public and not authorised(request):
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
        h["Referrer-Policy"] = "same-origin"     # no-referrer makes a browser send Origin: null
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        h["Cross-Origin-Opener-Policy"] = "same-origin"
        if is_https(request):
            h["Strict-Transport-Security"] = "max-age=31536000"
        # Static files revalidate on each load (a cheap 304 by ETag), so a
        # deploy's new script reaches a browser at once instead of after a
        # heuristic cache lifetime.
        h["Cache-Control"] = "no-cache" if path.startswith("/static/") else "no-store"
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

    def ms_states_safe() -> dict:
        try:
            return ms.states()
        except StoreError:
            return {}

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

    def left_all(qs: Optional[list]) -> Optional[dict]:
        """Milestones that went through the queue and came out of it: the
        latest finished item per (milestone, scope), unless that job is in the
        queue again. done -> finished; failed/stopped -> pending, waiting for
        the operator; removed -> taken out by the operator. Newest first."""
        if not qs:
            return None
        inq = {(i["mkey"], i.get("scope")) for s in qs
               for i in s["queued"] + ([s["current"]] if s["current"] else [])}
        rows = store.queue_items(("done", "failed", "stopped", "removed"))
        rows.sort(key=lambda i: i["ended_at"] or i["added_at"], reverse=True)
        seen: set = set()
        out: dict[str, list] = {"done": [], "pending": [], "removed": []}
        for i in rows:
            k = (i["mkey"], i["scope"])
            if k in seen or k in inq:
                continue
            seen.add(k)
            g = "done" if i["state"] == "done" else ("removed" if i["state"] == "removed" else "pending")
            out[g].append(i)
        return out

    def queue_left(qs: Optional[list]) -> Optional[dict]:
        """The board's panel: the newest QUEUE_LEFT_FIRST of each group, and
        each group's total."""
        allg = left_all(qs)
        if allg is None:
            return None
        return {**{g: v[:QUEUE_LEFT_FIRST] for g, v in allg.items()}, "total": {g: len(v) for g, v in allg.items()}}

    @app.get("/queue/left/{group}", response_class=HTMLResponse)
    def queue_left_page(request: Request, group: str, page: int = 1):
        """One page (QUEUE_LEFT_PAGE items) of a group of "Out of the queue",
        as an HTML fragment the board puts in place without leaving the page."""
        if group not in ("done", "pending", "removed"):
            raise HTTPException(404, "no such group")
        items = (left_all(scheds()) or {}).get(group, [])
        pages = max(1, -(-len(items) // QUEUE_LEFT_PAGE))
        page = min(max(1, page), pages)
        snap = snapshot()
        titles = {m["key"]: m["title"] for m in store.milestones(snap["id"])}
        return templates.TemplateResponse(request, "left_page.html", {
            "g": group, "items": items[(page - 1) * QUEUE_LEFT_PAGE:page * QUEUE_LEFT_PAGE],
            "page": page, "pages": pages, "total": len(items), "titles": titles})

    PROGRESS_MAX = 20

    def progress_lines(ms: list, qs: Optional[list], act: list) -> list:
        """One line per milestone that is in progress, queued, or paused: the time of its
        latest record, its name, and its stage (the open one, else the stage of the latest
        record). Newest first."""
        label = {s["queue"]: s["label"] for s in qs or []}
        worker: dict[str, Optional[str]] = {}       # the milestones listed (value: the queue's name)
        for r in act:                               # sessions open now
            q = getattr(r, "queue", 0)
            worker.setdefault(r.mkey, label.get(q, f"queue {q}"))
        for s in qs or []:
            if s["current"]:
                worker.setdefault(s["current"]["mkey"], s["label"])
            for i in s["queued"]:
                worker.setdefault(i["mkey"], s["label"])
        for m in ms:                                # a paused one is listed too
            if m["eff_status"] == "paused":
                worker.setdefault(m["key"], None)
        by_key = {m["key"]: m for m in ms}
        out = []
        for k in (k for k in worker if k in by_key):
            m = by_key[k]
            last = None
            try:
                for e in store.ms_events(k, limit=8):
                    if not str(e.get("kind", "")).startswith("session-"):
                        last = e
                        break
            except (StoreError, AttributeError):
                pass
            out.append({"mkey": k, "title": m["title"],
                        "stage": m.get("stage_now") or (last or {}).get("stage"),
                        "at": (last or {}).get("at")})
        out.sort(key=lambda r: r["mkey"])
        out.sort(key=lambda r: r["at"].timestamp() if r["at"] else 0, reverse=True)
        return out[:PROGRESS_MAX]

    @app.get("/", response_class=HTMLResponse)
    def board(request: Request):
        snap = snapshot()
        ms = store.milestones(snap["id"])
        states = ms_states_safe()
        for m in ms:
            st = states.get(m["key"])
            m["md_status"] = m["eff_status"]
            if st:      # the store holds the work status; the md only seeds it
                m["eff_status"] = st["status"]
                m["stages_landed"] = len(st["landed"])
                m["stage_now"] = st["stage"]
            m["md_differs"] = bool(st) and st["status"] != m["md_status"]
        groups = {s: [] for s in STATUSES}
        for m in ms:
            groups.setdefault(m["eff_status"], []).append(m)
        waiting = sum(1 for m in ms if m["eff_status"] in NOT_CLOSED and m["open_items"])
        act = executor.active_runs() if executor else []
        qs = scheds()
        # mkey -> its place in its work queue ("queued" items numbered in order)
        qtag: dict[str, str] = {}
        for s in qs or []:
            where = "" if s["queue"] == 0 else f" · queue {s['queue']}"
            if s["current"]:
                qtag[s["current"]["mkey"]] = "running"
            for n, i in enumerate(s["queued"], start=1):
                qtag.setdefault(i["mkey"], f"#{n}{where}")
        sched_runs = {s["current"]["run_id"] for s in qs or [] if s["current"] and s["current"].get("run_id")}
        for s in qs or []:      # each queue's panel lists the sessions of its own worker
            s["runs"] = [r for r in act if getattr(r, "queue", 0) == s["queue"]]
        live_keys = {r.mkey for r in act}
        try:
            ext = [x for x in store.ms_sessions() if x["source"] == "session"]
        except StoreError:
            ext = []
        live_keys |= {x["mkey"] for x in ext}
        titles = {m["key"]: m["title"] for m in ms}
        left = queue_left(qs)
        return page(request, "board.html", {
            "snap": snap, "groups": groups, "closed_groups": CLOSED_GROUPS,
            "total": len(ms), "waiting": waiting,
            "not_closed": sum(1 for m in ms if m["eff_status"] in NOT_CLOSED),
            "active": act, "scheds": qs, "sched_runs": sched_runs, "qtag": qtag, "live_keys": live_keys,
            "titles": titles, "ext_sessions": ext,
            "left": left, "progress": progress_lines(ms, qs, act),
            "chat_models": chat.MODELS, "chat_default": chat.DEFAULT_MODEL,
        })

    # -- W2 milestone ------------------------------------------------------

    _ov_cache: dict[tuple[str, str], Optional[dict]] = {}

    def order_overview(commit: str, path: Optional[str]) -> Optional[dict]:
        """The order's own account of the milestone, read from the mirror at
        the snapshot's commit (cached per commit and path)."""
        mirror = getattr(syncer, "mirror", None)
        if not path or mirror is None:
            return None
        k = (commit, path)
        if k not in _ov_cache:
            if len(_ov_cache) > 256:
                _ov_cache.clear()
            try:
                _ov_cache[k] = overview_of(mirror.show(commit, path))
            except Exception:
                log.exception("overview of %s failed", path)
                _ov_cache[k] = None
        return _ov_cache[k]

    def work_view(key: str, snap: dict, m: dict) -> dict:
        mirror = getattr(syncer, "mirror", None)
        if mirror is None or not m.get("order_path"):
            return {"entries": [], "waiting": 0, "failed": 0, "counts": []}
        try:
            entries = summarizer.order_text(mirror, snap["commit"], m["order_path"], key)
            return summarizer.view(key, entries)
        except Exception:
            log.exception("work content of %s failed", key)
            return {"entries": [], "waiting": 0, "failed": 1, "counts": []}

    @app.get("/m/{key}/work", response_class=HTMLResponse)
    def milestone_work(request: Request, key: str):
        snap = snapshot()
        m = store.milestone(snap["id"], key)
        if m is None:
            raise HTTPException(404, f"no milestone {key}")
        return page(request, "_work_content.html", {"work": work_view(key, snap, m), "m": m})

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
        runs = store.runs(mkey=key, limit=20)
        state = ms.view(key)
        if state["status"]:
            landed_set = set(state["landed"])
            for st_ in stages:
                st_["md_landed"] = st_["landed"]
                st_["landed"] = st_["sid"] in landed_set
                st_["now"] = st_["sid"] == state["stage"]
            m["md_status"], m["eff_status"] = m["eff_status"], state["status"]
            m["stages_landed"] = sum(1 for x in stages if x["landed"])
        nxt = next((s for s in stages if s["planned"] and not s["landed"]), None)
        active = executor.active_for(key) if executor else None
        queued = [i for i in store.queue_items(("queued", "running")) if i["mkey"] == key] if scheduler else []
        return page(request, "milestone.html", {
            "work": work_view(key, snap, m),
            "snap": snap, "m": m, "stages": stages, "items": items,
            "problems": [i for i in issues if i["type"] == "parse"], "gaps": gaps,
            "runs": runs, "active": active, "next_stage": nxt, "can_run": executor is not None,
            "state": state, "overview": order_overview(snap["commit"], m["order_path"]),
            "queued": queued, "can_queue": scheduler is not None, "queues": queue_choices(),
            "statuses": STATUSES, "leaves_queue": LEAVES_QUEUE,
            "api_billing": bool(executor and executor.apikey and executor.apikey.status()["available"]),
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

    # -- R1: runs (Go ahead, live view W3, history W6) ----------------------

    def need_executor() -> Executor:
        if executor is None:
            raise HTTPException(409, "this process has no executor")
        return executor

    def run_row(run_id: int) -> dict:
        r = store.run(run_id)
        if r is None:
            raise HTTPException(404, "no such run")
        return r

    def live(run_id: int):
        return executor.runs.get(run_id) if executor else None

    @app.post("/m/{key}/run")
    async def go_ahead(request: Request, key: str, sid: str = Form(..., max_length=32),
                       note: str = Form("", max_length=4000), auto_gate: str = Form("off"),
                       model: str = Form("", max_length=64), billing: str = Form("subscription", max_length=16),
                       queue: str = Form("0", max_length=4)):
        ex = need_executor()
        qn = parse_queue(queue)
        snap = snapshot()
        m = await asyncio.to_thread(store.milestone, snap["id"], key)
        if m is None or not m["order_path"]:
            raise HTTPException(404, "no milestone with a work order under that key")
        stages = {s["sid"] for s in await asyncio.to_thread(store.stages, snap["id"], key)}
        if sid != ALL_STAGES and sid not in stages:
            raise HTTPException(400, f"{sid} is not a stage of {key}")
        try:
            run = await ex.start(mkey=key, mid=m["mid"], sid=sid, order_path=m["order_path"], note=note,
                                 auto_gate=auto_gate == "on", model=model, billing=billing, queue=qn)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return RedirectResponse(f"/runs/{run.id}", status_code=303)

    def need_scheduler() -> QueueSet:
        if scheduler is None:
            raise HTTPException(409, "this process has no scheduler")
        return scheduler

    async def enqueue_job(key: str, sid: str, note: str, auto_gate: bool, model: str, billing: str, qn: int) -> None:
        """Queues a milestone's work; HTTPException says why not."""
        sc = need_scheduler()
        snap = snapshot()
        m = await asyncio.to_thread(store.milestone, snap["id"], key)
        if m is None or not m["order_path"]:
            raise HTTPException(404, "no milestone with a work order under that key")
        stages = {s["sid"] for s in await asyncio.to_thread(store.stages, snap["id"], key)}
        if sid != ALL_STAGES and sid not in stages:
            raise HTTPException(400, f"{sid} is not a stage of {key}")
        try:
            model = check_model(model)
        except ValueError as e:
            raise HTTPException(400, str(e))
        try:
            await sc.enqueue(queue=qn, mkey=key, mid=m["mid"], scope=sid, auto_gate=auto_gate,
                             note=note, model=model, billing=billing)
        except ValueError as e:
            raise HTTPException(409 if "already" in str(e) else 400, str(e))

    @app.post("/m/{key}/queue")
    async def into_queue(key: str, sid: str = Form(..., max_length=32), note: str = Form("", max_length=4000),
                         auto_gate: str = Form("off"), model: str = Form("", max_length=64),
                         billing: str = Form("subscription", max_length=16),
                         queue: str = Form("0", max_length=4)):
        need_scheduler()
        qn = parse_queue(queue)
        await enqueue_job(key, sid, note, auto_gate == "on", model, billing, qn)
        return RedirectResponse(f"/queue#queue-{qn}", status_code=303)

    @app.get("/queue", response_class=HTMLResponse)
    def queue_page(request: Request):
        need_scheduler()
        try:
            snap = store.latest()
        except StoreError:
            snap = None
        qs = scheds()
        titles = {}
        if snap:
            titles = {m["key"]: m["title"] for m in store.milestones(snap["id"])}
        for s in qs:
            cur = s["current"]
            s["cur_run"] = executor.runs.get(cur["run_id"]) if cur and cur.get("run_id") and executor else None
        history = sorted((dict(i, queue=s["queue"]) for s in qs for i in s["history"]),
                         key=lambda i: (i.get("ended_at") or i.get("added_at") or _EPOCH, i.get("id") or 0),
                         reverse=True)
        return page(request, "queue.html", {"snap": snap, "scheds": qs, "history": history, "titles": titles,
                                             "api_billing": bool(executor and executor.apikey and executor.apikey.status()["available"])})

    @app.get("/api/queue")
    def api_queue():
        need_scheduler()
        conv = lambda d: d and {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items()
                                if k != "cur_run"}

        def one(st: dict) -> dict:
            pause = st.get("pause") and {**st["pause"], "at": conv({"at": st["pause"].get("at")})["at"],
                                         "item": conv(st["pause"].get("item"))}
            return {**st, "last_tick": st["last_tick"] and st["last_tick"].isoformat(),
                    "current": conv(st["current"]), "queued": [conv(i) for i in st["queued"]],
                    "history": [conv(i) for i in st["history"]], "pause": pause}

        qs = [one(s) for s in scheds()]
        # Queue 0's fields stay at the top level (msync ping, older scripts).
        return {**qs[0], "queues": qs}

    @app.post("/api/queue/{qid}/move")
    async def api_queue_move(qid: int, body: dict = Body(...)):
        try:
            await need_scheduler().move(qid, -1 if body.get("dir") == "up" else 1)
        except KeyError as e:
            raise HTTPException(404, str(e))
        return {"ok": True}

    @app.post("/api/queue/{qid}/remove")
    async def api_queue_remove(qid: int):
        try:
            await need_scheduler().remove(qid)
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    @app.post("/api/queue/{qid}/requeue")
    async def api_queue_requeue(qid: int):
        try:
            await need_scheduler().requeue(qid)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    pause_log = cfg.data_dir / "queue-pauses.jsonl"

    def record_pause(queue: int, paused: bool, by: str, detail: str = "", client: str = "") -> None:
        """Every change of a queue's pause, one JSON line: when, which queue, paused or resumed, by whom
        (operator from the web, the assistant on the operator's Confirm, or auto for a failed or stopped job)."""
        row = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "queue": queue,
               "label": labels[queue] if 0 <= queue < len(labels) else str(queue), "paused": bool(paused),
               "by": by, "detail": str(detail)[:300], "client": client}
        log.info("queue %s %s by %s%s%s", queue, "paused" if paused else "resumed", by,
                 f" ({client})" if client else "", f": {detail}" if detail else "")
        try:
            pause_log.parent.mkdir(parents=True, exist_ok=True)
            with pause_log.open("a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("queue pause log not written")

    def pause_history(queue: Optional[int] = None, limit: int = 50) -> list[dict]:
        try:
            lines = pause_log.read_text().splitlines()[-2000:]
        except OSError:
            return []
        rows = []
        for l in reversed(lines):
            try:
                r = json.loads(l)
            except ValueError:
                continue
            if queue is None or r.get("queue") == queue:
                rows.append(r)
                if len(rows) >= limit:
                    break
        return rows

    if scheduler is not None:
        for _q in range(n_queues):
            try:
                scheduler.get(_q).on_pause = record_pause
            except Exception:
                pass

    @app.post("/api/scheduler")
    async def api_scheduler(request: Request, body: dict = Body(...)):
        """Pause or resume one queue (`queue`, default 0); the others go on."""
        q = parse_queue(body.get("queue", 0))
        paused = bool(body.get("paused"))
        await need_scheduler().set_paused(paused, queue=q)
        record_pause(q, paused, "operator (web)", client=request.client.host if request.client else "")
        return {"ok": True}

    @app.get("/api/scheduler/log")
    def api_scheduler_log(queue: Optional[int] = None, limit: int = 50):
        """Who paused or resumed which queue, newest first."""
        return {"entries": pause_history(queue, max(1, min(500, limit)))}

    @app.post("/api/queue/{qid}/edit")
    async def api_queue_edit(qid: int, body: dict = Body(...)):
        """Change a queued item's model, billing, note or auto gate in place."""
        try:
            item = await need_scheduler().edit(qid, {k: v for k, v in body.items() if k in Scheduler.EDITABLE})
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409 if "only a queued" in str(e) else 400, str(e))
        return {"ok": True, "item": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in item.items()}}

    @app.get("/runs", response_class=HTMLResponse)
    def runs_page(request: Request, m: Optional[str] = None):
        rows = store.runs(mkey=m)
        try:
            snap = store.latest()
        except StoreError:
            snap = None
        return page(request, "runs.html", {"snap": snap, "rows": rows, "mfilter": m})

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: int):
        r = run_row(run_id)
        lv = live(run_id)
        try:
            snap = store.latest()
        except StoreError:
            snap = None
        return page(request, "run.html", {"snap": snap, "r": r, "live": lv is not None and lv.state in ACTIVE_STATES,
                                          "approvals": store.approvals(run_id),
                                          "failure": run_failure(r, lv)})

    def run_failure(r: dict, lv) -> Optional[dict]:
        """Why a run ended badly: its last `failure` event, or, for a run that
        has none, what its outcome says."""
        if r["state"] not in ("failed", "lost"):
            return None
        evs = lv.events if lv is not None else []
        if not evs:
            try:
                evs = [json.loads(b) for b in store.events(r["id"])]
            except (StoreError, ValueError):
                evs = []
        fail = next((e for e in reversed(evs) if e.get("kind") == "failure"), None)
        tail = [e for e in evs if e.get("kind") not in ("state", "system", "thinking")][-8:]
        if fail is None:
            if r["state"] == "lost":
                fail = {"cause": "runner restart", "detail": r["outcome"] or "", "stderr": []}
            else:
                from ..executor import explain_failure
                cause, detail, code = explain_failure(RuntimeError(r["outcome"] or ""))
                fail = {"cause": cause, "detail": detail, "error": r["outcome"], "exit_code": code, "stderr": []}
        return {**fail, "last_events": [
            {"ts": e.get("ts"), "kind": e.get("kind"),
             "text": str(e.get("text") or e.get("name") or e.get("subtype") or e.get("detail") or "")[:300]}
            for e in tail if e is not fail]}

    @app.get("/runs/{run_id}/stream")
    async def run_stream(request: Request, run_id: int, after: int = -1):
        r = await asyncio.to_thread(run_row, run_id)
        lv = live(run_id)

        async def gen():
            yield ": open\n\n"
            if lv is None:
                for body in await asyncio.to_thread(store.events, run_id, after):
                    yield f"data: {body}\n\n"
                yield "event: end\ndata: {}\n\n"
                return
            q: asyncio.Queue = asyncio.Queue()
            lv.subscribers.add(q)
            try:
                for ev in list(lv.events):
                    if ev["seq"] > after:
                        yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
                while not await request.is_disconnected():
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if ev is None:
                        yield "event: end\ndata: {}\n\n"
                        return
                    yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
            finally:
                lv.subscribers.discard(q)
        del r
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/api/runs/{run_id}")
    def api_run(run_id: int):
        lv = live(run_id)
        if lv is not None:
            return lv.summary()
        r = run_row(run_id)
        return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()}

    async def command(coro) -> None:
        """A command to a run; its worker being offline is a 409."""
        try:
            await coro
        except RuntimeError as e:
            raise HTTPException(409, str(e))

    def live_or_409(run_id: int):
        lv = live(run_id)
        if lv is None or lv.state not in ACTIVE_STATES:
            raise HTTPException(409, "the run is not active")
        return lv

    @app.post("/api/runs/{run_id}/prompt")
    async def api_prompt(run_id: int, body: dict = Body(...)):
        text = str(body.get("text", "")).strip()
        if not text or len(text) > 20000:
            raise HTTPException(400, "text is required (at most 20000 characters)")
        await command(need_executor().send(live_or_409(run_id), text))
        return {"ok": True}

    @app.post("/api/runs/{run_id}/interrupt")
    async def api_interrupt(run_id: int):
        await command(need_executor().interrupt(live_or_409(run_id)))
        return {"ok": True}

    @app.post("/api/runs/{run_id}/auto-gate")
    async def api_auto_gate(run_id: int, body: dict = Body(...)):
        await command(need_executor().set_auto_gate(live_or_409(run_id), bool(body.get("on"))))
        return {"ok": True}

    @app.post("/api/runs/{run_id}/stop")
    async def api_stop(run_id: int):
        await command(need_executor().stop(live_or_409(run_id)))
        return {"ok": True}

    @app.post("/api/runs/{run_id}/approvals/{aid}")
    async def api_approval(run_id: int, aid: int, body: dict = Body(...)):
        try:
            need_executor().answer(live_or_409(run_id), aid, bool(body.get("allow")),
                                   str(body.get("note", ""))[:1000])
        except KeyError as e:
            raise HTTPException(404, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    @app.post("/api/runs/{run_id}/resume")
    async def api_resume(run_id: int, body: dict = Body(default={})):
        ex = need_executor()
        r = await asyncio.to_thread(run_row, run_id)
        if r["state"] in ACTIVE_STATES and live(run_id):
            raise HTTPException(409, "the run is still active")
        if not r["session_id"]:
            raise HTTPException(409, "the run never got a session id; start a new run instead")
        snap = snapshot()
        m = await asyncio.to_thread(store.milestone, snap["id"], r["mkey"])
        try:
            run = await ex.start(mkey=r["mkey"], mid=(m or {}).get("mid", r["mkey"].split(".")[0]), sid=r["sid"],
                                 order_path=(m or {}).get("order_path") or "", note=str(body.get("text", "")),
                                 resume_of=r, auto_gate=bool(body.get("auto_gate", r.get("auto_gate"))),
                                 model=body.get("model") if "model" in body else r.get("model"),
                                 billing=body.get("billing"))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"ok": True, "run": run.id}

    # -- milestone status API (the store is its source of truth) -----------

    @app.get("/api/ms")
    def api_ms_all():
        return {k: {"status": v["status"], "stage": v["stage"], "landed": v["landed"],
                    "updated_at": v["updated_at"].isoformat(), "source": v["source"]}
                for k, v in ms.states().items()}

    @app.get("/api/ms/{key}")
    def api_ms(key: str):
        v = ms.view(key)
        if v["status"] is None:
            raise HTTPException(404, f"no status recorded for {key}")
        return v

    @app.post("/api/ms/{key}/events")
    async def api_ms_event(key: str, body: dict = Body(...)):
        allowed = ("kind", "stage", "commit", "ref", "status", "run_id", "session", "note", "branch",
                   "worktree", "source")
        extra = set(body) - set(allowed)
        if extra:
            raise HTTPException(400, f"unknown field(s): {', '.join(sorted(extra))}")
        src = body.get("source", "session")
        if src not in ("session", "operator"):
            raise HTTPException(400, "source is session or operator")
        try:
            run_id = int(body["run_id"]) if body.get("run_id") not in (None, "") else None
            v = await asyncio.to_thread(
                ms.apply, key, str(body.get("kind", "")), source=src,
                **{k: (str(body[k])[:1000] if body.get(k) not in (None, "") else None)
                   for k in ("stage", "commit", "ref", "status", "session", "note", "branch", "worktree")},
                run_id=run_id)
        except (EventError, ValueError) as e:
            raise HTTPException(400, str(e))
        return v

    # -- the assistant (runner/chat.py) -------------------------------------

    chat_lock = threading.Lock()
    chat_last = [0]
    action_lock = asyncio.Lock()

    def new_chat_id() -> int:
        with chat_lock:                     # milliseconds since the epoch (a key is at most 2**48 - 1), never reused
            chat_last[0] = max(int(time.time() * 1000), chat_last[0] + 1)
            return chat_last[0]

    def chat_json(m: dict) -> dict:
        try:
            acts = json.loads(m["actions"]) if m.get("actions") else []
        except ValueError:
            acts = []
        return {"id": str(m["id"]), "role": m["role"], "text": m["text"], "model": m.get("model"),
                "state": m["state"], "at": m["created_at"].isoformat(), "actions": acts}

    @app.get("/api/chat")
    def api_chat():
        msgs = [chat_json(m) for m in store.chat_messages()]
        return {"messages": msgs, "models": [{"id": k, "name": v} for k, v in chat.MODELS],
                "default": chat.DEFAULT_MODEL, "busy": any(m["state"] in ("pending", "working") for m in msgs),
                "assistant": bool(assistant_token)}

    @app.post("/api/chat")
    async def api_chat_send(body: dict = Body(...)):
        text = str(body.get("text", "")).strip()
        model = str(body.get("model") or chat.DEFAULT_MODEL)
        if not text or len(text) > chat.MAX_TEXT or len(escape(text).encode()) > 6200:
            raise HTTPException(400, f"text is required (at most {chat.MAX_TEXT} characters)")
        if model not in dict(chat.MODELS):
            raise HTTPException(400, f"model is one of {', '.join(k for k, _ in chat.MODELS)}")
        if not assistant_token:
            raise HTTPException(503, "the assistant is not set up (RUNNER_ASSISTANT_TOKEN)")
        if any(m["state"] in ("pending", "working") for m in await asyncio.to_thread(store.chat_messages)):
            raise HTTPException(409, "the assistant is still answering the last question")
        now = datetime.now(timezone.utc)
        uid, aid = new_chat_id(), new_chat_id()
        await asyncio.to_thread(store.chat_insert, {"id": uid, "role": "user", "text": text, "model": model,
                                                    "state": "done", "created_at": now})
        await asyncio.to_thread(store.chat_insert, {"id": aid, "role": "assistant", "text": "", "model": model,
                                                    "state": "pending", "created_at": datetime.now(timezone.utc)})
        return {"ok": True, "user": str(uid), "assistant": str(aid)}

    @app.delete("/api/chat")
    async def api_chat_clear():
        """Clear: the whole conversation is deleted. An answer still being written is dropped with it."""
        n = await asyncio.to_thread(store.chat_clear)
        return {"ok": True, "deleted": n}

    async def perform(kind: str, a: dict) -> str:
        """Does one confirmed proposal, with the operator's authority, through the same code as the
        pages and the API. Raises HTTPException / ValueError / KeyError / EventError with the reason."""
        if kind in ("queue_pause", "queue_resume"):
            q = parse_queue(a["queue"])
            await need_scheduler().set_paused(kind == "queue_pause", queue=q)
            record_pause(q, kind == "queue_pause", "assistant (operator's Confirm)")
            return f"queue {q} {'paused' if kind == 'queue_pause' else 'resumed'}"
        if kind == "queue_requeue":
            await need_scheduler().requeue(a["item"])
            return f"item {a['item']} is queued again"
        if kind == "queue_dequeue":
            await need_scheduler().remove(a["item"])
            return f"item {a['item']} is out of its queue"
        if kind == "queue_move":
            await need_scheduler().move(a["item"], -1 if a["dir"] == "up" else 1)
            return f"item {a['item']} moved {a['dir']}"
        if kind == "queue_add":
            qn = parse_queue(a["queue"])
            await enqueue_job(a["mkey"].upper(), a.get("scope") or ALL_STAGES, a.get("note", ""),
                              bool(a.get("auto_gate", False)), a.get("model", ""), "subscription", qn)
            return f"{a['mkey'].upper()} is queued in queue {qn}"
        if kind == "run_stop":
            await command(need_executor().stop(live_or_409(a["run"])))
            return f"run {a['run']} is stopping"
        if kind == "run_prompt":
            await command(need_executor().send(live_or_409(a["run"]), a["text"]))
            return f"run {a['run']} was sent the prompt"
        if kind == "ms_event":
            kw = {k: a[k] for k in ("stage", "status") if a.get(k)}
            await asyncio.to_thread(ms.apply, a["mkey"].upper(), a["kind"], source="operator",
                                    note=(a["note"] + " (via the assistant)")[:1000], **kw)
            return f"{a['kind']} recorded on {a['mkey'].upper()}"
        raise ValueError(f"unknown action {kind}")

    @app.post("/api/chat/{mid}/actions/{n}")
    async def api_chat_action(mid: int, n: int, body: dict = Body(...)):
        """Confirm or dismiss one proposal of an answer. Only a proposal still `proposed` can be acted on, once."""
        do = body.get("do")
        if do not in ("confirm", "dismiss"):
            raise HTTPException(400, "do is confirm or dismiss")
        async with action_lock:
            m = await asyncio.to_thread(store.chat_get, mid)
            acts = json.loads(m["actions"]) if m and m.get("actions") else []
            act = next((x for x in acts if x["n"] == n), None)
            if act is None:
                raise HTTPException(404, "no such proposal")
            if act["state"] != "proposed":
                raise HTTPException(409, f"the proposal is already {act['state']}")
            if do == "dismiss":
                act["state"], act["result"] = "dismissed", None
            else:
                act["state"] = "confirmed"          # stored first: a second click cannot run it twice
                await asyncio.to_thread(store.chat_update, mid, actions=json.dumps(acts, separators=(",", ":")))
                try:
                    act["result"] = await perform(act["kind"], chat.check_action(act["kind"], act["args"]))
                    act["state"] = "done"
                except HTTPException as e:
                    act["state"], act["result"] = "failed", str(e.detail)
                except (ValueError, KeyError, EventError, RuntimeError) as e:
                    act["state"], act["result"] = "failed", str(e.args[0] if e.args else e)
                act["result"] = (act["result"] or "")[:200]
            await asyncio.to_thread(store.chat_update, mid, actions=json.dumps(acts, separators=(",", ":")))
        return {"ok": True, "action": act}

    # What the assistant process does with main: take a question, report progress and the answer, read state.

    @app.post("/api/assistant/recover")
    async def assistant_recover():
        """The assistant process starts: an answer it left unfinished is closed with an error."""
        n = 0
        for m in await asyncio.to_thread(store.chat_messages):
            if m["role"] == "assistant" and m["state"] == "working":
                await asyncio.to_thread(store.chat_update, m["id"], state="error",
                                        text=(m["text"] + "\n\n" if m["text"] else "") +
                                        "(the assistant restarted before it finished; ask again)")
                n += 1
        return {"ok": True, "closed": n}

    @app.post("/api/assistant/next")
    async def assistant_next():
        msgs = await asyncio.to_thread(store.chat_messages)
        pend = next((m for m in msgs if m["role"] == "assistant" and m["state"] == "pending"), None)
        if pend is None:
            return {}
        hist = [{"role": m["role"], "text": m["text"]} for m in msgs
                if m["id"] < pend["id"] and m["state"] == "done" and m["text"].strip()]
        hist = hist[-chat.HISTORY_MAX_MSGS:]
        while len(hist) > 1 and sum(len(h["text"]) for h in hist) > chat.HISTORY_MAX_CHARS:
            hist.pop(0)
        await asyncio.to_thread(store.chat_update, pend["id"], state="working")
        return {"id": str(pend["id"]), "model": pend.get("model") or chat.DEFAULT_MODEL, "history": hist}

    @app.post("/api/assistant/{mid}/progress")
    async def assistant_progress(mid: int, body: dict = Body(...)):
        m = await asyncio.to_thread(store.chat_get, mid)
        if m is None or m["state"] != "working":
            return {"ok": False}                    # cleared meanwhile, or already closed
        await asyncio.to_thread(store.chat_update, mid, text=str(body.get("text", ""))[:20000])
        return {"ok": True}

    @app.post("/api/assistant/{mid}/done")
    async def assistant_done(mid: int, body: dict = Body(...)):
        m = await asyncio.to_thread(store.chat_get, mid)
        if m is None or m["state"] not in ("working", "pending"):
            return {"ok": False}
        text = str(body.get("text", "")).strip()
        err = body.get("error")
        acts = []
        for n, a in enumerate(body.get("actions") or []):
            try:
                kind, args = str(a.get("kind")), chat.check_action(str(a.get("kind")), a.get("args") or {})
            except (ValueError, AttributeError) as e:
                text += f"\n\n(a proposal was dropped: {e})"
                continue
            acts.append({"n": len(acts), "kind": kind, "args": args, "reason": str(a.get("reason", ""))[:300],
                         "label": chat.describe_action(kind, args), "state": "proposed", "result": None})
        raw = json.dumps(acts, separators=(",", ":"))
        while len(escape(raw).encode()) > 1300 and acts:      # the column holds 1400 bytes, escaped
            acts.pop()
            raw = json.dumps(acts, separators=(",", ":"))
        await asyncio.to_thread(store.chat_update, mid, text=text or ("(no answer)" if not err else ""),
                                state="error" if err else "done", actions=raw if acts else None)
        if err:
            await asyncio.to_thread(store.chat_update, mid, text=(text + "\n\n" if text else "") + f"Error: {err}"[:900])
        return {"ok": True}

    def kst_s(v):
        return (kst(v, "%m-%d %H:%M:%S") + " KST") if v else None

    def item_view(i: dict) -> dict:
        return {k: i.get(k) for k in ("id", "mkey", "scope", "state", "model", "billing", "auto_gate", "run_id",
                                      "resume_of", "outcome")} | {"ended": kst_s(i.get("ended_at"))}

    @app.get("/api/assistant/read/queues")
    def assistant_read_queues():
        out = []
        for st in scheds() or []:
            p = st.get("pause") or {}
            it = p.get("item") or {}
            out.append({"queue": st["queue"], "name": st["label"], "online": st.get("online"), "state": st["state"],
                        "paused": st["paused"],
                        "pause": {"since": kst_s(p.get("at")), "caused_by": it.get("mkey"), "item_state": it.get("state")}
                        if st["paused"] else None,
                        "worker": st.get("worker"), "error": st.get("last_error"), "waiting_on": st.get("waiting_on"),
                        "current": item_view(st["current"]) if st["current"] else None,
                        "queued": [item_view(i) for i in st["queued"]],
                        "recent": [item_view(i) for i in (st.get("history") or [])[:5]]})
        return {"queues": out}

    @app.get("/api/assistant/read/progress")
    def assistant_read_progress():
        snap = snapshot()
        ms_rows = store.milestones(snap["id"])
        states = ms_states_safe()
        for m in ms_rows:
            st = states.get(m["key"])
            m["eff_status"] = st["status"] if st else m["eff_status"]
            m["stage_now"] = st["stage"] if st else None
            m["stages_landed"] = len(st["landed"]) if st else 0
        act = executor.active_runs() if executor else []
        return {"milestones": [{"milestone": r["mkey"], "title": r["title"], "stage": r["stage"],
                                "latest_record": kst_s(r["at"])} for r in progress_lines(ms_rows, scheds(), act)]}

    @app.get("/api/assistant/read/milestone/{key}")
    def assistant_read_milestone(key: str):
        v = ms.view(key)
        snap = snapshot()
        m = store.milestone(snap["id"], key)
        if v["status"] is None and m is None:
            raise HTTPException(404, f"no milestone {key}")
        stages = [{"stage": x["sid"], "title": (x.get("title") or "")[:80], "landed": bool(x.get("landed"))}
                  for x in store.stages(snap["id"], key)] if m else []
        queued = [{"queue": st["queue"], "name": st["label"], "where": "running" if (st["current"] or {}).get("mkey") == key else "queued"}
                  for st in scheds() or []
                  if (st["current"] or {}).get("mkey") == key or any(i["mkey"] == key for i in st["queued"])]
        return {"milestone": key, "title": m["title"] if m else None, "status": v["status"], "open_stage": v["stage"],
                "landed": v["landed"], "stages": stages, "in_queue": queued,
                "history": [{"at": kst_s(h["at"]), "kind": h["kind"], "stage": h.get("stage"), "commit": h.get("commit"),
                             "status": h.get("status"), "source": h.get("source"), "note": (h.get("note") or "")[:200]}
                            for h in v["history"][:15]]}

    @app.get("/api/assistant/read/run/{run_id}")
    def assistant_read_run(run_id: int):
        lv = live(run_id)
        row = lv.summary() if lv is not None else run_row(run_id)
        evs = list(lv.events) if lv is not None else [json.loads(b) for b in store.events(run_id)]
        keep = ("id", "mkey", "sid", "state", "outcome", "queue", "worker", "model", "billing", "turns", "cost",
                "auto_gate", "started_at", "ended_at")
        return {**{k: (kst_s(v) if k.endswith("_at") and v else v) for k, v in row.items() if k in keep},
                "events_total": len(evs),
                "last_events": [{"at": kst_s(e.get("ts")), "kind": e.get("kind"),
                                 "text": str(e.get("text") or e.get("ask") or e.get("what") or e.get("name") or
                                             e.get("outcome") or "")[:300]} for e in evs[-12:]]}

    @app.get("/api/assistant/read/out_of_queue")
    def assistant_read_left():
        allg = left_all(scheds()) or {}
        return {g: {"count": len(v), "latest": [item_view(i) for i in v[:10]]} for g, v in allg.items()}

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

    @app.post("/api/milestones/{key}/status")
    async def api_milestone_status(key: str, body: dict = Body(...)):
        """The milestone page's status control: the operator sets the work status, and the queues follow it.
        A status that says the milestone is not to be worked on now (LEAVES_QUEUE: paused, and every closed
        one) stops its active run and takes its items out of the queues - removed when paused or abandoned,
        done when closed - without pausing a queue; open, written and branch-only leave the queues as they are.
        Not under /api/ms/: a session's msync token must not reach it."""
        status, note = str(body.get("status") or ""), " ".join(str(body.get("note") or "").split())[:400]
        if status not in STATUSES:
            raise HTTPException(400, f"status must be one of {', '.join(STATUSES)}")
        m = await asyncio.to_thread(lambda: store.milestone(snapshot()["id"], key))
        if m is None:
            raise HTTPException(404, f"no milestone {key}")
        was = (await asyncio.to_thread(ms.view, key))["status"] or m["eff_status"]
        effects: list[str] = []
        run = None
        if status in LEAVES_QUEUE:
            items = [i for i in await asyncio.to_thread(store.queue_items, ("queued", "running"))
                     if i["mkey"] == key] if scheduler is not None else []
            run = executor.active_for(key) if executor else None
            if run is None and any(i["state"] == "running" for i in items):
                raise HTTPException(409, f"{key} is being started by its queue right now; try again in a few seconds")
            if run is not None:
                await command(executor.stop(run))       # its worker offline: 409, and nothing is changed
                effects.append(f"run {run.id} stopped (its session is kept)")
            how = "removed" if status in ("paused", "abandoned") else "done"
            for i in items:
                took = await scheduler.take_out(i["id"], how, f"status set to {status} by the operator"
                                                + (f"; run {run.id} stopped" if run is not None and i["state"] == "running" else ""))
                if took is not None:
                    effects.append(f"queue {i.get('queue', 0)}: the {took['state']} item ({i['scope']}) taken out as {how}")
        if status == was and not effects:
            return {"status": was, "changed": False, "effects": []}
        try:
            v = await asyncio.to_thread(
                ms.apply, key, "closed" if status not in NOT_CLOSED else "status", source="operator", status=status,
                run_id=run.id if run is not None else None, note=note or (f"set on the milestone page (was {was})"))
        except EventError as e:
            raise HTTPException(400, str(e))
        log.info("milestone %s: status %s -> %s by the operator; %s", key, was, status, "; ".join(effects) or "no queue change")
        return {"status": v["status"], "was": was, "changed": True, "effects": effects}

    @app.post("/api/sync")
    def api_sync(force: bool = False):
        if syncer is None:
            raise HTTPException(409, "no syncer in this process")
        now = time.monotonic()
        if now - last_forced[0] < SYNC_COOLDOWN_S:
            raise HTTPException(429, f"one sync per {SYNC_COOLDOWN_S} s")
        last_forced[0] = now
        return syncer.run_once(force=force)

    if publisher is None:
        from ..executor import default_cli_path
        publisher = Publisher(cfg.repo_url, cfg.data_dir, default_cli_path(),
                              busy_runs=lambda: len(executor.active_runs()) if executor else 0)

    if summarizer is None:
        from ..executor import default_cli_path as _cli
        summarizer = WorkSummarizer(store, cfg.data_dir, _cli())

    @app.on_event("startup")
    async def _start_summarizer():
        summarizer.start()

    @app.get("/api/publish/preview")
    async def api_publish_preview():
        """Header icon dialog: what origin holds that main lacks, as rows to tick (reads origin; changes nothing)."""
        v = await asyncio.to_thread(publisher.preview)
        keys = {c.get("mkey") for c in v.get("candidates") or [] if c.get("mkey")}
        if keys:
            def about() -> dict:
                try:
                    rows = {m["key"]: m for m in store.milestones(store.latest()["id"]) if m["key"] in keys}
                    states = ms_states_safe()
                except Exception:
                    return {}
                return {k: {"title": m["title"], "status": (states.get(k) or {}).get("status") or m.get("eff_status")}
                        for k, m in rows.items()}
            known = await asyncio.to_thread(about)
            for c in v["candidates"]:
                c["milestone"] = known.get(c.get("mkey"))
        return v

    @app.post("/api/publish")
    async def api_publish(body: dict = Body(default={})):
        """Confirm: a Claude session merges what was ticked into main and pushes it, with the tag when one is named.
        Body: {"picks": [{"id", "sha"}], "tag": "", "message": ""}; no picks means dev."""
        picks = body.get("picks")
        if picks is not None and (not isinstance(picks, list) or not picks or not all(isinstance(p, dict) for p in picks)):
            raise HTTPException(400, "picks must be a list of {id, sha}, at least one")
        try:
            started = await publisher.start(picks, str(body.get("tag") or ""), str(body.get("message") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            raise HTTPException(502, f"origin을 확인하지 못했습니다: {e}")
        if not started:
            raise HTTPException(409, "a publish is already running")
        return {"ok": True}

    @app.get("/api/publish/status")
    def api_publish_status(since: int = 0):
        return publisher.status(max(0, since))

    @app.post("/api/sync/new")
    def api_sync_new():
        """Header icon: look for newly registered milestones and add them. Add-only."""
        if syncer is None:
            raise HTTPException(409, "no syncer in this process")
        now = time.monotonic()
        if now - last_forced[0] < SYNC_COOLDOWN_S:
            raise HTTPException(429, f"one sync per {SYNC_COOLDOWN_S} s")
        last_forced[0] = now
        return syncer.add_new()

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

    # -- workers (hub.py): each queue's worker process comes to main ---------

    if is_hub:
        async def worker_call(request: Request, fn) -> Response:
            try:
                body = wire.loads(await request.body() or b"{}")
            except ValueError:
                raise HTTPException(400, "the body is not JSON")
            if not isinstance(body, dict):
                raise HTTPException(400, "the body is not an object")
            try:
                out = await fn(request.state.queue, body)
            except Refused as e:
                raise HTTPException(409, str(e))
            except StoreError as e:
                raise HTTPException(503, f"store unavailable: {e}")
            except (KeyError, ValueError, TypeError) as e:
                raise HTTPException(400, f"{type(e).__name__}: {e}")
            return Response(wire.dumps(out or {}), media_type="application/json")

        @app.post("/api/worker/poll")
        async def worker_poll(request: Request):
            return await worker_call(request, executor.poll)

        @app.post("/api/worker/ops")
        async def worker_ops(request: Request):
            return await worker_call(request, executor.apply)

        @app.post("/api/worker/rpc")
        async def worker_rpc(request: Request):
            return await worker_call(request, lambda q, b: executor.rpc(q, str(b.get("m")), b.get("a") or {}))

    if executor is not None:
        @app.on_event("startup")
        async def _recover_runs():
            try:
                await asyncio.to_thread(executor.recover)
            except Exception:
                pass
            # One process (no workers): the queues' flows run here.
            if scheduler is not None and start_sync and not is_hub and hasattr(scheduler, "start"):
                scheduler.start()

        @app.on_event("shutdown")
        async def _stop_runs():
            for task in getattr(scheduler, "tasks", None) or []:
                task.cancel()
            await executor.shutdown()

    if syncer is not None and start_sync:
        @app.on_event("startup")
        def _start_sync():
            app.state.sync_thread, app.state.sync_stop = syncer.start()

        @app.on_event("shutdown")
        def _stop_sync():
            app.state.sync_stop.set()

    return app

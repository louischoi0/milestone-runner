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
from datetime import datetime, timezone
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Config
from ..parser import NOT_CLOSED, STATUSES
from ..store import Store, StoreError
from ..sync import Syncer
from ..executor import ACTIVE_STATES, ALL_STAGES, MODEL_ALIASES, Executor, check_model
from ..scheduler import QueueSet, Scheduler, queue_label
from ..hub import Refused
from .. import wire
from ..overview import overview as overview_of
from ..msstate import EventError, MsState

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


def create_app(cfg: Config, store: Store, syncer: Optional[Syncer] = None, start_sync: bool = True,
               executor: Optional[Executor] = None, scheduler: Optional[Scheduler] = None) -> FastAPI:
    if cfg.api_key is None and not cfg.web_is_loopback:
        raise RuntimeError("RUNNER_API_KEY is required when the web server binds a non-loopback "
                           "address (N5)")
    app = FastAPI(title="Milestone runner", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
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

    EVENT_WORDS = {"stage-landed": "landed {stage}", "stage-started": "started {stage}",
                   "stage-stopped": "stopped {stage}", "paused": "paused", "resumed": "resumed",
                   "opened": "opened", "closed": "closed", "landed": "merged into {ref}",
                   "pushed": "pushed {ref}", "note": "note", "status": "status {status}"}
    PROGRESS_MAX = 20

    def progress_lines(ms: list, qs: Optional[list], act: list) -> list:
        """What has been done so far, one line of plain text per milestone that is in
        progress, queued, or paused: where it is (running or queued in which queue),
        its open stage, how many stages have landed, and its latest step."""
        label = {s["queue"]: s["label"] for s in qs or []}
        where: dict[str, str] = {}                  # mkey -> "running in renoir" | "queued #2 in gogh" | ...
        order: dict[str, int] = {}
        for r in act:                               # sessions open now
            q = getattr(r, "queue", 0)
            where.setdefault(r.mkey, f"running in {label.get(q, 'queue ' + str(q))}")
            order.setdefault(r.mkey, 0)
        for s in qs or []:
            if s["current"]:
                where.setdefault(s["current"]["mkey"], f"running in {s['label']}")
                order.setdefault(s["current"]["mkey"], 0)
            for n, i in enumerate(s["queued"], start=1):
                where.setdefault(i["mkey"], f"queued #{n} in {s['label']}")
                order.setdefault(i["mkey"], 1)
        for m in ms:
            if m["eff_status"] == "paused":
                where.setdefault(m["key"], "paused")
                order.setdefault(m["key"], 2)
        by_key = {m["key"]: m for m in ms}
        keys = sorted((k for k in where if k in by_key), key=lambda k: (order[k], k))[:PROGRESS_MAX]
        out = []
        for k in keys:
            m = by_key[k]
            last = None
            try:
                for e in store.ms_events(k, limit=8):
                    if not str(e.get("kind", "")).startswith("session-"):
                        last = e
                        break
            except (StoreError, AttributeError):
                pass
            parts = [where[k]]
            parts.append(f"stage {m['stage_now']} open" if m.get("stage_now") else "no stage open")
            if m.get("stages_planned"):
                parts.append(f"{m['stages_landed']} of {m['stages_planned']} stages landed")
            if last:
                word = EVENT_WORDS.get(last["kind"], last["kind"]).format(
                    stage=last.get("stage") or "", ref=last.get("ref") or "dev", status=last.get("status") or "")
                parts.append(f"latest: {word.strip()}" + (f" at {last['at'].strftime('%m-%d %H:%M')} UTC" if last.get("at") else ""))
            out.append({"mkey": k, "title": m["title"], "text": " · ".join(parts)})
        return out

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
            "snap": snap, "m": m, "stages": stages, "items": items,
            "problems": [i for i in issues if i["type"] == "parse"], "gaps": gaps,
            "runs": runs, "active": active, "next_stage": nxt, "can_run": executor is not None,
            "state": state, "overview": order_overview(snap["commit"], m["order_path"]),
            "queued": queued, "can_queue": scheduler is not None, "queues": queue_choices(),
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

    @app.post("/m/{key}/queue")
    async def into_queue(key: str, sid: str = Form(..., max_length=32), note: str = Form("", max_length=4000),
                         auto_gate: str = Form("off"), model: str = Form("", max_length=64),
                         billing: str = Form("subscription", max_length=16),
                         queue: str = Form("0", max_length=4)):
        sc = need_scheduler()
        qn = parse_queue(queue)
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
            await sc.enqueue(queue=qn, mkey=key, mid=m["mid"], scope=sid, auto_gate=auto_gate == "on",
                             note=note, model=model, billing=billing)
        except ValueError as e:
            raise HTTPException(409 if "already" in str(e) else 400, str(e))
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

    @app.post("/api/scheduler")
    async def api_scheduler(body: dict = Body(...)):
        """Pause or resume one queue (`queue`, default 0); the others go on."""
        await need_scheduler().set_paused(bool(body.get("paused")), queue=parse_queue(body.get("queue", 0)))
        return {"ok": True}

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

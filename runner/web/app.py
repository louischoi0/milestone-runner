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
from ..store import Store, StoreError, escape, mask_secrets
from ..sync import Syncer
from ..executor import ACTIVE_STATES, ALL_STAGES, MAX_AUTO_CONTINUES, MODEL_ALIASES, Executor, check_model
from ..scheduler import QueueSet, Scheduler, queue_label
from ..hub import Refused
from .. import chat, wire
from ..overview import overview as overview_of
from ..msstate import EventError, MsState
from .. import projects as projects_mod
from ..projects import ExecScope, Scoped, Sites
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
MEMO_MAX_BYTES = 3100  # a memo's stored form (UTF-8, escaped) fits its 3200-byte cell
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
    # Projects (runner/projects.py). From here on `store` and `ms` are the scoped project's: the one the
    # operator chose in the header, or the one the request names. `root_store` is the whole store.
    sites = Sites(cfg, store, syncer, ms_class=MsState)
    app.state.sites = sites
    root_store = store
    store = Scoped(sites, "store")
    ms = Scoped(sites, "ms")

    def syn():
        """The scoped project's syncer; None when it has none."""
        return sites.site().syncer

    if executor is not None:
        executor.ms = ms
        if hasattr(executor, "sites"):
            executor.sites = sites
    for s_ in getattr(scheduler, "schedulers", None) or ([scheduler] if isinstance(scheduler, Scheduler) else []):
        s_.sites = sites
    # With worker processes the executor is the hub (hub.py): it starts no
    # session itself, and the queues' flows run in the workers.
    is_hub = hasattr(executor, "poll")
    if isinstance(scheduler, Scheduler):
        scheduler = QueueSet([scheduler])
    n_queues = len(scheduler) if isinstance(scheduler, QueueSet) else (len(executor.links) if is_hub else 1)
    labels = [queue_label(q, list(cfg.queue_labels)) for q in range(n_queues)]
    if executor is not None and not sites.legacy:
        executor = ExecScope(executor, sites)       # the pages see the scoped project's runs

    def scheds() -> Optional[list]:
        """Every queue's status, queue 0 first (None without a scheduler). A queue and its worker serve
        every project: the items shown are the scoped project's, and `others` says what else the queue
        holds (another project's running or queued items), so a busy queue is not read as free."""
        if scheduler is None:
            return None
        st = scheduler.status()
        qs = st["queues"] if "queues" in st else [st]
        stamp = None if sites.legacy else sites.stamp()
        mine = lambda i: sites.legacy or (i.get("project") or None) == stamp
        for n, s in enumerate(qs):
            s.setdefault("queue", n)
            s.setdefault("label", labels[n] if n < len(labels) else queue_label(n))
            s.setdefault("worker", None)
            s.setdefault("pause", None)
            cur, queued = s.get("current"), s.get("queued") or []
            s["others"] = [{"project": sites.site_for(i.get("project")).key, "mkey": i["mkey"], "state": i["state"]}
                           for i in ([cur] if cur else []) + list(queued) if not mine(i)]
            if s["others"]:
                s["current"] = cur if cur and mine(cur) else None
                s["queued"] = [i for i in queued if mine(i)]
            if not sites.legacy:
                s["history"] = [i for i in s.get("history") or [] if mine(i)]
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
                sites.enter(request.headers.get("x-runner-project"))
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
            # The project this request works on: the one it names (a session's msync), else the operator's.
            sites.enter(request.headers.get("x-runner-project"))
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

    def project_ctx() -> dict:
        """What every page shows of the projects: the header's choice, and the scoped project's repository
        for the pages' links."""
        key = sites.key()
        site = sites.site()
        out = {"project": {"key": key, "name": site.name, "first": site.first},
               "projects": [{"key": s_.key, "name": s_.name} for s_ in sites.sites.values()],
               "projects_on": not sites.legacy, "publishable": site.first}
        try:
            main = sites.main_repo(key)
        except StoreError:
            main = None
        if main is not None and not site.first:
            out["github"] = projects_mod.web_url(main["url"]) or ""
            out["branch"] = main["branch"]
        if not sites.legacy:
            try:        # the header's autopilot switch, next to the project choice
                row = sites.row(key)
                out["ap_bar"] = {"state": row.get("autopilot") or "off", "goal": bool((row.get("goal") or "").strip()),
                                 "ready": bool(assistant_token)}
            except (StoreError, KeyError):
                pass
        return out

    def page(request: Request, name: str, ctx: dict, status_code: int = 200):
        s_ = syn()
        st = s_.state if s_ else None
        ctx = {"sync": st, "attention": attention_list(), **project_ctx(), **ctx}
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    # -- milestones that ask for the operator: the alert on every page ---------
    # Two kinds. `stopped`: a queue item ended failed (its session wrote the `stopped` marker, or its run
    # failed); kept in the store on the milestone (ms_attention) until the operator answers it, while the
    # queue goes on with its next item. `waiting`: a session that is open now and waits for an answer or an
    # approval; read live, it goes when the session goes on.

    def attention_list() -> list[dict]:
        out: list[dict] = []
        try:
            rows = store.ms_attentions()
        except Exception:               # an alert that cannot be read must not take a page down
            log.exception("the alerts could not be read")
            rows = []
        for a in rows:
            q = a.get("queue") or 0
            out.append({"mkey": a["mkey"], "kind": "stopped", "at": a["at"].isoformat(), "at_kst": kst(a["at"]),
                        "reason": a.get("reason") or "", "run": a.get("run_id"), "item": a.get("item"),
                        "queue": q, "label": labels[q] if 0 <= q < len(labels) else str(q)})
        flagged = {a["mkey"] for a in out}
        for r in (executor.active_runs() if executor else []):
            if r.mkey in flagged:
                continue
            pend = pending_of(r)
            idle = (r.state in ("idle", "interrupted") and not getattr(r, "finished_marker", None)
                    and (not getattr(r, "auto_gate", False)
                         or (getattr(r, "auto_continues", 0) or 0) >= MAX_AUTO_CONTINUES))
            if not (pend or r.state == "waiting" or idle):
                continue
            q = getattr(r, "queue", 0) or 0
            why = (f"{len(pend)} tool call{'s' if len(pend) != 1 else ''} held for your approval" if pend
                   else (getattr(r, "outcome", None) or "the session waits for your answer"))
            out.append({"mkey": r.mkey, "kind": "waiting", "at": None, "at_kst": "", "reason": why, "run": r.id,
                        "item": None, "queue": q, "label": labels[q] if 0 <= q < len(labels) else str(q)})
        here = sites.key()
        for a in out:
            a["project"], a["project_name"] = here, sites.site().name
        # Every other project's stored alerts too: the bar is the runner's, and an alert must not hide behind
        # the header's choice. Each carries its project; following it switches the header to that project.
        for key, site in list(sites.sites.items()):
            if key == here:
                continue
            try:
                rows = site.store.ms_attentions()
            except Exception:
                log.exception("the alerts of project %s could not be read", key)
                continue
            for a in rows:
                q = a.get("queue") or 0
                out.append({"mkey": a["mkey"], "kind": "stopped", "at": a["at"].isoformat(), "at_kst": kst(a["at"]),
                            "reason": a.get("reason") or "", "run": a.get("run_id"), "item": a.get("item"),
                            "queue": q, "label": labels[q] if 0 <= q < len(labels) else str(q),
                            "project": key, "project_name": site.name})
        return out

    @app.get("/api/attention")
    def api_attention():
        return {"attention": attention_list()}

    @app.post("/api/attention/{key}/clear")
    async def api_attention_clear(key: str):
        """The operator dismisses a milestone's alert: nothing else changes (its item stays out of the queue)."""
        key = key.strip().upper()
        gone = await asyncio.to_thread(store.ms_attention_clear, key, "dismissed by the operator",
                                       datetime.now(timezone.utc))
        if not gone:
            raise HTTPException(409, f"{key} has no open alert")
        log.info("the alert of %s is dismissed by the operator", key)
        return {"ok": True}

    _report_cache: dict[int, str] = {}

    def last_report(run_id: Optional[int]) -> str:
        """The last thing a run's session wrote to the operator (its report, with what it asks), from the
        stored events; cached once the run has ended."""
        if not run_id:
            return ""
        if run_id in _report_cache:
            return _report_cache[run_id]
        try:
            top = store.max_event_seq(run_id)
            evs = [json.loads(b) for b in store.events(run_id, after_seq=max(-1, top - 120))]
            row = store.run(run_id)
        except Exception:
            log.exception("the report of run %s could not be read", run_id)
            return ""
        text = next((str(e.get("text") or "") for e in reversed(evs)
                     if e.get("kind") == "text" and not e.get("sub") and not e.get("first")
                     and not e.get("heartbeat") and str(e.get("text") or "").strip()), "")
        text = text[:12000]
        if row and row.get("ended_at") is not None:
            if len(_report_cache) > 64:
                _report_cache.clear()
            _report_cache[run_id] = text
        return text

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
            "flagged": {a["mkey"]: a["kind"] for a in attention_list() if a["project"] == sites.key()},
            "chat_models": chat.MODELS, "chat_default": chat.DEFAULT_MODEL,
        })

    # -- W2 milestone ------------------------------------------------------

    _ov_cache: dict[tuple[str, str], Optional[dict]] = {}

    def order_overview(commit: str, path: Optional[str]) -> Optional[dict]:
        """The order's own account of the milestone, read from the mirror at
        the snapshot's commit (cached per commit and path)."""
        mirror = getattr(syn(), "mirror", None)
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

    _lt_cache: dict[tuple[str, str], dict] = {}

    def line_times(commit: str, path: Optional[str]) -> dict:
        """Line number -> when that line of the file was last changed (git blame at the snapshot's commit),
        cached per commit and path. {} when it cannot be read."""
        mirror = getattr(syn(), "mirror", None)
        if not path or mirror is None or not hasattr(mirror, "line_times"):
            return {}
        k = (commit, path)
        if k not in _lt_cache:
            if len(_lt_cache) > 256:
                _lt_cache.clear()
            try:
                _lt_cache[k] = mirror.line_times(commit, path)
            except Exception:
                log.exception("line times of %s failed", path)
                _lt_cache[k] = {}
        return _lt_cache[k]

    def work_view(key: str, snap: dict, m: dict) -> dict:
        mirror = getattr(syn(), "mirror", None)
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
        # The times beside the tags (KST on the page): a stage's landed and started, the milestone's opened,
        # landed and closed are the store's records; an item's is its row's last change in the work order.
        try:
            stamps = store.ms_stamps(key)
        except Exception:
            log.exception("the step times of %s could not be read", key)
            stamps = {"opened": None, "landed": None, "closed": None, "stages": {}}
        for st_ in stages:
            t = stamps["stages"].get(st_["sid"]) or {}
            st_["landed_at"], st_["started_at"] = t.get("landed"), t.get("started")
        times = line_times(snap["commit"], m.get("order_path"))
        for it in items:
            it["at"] = times.get(it.get("line"))
        alert = next((a for a in attention_list() if a["mkey"] == key), None)
        return page(request, "milestone.html", {
            "stamps": stamps, "alert": alert,
            "alert_report": last_report(alert["run"]) if alert and alert["kind"] == "stopped" else "",
            "work": work_view(key, snap, m),
            "snap": snap, "m": m, "stages": stages, "items": items,
            "problems": [i for i in issues if i["type"] == "parse"], "gaps": gaps,
            "runs": runs, "active": active, "next_stage": nxt, "can_run": executor is not None,
            "state": state, "overview": order_overview(snap["commit"], m["order_path"]),
            "queued": queued, "can_queue": scheduler is not None, "queues": queue_choices(),
            "statuses": STATUSES, "leaves_queue": LEAVES_QUEUE,
            "api_billing": bool(executor and executor.apikey and executor.apikey.status()["available"]),
            "memo": store.ms_memo(key),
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

    async def enqueue_job(key: str, sid: str, note: str, auto_gate: bool, model: str, billing: str, qn: int,
                          blocking: bool = False) -> None:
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
            await sc.enqueue(**({"project": sites.stamp()} if not sites.legacy and sites.stamp() else {}),
                             queue=qn, mkey=key, mid=m["mid"], scope=sid, auto_gate=auto_gate,
                             note=note, model=model, billing=billing, blocking=blocking)
        except ValueError as e:
            raise HTTPException(409 if "already" in str(e) else 400, str(e))

    @app.post("/m/{key}/queue")
    async def into_queue(key: str, sid: str = Form(..., max_length=32), note: str = Form("", max_length=4000),
                         auto_gate: str = Form("off"), model: str = Form("", max_length=64),
                         billing: str = Form("subscription", max_length=16),
                         queue: str = Form("0", max_length=4), blocking: str = Form("off")):
        """`blocking` (off unless the form says on): the queue pauses when this item ends asking for the
        operator, instead of going on with its next item."""
        need_scheduler()
        qn = parse_queue(queue)
        await enqueue_job(key, sid, note, auto_gate == "on", model, billing, qn, blocking == "on")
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
        """Change a queued item's model, billing, note, auto gate or blocking in place."""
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
    async def run_stream(request: Request, run_id: int, after: int = -1, tail: int = 0):
        """A run's events as they arrive. `tail` > 0: only the last `tail` events that exist now, then the
        new ones (the board's prompt box shows a session's latest lines, not its whole history)."""
        r = await asyncio.to_thread(run_row, run_id)
        lv = live(run_id)

        async def gen():
            yield ": open\n\n"
            if lv is None:
                bodies = await asyncio.to_thread(store.events, run_id, after)
                for body in (bodies[-tail:] if tail > 0 else bodies):
                    yield f"data: {body}\n\n"
                yield "event: end\ndata: {}\n\n"
                return
            q: asyncio.Queue = asyncio.Queue()
            lv.subscribers.add(q)
            try:
                have = list(lv.events)
                first = have[-tail]["seq"] if 0 < tail < len(have) else -1
                for ev in have:
                    if ev["seq"] > after and ev["seq"] >= first:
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

    def prompt_text(body: dict, required: bool = True) -> str:
        text = str(body.get("text") or "").strip()
        if (required and not text) or len(text) > 20000:
            raise HTTPException(400, "text is required (at most 20000 characters)" if required
                                else "text is at most 20000 characters")
        return text

    @app.post("/api/runs/{run_id}/interrupt")
    async def api_interrupt(run_id: int, body: dict = Body(default={})):
        """Interrupts the running turn. With `text`: "interrupt and say" - the session gets that prompt once
        the interrupted turn has ended."""
        await command(need_executor().interrupt(live_or_409(run_id), prompt_text(body, required=False) or None))
        return {"ok": True}

    # -- the working sessions, by milestone (the prompt box's tabs on the board) --
    # A milestone has one working session at a time, and a handoff gives it a new run: these routes take
    # the milestone's key and reach whichever run is its active one now.

    def pending_of(r) -> list:
        if hasattr(r, "approvals"):
            return [{"id": a.id, "tool": a.tool, "ask": a.ask, "reason": a.reason}
                    for a in r.approvals.values() if a.answer is None]
        return list(getattr(r, "pending", None) or [])

    def sessions_list() -> list[dict]:
        """Every working session open now, across the workers: one per milestone."""
        if executor is None:
            return []
        online = {s["queue"]: s.get("online") for s in scheds() or []}
        out = []
        for r in executor.active_runs():
            q = getattr(r, "queue", 0) or 0
            at = getattr(r, "started_at", None)
            out.append({"mkey": r.mkey, "run": r.id, "sid": getattr(r, "sid", ""), "queue": q,
                        "label": labels[q] if 0 <= q < len(labels) else str(q),
                        "online": bool(online.get(q, True)), "state": r.state,
                        "outcome": getattr(r, "outcome", None), "auto_gate": bool(getattr(r, "auto_gate", False)),
                        "model": getattr(r, "model_used", None) or getattr(r, "model", None),
                        "finished": getattr(r, "finished_marker", None),
                        "started_at": at.isoformat() if hasattr(at, "isoformat") else at,
                        "pending": pending_of(r)})
        out.sort(key=lambda x: (x["queue"], x["mkey"]))
        return out

    def session_of(key: str):
        run = need_executor().active_for(key.strip().upper())
        if run is None or run.state not in ACTIVE_STATES:
            raise HTTPException(409, f"no working session is open on {key.strip().upper()}")
        return run

    async def session_say(key: str, text: str, interrupt: bool):
        """The operator's word to a milestone's working session: read between two tool calls of the running
        turn (nothing is cut), or, with `interrupt`, after that turn is cut."""
        run = session_of(key)
        ex = need_executor()
        await command(ex.interrupt(run, text) if interrupt else ex.send(run, text))
        return run

    @app.get("/api/sessions")
    def api_sessions():
        return {"sessions": sessions_list()}

    @app.post("/api/sessions/{key}/prompt")
    async def api_session_prompt(key: str, body: dict = Body(...)):
        """A prompt straight to the milestone's working session. `interrupt`: cut the running turn first."""
        run = await session_say(key, prompt_text(body), bool(body.get("interrupt")))
        return {"ok": True, "run": run.id}

    @app.post("/api/sessions/{key}/interrupt")
    async def api_session_interrupt(key: str):
        run = session_of(key)
        await command(need_executor().interrupt(run))
        return {"ok": True, "run": run.id}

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
        run = await resume_run(run_id, body)
        return {"ok": True, "run": run.id}

    async def resume_run(run_id: int, body: dict):
        """Resumes an ended run's session as a new run on the worker that ran it."""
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
        return run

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

    def acts_json(acts: list) -> str:
        return json.dumps(acts, separators=(",", ":"), ensure_ascii=False)     # Korean: 3 bytes a letter, not 6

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
                "default": chat.DEFAULT_MODEL,
                "busy": any(m["state"] in ("pending", "working") and m["role"] != "autopilot" for m in msgs),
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
        if any(m["state"] in ("pending", "working") and m["role"] != "autopilot"
               for m in await asyncio.to_thread(store.chat_messages)):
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
                              bool(a.get("auto_gate", False)), a.get("model", ""), "subscription", qn,
                              bool(a.get("blocking", False)))
            return f"{a['mkey'].upper()} is queued in queue {qn}"
        if kind == "queue_edit":
            ch = {k: a[k] for k in Scheduler.EDITABLE if k in a}
            await need_scheduler().edit(a["item"], ch)
            return f"item {a['item']} changed: {', '.join(ch)}"
        if kind == "attention_clear":
            key = a["mkey"].upper()
            if not await asyncio.to_thread(store.ms_attention_clear, key, "dismissed (assistant, operator's Confirm)",
                                           datetime.now(timezone.utc)):
                raise HTTPException(409, f"{key} has no open alert")
            return f"the alert of {key} is dismissed"
        if kind == "run_stop":
            await command(need_executor().stop(live_or_409(a["run"])))
            return f"run {a['run']} is stopping"
        if kind == "run_interrupt":
            await command(need_executor().interrupt(live_or_409(a["run"]), a.get("text") or None))
            return f"run {a['run']} was interrupted" + (" and sent the prompt" if a.get("text") else "")
        if kind == "session_prompt":
            run = await session_say(a["mkey"], a["text"], bool(a.get("interrupt")))
            return (f"{run.mkey}'s session (run {run.id}) was "
                    + ("interrupted and sent the prompt" if a.get("interrupt") else "sent the prompt"))
        if kind == "run_auto_gate":
            await command(need_executor().set_auto_gate(live_or_409(a["run"]), a["on"]))
            return f"auto gate {'on' if a['on'] else 'off'} for run {a['run']}"
        if kind == "run_approval":
            need_executor().answer(live_or_409(a["run"]), a["approval"], a["allow"], a.get("note", "")[:1000])
            return f"approval {a['approval']} of run {a['run']} {'allowed' if a['allow'] else 'denied'}"
        if kind == "run_resume":
            run = await resume_run(a["run"], {k: a[k] for k in ("text", "model", "auto_gate") if k in a})
            return f"run {run.id} resumes run {a['run']}"
        if kind == "ms_status":
            r = await set_status(a["mkey"].upper(), a["status"],
                                 ((a.get("note") or f"set to {a['status']}") + " (via the assistant)"))
            return (f"{a['mkey'].upper()} is {r['status']}"
                    + ("; " + "; ".join(r["effects"]) if r.get("effects") else "")
                    + ("" if r.get("changed") else " (it already was)"))
        if kind == "sync_new":
            r = await asyncio.to_thread(sync_new)
            return ("added " + ", ".join(r["added"])) if r.get("added") else (r.get("note") or "no new milestone")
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
                await asyncio.to_thread(store.chat_update, mid, actions=acts_json(acts))
                try:
                    act["result"] = await perform(act["kind"], chat.check_action(act["kind"], act["args"]))
                    act["state"] = "done"
                except HTTPException as e:
                    act["state"], act["result"] = "failed", str(e.detail)
                except (ValueError, KeyError, EventError, RuntimeError) as e:
                    act["state"], act["result"] = "failed", str(e.args[0] if e.args else e)
                act["result"] = (act["result"] or "")[:200]
            await asyncio.to_thread(store.chat_update, mid, actions=acts_json(acts))
        return {"ok": True, "action": act}

    # What the assistant process does with main: take a question, report progress and the answer, read state.

    # The assistant process serves every project: it finds the next question of any project here, and names
    # that project (X-Runner-Project) on every read it makes for it. The conversation's rows are the store's.

    def msg_project(m: dict) -> str:
        return sites.site_for(m.get("project")).key

    def chat_all() -> list[dict]:
        return root_store.chat_messages()

    @app.post("/api/assistant/recover")
    async def assistant_recover():
        """The assistant process starts: an answer it left unfinished is closed with an error."""
        n = 0
        for m in await asyncio.to_thread(chat_all):
            if m["role"] in ("assistant", "autopilot") and m["state"] == "working":
                await asyncio.to_thread(root_store.chat_update, m["id"], state="error",
                                        text=(m["text"] + "\n\n" if m["text"] else "") +
                                        "(the assistant restarted before it finished; ask again)")
                n += 1
        return {"ok": True, "closed": n}

    def history_of(msgs: list[dict], before: int, project: str) -> list[dict]:
        hist = [{"role": m["role"], "text": m["text"]} for m in msgs
                if m["id"] < before and m["state"] == "done" and m["text"].strip() and msg_project(m) == project]
        hist = hist[-chat.HISTORY_MAX_MSGS:]
        while len(hist) > 1 and sum(len(h["text"]) for h in hist) > chat.HISTORY_MAX_CHARS:
            hist.pop(0)
        return hist

    def autopilot_due() -> Optional[dict]:
        """The project whose autopilot is on and whose next tick is due (the longest waiting first)."""
        if sites.legacy:
            return None
        t = datetime.now(timezone.utc)
        due = []
        for r in root_store.project_rows():
            if r.get("autopilot") != "on" or r["key"] not in sites.sites or not (r.get("goal") or "").strip():
                continue
            last = r.get("ap_tick_at")
            every = max(projects_mod.AP_EVERY_MIN_S, int(r.get("ap_every") or projects_mod.AP_EVERY_DEFAULT_S))
            if last is None or (t - last).total_seconds() >= every:
                due.append((last or _EPOCH, r))
        return min(due, key=lambda x: x[0])[1] if due else None

    @app.post("/api/assistant/next")
    async def assistant_next():
        msgs = await asyncio.to_thread(chat_all)
        pend = next((m for m in msgs if m["role"] == "assistant" and m["state"] == "pending"), None)
        if pend is not None:
            key = msg_project(pend)
            await asyncio.to_thread(root_store.chat_update, pend["id"], state="working")
            with sites.scope(key):
                info = await asyncio.to_thread(project_info, key)
            return {"id": str(pend["id"]), "kind": "question", "project": key, "info": info,
                    "model": pend.get("model") or chat.DEFAULT_MODEL, "history": history_of(msgs, pend["id"], key)}
        row = await asyncio.to_thread(autopilot_due)
        if row is None:
            return {}
        key, t = row["key"], datetime.now(timezone.utc)
        await asyncio.to_thread(sites.autopilot_set, key, tick_at=t)
        aid = new_chat_id()
        model = row.get("ap_model") or chat.DEFAULT_MODEL
        with sites.scope(key):
            await asyncio.to_thread(store.chat_insert, {"id": aid, "role": "autopilot", "text": "", "model": model,
                                                        "state": "working", "created_at": t})
            info = await asyncio.to_thread(project_info, key)
        hist = [h for h in history_of(msgs, aid, key)]
        ticks = [h for h in hist if h["role"] == "autopilot"][-chat.AUTOPILOT_HISTORY:]
        said = [h for h in hist if h["role"] != "autopilot"][-6:]
        cur = await asyncio.to_thread(sites.active_goal, key)
        return {"id": str(aid), "kind": "autopilot", "project": key, "info": info, "model": model,
                "goal": cur["text"] if cur else (row.get("goal") or ""), "goal_id": str(cur["id"]) if cur else None,
                "history": said + ticks}

    async def own_msg(mid: int, states: tuple) -> Optional[dict]:
        m = await asyncio.to_thread(root_store.chat_get, mid)
        return m if m is not None and m["state"] in states else None

    @app.post("/api/assistant/{mid}/progress")
    async def assistant_progress(mid: int, body: dict = Body(...)):
        m = await own_msg(mid, ("working",))
        if m is None:
            return {"ok": False}                    # cleared meanwhile, or already closed
        await asyncio.to_thread(root_store.chat_update, mid, text=str(body.get("text", ""))[:20000])
        return {"ok": True}

    def autopilot_refusal(kind: str, a: dict) -> Optional[str]:
        """Why the autopilot may not do this action now (None: it may)."""
        if kind not in chat.AUTOPILOT_ACTIONS:
            return f"{kind} is the operator's; the autopilot does not do it"
        if kind == "ms_event" and a.get("kind") != "note":
            return "the autopilot records notes only; a milestone's status is the operator's"
        mkey = (a.get("mkey") or "").upper()
        if kind == "queue_requeue":
            it = store.queue_item(a["item"])
            if it is None:
                return "no such item in this project"
            mkey = it["mkey"]
        if kind in ("queue_add", "queue_requeue") and mkey:
            al = store.ms_attention(mkey)
            if al is not None and al.get("cleared_at") is None:
                return f"{mkey} asks for the operator (its alert is open): it is the operator's to answer"
        if kind == "queue_add":
            q = parse_queue(a["queue"])
            if any(st["queue"] == q and st["paused"] for st in scheds() or []):
                return f"queue {q} is paused: resuming it is the operator's"
        return None

    def autopilot_gate(key: str) -> bool:
        """Whether the autopilot queues work with auto gate on: the operator's choice on the board (on unless
        switched off)."""
        try:
            return (root_store.setting(f"ap_gate:{key}") or "on") == "on"
        except (StoreError, AttributeError):
            return True

    @app.post("/api/assistant/{mid}/act")
    async def assistant_act(mid: int, body: dict = Body(...)):
        """The autopilot does one action itself, in its tick (`mid`), for the tick's project."""
        m = await own_msg(mid, ("working",))
        if m is None or m["role"] != "autopilot":
            raise HTTPException(409, "no autopilot tick is running with that id")
        key = msg_project(m)
        if sites.row(key).get("autopilot") != "on":
            raise HTTPException(409, "the autopilot was switched off")
        kind = str(body.get("kind", ""))
        try:
            a = chat.check_action(kind, body.get("args") or {})
        except ValueError as e:
            raise HTTPException(400, str(e))
        with sites.scope(key):
            why = await asyncio.to_thread(autopilot_refusal, kind, a)
            if kind == "queue_add":
                a["auto_gate"] = autopilot_gate(key)     # the operator's choice, not the model's
                a["blocking"] = False
            entry = {"n": 0, "kind": kind, "args": a, "reason": str(body.get("reason", ""))[:300],
                     "label": chat.describe_action(kind, a), "state": "refused", "result": why}
            if why is None:
                try:
                    async with action_lock:
                        entry["result"] = await perform(kind, a)
                    entry["state"] = "done"
                except HTTPException as e:
                    entry["state"], entry["result"] = "failed", str(e.detail)
                except (ValueError, KeyError, EventError, RuntimeError) as e:
                    entry["state"], entry["result"] = "failed", str(e.args[0] if e.args else e)
        entry["result"] = (entry["result"] or "")[:200]
        cur = await asyncio.to_thread(root_store.chat_get, mid)
        acts = json.loads(cur["actions"]) if cur and cur.get("actions") else []
        entry["n"] = len(acts)
        acts.append(entry)
        while len(escape(acts_json(acts)).encode()) > 1300 and len(acts) > 1:
            acts.pop(0)                                 # the latest are kept; the report says the rest
        await asyncio.to_thread(root_store.chat_update, mid, actions=acts_json(acts))
        log.info("autopilot %s: %s -> %s: %s", key, entry["label"], entry["state"], entry["result"])
        return {"ok": entry["state"] == "done", "state": entry["state"], "result": entry["result"]}

    @app.post("/api/assistant/{mid}/goal")
    async def assistant_goal(mid: int, body: dict = Body(...)):
        """The autopilot says the goal is reached (or cannot be without the operator): it stops."""
        m = await own_msg(mid, ("working",))
        if m is None or m["role"] != "autopilot":
            raise HTTPException(409, "no autopilot tick is running with that id")
        why = " ".join(str(body.get("why", "")).split())[:900] or "goal reached"
        reached = chat.as_bool(body.get("reached", True))
        try:
            gid = int(body["goal"]) if body.get("goal") not in (None, "") else None
        except (TypeError, ValueError):
            gid = None
        key = msg_project(m)
        nxt = await asyncio.to_thread(sites.goal_reached, key, why, gid, reached)
        log.info("autopilot %s: goal %s: %s", key, "reached" if reached else "needs the operator", why)
        if not reached:
            return {"ok": True, "next": None, "stopped": True}
        return {"ok": True, "next": nxt["text"] if nxt else None, "stopped": nxt is None}

    def autopilot_view(key: Optional[str] = None) -> dict:
        key = key or sites.key()
        row = sites.row(key)
        gs = sites.goals(key) if not sites.legacy else []
        cur = next((g for g in gs if g["state"] == "open"), None)
        return {"project": key, "state": row.get("autopilot") or "off", "goal": row.get("goal") or "",
                "goal_id": str(cur["id"]) if cur else None,
                "goals_open": sum(1 for g in gs if g["state"] == "open"),
                "goals_done": sum(1 for g in gs if g["state"] == "done"),
                "model": row.get("ap_model") or chat.DEFAULT_MODEL,
                "every": int(row.get("ap_every") or projects_mod.AP_EVERY_DEFAULT_S),
                "gate": autopilot_gate(key), "note": row.get("ap_note") or "",
                "last_tick": kst(row["ap_tick_at"], "%m-%d %H:%M:%S") if row.get("ap_tick_at") else "",
                "skills": len(sites.catalog(key)) if not sites.legacy else 0,
                "assistant": bool(assistant_token), "available": not sites.legacy}

    @app.get("/api/autopilot")
    def api_autopilot():
        try:
            return autopilot_view()
        except StoreError as e:
            raise refuse(e)

    @app.post("/api/autopilot")
    def api_autopilot_set(body: dict = Body(...)):
        """The operator's settings of the scoped project's autopilot; state on starts a tick at once."""
        with_projects()
        key = sites.key()
        f: dict = {}
        goal_text = str(body["goal"]) if "goal" in body else None
        if body.get("model"):
            if body["model"] not in dict(chat.MODELS):
                raise HTTPException(400, f"model is one of {', '.join(k for k, _ in chat.MODELS)}")
            f["model"] = body["model"]
        if "every" in body:
            f["every"] = body["every"]
        if "state" in body:
            if body["state"] not in ("on", "off"):
                raise HTTPException(400, "state is on or off")
            f["state"] = body["state"]
        try:
            if "gate" in body:
                root_store.setting_put(f"ap_gate:{key}", "on" if chat.as_bool(body["gate"]) else "off",
                                       datetime.now(timezone.utc))
            if goal_text is not None and goal_text.strip():
                # an older client's single goal: it names the goal worked on now (or the first one)
                cur = sites.active_goal(key)
                if cur is None:
                    sites.goal_add(key, goal_text)
                elif cur["text"] != goal_text.strip():
                    sites.goal_edit(cur["id"], text=goal_text)
            if f.get("state") == "on":
                if sites.active_goal(key) is None:
                    raise ValueError("the autopilot needs a goal: add one on the Goals page")
                if not assistant_token:
                    raise ValueError("the assistant is not set up (RUNNER_ASSISTANT_TOKEN): no session can run the autopilot")
                f["tick_at"] = None             # the first tick is due at once
                f["note"] = None
            sites.autopilot_set(key, **f)
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)
        log.info("autopilot %s: %s", key, ", ".join(f"{k}={str(v)[:40]}" for k, v in f.items()))
        return {"ok": True, "autopilot": autopilot_view(key)}

    @app.post("/api/assistant/{mid}/done")
    async def assistant_done(mid: int, body: dict = Body(...)):
        m = await own_msg(mid, ("working", "pending"))
        if m is None:
            return {"ok": False}
        if m["role"] == "autopilot":
            text = str(body.get("text", "")).strip()
            err = body.get("error")
            note = (f"Error: {err}" if err else text)[:900] or "(no report)"
            await asyncio.to_thread(root_store.chat_update, mid, text=(text + (f"\n\nError: {err}" if err else ""))
                                    or "(no report)", state="error" if err else "done")
            key = msg_project(m)
            if sites.row(key).get("autopilot") == "on":
                await asyncio.to_thread(sites.autopilot_set, key, note=note)
            return {"ok": True}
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
        raw = acts_json(acts)
        while len(escape(raw).encode()) > 1300 and acts:      # the column holds 1400 bytes, escaped
            lost = acts.pop()
            text += f"\n\n(a proposal was dropped, too long to keep with this answer: {lost['label'][:80]})"
            raw = acts_json(acts)
        await asyncio.to_thread(root_store.chat_update, mid, text=text or ("(no answer)" if not err else ""),
                                state="error" if err else "done", actions=raw if acts else None)
        if err:
            await asyncio.to_thread(root_store.chat_update, mid, text=(text + "\n\n" if text else "") + f"Error: {err}"[:900])
        return {"ok": True}

    def kst_s(v):
        return (kst(v, "%m-%d %H:%M:%S") + " KST") if v else None

    def item_view(i: dict) -> dict:
        return {k: i.get(k) for k in ("id", "mkey", "scope", "state", "model", "billing", "auto_gate", "blocking",
                                      "run_id", "resume_of", "outcome")} | {"ended": kst_s(i.get("ended_at"))}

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
                        "worker": st.get("worker"), "worker_checked": kst_s(st.get("last_tick")),
                        "error": st.get("last_error"), "waiting_on": st.get("waiting_on"),
                        "current": item_view(st["current"]) if st["current"] else None,
                        "queued": [item_view(i) for i in st["queued"]],
                        "other_projects": st.get("others") or [],
                        "recent": [item_view(i) for i in (st.get("history") or [])[:5]]})
        return {"queues": out, "needs_operator": [
            {"milestone": a["mkey"], "kind": a["kind"], "since": (a["at_kst"] + " KST") if a["at_kst"] else None,
             "reason": a["reason"][:400], "run": a["run"], "item": a["item"], "queue": a["queue"]}
            for a in attention_list() if a["project"] == sites.key()]}

    @app.get("/api/assistant/read/board")
    def assistant_read_board():
        """Every milestone of the project: status, stages landed of planned, open items, where it is queued."""
        snap = snapshot()
        states = ms_states_safe()
        where: dict[str, str] = {}
        for st in scheds() or []:
            if st["current"]:
                where[st["current"]["mkey"]] = f"running in queue {st['queue']}"
            for i in st["queued"]:
                where.setdefault(i["mkey"], f"queued in queue {st['queue']}")
        out = []
        for m in store.milestones(snap["id"]):
            st = states.get(m["key"])
            out.append({"milestone": m["key"], "title": (m["title"] or "")[:100],
                        "status": st["status"] if st else m["eff_status"],
                        "stage": st["stage"] if st else None,
                        "stages": f"{len(st['landed']) if st else m['stages_landed']} of {m['stages_planned']} landed",
                        "open_items": m["open_items"], "order": m.get("order_path"), "queue": where.get(m["key"])})
        return {"commit": snap["commit"], "milestones": out}

    def project_info(key: Optional[str] = None) -> dict:
        """The project as its orchestration session is told of it."""
        key = key or sites.key()
        info = {"project": key, "name": sites.site(key).name, "repos": [], "skills": [], "goal": ""}
        if sites.legacy:
            return info
        try:
            d = sites.describe(key)
            info["repos"] = [r for r in ([d["main"]] if d["main"] else []) + d["subs"]]
            info["skills"] = sites.catalog(key)
            gs = [g for g in sites.goals(key) if g["state"] == "open"]
            info["goal"] = gs[0]["text"] if gs else ""
            info["goals_next"] = [g["text"][:300] for g in gs[1:6]]
        except (StoreError, KeyError):
            log.exception("project %s could not be described", key)
        return info

    @app.get("/api/assistant/read/project")
    def assistant_read_project():
        row = sites.row()
        return {**project_info(), "autopilot": row.get("autopilot"), "last_tick": kst_s(row.get("ap_tick_at")),
                "last_note": row.get("ap_note")}

    @app.get("/api/assistant/read/skill/{sid}")
    def assistant_read_skill(sid: int):
        k = own_skill(sid)
        if not k["enabled"]:
            raise HTTPException(404, "the skill is switched off")
        text = sites.skill_text(k)
        if not text:
            raise HTTPException(409, "the skill's file cannot be read now")
        return {"id": k["id"], "name": k["name"], "source": k["source"], "path": k["path"],
                "text": text[:projects_mod.SKILL_MAX_CHARS]}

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
                "auto_gate", "started_at", "ended_at", "pending", "finished_marker", "last_error", "session_id")
        return {**{k: (kst_s(v) if k.endswith("_at") and v else v) for k, v in row.items() if k in keep},
                "events_total": len(evs),
                "last_events": [{"at": kst_s(e.get("ts")), "kind": e.get("kind"),
                                 "text": str(e.get("text") or e.get("ask") or e.get("what") or e.get("name") or
                                             e.get("outcome") or "")[:300]} for e in evs[-12:]]}

    @app.get("/api/assistant/read/sessions")
    def assistant_read_sessions():
        """Every working session open now: its milestone, run, queue and worker, state, what it waits for
        (`pending`: tool calls held for the operator) and its last lines."""
        out = []
        for s in sessions_list():
            lv = live(s["run"])
            evs = [e for e in (list(lv.events) if lv is not None else [])
                   if e.get("kind") in ("text", "operator", "approval", "denied", "error", "failure", "turn-end")
                   and not e.get("heartbeat") and not e.get("first")]
            out.append({**s, "started_at": kst_s(getattr(lv, "started_at", None)),
                        "last_lines": [{"at": kst_s(e.get("ts")), "kind": e.get("kind"),
                                        "text": str(e.get("text") or e.get("ask") or e.get("detail") or
                                                    e.get("reason") or e.get("subtype") or "")[:300]}
                                       for e in evs[-4:]]})
        return {"sessions": out}

    @app.get("/api/assistant/read/out_of_queue")
    def assistant_read_left():
        allg = left_all(scheds()) or {}
        return {g: {"count": len(v), "latest": [item_view(i) for i in v[:10]]} for g, v in allg.items()}

    # -- JSON API ----------------------------------------------------------

    @app.get("/api/status")
    def api_status():
        st = syn().state if syn() else None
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

    @app.post("/api/milestones/{key}/memo")
    async def api_milestone_memo(key: str, body: dict = Body(...)):
        """The operator's memo on a milestone page: replaced whole, '' clears it. Not under /api/ms/: a
        session's msync token must not reach it, and nothing hands it to a session."""
        text = str(body.get("text") or "").replace("\r\n", "\n").strip()
        if len(escape(text).encode()) > MEMO_MAX_BYTES:
            raise HTTPException(400, f"the memo is longer than {MEMO_MAX_BYTES} bytes (UTF-8)")
        if await asyncio.to_thread(lambda: store.milestone(snapshot()["id"], key)) is None:
            raise HTTPException(404, f"no milestone {key}")
        at = datetime.now(timezone.utc)
        text = mask_secrets(text)
        await asyncio.to_thread(store.ms_memo_put, key, text, at)
        return {"text": text, "updated_at": at.isoformat()}

    @app.post("/api/milestones/{key}/status")
    async def api_milestone_status(key: str, body: dict = Body(...)):
        """The milestone page's status control: the operator sets the work status, and the queues follow it.
        A status that says the milestone is not to be worked on now (LEAVES_QUEUE: paused, and every closed
        one) stops its active run and takes its items out of the queues - removed when paused or abandoned,
        done when closed - without pausing a queue; open, written and branch-only leave the queues as they are.
        Not under /api/ms/: a session's msync token must not reach it."""
        return await set_status(key, str(body.get("status") or ""), str(body.get("note") or ""))

    async def set_status(key: str, status: str, note: str) -> dict:
        note = " ".join(note.split())[:400]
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
        if syn() is None:
            raise HTTPException(409, "no syncer in this process")
        now = time.monotonic()
        if now - last_forced[0] < SYNC_COOLDOWN_S:
            raise HTTPException(429, f"one sync per {SYNC_COOLDOWN_S} s")
        last_forced[0] = now
        return syn().run_once(force=force)

    if publisher is None:
        from ..executor import default_cli_path
        publisher = Publisher(cfg.repo_url, cfg.data_dir, default_cli_path(),
                              busy_runs=lambda: len(executor.active_runs()) if executor else 0)

    if summarizer is None:
        from ..executor import default_cli_path as _cli
        # Its loop runs outside a request: it works on the first project's orders.
        summarizer = WorkSummarizer(sites.site(sites.first_key).store, cfg.data_dir, _cli())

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
        return sync_new()

    def sync_new() -> dict:
        if syn() is None:
            raise HTTPException(409, "no syncer in this process")
        now = time.monotonic()
        if now - last_forced[0] < SYNC_COOLDOWN_S:
            raise HTTPException(429, f"one sync per {SYNC_COOLDOWN_S} s")
        last_forced[0] = now
        return syn().add_new()

    # -- projects, their repositories and skills (runner/projects.py) ----------

    def with_projects() -> None:
        if sites.legacy:
            raise HTTPException(409, "this store has no projects")

    def refuse(e: Exception) -> HTTPException:
        if isinstance(e, KeyError):
            return HTTPException(404, str(e.args[0] if e.args else e))
        if isinstance(e, StoreError):
            return HTTPException(503, f"store unavailable: {e}")
        msg = str(e)
        return HTTPException(409 if "already" in msg else 400, msg)

    def own_repo(rid) -> dict:
        """A repository of the scoped project (404 for another project's)."""
        with_projects()
        try:
            r = sites.repo(int(rid))
        except (KeyError, ValueError, TypeError):
            raise HTTPException(404, "no such repository")
        if r["project"] != sites.key():
            raise HTTPException(404, "no such repository")
        return r

    def own_skill(sid) -> dict:
        with_projects()
        try:
            k = sites.skill(int(sid))
        except (KeyError, ValueError, TypeError):
            raise HTTPException(404, "no such skill")
        if k["project"] != sites.key():
            raise HTTPException(404, "no such skill")
        return k

    def skill_view(k: dict) -> dict:
        return {"id": str(k["id"]), "repo": str(k["repo"]), "name": k["name"], "kind": k["kind"],
                "description": k["descr"], "source": k["source"], "path": k["path"], "enabled": bool(k["enabled"]),
                "updated": kst(k["updated_at"], "%Y-%m-%d %H:%M")}

    def repo_view(r: dict, skills: Optional[list] = None) -> dict:
        ks = skills if skills is not None else sites.skills(repo=r["id"])
        return {"id": str(r["id"]), "role": r["role"], "name": r["name"], "url": r["url"],
                "web": projects_mod.web_url(r["url"]), "branch": r["branch"], "local_dir": r.get("local_dir") or "",
                "dir": projects_mod.dir_state(r.get("local_dir")),
                "scan_at": kst(r["scan_at"], "%Y-%m-%d %H:%M:%S") if r.get("scan_at") else "",
                "scan_error": r.get("scan_error") or "",
                "skills": [skill_view(k) for k in ks if k["repo"] == r["id"]]}

    def repos_list() -> list[dict]:
        ks = sites.skills()
        return [repo_view(r, ks) for r in sites.repos()]

    def project_view(row: dict) -> dict:
        return {"key": row["key"], "name": row["name"], "first": row["slot"] == 0,
                "current": row["key"] == sites.current()}

    @app.get("/repos", response_class=HTMLResponse)
    def repos_page(request: Request):
        try:
            snap = store.latest()
            repos = repos_list()
            rows = [project_view(r) for r in sites.rows()]
        except StoreError as e:
            raise HTTPException(503, f"store unavailable: {e}")
        return page(request, "repos.html", {"snap": snap, "repos": repos, "project_rows": rows,
                                            "skill_max": projects_mod.MANUAL_MAX_CHARS})

    def goal_view(g: dict, active_id) -> dict:
        return {"id": str(g["id"]), "text": g["text"], "state": g["state"], "note": g.get("note") or "",
                "active": g["id"] == active_id,
                "created": kst(g["created_at"], "%Y-%m-%d %H:%M"),
                "done": kst(g["done_at"], "%Y-%m-%d %H:%M") if g.get("done_at") else ""}

    def goals_list() -> list[dict]:
        gs = sites.goals()
        cur = next((g["id"] for g in gs if g["state"] == "open"), None)
        return [goal_view(g, cur) for g in gs]

    def own_goal(gid) -> dict:
        with_projects()
        try:
            g = sites.goal(int(gid))
        except (KeyError, ValueError, TypeError):
            raise HTTPException(404, "no such goal")
        if g["project"] != sites.key():
            raise HTTPException(404, "no such goal")
        return g

    @app.get("/goals", response_class=HTMLResponse)
    def goals_page(request: Request):
        with_projects()
        try:
            snap = store.latest()
            goals = goals_list()
        except StoreError as e:
            raise HTTPException(503, f"store unavailable: {e}")
        return page(request, "goals.html", {"snap": snap, "goals": goals, "chat_models": chat.MODELS,
                                            "goal_max": projects_mod.GOAL_MAX_CHARS})

    @app.get("/api/goals")
    def api_goals():
        with_projects()
        try:
            return {"project": sites.key(), "goals": goals_list(), "autopilot": autopilot_view()}
        except StoreError as e:
            raise refuse(e)

    @app.post("/api/goals")
    def api_goal_add(body: dict = Body(...)):
        with_projects()
        try:
            g = sites.goal_add(sites.key(), str(body.get("text", "")), first=chat.as_bool(body.get("first", False)))
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)
        log.info("goal %s added to %s", g["id"], sites.key())
        return {"ok": True, "id": str(g["id"]), "goals": goals_list()}

    @app.post("/api/goals/{gid}")
    def api_goal_edit(gid: int, body: dict = Body(...)):
        g = own_goal(gid)
        try:
            sites.goal_edit(g["id"], text=body.get("text"), state=body.get("state"))
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)
        return {"ok": True, "goals": goals_list()}

    @app.post("/api/goals/{gid}/move")
    def api_goal_move(gid: int, body: dict = Body(...)):
        g = own_goal(gid)
        try:
            sites.goal_move(g["id"], int(body.get("to", 0)))
        except (ValueError, TypeError, KeyError, StoreError) as e:
            raise refuse(e if not isinstance(e, TypeError) else ValueError("to is a position"))
        return {"ok": True, "goals": goals_list()}

    @app.post("/api/goals/{gid}/remove")
    def api_goal_remove(gid: int):
        g = own_goal(gid)
        try:
            sites.goal_remove(g["id"])
        except (KeyError, StoreError) as e:
            raise refuse(e)
        log.info("goal %s removed from %s", g["id"], sites.key())
        return {"ok": True, "goals": goals_list()}

    @app.get("/api/projects")
    def api_projects():
        return {"projects": [project_view(r) for r in sites.rows()], "current": sites.current()}

    @app.post("/api/projects")
    def api_project_create(body: dict = Body(...)):
        with_projects()
        try:
            site = sites.create(str(body.get("key", "")), str(body.get("name", "")), str(body.get("url", "")),
                                str(body.get("branch", "") or "dev"), str(body.get("local_dir", "")))
            main = sites.main_repo(site.key)
            if main is not None and main.get("local_dir"):
                sites.scan(main["id"], fetch=False)
            sites.set_current(site.key)
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)
        return {"ok": True, "key": site.key}

    @app.post("/api/projects/current")
    def api_project_choose(body: dict = Body(...)):
        """The header's choice: which project the pages work on. A setting of the whole runner."""
        try:
            sites.set_current(str(body.get("key", "")))
        except (KeyError, StoreError) as e:
            raise refuse(e)
        return {"ok": True, "key": sites.current()}

    @app.post("/api/projects/{key}")
    def api_project_edit(key: str, body: dict = Body(...)):
        with_projects()
        if key not in sites.sites:
            raise HTTPException(404, "no such project")
        try:
            sites.rename(key, str(body.get("name", "")))
        except (ValueError, StoreError) as e:
            raise refuse(e)
        return {"ok": True}

    @app.get("/api/repos")
    def api_repos():
        try:
            return {"project": sites.key(), "repos": repos_list()}
        except StoreError as e:
            raise refuse(e)

    @app.post("/api/repos")
    def api_repo_add(body: dict = Body(...)):
        with_projects()
        try:
            r = sites.repo_add(str(body.get("url", "")), str(body.get("branch", "")), str(body.get("local_dir", "")))
            scan = sites.scan(r["id"])
            return {"ok": True, "repo": repo_view(sites.repo(r["id"])), "scan": scan}
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)

    @app.post("/api/repos/{rid}")
    def api_repo_edit(rid: int, body: dict = Body(...)):
        r = own_repo(rid)
        try:
            sites.repo_edit(r["id"], {k: str(body[k]) for k in ("url", "branch", "local_dir") if k in body})
            scan = sites.scan(r["id"], fetch=False) if "local_dir" in body else None
            return {"ok": True, "repo": repo_view(sites.repo(r["id"])), "scan": scan}
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)

    @app.post("/api/repos/{rid}/remove")
    def api_repo_remove(rid: int):
        r = own_repo(rid)
        try:
            sites.repo_remove(r["id"])
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)
        return {"ok": True}

    @app.post("/api/repos/{rid}/scan")
    def api_repo_scan(rid: int):
        r = own_repo(rid)
        try:
            scan = sites.scan(r["id"])
            return {"ok": not scan["error"], "scan": scan, "repo": repo_view(sites.repo(r["id"]))}
        except StoreError as e:
            raise refuse(e)

    @app.post("/api/repos/{rid}/skills")
    def api_skill_add(rid: int, body: dict = Body(...)):
        r = own_repo(rid)
        try:
            k = sites.skill_write(r["id"], str(body.get("name", "")), str(body.get("description", "")),
                                  str(body.get("body", "")))
        except (ValueError, KeyError, StoreError, OSError) as e:
            raise refuse(e)
        return {"ok": True, "skill": skill_view(k)}

    @app.get("/api/skills/{sid}")
    def api_skill(sid: int):
        k = own_skill(sid)
        text = sites.skill_text(k)
        _, body = projects_mod.parse_front(text)
        return {**skill_view(k), "text": text[:projects_mod.SKILL_MAX_CHARS], "body": body[:projects_mod.SKILL_MAX_CHARS],
                "readable": bool(text)}

    @app.post("/api/skills/{sid}")
    def api_skill_edit(sid: int, body: dict = Body(...)):
        k = own_skill(sid)
        try:
            if "body" in body or "description" in body:
                _, old = projects_mod.parse_front(sites.skill_text(k))
                k = sites.skill_write(k["repo"], k["name"], str(body.get("description", k["descr"])),
                                      str(body.get("body", old)), sid=k["id"])
            if "enabled" in body:
                sites.skill_enable(k["id"], chat.as_bool(body["enabled"]))
            return {"ok": True, "skill": skill_view(sites.skill(k["id"]))}
        except (ValueError, KeyError, StoreError, OSError) as e:
            raise refuse(e)

    @app.post("/api/skills/{sid}/remove")
    def api_skill_remove(sid: int):
        k = own_skill(sid)
        try:
            sites.skill_remove(k["id"])
        except (ValueError, KeyError, StoreError) as e:
            raise refuse(e)
        return {"ok": True}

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

    if start_sync and (syncer is not None or not sites.legacy):
        @app.on_event("startup")
        def _start_sync():
            sites.start()           # every project's syncer, and the skills scan

        @app.on_event("shutdown")
        def _stop_sync():
            sites.stop()

    return app

"""python -m runner <command>

  schema           create the store's tables (idempotent)
  sync [--force]   fetch origin/dev once; parse and index when it moved
  check            R0 exit: the stored board matches milestones.md row for row
  serve            the main process: web server, the 60 s fetch loop, the
                   work queues and the workers' API. It starts no session.
  worker           one queue's worker: its scheduler flow and its Claude Code
                   sessions (RUNNER_QUEUE; see runner/worker.py). One per
                   queue: queue 0's on the main server, queue 1's on the other.
  assistant        answers the board's input box (runner/assistant.py); it
                   reaches main over HTTP with RUNNER_ASSISTANT_TOKEN.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys

from . import config as config_mod
from .parser import MID, REGISTER_PATH, parse_register
from .repo import Mirror
from .store import Store
from .sync import Syncer

FIELDS = ("mid", "status", "last", "written", "opened", "closed", "landed", "tag", "title")


def cmd_check(cfg, store: Store, mirror: Mirror) -> int:
    """Compares the newest snapshot with the register at the same commit,
    row for row, then renders the board and checks every row is on it."""
    latest = store.latest()
    if latest is None:
        print("FAIL: no snapshot in the store")
        return 1
    head = mirror.fetch()
    sha = latest["commit"]
    if head != sha:
        print(f"note: origin/{cfg.branch} is at {head[:9]}, the snapshot at {sha[:9]}; checking the snapshot's commit")
    text = mirror.show(sha, REGISTER_PATH)
    expected, _ = parse_register(text or "")
    raw_rows = [ln for ln in (text or "").splitlines() if re.match(rf"^\|\s*{MID}\s*\|", ln)]
    stored = {m["key"]: m for m in store.milestones(latest["id"])}
    bad = 0
    if len(raw_rows) != len(expected) or len(expected) != len(stored):
        print(f"FAIL: register rows {len(raw_rows)}, parsed {len(expected)}, stored {len(stored)}")
        bad += 1
    for e in expected:
        s = stored.get(e.key)
        if s is None:
            print(f"FAIL: {e.key} missing from the store")
            bad += 1
            continue
        for f in FIELDS:
            if getattr(e, f) != s[f]:
                print(f"FAIL: {e.key}.{f}: register {getattr(e, f)!r} store {s[f]!r}")
                bad += 1
        if (e.order_path or None) != s["order_path"]:
            print(f"FAIL: {e.key}.order: register {e.order_path!r} store {s['order_path']!r}")
            bad += 1

    # The board itself.
    from fastapi.testclient import TestClient
    from .web.app import create_app
    import dataclasses
    app = create_app(dataclasses.replace(cfg, api_key=None, web_host="127.0.0.1"), store, None, start_sync=False)
    # The register checked is the first project's (RUNNER_REPO_URL): read its board, whichever project the
    # header has chosen.
    html = TestClient(app).get("/", headers={"X-Runner-Project": app.state.sites.first_key}).text
    cards = dict(re.findall(r'data-key="([^"]+)" data-status="([^"]+)"', html))
    for e in expected:
        if cards.get(e.key) != e.status:
            print(f"FAIL: board card {e.key}: {cards.get(e.key)!r}, register {e.status!r}")
            bad += 1
    if len(cards) != len(expected):
        print(f"FAIL: board shows {len(cards)} cards for {len(expected)} register rows")
        bad += 1
    print(f"{'OK' if not bad else 'FAIL'}: {len(expected)} register rows at {sha[:9]}, "
          f"{len(stored)} stored, {len(cards)} board cards, {bad} mismatch(es)")
    return 0 if not bad else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m runner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("schema")
    sp = sub.add_parser("sync")
    sp.add_argument("--force", action="store_true")
    sub.add_parser("check")
    sub.add_parser("serve")
    sub.add_parser("worker")
    sub.add_parser("assistant")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    if args.cmd == "assistant":     # like a worker: main only
        from .assistant import main as assistant_main
        return assistant_main()
    if args.cmd == "worker":        # a worker reaches main only; it has no store and no mirror
        logging.getLogger("httpx").setLevel(logging.WARNING)     # one line per request otherwise
        from .worker import main as worker_main
        return worker_main()

    cfg = config_mod.load()
    store = Store(cfg.store_host, cfg.store_port)
    mirror = Mirror(cfg.mirror_dir, cfg.repo_url, cfg.branch)

    if args.cmd == "schema":
        print("created:", store.ensure_schema() or "nothing (all present)")
        return 0
    for attempt in range(30):          # the store unit may still be starting
        try:
            store.ensure_schema()
            break
        except Exception:
            if attempt == 29:
                raise
            import time
            time.sleep(1)
    if args.cmd == "sync":
        r = Syncer(cfg, store, mirror).run_once(force=args.force)
        print(r)
        return 1 if "error" in r else 0
    if args.cmd == "check":
        return cmd_check(cfg, store, mirror)
    if args.cmd == "serve":
        import uvicorn
        from .web.app import create_app
        from .hub import Hub
        from .scheduler import QueueSet, Scheduler
        hub = Hub(store, queues=cfg.queues, labels=list(cfg.queue_labels))
        queues = QueueSet([Scheduler(store, hub, q, label=cfg.queue_labels[q]) for q in range(cfg.queues)])
        hub.attach(queues)
        missing = [q for q in range(cfg.queues) if q not in cfg.worker_tokens]
        if missing:
            logging.getLogger("runner").warning(
                "no RUNNER_WORKER_TOKEN_<n> for queue(s) %s: no worker can connect for them", missing)
        app = create_app(cfg, store, Syncer(cfg, store, mirror), executor=hub, scheduler=queues)
        server = uvicorn.Server(uvicorn.Config(
            app, host=cfg.web_host, port=cfg.web_port, log_level="info", server_header=False,
            proxy_headers=True, timeout_graceful_shutdown=3, forwarded_allow_ips="127.0.0.1"))
        hub.stopping = lambda: server.should_exit
        server.run()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())

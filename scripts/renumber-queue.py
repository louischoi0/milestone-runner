#!/usr/bin/env python3
"""One-off, 2026-12-02: the queue that was 1 (the other server) becomes 2, and
a new queue 1 is a worker on the main server. Moves the stored rows:
queue_item.queue 1 -> 2, run.worker 1 -> 2, scheduler row id 2 -> 3 (queue 2,
paused: no worker yet), a fresh queue-1 row (running).

  renumber-queue.py            dry run: lists what would change
  renumber-queue.py --apply    writes a backup JSON first, then changes the rows

Run it with main stopped (main holds no cache of these rows once restarted).
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from runner import config, store  # noqa: E402


def main() -> int:
    apply = "--apply" in sys.argv
    cfg = config.load()
    s = store.Store(cfg.store_host, cfg.store_port)
    items = [r for r in s.query("SELECT * FROM queue_item") if r.get("queue") == "1"]
    runs = [r for r in s.query("SELECT id, mkey, state, worker FROM run") if r.get("worker") == "1"]
    sched = s.query("SELECT * FROM scheduler")
    print(f"queue_item queue 1: {[(r['id'], r['mkey'], r['state']) for r in items]}")
    print(f"run worker 1:       {[(r['id'], r['mkey'], r['state']) for r in runs]}")
    print(f"scheduler:          {[(r['id'], r['paused']) for r in sched]}")
    if any(r["id"] == 3 for r in sched):
        print("scheduler row 3 exists: already renumbered or not expected; stopping")
        return 1
    if not apply:
        print("dry run; --apply to change")
        return 0
    out = Path.home() / "bench-runs" / "orchestration" / f"queue-renumber-backup-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.write_text(json.dumps({"queue_item": items, "run": runs, "scheduler": sched}, default=str, indent=1))
    print("backup:", out)
    now = datetime.now(timezone.utc)
    for r in items:
        s.queue_update(r["id"], queue=2)
    for r in runs:
        s.run_update(r["id"], worker=2)
    s.scheduler_set(True, now, queue=2)          # queue 2: no worker until the other server is set up
    s.scheduler_set(False, now, queue=1)         # queue 1: the new worker on this server
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

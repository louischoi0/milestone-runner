#!/usr/bin/env python3
"""Resumes a paused queue when a milestone's run beside the queues has ended as finished, so the queue's next
item starts after it and not next to it. A run started beside a queue (Go ahead, Resume) does not hold that
queue back; this does it for one such run, once.

  resume-queue-after.py --dry-run --queue N --after MKEY     what it sees now; changes nothing
  resume-queue-after.py --wait    --queue N --after MKEY     wait, then resume queue N

Run with the runner's interpreter from the tree of main (.venv/bin/python scripts/resume-queue-after.py ...).

MKEY's runs are read from the store, their live state from main. A run counts as still working while it is
active and has no end marker; a session that printed its end marker and sits idle counts as ended. When MKEY
has had no working run for QUIET polls in a row (a handoff starts the next run within seconds), the newest
run decides:
  ended `closed` or `landed`      queue N is resumed, when it is still paused and runs nothing
  anything else (stopped, failed) queue N is left paused, as a queue is after a failed or stopped item
Nothing else is touched: no run is stopped, no item moved. Gives up after 24 h.
Log: ~/bench-runs/orchestration/resume-queue-after.log (KST).
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
LIVE = HOME / "workspaces" / "orchestration"
CONF = HOME / ".config" / "milestone-runner"
LOG = HOME / "bench-runs" / "orchestration" / "resume-queue-after.log"
BASE = "http://127.0.0.1:8740"
ACTIVE = ("starting", "running", "waiting", "interrupted", "idle")
POLL_S = 30
QUIET = 3
GIVE_UP_S = 24 * 3600
KST = timezone(timedelta(hours=9))

sys.path.insert(0, str(LIVE))


def log(msg):
    line = f"{datetime.now(KST):%Y-%m-%d %H:%M:%S} (KST) {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def key():
    for line in (CONF / "web.env").read_text().splitlines():
        if line.startswith("RUNNER_API_KEY="):
            return line.split("=", 1)[1]
    return ""


def api(path, body=None):
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": key(), "Content-Type": "application/json"},
                                 data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def marker_of(row, live):
    """The end marker of a run, or None: main's live view first, then the stored outcome (`finished: closed`)."""
    m = (live or {}).get("finished_marker")
    if m:
        return m
    out = row.get("outcome") or ""
    return out[len("finished: "):] if out.startswith("finished: ") else None


def look(store, mkey):
    """(working, newest, marker): whether a run of mkey is still working, its newest run, that run's marker."""
    rows = store.runs(mkey, 8)
    if not rows:
        raise RuntimeError(f"no run of {mkey} in the store")
    working, newest, newest_marker = False, rows[0], None
    for n, row in enumerate(rows):
        live = api(f"/api/runs/{row['id']}") if row["state"] in ACTIVE else None
        state = (live or row)["state"]
        marker = marker_of(row, live)
        if n == 0:
            newest = {**row, "state": state, "outcome": (live or row).get("outcome") or row.get("outcome")}
            newest_marker = marker
        if state in ACTIVE and marker is None:
            working = True
    return working, newest, newest_marker


def queue(n):
    qs = {q["queue"]: q for q in api("/api/queue")["queues"]}
    if n not in qs:
        raise RuntimeError(f"no queue {n}; the queues are {sorted(qs)}")
    return qs[n]


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv and sys.argv.index(name) + 1 < len(sys.argv) else default


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    qn, mkey = arg("--queue"), arg("--after")
    if mode not in ("--dry-run", "--wait") or qn is None or not mkey:
        print(__doc__)
        return 64
    qn = int(qn)
    from runner import config
    from runner.store import Store
    cfg = config.load()
    store = Store(cfg.store_host, cfg.store_port)
    working, newest, marker = look(store, mkey)
    q = queue(qn)
    log(f"{mode}: queue {qn} ({'paused' if q['paused'] else 'NOT paused'}, queued {[i['mkey'] for i in q['queued']]}) "
        f"is resumed after {mkey}; its newest run {newest['id']} is {newest['state']}"
        + (f", marker {marker}" if marker else "") + ("; still working" if working else "; not working"))
    if mode == "--dry-run":
        log("dry run: nothing changed")
        return 0
    quiet, t0 = 0, time.time()
    while True:
        if time.time() - t0 > GIVE_UP_S:
            log(f"gave up after 24 h: queue {qn} left as it is")
            return 1
        time.sleep(POLL_S)
        try:
            working, now, marker = look(store, mkey)
        except Exception as e:
            log(f"{mkey}'s runs not read ({type(e).__name__}: {e}); still waiting")
            quiet = 0
            continue
        if now["id"] != newest["id"]:
            log(f"{mkey}: run {newest['id']} followed by run {now['id']}")
        newest = now
        quiet = 0 if working else quiet + 1
        if quiet >= QUIET:
            break
    how = f"run {newest['id']} is {newest['state']}, " + (f"marker {marker}" if marker else f"outcome {newest.get('outcome')!r}")
    if marker not in ("closed", "landed"):
        log(f"{mkey} did not end as finished ({how}): queue {qn} is left paused; resume it by hand")
        return 1
    q = queue(qn)
    if not q["paused"]:
        log(f"{mkey} ended ({how}); queue {qn} is not paused any more: nothing to do")
        return 0
    if q.get("current"):
        log(f"{mkey} ended ({how}); queue {qn} runs {q['current'].get('mkey')}: left as it is")
        return 0
    api("/api/scheduler", {"paused": False, "queue": qn})
    log(f"{mkey} ended ({how}): queue {qn} resumed; queued {[i['mkey'] for i in q['queued']]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

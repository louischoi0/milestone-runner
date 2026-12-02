#!/usr/bin/env python3
"""Deploys the three-queues branch at queue 0's next handoff, so no session is cut mid-work
(the operator's order of 2026-12-02: one session per stage, the per-stage 2-hour handoff, the heartbeat).

  deploy-at-handoff.py --dry-run   what it would wait for; changes nothing
  deploy-at-handoff.py --wait      wait, then deploy

Waits for the run queue 0 runs now to be replaced (its handoff starts a new run), then deploys only when
every running queue (0, 1) has either no run or a run first seen at most FRESH_S ago (a session that has
just started loses little to the restart and resumes); a queue 1 run older than that is waited for to be
replaced too. Then: the tree of main must be clean; fast-forward it; restart main and workers 0 and 1;
check that queues 0 and 1 are online. Otherwise roll back: reset main's tree and restart.
Gives up after 8 h. Log: ~/bench-runs/orchestration/deploy-at-handoff.log (KST).
"""
import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
LIVE = HOME / "workspaces" / "orchestration"
BRANCH = "three-queues"
CONF = HOME / ".config" / "milestone-runner"
LOG = HOME / "bench-runs" / "orchestration" / "deploy-at-handoff.log"
BASE = "http://127.0.0.1:8740"
QUEUES = (0, 1)
WAIT_FOR = 0
GIVE_UP_S = 8 * 3600
FRESH_S = 300
SETTLE_S = 90
KST = timezone(timedelta(hours=9))
UNITS = ("milestone-runner.service", "milestone-runner-worker@0.service", "milestone-runner-worker@1.service")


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


def api(path):
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": key()})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def sh(*cmd, cwd=None, check=True):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def queues():
    return {q["queue"]: q for q in api("/api/queue")["queues"] if q["queue"] in QUEUES}


def runs_now():
    return {n: (q.get("current") or {}).get("run_id") for n, q in queues().items()}


def preconditions():
    dirty = sh("git", "status", "--porcelain", "--untracked-files=no", cwd=LIVE)
    if dirty:
        raise RuntimeError(f"the tree of main is not clean:\n{dirty}")
    prev = sh("git", "rev-parse", "HEAD", cwd=LIVE)
    if subprocess.run(["git", "merge-base", "--is-ancestor", prev, BRANCH], cwd=LIVE).returncode:
        raise RuntimeError(f"main ({prev[:9]}) is not an ancestor of {BRANCH}: not a fast-forward")
    return prev


def healthy(secs=150):
    end = time.time() + secs
    while time.time() < end:
        try:
            if all(q["online"] for q in queues().values()):
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("--dry-run", "--wait"):
        print(__doc__)
        return 64
    start = runs_now()
    prev = preconditions()
    log(f"{mode}: waiting for queue {WAIT_FOR}'s run {start.get(WAIT_FOR)} to hand off; runs now {start}; "
        f"main at {prev[:9]}, {BRANCH} at {sh('git', 'rev-parse', '--short', BRANCH, cwd=LIVE)}")
    if mode == "--dry-run":
        log("dry run: nothing changed")
        return 0
    seen = {r: time.time() for r in start.values() if r}
    first = start.get(WAIT_FOR)
    handed = first is None
    t0 = time.time()
    while True:
        if time.time() - t0 > GIVE_UP_S:
            log("gave up after 8 h: nothing deployed")
            return 1
        time.sleep(20)
        try:
            now = runs_now()
        except Exception as e:
            log(f"main not reachable ({e}); still waiting")
            continue
        for r in now.values():
            if r and r not in seen:
                seen[r] = time.time()
                log(f"run {r} seen: {now}")
        if not handed and now.get(WAIT_FOR) != first:
            handed = True
            log(f"queue {WAIT_FOR}: run {first} replaced by {now.get(WAIT_FOR)}; settling {SETTLE_S} s")
            time.sleep(SETTLE_S)
            continue
        if not handed:
            continue
        old = {q: r for q, r in now.items() if r and time.time() - seen[r] > FRESH_S + SETTLE_S}
        if old:
            continue        # a run mid-work (queue 1's, or queue 0's successor got old): wait for its handoff
        break
    prev = preconditions()
    try:
        log(f"deploying {BRANCH} over {prev[:9]}; runs now {runs_now()}")
        sh("git", "merge", "--ff-only", BRANCH, cwd=LIVE)
        sh("systemctl", "--user", "restart", *UNITS)
        ok = healthy()
        log("healthy: main up, queues 0 and 1 online" if ok else "NOT healthy")
    except Exception as e:
        log(f"deploy failed: {e}")
        ok = False
    if not ok:
        log(f"rolling back to {prev[:9]}")
        sh("git", "reset", "--hard", prev, cwd=LIVE)
        sh("systemctl", "--user", "restart", *UNITS)
        log("rolled back" + ("" if healthy(120) else " (NOT healthy: look at it)"))
        return 1
    log(f"done: main at {sh('git', 'rev-parse', '--short', 'HEAD', cwd=LIVE)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

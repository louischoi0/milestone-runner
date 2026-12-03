#!/usr/bin/env python3
"""Deploys the commit that is checked out on main (this tree) at a queue's next handoff, so no session
is cut mid-work: restarts main and this host's workers when the watched queue's run is replaced or ends.

  deploy-at-handoff.py --dry-run [--queue N] [--rollback SHA]   what it would wait for; changes nothing
  deploy-at-handoff.py --wait    [--queue N] [--rollback SHA]   wait, then deploy

--queue N    the queue whose handoff is waited for (default 0). It may be the other server's queue: its run
             is seen through main. The other server's worker is not restarted from here - it must move to
             the same commit there (git pull, restart its unit), or main refuses it (HTTP 409).
--rollback   the commit the services run now. If the restart does not come up healthy, the tree is put back
             there (the deployed commit is kept as branch deploy-failed-<sha>) and the services restarted.
             Without it a failed deploy is left as it is and said so.

The commit deployed is HEAD at the start; the tree must be clean then and at the deploy, and HEAD unmoved.
Waits for the run the watched queue runs now to be replaced (its handoff starts a new run) or to end, then
deploys only when every queue has either no run or a run first seen at most FRESH_S ago (a session that has
just started loses little to the restart and resumes); a run older than that is waited for to be replaced too.
Healthy: main answers and this host's queues (LOCAL) are online. Gives up after 8 h.

A queue of another host whose worker is not online on the new commit a minute after the deploy is paused,
when it holds work: only a worker's poll is refused for other code, so its flow could still take the queue's
next item with the old code. Its running session is not touched. The watcher then waits (FOLLOW_S) for that
worker to come online on the new commit and resumes the queues it paused itself; after that, resume by hand.
Log: ~/bench-runs/orchestration/deploy-at-handoff.log (KST).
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
CONF = HOME / ".config" / "milestone-runner"
LOG = HOME / "bench-runs" / "orchestration" / "deploy-at-handoff.log"
BASE = "http://127.0.0.1:8740"
LOCAL = (0, 1)                  # the queues whose workers run on this host
GIVE_UP_S = 8 * 3600
FRESH_S = 300
SETTLE_S = 90
FOLLOW_S = 6 * 3600             # how long a paused queue of another host is waited for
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


def api(path, body=None):
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": key(), "Content-Type": "application/json"},
                                 data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def sh(*cmd, cwd=None, check=True):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def queues():
    return {q["queue"]: q for q in api("/api/queue")["queues"]}


def runs_now():
    return {n: (q.get("current") or {}).get("run_id") for n, q in queues().items()}


def head(expect=None):
    """The commit to deploy: HEAD of a clean tree, unmoved since the start."""
    dirty = sh("git", "status", "--porcelain", "--untracked-files=no", cwd=LIVE)
    if dirty:
        raise RuntimeError(f"the tree of main is not clean:\n{dirty}")
    sha = sh("git", "rev-parse", "HEAD", cwd=LIVE)
    if expect and sha != expect:
        raise RuntimeError(f"HEAD moved since the start ({expect[:9]} -> {sha[:9]}): start the watcher again")
    return sha


def healthy(secs=150):
    end = time.time() + secs
    while time.time() < end:
        try:
            qs = queues()
            if all(qs[n]["online"] for n in LOCAL):
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def others():
    """The queues of other hosts, as main sees them after the restart: said, not waited for."""
    try:
        return "; ".join(f"queue {n} {'online' if q['online'] else 'NOT online'}"
                         + (f" ({q['last_error']})" if q.get("last_error") else "")
                         for n, q in sorted(queues().items()) if n not in LOCAL) or "no other queue"
    except Exception as e:
        return f"main not reachable ({e})"


def hold_others():
    """Pauses each queue of another host that is not online on the new commit and holds work; then waits
    for it and resumes what this paused."""
    time.sleep(60)
    try:
        qs = queues()
    except Exception as e:
        log(f"other hosts' queues not read ({e}): pause them by hand until their workers run this commit")
        return
    held = []
    for n, q in sorted(qs.items()):
        if n in LOCAL or q["online"] or q["paused"] or not (q.get("current") or q.get("queued")):
            continue
        api("/api/scheduler", {"paused": True, "queue": n})
        held.append(n)
        log(f"queue {n} paused: its worker is not online on this commit ({q.get('last_error') or 'no poll yet'}); "
            "its running session goes on, its next item waits")
    end = time.time() + FOLLOW_S
    while held and time.time() < end:
        time.sleep(20)
        try:
            qs = queues()
        except Exception:
            continue
        for n in list(held):
            if qs[n]["online"]:
                if qs[n]["paused"]:
                    api("/api/scheduler", {"paused": False, "queue": n})
                held.remove(n)
                log(f"queue {n}: its worker is online on this commit; resumed")
    for n in held:
        log(f"queue {n} is still paused: resume it by hand once its worker runs this commit")


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv and sys.argv.index(name) + 1 < len(sys.argv) else default


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("--dry-run", "--wait"):
        print(__doc__)
        return 64
    watch, back = int(arg("--queue", "0")), arg("--rollback")
    if back:
        back = sh("git", "rev-parse", "--verify", back + "^{commit}", cwd=LIVE)
    start = runs_now()
    if watch not in start:
        raise RuntimeError(f"no queue {watch}; the queues are {sorted(start)}")
    sha = head()
    log(f"{mode}: waiting for queue {watch}'s run {start.get(watch)} to hand off or end; runs now {start}; "
        f"deploying {sha[:9]}" + (f", rollback to {back[:9]}" if back else ", no rollback"))
    if mode == "--dry-run":
        log("dry run: nothing changed")
        return 0
    seen = {r: time.time() for r in start.values() if r}
    first = start.get(watch)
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
        if not handed and now.get(watch) != first:
            handed = True
            log(f"queue {watch}: run {first} replaced by {now.get(watch)}; settling {SETTLE_S} s")
            time.sleep(SETTLE_S)
            continue
        if not handed:
            continue
        old = {q: r for q, r in now.items() if r and time.time() - seen[r] > FRESH_S + SETTLE_S}
        if old:
            continue        # a run mid-work (another queue's, or the successor got old): wait for its handoff
        break
    try:
        head(sha)
        log(f"deploying {sha[:9]}; runs now {runs_now()}")
        sh("systemctl", "--user", "restart", *UNITS)
        ok = healthy()
        log(f"healthy: main up, queues {LOCAL} online; {others()}" if ok else "NOT healthy")
    except Exception as e:
        log(f"deploy failed: {e}")
        ok = False
    if not ok:
        if not back:
            log("no rollback commit was given: left as it is (look at it)")
            return 1
        log(f"rolling back to {back[:9]}; {sha[:9]} is kept as branch deploy-failed-{sha[:9]}")
        sh("git", "branch", "--force", f"deploy-failed-{sha[:9]}", sha, cwd=LIVE)
        sh("git", "reset", "--hard", back, cwd=LIVE)
        sh("systemctl", "--user", "restart", *UNITS)
        log("rolled back" + ("" if healthy(120) else " (NOT healthy: look at it)"))
        return 1
    log(f"done: main at {sha[:9]}; the workers of other hosts must run {sha[:9]} too")
    hold_others()
    return 0


if __name__ == "__main__":
    sys.exit(main())

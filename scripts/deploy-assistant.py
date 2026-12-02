#!/usr/bin/env python3
"""Deploys the three-queues branch with the assistant once both running queues (0 and 1)
have handed their session off (or have none), so no session is cut mid-work.

  deploy-assistant.py --dry-run   what it would wait for and do; changes nothing
  deploy-assistant.py --wait      wait for the handoffs, then deploy (the operator's order of 2026-12-02)

Waits for the run each of queue 0 and 1 is running now to be replaced (a handoff starts a new run;
a queue with no run counts as done), then 90 s for the new sessions to start, then:
  1. the tree of main (~/workspaces/orchestration) must be clean; fast-forward it to the branch;
  2. RUNNER_ASSISTANT_TOKEN into web.env and assistant.env (0600), if missing (never logged);
  3. the assistant's unit linked, daemon-reload, restart main and workers 0 and 1, start the assistant;
  4. check: the queues online, the assistant answered the board's API. Otherwise roll back:
     reset main's tree to where it was and restart main and the workers.
It gives up without deploying after 6 h. Log: ~/bench-runs/orchestration/deploy-assistant.log (KST).
"""
import json
import secrets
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
UNITS = HOME / ".config" / "systemd" / "user"
LOG = HOME / "bench-runs" / "orchestration" / "deploy-assistant.log"
BASE = "http://127.0.0.1:8740"
QUEUES = (0, 1)
GIVE_UP_S = 6 * 3600
SETTLE_S = 90
KST = timezone(timedelta(hours=9))


def log(msg: str) -> None:
    line = f"{datetime.now(KST):%Y-%m-%d %H:%M:%S} (KST) {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def env_value(name: str) -> str:
    for line in (CONF / "web.env").read_text().splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1]
    return ""


def api(path: str) -> dict:
    req = urllib.request.Request(BASE + path, headers={"X-API-Key": env_value("RUNNER_API_KEY")})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def sh(*cmd, cwd=None, check=True) -> str:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def runs_now() -> dict:
    return {q["queue"]: (q.get("current") or {}).get("run_id") for q in api("/api/queue")["queues"] if q["queue"] in QUEUES}


def preconditions() -> str:
    dirty = sh("git", "status", "--porcelain", "--untracked-files=no", cwd=LIVE)
    if dirty:
        raise RuntimeError(f"the tree of main is not clean:\n{dirty}")
    prev = sh("git", "rev-parse", "HEAD", cwd=LIVE)
    if subprocess.run(["git", "merge-base", "--is-ancestor", prev, BRANCH], cwd=LIVE).returncode:
        raise RuntimeError(f"main ({prev[:9]}) is not an ancestor of {BRANCH}: not a fast-forward")
    return prev


def ensure_token() -> None:
    if len(env_value("RUNNER_ASSISTANT_TOKEN")) >= 24 and (CONF / "assistant.env").exists():
        return
    tok = env_value("RUNNER_ASSISTANT_TOKEN") or secrets.token_hex(24)
    web = CONF / "web.env"
    if not env_value("RUNNER_ASSISTANT_TOKEN"):
        text = web.read_text()
        web.write_text(text + ("" if text.endswith("\n") else "\n") + f"RUNNER_ASSISTANT_TOKEN={tok}\n")
        web.chmod(0o600)
    ae = CONF / "assistant.env"
    ae.write_text(f"RUNNER_ASSISTANT_TOKEN={tok}\n")
    ae.chmod(0o600)


def healthy(want_assistant: bool) -> bool:
    try:
        qs = api("/api/queue")["queues"]
        if not all(q["online"] for q in qs if q["queue"] in QUEUES):
            return False
        return (not want_assistant) or bool(api("/api/chat")["assistant"])
    except Exception:
        return False


def wait_healthy(want_assistant: bool, secs: int = 120) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if healthy(want_assistant):
            return True
        time.sleep(3)
    return False


def deploy(prev: str) -> bool:
    log(f"deploying {BRANCH} over {prev[:9]}")
    sh("git", "merge", "--ff-only", BRANCH, cwd=LIVE)
    ensure_token()
    link = UNITS / "milestone-runner-assistant.service"
    if not link.exists():
        link.symlink_to(LIVE / "deploy" / "systemd" / "milestone-runner-assistant.service")
    sh("systemctl", "--user", "daemon-reload")
    sh("systemctl", "--user", "restart", "milestone-runner.service", "milestone-runner-worker@0.service",
       "milestone-runner-worker@1.service")
    sh("systemctl", "--user", "enable", "--now", "milestone-runner-assistant.service")
    ok = wait_healthy(True, 150)
    log("healthy: main up, queues 0 and 1 online, the assistant set up" if ok else "NOT healthy")
    return ok


def rollback(prev: str) -> None:
    log(f"rolling back to {prev[:9]}")
    sh("systemctl", "--user", "stop", "milestone-runner-assistant.service", check=False)
    sh("git", "reset", "--hard", prev, cwd=LIVE)
    sh("systemctl", "--user", "daemon-reload")
    sh("systemctl", "--user", "restart", "milestone-runner.service", "milestone-runner-worker@0.service",
       "milestone-runner-worker@1.service")
    log("rolled back; main and the workers restarted" + ("" if wait_healthy(False, 120) else " (NOT healthy: look at it)"))


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("--dry-run", "--wait"):
        print(__doc__)
        return 64
    start = runs_now()
    prev = preconditions()
    log(f"{mode}: waiting for queue(s) to hand off: {start} (None = no run); main at {prev[:9]}, branch {BRANCH} at "
        f"{sh('git', 'rev-parse', '--short', BRANCH, cwd=LIVE)}")
    if mode == "--dry-run":
        log("dry run: nothing changed")
        return 0
    done = {q for q, r in start.items() if r is None}
    t0 = time.time()
    while done != set(QUEUES):
        if time.time() - t0 > GIVE_UP_S:
            log("gave up after 6 h without both handoffs: nothing deployed")
            return 1
        time.sleep(20)
        try:
            now = runs_now()
        except Exception as e:
            log(f"main not reachable ({e}); still waiting")
            continue
        for q, r in start.items():
            if q not in done and now.get(q) != r:
                done.add(q)
                log(f"queue {q}: run {r} replaced by {now.get(q)}")
    log(f"both queues have handed off; settling {SETTLE_S} s")
    time.sleep(SETTLE_S)
    prev = preconditions()
    try:
        ok = deploy(prev)
    except Exception as e:
        log(f"deploy failed: {e}")
        ok = False
    if not ok:
        rollback(prev)
        return 1
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Fetch → parse → index. A change to origin/dev triggers a re-parse;
nothing else does (§3.1)."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .config import Config
from .parser import parse_all
from .repo import Mirror
from .store import Store

log = logging.getLogger("runner.sync")


@dataclass
class SyncState:
    last_fetch_at: Optional[datetime] = None
    last_commit: Optional[str] = None
    last_snap: Optional[int] = None
    last_error: Optional[str] = None
    last_parse_ms: Optional[int] = None
    fetches: int = 0
    parses: int = 0
    changed: threading.Event = field(default_factory=threading.Event)


class Syncer:
    def __init__(self, cfg: Config, store: Store, mirror: Optional[Mirror] = None):
        self.cfg = cfg
        self.store = store
        self.mirror = mirror or Mirror(cfg.mirror_dir, cfg.repo_url, cfg.branch)
        self.state = SyncState()
        self._lock = threading.Lock()

    def run_once(self, force: bool = False) -> dict:
        """One fetch; a parse and a new snapshot only when origin/dev moved
        (or `force`). Returns what happened."""
        with self._lock:
            st = self.state
            try:
                sha = self.mirror.fetch()
                st.fetches += 1
                st.last_fetch_at = datetime.now(timezone.utc)
                latest = self.store.latest()
                if latest and latest["commit"] == sha and not force:
                    st.last_commit, st.last_snap, st.last_error = sha, latest["id"], None
                    self._seed()
                    return {"changed": False, "commit": sha, "snap": latest["id"]}
                t0 = time.monotonic()
                snap = parse_all(sha, self.mirror.reader(sha))
                ms = int((time.monotonic() - t0) * 1000)
                sid = self.store.write_snapshot(snap, duration_ms=ms)
                self.store.prune(self.cfg.keep_snapshots)

                self._seed()
                st.parses += 1
                st.last_commit, st.last_snap, st.last_parse_ms, st.last_error = sha, sid, ms, None
                st.changed.set()
                log.info("snapshot %d at %s: %d milestones, %d problems", sid, sha[:9],
                         len(snap.milestones), len(snap.all_problems()))
                return {"changed": True, "commit": sha, "snap": sid, "parse_ms": ms}
            except Exception as e:  # shown on the page, not hidden
                st.last_error = f"{type(e).__name__}: {e}"
                log.exception("sync failed")
                return {"changed": False, "error": st.last_error}

    def add_new(self) -> dict:
        """Fetch origin/<branch> and add the milestones the register lists that
        the latest snapshot lacks. Add-only: no milestone, stage, item or status
        already indexed is re-read, changed or removed, and no snapshot is made."""
        with self._lock:
            st = self.state
            try:
                sha = self.mirror.fetch()
                st.fetches += 1
                st.last_fetch_at = datetime.now(timezone.utc)
                latest = self.store.latest()
                if latest is None:
                    st.last_error = None
                    return {"added": [], "commit": sha, "note": "no snapshot yet; the regular sync makes the first"}
                have = {m["key"] for m in self.store.milestones(latest["id"])}
                t0 = time.monotonic()
                snap = parse_all(sha, self.mirror.reader(sha))
                new = [m for m in snap.milestones if m.key not in have]
                added = []
                if new:
                    self.store.add_milestones(latest["id"], new)
                    added = [m.key for m in new]
                    self._seed()
                    log.info("added %d new milestone(s) to snapshot %d: %s", len(added), latest["id"],
                             ", ".join(added))
                st.last_commit, st.last_error = sha, None
                return {"added": added, "commit": sha, "snap": latest["id"],
                        "parse_ms": int((time.monotonic() - t0) * 1000)}
            except Exception as e:
                st.last_error = f"{type(e).__name__}: {e}"
                log.exception("add-only sync failed")
                return {"added": [], "error": st.last_error}

    def _seed(self) -> None:
        """Work status lives in the store: a milestone gets its state from the
        md once, when it is first seen, and never again after."""
        from .msstate import MsState
        n = MsState(self.store).seed_latest()
        if n:
            log.info("seeded the work status of %d milestone(s) from the md", n)

    def loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.run_once()
            stop.wait(self.cfg.fetch_interval_s)

    def start(self) -> tuple[threading.Thread, threading.Event]:
        stop = threading.Event()
        t = threading.Thread(target=self.loop, args=(stop,), name="repo-sync", daemon=True)
        t.start()
        return t, stop

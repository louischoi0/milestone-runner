"""Milestone work status and history, kept in the kdbs store as their source
of truth. The md documents (register, work orders) remain the source of a
milestone's content: its stages, titles and items.

Every change is an event; the state is what the events have made of it.
Events arrive from three places:

- the runner itself (a run starts, writes a stage marker, ends);
- a session outside the runner, through the API (`msync`, CLAUDE.md);
- the first parse of a milestone (`imported`, seeded from the md once).

After the seed, the md never overwrites the state; where the md's status
differs from the state, the page shows it.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from .parser import STATUSES
from .store import Store, mkey_id, ms_session_id

KINDS = ("imported", "opened", "paused", "resumed", "stage-started", "stage-landed", "stage-unlanded", "stage-stopped",
         "closed", "landed", "pushed", "note", "status", "session-start", "session-heartbeat", "session-end")
CLOSED = ("closed", "closed-narrow", "closed-paper", "abandoned")
SOURCES = ("runner", "session", "import", "operator")


class EventError(ValueError):
    pass


def now() -> datetime:
    return datetime.now(timezone.utc)


class MsState:
    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()

    def _id(self, table: str) -> int:
        n = int(time.time() * 1_000_000) % (1 << 47)
        top = self.store.max_id(table)
        return max(n, top + 1)

    # -- seed from the md ----------------------------------------------------

    def seed(self, snapshot_milestones: list[dict], stages_by_key: dict[str, list[dict]], commit: str) -> int:
        """Gives every milestone with no state yet its state from the md, once."""
        have = self.store.ms_states()
        n = 0
        for m in snapshot_milestones:
            if m["key"] in have:
                continue
            landed = [s["sid"] for s in stages_by_key.get(m["key"], []) if s["landed"]]
            st = {"mkey": m["key"], "status": m["eff_status"], "stage": None, "landed": landed,
                  "updated_at": now(), "source": "import", "seeded_from": commit}
            with self._lock:
                self.store.ms_state_put(st)
                self.store.ms_event_insert({"id": self._id("ms_event"), "mkey": m["key"], "at": now(),
                                            "kind": "imported", "status": m["eff_status"], "commit": commit,
                                            "source": "import",
                                            "note": f"seeded from the md at {commit[:9]}: {len(landed)} stage(s) landed"})
            n += 1
        return n

    def seed_latest(self) -> int:
        """Seeds from the store's newest snapshot (cheap when nothing is missing)."""
        snap = self.store.latest()
        if snap is None:
            return 0
        have = self.store.ms_states()
        ms = [m for m in self.store.milestones(snap["id"]) if m["key"] not in have]
        if not ms:
            return 0
        stages: dict[str, list[dict]] = {}
        for r in self.store._in_snap("stage", snap["id"], "mkey, sid, landed"):
            stages.setdefault(r["mkey"], []).append(r)
        return self.seed(ms, stages, snap["commit"])

    # -- events ----------------------------------------------------------------

    def apply(self, mkey: str, kind: str, *, source: str, stage: Optional[str] = None,
              commit: Optional[str] = None, ref: Optional[str] = None, status: Optional[str] = None,
              run_id: Optional[int] = None, session: Optional[str] = None, note: Optional[str] = None,
              branch: Optional[str] = None, worktree: Optional[str] = None) -> dict:
        try:
            mkey_id(mkey)
        except ValueError as e:
            raise EventError(str(e))
        if kind not in KINDS or kind == "imported":
            raise EventError(f"unknown event kind {kind!r}; one of {', '.join(k for k in KINDS if k != 'imported')}")
        if source not in SOURCES:
            raise EventError(f"unknown source {source!r}")
        mid = mkey.split(".")[0]
        if stage is not None and not re.fullmatch(rf"{mid}-S\d+[a-z0-9]*(?:-[a-z0-9]+)?", stage):
            raise EventError(f"stage {stage!r} is not a stage id of {mid} ({mid}-S<n>)")
        if kind.startswith("stage-") and stage is None:
            raise EventError(f"{kind} needs a stage")
        if commit is not None and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
            raise EventError("commit must be a hex sha (7-40 characters)")
        if kind == "closed":
            status = status or "closed"
            if status not in CLOSED:
                raise EventError(f"a close takes one of {', '.join(CLOSED)}")
        if kind == "status" and status not in STATUSES:
            raise EventError(f"status must be one of {', '.join(STATUSES)}")

        with self._lock:
            st = self.store.ms_state(mkey)
            if st is None:
                st = {"mkey": mkey, "status": "written", "stage": None, "landed": "", "seeded_from": None}
            landed = [x for x in (st.get("landed") or "").split(",") if x]
            if kind.startswith("session-") and session is None:
                raise EventError(f"{kind} needs a session id")
            if kind in ("session-heartbeat",):
                self._session(mkey, kind, session, source, branch, worktree, run_id, note)
                return self.view(mkey)
            # A session's report of a step the runner already recorded for the
            # same run is not recorded twice.
            if run_id is not None and source == "session":
                for e in self.store.ms_events(mkey, limit=50):
                    if (e["run_id"] == run_id and e["kind"] == kind and e["stage"] == stage
                            and e["source"] == "runner"):
                        return self.view(mkey)
            new = dict(st)
            if kind == "opened":
                new["status"] = "open"
            elif kind == "paused":
                new["status"] = "paused"
            elif kind == "resumed":
                new["status"] = "open"
            elif kind == "stage-started":
                new["stage"] = stage
                if new["status"] in ("written", "paused"):
                    new["status"] = "open"
            elif kind == "stage-landed":
                if stage not in landed:
                    landed.append(stage)
                if new.get("stage") == stage:
                    new["stage"] = None
            elif kind == "stage-unlanded":       # a correction: the stage was recorded as landed by mistake
                landed = [x for x in landed if x != stage]
                new["stage"] = new.get("stage") or stage
            elif kind == "closed":
                new["status"], new["stage"] = status, None
            elif kind == "status":
                new["status"] = status
            new["landed"] = landed
            new["updated_at"] = now()
            new["source"] = source
            if kind not in ("session-start", "session-end"):
                self.store.ms_state_put(new)
            elif self.store.ms_state(mkey) is None:
                self.store.ms_state_put(new)
            self.store.ms_event_insert({"id": self._id("ms_event"), "mkey": mkey, "at": now(), "kind": kind,
                                        "stage": stage, "commit": commit, "ref": ref,
                                        "status": status if kind in ("closed", "status") else None,
                                        "run_id": run_id, "session": session, "source": source, "note": note})
            if kind.startswith("session-"):
                self._session(mkey, kind, session, source, branch, worktree, run_id, note)
            # A close, or a status the operator set, answers the milestone's alert (store.ms_attention).
            if kind == "closed" or (kind == "status" and source == "operator"):
                self.store.ms_attention_clear(mkey, f"{status} ({source})", now())
        return self.view(mkey)

    def _session(self, mkey, kind, session, source, branch, worktree, run_id, note) -> None:
        sid = ms_session_id(mkey, source, session)      # stable across processes, < 2**48
        rows = [r for r in self.store.ms_sessions(open_only=False) if r["id"] == sid]
        t = now()
        if rows:
            r = rows[0]
            self.store.ms_session_put({**r, "last_seen": t,
                                       "ended_at": t if kind == "session-end" else None,
                                       "note": note or r.get("note")})
        else:
            self.store.ms_session_put({"id": sid, "mkey": mkey, "session": session, "source": source,
                                       "branch": branch, "worktree": worktree, "run_id": run_id,
                                       "started_at": t, "last_seen": t,
                                       "ended_at": t if kind == "session-end" else None, "note": note})

    # -- reads -----------------------------------------------------------------

    def view(self, mkey: str) -> dict:
        st = self.store.ms_state(mkey)
        if st is None:
            return {"mkey": mkey, "status": None, "stage": None, "landed": [], "history": [], "sessions": []}
        return {
            "mkey": mkey, "status": st["status"], "stage": st["stage"],
            "landed": [x for x in (st["landed"] or "").split(",") if x],
            "updated_at": st["updated_at"].isoformat(), "source": st["source"],
            "seeded_from": st["seeded_from"],
            "history": [_iso(e) for e in self.store.ms_events(mkey, limit=50)],
            "sessions": [_iso(s) for s in self.store.ms_sessions() if s["mkey"] == mkey],
        }

    def states(self) -> dict[str, dict]:
        out = {}
        for k, st in self.store.ms_states().items():
            out[k] = {**st, "landed": [x for x in (st["landed"] or "").split(",") if x]}
        return out


def _iso(d: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items()}

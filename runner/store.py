"""③ State store on a dedicated kdbs v3.5.z server, over KWP/1.

The store is an index of the repository plus (from R1) the run log
(N1). Each parse of a commit is written as a *snapshot*: rows keyed
`snap << 24 | n`, so a snapshot is one key range and is visible once its
`parse_run` row exists (written last). Older snapshots are deleted and
purged, keeping `keep` of them.

What kdbs v3.5.2 refuses, and how this layer copes, measured on the
store's own build (each is recorded as an `issue` of type `store`):

- A text parameter containing `'` cannot be bound
  (protocol.md §C_BIND). Text is stored with `%` and `'` percent-escaped
  and decoded on read.
- One value may hold at most 8144 bytes. Long text is split into
  `text_chunk` rows of at most CHUNK_BYTES each.
- A deleted key cannot be inserted again until a PURGE. Keys are never
  reused: each snapshot takes the next number.
- `NOW()` is refused in an INSERT value; the runner supplies timestamps.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import threading
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from . import kwp
from .parser import MID, Snapshot

SNAP_SHIFT = 24
CHUNK_BYTES = 4000
MAX_VALUE_BYTES = 8000

# table -> column DDL. The first column is the int64 tuple key.
SCHEMA: dict[str, str] = {
    "parse_run": "id int64, commit varchar(48), parsed_at timestamp, milestones int32, "
                 "stages int32, items int32, gaps int32, problems int32, duration_ms int64",
    "milestone": "id int64, key varchar(16), mid varchar(16), ordinal int32, reg_line int32, "
                 "status varchar(24), header_status varchar(24) NULL, eff_status varchar(24), "
                 "status_conflict bool, last varchar(16), written varchar(16), opened varchar(16), "
                 "closed varchar(16), landed varchar(48), tag varchar(48), title varchar(256), "
                 "order_path varchar(128) NULL, header_line int32, stages_planned int32, "
                 "stages_landed int32, open_items int32, items int32, problems int32",
    "stage": "id int64, mkey varchar(16), ordinal int32, sid varchar(32), title varchar(256), "
             "line int32, planned bool, landed bool, landed_commit varchar(48) NULL, log_line int32 NULL",
    "item": "id int64, mkey varchar(16), iid varchar(32), kind varchar(16), text varchar(256), "
            "line int32, state varchar(16), mark varchar(128)",
    "issue": "id int64, type varchar(16), title varchar(256), path varchar(128), line int32, "
             "mkey varchar(16) NULL, section varchar(128), detail varchar(64)",
    "text_chunk": "id int64, owner varchar(64), part int32, body varchar(4096)",
    # R1 run log (§3.3, F9). Keys: run = epoch ms at start; event and
    # approval = a counter the runner issues (max(id) + 1 at start-up).
    "run": "id int64, mkey varchar(16), sid varchar(32), branch varchar(64), worktree varchar(256), "
           "prompt varchar(1024), session_id varchar(64) NULL, resumed_from int64 NULL, "
           "started_at timestamp, ended_at timestamp NULL, state varchar(24), outcome varchar(256) NULL, "
           "cost decimal(12,6) NULL, turns int32 NULL, events int64, errors int32, auto_gate bool",
    "event": "id int64, run int64, seq int64, part int32, body varchar(4096)",
    "approval": "id int64, run int64, tool varchar(64), ask varchar(1024), reason varchar(256), "
                "answer varchar(16) NULL, note varchar(512) NULL, asked_at timestamp, answered_at timestamp NULL",
    # Work queue (scheduler). position orders the queued items; ids and
    # positions are issued by the runner.
    "queue_item": "id int64, mkey varchar(16), mid varchar(16), scope varchar(32), auto_gate bool, "
                  "note varchar(1024), position int64, state varchar(16), run_id int64 NULL, "
                  "resume_of int64 NULL, added_at timestamp, started_at timestamp NULL, "
                  "ended_at timestamp NULL, outcome varchar(256) NULL",
    "scheduler": "id int64, paused bool, updated_at timestamp",
    # Milestone work status and history: the store is their source of truth
    # (the md documents stay the source of the content). ms_state.id is
    # derived from the key (mkey_id); ms_event / ms_session ids are issued.
    "ms_state": "id int64, mkey varchar(16), status varchar(24), stage varchar(32) NULL, landed varchar(512), "
                "updated_at timestamp, source varchar(24), seeded_from varchar(48) NULL",
    "ms_event": "id int64, mkey varchar(16), at timestamp, kind varchar(24), stage varchar(32) NULL, "
                "commit varchar(48) NULL, ref varchar(64) NULL, status varchar(24) NULL, run_id int64 NULL, "
                "session varchar(64) NULL, source varchar(24), note varchar(1024) NULL",
    "ms_session": "id int64, mkey varchar(16), session varchar(64), source varchar(24), branch varchar(64) NULL, "
                  "worktree varchar(256) NULL, run_id int64 NULL, started_at timestamp, last_seen timestamp, "
                  "ended_at timestamp NULL, note varchar(256) NULL",
    # The board's conversation with the assistant (runner/chat.py). state: pending | working | done | error;
    # actions: the answer's proposals as JSON (stage A2).
    # A cell is 16..4096 bytes wide and a row at most 8115 (found on v3.5.2), so a text is kept in two cells
    # (text, text2) and the proposals' JSON in a third.
    # What a stage-log entry of a work order says about the engine, summarised in English; one row per entry text
    # (hash). A cell is 16..4096 bytes wide and a row at most 8115.
    "work_summary": "id int64, mkey varchar(16), entry varchar(160), hash varchar(16), at timestamp, items varchar(3800)",
    "chat_msg": "id int64, role varchar(16), text varchar(3200), text2 varchar(3200) NULL, model varchar(32) NULL, "
                "state varchar(16), created_at timestamp, actions varchar(1400) NULL",
}
# Columns added to live tables later: a spare slot each (SPARE 8), nullable,
# a string at most varchar(16) (sql.md, ALTER TABLE ... ADD COLUMN).
ADDED_COLUMNS = [
    ("run", "model", "varchar(16) NULL"),         # the model asked for; NULL = the CLI's default
    ("run", "model_used", "varchar(16) NULL"),    # the model the session reported at its start
    ("queue_item", "model", "varchar(16) NULL"),
    ("queue_item", "billing", "varchar(16) NULL"),   # subscription | api; NULL = subscription
    # How a queued item with resume_of continues: "handoff" (it left the
    # queue and came back: the old session writes a handoff, a new session
    # takes it over) or NULL / "resume" (a lost run: its session is resumed).
    ("queue_item", "resume_mode", "varchar(16) NULL"),
    # Which work queue an item is in ("0", "1", ...); NULL = queue 0, so the
    # rows written before the queues were split stay in queue 0.
    ("queue_item", "queue", "varchar(16) NULL"),
    # Which queue's worker ran a run; NULL = queue 0. A session lives on its
    # worker's host, so a resume or a handoff goes back to the same worker.
    ("run", "worker", "varchar(16) NULL"),
]
SNAPSHOT_TABLES = ("milestone", "stage", "item", "issue", "text_chunk")

# Store limits found on v3.5.2, reported as issues of type `store` (N1a).
STORE_FINDINGS = [
    ("A text parameter containing a single quote cannot be bound; the runner percent-escapes ' and %",
     "docs/spec/protocol.md", 88),
    ("A value over 8144 bytes is refused (values spanning pages unsupported); long text is chunked",
     "docs/rules/rule-fixed-length-tuple.md", 0),
    ("A deleted tuple key cannot be inserted again before a PURGE; snapshot keys are never reused",
     "manual/sql/sql.md", 213),
]

_ESC = re.compile(r"%(25|27)")
_SECRET = re.compile(
    r"(ghp_[A-Za-z0-9]{20,}|gh[ousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-ant-[A-Za-z0-9_\-]{10,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[abpr]-[A-Za-z0-9\-]{10,})")


def mask_secrets(text: str) -> str:
    """N6: tokens and keys are masked before storage."""
    return _SECRET.sub(lambda m: m.group(0)[:4] + "…[masked]", text)


def escape(text: str) -> str:
    return text.replace("%", "%25").replace("'", "%27")


def unescape(text: str) -> str:
    return _ESC.sub(lambda m: "%" if m.group(1) == "25" else "'", text)


def fit(text: str, limit: int = MAX_VALUE_BYTES) -> str:
    """Truncates `text` so its escaped UTF-8 form fits one value."""
    out, size = [], 0
    for ch in text:
        n = len(escape(ch).encode())
        if size + n > limit - 4:
            out.append("…")
            break
        out.append(ch)
        size += n
    return "".join(out)


def chunks(text: str, limit: int = CHUNK_BYTES) -> list[str]:
    parts, cur, size = [], [], 0
    for ch in text:
        n = len(escape(ch).encode())
        if size + n > limit:
            parts.append("".join(cur))
            cur, size = [], 0
        cur.append(ch)
        size += n
    if cur or not parts:
        parts.append("".join(cur))
    return parts


_MKEY = re.compile(rf"({MID})(?:\.(\d{{1,2}}))?")
_NEW_ID_BASE = 100_000          # above every two-letter key's id (at most 72,999)
_NEW_SID_BASE = 10 ** 14        # above every two-letter key's session id (below 73,000 * 10**9)


def _letters(s: str) -> int:
    """Capital letters as base-27 digits 1..26: distinct for distinct strings of any length."""
    v = 0
    for ch in s:
        v = v * 27 + ord(ch) - 64
    return v


def mkey_id(mkey: str) -> int:
    """A stable tuple key for a milestone key, distinct per key.

    Two letters: `DY` -> 13301, `AM.2` -> 4002 (unchanged; at most 72,999).
    <CATEGORY>-<LL>-<NNN>: 100,000 + (((category, base 27) * 676 + LL) * 1000 + NNN) * 10 + k, with a
    duplicate suffix k of 1..9 - below 10**14 for a category of up to five letters."""
    m = _MKEY.fullmatch(mkey)
    if not m:
        raise ValueError(f"not a milestone key: {mkey!r}")
    base, n = m.group(1), m.group(2)
    k = int(n) if n else 1
    if len(base) == 2:
        if not 1 <= k <= 99:
            raise ValueError(f"not a milestone key: {mkey!r}")
        return ((ord(base[0]) - 64) * 27 + (ord(base[1]) - 64)) * 100 + k
    if not 1 <= k <= 9:
        raise ValueError(f"not a milestone key: {mkey!r}")
    cat, ll, nnn = base.split("-")
    ll_code = (ord(ll[0]) - 65) * 26 + (ord(ll[1]) - 65)
    return _NEW_ID_BASE + ((_letters(cat) * 676 + ll_code) * 1000 + int(nnn)) * 10 + k


def ms_session_id(mkey: str, source: str, session: str) -> int:
    """A stable ms_session id, < 2**48. A two-letter key keeps its old form (key id * 10**9 + a digest);
    a <CATEGORY>-<LL>-<NNN> key's id is too large for that, so its sessions take a digest of key, source and
    session in [10**14, 2**48), a range no two-letter key reaches."""
    mid = mkey_id(mkey)
    if mid < _NEW_ID_BASE:
        digest = int.from_bytes(hashlib.sha256(f"{source}:{session}".encode()).digest()[:4], "big")
        return mid * 10 ** 9 + digest % 10 ** 9
    digest = int.from_bytes(hashlib.sha256(f"{mkey}|{source}:{session}".encode()).digest()[:8], "big")
    return _NEW_SID_BASE + digest % (2 ** 48 - _NEW_SID_BASE)


def micros(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000_000)


# ---- parameter encoders ----------------------------------------------------

def p_int(v: int, oid: int = kwp.T_INT64):
    fmt = {kwp.T_INT8: "<b", kwp.T_INT16: "<h", kwp.T_INT32: "<i", kwp.T_INT64: "<q"}[oid]
    return (oid, 0, struct.pack(fmt, v))


def p_text(v: Optional[str]):
    if v is None:
        return (kwp.T_VARCHAR, 0, None)
    return (kwp.T_VARCHAR, 0, escape(mask_secrets(v)).encode())


def p_bool(v: bool):
    return (kwp.T_BOOL, 0, struct.pack("<B", 1 if v else 0))


def p_dec(v: Optional[float], scale: int = 6):
    if v is None:
        return (kwp.T_DECIMAL, scale, None)
    return (kwp.T_DECIMAL, scale, struct.pack("<q", int(round(v * 10 ** scale))))


def p_ts(dt: Optional[datetime]):
    if dt is None:
        return (kwp.T_TIMESTAMP, 0, None)
    return (kwp.T_TIMESTAMP, 0, struct.pack("<q", micros(dt)))


class StoreError(RuntimeError):
    pass


def _p_queue(v):
    """A queue number as stored: text, NULL for queue 0."""
    return p_text(None if not v else str(int(v)))


def _with_queue(rows: list[dict], col: str = "queue") -> list[dict]:
    """Adds the int `queue` of each row (NULL or a row from before the
    column existed = queue 0)."""
    for r in rows:
        raw = r.get(col)
        try:
            r["queue"] = int(raw) if raw not in (None, "") else 0
        except (TypeError, ValueError):
            r["queue"] = 0
    return rows


def _decode(fields: list[dict], raw_rows: list[list[Optional[bytes]]]) -> list[dict[str, Any]]:
    out = []
    for raw in raw_rows:
        row: dict[str, Any] = {}
        for f, v in zip(fields, raw):
            oid = f["type_oid"]
            if v is None:
                row[f["name"]] = None
            elif oid in (kwp.T_INT8, kwp.T_INT16, kwp.T_INT32, kwp.T_INT64):
                row[f["name"]] = int.from_bytes(v, "little", signed=True)
            elif oid == kwp.T_BOOL:
                row[f["name"]] = v != b"\x00"
            elif oid in (kwp.T_VARCHAR, kwp.T_CHAR):
                row[f["name"]] = unescape(v.decode("utf-8", errors="replace"))
            elif oid == kwp.T_TIMESTAMP:
                us = int.from_bytes(v, "little", signed=True)
                row[f["name"]] = datetime.fromtimestamp(us / 1_000_000, tz=timezone.utc)
            else:
                row[f["name"]] = kwp.render_value(f, v)
        out.append(row)
    return out


class Store:
    """One KWP connection, serialised by a lock (the web threads and the
    sync thread share it). Reconnects once on a dropped connection."""

    def __init__(self, host: str, port: int, timeout: float = 10.0):
        self.host, self.port, self.timeout = host, port, timeout
        self._conn: Optional[kwp.Connection] = None
        self._lock = threading.RLock()

    # -- connection --------------------------------------------------------

    def _connect(self) -> kwp.Connection:
        if self._conn is None:
            try:
                self._conn = kwp.Connection(self.host, self.port, timeout=self.timeout,
                                            client_name="milestone-runner")
            except OSError as e:
                raise StoreError(f"kdbs store at {self.host}:{self.port} unreachable: {e}") from e
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def execute(self, sql: str, params: Optional[list] = None) -> tuple[list[dict], int]:
        with self._lock:
            for attempt in (0, 1):
                conn = self._connect()
                try:
                    fields, rows, _tag, affected = conn.execute(sql, params)
                    return _decode(fields, rows), affected
                except kwp.KwpError as e:
                    raise StoreError(f"{e} [sql: {sql[:200]}]") from e
                except (OSError, ConnectionError):
                    self._conn = None
                    if attempt:
                        raise
        raise AssertionError("unreachable")

    def query(self, sql: str, params: Optional[list] = None) -> list[dict]:
        return self.execute(sql, params)[0]

    def ping(self) -> bool:
        try:
            self.query("SELECT count(*) FROM parse_run")
            return True
        except Exception:
            return False

    # -- schema ------------------------------------------------------------

    def tables(self) -> set[str]:
        return {r["name"] for r in self.query("SELECT name FROM sys.tables")}

    RUN_TABLES = ("run", "event", "approval", "queue_item", "scheduler", "ms_state", "ms_event", "ms_session",
                  "chat_msg", "work_summary")

    def ensure_schema(self) -> list[str]:
        have = self.tables()
        made = []
        # The R0 placeholders of the run tables never held a row; replace them
        # with the R1 shape once (a column added later would need SPARE slots).
        if "run" in have:
            try:
                self.query("SELECT state, errors, auto_gate FROM run LIMIT 1")
            except StoreError:
                if not self.query("SELECT id FROM run LIMIT 1"):
                    for t in self.RUN_TABLES:
                        if t in have:
                            self.execute(f"DROP TABLE {t}")
                            have.discard(t)
        for name, cols in SCHEMA.items():
            if name not in have:
                spare = " SPARE 8" if name in self.RUN_TABLES else ""   # room for ADD COLUMN later
                self.execute(f"CREATE TABLE {name} ({cols}) BTREE{spare}")
                made.append(name)
        for table, col, ddl in ADDED_COLUMNS:       # columns added after a table was made
            try:
                self.query(f"SELECT {col} FROM {table} LIMIT 1")
            except StoreError:
                self.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                made.append(f"{table}.{col}")
        return made

    # -- snapshots ---------------------------------------------------------

    def _max_id(self, table: str) -> int:
        rows = self.query(f"SELECT max(id) AS m FROM {table}")
        v = rows[0].get("m") if rows else None
        return int(v) if v not in (None, "NULL") else 0

    def next_snap(self) -> int:
        top = self._max_id("parse_run")
        for t in SNAPSHOT_TABLES:
            top = max(top, self._max_id(t) >> SNAP_SHIFT)
        return top + 1

    @staticmethod
    def snap_range(snap: int) -> tuple[int, int]:
        return snap << SNAP_SHIFT, ((snap + 1) << SNAP_SHIFT) - 1

    def latest(self) -> Optional[dict]:
        rows = self.query("SELECT id, commit, parsed_at, milestones, stages, items, gaps, problems, "
                          "duration_ms FROM parse_run ORDER BY id DESC LIMIT 1")
        return rows[0] if rows else None

    def write_snapshot(self, snap_data: Snapshot, duration_ms: int = 0) -> int:
        snap = self.next_snap()
        base, _ = self.snap_range(snap)
        n = 0

        def nid() -> int:
            nonlocal n
            n += 1
            if n >= 1 << SNAP_SHIFT:
                raise StoreError("snapshot exceeds its key range")
            return base + n

        def insert(table: str, cols: str, rows: Iterable[list]) -> None:
            ncols = cols.count(",") + 1
            placeholder = "(" + ", ".join("?" * ncols) + ")"
            batch: list[list] = []
            for r in rows:
                batch.append(r)
                if len(batch) == 64:
                    self._insert_batch(table, cols, placeholder, batch)
                    batch = []
            if batch:
                self._insert_batch(table, cols, placeholder, batch)

        ms = snap_data.milestones
        I32 = kwp.T_INT32
        insert("milestone",
               "id, key, mid, ordinal, reg_line, status, header_status, eff_status, status_conflict, "
               "last, written, opened, closed, landed, tag, title, order_path, header_line, "
               "stages_planned, stages_landed, open_items, items, problems",
               ([p_int(nid()), p_text(m.key), p_text(m.mid), p_int(m.ordinal, I32), p_int(m.line, I32),
                 p_text(m.status), p_text(m.header_status), p_text(m.effective_status),
                 p_bool(m.status_conflict), p_text(m.last), p_text(m.written), p_text(m.opened),
                 p_text(m.closed), p_text(m.landed), p_text(m.tag), p_text(fit(m.title)),
                 p_text(m.order_path), p_int(m.header_line, I32), p_int(m.stages_planned, I32),
                 p_int(m.stages_landed, I32), p_int(m.open_items, I32), p_int(len(m.items), I32),
                 p_int(len(m.problems), I32)] for m in ms))
        insert("stage", "id, mkey, ordinal, sid, title, line, planned, landed, landed_commit, log_line",
               ([p_int(nid()), p_text(m.key), p_int(k + 1, I32), p_text(s.sid), p_text(fit(s.title)),
                 p_int(s.line, I32), p_bool(s.planned), p_bool(s.landed), p_text(s.landed_commit),
                 (kwp.T_INT32, 0, None) if s.log_line is None else p_int(s.log_line, I32)]
                for m in ms for k, s in enumerate(m.stages)))
        insert("item", "id, mkey, iid, kind, text, line, state, mark",
               ([p_int(nid()), p_text(m.key), p_text(i.iid), p_text(i.kind), p_text(fit(i.text)),
                 p_int(i.line, I32), p_text(i.state), p_text(fit(i.mark))]
                for m in ms for i in m.items))

        issues: list[list] = []
        chunk_rows: list[list] = []
        for g in snap_data.gaps:
            issues.append([p_int(nid()), p_text("gap"), p_text(fit(g.title)),
                           p_text("docs/inflight/known-gaps.md"), p_int(g.line, I32),
                           p_text(g.owner), p_text(fit(g.section, 2000)), p_text("")])
        for m in ms:
            if m.effective_status not in ("open", "paused", "written", "branch-only"):
                continue
            for i in m.items:
                if i.kind == "Q" and i.state == "open":
                    issues.append([p_int(nid()), p_text("item"), p_text(fit(f"{i.iid}: {i.text}")),
                                   p_text(m.order_path or ""), p_int(i.line, I32), p_text(m.key),
                                   p_text(""), p_text(i.state)])
        for p in snap_data.all_problems():
            iid = nid()
            issues.append([p_int(iid), p_text("parse"), p_text(fit(p.message)), p_text(p.path),
                           p_int(p.line, I32), p_text(p.key), p_text(p.kind), p_text("")])
            if p.raw:
                for k, body in enumerate(chunks(p.raw)):
                    chunk_rows.append([p_int(nid()), p_text(f"issue:{iid}"), p_int(k, I32), p_text(body)])
        for title, path, line in STORE_FINDINGS:
            issues.append([p_int(nid()), p_text("store"), p_text(title), p_text(path),
                           p_int(line, I32), p_text(None), p_text("kdbs v3.5.2"), p_text("")])
        insert("issue", "id, type, title, path, line, mkey, section, detail", issues)
        insert("text_chunk", "id, owner, part, body", chunk_rows)

        counts = (len(ms), sum(len(m.stages) for m in ms), sum(len(m.items) for m in ms),
                  len(snap_data.gaps), len(snap_data.all_problems()))
        self.execute("INSERT INTO parse_run (id, commit, parsed_at, milestones, stages, items, gaps, "
                     "problems, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(snap), p_text(snap_data.commit), p_ts(datetime.now(timezone.utc)),
                      *[p_int(c, I32) for c in counts], p_int(duration_ms)])
        return snap

    def add_milestones(self, snap: int, new: list, gaps_of_open_q: bool = True) -> dict:
        """Appends milestones (with their stages, items and open-question issues)
        to snapshot `snap` in place. Nothing already in the snapshot is read
        back, changed or deleted; a key already present is skipped."""
        lo, hi = self.snap_range(snap)
        have = {m["key"] for m in self.milestones(snap)}
        new = [m for m in new if m.key not in have]
        if not new:
            return {"milestones": 0, "stages": 0, "items": 0}
        top: dict[str, int] = {}

        def nid(table: str) -> int:
            if table not in top:
                rows = self.query(f"SELECT max(id) AS m FROM {table} WHERE id BETWEEN ? AND ?",
                                  [p_int(lo), p_int(hi)])
                v = rows[0].get("m") if rows else None
                top[table] = int(v) if v not in (None, "NULL") else lo
            top[table] += 1
            if top[table] > hi:
                raise StoreError("snapshot exceeds its key range")
            return top[table]

        I32 = kwp.T_INT32
        for m in new:
            self.execute(
                "INSERT INTO milestone (id, key, mid, ordinal, reg_line, status, header_status, eff_status, "
                "status_conflict, last, written, opened, closed, landed, tag, title, order_path, header_line, "
                "stages_planned, stages_landed, open_items, items, problems) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [p_int(nid("milestone")), p_text(m.key), p_text(m.mid), p_int(m.ordinal, I32), p_int(m.line, I32),
                 p_text(m.status), p_text(m.header_status), p_text(m.effective_status),
                 p_bool(m.status_conflict), p_text(m.last), p_text(m.written), p_text(m.opened),
                 p_text(m.closed), p_text(m.landed), p_text(m.tag), p_text(fit(m.title)),
                 p_text(m.order_path), p_int(m.header_line, I32), p_int(m.stages_planned, I32),
                 p_int(m.stages_landed, I32), p_int(m.open_items, I32), p_int(len(m.items), I32),
                 p_int(len(m.problems), I32)])
            for k, st in enumerate(m.stages):
                self.execute(
                    "INSERT INTO stage (id, mkey, ordinal, sid, title, line, planned, landed, landed_commit, "
                    "log_line) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [p_int(nid("stage")), p_text(m.key), p_int(k + 1, I32), p_text(st.sid), p_text(fit(st.title)),
                     p_int(st.line, I32), p_bool(st.planned), p_bool(st.landed), p_text(st.landed_commit),
                     (kwp.T_INT32, 0, None) if st.log_line is None else p_int(st.log_line, I32)])
            for i in m.items:
                self.execute(
                    "INSERT INTO item (id, mkey, iid, kind, text, line, state, mark) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [p_int(nid("item")), p_text(m.key), p_text(i.iid), p_text(i.kind), p_text(fit(i.text)),
                     p_int(i.line, I32), p_text(i.state), p_text(fit(i.mark))])
                if gaps_of_open_q and i.kind == "Q" and i.state == "open" and \
                        m.effective_status in ("open", "paused", "written", "branch-only"):
                    self.execute(
                        "INSERT INTO issue (id, type, title, path, line, mkey, section, detail) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [p_int(nid("issue")), p_text("item"), p_text(fit(f"{i.iid}: {i.text}")),
                         p_text(m.order_path or ""), p_int(i.line, I32), p_text(m.key), p_text(""),
                         p_text(i.state)])
        n_st, n_it = sum(len(m.stages) for m in new), sum(len(m.items) for m in new)
        self.execute("UPDATE parse_run SET milestones = milestones + ?, stages = stages + ?, items = items + ? "
                     "WHERE id = ?", [p_int(len(new), I32), p_int(n_st, I32), p_int(n_it, I32), p_int(snap)])
        return {"milestones": len(new), "stages": n_st, "items": n_it}

    def _insert_batch(self, table: str, cols: str, placeholder: str, batch: list[list]) -> None:
        sql = f"INSERT INTO {table} ({cols}) VALUES " + ", ".join([placeholder] * len(batch))
        self.execute(sql, [v for row in batch for v in row])

    def prune(self, keep: int) -> int:
        """Deletes every snapshot older than the newest `keep` and purges
        the deleted rows. Returns the number of rows deleted."""
        runs = self.query("SELECT id FROM parse_run ORDER BY id DESC")
        if len(runs) <= keep:
            return 0
        cutoff = runs[keep - 1]["id"]
        lo, _ = self.snap_range(cutoff)
        deleted = 0
        for t in SNAPSHOT_TABLES:
            deleted += self.execute(f"DELETE FROM {t} WHERE id < ?", [p_int(lo)])[1]
        deleted += self.execute("DELETE FROM parse_run WHERE id < ?", [p_int(cutoff)])[1]
        for t in (*SNAPSHOT_TABLES, "parse_run"):
            try:
                self.execute(f"PURGE FROM {t} WHERE keyidentity >= 1")
            except StoreError:
                pass  # space reclaim only; a refusal leaves dead rows, not wrong answers
        return deleted

    # -- reads -------------------------------------------------------------

    def _in_snap(self, table: str, snap: int, cols: str, where: str = "", params: Optional[list] = None,
                 order: str = "id") -> list[dict]:
        lo, hi = self.snap_range(snap)
        sql = f"SELECT {cols} FROM {table} WHERE id BETWEEN ? AND ?"
        if where:
            sql += f" AND {where}"
        sql += f" ORDER BY {order}"
        return self.query(sql, [p_int(lo), p_int(hi), *(params or [])])

    def milestones(self, snap: int) -> list[dict]:
        return self._in_snap("milestone", snap, "*", order="ordinal")

    def milestone(self, snap: int, key: str) -> Optional[dict]:
        rows = self._in_snap("milestone", snap, "*", "key = ?", [p_text(key)])
        return rows[0] if rows else None

    def stages(self, snap: int, mkey: str) -> list[dict]:
        return self._in_snap("stage", snap, "*", "mkey = ?", [p_text(mkey)], order="ordinal")

    def items(self, snap: int, mkey: str) -> list[dict]:
        return self._in_snap("item", snap, "*", "mkey = ?", [p_text(mkey)], order="line")

    def issues(self, snap: int, type_: Optional[str] = None, mkey: Optional[str] = None) -> list[dict]:
        where, params = [], []
        if type_:
            where.append("type = ?")
            params.append(p_text(type_))
        if mkey:
            where.append("mkey = ?")
            params.append(p_text(mkey))
        return self._in_snap("issue", snap, "*", " AND ".join(where), params)

    # -- runs (F9) ----------------------------------------------------------

    def run_insert(self, r: dict) -> None:
        self.execute(
            "INSERT INTO run (id, mkey, sid, branch, worktree, prompt, session_id, resumed_from, started_at, "
            "ended_at, state, outcome, cost, turns, events, errors, auto_gate) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [p_int(r["id"]), p_text(r["mkey"]), p_text(r["sid"]), p_text(r["branch"]), p_text(r["worktree"]),
             p_text(fit(r["prompt"])), p_text(r.get("session_id")),
             (kwp.T_INT64, 0, None) if r.get("resumed_from") is None else p_int(r["resumed_from"]),
             p_ts(r["started_at"]), p_ts(None), p_text(r["state"]), p_text(None),
             p_dec(None), (kwp.T_INT32, 0, None), p_int(0), p_int(0, kwp.T_INT32),
             p_bool(bool(r.get("auto_gate")))])
        if r.get("queue"):
            self.run_update(r["id"], worker=r["queue"])

    def run_set_model(self, run_id: int, model: Optional[str], used: Optional[str] = None) -> None:
        self.execute("UPDATE run SET model = ?, model_used = ? WHERE id = ?",
                     [p_text(model), p_text(used), p_int(run_id)])

    def run_update(self, run_id: int, **f) -> None:
        enc = {"session_id": p_text, "state": p_text, "outcome": lambda v: p_text(None if v is None else fit(v, 700)),
               "ended_at": p_ts, "cost": p_dec, "turns": lambda v: p_int(v, kwp.T_INT32),
               "events": p_int, "errors": lambda v: p_int(v, kwp.T_INT32), "auto_gate": p_bool,
               "model": p_text, "model_used": p_text, "worker": _p_queue}
        cols = [k for k in f if k in enc]
        if not cols:
            return
        sql = "UPDATE run SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ?"
        self.execute(sql, [enc[c](f[c]) for c in cols] + [p_int(run_id)])

    def runs(self, mkey: Optional[str] = None, limit: int = 200) -> list[dict]:
        if mkey:
            return _with_queue(self.query(f"SELECT * FROM run WHERE mkey = ? ORDER BY id DESC LIMIT {int(limit)}",
                                          [p_text(mkey)]), "worker")
        return _with_queue(self.query(f"SELECT * FROM run ORDER BY id DESC LIMIT {int(limit)}"), "worker")

    def run(self, run_id: int) -> Optional[dict]:
        rows = _with_queue(self.query("SELECT * FROM run WHERE id = ?", [p_int(run_id)]), "worker")
        return rows[0] if rows else None

    def max_event_seq(self, run_id: int) -> int:
        """The newest stored event seq of a run, -1 when it has none."""
        rows = self.query("SELECT seq FROM event WHERE run = ? ORDER BY id DESC LIMIT 1", [p_int(run_id)])
        return rows[0]["seq"] if rows else -1

    def event_insert(self, eid_start: int, run_id: int, seq: int, body: str) -> int:
        """Writes one event as chunks; returns how many ids it used."""
        parts = chunks(body)
        rows = []
        for k, part in enumerate(parts):
            rows.append([p_int(eid_start + k), p_int(run_id), p_int(seq), p_int(k, kwp.T_INT32), p_text(part)])
        self._insert_batch("event", "id, run, seq, part, body", "(?, ?, ?, ?, ?)", rows)
        return len(parts)

    def events(self, run_id: int, after_seq: int = -1) -> list[str]:
        rows = self.query("SELECT seq, part, body FROM event WHERE run = ? AND seq > ? ORDER BY id",
                          [p_int(run_id), p_int(after_seq)])
        out: dict[int, list[str]] = {}
        for r in rows:
            out.setdefault(r["seq"], []).append(r["body"])
        return ["".join(v) for _, v in sorted(out.items())]

    def max_id(self, table: str) -> int:
        return self._max_id(table)

    def approval_insert(self, a: dict) -> None:
        self.execute("INSERT INTO approval (id, run, tool, ask, reason, answer, note, asked_at, answered_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(a["id"]), p_int(a["run"]), p_text(a["tool"]), p_text(fit(a["ask"], 3000)),
                      p_text(fit(a["reason"], 700)), p_text(None), p_text(None), p_ts(a["asked_at"]), p_ts(None)])

    def approval_answer(self, aid: int, answer: str, note: str, at: datetime) -> None:
        self.execute("UPDATE approval SET answer = ?, note = ?, answered_at = ? WHERE id = ?",
                     [p_text(answer), p_text(fit(note, 1500)), p_ts(at), p_int(aid)])

    def approvals(self, run_id: int) -> list[dict]:
        return self.query("SELECT * FROM approval WHERE run = ? ORDER BY id", [p_int(run_id)])

    # -- the assistant's conversation ---------------------------------------

    CHAT_TEXT_BYTES = 6400          # two cells of 3200, escaped

    @staticmethod
    def _chat_join(rows: list[dict]) -> list[dict]:
        for r in rows:
            r["text"] = (r.get("text") or "") + (r.pop("text2", None) or "")
        return rows

    @staticmethod
    def _chat_split(text: str) -> tuple[str, Optional[str]]:
        parts = chunks(fit(text or "", Store.CHAT_TEXT_BYTES), 3200)
        return (parts[0] if parts else ""), (parts[1] if len(parts) > 1 else None)

    def chat_messages(self) -> list[dict]:
        return self._chat_join(self.query("SELECT * FROM chat_msg ORDER BY id"))

    def work_summaries(self, mkey: str) -> list[dict]:
        rows = self.query("SELECT * FROM work_summary WHERE mkey = ? ORDER BY id", [p_text(mkey)])
        for r in rows:
            try:
                r["items"] = json.loads(r["items"] or "[]")
            except ValueError:
                r["items"] = []
        return rows

    def work_summary_put(self, row: dict) -> None:
        self.execute("INSERT INTO work_summary (id, mkey, entry, hash, at, items) VALUES (?, ?, ?, ?, ?, ?)",
                     [p_int(row["id"]), p_text(row["mkey"]), p_text(row["entry"]), p_text(row["hash"]),
                      p_ts(row["at"]), p_text(json.dumps(row["items"], ensure_ascii=False))])

    def chat_get(self, mid: int) -> Optional[dict]:
        rows = self._chat_join(self.query("SELECT * FROM chat_msg WHERE id = ?", [p_int(mid)]))
        return rows[0] if rows else None

    def chat_insert(self, m: dict) -> None:
        t1, t2 = self._chat_split(m.get("text") or "")
        self.execute("INSERT INTO chat_msg (id, role, text, text2, model, state, created_at, actions) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(m["id"]), p_text(m["role"]), p_text(t1), p_text(t2), p_text(m.get("model")),
                      p_text(m.get("state", "done")), p_ts(m["created_at"]), p_text(m.get("actions"))])

    def chat_update(self, mid: int, **f) -> None:
        sets, params = [], []
        if "text" in f:
            t1, t2 = self._chat_split(f.pop("text") or "")
            sets += ["text = ?", "text2 = ?"]
            params += [p_text(t1), p_text(t2)]
        for c in ("state", "actions", "model"):
            if c in f:
                sets.append(f"{c} = ?")
                params.append(p_text(f[c]))
        if sets:
            self.execute("UPDATE chat_msg SET " + ", ".join(sets) + " WHERE id = ?", [*params, p_int(mid)])

    def chat_clear(self) -> int:
        ids = [r["id"] for r in self.query("SELECT id FROM chat_msg")]
        for i in ids:
            self.execute("DELETE FROM chat_msg WHERE id = ?", [p_int(i)])
        return len(ids)

    # -- work queue ----------------------------------------------------------

    def queue_insert(self, q: dict) -> None:
        self.execute("INSERT INTO queue_item (id, mkey, mid, scope, auto_gate, note, position, state, run_id, "
                     "resume_of, added_at, started_at, ended_at, outcome) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(q["id"]), p_text(q["mkey"]), p_text(q["mid"]), p_text(q["scope"]),
                      p_bool(q["auto_gate"]), p_text(fit(q.get("note") or "", 3000)), p_int(q["position"]),
                      p_text(q.get("state", "queued")), (kwp.T_INT64, 0, None), (kwp.T_INT64, 0, None),
                      p_ts(q["added_at"]), p_ts(None), p_ts(None), p_text(None)])
        if q.get("queue"):
            self.queue_update(q["id"], queue=q["queue"])

    def queue_update(self, qid: int, **f) -> None:
        nul = lambda v: (kwp.T_INT64, 0, None) if v is None else p_int(v)
        enc = {"queue": _p_queue, "model": p_text, "billing": p_text, "resume_mode": p_text, "note": lambda v: p_text(fit(v or "", 3000)), "auto_gate": p_bool,
               "state": p_text, "position": p_int, "run_id": nul, "resume_of": nul, "started_at": p_ts,
               "ended_at": p_ts, "outcome": lambda v: p_text(None if v is None else fit(v, 700))}
        cols = [k for k in f if k in enc]
        if cols:
            self.execute("UPDATE queue_item SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ?",
                         [enc[c](f[c]) for c in cols] + [p_int(qid)])

    def queue_items(self, states: Optional[tuple] = None, queue: Optional[int] = None) -> list[dict]:
        """Items in position order; `queue` keeps one queue's items only."""
        rows = _with_queue(self.query("SELECT * FROM queue_item ORDER BY position, id"))
        return [r for r in rows if (states is None or r["state"] in states)
                and (queue is None or r["queue"] == queue)]

    def queue_item(self, qid: int) -> Optional[dict]:
        rows = _with_queue(self.query("SELECT * FROM queue_item WHERE id = ?", [p_int(qid)]))
        return rows[0] if rows else None

    def queue_delete(self, qid: int) -> None:
        self.execute("DELETE FROM queue_item WHERE id = ?", [p_int(qid)])

    # One scheduler row per queue: id = queue + 1, so the row written before
    # the queues were split (id 1) is queue 0's.

    def scheduler_paused(self, queue: int = 0) -> bool:
        rows = self.query("SELECT paused FROM scheduler WHERE id = ?", [p_int(queue + 1)])
        return bool(rows and rows[0]["paused"])

    def scheduler_row(self, queue: int = 0) -> Optional[dict]:
        rows = self.query("SELECT paused, updated_at FROM scheduler WHERE id = ?", [p_int(queue + 1)])
        return rows[0] if rows else None

    def scheduler_set(self, paused: bool, at: datetime, queue: int = 0) -> None:
        if self.query("SELECT id FROM scheduler WHERE id = ?", [p_int(queue + 1)]):
            self.execute("UPDATE scheduler SET paused = ?, updated_at = ? WHERE id = ?",
                         [p_bool(paused), p_ts(at), p_int(queue + 1)])
        else:
            self.execute("INSERT INTO scheduler (id, paused, updated_at) VALUES (?, ?, ?)",
                         [p_int(queue + 1), p_bool(paused), p_ts(at)])

    # -- milestone status and history (source of truth) ---------------------

    def ms_states(self) -> dict[str, dict]:
        return {r["mkey"]: r for r in self.query("SELECT * FROM ms_state ORDER BY id")}

    def ms_state(self, mkey: str) -> Optional[dict]:
        rows = self.query("SELECT * FROM ms_state WHERE id = ?", [p_int(mkey_id(mkey))])
        return rows[0] if rows else None

    def ms_state_put(self, st: dict) -> None:
        vals = [p_text(st["status"]), p_text(st.get("stage")), p_text(",".join(st.get("landed") or [])),
                p_ts(st["updated_at"]), p_text(st["source"]), p_text(st.get("seeded_from"))]
        if self.ms_state(st["mkey"]) is None:
            self.execute("INSERT INTO ms_state (id, mkey, status, stage, landed, updated_at, source, seeded_from) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [p_int(mkey_id(st["mkey"])), p_text(st["mkey"]), *vals])
        else:
            self.execute("UPDATE ms_state SET status = ?, stage = ?, landed = ?, updated_at = ?, source = ?, "
                         "seeded_from = ? WHERE id = ?", [*vals, p_int(mkey_id(st["mkey"]))])

    def ms_event_insert(self, e: dict) -> None:
        nul = lambda v: (kwp.T_INT64, 0, None) if v is None else p_int(v)
        self.execute("INSERT INTO ms_event (id, mkey, at, kind, stage, commit, ref, status, run_id, session, source, "
                     "note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(e["id"]), p_text(e["mkey"]), p_ts(e["at"]), p_text(e["kind"]), p_text(e.get("stage")),
                      p_text(e.get("commit")), p_text(e.get("ref")), p_text(e.get("status")), nul(e.get("run_id")),
                      p_text(e.get("session")), p_text(e["source"]),
                      p_text(None if not e.get("note") else fit(e["note"], 3000))])

    def ms_events(self, mkey: Optional[str] = None, limit: int = 200) -> list[dict]:
        if mkey:
            return self.query(f"SELECT * FROM ms_event WHERE mkey = ? ORDER BY id DESC LIMIT {int(limit)}",
                              [p_text(mkey)])
        return self.query(f"SELECT * FROM ms_event ORDER BY id DESC LIMIT {int(limit)}")

    def ms_session_put(self, s_: dict) -> None:
        nul = lambda v: (kwp.T_INT64, 0, None) if v is None else p_int(v)
        if self.query("SELECT id FROM ms_session WHERE id = ?", [p_int(s_["id"])]):
            self.execute("UPDATE ms_session SET last_seen = ?, ended_at = ?, note = ? WHERE id = ?",
                         [p_ts(s_["last_seen"]), p_ts(s_.get("ended_at")), p_text(s_.get("note")), p_int(s_["id"])])
        else:
            self.execute("INSERT INTO ms_session (id, mkey, session, source, branch, worktree, run_id, started_at, "
                         "last_seen, ended_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [p_int(s_["id"]), p_text(s_["mkey"]), p_text(s_["session"]), p_text(s_["source"]),
                          p_text(s_.get("branch")), p_text(s_.get("worktree")), nul(s_.get("run_id")),
                          p_ts(s_["started_at"]), p_ts(s_["last_seen"]), p_ts(s_.get("ended_at")),
                          p_text(s_.get("note"))])

    def ms_sessions(self, open_only: bool = True) -> list[dict]:
        rows = self.query("SELECT * FROM ms_session ORDER BY id DESC LIMIT 500")
        return [r for r in rows if not open_only or r["ended_at"] is None]

    def text(self, snap: int, owner: str) -> str:
        rows = self._in_snap("text_chunk", snap, "part, body", "owner = ?", [p_text(owner)], order="part")
        return "".join(r["body"] for r in rows)


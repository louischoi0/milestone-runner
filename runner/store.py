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
    # The operator's memo on a milestone (the milestone page, under the Overview): for the operator's own
    # sorting and notes. id = mkey_id(mkey); cleared by writing '', never deleted (a deleted key is not
    # inserted again before a PURGE). No session, flow or assistant reads it.
    "ms_memo": "id int64, mkey varchar(16), text varchar(3200), updated_at timestamp",
    # A milestone that asks for the operator's word: its queue item ended failed (its session wrote the
    # `stopped` marker, or its run failed). One row a milestone, id = mkey_id(mkey); a later one replaces it.
    # Kept on the milestone only: the queue goes on (scheduler.py), and the pages show it as an alert until
    # the operator answers it (queues the milestone again, sets its status, or dismisses it): cleared_at.
    "ms_attention": "id int64, mkey varchar(16), at timestamp, state varchar(16), run_id int64 NULL, "
                    "item int64 NULL, queue varchar(16) NULL, reason varchar(1024), cleared_at timestamp NULL, "
                    "cleared_by varchar(64) NULL",
    "chat_msg": "id int64, role varchar(16), text varchar(3200), text2 varchar(3200) NULL, model varchar(32) NULL, "
                "state varchar(16), created_at timestamp, actions varchar(1400) NULL",
    # Projects (runner/projects.py): what the runner works on. One row a project, a repository of it (role
    # main | sub) and a skill of a repository. These tables are the whole store's; a project's own milestones,
    # status and history are in tables of its own (PROJECT_TABLES, ProjectStore). slot: 0 = the project whose
    # tables carry no prefix (the one the runner had before projects), n = prefix p<n>_.
    # autopilot: off | on | done; ap_every: seconds between two ticks; ap_note: how the last tick ended.
    "project": "id int64, key varchar(16), name varchar(128), slot int32, created_at timestamp, "
               "goal varchar(3200), autopilot varchar(16), ap_model varchar(32) NULL, ap_every int32, "
               "ap_note varchar(1024) NULL, ap_tick_at timestamp NULL, updated_at timestamp",
    "repo": "id int64, project varchar(16), role varchar(16), name varchar(64), url varchar(512), "
            "branch varchar(64), local_dir varchar(512) NULL, scan_at timestamp NULL, "
            "scan_error varchar(512) NULL, added_at timestamp",
    # source: repo (found in the repository: .claude/skills/<name>/SKILL.md, .claude/commands/<name>.md) |
    # manual (written on the Repos page; its file is under the runner's data directory). path: the file.
    "skill": "id int64, project varchar(16), repo int64, name varchar(64), kind varchar(16), "
             "descr varchar(1024), source varchar(16), path varchar(512), enabled bool, updated_at timestamp",
    "setting": "id int64, name varchar(32), val varchar(512), updated_at timestamp",
    # A project's goals (the Goals page): the autopilot works on the first open one by pos, and goes on to the
    # next when it is reached. state: open | done | dropped; note: how it ended, or why the autopilot stopped on it.
    "goal": "id int64, project varchar(16), pos int32, text varchar(3200), state varchar(16), "
            "note varchar(1024) NULL, created_at timestamp, updated_at timestamp, done_at timestamp NULL",
}
# A project's own tables: the index of its main repository and its milestones' status and history. The first
# project's carry no prefix (the rows the runner had before projects); another's are p<slot>_<table>.
PROJECT_TABLES = ("parse_run", "milestone", "stage", "item", "issue", "text_chunk", "ms_state", "ms_event",
                  "ms_session", "ms_attention", "ms_memo", "work_summary")
GLOBAL_TABLES = ("project", "repo", "skill", "setting", "goal")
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
    # "on": when this item ends asking for the operator (failed or stopped), its queue pauses, as every
    # item did before 2026-12-05. NULL = off: the milestone is flagged (ms_attention) and the next item starts.
    ("queue_item", "blocking", "varchar(16) NULL"),
    # Which project a queue item, a run and a message of the assistant's conversation belong to (the
    # project's key); NULL = the first project, so the rows written before projects stay its own.
    ("queue_item", "project", "varchar(16) NULL"),
    ("run", "project", "varchar(16) NULL"),
    ("chat_msg", "project", "varchar(16) NULL"),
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


def _with_blocking(rows: list[dict]) -> list[dict]:
    """A queue item's `blocking` as a bool (stored "on" or NULL)."""
    for r in rows:
        r["blocking"] = r.get("blocking") in ("on", True)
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
    SPARE_TABLES = RUN_TABLES + ("ms_attention",) + GLOBAL_TABLES      # made with room for ADD COLUMN later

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
                spare = " SPARE 8" if name in self.SPARE_TABLES else ""   # room for ADD COLUMN later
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
        if r.get("project"):
            self.run_update(r["id"], project=r["project"])

    def run_set_model(self, run_id: int, model: Optional[str], used: Optional[str] = None) -> None:
        self.execute("UPDATE run SET model = ?, model_used = ? WHERE id = ?",
                     [p_text(model), p_text(used), p_int(run_id)])

    def run_update(self, run_id: int, **f) -> None:
        enc = {"session_id": p_text, "state": p_text, "outcome": lambda v: p_text(None if v is None else fit(v, 700)),
               "ended_at": p_ts, "cost": p_dec, "turns": lambda v: p_int(v, kwp.T_INT32),
               "events": p_int, "errors": lambda v: p_int(v, kwp.T_INT32), "auto_gate": p_bool,
               "model": p_text, "model_used": p_text, "worker": _p_queue, "project": p_text}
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

    def chat_set_project(self, mid: int, project: Optional[str]) -> None:
        self.execute("UPDATE chat_msg SET project = ? WHERE id = ?", [p_text(project), p_int(mid)])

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
        ids = [r["id"] for r in self.chat_messages()]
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
        if q.get("blocking"):
            self.queue_update(q["id"], blocking=True)
        if q.get("project"):
            self.queue_update(q["id"], project=q["project"])

    def queue_update(self, qid: int, **f) -> None:
        nul = lambda v: (kwp.T_INT64, 0, None) if v is None else p_int(v)
        enc = {"queue": _p_queue, "project": p_text, "blocking": lambda v: p_text("on" if v else None), "model": p_text, "billing": p_text, "resume_mode": p_text, "note": lambda v: p_text(fit(v or "", 3000)), "auto_gate": p_bool,
               "state": p_text, "position": p_int, "run_id": nul, "resume_of": nul, "started_at": p_ts,
               "ended_at": p_ts, "outcome": lambda v: p_text(None if v is None else fit(v, 700))}
        cols = [k for k in f if k in enc]
        if cols:
            self.execute("UPDATE queue_item SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ?",
                         [enc[c](f[c]) for c in cols] + [p_int(qid)])

    def queue_items(self, states: Optional[tuple] = None, queue: Optional[int] = None) -> list[dict]:
        """Items in position order; `queue` keeps one queue's items only."""
        rows = _with_blocking(_with_queue(self.query("SELECT * FROM queue_item ORDER BY position, id")))
        return [r for r in rows if (states is None or r["state"] in states)
                and (queue is None or r["queue"] == queue)]

    def queue_item(self, qid: int) -> Optional[dict]:
        rows = _with_blocking(_with_queue(self.query("SELECT * FROM queue_item WHERE id = ?", [p_int(qid)])))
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

    def ms_memo(self, mkey: str) -> Optional[dict]:
        rows = self.query("SELECT text, updated_at FROM ms_memo WHERE id = ?", [p_int(mkey_id(mkey))])
        return rows[0] if rows else None

    def ms_memo_put(self, mkey: str, text: str, at: datetime) -> None:
        vals = [p_text(fit(text, 3200)), p_ts(at)]
        if self.ms_memo(mkey) is None:
            self.execute("INSERT INTO ms_memo (id, mkey, text, updated_at) VALUES (?, ?, ?, ?)",
                         [p_int(mkey_id(mkey)), p_text(mkey), *vals])
        else:
            self.execute("UPDATE ms_memo SET text = ?, updated_at = ? WHERE id = ?", [*vals, p_int(mkey_id(mkey))])

    # -- milestones that ask for the operator (the pages' alert) -------------

    def ms_attention(self, mkey: str) -> Optional[dict]:
        rows = _with_queue(self.query("SELECT * FROM ms_attention WHERE id = ?", [p_int(mkey_id(mkey))]))
        return rows[0] if rows else None

    def ms_attentions(self, open_only: bool = True) -> list[dict]:
        """The alerts, newest first; `open_only` leaves out the ones the operator has answered."""
        rows = _with_queue(self.query("SELECT * FROM ms_attention ORDER BY id"))
        rows = [r for r in rows if not open_only or r["cleared_at"] is None]
        rows.sort(key=lambda r: r["at"], reverse=True)
        return rows

    def ms_attention_put(self, a: dict) -> None:
        """Raises the alert of a milestone; one row a milestone, so a new one takes the old one's place."""
        nul = lambda v: (kwp.T_INT64, 0, None) if v is None else p_int(v)
        vals = [p_ts(a["at"]), p_text(a["state"]), nul(a.get("run_id")), nul(a.get("item")),
                _p_queue(a.get("queue")), p_text(fit(a.get("reason") or "", 1000)), p_ts(None), p_text(None)]
        if self.query("SELECT id FROM ms_attention WHERE id = ?", [p_int(mkey_id(a["mkey"]))]):
            self.execute("UPDATE ms_attention SET at = ?, state = ?, run_id = ?, item = ?, queue = ?, reason = ?, "
                         "cleared_at = ?, cleared_by = ? WHERE id = ?", [*vals, p_int(mkey_id(a["mkey"]))])
        else:
            self.execute("INSERT INTO ms_attention (id, mkey, at, state, run_id, item, queue, reason, cleared_at, "
                         "cleared_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [p_int(mkey_id(a["mkey"])), p_text(a["mkey"]), *vals])

    def ms_attention_clear(self, mkey: str, by: str, at: datetime) -> bool:
        """Marks a milestone's open alert as answered. False when it had none."""
        rows = self.query("SELECT cleared_at FROM ms_attention WHERE id = ?", [p_int(mkey_id(mkey))])
        if not rows or rows[0]["cleared_at"] is not None:
            return False
        self.execute("UPDATE ms_attention SET cleared_at = ?, cleared_by = ? WHERE id = ?",
                     [p_ts(at), p_text(fit(by, 60)), p_int(mkey_id(mkey))])
        return True

    def ms_stamps(self, mkey: str) -> dict:
        """When the milestone's steps were recorded, for the times beside the pages' tags: `opened`, `landed`
        and `closed` (the latest of each), and per stage its first `started` and `landed`. A stage recorded
        landed and then un-landed has no landed time."""
        rows = self.query("SELECT at, kind, stage FROM ms_event WHERE mkey = ? ORDER BY id", [p_text(mkey)])
        out: dict = {"opened": None, "landed": None, "closed": None, "stages": {}}
        for r in rows:
            k, sid = r["kind"], r["stage"]
            if k in ("opened", "landed", "closed"):
                out[k] = r["at"]
            elif k in ("stage-started", "stage-landed", "stage-unlanded") and sid:
                st = out["stages"].setdefault(sid, {"started": None, "landed": None})
                if k == "stage-started":
                    st["started"] = st["started"] or r["at"]
                elif k == "stage-landed":
                    st["landed"] = st["landed"] or r["at"]
                else:
                    st["landed"] = None
        return out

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


    # -- projects, their repositories and skills (runner/projects.py) --------

    def has_projects(self) -> bool:
        return True

    def project_rows(self) -> list[dict]:
        return self.query("SELECT * FROM project ORDER BY id")

    def project_insert(self, p: dict) -> None:
        self.execute("INSERT INTO project (id, key, name, slot, created_at, goal, autopilot, ap_model, ap_every, "
                     "ap_note, ap_tick_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(p["id"]), p_text(p["key"]), p_text(fit(p["name"], 120)), p_int(p["slot"], kwp.T_INT32),
                      p_ts(p["created_at"]), p_text(fit(p.get("goal") or "", 3200)), p_text(p.get("autopilot") or "off"),
                      p_text(p.get("ap_model")), p_int(int(p.get("ap_every") or 0), kwp.T_INT32),
                      p_text(None), p_ts(None), p_ts(p["created_at"])])

    def project_update(self, key: str, **f) -> None:
        enc = {"name": lambda v: p_text(fit(v, 120)), "goal": lambda v: p_text(fit(v or "", 3200)),
               "autopilot": p_text, "ap_model": p_text, "ap_every": lambda v: p_int(int(v), kwp.T_INT32),
               "ap_note": lambda v: p_text(None if v is None else fit(v, 1000)), "ap_tick_at": p_ts,
               "updated_at": p_ts}
        cols = [k for k in f if k in enc]
        if cols:
            self.execute("UPDATE project SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE key = ?",
                         [enc[c](f[c]) for c in cols] + [p_text(key)])

    def repo_rows(self, project: Optional[str] = None) -> list[dict]:
        if project is None:
            return self.query("SELECT * FROM repo ORDER BY id")
        return self.query("SELECT * FROM repo WHERE project = ? ORDER BY id", [p_text(project)])

    def repo_row(self, rid: int) -> Optional[dict]:
        rows = self.query("SELECT * FROM repo WHERE id = ?", [p_int(rid)])
        return rows[0] if rows else None

    def repo_insert(self, r: dict) -> None:
        self.execute("INSERT INTO repo (id, project, role, name, url, branch, local_dir, scan_at, scan_error, "
                     "added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(r["id"]), p_text(r["project"]), p_text(r["role"]), p_text(r["name"]), p_text(r["url"]),
                      p_text(r["branch"]), p_text(r.get("local_dir") or None), p_ts(None), p_text(None),
                      p_ts(r["added_at"])])

    def repo_update(self, rid: int, **f) -> None:
        enc = {"role": p_text, "name": p_text, "url": p_text, "branch": p_text,
               "local_dir": lambda v: p_text(v or None), "scan_at": p_ts,
               "scan_error": lambda v: p_text(None if not v else fit(v, 500))}
        cols = [k for k in f if k in enc]
        if cols:
            self.execute("UPDATE repo SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ?",
                         [enc[c](f[c]) for c in cols] + [p_int(rid)])

    def repo_delete(self, rid: int) -> None:
        for s_ in self.skill_rows(repo=rid):
            self.skill_delete(s_["id"])
        self.execute("DELETE FROM repo WHERE id = ?", [p_int(rid)])

    def skill_rows(self, project: Optional[str] = None, repo: Optional[int] = None) -> list[dict]:
        if repo is not None:
            return self.query("SELECT * FROM skill WHERE repo = ? ORDER BY id", [p_int(repo)])
        if project is not None:
            return self.query("SELECT * FROM skill WHERE project = ? ORDER BY id", [p_text(project)])
        return self.query("SELECT * FROM skill ORDER BY id")

    def skill_row(self, sid: int) -> Optional[dict]:
        rows = self.query("SELECT * FROM skill WHERE id = ?", [p_int(sid)])
        return rows[0] if rows else None

    def skill_insert(self, k: dict) -> None:
        self.execute("INSERT INTO skill (id, project, repo, name, kind, descr, source, path, enabled, updated_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(k["id"]), p_text(k["project"]), p_int(k["repo"]), p_text(k["name"]), p_text(k["kind"]),
                      p_text(fit(k.get("descr") or "", 1000)), p_text(k["source"]), p_text(k["path"]),
                      p_bool(bool(k.get("enabled", True))), p_ts(k["updated_at"])])

    def skill_update(self, sid: int, **f) -> None:
        enc = {"descr": lambda v: p_text(fit(v or "", 1000)), "enabled": p_bool, "path": p_text,
               "updated_at": p_ts, "kind": p_text}
        cols = [k for k in f if k in enc]
        if cols:
            self.execute("UPDATE skill SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ?",
                         [enc[c](f[c]) for c in cols] + [p_int(sid)])

    def skill_delete(self, sid: int) -> None:
        self.execute("DELETE FROM skill WHERE id = ?", [p_int(sid)])

    def goal_rows(self, project: str) -> list[dict]:
        return self.query("SELECT * FROM goal WHERE project = ? ORDER BY pos, id", [p_text(project)])

    def goal_row(self, gid: int) -> Optional[dict]:
        rows = self.query("SELECT * FROM goal WHERE id = ?", [p_int(gid)])
        return rows[0] if rows else None

    def goal_insert(self, g: dict) -> None:
        self.execute("INSERT INTO goal (id, project, pos, text, state, note, created_at, updated_at, done_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [p_int(g["id"]), p_text(g["project"]), p_int(int(g["pos"]), kwp.T_INT32),
                      p_text(fit(g["text"], 3200)), p_text(g.get("state") or "open"), p_text(None),
                      p_ts(g["created_at"]), p_ts(g["created_at"]), p_ts(None)])

    def goal_update(self, gid: int, **f) -> None:
        enc = {"pos": lambda v: p_int(int(v), kwp.T_INT32), "text": lambda v: p_text(fit(v, 3200)),
               "state": p_text, "note": lambda v: p_text(None if not v else fit(v, 1000)),
               "updated_at": p_ts, "done_at": p_ts}
        cols = [k for k in f if k in enc]
        if cols:
            self.execute("UPDATE goal SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ?",
                         [enc[c](f[c]) for c in cols] + [p_int(gid)])

    def goal_delete(self, gid: int) -> None:
        self.execute("DELETE FROM goal WHERE id = ?", [p_int(gid)])

    @staticmethod
    def _setting_id(name: str) -> int:
        return int.from_bytes(hashlib.sha256(name.encode()).digest()[:5], "big") + 1

    def setting(self, name: str) -> Optional[str]:
        rows = self.query("SELECT val FROM setting WHERE id = ?", [p_int(self._setting_id(name))])
        return rows[0]["val"] if rows else None

    def setting_put(self, name: str, val: str, at: datetime) -> None:
        sid = self._setting_id(name)
        if self.query("SELECT id FROM setting WHERE id = ?", [p_int(sid)]):
            self.execute("UPDATE setting SET val = ?, updated_at = ? WHERE id = ?", [p_text(val), p_ts(at), p_int(sid)])
        else:
            self.execute("INSERT INTO setting (id, name, val, updated_at) VALUES (?, ?, ?, ?)",
                         [p_int(sid), p_text(name), p_text(val), p_ts(at)])

    def view(self, key: str, slot: int, first: bool) -> "ProjectStore":
        return ProjectStore(self, key, slot, first)


_TABLE_REF = re.compile(r"\b(FROM|INTO|UPDATE|TABLE)\s+(" + "|".join(PROJECT_TABLES) + r")\b")


class ProjectStore(Store):
    """One project's view of the store, on the store's own connection.

    Its own tables (PROJECT_TABLES) are the store's with the project's prefix: the statement's table names
    are rewritten on the way out, so every read and write of milestones, status, history and alerts above
    works on the project's rows. The tables of the queues and the runs are the whole store's (a queue and
    its worker serve every project); there the view keeps to the rows that carry its project and stamps the
    ones it writes. The first project (slot 0) has no prefix and owns the rows that carry no project."""

    def __init__(self, root: Store, key: str, slot: int, first: bool):
        self.root, self.project_key, self.slot, self.first = root, key, int(slot), bool(first)
        self.prefix = "" if not self.slot else f"p{self.slot}_"
        self.host, self.port, self.timeout = root.host, root.port, root.timeout
        self._lock = root._lock

    def execute(self, sql: str, params: Optional[list] = None) -> tuple[list[dict], int]:
        if self.prefix:
            sql = _TABLE_REF.sub(lambda m: f"{m.group(1)} {self.prefix}{m.group(2)}", sql)
        return self.root.execute(sql, params)

    def close(self) -> None:
        pass            # the connection is the store's

    def tables(self) -> set[str]:
        return self.root.tables()

    def ensure_schema(self) -> list[str]:
        """The project's own tables. The whole store's tables are made by the store (Store.ensure_schema)."""
        have, made = self.root.tables(), []
        for name in PROJECT_TABLES:
            if self.prefix + name not in have:
                spare = " SPARE 8" if name in self.SPARE_TABLES else ""
                self.execute(f"CREATE TABLE {name} ({SCHEMA[name]}) BTREE{spare}")
                made.append(self.prefix + name)
        return made

    # -- the whole store's rows that are this project's ------------------------

    def _stamp(self) -> Optional[str]:
        return None if self.first else self.project_key

    def owns(self, row: Optional[dict]) -> bool:
        if row is None:
            return False
        p = row.get("project")
        return self.first if not p else p == self.project_key

    def runs(self, mkey: Optional[str] = None, limit: int = 200) -> list[dict]:
        return [r for r in self.root.runs(mkey, max(int(limit), 1) * 4) if self.owns(r)][:int(limit)]

    def run(self, run_id: int) -> Optional[dict]:
        r = self.root.run(run_id)
        return r if self.owns(r) else None

    def run_insert(self, r: dict) -> None:
        self.root.run_insert({**r, "project": self._stamp()})

    def queue_items(self, states: Optional[tuple] = None, queue: Optional[int] = None) -> list[dict]:
        return [i for i in self.root.queue_items(states, queue) if self.owns(i)]

    def queue_item(self, qid: int) -> Optional[dict]:
        i = self.root.queue_item(qid)
        return i if self.owns(i) else None

    def queue_insert(self, q: dict) -> None:
        self.root.queue_insert({**q, "project": self._stamp()})

    def chat_messages(self) -> list[dict]:
        return [m for m in self.root.chat_messages() if self.owns(m)]

    def chat_get(self, mid: int) -> Optional[dict]:
        m = self.root.chat_get(mid)
        return m if self.owns(m) else None

    def chat_insert(self, m: dict) -> None:
        self.root.chat_insert(m)
        if self._stamp():
            self.root.chat_set_project(m["id"], self._stamp())

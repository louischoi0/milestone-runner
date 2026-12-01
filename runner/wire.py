"""The wire format between the main process and its workers: JSON over HTTP,
with timestamps kept as timestamps, and a fingerprint of the code so that a
worker running other code than main is refused (the tool policy is judged in
the worker; it must be main's policy)."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

TOKEN_HEADER = "x-worker-token"
MSYNC_HEADER = "x-msync-token"


def _enc(o: Any):
    if isinstance(o, datetime):
        return {"$dt": o.isoformat()}
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


def _dec(d: dict):
    if len(d) == 1 and "$dt" in d:
        return datetime.fromisoformat(d["$dt"])
    return d


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=_enc)


def loads(text) -> Any:
    return json.loads(text, object_hook=_dec)


_fp: list = []


def fingerprint() -> str:
    """A hash of the runner's Python sources: equal on main and on a worker
    exactly when they run the same code."""
    if not _fp:
        h = hashlib.sha256()
        root = Path(__file__).parent
        for f in sorted(root.glob("*.py")):
            h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
        _fp.append(h.hexdigest()[:16])
    return _fp[0]


def msync_token(worker_token: str) -> str:
    """What a session of a worker shows main to report milestone status
    (bin/msync). Derived from the worker's token and good for the status
    API only, so the worker's token itself never enters a session."""
    return hmac.new(worker_token.encode(), b"msync-v1", hashlib.sha256).hexdigest()

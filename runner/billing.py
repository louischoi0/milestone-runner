"""Which credential a run uses: the Claude subscription login or an API key.

The choice is per work item (a run or a queue item): `subscription` runs the
CLI on its claude.ai login, drawn from the plan's usage limit; `api` runs it
on an Anthropic API key, billed per token as credits.

The key itself is server-side only. It lives in a file the operator creates
on the host (default ~/.config/milestone-runner/anthropic.key); the web
cannot set, read or show it, only choose whether a run uses it. The file is
read when a session starts (so a rotated key applies without a restart),
refused unless it is a regular file owned by this user with no group/other
access, and the key reaches nothing but the CLI child's environment.

The keys form a chain: the main key (slot 0), then an optional fallback key
(slot 1, default ~/.config/milestone-runner/anthropic-fallback.key). A session
whose credit runs out (the CLI's `billing_error`) is handed off to a new one on
the next link: main key -> fallback key -> the subscription (runner/executor.py).
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Optional

MODES = ("subscription", "api")
_KEY = re.compile(r"^sk-ant-[A-Za-z0-9_\-]{20,300}$")


def check_mode(mode: Optional[str]) -> str:
    mode = (mode or "subscription").strip().lower()
    if mode not in MODES:
        raise ValueError(f"billing must be one of {', '.join(MODES)}")
    return mode


class ApiKey:
    def __init__(self, path: Path, fallback: Optional[Path] = None):
        self.path = Path(path)
        self.fallback = Path(fallback) if fallback else None

    def _load(self, slot: int = 0) -> tuple[Optional[str], str]:
        """(key, why-not) of the key in that slot. The reason never contains the key."""
        path = self.path if slot == 0 else self.fallback
        if path is None:
            return None, "no fallback key file configured"
        try:
            st = os.lstat(path)
        except OSError:
            return None, f"no key file at {path}"
        if not stat.S_ISREG(st.st_mode):
            return None, "the key file is not a regular file (symlinks are refused)"
        if st.st_uid != os.getuid():
            return None, "the key file is not owned by the runner's user"
        if st.st_mode & 0o077:
            return None, "the key file is readable by group/others; chmod 600 it"
        try:
            key = path.read_text().strip()
        except OSError:
            return None, "the key file cannot be read"
        if not _KEY.match(key):
            return None, "the key file does not hold an Anthropic API key (sk-ant-...)"
        return key, ""

    def status(self) -> dict:
        key, why = self._load()
        return {"available": key is not None, "problem": None if key else why,
                "fallback": self.has(1)}

    def has(self, slot: int) -> bool:
        return self._load(slot)[0] is not None

    def env(self, mode: str, slot: int = 0) -> dict[str, str]:
        """The credential variables for a new session. Subscription mode
        blanks them, so a key that leaks into the service environment cannot
        switch a run to per-token billing."""
        if check_mode(mode) == "api":
            key, why = self._load(slot)
            if key is None:
                raise ValueError(f"api billing is not available: {why}")
            return {"ANTHROPIC_API_KEY": key, "ANTHROPIC_AUTH_TOKEN": ""}
        return {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}

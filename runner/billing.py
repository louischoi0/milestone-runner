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
    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> tuple[Optional[str], str]:
        """(key, why-not). The reason never contains the key."""
        try:
            st = os.lstat(self.path)
        except OSError:
            return None, f"no key file at {self.path}"
        if not stat.S_ISREG(st.st_mode):
            return None, "the key file is not a regular file (symlinks are refused)"
        if st.st_uid != os.getuid():
            return None, "the key file is not owned by the runner's user"
        if st.st_mode & 0o077:
            return None, "the key file is readable by group/others; chmod 600 it"
        try:
            key = self.path.read_text().strip()
        except OSError:
            return None, "the key file cannot be read"
        if not _KEY.match(key):
            return None, "the key file does not hold an Anthropic API key (sk-ant-...)"
        return key, ""

    def status(self) -> dict:
        key, why = self._load()
        return {"available": key is not None, "problem": None if key else why}

    def env(self, mode: str) -> dict[str, str]:
        """The credential variables for a new session. Subscription mode
        blanks them, so a key that leaks into the service environment cannot
        switch a run to per-token billing."""
        if check_mode(mode) == "api":
            key, why = self._load()
            if key is None:
                raise ValueError(f"api billing is not available: {why}")
            return {"ANTHROPIC_API_KEY": key, "ANTHROPIC_AUTH_TOKEN": ""}
        return {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}

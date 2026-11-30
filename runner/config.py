"""Runner configuration, read from the environment.

Every path defaults to a disk location under $HOME (never /tmp, which is
tmpfs on the operator's host).
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


@dataclass(frozen=True)
class Config:
    repo_url: str
    branch: str
    github_web: str
    data_dir: Path
    store_host: str
    store_port: int
    web_host: str
    web_port: int
    api_key: str | None
    fetch_interval_s: int
    keep_snapshots: int

    @property
    def mirror_dir(self) -> Path:
        return self.data_dir / "mirror.git"

    @property
    def store_dir(self) -> Path:
        return self.data_dir / "store"

    @property
    def web_is_loopback(self) -> bool:
        if self.web_host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.web_host).is_loopback
        except ValueError:
            return False


def load() -> Config:
    home = Path.home()
    api_key = os.environ.get("RUNNER_API_KEY") or None
    return Config(
        repo_url=_env("RUNNER_REPO_URL", "https://github.com/louischoi0/ckdbs.git"),
        branch=_env("RUNNER_BRANCH", "dev"),
        github_web=_env("RUNNER_GITHUB_WEB", "https://github.com/louischoi0/ckdbs").rstrip("/"),
        data_dir=Path(_env("RUNNER_DATA_DIR", str(home / "bench-runs" / "orchestration" / "runtime"))),
        store_host=_env("RUNNER_STORE_HOST", "127.0.0.1"),
        store_port=int(_env("RUNNER_STORE_PORT", "15440")),
        web_host=_env("RUNNER_WEB_HOST", "127.0.0.1"),
        web_port=int(_env("RUNNER_WEB_PORT", "8740")),
        api_key=api_key,
        fetch_interval_s=int(_env("RUNNER_FETCH_INTERVAL_S", "60")),
        keep_snapshots=int(_env("RUNNER_KEEP_SNAPSHOTS", "3")),
    )

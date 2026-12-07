"""① Repo sync: a bare mirror holding only `origin/<branch>` (dev).

`main` is never fetched: progress is read from dev alone
(ckdbs docs/rules/rule-dev-branch.md rule 7). Files are read with
`git show <sha>:<path>` from the fetched commit, never from a work tree.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path


class RepoError(RuntimeError):
    pass


class Mirror:
    def __init__(self, path: Path, url: str, branch: str):
        self.path = Path(path)
        self.url = url
        self.branch = branch
        self.ref = f"refs/remotes/origin/{branch}"

    def _git(self, *args: str, check: bool = True, timeout: int = 600) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            timeout=timeout,
            env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(Path.home())},
        )
        if check and proc.returncode != 0:
            raise RepoError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
        return proc

    def ensure(self) -> None:
        if (self.path / "HEAD").exists():
            return
        self.path.mkdir(parents=True, exist_ok=True)
        self._git("init", "--bare", "-q")
        self._git("remote", "add", "origin", self.url)

    def fetch(self) -> str:
        """Fetches `origin/<branch>` and returns its commit sha."""
        self.ensure()
        self._git("fetch", "-q", "--no-tags", "--prune", "origin",
                  f"+refs/heads/{self.branch}:{self.ref}")
        return self.head()

    def head(self) -> str:
        return self._git("rev-parse", self.ref).stdout.decode().strip()

    def show(self, sha: str, path: str) -> str | None:
        proc = self._git("show", f"{sha}:{path}", check=False)
        if proc.returncode != 0:
            return None
        return proc.stdout.decode("utf-8", errors="replace")

    def line_times(self, sha: str, path: str) -> dict[int, datetime]:
        """Line number (1-based) -> the author time of the commit that last changed that line of `path` as it
        is at `sha` (git blame). {} when the file is not there."""
        proc = self._git("blame", "--line-porcelain", sha, "--", path, check=False, timeout=30)
        if proc.returncode != 0:
            return {}
        out: dict[int, datetime] = {}
        line, at = 0, None
        for raw in proc.stdout.decode("utf-8", errors="replace").split("\n"):
            if raw.startswith("\t"):                # the line's own text ends its header
                if line and at is not None:
                    out[line] = at
                line, at = 0, None
            elif raw.startswith("author-time "):
                try:
                    at = datetime.fromtimestamp(int(raw.split()[1]), timezone.utc)
                except (ValueError, IndexError):
                    at = None
            elif not line:
                head = raw.split()
                # "<40-hex sha> <line in the original> <line in the final file> [<lines in the group>]"
                if len(head) >= 3 and len(head[0]) == 40 and head[2].isdigit():
                    line = int(head[2])
        return out

    def ls_tree(self, sha: str, path: str) -> list[str]:
        """The files under `path` at `sha`, as repository paths. [] when there is none."""
        proc = self._git("ls-tree", "-r", "--name-only", "-z", sha, "--", path, check=False, timeout=30)
        if proc.returncode != 0:
            return []
        return [f for f in proc.stdout.decode("utf-8", errors="replace").split("\0") if f]

    def reader(self, sha: str):
        return lambda path: self.show(sha, path)

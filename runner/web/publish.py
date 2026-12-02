"""PUBLISH: the header icon that merges the latest `dev` into `main` and pushes it.

The operator's click and Confirm are the operator's word for this one merge
(ckdbs docs/rules/rule-dev-branch.md rule 8: main <-> dev is the operator's).
A Claude session does the git work in its own clone, under the rule's
commands, and may push only `main` and `dev` of origin, never forced. The
result is not taken from the session's text: afterwards origin's refs are
read and checked. A failure keeps the whole log for the page.

A run's own sessions stay refused a push to main (policy.py); this session
has its own permission callback (publish_decision) and nothing else shares it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

MAX_LINES = 600
MAX_LINE = 600
MAX_TURNS = 40
TOOLS = ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
READ_GIT = {"status", "log", "diff", "show", "fetch", "rev-parse", "rev-list", "merge-base", "ls-remote", "branch",
            "remote", "diff-tree", "ls-files", "shortlog", "cat-file", "config", "stash"}
WRITE_GIT = {"switch", "checkout", "merge", "add", "commit", "restore", "reset", "push"}
BAD_FLAGS = ("--force", "-f", "--force-with-lease", "--mirror", "--delete", "-d", "--no-verify", "--tags", "--hard")
_OPS = set("();<>|&")


def publish_decision(tool: str, inp: dict, root: Path) -> tuple[bool, str]:
    """(allowed, reason). Files only inside the clone; Bash only plain git (and scripts/test.sh), no shell operators."""
    if tool in ("Read", "Glob", "Grep"):
        return True, ""
    if tool in ("Edit", "Write"):
        p = Path(str(inp.get("file_path") or "")).resolve()
        if root.resolve() in p.parents and ".git" not in p.relative_to(root.resolve()).parts:
            return True, ""
        return False, "files may be written inside the publish clone only"
    if tool != "Bash":
        return False, f"{tool} is not available to the publish session"
    cmd = str(inp.get("command") or "")
    if "$(" in cmd or "`" in cmd or "\n" in cmd.strip():
        return False, "no command substitution or several lines"
    try:
        lx = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        toks = list(lx)
    except ValueError as e:
        return False, f"cannot read the command: {e}"
    if not toks or any(t and set(t) <= _OPS for t in toks):
        return False, "one plain command only: no pipes, ;, &&, redirects"
    if toks[0] == "scripts/test.sh":
        return True, ""
    if toks[0] != "git":
        return False, "only git (and scripts/test.sh) may be run"
    rest = toks[1:]
    if rest[:1] in (["-C"], ["-c"]):         # a path or a config switch changes what git reads or runs
        return False, "git -C / -c is not allowed"
    sub = rest[0] if rest else ""
    args = rest[1:]
    if any(a.startswith(("--output", "--exec", "--upload-pack", "--receive-pack", "--ext-diff", "--textconv")) or a in
           ("--set-upstream-to", "--unset-upstream", "--edit-description") for a in args) or \
            (sub == "branch" and any(a in ("-D", "-d", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy") for a in args)):
        return False, "that git option is not allowed"
    if sub in READ_GIT:
        if sub in ("config", "stash", "remote") and (not args or args[0] not in ("--get", "-l", "--list", "show", "list",
                                                                            "get-url", "-v")):
            return False, f"git {sub} {args[0] if args else ''} is not allowed".replace("  ", " ")
        return True, ""
    if sub not in WRITE_GIT:
        return False, f"git {sub} is not allowed"
    if any(a in BAD_FLAGS or a.startswith("+") or a.startswith("--force") for a in args):
        return False, "forced, destructive or hook-skipping flags are refused"
    if sub == "push":
        if args in (["origin", "main"], ["origin", "dev"]):
            return True, ""
        return False, "the only pushes allowed are `git push origin main` and `git push origin dev`"
    if sub == "reset":
        return False, "git reset is not allowed"
    return True, ""


SYSTEM = """You publish the latest `dev` of this repository to `main` on origin, for the operator who pressed Confirm.
You work in the clone you are in. Follow ckdbs docs/rules/rule-dev-branch.md, rule 8 and its Commands, exactly:

  git fetch origin
  git switch main && git merge --ff-only origin/main
  git merge --no-ff origin/dev -m "Merge dev into main"
  git push origin main
  if origin/main had commits that origin/dev lacked before the merge:  git switch dev && git merge origin/dev && git merge origin/main && git push origin dev

Rules: never force, never skip hooks, never rewrite history, never push anything but `main` and `dev`.
A conflict you can resolve with certainty (generated registers, a line both sides touched the same way) you resolve and
commit; a conflict that needs a judgment about what the code should do, you abort (`git merge --abort`), push nothing,
and say so. If any step fails, stop, push nothing further, and say what failed with the exact error text.
If a push is rejected, fetch and retry the merge once; if it is rejected again, stop.
Say in one line before each step what you are doing. Your last line must be exactly one of
`PUBLISH-RESULT: ok <sha of main>` or `PUBLISH-RESULT: failed <one-line reason>`. The page checks origin itself."""


def _git(root: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=timeout, env=env)


class Publisher:
    def __init__(self, repo_url: str, data_dir: Path, cli_path: Optional[str] = None, model: str = "sonnet",
                 busy_runs=lambda: 0):
        self.repo_url, self.cli_path, self.model = repo_url, cli_path, model
        self.root = Path(data_dir) / "publish" / "ckdbs"
        self.logfile = Path(data_dir) / "publish" / "last.log"
        self.busy_runs = busy_runs
        self.state = "idle"                   # idle | running | ok | failed
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.lines: list[str] = []
        self.error: Optional[str] = None
        self.result: Optional[dict] = None
        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    # -- reading origin ---------------------------------------------------------

    def _ensure_clone(self) -> None:
        if not (self.root / ".git").exists():
            self.root.parent.mkdir(parents=True, exist_ok=True)
            p = subprocess.run(["git", "clone", "--quiet", self.repo_url, str(self.root)], capture_output=True, text=True,
                               timeout=600, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
            if p.returncode:
                raise RuntimeError(f"clone failed: {p.stderr.strip()[:400]}")

    def refs(self) -> dict:
        """Fetch and read origin/main and origin/dev."""
        self._ensure_clone()
        f = _git(self.root, "fetch", "--quiet", "origin", "main", "dev")
        if f.returncode:
            raise RuntimeError(f"fetch failed: {f.stderr.strip()[:400]}")
        rev = lambda r: _git(self.root, "rev-parse", r).stdout.strip()
        main, dev = rev("origin/main"), rev("origin/dev")
        ahead = int(_git(self.root, "rev-list", "--count", "origin/main..origin/dev").stdout.strip() or 0)
        behind = int(_git(self.root, "rev-list", "--count", "origin/dev..origin/main").stdout.strip() or 0)
        subj = _git(self.root, "log", "--format=%h %s", "-8", "origin/main..origin/dev").stdout.strip().splitlines()
        return {"main": main, "dev": dev, "ahead": ahead, "behind": behind, "subjects": subj}

    def preview(self) -> dict:
        try:
            r = self.refs()
        except Exception as e:
            return {"can_publish": False, "lines": [f"origin을 확인하지 못했습니다: {e}"], "state": self.state}
        lines = [f"origin/dev {r['dev'][:9]} → origin/main {r['main'][:9]}: main에 없는 dev 커밋 {r['ahead']}개."]
        lines += ["  " + s for s in r["subjects"]]
        if r["ahead"] > 8:
            lines.append(f"  … 외 {r['ahead'] - 8}개")
        if r["behind"]:
            lines.append(f"main에만 있는 커밋이 {r['behind']}개 있습니다. 병합 뒤 dev에도 main을 되병합해 푸시합니다.")
        n = self.busy_runs()
        if n:
            lines.append(f"실행 중인 세션이 {n}개 있습니다. dev에 새 커밋이 올라오는 중일 수 있으며, 병합은 지금 보이는 dev 기준입니다.")
        if self.state == "running":
            lines.append("이미 게시가 진행 중입니다.")
        can = r["ahead"] > 0 and self.state != "running"
        if r["ahead"] == 0:
            lines.append("main이 이미 dev를 모두 포함합니다. 할 일이 없습니다.")
        return {"can_publish": can, "lines": lines, "state": self.state, "refs": {"main": r["main"], "dev": r["dev"]}}

    # -- the session -------------------------------------------------------------

    def status(self, since: int = 0) -> dict:
        return {"state": self.state, "started_at": self.started_at, "ended_at": self.ended_at, "error": self.error,
                "result": self.result, "total": len(self.lines), "lines": self.lines[since:]}

    def _add(self, text: str) -> None:
        for l in str(text).splitlines() or [""]:
            self.lines.append(l[:MAX_LINE])
        del self.lines[:-MAX_LINES]
        try:
            self.logfile.parent.mkdir(parents=True, exist_ok=True)
            with self.logfile.open("a") as f:
                f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {text}\n")
        except OSError:
            pass

    async def start(self) -> bool:
        async with self._lock:
            if self.state == "running":
                return False
            self.state, self.error, self.result, self.lines = "running", None, None, []
            self.started_at, self.ended_at = time.time(), None
            try:
                self.logfile.parent.mkdir(parents=True, exist_ok=True)
                self.logfile.write_text("")
            except OSError:
                pass
            self._task = asyncio.create_task(self._run())
            return True

    async def _run(self) -> None:
        try:
            before = await asyncio.to_thread(self.refs)
            self._add(f"start: origin/main {before['main'][:9]}, origin/dev {before['dev'][:9]}, dev ahead {before['ahead']}")
            await self._session()
            after = await asyncio.to_thread(self.refs)
            contained = _git(self.root, "merge-base", "--is-ancestor", before["dev"], "origin/main").returncode == 0
            self.result = {"main": after["main"], "dev": after["dev"], "dev_in_main": contained}
            if contained and after["main"] != before["main"]:
                self.state = "ok"
                self._add(f"verified on origin: main {after['main'][:9]} contains dev {before['dev'][:9]}")
            else:
                raise RuntimeError("origin/main does not contain the dev that was to be published "
                                   f"(main {after['main'][:9]}, dev was {before['dev'][:9]}); see the log above")
        except asyncio.CancelledError:
            self.error = "cancelled (the runner stopped); origin may be partly updated: check origin/main"
            self.state = "failed"
            raise
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self._add("FAILED: " + self.error)
            self.state = "failed"
        finally:
            self.ended_at = time.time()

    async def _session(self) -> None:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
                                      PermissionResultDeny, ResultMessage, TextBlock, ToolUseBlock)

        async def can_use(tool: str, inp: dict, ctx) -> Any:
            ok, why = publish_decision(tool, inp, self.root)
            if ok:
                return PermissionResultAllow()
            self._add(f"refused {tool}: {why}  [{str(inp.get('command') or inp.get('file_path') or '')[:160]}]")
            return PermissionResultDeny(message=why)

        opts = ClaudeAgentOptions(
            cwd=str(self.root), tools=TOOLS, allowed_tools=[], can_use_tool=can_use, setting_sources=[],
            system_prompt=SYSTEM, model=self.model, max_turns=MAX_TURNS, cli_path=self.cli_path,
            env={"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
            stderr=lambda l: self._add("[cli] " + l))
        last = ""
        async with ClaudeSDKClient(options=opts) as client:
            await client.query("Publish dev to main now, as instructed.")
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            last = b.text
                            self._add(b.text.strip())
                        elif isinstance(b, ToolUseBlock):
                            inp = b.input or {}
                            self._add("$ " + str(inp.get("command") or inp.get("file_path") or b.name))
                elif isinstance(msg, ResultMessage) and msg.is_error:
                    raise RuntimeError(f"the session ended with an error: {msg.result or msg.subtype}")
        m = re.search(r"PUBLISH-RESULT:\s*(ok|failed)\s*(.*)", last)
        if m and m.group(1) == "failed":
            raise RuntimeError("the session reported: " + (m.group(2) or "failed"))

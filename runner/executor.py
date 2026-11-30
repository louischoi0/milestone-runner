"""⑤ Executor (R1): one Claude Code session per run, started from the web.

A run is a ClaudeSDKClient streaming session in the milestone's worktree
(`<ckdbs>/.claude/worktrees/wf-<id>`, branch `wf-<id>` cut from origin/dev,
rule-dev-branch.md). The operator can interrupt it, send it a prompt at any
time, answer the approvals the policy holds, and stop it. Every message is
kept in memory for the live view and written to the kdbs `event` table.

One run at a time on the host (N2). Limits per run (N3): turns, cost, wall
clock; exceeding one stops the turn and leaves the run waiting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .policy import Decision, describe, tool_decision
from .store import Store, mask_secrets

log = logging.getLogger("runner.executor")

ACTIVE_STATES = ("starting", "running", "waiting", "interrupted", "idle")


@dataclass
class Limits:
    max_turns: int = 300
    max_budget_usd: float = 25.0
    max_wall_s: int = 4 * 3600


@dataclass
class Approval:
    id: int
    tool: str
    ask: str
    reason: str
    asked_at: datetime
    future: asyncio.Future
    answer: Optional[str] = None
    note: str = ""


@dataclass
class Run:
    id: int
    mkey: str
    mid: str
    sid: str
    order_path: str
    branch: str
    worktree: str
    prompt: str
    started_at: datetime
    resumed_from: Optional[int] = None
    resume_session: Optional[str] = None
    session_id: Optional[str] = None
    state: str = "starting"
    outcome: Optional[str] = None
    cost: Optional[float] = None
    turns: Optional[int] = None
    errors: int = 0
    ended_at: Optional[datetime] = None
    events: list[dict] = field(default_factory=list)
    approvals: dict[int, Approval] = field(default_factory=dict)
    subscribers: set = field(default_factory=set)
    commands: Optional[asyncio.Queue] = None
    task: Optional[asyncio.Task] = None
    last_error: Optional[str] = None

    def summary(self) -> dict:
        return {
            "id": self.id, "mkey": self.mkey, "sid": self.sid, "branch": self.branch,
            "worktree": self.worktree, "session_id": self.session_id, "state": self.state,
            "outcome": self.outcome, "cost": self.cost, "turns": self.turns, "errors": self.errors,
            "started_at": self.started_at.isoformat(), "ended_at": self.ended_at and self.ended_at.isoformat(),
            "pending": [{"id": a.id, "tool": a.tool, "ask": a.ask, "reason": a.reason}
                        for a in self.approvals.values() if a.answer is None],
            "last_error": self.last_error, "events": len(self.events),
        }


def build_prompt(mid: str, sid: str, order_path: str, worktree: str, branch: str, note: str) -> str:
    """The fixed, short stage prompt of §3.5. The work order and CLAUDE.md
    carry everything else."""
    lines = [
        f"Run workflow mode on milestone {mid}, work order `{order_path}`, stage {sid}.",
        f"This session already runs in the milestone's worktree `{worktree}` on branch `{branch}`, "
        "cut from origin/dev (docs/rules/rule-dev-branch.md); do not create or enter another worktree.",
        "Follow CLAUDE.md's Session Workflow and docs/rules/rule-workflow-mode.md as written.",
        "Stop and report at the land step: what the review found, what the suite showed, what the merge "
        "resolved. Do not merge into dev or push dev without the operator's word; never push main.",
        "When you need the operator, write the question as plain text and end the turn; the answer "
        "arrives as the next prompt.",
    ]
    if note.strip():
        lines.append("Operator note: " + note.strip())
    return "\n".join(lines)


class Executor:
    def __init__(self, store: Store, ckdbs_dir: Path, limits: Limits, cli_path: Optional[str] = None):
        self.store = store
        self.ckdbs = Path(ckdbs_dir)
        self.limits = limits
        self.cli_path = cli_path
        self.runs: dict[int, Run] = {}
        self._ids_ready = False
        self._next_event = 1
        self._next_approval = 1

    # -- ids, bookkeeping ----------------------------------------------------

    def _init_ids(self) -> None:
        if not self._ids_ready:
            self._next_event = self.store.max_id("event") + 1
            self._next_approval = self.store.max_id("approval") + 1
            self._ids_ready = True

    def recover(self) -> int:
        """Runs left active by a crash or restart are marked `lost`; their
        session can be resumed from the page (F10)."""
        n = 0
        for r in self.store.runs(limit=50):
            if r["state"] in ACTIVE_STATES:
                self.store.run_update(r["id"], state="lost", ended_at=datetime.now(timezone.utc),
                                      outcome="the runner restarted while this run was active; resume it")
                n += 1
        return n

    def active(self) -> Optional[Run]:
        for r in self.runs.values():
            if r.state in ACTIVE_STATES:
                return r
        return None

    # -- worktree ------------------------------------------------------------

    def _git(self, *args: str, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd or self.ckdbs), capture_output=True, text=True,
                              timeout=600)

    def prepare_worktree(self, mid: str) -> tuple[str, Path]:
        branch = f"wf-{mid.lower()}"
        wt = self.ckdbs / ".claude" / "worktrees" / branch
        if (wt / ".git").exists():
            return branch, wt
        f = self._git("fetch", "-q", "origin", "dev")
        if f.returncode != 0:
            raise RuntimeError(f"git fetch origin dev failed: {f.stderr.strip()}")
        local = self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0
        remote = self._git("ls-remote", "--exit-code", "--heads", "origin", branch).returncode == 0
        if local:
            p = self._git("worktree", "add", str(wt), branch)
        elif remote:
            self._git("fetch", "-q", "origin", f"{branch}:{branch}")
            p = self._git("worktree", "add", str(wt), branch)
        else:
            p = self._git("worktree", "add", "-b", branch, str(wt), "origin/dev")
        if p.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {p.stderr.strip()}")
        return branch, wt

    # -- start / control -----------------------------------------------------

    async def start(self, *, mkey: str, mid: str, sid: str, order_path: str, note: str = "",
                    resume_of: Optional[dict] = None) -> Run:
        if self.active() is not None:
            raise RuntimeError(f"run {self.active().id} is active; one run at a time (N2)")
        await asyncio.to_thread(self._init_ids)
        branch, wt = await asyncio.to_thread(self.prepare_worktree, mid)
        if resume_of:
            prompt = note.strip() or "The runner restarted. Report where you are, then continue."
        else:
            prompt = build_prompt(mid, sid, order_path, str(wt), branch, note)
        run = Run(id=int(time.time() * 1000), mkey=mkey, mid=mid, sid=sid, order_path=order_path,
                  branch=branch, worktree=str(wt), prompt=prompt, started_at=datetime.now(timezone.utc),
                  resumed_from=resume_of["id"] if resume_of else None,
                  resume_session=resume_of["session_id"] if resume_of else None)
        run.commands = asyncio.Queue()
        await asyncio.to_thread(self.store.run_insert, {
            "id": run.id, "mkey": mkey, "sid": sid, "branch": branch, "worktree": str(wt), "prompt": prompt,
            "session_id": run.resume_session, "resumed_from": run.resumed_from, "started_at": run.started_at,
            "state": run.state})
        self.runs[run.id] = run
        run.task = asyncio.create_task(self._main(run), name=f"run-{run.id}")
        return run

    async def send(self, run: Run, text: str) -> None:
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        await run.commands.put(("prompt", text))

    async def interrupt(self, run: Run) -> None:
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        await run.commands.put(("interrupt", None))

    async def stop(self, run: Run) -> None:
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        await run.commands.put(("stop", None))

    def answer(self, run: Run, aid: int, allow: bool, note: str) -> None:
        a = run.approvals.get(aid)
        if a is None or a.answer is not None:
            raise KeyError("no pending approval with that id")
        a.answer, a.note = ("allow" if allow else "deny"), note
        if not a.future.done():
            a.future.set_result((allow, note))

    # -- events --------------------------------------------------------------

    async def _emit(self, run: Run, kind: str, **data: Any) -> dict:
        ev = {"seq": len(run.events), "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "kind": kind, **data}
        body = mask_secrets(json.dumps(ev, ensure_ascii=False, default=str))
        ev = json.loads(body)
        run.events.append(ev)
        for q in list(run.subscribers):
            q.put_nowait(ev)
        eid = self._next_event
        try:
            used = await asyncio.to_thread(self.store.event_insert, eid, run.id, ev["seq"], body)
            self._next_event += used
        except Exception as e:  # the live view keeps working; the gap is reported
            run.last_error = f"event not stored: {e}"
            log.exception("event write failed")
        return ev

    async def _set(self, run: Run, **f: Any) -> None:
        for k, v in f.items():
            setattr(run, k, v)
        try:
            await asyncio.to_thread(self.store.run_update, run.id, events=len(run.events),
                                    errors=run.errors, **f)
        except Exception:
            log.exception("run update failed")
        await self._emit(run, "state", state=run.state, outcome=run.outcome, cost=run.cost, turns=run.turns)

    # -- permission callback (N4) --------------------------------------------

    def _can_use_tool(self, run: Run):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        async def cb(tool: str, inp: dict, ctx) -> Any:
            d: Decision = tool_decision(tool, inp)
            what = describe(tool, inp)
            if d.action == "allow":
                return PermissionResultAllow()
            if d.action == "deny":
                run.errors += 1
                await self._emit(run, "denied", tool=tool, ask=what, reason=d.reason)
                return PermissionResultDeny(message=d.reason)
            aid = self._next_approval
            self._next_approval += 1
            fut = asyncio.get_running_loop().create_future()
            a = Approval(aid, tool, what, d.reason, datetime.now(timezone.utc), fut)
            run.approvals[aid] = a
            await asyncio.to_thread(self.store.approval_insert, {"id": aid, "run": run.id, "tool": tool,
                                                                 "ask": what, "reason": d.reason,
                                                                 "asked_at": a.asked_at})
            prev = run.state
            await self._set(run, state="waiting")
            await self._emit(run, "approval", id=aid, tool=tool, ask=what, reason=d.reason)
            allow, note = await fut
            await asyncio.to_thread(self.store.approval_answer, aid, "allow" if allow else "deny", note,
                                    datetime.now(timezone.utc))
            await self._emit(run, "approval-answer", id=aid, allow=allow, note=note)
            await self._set(run, state="running" if prev != "waiting" else "running")
            if allow:
                return PermissionResultAllow()
            return PermissionResultDeny(message="The operator denied this: " + (note or "no reason given"))
        return cb

    # -- the session ----------------------------------------------------------

    def _options(self, run: Run):
        from claude_agent_sdk import ClaudeAgentOptions
        env = {"RUNNER_RUN_ID": str(run.id)}
        return ClaudeAgentOptions(
            cwd=run.worktree,
            permission_mode="default",
            can_use_tool=self._can_use_tool(run),
            resume=run.resume_session,
            max_turns=self.limits.max_turns,
            max_budget_usd=self.limits.max_budget_usd,
            cli_path=self.cli_path,
            env=env,
            stderr=lambda line: log.debug("claude[%s]: %s", run.id, line),
        )

    async def _render(self, run: Run, msg: Any) -> None:
        from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage, TextBlock, ThinkingBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)
        if isinstance(msg, SystemMessage):
            if msg.subtype == "init":
                sid = msg.data.get("session_id")
                if sid and sid != run.session_id:
                    await self._set(run, session_id=sid)
                await self._emit(run, "system", subtype="init", model=msg.data.get("model"),
                                 cwd=msg.data.get("cwd"), tools=len(msg.data.get("tools") or []))
            else:
                await self._emit(run, "system", subtype=msg.subtype,
                                 data={k: v for k, v in msg.data.items() if k in ("message", "status", "content")})
        elif isinstance(msg, AssistantMessage):
            if msg.error:
                run.errors += 1
                run.last_error = str(msg.error)
                await self._emit(run, "error", text=str(msg.error))
            for b in msg.content:
                if isinstance(b, TextBlock):
                    await self._emit(run, "text", text=b.text, sub=bool(msg.parent_tool_use_id))
                elif isinstance(b, ThinkingBlock):
                    if b.thinking:
                        await self._emit(run, "thinking", text=b.thinking)
                elif isinstance(b, ToolUseBlock):
                    await self._emit(run, "tool", id=b.id, name=b.name, what=describe(b.name, b.input),
                                     input=b.input, sub=bool(msg.parent_tool_use_id))
        elif isinstance(msg, UserMessage):
            if isinstance(msg.content, list):
                for b in msg.content:
                    if isinstance(b, ToolResultBlock):
                        content = b.content
                        if isinstance(content, list):
                            content = "\n".join(str(c.get("text", c)) if isinstance(c, dict) else str(c)
                                                for c in content)
                        text = str(content or "")
                        if b.is_error:
                            run.errors += 1
                            run.last_error = text[:500]
                        await self._emit(run, "result", id=b.tool_use_id, error=bool(b.is_error),
                                         text=text[:20000], truncated=len(text) > 20000)
        elif isinstance(msg, ResultMessage):
            if msg.is_error:
                run.errors += 1
                run.last_error = "; ".join(msg.errors or []) or msg.subtype
            await self._emit(run, "turn-end", subtype=msg.subtype, reason=msg.terminal_reason,
                             cost=msg.total_cost_usd, turns=msg.num_turns, duration_ms=msg.duration_ms,
                             is_error=msg.is_error, result=(msg.result or "")[:4000],
                             denials=len(msg.permission_denials or []))
            interrupted = (msg.terminal_reason or "").startswith("aborted")
            state = "interrupted" if interrupted else "idle"
            outcome = None
            if msg.subtype.startswith("error_max_turns") or msg.terminal_reason == "max_turns":
                outcome = f"turn limit {self.limits.max_turns} reached"
            elif "budget" in (msg.subtype or "") or "budget" in (msg.terminal_reason or ""):
                outcome = f"cost limit ${self.limits.max_budget_usd} reached"
            await self._set(run, state=state, cost=msg.total_cost_usd, turns=msg.num_turns,
                            outcome=outcome or ("interrupted by the operator" if interrupted
                                                else "turn ended; waiting for the operator"))

    async def _main(self, run: Run) -> None:
        from claude_agent_sdk import ClaudeSDKClient
        deadline = time.monotonic() + self.limits.max_wall_s
        try:
            await self._emit(run, "operator", text=run.prompt, first=True)
            async with ClaudeSDKClient(options=self._options(run)) as client:
                await self._set(run, state="running")
                await client.query(run.prompt)

                async def reader():
                    async for msg in client.receive_messages():
                        await self._render(run, msg)

                rd = asyncio.create_task(reader())
                while True:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        await client.interrupt()
                        await self._set(run, state="interrupted",
                                        outcome=f"wall-clock limit {self.limits.max_wall_s} s reached")
                        deadline = time.monotonic() + 10 ** 9
                        continue
                    get = asyncio.create_task(run.commands.get())
                    done, _ = await asyncio.wait({get, rd}, timeout=min(timeout, 30),
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if rd in done:
                        get.cancel()
                        exc = rd.exception()
                        if exc:
                            raise exc
                        break
                    if get not in done:
                        get.cancel()
                        continue
                    cmd, arg = get.result()
                    if cmd == "prompt":
                        await self._emit(run, "operator", text=arg)
                        await self._set(run, state="running", outcome=None)
                        await client.query(arg)
                    elif cmd == "interrupt":
                        await self._emit(run, "operator", text="(interrupt)")
                        for a in run.approvals.values():
                            if a.answer is None and not a.future.done():
                                a.answer = "deny"
                                a.future.set_result((False, "interrupted by the operator"))
                        await client.interrupt()
                    elif cmd == "stop":
                        await self._emit(run, "operator", text="(stop)")
                        for a in run.approvals.values():
                            if a.answer is None and not a.future.done():
                                a.future.set_result((False, "run stopped"))
                        rd.cancel()
                        break
            await self._set(run, state="stopped", ended_at=datetime.now(timezone.utc),
                            outcome=run.outcome or "stopped by the operator")
        except asyncio.CancelledError:
            await self._set(run, state="lost", ended_at=datetime.now(timezone.utc),
                            outcome="the runner shut down during the run; resume it")
            raise
        except Exception as e:
            log.exception("run %s failed", run.id)
            run.errors += 1
            run.last_error = f"{type(e).__name__}: {e}"
            await self._emit(run, "error", text=run.last_error)
            await self._set(run, state="failed", ended_at=datetime.now(timezone.utc), outcome=run.last_error)
        finally:
            for q in list(run.subscribers):
                q.put_nowait(None)


def default_cli_path() -> Optional[str]:
    p = Path.home() / ".local" / "bin" / "claude"
    return str(p) if p.exists() else None


def limits_from_env() -> Limits:
    return Limits(
        max_turns=int(os.environ.get("RUNNER_MAX_TURNS", "300")),
        max_budget_usd=float(os.environ.get("RUNNER_MAX_BUDGET_USD", "25")),
        max_wall_s=int(os.environ.get("RUNNER_MAX_WALL_S", str(4 * 3600))),
    )

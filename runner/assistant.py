"""ASSISTANT: answers the board's input box (runner/chat.py).

Its own process, like a worker: it reaches main over HTTP with its token
(RUNNER_ASSISTANT_TOKEN), which opens /api/assistant/ only. It takes a
question from main, asks Claude - with no built-in tool, only the runner's
read tools (queues and their workers, working sessions, milestones, runs) and
propose_action - and posts the answer back. It changes
nothing in the runner: a proposal waits for the operator's Confirm click.

Environment: RUNNER_MAIN_URL (http://127.0.0.1:8740), RUNNER_ASSISTANT_TOKEN,
RUNNER_ASSISTANT_DIR (the session's working directory; default
~/bench-runs/orchestration/assistant), RUNNER_ASSISTANT_MAX_TURNS (12).
The billing is the plan's (subscription), as for a session without a key.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from pathlib import Path
from typing import Any, Optional

import httpx

from . import chat
from .billing import ApiKey
from .parser import MID

log = logging.getLogger("runner.assistant")

POLL_S = 2.0
PROGRESS_S = 1.0            # at most one progress post per second
TOOL_PREFIX = "mcp__runner__"


WHO = {"user": "operator", "assistant": "assistant", "autopilot": "autopilot"}


def render_prompt(history: list[dict]) -> str:
    """The conversation so far as one prompt; the last entry is the operator's new message."""
    lines = []
    for h in history[:-1]:
        lines.append(f"[{WHO.get(h['role'], 'assistant')}] {h['text']}")
    last = history[-1]["text"] if history else ""
    head = ("Conversation so far:\n" + "\n\n".join(lines) + "\n\n") if lines else ""
    return head + "The operator's new message:\n" + last


def render_tick(job: dict) -> str:
    """An autopilot tick's prompt: the goal, and what the earlier ticks and the operator said."""
    lines = [f"[{WHO.get(h['role'], 'assistant')}] {h['text']}" for h in job.get("history") or []]
    head = ("What was said and done before (oldest first):\n" + "\n\n".join(lines) + "\n\n") if lines else ""
    return (head + "The goal:\n" + (job.get("goal") or "") + "\n\nThis is a new tick: read the state, act toward "
            "the goal, then report.")


class Api:
    """main's /api/assistant/ as the assistant uses it. `project` names the project every call works on (the
    job's); None = the one the operator chose."""

    def __init__(self, base: str, token: str, client: Optional[httpx.AsyncClient] = None,
                 project: Optional[str] = None):
        self.c = client or httpx.AsyncClient(base_url=base.rstrip("/"), headers={"X-Assistant-Token": token},
                                             timeout=30.0)
        self.project = project

    def of(self, project: Optional[str]) -> "Api":
        return Api("", "", client=self.c, project=project)

    def _h(self) -> dict:
        return {"X-Runner-Project": self.project} if self.project else {}

    async def post(self, path: str, body: Optional[dict] = None) -> dict:
        r = await self.c.post(path, json=body or {}, headers=self._h())
        r.raise_for_status()
        return r.json()

    async def get(self, path: str) -> dict:
        r = await self.c.get(path, headers=self._h())
        r.raise_for_status()
        return r.json()


def make_tools(api: Api, proposals: list[dict], tick: Optional[str] = None, goal_id: Optional[str] = None):
    """The tools Claude may use: reads of main's state, and propose_action (recorded, not performed). In an
    autopilot tick (`tick`, its message id) propose_action is replaced by act (done at once, within what the
    autopilot may do) and goal_done."""
    from claude_agent_sdk import tool

    def text(obj: Any) -> dict:
        return {"content": [{"type": "text", "text": obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)}]}

    async def read(path: str) -> dict:
        try:
            return text(await api.get(path))
        except httpx.HTTPStatusError as e:
            return {"content": [{"type": "text", "text": f"read failed: HTTP {e.response.status_code} {e.response.text[:200]}"}],
                    "is_error": True}
        except httpx.HTTPError as e:
            return {"content": [{"type": "text", "text": f"read failed: {type(e).__name__}: {e}"}], "is_error": True}

    @tool("queues", "Every work queue: its name, its worker (name, online or not, when it last reported, its "
          "error), running or paused (and why), the running item, the queued items (item id, milestone, scope, "
          "blocking, model) and the latest finished ones; and `needs_operator`, the milestones that ask for the "
          "operator's word now (a stopped or failed item, or an open session that waits). Times are KST.", {})
    async def queues(args):
        return await read("/api/assistant/read/queues")

    @tool("progress", "One line per milestone in progress, queued or paused: its stage and the time of its latest "
          "record (KST).", {})
    async def progress(args):
        return await read("/api/assistant/read/progress")

    @tool("sessions", "Every working session open now, across all workers (one per milestone): milestone, run id, "
          "queue and worker name, worker online or not, state (running = a turn is running; idle or interrupted = "
          "it waits for a prompt; waiting = it holds a tool call for the operator), `pending` (those tool calls, "
          "with the approval ids), auto gate, and its last lines (KST).", {})
    async def sessions(args):
        return await read("/api/assistant/read/sessions")

    @tool("milestone", "One milestone: its title, status, open stage, landed stages, all stages, where it is queued "
          "and its latest status events (KST). Argument: key, the milestone id, e.g. GB or WAL-AB-002.", {"key": str})
    async def milestone(args):
        key = str(args.get("key", "")).strip().upper()
        if not re.fullmatch(rf"{MID}(?:\.\d{{1,2}})?", key):
            return {"content": [{"type": "text", "text": "key is the milestone's id, e.g. GB or WAL-AB-002"}],
                    "is_error": True}
        return await read(f"/api/assistant/read/milestone/{key}")

    @tool("run", "One run (a Claude Code session of a milestone): state, outcome, queue, model, times (KST), "
          "`pending` (tool calls it holds for the operator, with their approval ids) and its last events. "
          "Argument: run, the run id.", {"run": int})
    async def run(args):
        try:
            rid = int(args.get("run"))
        except (TypeError, ValueError):
            return {"content": [{"type": "text", "text": "run is the run id, a number"}], "is_error": True}
        return await read(f"/api/assistant/read/run/{rid}")

    @tool("out_of_queue", "The jobs that left the queues: done, pending (failed or stopped, waiting for the "
          "operator) and removed, newest first.", {})
    async def out_of_queue(args):
        return await read("/api/assistant/read/out_of_queue")

    @tool("board", "Every milestone of the project: status, stages landed of planned, open items, its work "
          "order, and where it is queued or running.", {})
    async def board(args):
        return await read("/api/assistant/read/board")

    @tool("project", "The project: its repositories, its goal, the autopilot's state, and its skills that are on "
          "(id, name, repository, description).", {})
    async def project(args):
        return await read("/api/assistant/read/project")

    @tool("skill", "One skill's whole text (its instructions). Argument: id, the skill's id from the list in your "
          "instructions or from `project`.", {"id": int})
    async def skill(args):
        try:
            sid = int(args.get("id"))
        except (TypeError, ValueError):
            return {"content": [{"type": "text", "text": "id is the skill's id, a number"}], "is_error": True}
        return await read(f"/api/assistant/read/skill/{sid}")

    reads = [queues, sessions, progress, board, milestone, run, out_of_queue, project, skill]

    if tick is not None:
        allowed = {k: v for k, v in chat.ACTIONS.items() if k in chat.AUTOPILOT_ACTIONS}
        kinds = "; ".join(f"{k}({', '.join(list(need) + [o + '?' for o in opt])}): {doc}"
                          for k, (need, opt, doc) in allowed.items())

        @tool("act", "Do one change now, as the autopilot. kind and args as listed: " + kinds + ". reason: one "
              "sentence why, toward the goal. The answer says whether it was done, refused or failed.",
              {"kind": str, "args": dict, "reason": str})
        async def act(args):
            try:
                r = await api.post(f"/api/assistant/{tick}/act", {"kind": str(args.get("kind")),
                                                                  "args": args.get("args") or {},
                                                                  "reason": str(args.get("reason", ""))})
                return text(f"{r.get('state')}: {r.get('result')}")
            except httpx.HTTPStatusError as e:
                return {"content": [{"type": "text", "text": f"not done: HTTP {e.response.status_code} "
                                                             f"{e.response.text[:300]}"}], "is_error": True}
            except httpx.HTTPError as e:
                return {"content": [{"type": "text", "text": f"not done: {type(e).__name__}: {e}"}], "is_error": True}

        @tool("goal_done", "The goal worked on now is reached (reached = true: it is closed, and the next tick works "
              "on the operator's next goal, if any), or cannot be reached without the operator (reached = false: it "
              "stays open and the autopilot stops). why: one or two sentences.", {"why": str, "reached": bool})
        async def goal_done(args):
            try:
                body = {"why": str(args.get("why", "")), "reached": args.get("reached", True) is not False}
                if goal_id:
                    body["goal"] = goal_id
                r = await api.post(f"/api/assistant/{tick}/goal", body)
                if r.get("stopped") or not r.get("next"):
                    return text("the autopilot is stopped")
                return text("the goal is closed; the next tick works on the next goal: " + str(r["next"])[:300])
            except httpx.HTTPError as e:
                return {"content": [{"type": "text", "text": f"failed: {e}"}], "is_error": True}

        return reads + [act, goal_done]

    kinds = "; ".join(f"{k}({', '.join(list(need) + [o + '?' for o in opt])}): {doc}"
                      for k, (need, opt, doc) in chat.ACTIONS.items())

    @tool("propose_action", "Propose one change for the operator to confirm; nothing happens until the operator "
          "clicks Confirm. kind and args as listed: " + kinds + ". reason: one sentence why.",
          {"kind": str, "args": dict, "reason": str})
    async def propose_action(args):
        try:
            clean = chat.check_action(str(args.get("kind")), args.get("args") or {})
        except ValueError as e:
            return {"content": [{"type": "text", "text": f"proposal refused: {e}"}], "is_error": True}
        proposals.append({"kind": str(args["kind"]), "args": clean, "reason": str(args.get("reason", ""))})
        return text(f"recorded: {chat.describe_action(str(args['kind']), clean)}. It waits for the operator's "
                    "Confirm; it is not done.")

    return reads + [propose_action]


def build_tools(api: Api, proposals: list[dict], tick: Optional[str] = None, goal_id: Optional[str] = None):
    from claude_agent_sdk import create_sdk_mcp_server
    tools = make_tools(api, proposals, tick, goal_id)
    return create_sdk_mcp_server("runner", "1.0.0", tools), [TOOL_PREFIX + t.name for t in tools]


class Assistant:
    def __init__(self, api: Api, work_dir: Path, cli_path: Optional[str] = None, max_turns: int = 12):
        self.api, self.work_dir, self.cli_path, self.max_turns = api, work_dir, cli_path, max_turns
        self.stopping = False

    def options(self, model: str, server, allowed: list[str], system: str = chat.SYSTEM_PROMPT,
                max_turns: Optional[int] = None):
        from claude_agent_sdk import ClaudeAgentOptions, PermissionResultAllow, PermissionResultDeny

        async def can_use(tool: str, inp: dict, ctx):
            if tool in allowed:
                return PermissionResultAllow()
            return PermissionResultDeny(message="Only the runner's tools are available here.")

        return ClaudeAgentOptions(
            model=model, system_prompt=system, tools=[], mcp_servers={"runner": server},
            allowed_tools=allowed, can_use_tool=can_use, permission_mode="default",
            setting_sources=[], cwd=str(self.work_dir), max_turns=max_turns or self.max_turns, cli_path=self.cli_path,
            env=ApiKey(Path("/nonexistent")).env("subscription"))

    async def answer(self, job: dict) -> None:
        """Asks Claude one question and posts the progress and the answer."""
        from claude_agent_sdk import AssistantMessage, ClaudeSDKClient, ResultMessage, TextBlock
        mid, proposals = job["id"], []
        tick = job.get("kind") == "autopilot"
        api = self.api.of(job["project"]) if job.get("project") else self.api
        server, allowed = build_tools(api, proposals, mid, job.get("goal_id")) if tick else build_tools(api, proposals)
        system = (chat.AUTOPILOT_PROMPT if tick else chat.SYSTEM_PROMPT) + chat.project_block(job.get("info"))
        shown, last_post, error = "", 0.0, None
        try:
            opts = self.options(job["model"], server, allowed, system,
                                max(self.max_turns, chat.AUTOPILOT_MAX_TURNS) if tick else None)
            async with ClaudeSDKClient(options=opts) as client:
                await client.query(render_tick(job) if tick else render_prompt(job["history"]))
                async for msg in client.receive_response():
                    if isinstance(msg, AssistantMessage) and not msg.parent_tool_use_id:
                        t = "\n".join(b.text for b in msg.content if isinstance(b, TextBlock) and b.text.strip())
                        if t:
                            shown = t
                            now = asyncio.get_running_loop().time()
                            if now - last_post >= PROGRESS_S:
                                last_post = now
                                await api.post(f"/api/assistant/{mid}/progress", {"text": shown})
                    elif isinstance(msg, ResultMessage):
                        if msg.is_error:
                            error = "; ".join(msg.errors or []) or msg.subtype
                        elif (msg.result or "").strip():
                            shown = msg.result.strip()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            log.warning("answer %s failed: %s", mid, error)
        await api.post(f"/api/assistant/{mid}/done", {"text": shown, "error": error, "actions": proposals})

    async def run(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        while not self.stopping:
            try:
                await self.api.post("/api/assistant/recover")
                break
            except httpx.HTTPError as e:
                log.warning("main not reachable (%s); retrying", e)
                await asyncio.sleep(5)
        while not self.stopping:
            try:
                job = await self.api.post("/api/assistant/next")
                if job.get("id"):
                    log.info("%s %s of project %s (model %s, %d message(s) of history)", job.get("kind", "question"),
                             job["id"], job.get("project"), job["model"], len(job["history"]))
                    await self.answer(job)
                    continue
            except httpx.HTTPError as e:
                log.warning("main: %s", e)
            await asyncio.sleep(POLL_S)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    token = os.environ.get("RUNNER_ASSISTANT_TOKEN") or ""
    if len(token) < 24:
        log.error("RUNNER_ASSISTANT_TOKEN is required (at least 24 characters)")
        return 2
    from .executor import default_cli_path
    port = os.environ.get("RUNNER_WEB_PORT") or "8740"
    api = Api(os.environ.get("RUNNER_MAIN_URL") or f"http://127.0.0.1:{port}", token)
    work = Path(os.environ.get("RUNNER_ASSISTANT_DIR") or Path.home() / "bench-runs" / "orchestration" / "assistant")
    a = Assistant(api, work, cli_path=default_cli_path(), max_turns=int(os.environ.get("RUNNER_ASSISTANT_MAX_TURNS") or "12"))

    async def go():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: setattr(a, "stopping", True))
        await a.run()

    asyncio.run(go())
    return 0

"""⑤ Executor (R1): one Claude Code session per run, started from the web.

A run is a ClaudeSDKClient streaming session in the milestone's worktree
(`<ckdbs>/.claude/worktrees/wf-<id>`, branch `wf-<id>` cut from the newer of origin/dev and local dev,
rule-dev-branch.md). The operator can interrupt it, send it a prompt at any
time, answer the approvals the policy holds, and stop it. Every message is
kept in memory for the live view and written to the kdbs `event` table.

Several runs may be active at once (Go ahead does not wait for the
scheduler), but at most one per milestone: a milestone has one worktree.

An executor belongs to one work queue and runs in that queue's worker
process, on that worker's host (worker.py). There its `store`, `ms` and
`ids` are the worker's links to the main process; in one process (tests)
they are the kdbs store itself.
Limits per run (N3): turns, cost, wall
clock; exceeding one stops the turn and leaves the run waiting.

A whole-milestone run is one session per stage: when the session's stage
lands, the runner asks it for a handoff and opens a new session for the next
stage (or the close). A session is not kept past `Limits.session_max_s`
(2 hours, so counted per stage): the runner hands the stage's work to a new
session (docs/session-handoff.md). No command is cut for
it: the session is told at the mark, and the CLI delivers that between two
tool calls, so a build, a test or a measurement in flight ends first; the
session itself waits for what it left running in the background and then
writes the handoff, and a new run starts from the fixed prompt with that
handoff attached.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .parser import MID
from .policy import Decision, auto_gate_allows, describe, tool_decision
from .store import Store, mask_secrets

log = logging.getLogger("runner.executor")

STDERR_KEEP = 60
RESUME_DEFAULT = ("Continue where you stopped: say in one line where you are (the stage, the last step done, "
                  "what is left), then go on.")
# A job that came out of the queue and went back in does not go on in its old
# session: that session writes a handoff (nothing changed, nothing run), and a
# new session starts from the fixed prompt with the handoff attached. A
# session that reached the time limit per session is handed off the same way.
HANDOFF_BODY = (
    "Write the handoff for "
    "the next session, as plain text: the milestone and the stage you were on; what has landed (stage ids "
    "and commits on the work branch, what was merged or pushed); work in progress that is not committed "
    "(files in the worktree, scratch and data directories, with paths); measurements and results so far and "
    "where they are recorded; decisions made and why, including any adopted under auto gate; the operator's "
    "instructions given in this session that still hold, in the operator's words; what stopped or "
    "blocked the run and why; open questions for the operator; and the next steps, in order. Be complete and "
    "specific; under 900 words. End the turn after the handoff.")
HANDOFF_WHY = {
    "requeue": "The operator has put this milestone back in the work queue.",
    "rotation": "This session reached the runner's time limit per session.",
    "stage": "This session's stage has landed, and the runner runs each stage in its own session.",
    "billing": "The API credit this session ran on is used up, so the work goes on under another credential.",
}
HANDOFF_PROMPT = (
    "{why} A new session will take the work over from "
    "you; this session does no more work. Do not change any file, branch or state and do not start any "
    "command that does: read only, and only where needed to make the handoff exact. " + HANDOFF_BODY)
# Sent to the live session at the time limit, while its turn runs: the CLI
# delivers a prompt between two tool calls (measured, claude 2.1.333), so the
# command in flight is not cut. It is the one place the old session may still
# wait: for a build, a test or a measurement it started.
HANDOFF_DONE = "HANDOFF COMPLETE"
HANDOFF_WAITING = "HANDOFF WAITING"
ROTATE_PROMPT = (
    "NOTICE from the milestone runner (not the operator; nothing is wrong): this session has run for {age}, and "
    "the limit per session is {limit}, so the work of this stage is handed over to a new session now. Stop here: "
    "start no new step of the work and no new build, test or measurement, and from now on change no file, "
    "branch or state. One exception: if a build, a test run or a measurement that you started is still "
    "running - a background command included - let it finish and record its result where you would have "
    "recorded it (the results file, the Stage log, msync).{running} Wait for it inside this turn if you can; if "
    "you must end the turn to wait, end it with the single line `" + HANDOFF_WAITING + ": <what you wait "
    "for>` and you are woken when it ends. When nothing of yours is running any more: " + HANDOFF_BODY +
    " The handoff's last line is `" + HANDOFF_DONE + "`.")
# Sent when a whole-milestone session's stage has landed: one session per stage.
STAGE_PROMPT = (
    "NOTICE from the milestone runner (not the operator; nothing is wrong): stage {stage} has landed, and "
    "the runner runs each stage of the milestone in its own session, so the next stage (or the milestone "
    "close) goes to a new session. Do not begin it: from now on change no file, branch or state. If a "
    "build, a test run or a measurement that you started is still running - a background command "
    "included - let it finish and record its result where you would have recorded it.{running} When nothing "
    "of yours is running any more: " + HANDOFF_BODY + " The handoff's last line is `" + HANDOFF_DONE + "`.")
# Sent to every session every Limits.heartbeat_s (4 minutes): it keeps the prompt cache (5-minute life)
# warm, and asks for progress. The answer is one line: `PROGRESS [tag] ...` when the engine work moved
# since the last heartbeat, which the runner records as a milestone note (the web's History), or
# `NO CHANGE`, which is not shown. Idle: nothing else in that turn. Mid-turn: the work goes on after it.
PROGRESS_TAGS = ("implemented", "improved", "measured", "benchmark", "experiment", "poc", "error",
                 "hypothesis", "verified", "refuted", "discarded")
HEARTBEAT_ANSWER = (
    "Answer with exactly one line. If the work moved since the last heartbeat at the level of the engine - "
    "something implemented or improved, a measurement or benchmark result, a hypothesis formed, verified or "
    "refuted, an approach discarded, an error found - write `PROGRESS [<tag>] <what, with its figure or "
    "commit, under 200 characters>` with one tag of: " + " ".join(f"[{t}]" for t in PROGRESS_TAGS) + ". "
    "Otherwise (only steps started, waiting, or nothing new) write `NO CHANGE`. Never repeat a progress line "
    "already given, and write no STAGE or MILESTONE line in it.")
HEARTBEAT_PROMPT = (
    "HEARTBEAT from the milestone runner (not the operator; nothing is asked of you and nothing is wrong). "
    + HEARTBEAT_ANSWER + " Do nothing else in this turn: no tool call, no change to any file, branch or "
    "state, and do not continue the work. What you were waiting for, you still wait for.")
HEARTBEAT_RUNNING_PROMPT = (
    "HEARTBEAT from the milestone runner (not the operator; nothing is wrong, and this does not stop or "
    "change your work). " + HEARTBEAT_ANSWER + " Then continue exactly where you were.")
PROGRESS_LINE = re.compile(r"(?m)^[\s`*_>-]*PROGRESS\s*\[(" + "|".join(PROGRESS_TAGS) + r")\]\s*(.+?)[`*_\s]*$")
NO_CHANGE = re.compile(r"^[\s`*_]*NO CHANGE[.\s`*_]*$")
HANDOFF_SETTLE_S = 20.0         # a turn ended without the handoff: this long for the next turn to begin
INTERRUPT_SETTLE_S = 15.0       # "interrupt and say": this long for the interrupted turn to end before the prompt
HANDOFF_TURN_MIN_S = 600.0      # the handoff's least time, whatever waiting came before it
HANDOFF_MIN_CHARS = 200         # less text than this is no handoff: it is taken by resuming the session
HANDOFF_MAX_TURNS = 15
ACTIVE_STATES = ("starting", "running", "waiting", "interrupted", "idle")

# Model per run: only the Fable and Opus families, newest version. An alias is
# resolved by the CLI to the newest of its family; the pinned ids are the
# current newest ones. Anything else (including empty, i.e. the CLI's default
# which may be another family) maps to FALLBACK_MODEL.
MODEL_ALIASES = {"fable": "Claude Fable (newest)", "opus": "Claude Opus (newest)"}
LATEST_MODEL_IDS = ("claude-fable-5-2", "claude-opus-5-5")
FALLBACK_MODEL = "claude-opus-5-5"


def check_model(model: Optional[str]) -> str:
    """Always returns an allowed model; never raises."""
    m = (model or "").strip()
    return m if m in MODEL_ALIASES or m in LATEST_MODEL_IDS else FALLBACK_MODEL


MAX_AUTO_CONTINUES = 40

# The largest single message the SDK reads from the claude CLI. Its default
# is 1 MiB, and the CLI's answer to an Edit carries the whole file as it was:
# an edit of ckdbs `src/server/command_dispatcher.cpp` (1,083,394 bytes on
# 2026-12-02) ended run 1796145564166 with "JSON message exceeded maximum
# buffer size". The bound is on one message, not on what is kept.
CLI_MAX_BUFFER = int(os.environ.get("RUNNER_CLI_BUFFER_MB", "64")) * 1024 * 1024


@dataclass
class Limits:
    max_turns: int = 300
    # A session's cost past this figure, and past each multiple of it, is a
    # warning in the run's events and nothing else (operator, 2026-12-02: "do
    # not stop for the budget limit, just warn"). It is not given to the CLI:
    # the CLI ends a session at a cost limit, and shows the session what is
    # left of it after every step ("USD budget: $19/$30; $11 remaining"), by
    # which run 1796138320633 stopped itself at a stage boundary. 0 = no warning.
    cost_warn_usd: float = 30.0
    max_wall_s: int = 4 * 3600
    # A session older than this is handed off to a new one; 0 = never.
    session_max_s: int = 2 * 3600
    # At most this long after the mark for what is in flight to end (a build,
    # a test, a measurement); then the turn is interrupted anyway.
    session_wait_s: int = 90 * 60
    heartbeat_s: int = 4 * 60            # an idle session is sent HEARTBEAT_PROMPT this often; 0 = never
    # Sessions in a row on one job; the last one is not handed off (it ends
    # at the limits above). 0 = no cap.
    max_sessions: int = 8
    # Time budget for tests and measurements, stated in every session's
    # prompt (operator, 2026-12-01): minutes per stage, per milestone.
    stage_test_min: int = 25
    milestone_test_min: int = 80
    # Path of bin/mlock, the host lock several workers on one host share so
    # that a measurement runs on a quiet host (N2); "" = none is stated.
    measure_lock: str = ""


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
    handoff_from: Optional[int] = None       # the run whose session writes the handoff
    handoff_session: Optional[str] = None
    handoff_reason: str = "requeue"          # why the old session hands off: HANDOFF_WHY
    handoff_text: str = ""                   # the handoff, when the old session already wrote it
    note: str = ""                           # the operator's note this run was started with
    project: Optional[str] = None            # the project's key; None = the first project (the configured clone)
    repo: Optional[dict] = None              # the project's repositories as main describes them (projects.describe)
    generation: int = 0                      # sessions before this one on the same stage (handoffs at the limit)
    session_id: Optional[str] = None
    state: str = "starting"
    outcome: Optional[str] = None
    cost: Optional[float] = None
    turns: Optional[int] = None
    errors: int = 0
    auto_gate: bool = False
    billing: str = "subscription"        # subscription | api (runner/billing.py)
    key_slot: int = 0                    # api: 0 the main key, 1 the fallback key
    credit_out: bool = False             # the CLI reported billing_error: hand off on the next credential
    model: Optional[str] = None          # asked for; None = the CLI's default
    model_used: Optional[str] = None     # what the session reported at its start
    auto_continues: int = 0
    cost_warned: int = 0                     # multiples of Limits.cost_warn_usd already warned of
    finished_marker: Optional[str] = None     # "closed" / "landed" / "stopped: ..."
    ended_at: Optional[datetime] = None
    events: list[dict] = field(default_factory=list)
    approvals: dict[int, Approval] = field(default_factory=dict)
    subscribers: set = field(default_factory=set)
    commands: Optional[asyncio.Queue] = None
    task: Optional[asyncio.Task] = None
    last_error: Optional[str] = None
    stderr_tail: deque = field(default_factory=lambda: deque(maxlen=STDERR_KEEP))
    queue: int = 0                       # the work queue whose worker runs it
    # Handoff at the session limit (Executor._rotation).
    inflight: dict = field(default_factory=dict)     # tool use id -> (tool, what, started, monotonic)
    background: dict = field(default_factory=dict)   # background task id -> what it is (the CLI's list)
    turn_open: bool = False              # a turn is running in the session
    turn_ended_at: float = 0.0
    bg_changed_at: float = 0.0
    rotate: Optional[str] = None         # due -> asked -> written | failed; "off" = not this session
    rotate_why: str = "rotation"         # rotation (the time limit) | stage (the session's stage landed)
    stage_done: Optional[str] = None     # whole-milestone run: the stage this session landed
    heartbeat_open: bool = False         # the turn running is the runner's heartbeat (HEARTBEAT_PROMPT)
    heartbeats: int = 0
    beat_at: float = 0.0                 # monotonic time of the last heartbeat sent
    turn_started_at: float = 0.0         # monotonic time the running turn was started (by a query)
    beat_pending: bool = False           # a mid-turn heartbeat not answered yet (a long tool call holds it)
    progress_seen: set = field(default_factory=set)   # progress lines already recorded
    held: list = field(default_factory=list)     # commands that arrived during a heartbeat turn
    idle_outcome: Optional[str] = None   # the outcome shown before the heartbeat, shown again after it
    rotate_since: float = 0.0
    asked_at: float = 0.0
    handoff_parts: list = field(default_factory=list)   # the text of the turn that is running, since the ask
    last_parts: list = field(default_factory=list)      # ... of the last turn that ended without the handoff
    carry: Optional[str] = None          # the operator's prompt that arrived at the handoff: the next session's
    rotation: Optional[str] = None       # after the session: pending -> started | "failed: ..." (the queue reads it)
    successor: Optional[int] = None      # the run that took the work over
    poke: Optional[asyncio.Event] = None

    def summary(self) -> dict:
        return {
            "id": self.id, "mkey": self.mkey, "mid": self.mid, "sid": self.sid, "branch": self.branch,
            "queue": self.queue, "project": self.project,
            "worktree": self.worktree, "session_id": self.session_id, "state": self.state,
            "outcome": self.outcome, "cost": self.cost, "turns": self.turns, "errors": self.errors,
            "auto_gate": self.auto_gate, "billing": self.billing, "key_slot": self.key_slot,
            "auto_continues": self.auto_continues,
            "model": self.model, "model_used": self.model_used,
            "finished_marker": self.finished_marker,
            "started_at": self.started_at.isoformat(), "ended_at": self.ended_at and self.ended_at.isoformat(),
            "pending": [{"id": a.id, "tool": a.tool, "ask": a.ask, "reason": a.reason}
                        for a in self.approvals.values() if a.answer is None],
            "last_error": self.last_error, "events": len(self.events),
        }


ALL_STAGES = "ALL"

PUSH_FALLBACK_TXT = (
    "Never block on a push: if pushing dev fails, is refused or is held for approval, merge the work branch "
    "into the local dev, or leave the worktree and its branch in place, record that with msync, and "
    "continue with the next work; the push is retried later.")


AUTO_GATE_ON = (
    "AUTO GATE is ON for this run, by the operator's standing word for it. Where the order or the rules "
    "reserve a decision for the operator - an unmarked operator item, a quiet-wrong decision, opening a "
    "written order, a change to a rule or a contract the work needs - do not ask: adopt CLA's proposal "
    "(the order's proposed option, or the one you would propose), record it in the order's Marks as "
    "\"CLA's proposal, adopted under auto gate (runner run {run})\", and continue. Gates still gate: a failed "
    "review, a red or unrun suite, or a measured regression is fixed and the gate re-run, never reported as "
    "a pass; one that cannot be fixed ends the run with the stop marker. At the milestone close, merging the "
    "work branch into dev with --no-ff and pushing dev (rule-dev-branch.md) is part of the run. Never push "
    "main, never force push. " + PUSH_FALLBACK_TXT)
AUTO_GATE_OFF = (
    "AUTO GATE is OFF: stop and wait for the operator's word at every point the order or the rules reserve "
    "for it, and at the land step.")
AUTO_CONTINUE = (
    "Auto gate: the operator is not answering this run. Where your last turn asked for a decision, adopt "
    "your proposal, record it as adopted under auto gate, and continue to the end of the {scope}. If you "
    "stopped on a failed gate, fix it and re-run the gate; if it cannot be fixed, end with the stop marker.")


TEST_BUDGET_TXT = (
    "Time budget for tests and measurements, by the operator's word of 2026-12-01: {stage} minutes per stage "
    "and {milestone} minutes per milestone. These two figures replace the 20 minutes and the about 1 hour of "
    "CLAUDE.md's rule \"A measurement has a time budget\"; the rest of that rule stands as written (building "
    "is counted, a design that cannot fit is cut to what fits and the results file says what was cut, the "
    "time a quiet gate holds a measurement is outside the budget).")


MEASURE_LOCK_TXT = (
    "Another session of the runner may work on this host at the same time, and a measurement needs a quiet "
    "host. Run every measurement or benchmark as `{lock} measure -- <command>`, and every build and every "
    "test run as `{lock} build -- <command>`: a measurement then waits until no other session builds, tests "
    "or measures, and holds the others off while it runs. A command that waits more than 30 "
    "minutes prints a warning and keeps waiting; never measure without the lock, and say in the results file "
    "that you waited. Of the time spent waiting for the lock, only 10% counts against the time budget.")


def budget_text(limits: Optional["Limits"]) -> str:
    lim = limits or Limits()
    parts = []
    if lim.stage_test_min > 0 and lim.milestone_test_min > 0:   # else no word from the runner: CLAUDE.md's figures hold
        parts.append(TEST_BUDGET_TXT.format(stage=lim.stage_test_min, milestone=lim.milestone_test_min))
    if lim.measure_lock:
        parts.append(MEASURE_LOCK_TXT.format(lock=lim.measure_lock))
    return " ".join(parts)


def span_words(seconds: float) -> str:
    """7200 -> "2 h", 7500 -> "2 h 5 min", 90 -> "2 min"."""
    m = max(1, round(seconds / 60))
    h, m = divmod(m, 60)
    return " ".join(x for x in (f"{h} h" if h else "", f"{m} min" if m else "") if x)


NOTE_TAGS_TXT = ("Start every progress note you write (`msync <id> note`, a Stage log line) with exactly one tag, always in "
                 "English and lower case: [implemented] [improved] [measured] [benchmark] [experiment] [poc] [error] "
                 "[hypothesis] [verified] [refuted] [discarded] [opened] [paused] [stopped], whatever language the note is in (docs/rules/rule-workflow-mode.md, Note tags).")


def repos_text(repo: dict, dev: str) -> str:
    """For a session of a project other than the first: which branch stands for `dev` in the rules, and
    where the project's other repositories are."""
    lines = [f"\nThis project's integration branch is `{dev}`"
             + ("" if dev == "dev" else ": read `dev` in the rules above as that branch") + "."]
    subs = [r for r in repo.get("subs") or [] if r.get("name")]
    if subs:
        lines.append("The project's other repositories: " + "; ".join(
            f"{r['name']} ({r.get('url')})" + (f" at `{r['dir']}` on the main server" if r.get("dir") else "")
            for r in subs) + ".")
    return "\n".join(lines)


def build_prompt(mid: str, sid: str, order_path: str, worktree: str, branch: str, note: str,
                 auto_gate: bool = False, run_id: int = 0, limits: Optional["Limits"] = None) -> str:
    """The fixed, short prompt of §3.5. The work order and CLAUDE.md carry
    everything else. `sid == ALL_STAGES` runs the whole milestone: every
    stage not yet landed, in the order's written order, as one
    workflow-mode run (rule-workflow-mode.md: a run is scoped to one
    milestone)."""
    where = (f"This session already runs in the milestone's worktree `{worktree}` on branch `{branch}`, "
             "cut from the newer of origin/dev and the local dev (docs/rules/rule-dev-branch.md); do not create or enter another worktree.")
    if sid == ALL_STAGES:
        lines = [
            f"Run workflow mode on milestone {mid}, work order `{order_path}`: the whole milestone, every "
            "stage the order's Stage log does not yet record as landed, in the order's written order.",
            "The runner runs each stage in its own session: this session does one step, the first stage the "
            "Stage log does not record as landed, or the milestone close when every stage has landed. When "
            "that stage has landed (its `STAGE <id> landed` line written), end the turn and do not begin the "
            "next stage: the runner asks you for a handoff and opens a new session for it.",
            where,
            "Follow CLAUDE.md's Session Workflow and docs/rules/rule-workflow-mode.md as written, per stage: "
            "the review, the full suite, the commit on the work branch and the Stage log entry. Each stage "
            f"accumulates on `{branch}`; you may push `{branch}` as a backup.",
            "Stop and wait for the operator at every point the order reserves for the operator's word (an "
            "unmarked operator item a stage depends on, a quiet-wrong decision), at a failed review, a red or "
            "unrun suite, or a measured regression.",
            "At the milestone close, stop and report at the land step: what the reviews found, what the "
            "suites showed, the close measurement, what the merge resolved. Merge into dev and push dev; "
            "never push main. " + PUSH_FALLBACK_TXT,
        ]
    else:
        lines = [
            f"Run workflow mode on milestone {mid}, work order `{order_path}`, stage {sid}.",
            where,
            "Follow CLAUDE.md's Session Workflow and docs/rules/rule-workflow-mode.md as written.",
            "Stop and report at the land step: what the review found, what the suite showed, what the merge "
            "resolved. Merge into dev and push dev; never push main. " + PUSH_FALLBACK_TXT,
        ]
    lines.append(AUTO_GATE_ON.format(run=run_id) if auto_gate else AUTO_GATE_OFF)
    if budget_text(limits):
        lines.append(budget_text(limits))
    end = (f"`MILESTONE {mid} closed` when the close is done, or `MILESTONE {mid} stopped: <reason>`"
           if sid == ALL_STAGES else f"`STAGE {sid} landed`, or `STAGE {sid} stopped: <reason>`")
    lines.append("When you need the operator, write the question as plain text and end the turn; the answer "
                 "arrives as the next prompt. Begin each stage with a line `STAGE <id> started` and end it with "
                 f"`STAGE <id> landed` or `STAGE <id> stopped: <reason>`, each on a line of its own; `<id>` is the "
                 f"stage's whole id, `{mid}-S<n>`. End the run with the line {end}.")
    lines.append(NOTE_TAGS_TXT)
    if note.strip():
        lines.append("Operator note: " + note.strip())
    return "\n".join(lines)


class Executor:
    def __init__(self, store: Store, ckdbs_dir: Path, limits: Limits, cli_path: Optional[str] = None,
                 queue: int = 0):
        self.store = store
        self.queue = int(queue)
        self.ids = None         # run and approval ids from the main process; None = this process issues them
        self.extra_env: dict[str, str] = {}     # added to every session's environment (msync's way to main)
        self.on_end = None      # called with the run when its session task ends
        self.on_handoff = None  # called with (run, next run) when a session was handed off at its limit
        self.ckdbs = Path(ckdbs_dir)
        self.limits = limits
        self.cli_path = cli_path
        self.runs: dict[int, Run] = {}
        self.apikey = None      # ApiKey: the server-side key file; None = api billing unavailable
        self.ms = None          # MsState: work status and history, fed by every run
        self._ids_ready = False
        self._next_event = 1
        self._next_approval = 1
        self.closing: Optional[datetime] = None     # set when the service is stopping

    # -- ids, bookkeeping ----------------------------------------------------

    def _init_ids(self) -> None:
        if not self._ids_ready and self.ids is None:
            self._next_event = self.store.max_id("event") + 1
            self._next_approval = self.store.max_id("approval") + 1
            self._ids_ready = True

    async def _new_run_id(self) -> int:
        if self.ids is not None:
            return await self.ids.run()
        return max(int(time.time() * 1000), await asyncio.to_thread(self.store.max_id, "run") + 1,
                   max(self.runs, default=0) + 1)

    async def _new_approval_id(self) -> int:
        if self.ids is not None:
            return await self.ids.approval()
        aid = self._next_approval
        self._next_approval += 1
        return aid

    def recover(self) -> int:
        """Runs of this queue left active by a crash or restart are marked
        `lost`; their session can be resumed from the page (F10)."""
        n = 0
        for r in self.store.runs(limit=50):
            if r["state"] in ACTIVE_STATES and r.get("queue", 0) == self.queue:
                self.store.run_update(r["id"], state="lost", ended_at=datetime.now(timezone.utc),
                                      outcome="the runner restarted while this run was active; resume it")
                n += 1
        return n

    def _restart_outcome(self) -> str:
        at = self.closing.astimezone(timezone(timedelta(hours=9))).strftime("%H:%M:%S") if self.closing else "?"
        return (f"the runner service stopped at {at} KST while this run was active (a restart or deploy); "
                "the session is saved: resume it")

    async def shutdown(self, wait_s: float = 5.0) -> None:
        """The service is stopping: the active runs end as `lost`, with the
        reason, and their sessions stay resumable. A queued item that was
        running is resumed by the scheduler after the restart."""
        self.closing = datetime.now(timezone.utc)
        tasks = []
        for run in self.active_runs():
            await self._failure(run, cause="runner restart", detail=self._restart_outcome())
            if run.task and not run.task.done():
                run.task.cancel()
                tasks.append(run.task)
        if tasks:
            await asyncio.wait(tasks, timeout=wait_s)

    async def _failure(self, run: Run, *, cause: str, detail: str, error: Optional[str] = None,
                       exit_code: Optional[int] = None) -> None:
        """One event that says why a run ended badly, for the run page."""
        await self._emit(run, "failure", cause=cause, detail=detail, error=error, exit_code=exit_code,
                         stderr=list(run.stderr_tail)[-30:])

    def active_runs(self) -> list[Run]:
        return [r for r in self.runs.values() if r.state in ACTIVE_STATES]

    def active_for(self, mkey: str, project: Optional[str] = None) -> Optional[Run]:
        """A milestone has one worktree, so at most one session per milestone (of one project: two projects
        may name a milestone alike)."""
        for r in self.active_runs():
            if r.mkey == mkey and (getattr(r, "project", None) or None) == (project or None):
                return r
        return None

    # -- worktree ------------------------------------------------------------

    def _git(self, *args: str, cwd: Optional[Path] = None, timeout: int = 600) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd or self.ckdbs), capture_output=True, text=True,
                              timeout=timeout)

    def repo_dir(self, repo: Optional[dict]) -> tuple[Path, str]:
        """Where a project's main repository is on this host, and the branch its work starts from.

        The first project (no `repo`, or `first`) is the worker's configured clone and `dev`, as before
        projects. Another project's: RUNNER_REPO_DIR_<KEY> when set; else the directory main has for it,
        when that is a clone on this host too; else ~/workspaces/<name>; else a clone the worker keeps
        itself under RUNNER_REPOS_DIR (~/bench-runs/orchestration/repos), made from the URL on first use."""
        if not repo or repo.get("first") or not repo.get("main"):
            return self.ckdbs, "dev"
        main, key = repo["main"], str(repo.get("project") or "")
        branch = main.get("branch") or "dev"
        named = os.environ.get("RUNNER_REPO_DIR_" + re.sub(r"[^A-Za-z0-9]", "_", key).upper())
        for cand in (named, main.get("dir"), str(Path.home() / "workspaces" / str(main.get("name") or ""))):
            if cand and (Path(cand) / ".git").exists():
                return Path(cand), branch
        if named:
            raise RuntimeError(f"RUNNER_REPO_DIR for project {key} names {named}, which is not a git clone")
        url = str(main.get("url") or "")
        if not re.fullmatch(r"(?:https://|ssh://|git@)[A-Za-z0-9@:._~/-]+", url) or ".." in url:
            raise RuntimeError(f"project {key}: its main repository has no clone on this host and no usable URL")
        root = Path(os.environ.get("RUNNER_REPOS_DIR") or Path.home() / "bench-runs" / "orchestration" / "repos")
        dest = root / key / re.sub(r"[^A-Za-z0-9._-]", "-", str(main.get("name") or "repo"))
        if not (dest / ".git").exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            p = subprocess.run(["git", "clone", "-q", "--", url, str(dest)], capture_output=True, text=True,
                               timeout=1800, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
            if p.returncode != 0:
                raise RuntimeError(f"project {key}: git clone of its main repository failed: {p.stderr.strip()[:300]}")
        return dest, branch

    def pick_base(self, base: Optional[Path] = None, dev: str = "dev") -> str:
        """The newer of origin/dev and the local dev: a descendant wins; when they
        have diverged, the later committer date wins. Falls back to origin/dev.
        (`dev` is the project's branch: dev for the first project.)"""
        git = lambda *a: self._git(*a, cwd=base)
        if git("rev-parse", "--verify", "-q", f"refs/heads/{dev}").returncode != 0:
            return f"origin/{dev}"
        if git("merge-base", "--is-ancestor", f"origin/{dev}", f"refs/heads/{dev}").returncode == 0:
            return dev
        if git("merge-base", "--is-ancestor", f"refs/heads/{dev}", f"origin/{dev}").returncode == 0:
            return f"origin/{dev}"
        def ts(ref: str) -> int:
            r = git("log", "-1", "--format=%ct", ref)
            return int(r.stdout.strip() or 0) if r.returncode == 0 else 0
        return dev if ts(f"refs/heads/{dev}") > ts(f"origin/{dev}") else f"origin/{dev}"

    def prepare_worktree(self, mid: str, base: Optional[Path] = None, dev: str = "dev") -> tuple[str, Path]:
        """Workers on one host share one clone of a repository: their fetches and
        worktree adds take turns (a flock on a file in the clone's git dir)."""
        base = Path(base) if base is not None else self.ckdbs
        branch = f"wf-{mid.lower()}"
        wt = base / ".claude" / "worktrees" / branch
        if (wt / ".git").exists():
            return branch, wt
        import fcntl
        gd = self._git("rev-parse", "--git-common-dir", cwd=base)
        lock = (base / gd.stdout.strip()) / "runner-prepare.lock" if gd.returncode == 0 else None
        with open(lock, "a") if lock else open(os.devnull, "a") as lf:
            if lock:
                fcntl.flock(lf, fcntl.LOCK_EX)
            return self._prepare_worktree_locked(branch, wt, base, dev)

    def _prepare_worktree_locked(self, branch: str, wt: Path, base: Optional[Path] = None,
                                 dev: str = "dev") -> tuple[str, Path]:
        if (wt / ".git").exists():
            return branch, wt
        git = lambda *a: self._git(*a, cwd=base)
        f = git("fetch", "-q", "origin", dev)
        if f.returncode != 0:
            raise RuntimeError(f"git fetch origin {dev} failed: {f.stderr.strip()}")
        local = git("rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0
        remote = git("ls-remote", "--exit-code", "--heads", "origin", branch).returncode == 0
        if local:
            p = git("worktree", "add", str(wt), branch)
        elif remote:
            git("fetch", "-q", "origin", f"{branch}:{branch}")
            p = git("worktree", "add", str(wt), branch)
        else:
            p = git("worktree", "add", "-b", branch, str(wt), self.pick_base(base, dev))
        if p.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {p.stderr.strip()}")
        return branch, wt

    # -- start / control -----------------------------------------------------

    async def start(self, *, mkey: str, mid: str, sid: str, order_path: str, note: str = "",
                    resume_of: Optional[dict] = None, handoff_of: Optional[dict] = None,
                    auto_gate: bool = False,
                    model: Optional[str] = None, billing: Optional[str] = None,
                    queue: Optional[int] = None, handoff_text: str = "", handoff_reason: str = "requeue",
                    generation: int = 0, key_slot: int = 0, repo: Optional[dict] = None) -> Run:
        """`repo`: the project's repositories (projects.describe); None = the first project."""
        if queue is not None and int(queue) != self.queue:
            raise RuntimeError(f"this executor runs queue {self.queue}, not queue {queue}")
        model = check_model(model)
        # The fallback key is chosen only by the credit hand-off (_next_credential), which checked it.
        billing = self.check_billing(billing) if not key_slot else billing
        project = (repo or {}).get("project") if repo and not repo.get("first") else None
        busy = self.active_for(mkey, project)
        if busy is not None:
            raise RuntimeError(f"run {busy.id} is already active on {mkey}; its worktree takes one session at a time")
        await asyncio.to_thread(self._init_ids)
        if project:
            base, dev = await asyncio.to_thread(self.repo_dir, repo)
            branch, wt = await asyncio.to_thread(self.prepare_worktree, mid, base, dev)
        else:
            branch, wt = await asyncio.to_thread(self.prepare_worktree, mid)
        run_id = await self._new_run_id()
        if resume_of:
            prompt = note.strip() or RESUME_DEFAULT
            prompt += "\n" + (AUTO_GATE_ON.format(run=run_id) if auto_gate else AUTO_GATE_OFF)
            if budget_text(self.limits):
                prompt += "\n" + budget_text(self.limits)
        else:
            prompt = build_prompt(mid, sid, order_path, str(wt), branch, note, auto_gate, run_id, self.limits)
            if project:
                prompt += repos_text(repo, dev)
        run = Run(id=run_id, queue=self.queue, project=project, repo=repo if project else None, auto_gate=auto_gate, billing=billing, model=model, mkey=mkey, mid=mid, sid=sid, order_path=order_path,
                  branch=branch, worktree=str(wt), prompt=prompt, started_at=datetime.now(timezone.utc),
                  resumed_from=resume_of["id"] if resume_of else None,
                  resume_session=resume_of["session_id"] if resume_of else None,
                  handoff_from=handoff_of["id"] if handoff_of and not resume_of else None,
                  handoff_session=handoff_of["session_id"] if handoff_of and not resume_of else None,
                  handoff_text=handoff_text if handoff_of and not resume_of else "",
                  handoff_reason=handoff_reason, note=note, generation=generation,
                  key_slot=key_slot if billing == "api" else 0)
        run.commands = asyncio.Queue()
        run.poke = asyncio.Event()
        await asyncio.to_thread(self.store.run_insert, {
            "id": run.id, "mkey": mkey, "sid": sid, "branch": branch, "worktree": str(wt), "prompt": prompt,
            "session_id": run.resume_session, "resumed_from": run.resumed_from or run.handoff_from,
            "started_at": run.started_at,
            "state": run.state, "auto_gate": auto_gate, "queue": self.queue, "project": project})
        await asyncio.to_thread(self.store.run_set_model, run.id, model)
        self.runs[run.id] = run
        run.task = asyncio.create_task(self._main(run), name=f"run-{run.id}")
        return run

    async def set_auto_gate(self, run: Run, on: bool) -> None:
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        await run.commands.put(("auto_gate", on))

    async def send(self, run: Run, text: str) -> None:
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        await run.commands.put(("prompt", text))

    async def interrupt(self, run: Run, then: Optional[str] = None) -> None:
        """Interrupts the running turn. `then` is the operator's "interrupt and say": a prompt the session
        gets once the interrupted turn has ended; with no turn running it is a plain prompt."""
        if run.state not in ACTIVE_STATES:
            raise RuntimeError(f"run is {run.state}")
        await run.commands.put(("interrupt", then or None))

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

    async def _record(self, run: Run, kind: str, **kw) -> None:
        if self.ms is None:
            return
        try:
            await asyncio.to_thread(self.ms.apply, run.mkey, kind, source="runner", run_id=run.id,
                                    session=f"run-{run.id}", **kw)
        except Exception as e:
            run.last_error = f"status not recorded ({kind}): {e}"
            log.exception("status event %s failed", kind)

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
        if f.get("state") == "running" and run.state != "running":
            run.turn_started_at = time.monotonic()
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
            if run.heartbeat_open:
                return PermissionResultDeny(message="This is the runner's heartbeat turn: no tool call; answer "
                                                    "with one status line and end the turn.")
            d: Decision = tool_decision(tool, inp)
            what = describe(tool, inp)
            if d.action == "allow":
                return PermissionResultAllow()
            if d.action == "ask" and run.auto_gate and auto_gate_allows(tool, inp):
                await self._emit(run, "auto-approved", tool=tool, ask=what, reason=d.reason)
                return PermissionResultAllow()
            if d.action == "ask" and run.auto_gate:
                # Auto gate means the operator is not answering: never park the run on an approval.
                d = Decision("deny", f"{d.reason}: held under auto gate, so it is refused instead of waiting for "
                                     "the operator. Do it another way, or leave it out, record that with msync, "
                                     "and continue.")
            if d.action == "deny":
                run.errors += 1
                await self._emit(run, "denied", tool=tool, ask=what, reason=d.reason)
                return PermissionResultDeny(message=d.reason)
            aid = await self._new_approval_id()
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

    def _options(self, run: Run, *, resume: Optional[str] = None, max_turns: Optional[int] = None):
        from claude_agent_sdk import ClaudeAgentOptions
        env = {"RUNNER_RUN_ID": str(run.id), "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
        if run.project:
            env["RUNNER_PROJECT"] = run.project     # msync names the project its milestone is of
        env.update(self.extra_env)
        env.update(self._credential_env(run))
        return ClaudeAgentOptions(
            cwd=run.worktree,
            permission_mode="default",
            can_use_tool=self._can_use_tool(run),
            resume=resume or run.resume_session,
            model=run.model,
            max_turns=max_turns or self.limits.max_turns,
            # No max_budget_usd: no cost ends a session, and none is shown to it (Limits.cost_warn_usd).
            cli_path=self.cli_path,
            env=env,
            stderr=lambda line: self._stderr(run, line),
            max_buffer_size=CLI_MAX_BUFFER,
        )

    async def _take_handoff(self, run: Run) -> None:
        """The old session (run.handoff_session) writes a handoff; the new
        session's prompt carries it. A failed or empty handoff does not stop
        the run: the new session is told to rebuild the state itself."""
        from claude_agent_sdk import AssistantMessage, ClaudeSDKClient, ResultMessage, TextBlock
        ask = HANDOFF_PROMPT.format(why=HANDOFF_WHY.get(run.handoff_reason, HANDOFF_WHY["requeue"]))
        await self._emit(run, "operator", text=f"(handoff from run {run.handoff_from}, session "
                                               f"{run.handoff_session})\n" + ask, auto=True)
        texts: list[str] = []
        error = None
        try:
            opts = self._options(run, resume=run.handoff_session, max_turns=HANDOFF_MAX_TURNS)
            async with ClaudeSDKClient(options=opts) as client:
                await client.query(ask)
                async for msg in client.receive_response():
                    if isinstance(msg, AssistantMessage) and not msg.parent_tool_use_id:
                        texts += [b.text for b in msg.content if isinstance(b, TextBlock) and b.text.strip()]
                    elif isinstance(msg, ResultMessage):
                        if msg.is_error:
                            error = "; ".join(msg.errors or []) or msg.subtype
                        await self._emit(run, "system", subtype="handoff",
                                         data={"message": f"handoff written: {msg.num_turns} turn(s), "
                                                          f"${msg.total_cost_usd or 0:.2f}"})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            log.warning("run %s: handoff from session %s failed: %s", run.id, run.handoff_session, error)
        handoff = texts[-1] if texts else ""
        if handoff:
            await self._emit(run, "text", text=handoff)
        await self._attach_handoff(run, handoff, error)

    async def _attach_handoff(self, run: Run, handoff: str, error: Optional[str] = None) -> None:
        if handoff.strip():
            run.prompt += (f"\n\nHANDOFF from the previous session of this milestone (run {run.handoff_from}). "
                           "You are a new session taking its work over; the order, its Stage log and the work "
                           "branch remain the record, and where they disagree with the handoff, they win.\n"
                           "<handoff>\n" + handoff.strip() + "\n</handoff>")
        else:
            await self._emit(run, "error", text=f"handoff from run {run.handoff_from} not written: {error or 'empty'}")
            run.prompt += (f"\n\nThe previous session of this milestone (run {run.handoff_from}) could not write a "
                           "handoff. Before any work, rebuild where it stopped from the order's Stage log, the work "
                           "branch's commits, the worktree's uncommitted files and the milestone's msync history.")

    def check_billing(self, billing: Optional[str], queue: Optional[int] = None) -> str:
        """A valid billing mode, and for api, a usable key on this host now."""
        from .billing import check_mode
        mode = check_mode(billing)
        if mode == "api":
            st = self.apikey.status() if self.apikey else {"available": False, "problem": "no key file configured"}
            if not st["available"]:
                raise ValueError(f"api billing is not available: {st['problem']}")
        return mode

    def _credential_env(self, run: Run) -> dict:
        from .billing import ApiKey
        key = self.apikey or ApiKey(Path("/nonexistent"))
        try:
            return key.env(run.billing, run.key_slot)
        except ValueError as e:
            # Never leave a queue stuck on a missing key: fall back to the plan's usage and say so.
            log.warning("run %s: %s; using the subscription", run.id, e)
            run.billing = "subscription"
            return key.env("subscription")

    def _stderr(self, run: Run, line: str) -> None:
        run.stderr_tail.append(mask_secrets(line.rstrip())[:500])
        log.debug("claude[%s]: %s", run.id, line)

    # A stage is named by its id (`WAL-AB-002-S2`) or, as an order with a long milestone id writes it, by
    # its own part alone (`S2`): run 1796310939264 ended S2 with `STAGE S2 landed`, which was not read, so
    # no session followed it and it sat until the wall-clock limit.
    _SHORT = re.compile(r"S[0-9a-z]+(?:-[a-z0-9]+)?")
    _END = re.compile(rf"\b(MILESTONE|STAGE)\s+({MID}(?:-{_SHORT.pattern})?|{_SHORT.pattern})"
                      r"\s+(started|closed|landed|stopped)(?::\s*(.*))?")

    @staticmethod
    def _own_line(text: str, ident: str, what: str = "landed") -> bool:
        """`STAGE <id> landed` on a line of its own (markdown marks allowed), not quoted in prose."""
        return re.search(r"(?m)^[\s`*_>#-]*STAGE\s+" + re.escape(ident) + r"\s+" + what + r"\b", text or "") is not None

    def _markers(self, run: Run, text: str) -> list[tuple]:
        """Reads the end markers; returns the status events they make."""
        out = []
        for kind, ident, what, why in self._END.findall(text or ""):
            written = ident
            if self._SHORT.fullmatch(ident):
                # the stage's own part alone: this milestone's stage, and only on a line of its own
                if kind != "STAGE" or not self._own_line(text, ident, what):
                    continue
                ident = f"{run.mid}-{ident}"
            ev = {"started": "stage-started", "landed": "stage-landed", "stopped": "stage-stopped"}.get(what)
            if kind == "STAGE" and ident.startswith(run.mid + "-S") and ev:
                out.append((ev, {"stage": ident, "note": why.strip()[:500] or None}))
            elif kind == "MILESTONE" and ident == run.mid and what == "closed":
                out.append(("closed", {"status": "closed"}))
            if (run.sid == ALL_STAGES and kind == "STAGE" and what == "landed" and ident.startswith(run.mid + "-S")
                    and self._own_line(text, written)):
                run.stage_done = ident
            if run.sid == ALL_STAGES and kind == "MILESTONE" and ident == run.mid and what in ("closed", "stopped"):
                run.finished_marker = what if what != "stopped" else f"stopped: {why.strip()[:200]}"
            elif run.sid != ALL_STAGES and kind == "STAGE" and ident == run.sid and what != "started":
                run.finished_marker = what if what != "stopped" else f"stopped: {why.strip()[:200]}"
        return out

    async def _render(self, run: Run, msg: Any) -> None:
        from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage, TextBlock, ThinkingBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)
        if isinstance(msg, SystemMessage):
            if msg.subtype == "init":
                used = msg.data.get("model")
                if used and used != run.model_used:
                    run.model_used = used
                    try:
                        await asyncio.to_thread(self.store.run_set_model, run.id, run.model, used)
                    except Exception:
                        log.exception("model not stored")
                sid = msg.data.get("session_id")
                if sid and sid != run.session_id:
                    await self._set(run, session_id=sid)
                await self._emit(run, "system", subtype="init", model=msg.data.get("model"),
                                 cwd=msg.data.get("cwd"), tools=len(msg.data.get("tools") or []))
                run.turn_open = True
            else:
                if msg.subtype == "background_tasks_changed":
                    run.background = {str(t.get("task_id")): str(t.get("description") or t.get("task_type") or "")
                                      for t in (msg.data.get("tasks") or []) if isinstance(t, dict)}
                    run.bg_changed_at = time.monotonic()
                    self._poke(run)
                await self._emit(run, "system", subtype=msg.subtype,
                                 data={k: v for k, v in msg.data.items() if k in ("message", "status", "content")})
        elif isinstance(msg, AssistantMessage):
            run.turn_open = True
            if msg.error:
                run.errors += 1
                run.last_error = str(msg.error)
                await self._emit(run, "error", text=str(msg.error))
                if msg.error == "billing_error" and run.billing == "api" and not run.credit_out:
                    run.credit_out = True       # _main closes the session; _hand_over picks the next credential
                    self._poke(run)
            for b in msg.content:
                if isinstance(b, TextBlock):
                    if not msg.parent_tool_use_id and run.rotate == "asked":
                        if b.text.strip():      # the handoff turn: its text is the handoff, not the work's markers
                            run.handoff_parts.append(b.text)
                    elif not msg.parent_tool_use_id and not run.heartbeat_open:
                        for kind, kw in self._markers(run, b.text):
                            await self._record(run, kind, **kw)
                    if not msg.parent_tool_use_id and run.rotate != "asked":
                        await self._progress(run, b.text)
                        run.beat_pending = False
                    quiet = run.heartbeat_open or (run.heartbeats > 0 and NO_CHANGE.match(b.text or "") is not None)
                    await self._emit(run, "text", text=b.text, sub=bool(msg.parent_tool_use_id),
                                     **({"heartbeat": True} if quiet else {}))
                elif isinstance(b, ThinkingBlock):
                    if b.thinking:
                        await self._emit(run, "thinking", text=b.thinking)
                elif isinstance(b, ToolUseBlock):
                    what = describe(b.name, b.input)
                    run.inflight[b.id] = (b.name, what, time.monotonic())
                    await self._emit(run, "tool", id=b.id, name=b.name, what=what,
                                     input=b.input, sub=bool(msg.parent_tool_use_id))
        elif isinstance(msg, UserMessage):
            if isinstance(msg.content, list):
                for b in msg.content:
                    if isinstance(b, ToolResultBlock):
                        run.inflight.pop(b.tool_use_id, None)
                        self._poke(run)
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
            run.inflight.clear()
            run.turn_open, run.turn_ended_at = False, time.monotonic()
            run.beat_pending = False
            await self._cost_warning(run, msg.total_cost_usd)
            if run.heartbeat_open:
                # The heartbeat's answer: the session waits as before; what arrived meanwhile goes on now.
                run.heartbeat_open = False
                await self._set(run, state="idle", cost=msg.total_cost_usd, turns=msg.num_turns,
                                outcome=run.idle_outcome)
                for c in run.held:
                    await run.commands.put(c)
                run.held = []
                self._poke(run)
                return
            if run.rotate == "asked":
                # A turn ended after the handoff was asked for. With the closing line it is the
                # handoff; without, the session waits for what it left running, or this was the
                # turn that ended as the ask was sent (_rotation decides, after a pause).
                text = "\n\n".join(run.handoff_parts).strip()
                run.last_parts, run.handoff_parts = run.handoff_parts, []
                if HANDOFF_DONE in text:
                    run.handoff_text = text.replace("`" + HANDOFF_DONE + "`", "").replace(HANDOFF_DONE, "").strip()
                    run.rotate = "written"
                await self._set(run, state="idle", cost=msg.total_cost_usd, turns=msg.num_turns,
                                outcome=f"{self._why_words(run)}: the handoff is written" if run.rotate == "written"
                                else f"{self._why_words(run)}: waiting for the handoff")
                self._poke(run)
                return
            interrupted = (msg.terminal_reason or "").startswith("aborted")
            state = "interrupted" if interrupted else "idle"
            outcome = None
            if msg.subtype.startswith("error_max_turns") or msg.terminal_reason == "max_turns":
                outcome = f"turn limit {self.limits.max_turns} reached"
            done = run.finished_marker is not None
            if done and not interrupted:
                outcome = outcome or f"finished: {run.finished_marker}"
            await self._set(run, state=state, cost=msg.total_cost_usd, turns=msg.num_turns,
                            outcome=outcome or ("interrupted by the operator" if interrupted
                                                else "turn ended; waiting for the operator"))
            self._poke(run)
            if run.stage_done and not done and not interrupted:
                return                  # the stage landed: _rotation hands it off, it is not continued here
            if (run.auto_gate and not interrupted and not done and outcome is None
                    and run.auto_continues < MAX_AUTO_CONTINUES):
                run.auto_continues += 1
                scope = "milestone" if run.sid == ALL_STAGES else f"stage {run.sid}"
                await run.commands.put(("auto", AUTO_CONTINUE.format(scope=scope)))
            elif run.auto_gate and not done and run.auto_continues >= MAX_AUTO_CONTINUES:
                await self._set(run, outcome=f"auto gate stopped after {MAX_AUTO_CONTINUES} automatic "
                                             "continues without the end marker; waiting for the operator")

    async def _cost_warning(self, run: Run, cost: Optional[float]) -> None:
        """The cost is known at a turn's end. Past the figure, and past each
        multiple of it, the run's events say so once; the session is not told
        and goes on."""
        mark = self.limits.cost_warn_usd
        if not mark or mark <= 0 or not cost:
            return
        times = int(cost // mark)
        if times <= run.cost_warned:
            return
        run.cost_warned = times
        text = (f"this session has cost ${cost:.2f}, past ${mark * times:g} (the runner warns at every "
                f"${mark:g}); it is not stopped and is not told")
        log.warning("run %s (%s): %s", run.id, run.mkey, text)
        await self._emit(run, "warning", what="cost", text=text, cost=cost)

    # -- handoff at the session limit -----------------------------------------

    @staticmethod
    def _poke(run: Run) -> None:
        if run.poke is not None:
            run.poke.set()

    async def _note(self, run: Run, message: str) -> None:
        await self._emit(run, "system", subtype="handoff", data={"message": message})

    async def _ask_handoff(self, run: Run, client, carry: Optional[str] = None) -> None:
        """The live session is told to stop and hand off. Its turn may be
        running: the CLI delivers the prompt after the tool call in flight."""
        run.carry = carry
        run.rotate, run.asked_at, run.handoff_parts, run.last_parts = "asked", time.monotonic(), [], []
        running = [w for _, w, _ in run.inflight.values()] + [w for w in run.background.values() if w]
        busy = (" By the runner's count these are running now: " + "; ".join(running)[:600] + ".") if running else ""
        if run.rotate_why == "stage":
            ask = STAGE_PROMPT.format(stage=run.stage_done, running=busy)
        else:
            ask = ROTATE_PROMPT.format(
                age=span_words((datetime.now(timezone.utc) - run.started_at).total_seconds()),
                limit=span_words(self.limits.session_max_s), running=busy)
        await self._emit(run, "operator", text=ask, auto=True)
        await self._set(run, state="running", outcome=f"{self._why_words(run)}: the handoff is asked for")
        run.turn_open = True
        await client.query(ask)

    async def _progress(self, run: Run, text: str) -> None:
        """A `PROGRESS [tag] ...` line is recorded once as a milestone note: the web's History shows it."""
        for tag, what in PROGRESS_LINE.findall(text or ""):
            what = what.strip()
            key = (tag, what.lower())
            if not what or key in run.progress_seen:
                continue
            run.progress_seen.add(key)
            await self._record(run, "note", note=f"[{tag}] {what}"[:480])

    def _heartbeat_due(self, run: Run) -> Optional[float]:
        """Seconds until the next heartbeat; None when none is to be sent: switched off, one
        unanswered, a handoff under way, an approval waited for, the work finished.
        Idle: counted from the last turn's end. A turn running: from the last heartbeat or the turn's start."""
        if (self.limits.heartbeat_s <= 0 or run.heartbeat_open or run.beat_pending or run.rotate is not None
                or run.finished_marker is not None or run.stage_done
                or any(a.answer is None for a in run.approvals.values())):
            return None
        if run.state == "idle" and not run.turn_open and run.turn_ended_at:
            since = max(run.turn_ended_at, run.beat_at)
        elif run.state == "running" and run.turn_open:
            since = max(run.beat_at, run.turn_started_at)
        else:
            return None
        return since + self.limits.heartbeat_s - time.monotonic()

    async def _heartbeat(self, run: Run, client) -> None:
        run.heartbeats += 1
        run.beat_at = time.monotonic()
        if run.state == "running" and run.turn_open:
            # Mid-turn: the CLI gives it to the model after the tool call in flight; the work goes on.
            run.beat_pending = True
            await self._emit(run, "operator", text=HEARTBEAT_RUNNING_PROMPT, auto=True, heartbeat=True)
            await client.query(HEARTBEAT_RUNNING_PROMPT)
            return
        run.heartbeat_open, run.idle_outcome = True, run.outcome
        await self._emit(run, "operator", text=HEARTBEAT_PROMPT, auto=True, heartbeat=True)
        run.turn_open = True            # the run's state stays idle: it is still the wait it was in
        await client.query(HEARTBEAT_PROMPT)

    def _why_words(self, run: Run) -> str:
        if run.rotate_why == "billing":
            return f"the {'fallback' if run.key_slot else 'main'} API key's credit is used up"
        if run.rotate_why == "stage":
            return f"stage {run.stage_done} landed"
        return f"session limit {span_words(self.limits.session_max_s)}"

    async def _rotation(self, run: Run, client, mark: float) -> bool:
        """One step of the handoff at the session limit; True when this
        session's part is over and the loop is to be left.

        due:   the mark is passed. A session whose turn is running is told
               at once (_ask_handoff): the command in flight ends first. A
               session between turns is not touched until its next turn
               would start (_main's commands).
        asked: the session lets its build, test or measurement end - in the
               background too - and writes the handoff, closing it with
               HANDOFF_DONE. A turn that ends without that line is not the
               handoff: the session waits for something (its background
               tasks are known from the CLI), or the turn ended as the ask
               was sent and the next one begins at once.
        The handoff has until session_wait_s after the mark. Then what is
        still running is cut, and a handoff not written is taken by resuming
        the session (the next run's _take_handoff).
        """
        lim, t = self.limits, time.monotonic()
        if run.rotate == "off":
            return False
        if run.rotate is None and run.stage_done and run.finished_marker is None:
            # One session per stage: the stage landed, so the next stage goes to a new session.
            run.rotate, run.rotate_since, run.rotate_why = "due", t, "stage"
            await self._note(run, f"stage {run.stage_done} landed: handing off to a new session for the next "
                                  "stage")
        if run.rotate is None:
            if lim.session_max_s <= 0 or t < mark or run.finished_marker is not None:
                return False
            if 0 < lim.max_sessions <= run.generation + 1:
                run.rotate = "off"
                await self._note(run, f"session limit {span_words(lim.session_max_s)} reached, and this is session "
                                      f"{run.generation + 1} of at most {lim.max_sessions} in a row on this stage: "
                                      "no handoff; it ends at its other limits")
                return False
            run.rotate, run.rotate_since = "due", t
            busy = "; ".join([w for _, w, _ in run.inflight.values()] + [w for w in run.background.values() if w])
            await self._note(run, f"session limit {span_words(lim.session_max_s)} reached: handing off to a new "
                                  "session" + (f". Running now, and not cut: {busy[:300]}" if busy else ""))
        if run.rotate == "due":
            if run.finished_marker is not None:
                run.rotate = "off"          # the work ended meanwhile: nothing to hand off
            elif run.state == "running" or (run.rotate_why == "stage" and run.state == "idle"):
                await self._ask_handoff(run, client)    # a landed stage is handed off between turns too
            return False                    # between turns, or held on an approval: nothing is asked yet
        if run.rotate == "asked":
            late = t > max(run.asked_at + HANDOFF_TURN_MIN_S, run.rotate_since + lim.session_wait_s)
            if run.turn_open and not late:
                return False
            quiet = t - max(run.turn_ended_at, run.bg_changed_at, run.asked_at) >= HANDOFF_SETTLE_S
            if not late and (run.background or not quiet):
                return False                # it waits for what it left running, or its next turn is beginning
            parts = run.handoff_parts if run.turn_open else run.last_parts
            text = "\n\n".join(parts).strip()
            if late:
                busy = "; ".join([w for _, w, _ in run.inflight.values()] + [w for w in run.background.values() if w])
                await self._note(run, f"no handoff {span_words(t - run.rotate_since)} after the session limit"
                                      + (f"; still running, and cut now: {busy[:300]}" if busy else "")
                                      + ": the session is closed")
                if run.turn_open:
                    try:
                        await client.interrupt()
                    except Exception:
                        log.exception("run %s: interrupt at the handoff's deadline failed", run.id)
            if len(text) >= HANDOFF_MIN_CHARS and HANDOFF_WAITING not in text[-300:]:
                run.handoff_text, run.rotate = text, "written"      # a handoff without its closing line
            else:
                run.rotate = "failed"
                await self._note(run, "this session wrote no handoff: the next run asks it again, by resuming it")
        return run.rotate in ("written", "failed")

    def _next_credential(self, run: Run) -> tuple[str, int]:
        """(billing, key slot) for the session after this one. Out of credit:
        main key -> fallback key (if its file is usable) -> subscription."""
        if run.rotate_why != "billing":
            return run.billing, run.key_slot
        if run.billing == "api" and run.key_slot == 0 and self.apikey is not None and self.apikey.has(1):
            return "api", 1
        return "subscription", 0

    async def _hand_over(self, run: Run) -> None:
        """The session is closed and its run ended: the next session starts,
        with the handoff this one wrote, or, without one, by asking this
        session for it again (resumed, read only; after a credit hand-off it
        is resumed on the next credential, since the old one has none left)."""
        billing, slot = self._next_credential(run)
        if run.rotate_why == "billing":
            await self._note(run, "API credit used up: the next session runs on "
                                  + ("the fallback API key" if billing == "api" else "the subscription"))
        note = run.note
        if run.carry:
            note = (note.strip() + "\n" if note.strip() else "") + (
                "The operator's word that arrived as the previous session was handed off, not yet acted on: "
                + run.carry.strip())
        try:
            succ = await self.start(mkey=run.mkey, mid=run.mid, sid=run.sid, order_path=run.order_path, note=note,
                                    handoff_of={"id": run.id, "session_id": run.session_id},
                                    handoff_text=run.handoff_text, handoff_reason=run.rotate_why,
                                    auto_gate=run.auto_gate, model=run.model, billing=billing, key_slot=slot,
                                    repo=run.repo,
                                    generation=(0 if run.rotate_why == "stage" else
                                                run.generation if run.rotate_why == "billing" else
                                                run.generation + 1))
        except Exception as e:
            log.exception("run %s: the next session could not start", run.id)
            run.errors += 1
            run.last_error = f"{type(e).__name__}: {e}"
            run.rotation = f"failed: the next session could not start: {run.last_error}"[:400]
            await self._emit(run, "error", text=run.rotation)
            await self._set(run, state="failed", outcome=f"{self._why_words(run)}: handed off, but {run.rotation[8:]}"[:250])
            return
        run.successor, run.rotation = succ.id, "started"
        await self._set(run, outcome=f"{self._why_words(run)}: handed off to run {succ.id}")
        if self.on_handoff is not None:
            try:
                self.on_handoff(run, succ)
            except Exception:
                log.exception("run %s: handoff hook failed", run.id)

    async def _main(self, run: Run) -> None:
        from claude_agent_sdk import ClaudeSDKClient
        deadline = time.monotonic() + self.limits.max_wall_s
        handed = recorded = False
        try:
            if run.handoff_text.strip():
                await self._emit(run, "text", text=f"(handoff written by run {run.handoff_from})\n" + run.handoff_text)
                await self._attach_handoff(run, run.handoff_text)
            elif run.handoff_session:
                await self._take_handoff(run)
            elif run.handoff_from:
                await self._attach_handoff(run, "", "the previous run has no session to ask")
            await self._emit(run, "operator", text=run.prompt, first=True)
            await self._record(run, "session-start", branch=run.branch, worktree=run.worktree,
                               note=f"runner run {run.id}" + (" (auto gate)" if run.auto_gate else "")
                               + f", model {run.model or 'default'}")
            async with ClaudeSDKClient(options=self._options(run)) as client:
                await self._set(run, state="running")
                run.turn_open = True
                await client.query(run.prompt)

                async def reader():
                    async for msg in client.receive_messages():
                        await self._render(run, msg)

                rd = asyncio.create_task(reader())
                mark = time.monotonic() + self.limits.session_max_s
                while True:
                    if run.credit_out:
                        # Out of credit: this session can write no handoff; the next one, on the next
                        # credential, asks it for one by resuming it (_take_handoff).
                        run.rotate_why, handed = "billing", True
                        await self._note(run, "API credit used up (billing_error): the session is closed")
                        rd.cancel()
                        break
                    if await self._rotation(run, client, mark):
                        handed = True
                        rd.cancel()
                        break
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        if run.finished_marker is not None and not run.turn_open:
                            # The work ended with its marker and the session only waits. A run a
                            # queue's item owns is stopped by that queue's flow at the marker; one
                            # started outside the queues (the run page's resume) has no flow, so
                            # it is closed here. Nothing is running to interrupt, and "interrupted"
                            # would read as work cut short (GE, run 1796219899182, 2026-12-03).
                            await self._emit(run, "warning", what="wall",
                                             text=f"wall-clock limit {self.limits.max_wall_s} s reached after the "
                                                  f"work finished ({run.finished_marker}): the session is closed")
                            rd.cancel()
                            break
                        await client.interrupt()
                        await self._set(run, state="interrupted",
                                        outcome=f"wall-clock limit {self.limits.max_wall_s} s reached")
                        deadline = time.monotonic() + 10 ** 9
                        continue
                    left = mark - time.monotonic()
                    if run.rotate is None and self.limits.session_max_s > 0 and left > 0:
                        timeout = min(timeout, 30, max(0.05, left))
                    elif run.rotate == "asked" or (run.rotate == "due" and run.state == "running"):
                        timeout = min(timeout, 1.0)     # a handoff is under way: its steps are timed
                    else:
                        timeout = min(timeout, 30)
                    beat = self._heartbeat_due(run)
                    if beat is not None:
                        if beat <= 0:
                            await self._heartbeat(run, client)
                            continue
                        timeout = min(timeout, max(0.05, beat))
                    get = asyncio.create_task(run.commands.get())
                    pk = asyncio.create_task(run.poke.wait())
                    done, _ = await asyncio.wait({get, rd, pk}, timeout=timeout,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if pk in done:
                        run.poke.clear()
                    else:
                        pk.cancel()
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
                    if run.heartbeat_open and cmd in ("prompt", "auto", "auto_gate"):
                        run.held.append((cmd, arg))     # after the heartbeat's one-line answer
                        continue
                    if (run.rotate == "due" and run.state in ("idle", "interrupted")
                            and run.finished_marker is None
                            and (cmd == "prompt" or (cmd == "auto" and run.auto_gate and run.state == "idle"))):
                        # The next turn would start in a session past its limit: the handoff is asked
                        # for instead, and the operator's prompt goes to the next session.
                        if cmd == "prompt":
                            await self._emit(run, "operator", text=arg)
                            await self._note(run, "this session is past its limit: the prompt above goes to the "
                                                  "next session, with this session's handoff")
                        await self._ask_handoff(run, client, carry=arg if cmd == "prompt" else None)
                        continue
                    if run.rotate == "asked" and cmd in ("auto", "prompt"):
                        if cmd == "prompt":         # a word during the handoff: the next session's too
                            await self._emit(run, "operator", text=arg)
                            run.carry = ((run.carry + "\n") if run.carry else "") + arg
                        continue
                    if cmd == "auto":
                        if run.state != "idle" or not run.auto_gate:
                            continue          # the operator spoke or switched it off meanwhile
                        await self._emit(run, "operator", text=arg, auto=True)
                        await self._set(run, state="running", outcome=None)
                        await client.query(arg)
                    elif cmd == "auto_gate":
                        run.auto_gate = bool(arg)
                        await self._emit(run, "operator", text=f"(auto gate {'ON' if arg else 'OFF'})")
                        await asyncio.to_thread(self.store.run_update, run.id, auto_gate=run.auto_gate)
                        note = (AUTO_GATE_ON.format(run=run.id) if arg else AUTO_GATE_OFF)
                        if run.state in ("idle", "interrupted"):
                            if arg and run.finished_marker is None:
                                await self._set(run, state="running", outcome=None)
                                scope = "milestone" if run.sid == ALL_STAGES else f"stage {run.sid}"
                                await client.query(note + "\n" + AUTO_CONTINUE.format(scope=scope))
                        else:
                            await client.query("Operator: " + note)
                    elif cmd == "prompt":
                        await self._emit(run, "operator", text=arg)
                        await self._set(run, state="running", outcome=None)
                        await client.query(arg)
                    elif cmd == "interrupt":
                        if arg and not run.turn_open:       # nothing runs to cut: the word is a prompt
                            await run.commands.put(("prompt", arg))
                            continue
                        await self._emit(run, "operator", text="(interrupt)")
                        for a in run.approvals.values():
                            if a.answer is None and not a.future.done():
                                a.answer = "deny"
                                a.future.set_result((False, "interrupted by the operator"))
                        await client.interrupt()
                        if arg:
                            # "Interrupt and say": the prompt starts the next turn, so it waits for the cut
                            # turn's end (the reader sees it). Sent before that, the cut turn's end would
                            # be read as the new turn's and the run would show `interrupted` while it works.
                            end_by = time.monotonic() + INTERRUPT_SETTLE_S
                            while run.turn_open and not rd.done() and time.monotonic() < end_by:
                                await asyncio.sleep(0.02)
                            await run.commands.put(("prompt", arg))
                    elif cmd == "stop":
                        await self._emit(run, "operator", text="(stop)")
                        for a in run.approvals.values():
                            if a.answer is None and not a.future.done():
                                a.future.set_result((False, "run stopped"))
                        rd.cancel()
                        break
            if handed:
                run.rotation = "pending"            # the queue's flow waits for the next session's run
                await self._set(run, state="stopped", ended_at=datetime.now(timezone.utc),
                                outcome=f"{self._why_words(run)}: handing off")
                await self._record(run, "session-end", note=f"run {run.id} handed off: {self._why_words(run)}")
                recorded = True
                await self._hand_over(run)
            else:
                await self._set(run, state="stopped", ended_at=datetime.now(timezone.utc),
                                outcome=run.outcome or "stopped by the operator")
        except asyncio.CancelledError:
            await self._set(run, state="lost", ended_at=datetime.now(timezone.utc),
                            outcome=self._restart_outcome() if self.closing
                            else "the runner shut down during the run; resume it")
            raise
        except Exception as e:
            run.last_error = f"{type(e).__name__}: {e}"
            if self.closing:
                # The CLI died with the service (SIGTERM on stop): not the run's fault.
                log.warning("run %s ended by the service stop: %s", run.id, run.last_error)
                await self._set(run, state="lost", ended_at=datetime.now(timezone.utc),
                                outcome=self._restart_outcome())
                return
            log.exception("run %s failed", run.id)
            run.errors += 1
            cause, detail, code = explain_failure(e)
            await self._emit(run, "error", text=run.last_error)
            await self._failure(run, cause=cause, detail=detail, error=run.last_error, exit_code=code)
            await self._set(run, state="failed", ended_at=datetime.now(timezone.utc), outcome=f"{cause}: {detail}")
        finally:
            if not recorded:
                await self._record(run, "session-end", note=f"run {run.state}: {run.outcome or ''}"[:250])
            for q in list(run.subscribers):
                q.put_nowait(None)
            if self.on_end is not None:
                try:
                    self.on_end(run)
                except Exception:
                    log.exception("run %s: end hook failed", run.id)


_SIGNALS = {143: ("SIGTERM", "something outside the run stopped the claude CLI: a service stop or restart, "
                             "systemd, or a kill"),
            137: ("SIGKILL", "the claude CLI was killed hard: out of memory, a stop timeout, or kill -9"),
            130: ("SIGINT", "the claude CLI got an interrupt signal (Ctrl+C)"),
            129: ("SIGHUP", "the claude CLI's terminal or parent went away")}


def explain_failure(e: BaseException) -> tuple[str, str, Optional[int]]:
    """(cause, detail, exit code) for a failed run, in words for the page."""
    text = str(e)
    code = getattr(e, "exit_code", None)
    if code is None:
        m = re.search(r"exit code:?\s*(-?\d+)", text)
        code = int(m.group(1)) if m else None
    if code is not None and code in _SIGNALS:
        sig, why = _SIGNALS[code]
        return f"claude CLI ended by {sig} (exit {code})", why, code
    if code is not None and code < 0:
        return f"claude CLI ended by signal {-code}", "the process was killed by a signal", code
    if code is not None:
        return f"claude CLI exited with code {code}", "see the CLI's stderr below", code
    name = type(e).__name__
    if "CLINotFound" in name:
        return "claude CLI not found", text, None
    if "JSONDecode" in name:
        return "unreadable output from the claude CLI", text, None
    return f"runner error ({name})", text, None


def default_cli_path() -> Optional[str]:
    p = Path.home() / ".local" / "bin" / "claude"
    return str(p) if p.exists() else None


def limits_from_env() -> Limits:
    return Limits(
        max_turns=int(os.environ.get("RUNNER_MAX_TURNS", "300")),
        # RUNNER_MAX_BUDGET_USD is the older name, from when the figure ended a session.
        cost_warn_usd=float(os.environ.get("RUNNER_COST_WARN_USD") or os.environ.get("RUNNER_MAX_BUDGET_USD")
                            or "30"),
        max_wall_s=int(os.environ.get("RUNNER_MAX_WALL_S", str(4 * 3600))),
        session_max_s=int(os.environ.get("RUNNER_SESSION_MAX_S", str(2 * 3600))),
        session_wait_s=int(os.environ.get("RUNNER_SESSION_WAIT_S", str(90 * 60))),
        heartbeat_s=int(os.environ.get("RUNNER_HEARTBEAT_S", str(4 * 60))),
        max_sessions=int(os.environ.get("RUNNER_MAX_SESSIONS", "8")),
        stage_test_min=int(os.environ.get("RUNNER_STAGE_TEST_MIN", "25")),
        milestone_test_min=int(os.environ.get("RUNNER_MILESTONE_TEST_MIN", "80")),
        measure_lock=os.environ.get("RUNNER_MEASURE_LOCK", ""),
    )

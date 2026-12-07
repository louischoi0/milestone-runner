"""The handoff at the session limit (docs/session-handoff.md): a session
older than Limits.session_max_s is handed off to a new one, no command is
cut for it, and the queue's flow goes on with the next run.

The Claude Code session is a scripted stand-in for ClaudeSDKClient; the
executor, its message handling and the queue's flow are the real ones."""

import asyncio
import time
from pathlib import Path

import claude_agent_sdk as sdk
import pytest

from runner import executor as ex_mod
from runner.executor import ALL_STAGES, Executor, Limits, build_prompt, limits_from_env, span_words
from runner.scheduler import QueueLoop


class NullStore:
    def __getattr__(self, name):
        return lambda *a, **k: 1


def result(reason=None, text="", turns=3, error=False, cost=0.5):
    return sdk.ResultMessage(subtype="error_during_execution" if reason else "success", duration_ms=1,
                             duration_api_ms=1, is_error=error, num_turns=turns, session_id="s", total_cost_usd=cost,
                             result=text, terminal_reason=reason)


def say(text):
    return sdk.AssistantMessage(content=[sdk.TextBlock(text=text)], model="m")


def tool(tid, command):
    return sdk.AssistantMessage(content=[sdk.ToolUseBlock(id=tid, name="Bash", input={"command": command})],
                                model="m")


def done(tid):
    return sdk.UserMessage(content=[sdk.ToolResultBlock(tool_use_id=tid, content="ok")])


class Steered(Exception):
    """The runner's notice reached the session between two tool calls."""


LONG = ("HANDOFF: milestone ZZ, stage ZZ-S1 landed at abc1234 on wf-zz; nothing is uncommitted; the close "
        "measurement is not run yet; no decision was adopted under auto gate; nothing blocks the work; the next "
        "steps are ZZ-S2 and then the close, in the order's order.")


class Session:
    """One scripted session. `work(s)` plays the first turn with s.tool(),
    s.think() and s.out.put(); the runner's notice is seen where the CLI
    delivers a prompt: after the tool call in flight. `handoff_turn(s)`
    plays what the session does then."""

    made: list = []
    work = None
    handoff = LONG
    closing_line = True
    resumed_handoff = "RESUMED HANDOFF: rebuilt by reading."

    def __init__(self, options=None):
        self.options = options
        self.out: asyncio.Queue = asyncio.Queue()
        self.queries: list[tuple[float, str]] = []
        self.interrupts: list[float] = []
        self.turn = None
        self.steer = None
        self.handed_at = None
        self.closed = False
        self.t0 = time.monotonic()
        Session.made.append(self)

    def at(self) -> float:
        return time.monotonic() - self.t0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        self.closed = True
        if self.turn and not self.turn.done():
            self.turn.cancel()

    def _seen(self) -> bool:
        return self.steer is not None and self.handed_at is None

    async def tool(self, tid, command, secs=0.0):
        await self.out.put(tool(tid, command))
        await asyncio.sleep(secs)
        await self.out.put(done(tid))
        if self._seen():
            raise Steered()

    async def think(self, secs):
        t = time.monotonic()
        while time.monotonic() - t < secs:
            if self._seen():
                raise Steered()
            await asyncio.sleep(0.01)

    async def handoff_turn(self):
        text = type(self).handoff
        if text:
            await self.out.put(say(text + ("\nHANDOFF COMPLETE" if type(self).closing_line else "")))
        await self.out.put(result(text=text or ""))

    async def _turn(self, body):
        await self.out.put(sdk.SystemMessage(subtype="init", data={"session_id": f"sess-{id(self) % 9973}",
                                                                   "model": "m"}))
        try:
            await body(self)
        except Steered:
            self.handed_at = self.at()
            await type(self).handoff_turn(self)
            return
        if self._seen():                    # the turn ended as the notice was sent: it starts the next turn
            self.handed_at = self.at()
            self.turn = asyncio.create_task(self._turn(type(self).handoff_turn))

    async def query(self, text):
        self.queries.append((self.at(), text))
        if self.options is not None and getattr(self.options, "resume", None):
            return                                  # the resumed old session: receive_response answers
        if "NOTICE from the milestone runner" in text:
            self.steer = text
            if self.turn is None or self.turn.done():
                self.handed_at = self.at()
                self.turn = asyncio.create_task(self._turn(type(self).handoff_turn))
        elif len(self.queries) == 1:
            self.turn = asyncio.create_task(self._turn(type(self).work))
        else:
            self.turn = asyncio.create_task(self._turn(Session._answer))

    async def _answer(self):
        await self.out.put(say("continuing"))
        await self.out.put(result())

    async def interrupt(self):
        self.interrupts.append(self.at())
        if self.turn and not self.turn.done():
            self.turn.cancel()
        await self.out.put(result(reason="aborted_tools"))

    async def receive_messages(self):
        while True:
            yield await self.out.get()

    async def receive_response(self):               # the resumed old session writes the handoff
        yield say(type(self).resumed_handoff)
        yield result(text=type(self).resumed_handoff)


HANDOFF_TURN = Session.handoff_turn


def background(*tasks):
    return sdk.SystemMessage(subtype="background_tasks_changed", data={
        "tasks": [{"task_id": f"b{i}", "task_type": "local_bash", "description": d} for i, d in enumerate(tasks)]})


@pytest.fixture
def world(monkeypatch, tmp_path):
    Session.made = []
    Session.handoff, Session.closing_line = LONG, True
    Session.handoff_turn = HANDOFF_TURN
    monkeypatch.setattr(sdk, "ClaudeSDKClient", lambda options=None: Session(options))
    monkeypatch.setattr(ex_mod, "HANDOFF_SETTLE_S", 0.3)
    monkeypatch.setattr(ex_mod, "HANDOFF_TURN_MIN_S", 0.0)

    def make(**limits):
        lim = Limits(**{"max_turns": 50, "cost_warn_usd": 5.0, "max_wall_s": 600, "session_max_s": 0,
                        "session_wait_s": 5, **limits})
        ex = Executor(NullStore(), tmp_path, lim)
        ex.prepare_worktree = lambda mid: (f"wf-{mid.lower()}", tmp_path)
        return ex
    return make


async def start(ex, auto_gate=True, note=""):
    return await ex.start(mkey="ZZ", mid="ZZ", sid=ALL_STAGES, order_path="o.md", note=note, auto_gate=auto_gate)


async def until(cond, timeout=6.0):
    t = time.monotonic()
    while not cond():
        if time.monotonic() - t > timeout:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


async def end(ex):
    for r in ex.active_runs():
        await ex.stop(r)
    await until(lambda: not ex.active_runs())


def notes(run):
    return [e["data"]["message"] for e in run.events if e["kind"] == "system" and e.get("subtype") == "handoff"]


def test_a_test_in_flight_at_the_limit_is_not_cut_and_the_session_is_handed_off(world):
    async def work(s):
        await s.think(0.1)
        await s.tool("t1", "scripts/test.sh", 0.9)      # goes in before the limit, ends well after it
        await s.tool("t2", "git commit -m next", 0.1)   # the next step: never started
        await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0.4)
        handed = []
        ex.on_handoff = lambda a, b: handed.append((a.id, b.id))
        run = await start(ex, note="keep the WAL small")
        await until(lambda: handed)             # the hook is the last step of the handoff
        old, new = Session.made[0], Session.made[1]
        assert old.interrupts == []                                     # nothing was cut
        asked_at, ask = old.queries[1]
        assert 0.35 <= asked_at < 0.9 and "NOTICE from the milestone runner" in ask     # told at the limit
        assert "these are running now: scripts/test.sh" in ask and "background command included" in ask
        assert old.handed_at >= 0.95                                    # ... and it reached the session after the test
        assert not any(e["kind"] == "tool" and e["id"] == "t2" for e in run.events)
        assert old.closed and run.state == "stopped" and run.rotation == "started"
        assert f"handed off to run {run.successor}" in run.outcome
        succ = ex.runs[run.successor]
        await until(lambda: new.queries)
        assert succ.handoff_from == run.id and succ.generation == 1 and succ.state == "running"
        first = new.queries[0][1]
        assert first.startswith("Run workflow mode on milestone ZZ") and "Operator note: keep the WAL small" in first
        assert f"<handoff>\n{LONG}\n</handoff>" in first and "HANDOFF COMPLETE" not in first
        assert handed == [(run.id, succ.id)]
        assert "Running now, and not cut: scripts/test.sh" in notes(run)[0]
        await end(ex)
    asyncio.run(go())


def test_with_nothing_in_flight_the_handoff_is_asked_for_at_the_limit(world):
    async def work(s):
        await s.tool("t1", "ls")
        await s.think(30)                                       # the model is thinking
    Session.work = work

    async def go():
        ex = world(session_max_s=0.3)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        old = Session.made[0]
        assert old.interrupts == [] and 0.25 <= old.queries[1][0] < 0.8 and old.handed_at < 0.9
        await end(ex)
    asyncio.run(go())


def test_a_session_waiting_for_its_background_measurement_is_not_closed_before_it_ends(world):
    async def work(s):
        await s.tool("t1", "bash measure.sh (background)")
        await s.out.put(background("measure.sh"))
        await s.think(30)

    async def handoff_turn(s):
        await s.out.put(say("HANDOFF WAITING: measure.sh"))     # ends the turn to wait: not the handoff
        await s.out.put(result())
        await asyncio.sleep(0.9)                                # well past the settle pause
        s.measured_at = s.at()
        await s.out.put(background())                           # it ended: the CLI wakes the session
        await s.out.put(sdk.SystemMessage(subtype="init", data={"session_id": "sess", "model": "m"}))
        await s.out.put(say("measure.sh ended; tps 4821 is recorded in the results file.\n\n" + LONG
                            + "\nHANDOFF COMPLETE"))
        await s.out.put(result())
    Session.work, Session.handoff_turn = work, handoff_turn

    async def go():
        ex = world(session_max_s=0.2)
        run = await start(ex)
        await until(lambda: Session.made)
        old = Session.made[0]
        await until(lambda: len(old.queries) == 2)
        assert "these are running now: measure.sh" in old.queries[1][1]
        await asyncio.sleep(0.7)
        assert not old.closed and run.rotate == "asked" and run.successor is None      # still waiting
        await until(lambda: run.successor is not None)
        assert old.interrupts == [] and old.closed
        await until(lambda: len(Session.made) > 1 and Session.made[1].queries)
        first = Session.made[1].queries[0][1]
        assert "tps 4821 is recorded" in first and LONG in first and "HANDOFF WAITING" not in first
        await end(ex)
    asyncio.run(go())


def test_what_never_ends_is_cut_after_the_wait_and_the_handoff_is_taken_by_resume(world):
    async def work(s):
        await s.out.put(tool("t1", "ninja -C build"))
        await asyncio.sleep(30)                                 # hangs
    Session.work = work

    async def go():
        ex = world(session_max_s=0.2, session_wait_s=0.5)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        old = Session.made[0]
        assert len(old.interrupts) == 1 and old.interrupts[0] >= 0.65
        assert any("still running, and cut now: ninja -C build" in n for n in notes(run))
        await until(lambda: len(Session.made) == 3 and Session.made[2].queries)
        asked = Session.made[1]                 # the old session, resumed to write the handoff, read only
        assert asked.options.resume == run.session_id
        assert "reached the runner's time limit per session" in asked.queries[0][1]
        assert "Do not change any file" in asked.queries[0][1]
        assert "<handoff>\nRESUMED HANDOFF: rebuilt by reading.\n</handoff>" in Session.made[2].queries[0][1]
        assert ex.runs[run.successor].handoff_session == run.session_id
        await end(ex)
    asyncio.run(go())


def test_a_handoff_without_its_closing_line_is_taken_and_no_text_is_not(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        Session.closing_line = False
        ex = world(session_max_s=0.2)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        await until(lambda: len(Session.made) > 1 and Session.made[1].queries)     # the next session exists by then
        assert f"<handoff>\n{LONG}\n</handoff>" in Session.made[1].queries[0][1]      # after the settle pause
        await end(ex)

        Session.made, Session.handoff = [], "ok."               # no handoff at all
        ex = world(session_max_s=0.2)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        assert any("wrote no handoff" in n for n in notes(run))
        await until(lambda: len(Session.made) == 3 and Session.made[2].queries)
        assert "RESUMED HANDOFF" in Session.made[2].queries[0][1]
        await end(ex)
    asyncio.run(go())


def test_a_session_between_turns_is_handed_off_when_its_next_turn_would_start(world):
    async def work(s):
        await s.out.put(say("Which of the two options, operator?"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0.2)
        run = await start(ex, auto_gate=False)
        await asyncio.sleep(0.8)                # past the limit, waiting for the operator: left alone
        assert run.state == "idle" and run.rotate == "due" and not Session.made[0].interrupts
        assert len(Session.made) == 1 and len(Session.made[0].queries) == 1
        await ex.send(run, "Take option B.")
        await until(lambda: run.successor is not None)
        old = Session.made[0]
        assert not old.interrupts and "NOTICE from the milestone runner" in old.queries[1][1]
        assert all("Take option B." not in q for _, q in old.queries)       # it went to the next session
        await until(lambda: len(Session.made) > 1 and Session.made[1].queries)
        first = Session.made[1].queries[0][1]
        assert "not yet acted on: Take option B." in first and "<handoff>" in first
        await end(ex)
    asyncio.run(go())


def test_under_auto_gate_a_turn_that_ends_past_the_limit_is_not_continued_in_the_old_session(world):
    async def work(s):
        await asyncio.sleep(0.5)                # past the limit; the notice is on its way
        await s.out.put(say("The suite is green. Shall I go on?"))
        await s.out.put(result())               # the turn ends without having seen it
    Session.work = work

    async def go():
        ex = world(session_max_s=0.3)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        old = Session.made[0]
        assert len(old.queries) == 2 and "NOTICE from the milestone runner" in old.queries[1][1]
        assert old.interrupts == [] and run.auto_continues == 0
        await until(lambda: len(Session.made) > 1 and Session.made[1].queries)
        assert f"<handoff>\n{LONG}\n</handoff>" in Session.made[1].queries[0][1]      # not "Shall I go on?"
        await end(ex)
    asyncio.run(go())


def test_finished_work_is_not_handed_off(world):
    async def work(s):
        await s.out.put(say("MILESTONE ZZ closed"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0.2)
        run = await start(ex)
        await asyncio.sleep(0.7)
        assert run.finished_marker == "closed" and run.rotate is None and run.successor is None
        assert len(Session.made) == 1 and len(Session.made[0].queries) == 1
        await end(ex)
        assert run.outcome == "finished: closed"
    asyncio.run(go())


def test_the_handoffs_text_is_not_read_as_the_works_markers(world):
    async def work(s):
        await s.think(30)
    Session.work = work
    Session.handoff = "Where it stands: MILESTONE ZZ closed is NOT reached; STAGE ZZ-S1 landed. " + LONG

    async def go():
        ex = world(session_max_s=0.2)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        assert run.finished_marker is None and ex.runs[run.successor].finished_marker is None
        await end(ex)
    asyncio.run(go())


def test_the_last_session_in_a_row_is_not_handed_off(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0.2, max_sessions=2)
        run = await start(ex)
        await until(lambda: run.successor is not None)
        succ = ex.runs[run.successor]
        await asyncio.sleep(0.8)
        assert succ.rotate == "off" and succ.successor is None and succ.state == "running"
        assert any("session 2 of at most 2" in n for n in notes(succ))
        await end(ex)
    asyncio.run(go())


def test_the_limit_can_be_switched_off(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0)
        run = await start(ex)
        await asyncio.sleep(0.5)
        assert run.rotate is None and run.state == "running" and len(Session.made[0].queries) == 1
        await end(ex)
    asyncio.run(go())


class Backend:
    def __init__(self, item):
        self.item, self.updates, self.finished = item, [], []

    async def running_item(self):
        return self.item

    async def item_update(self, qid, **f):
        self.updates.append(f)
        self.item = {**self.item, **f}

    async def finish(self, qid, state, outcome, pause):
        self.finished.append((state, outcome, pause))
        self.item = None

    async def claim(self):
        return {}


def test_the_queues_item_goes_on_with_the_next_run(world):
    async def work(s):
        if len(Session.made) == 1:
            await s.think(30)
        await s.out.put(say("MILESTONE ZZ closed"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0.2)
        run = await start(ex)
        be = Backend({"id": 7, "mkey": "ZZ", "run_id": run.id})
        loop = QueueLoop(be, ex)
        await loop.tick()
        assert be.updates == [] and be.finished == []           # working
        await until(lambda: run.rotation == "pending" or run.successor is not None)
        await until(lambda: run.successor is not None)
        await loop.tick()
        assert be.updates[0]["run_id"] == run.successor and "handed off" in be.updates[0]["outcome"]
        succ = ex.runs[run.successor]
        await until(lambda: succ.finished_marker == "closed" and succ.state == "idle")
        await loop.tick()
        assert be.finished == [("done", f"run {succ.id}: closed", False)]
        await until(lambda: not ex.active_runs())
    asyncio.run(go())


def test_a_finished_session_is_closed_at_the_wall_clock_limit_not_interrupted(world):
    """A run resumed from the run page has no queue's flow to stop it at its end marker. GE's
    (run 1796219899182) stayed open after `closed` and was marked interrupted at the limit."""
    async def work(s):
        await s.out.put(say("MILESTONE ZZ closed"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(max_wall_s=0.4)
        run = await start(ex)
        await until(lambda: run.finished_marker == "closed" and run.state == "idle")
        await until(lambda: run.state == "stopped")
        s = Session.made[0]
        assert s.interrupts == [] and s.closed and not ex.active_runs()
        assert run.outcome == "finished: closed" and run.ended_at is not None
        assert [e["text"] for e in run.events if e["kind"] == "warning" and e.get("what") == "wall"]
        # Were a queue's item on it (its flow did not tick in time), the marker still decides.
        be = Backend({"id": 7, "mkey": "ZZ", "run_id": run.id})
        await QueueLoop(be, ex).tick()
        assert be.finished == [("done", f"run {run.id}: closed", False)]
    asyncio.run(go())


def test_work_not_finished_is_interrupted_at_the_wall_clock_limit_and_the_run_stays(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        ex = world(max_wall_s=0.3)
        run = await start(ex)
        await until(lambda: run.state == "interrupted")
        assert len(Session.made[0].interrupts) == 1 and run.finished_marker is None
        await asyncio.sleep(0.3)
        assert ex.active_runs() == [run] and not Session.made[0].closed
        await end(ex)
    asyncio.run(go())


def test_a_run_stopped_without_its_marker_still_stops_its_item(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        ex = world()
        run = await start(ex)
        await until(lambda: run.state == "running")
        await end(ex)
        be = Backend({"id": 7, "mkey": "ZZ", "run_id": run.id})
        await QueueLoop(be, ex).tick()
        assert be.finished[0][0] == "stopped" and "before its end marker" in be.finished[0][1]
        assert be.finished[0][2] is True
    asyncio.run(go())


def test_a_next_session_that_cannot_start_fails_the_item(world):
    async def work(s):
        await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0.2)
        run = await start(ex)
        real = ex.start

        async def broken(**kw):
            raise RuntimeError("git worktree add failed: disk full")
        ex.start = broken
        await until(lambda: run.state == "failed")
        assert run.rotation.startswith("failed: the next session could not start") and "disk full" in run.outcome
        be = Backend({"id": 7, "mkey": "ZZ", "run_id": run.id})
        await QueueLoop(be, ex).tick()
        assert be.finished[0][0] == "failed" and "disk full" in be.finished[0][1] and be.finished[0][2] is True
        ex.start = real
    asyncio.run(go())


def test_the_prompt_states_the_time_budget_for_tests(monkeypatch):
    p = build_prompt("ZZ", ALL_STAGES, "o.md", "/w", "wf-zz", "", limits=Limits())
    assert "25 minutes per stage and 80 minutes per milestone" in p and "operator's word of 2026-12-01" in p
    p = build_prompt("ZZ", "ZZ-S1", "o.md", "/w", "wf-zz", "", limits=Limits(stage_test_min=30, milestone_test_min=90))
    assert "30 minutes per stage and 90 minutes per milestone" in p
    assert "minutes per stage" not in build_prompt("ZZ", "ZZ-S1", "o.md", "/w", "wf-zz", "",
                                                   limits=Limits(stage_test_min=0))
    for k in ("RUNNER_SESSION_MAX_S", "RUNNER_SESSION_WAIT_S", "RUNNER_MAX_SESSIONS", "RUNNER_STAGE_TEST_MIN",
              "RUNNER_MILESTONE_TEST_MIN"):
        monkeypatch.delenv(k, raising=False)
    lim = limits_from_env()
    assert (lim.session_max_s, lim.session_wait_s, lim.max_sessions) == (7200, 5400, 8)
    assert (lim.stage_test_min, lim.milestone_test_min) == (25, 80)
    monkeypatch.setenv("RUNNER_SESSION_MAX_S", "3600")
    assert limits_from_env().session_max_s == 3600
    assert (span_words(7200), span_words(7500), span_words(90)) == ("2 h", "2 h 5 min", "2 min")
    assert ex_mod.HANDOFF_PROMPT.format(why=ex_mod.HANDOFF_WHY["requeue"]).startswith(
        "The operator has put this milestone back in the work queue. A new session")


def test_a_cost_past_the_figure_is_a_warning_and_the_session_goes_on(world):
    """Operator, 2026-12-02: the budget limit does not stop a run, it warns.
    The figure is not given to the CLI either, which would end the session at
    it and show the session what is left of it after every step."""
    costs = iter([4.0, 6.0, 7.0, 16.0])

    async def work(s):
        await s.out.put(say("stage one is built"))
        await s.out.put(result(cost=next(costs)))

    async def answer(s):
        cost = next(costs, None)
        if cost is None:
            await s.out.put(say("MILESTONE ZZ closed"))
            await s.out.put(result(cost=17.0))
        else:
            await s.out.put(say("continuing"))
            await s.out.put(result(cost=cost))
    Session.work = work

    async def go(monkey):
        monkey.setattr(Session, "_answer", answer)
        ex = world()                            # cost_warn_usd=5.0
        run = await start(ex)
        await until(lambda: run.finished_marker is not None and run.state == "idle")
        s = Session.made[0]
        assert s.options.max_budget_usd is None                         # the CLI holds no cost limit
        warned = [e for e in run.events if e["kind"] == "warning"]
        # $4: none. $6: past $5. $7: the same $5, not said twice. $16: past $15. $17: the same.
        assert [e["cost"] for e in warned] == [6.0, 16.0]
        assert "past $5 " in warned[0]["text"] and "past $15 " in warned[1]["text"]
        assert "not stopped" in warned[0]["text"]
        assert run.auto_continues == 4 and s.interrupts == []           # it went on, to its end marker
        assert not any("has cost $" in q or "USD budget" in q for _, q in s.queries)    # the session is not told
        assert run.outcome == "finished: closed" and run.cost == 17.0
        await end(ex)
    with pytest.MonkeyPatch.context() as monkey:
        asyncio.run(go(monkey))


def test_no_warning_when_the_figure_is_zero(world):
    async def work(s):
        await s.out.put(say("MILESTONE ZZ closed"))
        await s.out.put(result(cost=99.0))
    Session.work = work

    async def go():
        ex = world(cost_warn_usd=0)
        run = await start(ex)
        await until(lambda: run.finished_marker is not None and run.state == "idle")
        assert not [e for e in run.events if e["kind"] == "warning"]
        await end(ex)
    asyncio.run(go())


def test_the_older_name_of_the_cost_figure_is_still_read(monkeypatch):
    from runner.executor import limits_from_env
    monkeypatch.delenv("RUNNER_COST_WARN_USD", raising=False)
    monkeypatch.delenv("RUNNER_MAX_BUDGET_USD", raising=False)
    assert limits_from_env().cost_warn_usd == 30.0
    monkeypatch.setenv("RUNNER_MAX_BUDGET_USD", "45")
    assert limits_from_env().cost_warn_usd == 45.0
    monkeypatch.setenv("RUNNER_COST_WARN_USD", "60")
    assert limits_from_env().cost_warn_usd == 60.0


# -- one session per stage -------------------------------------------------------------------------

def test_a_landed_stage_is_handed_off_to_a_new_session_for_the_next_stage(world):
    async def work(s):
        if len(Session.made) == 1:
            await s.tool("t1", "scripts/test.sh", 0.05)
            await s.out.put(say("Stage log written.\nSTAGE ZZ-S1 landed"))
            await s.out.put(result())
        else:
            await s.out.put(say("STAGE ZZ-S2 started"))
            await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0, max_sessions=2)
        handed = []
        ex.on_handoff = lambda a, b: handed.append((a.id, b.id))
        run = await start(ex, auto_gate=False)
        await until(lambda: handed)
        old = Session.made[0]
        ask = old.queries[1][1]
        assert "stage ZZ-S1 has landed" in ask and "own session" in ask and "Do not begin it" in ask
        assert run.state == "stopped" and run.rotation == "started" and run.stage_done == "ZZ-S1"
        assert run.outcome == f"stage ZZ-S1 landed: handed off to run {run.successor}"
        succ = ex.runs[run.successor]
        assert succ.handoff_reason == "stage" and succ.generation == 0 and succ.sid == ALL_STAGES
        await until(lambda: len(Session.made) > 1 and Session.made[1].queries)
        first = Session.made[1].queries[0][1]
        assert "this session does one step" in first and f"<handoff>\n{LONG}\n</handoff>" in first
        await until(lambda: succ.state == "running" and succ.stage_done is None)
        await asyncio.sleep(0.3)
        assert succ.rotate is None                  # its stage has not landed: no handoff
        await end(ex)
    asyncio.run(go())


def test_under_auto_gate_the_landed_stage_is_handed_off_not_continued(world):
    async def work(s):
        await s.out.put(say("**STAGE ZZ-S3 landed**"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0)
        run = await start(ex, auto_gate=True)
        await until(lambda: run.successor is not None)
        old = Session.made[0]
        assert not any("Auto gate: the operator is not answering" in q for _, q in old.queries)
        assert run.auto_continues <= 1 and "has landed" in old.queries[1][1]
        await end(ex)
    asyncio.run(go())


def test_a_stage_marker_quoted_in_prose_or_the_close_is_not_a_stage_handoff(world):
    async def work(s):
        await s.out.put(say("Next I write `STAGE ZZ-S1 landed` once the suite is green."))
        await s.out.put(say("STAGE ZZ-S4 landed\nMILESTONE ZZ closed"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0)
        run = await start(ex, auto_gate=False)
        await asyncio.sleep(0.6)
        assert run.stage_done == "ZZ-S4" and run.finished_marker == "closed"
        assert run.rotate in (None, "off") and run.successor is None and len(Session.made) == 1
        await end(ex)
    asyncio.run(go())


def test_a_stage_landed_under_its_short_name_is_handed_off_and_not_continued_by_auto_gate(world):
    """Run 1796310939264: `STAGE S2 landed` was not read, auto gate continued the session 40 times, and it sat."""
    async def work(s):
        if len(Session.made) == 1:
            await s.out.put(say("S1 has landed, and S2 opens in the runner's next session.\n\nSTAGE S1 landed"))
            await s.out.put(result())
        else:
            await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0, max_sessions=2)
        handed = []
        ex.on_handoff = lambda a, b: handed.append((a.id, b.id))
        run = await start(ex, auto_gate=True)
        await until(lambda: handed)
        assert run.stage_done == "ZZ-S1" and run.auto_continues == 0
        assert run.outcome == f"stage ZZ-S1 landed: handed off to run {run.successor}"
        assert "stage ZZ-S1 has landed" in Session.made[0].queries[1][1]
        await end(ex)
    asyncio.run(go())


def test_a_single_stage_run_ends_at_its_stage_and_is_not_handed_off(world):
    async def work(s):
        await s.out.put(say("STAGE ZZ-S2 landed"))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0)
        run = await ex.start(mkey="ZZ", mid="ZZ", sid="ZZ-S2", order_path="o.md", note="", auto_gate=False)
        await asyncio.sleep(0.5)
        assert run.finished_marker == "landed" and run.stage_done is None and run.successor is None
        await end(ex)
    asyncio.run(go())


def test_the_time_limit_counts_per_stage_session(world):
    async def work(s):
        if len(Session.made) == 1:
            await s.think(0.25)
            await s.out.put(say("STAGE ZZ-S1 landed"))
            await s.out.put(result())
        else:
            await s.think(30)
    Session.work = work

    async def go():
        ex = world(session_max_s=0.6)
        run = await start(ex, auto_gate=False)
        await until(lambda: run.successor is not None)
        succ = ex.runs[run.successor]
        assert run.rotate_why == "stage"
        t0 = time.monotonic()
        await until(lambda: succ.successor is not None, timeout=4)
        assert time.monotonic() - t0 >= 0.4                     # the next stage's session has its own clock
        assert succ.rotate_why == "rotation" and ex.runs[succ.successor].generation == 1
        await end(ex)
    asyncio.run(go())


# -- heartbeat ---------------------------------------------------------------------------------------

def test_an_idle_session_gets_a_heartbeat_and_stays_idle(world):
    async def work(s):
        await s.out.put(say("Which of A or B? I wait for the operator."))
        await s.out.put(result())
    Session.work = work

    async def go():
        ex = world(session_max_s=0, heartbeat_s=0.3)
        run = await start(ex, auto_gate=False)
        await until(lambda: Session.made and sum(q.startswith("HEARTBEAT") for _, q in Session.made[0].queries) >= 2,
                    timeout=3)
        s = Session.made[0]
        beats = [q for _, q in s.queries if q.startswith("HEARTBEAT from the milestone runner")]
        assert len(beats) >= 2 and "no tool call" in beats[0]
        await until(lambda: not run.heartbeat_open)
        assert run.state == "idle" and run.outcome == "turn ended; waiting for the operator"
        assert run.auto_continues == 0
        await end(ex)
    asyncio.run(go())


def test_a_running_turn_gets_a_heartbeat_after_its_tool_call_and_goes_on(world):
    async def work(s):
        for i in range(40):
            await s.out.put(tool(f"t{i}", "make -j12"))
            await asyncio.sleep(0.05)
            await s.out.put(done(f"t{i}"))
        await s.think(30)
    Session.work = work

    async def held(self):                   # the CLI holds it behind the tool call: no answer yet
        await asyncio.sleep(30)

    async def go():
        ex = world(session_max_s=0, heartbeat_s=0.4)
        Session._answer = held
        try:
            run = await start(ex)
            await until(lambda: Session.made and any(q.startswith("HEARTBEAT") for _, q in Session.made[0].queries),
                        timeout=3)
            q = [q for _, q in Session.made[0].queries if q.startswith("HEARTBEAT")]
            assert q and "continue exactly where you were" in q[0] and "PROGRESS [<tag>]" in q[0]
            assert run.beat_pending and not run.heartbeat_open and run.state == "running"
            await asyncio.sleep(0.9)
            assert run.heartbeats == 1                  # unanswered: no second one piles up
        finally:
            Session._answer = ORIG_ANSWER
        await end(ex)
    asyncio.run(go())


def test_the_heartbeat_can_be_switched_off(world):
    Session.work = staticmethod(lambda s: _wait_line(s))

    async def go():
        ex = world(session_max_s=0, heartbeat_s=0)
        run = await start(ex, auto_gate=False)
        await asyncio.sleep(0.6)
        assert run.heartbeats == 0
        await end(ex)
    asyncio.run(go())


def test_progress_lines_become_milestone_notes_once_and_no_change_is_hidden(world):
    Session.work = staticmethod(lambda s: _wait_line(s))
    answers = iter(["PROGRESS [measured] WAL bytes per commit 412 -> 236 (-43%) at 64 clients",
                    "**PROGRESS [measured] WAL bytes per commit 412 -> 236 (-43%) at 64 clients**",
                    "NO CHANGE", "PROGRESS [opened] not a work tag", "PROGRESS [refuted] the page-split hypothesis"])

    async def answer(self):
        await self.out.put(say(next(answers, "NO CHANGE")))
        await self.out.put(result())

    async def go():
        ex = world(session_max_s=0, heartbeat_s=0.15)
        recorded = []

        async def rec(run, kind, **kw):
            recorded.append((kind, kw.get("note")))
        ex._record = rec
        Session._answer = answer
        try:
            run = await start(ex, auto_gate=False)
            await until(lambda: run.heartbeats >= 6, timeout=4)
        finally:
            Session._answer = ORIG_ANSWER
        notes_ = [n for k, n in recorded if k == "note"]
        assert notes_ == ["[measured] WAL bytes per commit 412 -> 236 (-43%) at 64 clients",
                          "[refuted] the page-split hypothesis"]
        texts = [e for e in run.events if e["kind"] == "text"]
        assert all(e.get("heartbeat") for e in texts[1:])          # heartbeat answers are marked
        assert all(e.get("heartbeat") for e in run.events if e["kind"] == "operator" and not e.get("first"))
        await end(ex)
    asyncio.run(go())


async def _wait_line(s):
    await s.out.put(say("waiting"))
    await s.out.put(result())


def test_an_operator_prompt_during_a_heartbeat_waits_for_its_answer(world):
    async def work(s):
        await s.out.put(say("waiting"))
        await s.out.put(result())
    Session.work = work

    async def slow_answer(self):
        await asyncio.sleep(0.3)
        await self.out.put(say("STAGE ZZ-S1 landed is where it stands"))
        await self.out.put(result())

    async def go():
        ex = world(session_max_s=0, heartbeat_s=0.2)
        Session._answer = slow_answer
        try:
            run = await start(ex, auto_gate=False)
            await until(lambda: run.heartbeat_open)
            await run.commands.put(("prompt", "take B"))
            await until(lambda: any(q == "take B" for _, q in Session.made[0].queries), timeout=3)
            qs = [q for _, q in Session.made[0].queries]
            assert qs.index("take B") > min(i for i, q in enumerate(qs) if q.startswith("HEARTBEAT"))
            assert run.stage_done is None            # the heartbeat's text is not read as the work's markers
        finally:
            Session._answer = ORIG_ANSWER
        await end(ex)
    asyncio.run(go())


ORIG_ANSWER = Session._answer


# -- out of API credit: main key -> fallback key -> subscription ---------------------------------------

class Keys:
    """Stands in for billing.ApiKey: slot 0 is the main key, slot 1 the fallback (absent unless given)."""

    def __init__(self, fallback=True):
        self.fallback = fallback

    def status(self):
        return {"available": True, "problem": None, "fallback": self.fallback}

    def has(self, slot):
        return slot == 0 or self.fallback

    def env(self, mode, slot=0):
        if mode != "api":
            return {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}
        assert self.has(slot)
        return {"ANTHROPIC_API_KEY": ("sk-ant-main" if slot == 0 else "sk-ant-fallback"), "ANTHROPIC_AUTH_TOKEN": ""}


def credit_out():
    return sdk.AssistantMessage(content=[sdk.TextBlock(text="Credit balance is too low")], model="m",
                                error="billing_error")


def key_of(session):
    return session.options.env["ANTHROPIC_API_KEY"]


async def out_of_credit(s):
    await s.tool("t1", "ls")
    await s.out.put(credit_out())
    await s.out.put(result(error=True))
    await s.think(30)


def test_out_of_credit_the_work_moves_from_the_main_key_to_the_fallback_then_to_the_subscription(world):
    Session.work = out_of_credit

    async def go():
        ex = world()
        ex.apikey = Keys(fallback=True)
        run = await ex.start(mkey="ZZ", mid="ZZ", sid=ALL_STAGES, order_path="o.md", auto_gate=True, billing="api")
        await until(lambda: run.successor is not None)
        assert run.state == "stopped" and "main API key's credit is used up" in run.outcome
        second = ex.runs[run.successor]
        assert (second.billing, second.key_slot, second.handoff_reason) == ("api", 1, "billing")
        assert second.generation == run.generation
        await until(lambda: second.successor is not None)
        third = ex.runs[second.successor]
        assert (third.billing, third.key_slot) == ("subscription", 0)
        await until(lambda: len(Session.made) >= 5 and Session.made[-1].queries)
        # each new session first resumes the old one, on its own credential, for the handoff
        assert [key_of(x) for x in Session.made] == ["sk-ant-main", "sk-ant-fallback", "sk-ant-fallback", "", ""]
        assert Session.made[1].options.resume and Session.made[3].options.resume
        assert "used up" in Session.made[1].queries[0][1]
        assert Session.resumed_handoff in Session.made[-1].queries[0][1]
        await asyncio.sleep(0.3)
        assert third.successor is None
        await end(ex)
    asyncio.run(go())


def test_out_of_credit_without_a_fallback_key_the_work_moves_to_the_subscription(world):
    Session.work = out_of_credit

    async def go():
        ex = world()
        ex.apikey = Keys(fallback=False)
        run = await ex.start(mkey="ZZ", mid="ZZ", sid=ALL_STAGES, order_path="o.md", auto_gate=True, billing="api")
        await until(lambda: run.successor is not None)
        succ = ex.runs[run.successor]
        assert (succ.billing, succ.key_slot) == ("subscription", 0)
        assert any("runs on the subscription" in n for n in notes(run))
        await end(ex)
    asyncio.run(go())


def test_a_billing_error_on_the_subscription_hands_nothing_off(world):
    Session.work = out_of_credit

    async def go():
        ex = world()
        ex.apikey = Keys()
        run = await start(ex, auto_gate=False)
        await until(lambda: run.errors >= 1)
        await asyncio.sleep(0.3)
        assert run.successor is None and not run.credit_out and run.billing == "subscription"
        await end(ex)
    asyncio.run(go())

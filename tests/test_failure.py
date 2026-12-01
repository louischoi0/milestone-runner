"""Why a run ended badly, in words for the run page."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from runner.executor import Executor, Limits, Run, explain_failure


class ExitError(Exception):
    def __init__(self, code):
        super().__init__(f"Command failed with exit code {code} (exit code: {code})")
        self.exit_code = code


def test_signals_are_named():
    cause, detail, code = explain_failure(ExitError(143))
    assert code == 143 and "SIGTERM" in cause and "restart" in detail
    assert "SIGKILL" in explain_failure(ExitError(137))[0]
    assert explain_failure(ExitError(2))[0] == "claude CLI exited with code 2"
    # an outcome string from an older run, with no exception object
    assert "SIGTERM" in explain_failure(RuntimeError("ProcessError: Command failed with exit code 143 (exit code: 143)"))[0]
    assert explain_failure(ValueError("boom"))[0] == "runner error (ValueError)"


class NullStore:
    def __getattr__(self, name):
        return lambda *a, **k: 1


def test_shutdown_marks_active_runs_lost_with_the_reason():
    ex = Executor(NullStore(), Path("/nonexistent"), Limits(max_turns=1, max_budget_usd=1.0, max_wall_s=10))
    run = Run(id=1, mkey="EK", mid="EK", sid="ALL", order_path="o.md", branch="wf-ek", worktree="/x", prompt="p",
              started_at=datetime.now(timezone.utc), state="running")
    run.stderr_tail.append("line one")
    ex.runs[1] = run

    async def go():
        async def body():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                run.state = "lost"
                raise
        run.task = asyncio.create_task(body())
        await asyncio.sleep(0)
        await ex.shutdown(wait_s=1)

    asyncio.run(go())
    assert ex.closing is not None and run.state == "lost"
    f = [e for e in run.events if e["kind"] == "failure"][-1]
    assert f["cause"] == "runner restart" and "resume" in f["detail"] and f["stderr"] == ["line one"]


def test_a_message_larger_than_the_sdk_default_is_read():
    """The CLI's answer to an Edit of a file over 1 MiB is one message over
    the SDK's default bound; the runner's sessions are opened with a larger
    one (run 1796145564166 failed on it)."""
    from claude_agent_sdk._internal.transport import subprocess_cli
    from runner.executor import CLI_MAX_BUFFER
    ex = Executor(NullStore(), Path("/nonexistent"), Limits(max_turns=1, max_budget_usd=1.0, max_wall_s=10))
    run = Run(id=1, mkey="ZZ", mid="ZZ", sid="ALL", order_path="o.md", branch="wf-zz", worktree="/x", prompt="p",
              started_at=datetime.now(timezone.utc))
    opts = ex._options(run)
    assert opts.max_buffer_size == CLI_MAX_BUFFER
    assert CLI_MAX_BUFFER >= 32 * subprocess_cli._DEFAULT_MAX_BUFFER_SIZE

"""Work status in the store: seeding, transitions, validation, dedup, the
API and msync's bypass. The store tests need RUNNER_TEST_STORE_PORT."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from runner.msstate import EventError, MsState
from runner.store import Store

PORT = os.environ.get("RUNNER_TEST_STORE_PORT")
needs_store = pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")
MSYNC = str(Path(__file__).resolve().parents[1] / "bin" / "msync")


@needs_store
def test_seed_once_then_events_own_the_state():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    ms = MsState(st)
    key = "QS"
    if st.ms_state(key) is None:
        assert ms.seed([{"key": key, "eff_status": "written"}],
                       {key: [{"sid": "QS-S0", "landed": True}, {"sid": "QS-S1", "landed": False}]}, "a" * 40) == 1
    assert ms.seed([{"key": key, "eff_status": "closed"}], {}, "b" * 40) == 0     # never re-seeded
    ms.apply(key, "status", source="operator", status="written", session="t")    # a rerun starts clean
    v = ms.apply(key, "stage-started", source="session", stage="QS-S1", session="s1")
    assert v["status"] == "open" and v["stage"] == "QS-S1"
    v = ms.apply(key, "stage-landed", source="session", stage="QS-S1", commit="abcdef1", session="s1")
    assert "QS-S1" in v["landed"] and v["stage"] is None
    v = ms.apply(key, "closed", source="session", status="closed-narrow", session="s1")
    assert v["status"] == "closed-narrow"
    assert [e["kind"] for e in v["history"]][:3] == ["closed", "stage-landed", "stage-started"]


@needs_store
def test_validation_and_dedup_against_the_runner():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    ms = MsState(st)
    for bad in [dict(kind="stage-landed"), dict(kind="stage-landed", stage="XX-S1"), dict(kind="bogus"),
                dict(kind="closed", status="open"), dict(kind="note", commit="zz")]:
        with pytest.raises(EventError):
            ms.apply("QD", source="session", **bad)
    ms.apply("QD", "stage-started", source="runner", stage="QD-S0", run_id=77)
    n = len(ms.view("QD")["history"])
    ms.apply("QD", "stage-started", source="session", stage="QD-S0", run_id=77)     # the same step, again
    assert len(ms.view("QD")["history"]) == n
    ms.apply("QD", "session-start", source="session", session="cli:x", branch="wf-qd")
    assert any(x["session"] == "cli:x" for x in ms.view("QD")["sessions"])
    ms.apply("QD", "session-end", source="session", session="cli:x")
    assert not any(x["session"] == "cli:x" for x in ms.view("QD")["sessions"])


def run_msync(*args, env_extra=None):
    env = {**os.environ, "RUNNER_URL": "http://127.0.0.1:9", "RUNNER_API_KEY": "x", **(env_extra or {})}
    env.pop("RUNNER_RUN_ID", None)
    return subprocess.run([sys.executable, "-I", MSYNC, *args], capture_output=True, text=True, env=env, timeout=30)


def test_msync_bypass_on_by_default_does_not_block_the_work():
    r = run_msync("DY", "stage-started", "--stage", "DY-S1")
    assert r.returncode == 0 and "not recorded (bypass on)" in r.stderr


def test_msync_bypass_off_makes_sync_required():
    r = run_msync("DY", "stage-started", "--stage", "DY-S1", "--bypass", "off")
    assert r.returncode == 3 and "sync is required" in r.stderr
    r = run_msync("DY", "stage-started", "--stage", "DY-S1", env_extra={"MSYNC_BYPASS": "off"})
    assert r.returncode == 3

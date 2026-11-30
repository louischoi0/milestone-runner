"""Store tests against a live kdbs server. They create tables with a
random prefix-free schema in a throwaway server, so they are skipped unless
RUNNER_TEST_STORE_PORT names one (never the runner's own store)."""

import os

import pytest

from runner.parser import Gap, Milestone, Problem, Snapshot, Stage
from runner.store import Store, chunks, escape, fit, mask_secrets, unescape

PORT = os.environ.get("RUNNER_TEST_STORE_PORT")


def test_escape_roundtrip():
    for s in ["", "it's", "100%", "%27 literal", "'%'%%27", "한글 ü"]:
        assert unescape(escape(s)) == s
        assert "'" not in escape(s)


def test_chunks_and_fit_bound_bytes():
    text = "'" * 5000 + "가" * 3000
    parts = chunks(text, 4000)
    assert "".join(parts) == text
    assert all(len(escape(p).encode()) <= 4000 for p in parts)
    assert len(escape(fit(text, 8000)).encode()) <= 8000


def test_mask_secrets():
    assert "ghp_" in mask_secrets("token ghp_" + "a" * 36)
    assert "a" * 36 not in mask_secrets("token ghp_" + "a" * 36)


@pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")
def test_snapshot_roundtrip_and_prune():
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    m = Milestone(key="ZZ", mid="ZZ", ordinal=1, line=3, status="written", last="2026-11-29",
                  written="2026-11-29", opened="-", closed="-", landed="n/a", tag="-",
                  title="it's a 100% title", order="v3.2.0/workorder-zz.md")
    m.stages = [Stage("ZZ-S0", "the proof", 10, landed=True, landed_commit="7a4b1a50a")]
    m.problems = [Problem("items", "raw kept", "x.md", 4, raw="'" * 9000, key="ZZ")]
    snap = Snapshot("f" * 40, [m], [Gap("a gap", "WAL", 5, "ZZ")], [])
    ids = [st.write_snapshot(snap) for _ in range(3)]
    assert ids == sorted(ids) and len(set(ids)) == 3
    latest = st.latest()
    assert latest["id"] == ids[-1]
    row = st.milestone(ids[-1], "ZZ")
    assert row["title"] == "it's a 100% title" and row["stages_landed"] == 1
    assert st.stages(ids[-1], "ZZ")[0]["landed_commit"] == "7a4b1a50a"
    parse = st.issues(ids[-1], "parse")[0]
    assert st.text(ids[-1], f"issue:{parse['id']}") == "'" * 9000
    st.prune(keep=1)
    assert st.milestones(ids[0]) == []
    assert len(st.milestones(ids[-1])) == 1


@pytest.mark.skipif(not PORT, reason="set RUNNER_TEST_STORE_PORT to a throwaway kdbs server")
def test_run_log_roundtrip():
    from datetime import datetime, timezone
    st = Store("127.0.0.1", int(PORT))
    st.ensure_schema()
    now = datetime.now(timezone.utc)
    rid = int(now.timestamp() * 1000)
    st.run_insert({"id": rid, "mkey": "ZZ", "sid": "ZZ-S0", "branch": "wf-zz", "worktree": "/w",
                   "prompt": "it's a prompt", "started_at": now, "state": "starting"})
    st.run_update(rid, state="idle", cost=0.123456, turns=3, session_id="abc", outcome="it's done")
    r = st.run(rid)
    assert (r["state"], r["turns"], r["session_id"], r["outcome"]) == ("idle", 3, "abc", "it's done")
    assert r["cost"] == "0.123456"
    base = st.max_id("event") + 1
    used = st.event_insert(base, rid, 0, '{"text": "' + "'" * 6000 + '"}')
    assert used >= 2
    assert st.events(rid) == ['{"text": "' + "'" * 6000 + '"}']
    aid = st.max_id("approval") + 1
    st.approval_insert({"id": aid, "run": rid, "tool": "Bash", "ask": "git push origin dev", "reason": "r",
                        "asked_at": now})
    st.approval_answer(aid, "allow", "ok", now)
    assert st.approvals(rid)[0]["answer"] == "allow"

"""Milestone ids of the form <CATEGORY>-<LL>-<NNN> (ckdbs docs/rules/rule-document-ids.md, from 2026-12-03),
read beside the two-letter ids every earlier order keeps."""
from datetime import datetime, timezone

import pytest

from runner.parser import parse_known_gaps, parse_register, parse_status
from runner.store import mkey_id, ms_session_id

REGISTER = """| id | status | last | written | opened | closed | landed | tag | title | order |
|---|---|---|---|---|---|---|---|---|---|
| WAL-AB-002 | written | 2026-12-03 | 2026-12-03 | - | - | n/a | - | the pool read | v3.6.0/workorder-wal-ab-002-pool.md |
| WAL-AB-001 | open | 2026-12-03 | 2026-12-03 | 2026-12-03 | - | - | - | the body | v3.6.0/workorder-wal-ab-001-body.md |
| IO-AA-001 | written | 2026-12-03 | 2026-12-03 | - | - | n/a | - | the queue | v3.6.0/workorder-io-aa-001-cq.md |
| GD | closed | 2026-12-03 | 2026-12-01 | 2026-12-01 | 2026-12-03 | abc1234 | - | frames | v3.6.0/workorder-gd-frames.md |
| WAL-AB-002 | written | 2026-12-03 | 2026-12-03 | - | - | n/a | - | a second row | v3.6.0/workorder-wal-ab-002-pool.md |
"""


def test_register_reads_both_id_forms():
    ms, problems = parse_register(REGISTER)
    assert not problems
    assert [m.key for m in ms] == ["WAL-AB-002", "WAL-AB-001", "IO-AA-001", "GD", "WAL-AB-002.2"]
    assert ms[0].order_path == "instructions/v3.6.0/workorder-wal-ab-002-pool.md"


@pytest.mark.parametrize("row", ["| WALX-AB-002 | x |", "| WAL-A-002 | x |", "| WAL-AB-02 | x |", "| G | x |",
                                 "| WALLLL-AB-001 | x |", "| wal-ab-001 | x |"])
def test_register_ignores_what_is_neither_form(row):
    ms, _ = parse_register(REGISTER + row + "\n")
    assert len(ms) == 5


def test_status_lead_and_gap_owner_take_the_new_form():
    st, _, _ = parse_status(["# WAL-AB-002", "", "**WAL-AB-002 written 2026-12-03, not opened**"])
    assert st == "written"
    text = "# Known Gaps\n\n## The pool (WAL-AB-001)\n\n- **A cold body.** x\n\n- **Seen at WAL-AB-001-S5.** y\n"
    gaps, _ = parse_known_gaps(text, {"WAL-AB-001"})
    assert [g.owner for g in gaps] == ["WAL-AB-001", "WAL-AB-001"]


def test_a_new_form_order_writes_its_items_by_suffix():
    from runner.parser import Milestone, parse_workorder
    order = """# Work order WAL-AB-002 - test

**WRITTEN 2026-12-03, not opened**

## 5. Items for the operator (WAL-AB-002-Q), CLA's proposals

| item | question | proposal | other | mark |
|---|---|---|---|---|
| Q0 | Opened? | S0 | (b) | |
| Q3 `[quiet-wrong]` | Proof? | the mark | - | **(a)** |
| WAL-AB-002-Q4 | Root? | a script | (b) | |

## 6. Stages

| stage | what | ends in |
|---|---|---|
| **S0** | census | review |
"""
    m = Milestone(key="WAL-AB-002", mid="WAL-AB-002", ordinal=1, line=1, status="written", last="", written="",
                  opened="", closed="", landed="", tag="", title="t", order="x.md")
    parse_workorder(m, order)
    assert [(i.iid, i.state) for i in m.items] == [("WAL-AB-002-Q0", "open"), ("WAL-AB-002-Q3", "marked"),
                                                  ("WAL-AB-002-Q4", "open")]
    assert [s.sid for s in m.stages] == ["WAL-AB-002-S0"]
    assert not m.problems


def test_a_two_letter_order_still_needs_whole_item_ids():
    from runner.parser import Milestone, parse_workorder
    order = "# Work order ZZ\n\n## 4. Items for the operator (ZZ-Q)\n\n| item | q |\n|---|---|\n| Q0 | x |\n| ZZ-Q1 | y |\n"
    m = Milestone(key="ZZ", mid="ZZ", ordinal=1, line=1, status="written", last="", written="", opened="",
                  closed="", landed="", tag="", title="t", order="x.md")
    parse_workorder(m, order)
    assert [i.iid for i in m.items] == ["ZZ-Q1"]


def test_key_ids_are_distinct_and_keep_the_two_letter_values():
    assert mkey_id("DY") == 13301 and mkey_id("AM.2") == 4002
    keys = ["WAL-AB-002", "WAL-AB-001", "WAL-AB-002.2", "IO-AA-001", "IO-AB-001", "WAL-BA-001", "AB-WA-001",
            "WALLL-ZZ-999.9", "IO-AA-002", "GD", "ZZ.99"]
    ids = [mkey_id(k) for k in keys]
    assert len(set(ids)) == len(ids)
    new = [i for k, i in zip(keys, ids) if "-" in k]
    assert min(new) > mkey_id("ZZ.99") and max(new) < 2 ** 48
    for bad in ("WAL-AB-002.10", "WAL-AB-002.0", "WAL-ab-002", "WALLLL-AB-001", "G", "DY.100"):
        with pytest.raises(ValueError):
            mkey_id(bad)


def test_session_ids_keep_their_old_form_and_new_ones_stay_apart():
    import hashlib
    d = int.from_bytes(hashlib.sha256(b"msync:s1").digest()[:4], "big")
    assert ms_session_id("DY", "msync", "s1") == 13301 * 10 ** 9 + d % 10 ** 9
    old_max = (mkey_id("ZZ.99") + 1) * 10 ** 9
    a, b = ms_session_id("WAL-AB-002", "msync", "s1"), ms_session_id("WAL-AB-001", "msync", "s1")
    assert a != b and a == ms_session_id("WAL-AB-002", "msync", "s1")
    assert old_max <= min(a, b) and max(a, b) < 2 ** 48


def test_end_markers_of_a_new_form_milestone():
    from runner.executor import ALL_STAGES, Executor, Run
    e = Executor.__new__(Executor)
    r = Run(id=1, mkey="WAL-AB-002", mid="WAL-AB-002", sid=ALL_STAGES, order_path="x", branch="wf-wal-ab-002",
            worktree="/w", prompt="", started_at=datetime.now(timezone.utc))
    assert e._markers(r, "STAGE WAL-AB-002-S0 landed") == [("stage-landed", {"stage": "WAL-AB-002-S0", "note": None})]
    e._markers(r, "MILESTONE WAL-AB-002 closed")
    assert r.finished_marker == "closed"


def test_publish_reads_the_milestone_of_a_work_branch():
    from runner.web.publish import _WF_BRANCH
    assert _WF_BRANCH.match("wf-wal-ab-002").group(1) == "wal-ab-002"
    assert _WF_BRANCH.match("wf-io-aa-001-s2").group(1) == "io-aa-001"
    assert _WF_BRANCH.match("wf-gd").group(1) == "gd"
    assert _WF_BRANCH.match("wf-gd-s4").group(1) == "gd"
    assert _WF_BRANCH.match("wf-") is None


def test_a_stage_named_by_its_own_part_alone_is_this_milestones_stage():
    """Run 1796310939264 (2026-12-04) ended its stage with `STAGE S2 landed`: unread, so no session followed."""
    from runner.executor import ALL_STAGES, Executor, Run, build_prompt

    def run(sid=ALL_STAGES, mid="WAL-AB-002"):
        return Run(id=1, mkey=mid, mid=mid, sid=sid, order_path="x", branch="b", worktree="/w", prompt="",
                   started_at=datetime.now(timezone.utc))
    e = Executor.__new__(Executor)
    r = run()
    said = "No change. S2 has landed (`7c5b194c4`), and S3 opens in the runner's next session.\n\nSTAGE S2 landed"
    assert e._markers(r, said) == [("stage-landed", {"stage": "WAL-AB-002-S2", "note": None})]
    assert r.stage_done == "WAL-AB-002-S2" and r.finished_marker is None
    r = run()
    assert e._markers(r, "**STAGE S3 started**") == [("stage-started", {"stage": "WAL-AB-002-S3", "note": None})]
    assert e._markers(r, "STAGE S3 stopped: suite red") == [("stage-stopped", {"stage": "WAL-AB-002-S3",
                                                                               "note": "suite red"})]
    assert r.stage_done is None
    # in prose it is not the marker, and a milestone is never named that way
    assert e._markers(r, "These messages keep coming back after `STAGE S0 landed`.") == []
    assert e._markers(r, "Next I write STAGE S3 landed once the suite is green.") == []
    assert e._markers(r, "MILESTONE S3 closed") == [] and r.stage_done is None and r.finished_marker is None
    # a run of one stage ends by it; another stage's line does not end it
    one = run("WAL-AB-002-S3")
    e._markers(one, "STAGE S2 landed")
    assert one.finished_marker is None
    e._markers(one, "STAGE S3 landed")
    assert one.finished_marker == "landed"
    two = run("ZZ-S1", mid="ZZ")
    e._markers(two, "STAGE S1 stopped: no rig")
    assert two.finished_marker == "stopped: no rig"
    # the whole id reads as before
    r = run()
    assert e._markers(r, "STAGE WAL-AB-002-S2 landed") == [("stage-landed", {"stage": "WAL-AB-002-S2", "note": None})]
    assert r.stage_done == "WAL-AB-002-S2"
    assert "`<id>` is the stage's whole id, `WAL-AB-002-S<n>`" in build_prompt(
        "WAL-AB-002", ALL_STAGES, "x.md", "/w", "wf-wal-ab-002", "")

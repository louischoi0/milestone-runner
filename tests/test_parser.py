from runner.parser import (Milestone, parse_known_gaps, parse_register, parse_status,
                           parse_workorder)

REGISTER = """# Milestone register

| id | status | last | written | opened | closed | landed | tag | title | order |
|---|---|---|---|---|---|---|---|---|---|
| ZZ | written | 2026-11-29 | 2026-11-29 | - | - | n/a | - | a title with it's quote | v3.2.0/workorder-zz.md |
| AM | closed | 2026-10-01 | 2026-09-01 | 2026-09-02 | 2026-10-01 | abc1234 | v3.4.1 | first AM | v3.0.0/workorder-am.md |
| AM | closed | 2026-10-02 | 2026-09-01 | 2026-09-02 | 2026-10-02 | abc1235 | v3.4.1 | second AM | v3.0.0/workorder-am-s2.md |
| CM | branch-only | 2026-11-02 | 2026-11-02 | 2026-11-02 | - | - | - | a branch | - |
"""

ORDER = """# Work order ZZ - test

Status: **OPENED 2026-11-28 and closed on the work branch, every stage landed**

**Written 2026-11-27** on a worktree.

## 4. Items for the operator (ZZ-Q)

| item | question | proposal |
|---|---|---|
| ZZ-Q0 | Open it? | (a) |
| ZZ-Q1 | The bar | (a) |

### Marks

| | mark | whose |
|---|---|---|
| ZZ-Q0 | **(a)** | the operator's own mark |
| ZZ-Q1 | **unmarked.** | - |

## 5. Rules

| rule | text |
|---|---|
| ZZ-R1 | a rule |

## 6. Stages

| stage | what | ends in |
|---|---|---|
| **ZZ-S0 - census** | read | review |
| ZZ-S1 | **The build** | suite |

- **ZZ-S2 the close**: measured.

## 8. Stage log (CLA)

### ZZ-S0 - the census (2026-11-28, at `7a4b1a50a`)

text

### ZZ-S1 - the build

On the branch at `a351dfa2c`.
- **ZZ-S2 is not a landing**: a bullet that mentions a stage.
"""


def test_register_rows_keys_and_quotes():
    ms, problems = parse_register(REGISTER)
    assert not problems
    assert [m.key for m in ms] == ["ZZ", "AM", "AM.2", "CM"]
    assert ms[0].title == "a title with it's quote"
    assert ms[0].order_path == "instructions/v3.2.0/workorder-zz.md"
    assert ms[3].order_path is None


def test_register_bad_row_is_reported():
    ms, problems = parse_register(REGISTER + "| QQ | open | x |\n")
    assert len(ms) == 4
    assert problems and problems[0].kind == "register"


def test_workorder_stages_log_items():
    m = Milestone(key="ZZ", mid="ZZ", ordinal=1, line=5, status="closed", last="", written="",
                  opened="", closed="", landed="", tag="", title="", order="v3.2.0/workorder-zz.md")
    parse_workorder(m, ORDER)
    assert m.header_status == "closed"
    assert [(s.sid, s.title) for s in m.stages] == [
        ("ZZ-S0", "census"), ("ZZ-S1", "The build"), ("ZZ-S2", "the close")]
    assert [(s.sid, s.landed, s.landed_commit) for s in m.stages] == [
        ("ZZ-S0", True, "7a4b1a50a"), ("ZZ-S1", True, "a351dfa2c"), ("ZZ-S2", False, None)]
    states = {i.iid: i.state for i in m.items}
    assert states == {"ZZ-Q0": "marked", "ZZ-Q1": "open", "ZZ-R1": "n/a"}
    assert m.open_items == 1
    assert not m.problems


def test_workorder_without_stages_is_a_problem_not_dropped():
    m = Milestone(key="ZZ", mid="ZZ", ordinal=1, line=5, status="written", last="", written="",
                  opened="", closed="", landed="", tag="", title="", order="x.md")
    parse_workorder(m, "# ZZ\n\nStatus: **WRITTEN 2026-11-29, not opened**\n\n## 1. What\n")
    assert m.header_status == "written"
    assert [p.kind for p in m.problems] == ["stages"]


def test_status_latest_dated_statement_wins():
    lines = ["# X", "", "Status: **OPENED 2026-11-20 on the go-ahead**", "",
             "**Closed 2026-11-21 and landed on `main`**", "", "## 1."]
    assert parse_status(lines)[0] == "closed"
    assert parse_status(["# X", "Status: **WRITTEN 2026-11-29, not opened**", "## 1."])[0] == "written"
    assert parse_status(["# X", "**CLOSED NARROW 2026-11-19 on worktree**", "## 1."])[0] == "closed-narrow"
    assert parse_status(["# X", "Status: **CLOSED 2026-11-21, abandoned, with nothing built**"])[0] == "abandoned"
    assert parse_status(["# X", "nothing here", "## 1."])[0] is None


def test_effective_status_rules():
    m = Milestone(key="A", mid="A", ordinal=1, line=1, status="closed", last="", written="",
                  opened="", closed="", landed="", tag="", title="", order="x")
    m.header_status = "open"            # header silent about the close
    assert m.effective_status == "closed" and m.status_conflict
    m.status, m.header_status = "written", "closed"   # header ahead of the register
    assert m.effective_status == "closed" and m.status_conflict
    m.status, m.header_status = "closed-narrow", "closed"
    assert m.effective_status == "closed-narrow" and not m.status_conflict


def test_known_gaps_entries_and_owner():
    text = """# Known Gaps

## The native fold (EH)

- **A resident scan is slower.** Measured.

- **The cold scan
  protects only a hot set (BE-Q7).** body

```
- **not an entry**
```
"""
    gaps, problems = parse_known_gaps(text, {"EH", "BE"})
    assert not problems
    assert [(g.title, g.owner, g.line) for g in gaps] == [
        ("A resident scan is slower.", "EH", 5),
        ("The cold scan protects only a hot set (BE-Q7).", "BE", 7)]

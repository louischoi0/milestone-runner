"""② Parser: the register, every work order it points to, and the known gaps.

Nothing here invents a planning format. The patterns follow what the ckdbs
files contain, and whatever does not match is reported as a `Problem`
(shown on the board with a "parse" badge), never dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional

REGISTER_PATH = "instructions/milestones.md"
GAPS_PATH = "docs/inflight/known-gaps.md"
ORDER_ROOT = "instructions/"

STATUSES = ("open", "paused", "written", "branch-only", "closed", "closed-narrow",
            "closed-paper", "abandoned")
NOT_CLOSED = ("open", "paused", "written", "branch-only")

Reader = Callable[[str], Optional[str]]


@dataclass
class Stage:
    sid: str            # e.g. "ET-S0"
    title: str
    line: int           # 1-based line in the order
    planned: bool = True
    landed: bool = False
    landed_commit: Optional[str] = None
    log_line: Optional[int] = None


@dataclass
class Item:
    iid: str            # e.g. "ET-Q0", "ET-R1"
    kind: str           # "Q" or "R"
    text: str
    line: int
    state: str = "unknown"   # open / marked / unknown
    mark: str = ""


@dataclass
class Problem:
    kind: str           # register / status / stages / stage-log / items / order-missing / gaps
    message: str
    path: str
    line: int = 0
    raw: str = ""
    key: Optional[str] = None   # milestone key, when it belongs to one


@dataclass
class Milestone:
    key: str            # register id, or id.N for the Nth row of a repeated id (AM, AT)
    mid: str
    ordinal: int        # position in the register, 1-based
    line: int           # line in milestones.md
    status: str         # register's status column
    last: str
    written: str
    opened: str
    closed: str
    landed: str
    tag: str
    title: str
    order: str          # order path as written in the register ("-" for none)
    header_status: Optional[str] = None
    header_text: str = ""
    header_line: int = 0
    stages: list[Stage] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)

    @property
    def order_path(self) -> Optional[str]:
        return None if self.order in ("-", "", "n/a") else ORDER_ROOT + self.order

    @property
    def effective_status(self) -> str:
        """The order's own Status header is the authority (milestones.md:4-6)
        where it reads a later step than the register. Where it reads an
        earlier one, the header is taken as silent about the step the
        register records (older orders state their close in prose), and the
        register stands; `status_conflict` shows the difference either way."""
        if self.header_status is None:
            return self.status
        h, r = FAMILY.get(self.header_status), FAMILY.get(self.status)
        if h == r:
            return self.status          # same family: the register is the finer word
        if RANK.get(h, -1) > RANK.get(r, -1):
            return self.header_status
        return self.status

    @property
    def status_conflict(self) -> bool:
        return (self.header_status is not None
                and FAMILY.get(self.header_status) != FAMILY.get(self.status))

    @property
    def stages_planned(self) -> int:
        return sum(1 for s in self.stages if s.planned)

    @property
    def stages_landed(self) -> int:
        return sum(1 for s in self.stages if s.landed)

    @property
    def open_items(self) -> int:
        return sum(1 for i in self.items if i.kind == "Q" and i.state == "open")


@dataclass
class Gap:
    title: str
    section: str
    line: int
    owner: Optional[str] = None     # milestone id named by the entry or its section


@dataclass
class Snapshot:
    commit: str
    milestones: list[Milestone]
    gaps: list[Gap]
    problems: list[Problem]         # problems not owned by one milestone

    def all_problems(self) -> list[Problem]:
        out = list(self.problems)
        for m in self.milestones:
            out.extend(m.problems)
        return out


# ---------------------------------------------------------------- utilities

# A milestone id: two capital letters (AL .. GF, every order written before 2026-12-03), or
# <CATEGORY>-<LL>-<NNN> (WAL-AB-002; ckdbs docs/rules/rule-document-ids.md). A regex fragment, no group.
MID = r"(?:[A-Z]{2,5}-[A-Z]{2}-\d{3}|[A-Z]{2})"
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_HEX = re.compile(r"`([0-9a-f]{7,40})`")


def split_row(line: str) -> list[str]:
    """Cells of a markdown table row, outer pipes removed."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip() for c in _CELL_SPLIT.split(s)]


def strip_md(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", text)
    text = re.sub(r"</?(ul|li|ol|p)>", " ", text)
    text = text.replace("**", "")
    return re.sub(r"\s+", " ", text).strip()


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


@dataclass
class Section:
    level: int
    title: str
    start: int   # index of the heading line
    end: int     # exclusive index of the section's last line


def sections(lines: list[str]) -> list[Section]:
    heads: list[tuple[int, int, str]] = []
    fenced = False
    for i, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = _HEADING.match(line)
        if m:
            heads.append((i, len(m.group(1)), m.group(2)))
    out = []
    for n, (i, level, title) in enumerate(heads):
        end = len(lines)
        for j, lv, _ in heads[n + 1:]:
            if lv <= level:
                end = j
                break
        out.append(Section(level, title, i, end))
    return out


def find_section(secs: list[Section], pattern: str, exclude: Optional[str] = None) -> Optional[Section]:
    rx = re.compile(pattern)
    ex = re.compile(exclude) if exclude else None
    for level in (2, 3, 1):
        for s in secs:
            if s.level == level and rx.search(s.title) and not (ex and ex.search(s.title)):
                return s
    return None


# ---------------------------------------------------------------- register

def parse_register(text: str) -> tuple[list[Milestone], list[Problem]]:
    milestones: list[Milestone] = []
    problems: list[Problem] = []
    seen: dict[str, int] = {}
    row = re.compile(rf"^\|\s*({MID})\s*\|")
    for n, line in enumerate(text.splitlines(), start=1):
        if not row.match(line):
            continue
        cells = split_row(line)
        if len(cells) != 10:
            problems.append(Problem("register", f"row has {len(cells)} cells, 10 expected",
                                    REGISTER_PATH, n, line))
            if len(cells) < 10:
                continue
            cells = cells[:8] + [" | ".join(cells[8:-1]), cells[-1]]
        mid, status, last, written, opened, closed, landed, tag, title, order = cells
        if status not in STATUSES:
            problems.append(Problem("register", f"status '{status}' is not in the vocabulary",
                                    REGISTER_PATH, n, line, key=mid))
        seen[mid] = seen.get(mid, 0) + 1
        key = mid if seen[mid] == 1 else f"{mid}.{seen[mid]}"
        milestones.append(Milestone(
            key=key, mid=mid, ordinal=len(milestones) + 1, line=n, status=status,
            last=last, written=written, opened=opened, closed=closed, landed=landed,
            tag=tag, title=title, order=order.strip("`")))
    if not milestones:
        problems.append(Problem("register", "no register rows found", REGISTER_PATH))
    return milestones, problems


# ---------------------------------------------------------------- work orders

_STATUS_WORD = re.compile(r"\b(written|opened|open|paused|resumed|reopened|closed|abandoned)\b", re.IGNORECASE)
_STATUS_LEAD = re.compile(rf"^\s*(?:status\s*:\s*)?(?:{MID}\s+)?(written|opened|open|paused|resumed|reopened|closed|abandoned)\b",
                          re.IGNORECASE)
FAMILY = {"written": "written", "open": "open", "paused": "paused", "branch-only": "branch-only",
          "closed": "closed", "closed-narrow": "closed", "closed-paper": "closed", "abandoned": "closed"}
RANK = {"written": 0, "open": 1, "paused": 2, "branch-only": 1, "closed": 3}


def parse_status(lines: list[str]) -> tuple[Optional[str], str, int]:
    """(status, the statements it was read from, the 1-based line of the
    first) from the order's preamble - the text above its first `##`.

    A status statement is a bold run that starts with a status word
    (`**WRITTEN 2026-11-29, not opened**`, `Status: **CLOSED ...**`,
    `**BC closed 2026-10-07**`). The last status word of the last such run
    wins, so "OPENED ... and closed on the work branch" reads closed.
    (None, "", 0) when the preamble has none."""
    end = len(lines)
    for i, line in enumerate(lines[1:], start=1):
        if line.startswith("## "):
            end = i
            break
    pre = "\n".join(lines[:end])
    found: list[tuple[int, str]] = []
    for m in re.finditer(r"(Status\s*:\s*)?\*\*(.+?)\*\*", pre, re.DOTALL):
        seg = (m.group(1) or "") + m.group(2)
        seg = re.sub(r"^\s*Status\s*:?\s*", "", seg, flags=re.I)
        if not _STATUS_LEAD.match(seg):
            continue
        found.append((pre.count("\n", 0, m.start()) + 1, " ".join(seg.split())))
    if not found:
        return None, "", 0
    rank = {"written": 0, "open": 1, "opened": 1, "resumed": 2, "reopened": 2, "paused": 2,
            "closed": 3, "abandoned": 3}

    def classify(text: str) -> tuple[tuple[str, int], str]:
        cleaned = re.sub(r"\bnot\s+(yet\s+)?\w+", "", text, flags=re.I)
        words = [w.lower() for w in _STATUS_WORD.findall(cleaned)]
        if not words:
            return ("", -1), ""
        word = max(words, key=lambda w: rank[w])
        low = cleaned.lower()
        if word == "written":
            st = "written"
        elif word in ("open", "opened", "resumed", "reopened"):
            st = "open"
        elif word == "paused":
            st = "paused"
        elif word == "abandoned" or "abandoned" in low:
            st = "abandoned"
        elif "narrow" in low:
            st = "closed-narrow"
        elif "on paper" in low:
            st = "closed-paper"
        else:
            st = "closed"
        dates = re.findall(r"\b20\d\d-\d\d-\d\d\b", text)
        return (max(dates) if dates else "", rank[word]), st

    # The latest statement by its date wins; on the same date the later
    # step of the lifecycle (written < open < paused < closed) wins.
    best = max(found, key=lambda f: classify(f[1])[0])
    status = classify(best[1])[1] or None
    return status, " / ".join(t for _, t in found), found[0][0]


def _sid_rx(mid: str) -> str:
    return rf"{mid}-S\d+[a-z0-9]*(?:-[a-z0-9]+)?"


_LOCAL_SID = r"S\d+[a-z0-9]*(?:-[a-z0-9]+)?"


def _stage_from_line(line: str, mid: str) -> Optional[tuple[str, str]]:
    """(stage id, title) when the line opens a stage entry of a Stages
    section: a table row whose first cell is the id (`| ET-S0 |`,
    `| **DP-S0 - census** |`, `| **S0** |`), a bold lead (`- **ET-S0 the
    proof**`, `**CH-S0 - the concept check.**`) or a heading."""
    sid = rf"(?:{mid}-)?({_LOCAL_SID})"
    m = re.match(r"^\s*\|", line)
    if m:
        cells = split_row(line)
        if not cells:
            return None
        first = strip_md(cells[0])
        fm = re.match(rf"^{sid}\b(.*)$", first)
        if not fm:
            return None
        title = fm.group(2).strip(" -–—:.,")
        if not title:
            rest = [c for c in cells[1:] if c]
            title = strip_md(rest[0]) if rest else ""
        return f"{mid}-{fm.group(1)}", title
    m = re.match(rf"^\s*(?:[-*+]|\d+\.)?\s*\*\*{sid}\b(.*?)(\*\*|$)(.*)$", line)
    if m:
        title = m.group(2).strip(" -–—:.,")
        if not title:
            title = re.split(r"(?<=[.;])\s", m.group(4).strip(), maxsplit=1)[0]
        return f"{mid}-{m.group(1)}", strip_md(title).strip(" -–—:.,")
    m = re.match(rf"^#{{3,6}}\s+{sid}\b(.*)$", line)
    if m:
        return f"{mid}-{m.group(1)}", strip_md(m.group(2)).strip(" -–—:.,")
    return None


def parse_stages(lines: list[str], sec: Section, mid: str) -> list[Stage]:
    stages: dict[str, Stage] = {}
    for i in range(sec.start + 1, sec.end):
        hit = _stage_from_line(lines[i], mid)
        if hit and hit[0] not in stages:
            stages[hit[0]] = Stage(hit[0], clip(hit[1], 300), i + 1)
    return list(stages.values())


def parse_stage_log(lines: list[str], sec: Section, mid: str) -> dict[str, tuple[int, Optional[str]]]:
    """Stage id -> (1-based line, landed commit or None) for every stage the
    log records. The log is appended as stages land, so an entry is a landing."""
    out: dict[str, tuple[int, Optional[str]]] = {}
    sid = rf"(?:{mid}-)?({_LOCAL_SID})"
    for i in range(sec.start + 1, sec.end):
        line = lines[i]
        m = (re.match(rf"^#{{3,6}}\s+(?:\*\*)?{sid}\b", line)
             or re.match(rf"^\s*\|\s*(?:\*\*)?{sid}\b", line))
        if not m:
            continue
        key = f"{mid}-{m.group(1)}"
        if key in out:
            continue
        commit = None
        h = _HEX.search(line)
        if h:
            commit = h.group(1)
        else:
            for nxt in lines[i + 1:min(i + 6, sec.end)]:
                h = re.search(r"\bat `([0-9a-f]{7,40})`", nxt)
                if h:
                    commit = h.group(1)
                    break
        out[key] = (i + 1, commit)
    return out


def _mark_state(mark: str) -> str:
    plain = strip_md(mark).strip().lower()
    if plain in ("", "-", "—", "–", "n/a") or plain.startswith("unmarked") or plain.startswith("open"):
        return "open"
    return "marked"


def parse_items(lines: list[str], secs: list[Section], items_sec: Optional[Section], mid: str) -> list[Item]:
    # A <CATEGORY>-<LL>-<NNN> order may write its own items by the suffix alone (`Q1`, `R2`; ckdbs
    # docs/rules/rule-document-ids.md §2.6), and may follow the id with a backticked tag (`Q3 `[quiet-wrong]``).
    # Every item is kept under its whole id. A two-letter order is read as before: whole ids only.
    new_form = "-" in mid
    pre = rf"(?:{re.escape(mid)}-)?" if new_form else rf"{re.escape(mid)}-"
    tail = r"(?:\s+`[^`]*`)*" if new_form else ""
    iid_rx = re.compile(rf"^(?:\*\*)?{pre}(([QR])\d+[a-z]?)(?:\*\*)?{tail}$")
    whole = lambda local: f"{mid}-{local}"
    items: dict[str, Item] = {}
    marks: dict[str, str] = {}
    have_marks = False

    marks_secs = [x for x in secs if re.search(r"(?i)\bmarks\b", x.title)]

    def in_marks_section(i: int) -> bool:
        return any(x.start < i < x.end for x in marks_secs)

    def scan_table_rows(start: int, end: int, in_items: bool):
        nonlocal have_marks
        header: list[str] = []
        marks_table = False
        i = start
        while i < end:
            line = lines[i]
            if not line.lstrip().startswith("|"):
                header = []
                i += 1
                continue
            cells = split_row(line)
            if i + 1 < end and _TABLE_SEP.match(lines[i + 1]):
                header = [strip_md(c).lower() for c in cells]
                nonempty = [h for h in header if h]
                marks_table = (len(nonempty) >= 2 and nonempty[1] == "mark") or (
                    bool(nonempty) and nonempty[0] == "mark") or in_marks_section(i)
                i += 2
                continue
            nonempty = [(k, c) for k, c in enumerate(cells) if c]
            if nonempty:
                k0, c0 = nonempty[0]
                m = iid_rx.match(c0.strip())
                if m:
                    iid, kind = whole(m.group(1)), m.group(2)
                    rest = [c for _, c in nonempty[1:]]
                    if marks_table and in_items:
                        have_marks = True
                        marks[iid] = rest[0] if rest else ""
                    elif iid not in items:
                        mark = None
                        if in_items and "mark" in header:
                            col = header.index("mark")
                            mark = cells[col] if col < len(cells) else ""
                        items[iid] = Item(iid, kind, clip(strip_md(rest[0]) if rest else "", 600), i + 1)
                        if mark is not None:
                            have_marks = True
                            marks.setdefault(iid, mark)
            i += 1

    if items_sec is not None:
        scan_table_rows(items_sec.start + 1, items_sec.end, True)
        bullet = re.compile(rf"^\s*(?:[-*+]|\d+\.)\s+\*\*{pre}(([QR])\d+[a-z]?)\b\**\s*(.*)$")
        for i in range(items_sec.start + 1, items_sec.end):
            m = bullet.match(lines[i])
            if m and whole(m.group(1)) not in items:
                items[whole(m.group(1))] = Item(whole(m.group(1)), m.group(2), clip(strip_md(m.group(3)), 600), i + 1)
    # R items (the order's rules) are usually written in a Rules section.
    rules = find_section(secs, r"\bRules\b")
    if rules is not None:
        scan_table_rows(rules.start + 1, rules.end, False)

    for it in items.values():
        if it.iid in marks:
            it.mark = clip(strip_md(marks[it.iid]), 300)
            it.state = _mark_state(marks[it.iid])
        elif it.kind == "Q" and have_marks:
            it.state = "open"
        elif it.kind == "R":
            it.state = "n/a"
    return sorted(items.values(), key=lambda x: x.line)


def parse_workorder(m: Milestone, text: str) -> None:
    """Fills `m` from its order's text. Problems go to `m.problems`."""
    lines = text.splitlines()
    path = m.order_path or ""
    m.header_status, m.header_text, hline = parse_status(lines)
    m.header_line = hline
    if hline and m.header_status is None:
        m.problems.append(Problem("status", "Status header has no status word", path, hline,
                                  m.header_text, key=m.key))
    secs = sections(lines)

    st = find_section(secs, r"\bStages\b", exclude=r"(?i)stage log")
    if st is None:
        m.problems.append(Problem("stages", "no Stages section", path, 0, key=m.key))
    else:
        m.stages = parse_stages(lines, st, m.mid)
        if not m.stages:
            m.problems.append(Problem("stages", f"Stages section has no {m.mid}-S<n> entry",
                                      path, st.start + 1, "\n".join(lines[st.start:st.end])[:20000], key=m.key))

    log = find_section(secs, r"(?i)\bstage log\b")
    if log is not None:
        landed = parse_stage_log(lines, log, m.mid)
        by_id = {s.sid: s for s in m.stages}
        for sid, (line, commit) in landed.items():
            s = by_id.get(sid)
            if s is None:
                s = Stage(sid, "(in the stage log only)", line, planned=False)
                m.stages.append(s)
                by_id[sid] = s
            s.landed, s.landed_commit, s.log_line = True, commit, line

    items_sec = find_section(secs, r"\bItems\b")
    m.items = parse_items(lines, secs, items_sec, m.mid)
    if items_sec is not None and not any(i.kind == "Q" for i in m.items):
        m.problems.append(Problem("items", f"Items section has no {m.mid}-Q<n> row",
                                  path, items_sec.start + 1,
                                  "\n".join(lines[items_sec.start:items_sec.end])[:20000], key=m.key))


# ---------------------------------------------------------------- known gaps

def parse_known_gaps(text: str, ids: set[str]) -> tuple[list[Gap], list[Problem]]:
    gaps: list[Gap] = []
    lines = text.splitlines()
    section = ""
    sub = ""
    fenced = False
    i = 0
    owner_rx = re.compile(rf"\b({MID})-[SQR]\d")
    head_owner_rx = re.compile(rf"\(({MID})\)")
    while i < len(lines):
        line = lines[i]
        if _FENCE.match(line):
            fenced = not fenced
        if fenced:
            i += 1
            continue
        h = _HEADING.match(line)
        if h:
            if len(h.group(1)) == 2:
                section, sub = h.group(2), ""
            elif len(h.group(1)) >= 3:
                sub = h.group(2)
            i += 1
            continue
        if line.startswith("- **"):
            start = i
            buf = line[4:]
            while "**" not in buf and i + 1 < len(lines) and lines[i + 1].strip():
                i += 1
                buf += " " + lines[i].strip()
            title = strip_md(buf.split("**", 1)[0])
            owner = None
            for c in owner_rx.findall(title):
                if c in ids:
                    owner = c
                    break
            if owner is None:
                for c in head_owner_rx.findall(sub + " " + section):
                    if c in ids:
                        owner = c
                        break
            sect = section + (f" / {sub}" if sub else "")
            gaps.append(Gap(clip(title, 600), strip_md(sect), start + 1, owner))
        i += 1
    problems = []
    if not gaps:
        problems.append(Problem("gaps", "no top-level '- **…**' entry found", GAPS_PATH))
    return gaps, problems


# ---------------------------------------------------------------- all

def parse_all(commit: str, read: Reader) -> Snapshot:
    problems: list[Problem] = []
    reg = read(REGISTER_PATH)
    if reg is None:
        return Snapshot(commit, [], [], [Problem("register", "file missing", REGISTER_PATH)])
    milestones, reg_problems = parse_register(reg)
    problems.extend(p for p in reg_problems if p.key is None)
    by_mid = {}
    for m in milestones:
        by_mid.setdefault(m.mid, m)
    for p in reg_problems:
        if p.key is not None and p.key in by_mid:
            by_mid[p.key].problems.append(p)
    for m in milestones:
        if m.order_path is None:
            continue
        text = read(m.order_path)
        if text is None:
            m.problems.append(Problem("order-missing", "the order the register names is not in the tree",
                                      m.order_path, key=m.key))
            continue
        parse_workorder(m, text)
    gaps_text = read(GAPS_PATH)
    gaps: list[Gap] = []
    if gaps_text is None:
        problems.append(Problem("gaps", "file missing", GAPS_PATH))
    else:
        gaps, gp = parse_known_gaps(gaps_text, {m.mid for m in milestones})
        problems.extend(gp)
    return Snapshot(commit, milestones, gaps, problems)

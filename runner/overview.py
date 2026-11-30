"""A milestone's overview for its page: what the work order says the
milestone is, read from the order itself (the md is the source of content).

Most orders open with `## 0. What <ID> is`; others with a Background, Goal
or Direction section. Failing those, the first section after the preamble
stands in. The text is shown as written, in a small, escaped subset of
markdown: paragraphs, bullet lists, **bold**, *emphasis*, `code`, links.
"""

from __future__ import annotations

import html
import re
from typing import Optional

_H1 = re.compile(r"^#\s+(.*)")
_H2 = re.compile(r"^##\s+(.*)")
_LEAD = re.compile(r"(?i)^(?:\d+[a-z]?\.\s*)?(?:what\s+\S+\s+is\b|goal|purpose|summary|overview|background|"
                   r"why\b|the direction|scope|motivation)")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)")
_TAG = re.compile(r"^`?\[(operator|source-read|measured|design|assumed|quiet-wrong)\]`?\s*")
MAX_BLOCKS = 40


def _inline(text: str) -> str:
    """Escapes, then renders code, bold, emphasis and links. Code spans are
    set aside first, so bold may wrap them."""
    codes: list[str] = []

    def keep(m):
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"

    s = re.sub(r"`([^`]+)`", keep, text)
    s = html.escape(s, quote=True)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2" rel="noopener">\1</a>', s)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], s)


def _blocks(lines: list[str]) -> list[dict]:
    """Paragraphs and lists; a source tag at the head of a paragraph is kept
    apart so the page can show it as a chip."""
    blocks: list[dict] = []
    para: list[str] = []
    items: list[str] = []

    def flush_para():
        if para:
            text = " ".join(x.strip() for x in para)
            tag = None
            m = _TAG.match(text)
            if m:
                tag, text = m.group(1), text[m.end():]
            blocks.append({"kind": "p", "tag": tag, "html": _inline(text)})
            para.clear()

    def flush_list():
        if items:
            blocks.append({"kind": "ul", "items": [_inline(i) for i in items]})
            items.clear()

    for ln in lines:
        if not ln.strip():
            flush_para()
            flush_list()
            continue
        if ln.lstrip().startswith(("```", "|", "<!--")):
            flush_para()
            flush_list()
            continue
        b = _BULLET.match(ln)
        if b:
            flush_para()
            items.append(b.group(1).strip())
        elif items and ln.startswith((" ", "\t")):
            items[-1] += " " + ln.strip()           # a wrapped bullet
        else:
            flush_list()
            if ln.startswith("###"):
                flush_para()
                blocks.append({"kind": "h", "html": _inline(ln.lstrip("#").strip())})
            else:
                para.append(ln)
    flush_para()
    flush_list()
    return blocks[:MAX_BLOCKS]


def overview(md: Optional[str]) -> Optional[dict]:
    if not md:
        return None
    lines = md.splitlines()
    sections: list[tuple[str, int]] = []           # (heading, line index)
    for n, ln in enumerate(lines):
        m = _H2.match(ln)
        if m:
            sections.append((m.group(1).strip(), n))
    pick = next((s for s in sections if _LEAD.match(s[0])), None)
    if pick is None and sections:
        pick = next((s for s in sections if not s[0].lower().startswith("status")), sections[0])
    if pick is None:
        return None
    start = pick[1]
    end = next((n for _, n in sections if n > start), len(lines))
    blocks = _blocks(lines[start + 1:end])
    if not blocks:
        return None
    return {
        "heading": pick[0], "line": start + 1, "blocks": blocks,
        "lead": 2 if len(blocks) > 3 else len(blocks),          # shown before "read more"
        "heading_html": _inline(pick[0]),
        "outline": [{"heading": h, "html": _inline(h), "line": n + 1} for h, n in sections],
    }

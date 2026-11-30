"""A milestone's overview, read from its work order."""

from runner.overview import _inline, overview

ORDER = """# Work order ZZ - a title

Status: **WRITTEN 2026-11-28, not opened.**

Related: things.

## 0. What ZZ is

`[operator]` The operator asked for **no `SERIALIZABLE`; still** this.

`[design]` Second paragraph with *emphasis* and <script>x</script>.

- a bullet
  that wraps
- another

Fourth block.

## 1. The tree as read

ignored

## 5. Stages
"""


def test_overview_takes_the_what_is_section():
    o = overview(ORDER)
    assert o["heading"] == "0. What ZZ is" and o["line"] == 7
    b = o["blocks"]
    assert b[0]["tag"] == "operator" and "<b>no <code>SERIALIZABLE</code>; still</b>" in b[0]["html"]
    assert b[1]["tag"] == "design" and "<em>emphasis</em>" in b[1]["html"] and "<script>" not in b[1]["html"]
    assert b[2] == {"kind": "ul", "items": ["a bullet that wraps", "another"]}
    assert len(b) == 4 and o["lead"] == 2
    assert [x["heading"] for x in o["outline"]] == ["0. What ZZ is", "1. The tree as read", "5. Stages"]
    assert "ignored" not in str(b)


def test_overview_falls_back_and_handles_empty():
    assert overview(None) is None and overview("# only a title\n") is None
    o = overview("# T\n\n## Background\n\nWhy it exists.\n\n## 2. Plan\n")
    assert o["heading"] == "Background" and "Why it exists." in o["blocks"][0]["html"]
    o = overview("# T\n\n## Status\n\nx\n\n## Design notes\n\nThe design.\n")
    assert o["heading"] == "Design notes"


def test_inline_escapes_and_keeps_only_http_links():
    s = _inline('[a](javascript:alert(1)) [b](https://x.y) "q"')
    assert "javascript:" in s and 'href="javascript' not in s and 'href="https://x.y"' in s and "&quot;q&quot;" in s

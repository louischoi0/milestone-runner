"""A milestone's status events read for its page: a category and a short line each (from the note's English
tag, else the stage marker, else keywords), and the counts. No model is used."""

from __future__ import annotations

from typing import Callable, Optional

STATUS_KO = {"open": "진행 중", "paused": "일시정지", "written": "작성됨(아직 시작 전)", "branch-only": "브랜치에만 있음",
             "closed": "종료", "closed-narrow": "좁게 종료", "closed-paper": "문서상 종료", "abandoned": "폐기"}
CLOSED = ("closed", "closed-narrow", "closed-paper", "abandoned")
RUN_KO = {"starting": "시작 중", "running": "실행 중", "waiting": "승인 대기 중", "interrupted": "중단됨",
          "idle": "다음 지시 대기 중"}
ITEM_KO = {"done": "완료", "failed": "실패", "stopped": "중지", "removed": "대기열에서 제거"}
EVENT_KO = {"opened": "작업 지시서 열림", "paused": "일시정지", "resumed": "재개", "stage-started": "단계 시작",
            "stage-landed": "단계 반영", "stage-unlanded": "단계 반영 정정(반영되지 않음)", "stage-stopped": "단계 중지",
            "closed": "종료", "landed": "dev에 병합", "pushed": "푸시", "note": "메모", "status": "상태 변경",
            "session-start": "세션 시작", "session-end": "세션 종료", "imported": "문서에서 가져옴"}


# -- the progress of a milestone, one short line per event -------------------------------------

import re

# Event kinds that are the runner's own bookkeeping keep their plain name.
PLAIN = {"imported": "가져옴", "opened": "열림", "session-start": "run 시작", "session-end": "run 종료", "paused": "일시정지",
         "resumed": "재개", "landed": "dev 병합", "pushed": "푸시", "closed": "종료", "status": "상태 변경"}
# Keyword rules for a free-text note (first match wins; an inference, shown as one).
_RULES = [
    ("폐기", re.compile(r"(?i)discard|abandon|dropped|drop(?:ped)? the|폐기|철회|reverted|(?<![-\\w])unlanded")),
    ("가설 반박됨", re.compile(r"(?i)refut|rejected|disproved|bar missed|missed|not met|falsif|반박|기준 미달|미달")),
    ("검증됨", re.compile(r"(?i)confirm|verified|holds|passed|met the bar|검증|확인됨|통과")),
    ("가설", re.compile(r"(?i)hypothes|premise|assum|expect|가설|전제")),
    ("오류", re.compile(r"(?i)error|fail|panic|crash|broke|bug|오류|실패|깨짐")),
    ("개념검증", re.compile(r"(?i)\bpoc\b|proof[- ]of[- ]concept|prototype|개념\s*검증")),
    ("벤치마킹", re.compile(r"(?i)benchmark|벤치마[킹크]")),
    ("실험(연구)", re.compile(r"(?i)experiment|research|investigat|spike|실험|연구")),
    ("측정", re.compile(r"(?i)measur|bench|p50|p99|latency|throughput|\bms\b|qps|측정")),
    ("개선", re.compile(r"(?i)improv|faster|reduc|speed|optimi|개선|단축|절감")),
    ("구현", re.compile(r"(?i)implement|added|built|wrote|landed|구현|추가")),
]
CATS = ("구현", "개선", "측정", "벤치마킹", "실험(연구)", "개념검증", "오류", "가설", "검증됨", "가설 반박됨", "폐기")
_SENT = re.compile(r"(?<=[.;])\s|\s—\s|\s\|\s")


def brief(note: Optional[str], n: int = 90) -> str:
    """The first clause of a note, cut with an ellipsis."""
    s = re.sub(r"\s+", " ", str(note or "")).strip()
    s = re.sub(r"^CORRECTION .*?UTC:\s*", "", s)
    s = _SENT.split(s, 1)[0].rstrip(";,:")
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


# The tag a session starts a note with (ckdbs rule-workflow-mode.md, "Note tags"): always English.
TAGS = {"implemented": "구현", "improved": "개선", "measured": "측정", "error": "오류", "hypothesis": "가설",
        "verified": "검증됨", "refuted": "가설 반박됨", "discarded": "폐기", "benchmark": "벤치마킹", "experiment": "실험(연구)",
        "poc": "개념검증"}
_TAG = re.compile(r"^\s*\[(" + "|".join(TAGS) + r")\]\s*")


def classify(e: dict) -> tuple[str, str]:
    """(category, short text) for one status event. The category is a keyword reading of the event, not a record."""
    kind, note = e.get("kind", ""), e.get("note")
    stage = e.get("stage") or ""
    text = brief(note)
    tag = _TAG.match(str(note or ""))
    if tag and kind in ("note", "stage-stopped", "stage-landed", "stage-unlanded", "stage-started"):
        body = brief(str(note)[tag.end():])
        return TAGS[tag.group(1)], (f"{stage} " if stage else "") + body
    if kind == "stage-started":
        return "구현", f"{stage} 구현 시작"
    if kind == "stage-landed":
        return "검증됨", f"{stage} 게이트 통과, 반영" + (f": {text}" if text else "")
    if kind == "stage-unlanded":
        return "폐기", f"{stage} 반영 정정(반영되지 않음)" + (f": {text}" if text else "")
    if kind == "stage-stopped":
        cat = next((c for c, rx in _RULES if c in ("가설 반박됨", "폐기") and rx.search(str(note or ""))), "오류")
        return cat, f"{stage} 중지" + (f": {text}" if text else "")
    if kind == "status" and e.get("status") == "abandoned":
        return "폐기", "마일스톤 폐기" + (f": {text}" if text else "")
    if kind == "note":
        for c, rx in _RULES:
            if rx.search(str(note or "")):
                return c, text
        return "메모", text
    return "", PLAIN.get(kind, kind) + (f": {text}" if text and kind in ("paused", "resumed", "closed", "session-end", "session-start") else "")


def progress_counts(history: list) -> list[tuple[str, int]]:
    """How many events of each category, in the fixed order, zero ones left out."""
    n: dict[str, int] = {}
    for e in history:
        c = classify(e)[0]
        if c:
            n[c] = n.get(c, 0) + 1
    return [(c, n[c]) for c in CATS if n.get(c)]

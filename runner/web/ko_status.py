"""A milestone's status in the runner, explained in Korean, for its page.

Written from the runner's own records (status, stages, queue, runs, status
events), not by a model: the same facts always give the same text, and it
costs no usage. `when` turns a time into "MM-DD HH:MM KST".
"""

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


def explain(*, key: str, title: str, status: Optional[str], stage: Optional[str], stages: list, landed: list,
            open_items: int, where: Optional[dict], active, last_item: Optional[dict], history: list,
            when: Callable) -> list[str]:
    """Plain Korean sentences, one per line.

    stages: [{sid, planned, landed}] in order; where: {"queue": name, "rank": n} when the milestone is queued;
    active: the open session (state, started_at, id, model) or None; last_item: its latest finished queue item
    (state, ended_at, outcome); history: status events, newest first."""
    out = [f"{key} {title}: 현재 상태는 '{STATUS_KO.get(status or '', status or '기록 없음')}'입니다."]
    planned = [s for s in stages if s.get("planned")]
    done = [s["sid"] for s in planned if s.get("landed")] or [x for x in landed]
    if planned:
        line = f"계획된 {len(planned)}단계 중 {len(done)}단계가 dev에 반영될 준비를 마쳤습니다(단계별 완료 기록 기준)"
        line += f": {', '.join(done)}." if 0 < len(done) <= 8 else "."
        out.append(line)
    if status in CLOSED:
        out.append("이 마일스톤은 종료 처리되어 더 진행할 작업이 없습니다.")
    else:
        nxt = next((s["sid"] for s in planned if not s.get("landed")), None)
        if stage:
            out.append(f"진행 중인 단계는 {stage}입니다.")
        elif nxt:
            out.append(f"열려 있는 단계는 없고, 다음 단계는 {nxt}입니다.")
    if active is not None:
        st = RUN_KO.get(getattr(active, "state", None) or active.get("state"), "진행 중") if not hasattr(active, "state") \
            else RUN_KO.get(active.state, active.state)
        g = (lambda k: getattr(active, k, None) if hasattr(active, k) else (active.get(k) if isinstance(active, dict) else None))
        started = f"{when(g('started_at'))} 시작, " if g("started_at") else ""
        model = g("model_used") or g("model") or "기본 모델"
        out.append(f"세션이 {st}입니다 ({started}run {g('id')}, 모델 {model}).")
    elif where:
        out.append(f"큐 {where['queue']}의 대기열 {where['rank']}번째에 있습니다. 앞 순서가 끝나면 시작됩니다.")
    else:
        out.append("지금은 큐에 없고, 실행 중인 세션도 없습니다.")
        if last_item:
            res = ITEM_KO.get(last_item.get("state"), last_item.get("state") or "")
            at = f"{when(last_item['ended_at'])}에 " if last_item.get("ended_at") else ""
            tail = f" — {str(last_item['outcome'])[:120]}" if last_item.get("outcome") else ""
            out.append(f"마지막 작업은 {at}'{res}'로 끝났습니다{tail}.")
        if status not in CLOSED and status != "written":
            out.append("이어서 진행하려면 이 페이지에서 큐에 넣거나, 큐 페이지에서 'Queue again'을 누르십시오.")
    if open_items:
        out.append(f"작업 지시서에 미해결 항목이 {open_items}개 있습니다.")
    shown = [h for h in history if h.get("kind") != "session-heartbeat"][:5]
    if shown:
        out.append("최근 기록:")
        for h in shown:
            bits = [EVENT_KO.get(h["kind"], h["kind"])]
            if h.get("stage"):
                bits.append(h["stage"])
            if h.get("commit"):
                bits.append(str(h["commit"])[:9])
            if h.get("note"):
                bits.append(str(h["note"])[:90])
            out.append(f"  {when(h['at'])} · " + " · ".join(bits))
    return out

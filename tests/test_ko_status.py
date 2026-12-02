from runner.web.ko_status import explain

W = lambda v: "12-02 10:05 KST"


def base(**kw):
    a = dict(key="GB", title="Gate", status="open", stage="GB-S4", stages=[{"sid": f"GB-S{i}", "planned": True, "landed": i < 4} for i in range(6)],
             landed=[], open_items=2, where=None, active=None, last_item=None, history=[], when=W)
    a.update(kw)
    return explain(**a)


def test_open_milestone_with_a_queue_place():
    t = "\n".join(base(where={"queue": "renoir", "rank": 2}))
    assert "'진행 중'" in t and "6단계 중 4단계" in t and "진행 중인 단계는 GB-S4" in t
    assert "큐 renoir의 대기열 2번째" in t and "미해결 항목이 2개" in t


def test_idle_and_closed_and_history():
    t = "\n".join(base(last_item={"state": "stopped", "ended_at": 1, "outcome": "paused by operator"},
                      history=[{"kind": "paused", "at": 1, "note": "n"}, {"kind": "session-heartbeat", "at": 1}]))
    assert "'중지'로 끝났습니다 — paused by operator" in t and "Queue again" in t and "12-02 10:05 KST · 일시정지 · n" in t
    assert "heartbeat" not in t
    assert "종료 처리" in "\n".join(base(status="closed", stage=None))


def test_active_session_dict():
    t = "\n".join(base(active={"state": "running", "started_at": 1, "id": 7, "model": "fable"}))
    assert "세션이 실행 중입니다" in t and "run 7" in t and "fable" in t

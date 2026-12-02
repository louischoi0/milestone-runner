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


def test_events_get_a_category_and_a_short_line():
    from runner.web.ko_status import classify, progress_counts
    assert classify({"kind": "stage-started", "stage": "DY-S1"}) == ("구현", "DY-S1 구현 시작")
    assert classify({"kind": "stage-landed", "stage": "DY-S1"})[0] == "검증됨"
    c, t = classify({"kind": "stage-stopped", "stage": "DY-S2", "note": "DY-R6 bar missed at the premise run: p99 2,779 ms against 10 ms; not landed"})
    assert c == "가설 반박됨" and t == "DY-S2 중지: DY-R6 bar missed at the premise run: p99 2,779 ms against 10 ms"
    assert classify({"kind": "stage-stopped", "stage": "X-S1", "note": "build broke"})[0] == "오류"
    assert classify({"kind": "note", "note": "measured p99 41 ms"})[0] == "측정"
    assert classify({"kind": "note", "note": "improved scan 2x"})[0] == "개선"
    assert classify({"kind": "note", "note": "hello"})[0] == "메모"
    assert classify({"kind": "imported"}) == ("", "가져옴") and classify({"kind": "session-start", "note": "run 5"})[1].startswith("run 시작")
    assert classify({"kind": "stage-unlanded", "stage": "GB-S4"})[0] == "폐기"
    h = [{"kind": "stage-started", "stage": "A"}, {"kind": "stage-landed", "stage": "A"}, {"kind": "opened"}, {"kind": "stage-started", "stage": "B"}]
    assert progress_counts(h) == [("구현", 2), ("검증됨", 1)]


def test_a_note_tag_wins_over_the_keywords():
    from runner.web.ko_status import classify
    assert classify({"kind": "note", "note": "[verified] DY-R6 bar held: p99 8 ms"}) == ("검증됨", "DY-R6 bar held: p99 8 ms")
    assert classify({"kind": "note", "note": "[refuted] measured p99 41 ms, bar 10"})[0] == "가설 반박됨"   # not 측정
    assert classify({"kind": "stage-stopped", "stage": "X-S1", "note": "[discarded] approach dropped"}) == ("폐기", "X-S1 approach dropped")
    assert classify({"kind": "note", "note": "[tested] x"})[0] == "메모"             # a translated tag is not read


def test_every_run_is_told_the_tags():
    from runner.executor import build_prompt
    from runner.web.ko_status import TAGS
    for sid in ("ALL", "X-S1"):
        p = build_prompt("X", sid, "instructions/x.md", "/w", "wf-x", "")
        assert all(f"[{t}]" in p for t in TAGS)


def test_experiment_poc_and_benchmark_tags_and_keywords():
    from runner.web.ko_status import classify, progress_counts
    assert classify({"kind": "note", "note": "[poc] latch-free scan holds at 1M rows"}) == ("개념검증", "latch-free scan holds at 1M rows")
    assert classify({"kind": "note", "note": "[benchmark] oltpc 8 threads: 41k vs 36k"})[0] == "벤치마킹"
    assert classify({"kind": "note", "note": "[experiment] tried a 2-level index"})[0] == "실험(연구)"
    assert classify({"kind": "note", "note": "ran a benchmark of the scan"})[0] == "벤치마킹"
    assert classify({"kind": "note", "note": "proof of concept for the ring"})[0] == "개념검증"
    assert progress_counts([{"kind": "note", "note": "[poc] a"}, {"kind": "note", "note": "[experiment] b"}]) == [("실험(연구)", 1), ("개념검증", 1)]

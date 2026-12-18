"""기계 분석용 이벤트 로그(system/events.py)와 질의 도구(tools/events_query.py)."""
import asyncio
import glob
import json
import os

import pytest

from system import events
from tools import events_query


@pytest.fixture
def ev(tmp_path):
    events.close_log()
    events.open_log(str(tmp_path), app="test")
    path = glob.glob(os.path.join(str(tmp_path), "events_*.jsonl"))[0]

    def read():
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    yield read, path
    events.close_log()


def test_disabled_writes_nothing_and_span_still_works(tmp_path):
    events.close_log()
    with events.span("x") as sp:
        sp["a"] = 1
    events.emit("y")
    assert not glob.glob(os.path.join(str(tmp_path), "*.jsonl"))


def test_run_start_and_span_pair(ev):
    read, _ = ev
    with events.span("job", model="m") as sp:
        sp["terms"] = 3
    recs = read()
    assert recs[0]["evt"] == "run.start" and recs[0]["app"] == "test"
    start, end = [r for r in recs if r["evt"].startswith("job.")]
    assert start["evt"] == "job.start" and end["evt"] == "job.end"
    assert start["span"] == end["span"] and end["ok"] is True and end["terms"] == 3
    assert isinstance(end["dur_ms"], int)
    assert all("ts" in r and "t" in r and "pid" in r for r in recs)


class _Err503(Exception):
    code = 503


def _boom():
    raise _Err503("503 UNAVAILABLE")


def test_error_fingerprint_dedupes_traceback(ev):
    read, _ = ev
    for _ in range(3):
        with pytest.raises(_Err503):
            with events.span("ai.req"):
                _boom()
    recs = read()
    ends = [r for r in recs if r["evt"] == "ai.req.end"]
    defs = [r for r in recs if r["evt"] == "err.def"]
    assert len(ends) == 3 and len(defs) == 1          # 전체 트레이스백은 한 번만
    assert {e["fp"] for e in ends} == {defs[0]["fp"]}
    assert ends[0]["ok"] is False and ends[0]["code"] == 503 and ends[0]["err"] == "_Err503"
    assert "Traceback" in defs[0]["tb"]


def test_ref_emitted_once(ev):
    read, _ = ev
    a = events.ref("work", "아주 긴 작품 제목")
    b = events.ref("work", "아주 긴 작품 제목")
    c = events.ref("work", "다른 작품")
    assert a == b != c
    assert [r["text"] for r in read() if r["evt"] == "ref"] == ["아주 긴 작품 제목", "다른 작품"]


def test_bind_and_annotate_are_per_task(ev):
    read, _ = ev

    async def one(idx, delay):
        events.annotate(chunk=idx)
        with events.span("ai.req"):
            await asyncio.sleep(delay)

    async def main():
        with events.bind(task="glossary"):
            await asyncio.gather(one(1, 0.03), one(2, 0.01))
        events.emit("after")

    asyncio.run(main())
    recs = read()
    ends = {r["span"]: r for r in recs if r["evt"] == "ai.req.end"}
    starts = [r for r in recs if r["evt"] == "ai.req.start"]
    assert sorted(r["chunk"] for r in starts) == [1, 2]
    for s in starts:                       # end 줄도 같은 청크·작업으로 묶인다
        assert ends[s["span"]]["chunk"] == s["chunk"] and s["task"] == "glossary"
    after = [r for r in recs if r["evt"] == "after"][0]
    assert "task" not in after and "chunk" not in after


def test_route_send_text_records_request(ev, monkeypatch):
    read, _ = ev
    from ai import AiRoute

    class _Resp:
        text = "번역 결과"

    class _Model:
        async def send_text(self, message, setting):
            await asyncio.sleep(0)
            return _Resp()

    route = AiRoute()
    monkeypatch.setattr(route, "get_model", lambda target=None: _Model())
    asyncio.run(route.send_text("안녕", {"model_name": "gemini-x", "ai_target": 0}))
    recs = read()
    start = [r for r in recs if r["evt"] == "ai.req.start"][0]
    end = [r for r in recs if r["evt"] == "ai.req.end"][0]
    assert start["model"] == "gemini-x" and start["in_chars"] == 2
    assert end["ok"] is True and end["out_chars"] == 5 and end["span"] == start["span"]


def test_snapshot_lists_inflight(ev):
    read, _ = ev
    with events.span("ai.req", model="slow"):
        events.snapshot("stop.req")
    snap = [r for r in read() if r["evt"] == "snapshot"][0]
    assert snap["reason"] == "stop.req"
    assert [s["model"] for s in snap["inflight"]] == ["slow"]


def test_query_inflight_latency_errors(ev):
    read, path = ev
    with events.span("ai.req", model="fast"):
        pass
    with pytest.raises(_Err503):
        with events.span("ai.req", model="fast"):
            _boom()
    cm = events.span("ai.req", model="slow", chunk=4)   # 응답이 오지 않은 요청
    cm.__enter__()
    events.emit("tick")

    recs, _ = events_query.pick_pid(events_query.load(path), None)
    flying = events_query.inflight(recs)
    assert [(r["model"], r["chunk"]) for r in flying] == [("slow", 4)]
    lat = {row["model"]: row for row in events_query.latency(recs)}
    assert lat["fast"]["n"] == 2 and lat["fast"]["ok"] == 1 and lat["fast"]["fail"] == {503: 1}
    errs = events_query.errors(recs)
    assert errs[0]["n"] == 1 and errs[0]["code"] == 503
    assert events_query.main(["inflight", "--file", path]) == 0
    cm.__exit__(None, None, None)

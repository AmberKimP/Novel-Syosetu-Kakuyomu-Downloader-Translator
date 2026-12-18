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
    assert [s["model"] for s in snap["oldest"]] == ["slow"] and snap["n"] == 1
    assert snap["groups"] == [{"name": "ai.req", "model": "slow", "batch": False, "n": 1}]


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

    recs, _ = events_query.pick_run(events_query.load(path), None)
    flying = events_query.inflight(recs)
    assert [(r["model"], r["chunk"]) for r in flying] == [("slow", 4)]
    lat = {row["model"]: row for row in events_query.latency(recs)}
    assert lat["fast"]["n"] == 2 and lat["fast"]["ok"] == 1 and lat["fast"]["fail"] == {503: 1}
    errs = events_query.errors(recs)
    assert errs[0]["n"] == 1 and errs[0]["code"] == 503
    assert events_query.main(["inflight", "--file", path]) == 0
    cm.__exit__(None, None, None)


def test_queue_waits_and_query(ev):
    read, path = ev
    import time as _t
    with events.bind(task="translate"):
        with events.waiting("rpm", chunk=1):
            _t.sleep(0.05)
        with events.waiting("slot", chunk=1):
            pass                                   # 20ms 미만은 남기지 않는다
        with events.span("ai.req"):
            _t.sleep(0.03)
    q = [r for r in read() if r["evt"] == "queue"]
    assert [(r["kind"], r["task"], r["chunk"]) for r in q] == [("rpm", "translate", 1)]
    assert q[0]["ms"] >= 40
    recs, _ = events_query.pick_run(events_query.load(path), None)
    row = [r for r in events_query.queue(recs) if r["task"] == "translate"][0]
    assert row["req_n"] == 1 and row["by_kind"]["rpm"] >= 0.04


def test_run_end_marks_clean_run(ev):
    read, path = ev
    events.run_end(0, reason="exit")
    recs = events_query.load(path)
    assert events_query.runs(recs)[0]["clean"] is True and events_query.runs(recs)[0]["code"] == 0
    # run.end 없는 실행(강제 종료)은 clean=False
    recs.append({"pid": 999, "evt": "run.start", "ts": "x"})
    assert [r["clean"] for r in events_query.runs(recs)] == [True, False]


def test_job_collects_requests_verdicts_cost_and_queue(ev):
    read, path = ev

    async def chunk(i):
        events.annotate(chunk=i)
        with events.waiting("rpm"):
            await asyncio.sleep(0.03)
        with events.span("ai.req", model="m"):
            await asyncio.sleep(0)
        events.emit("ai.usage", cost=0.01, out_tok=100)
        events.emit("verdict", v="ok" if i == 1 else "ratio_fail")

    async def main():
        with events.bind(task="translate"), events.job("translate.job", chunks=2) as sp:
            await asyncio.gather(*(asyncio.create_task(chunk(i)) for i in (1, 2)))
            sp["stopped"] = None

    asyncio.run(main())
    recs, _ = events_query.pick_run(events_query.load(path), None)
    (job,) = events_query.jobs(recs)
    assert job["name"] == "translate.job" and job["chunks"] == 2 and job["ok"] is True
    assert job["req_n"] == 2 and job["req_fail"] == 0
    assert job["verdicts"] == {"ok": 1, "ratio_fail": 1}
    assert job["cost"] == 0.02 and job["out_tok"] == 200 and job["queue_s"] >= 0.05


def test_route_records_finish_reason(ev, monkeypatch):
    read, _ = ev
    from ai import AiRoute
    from ai.models.base import AiResponse

    class _Cand:
        finish_reason = type("E", (), {"name": "MAX_TOKENS"})()

    class _Raw:
        candidates = [_Cand()]
        prompt_feedback = None

    class _Model:
        async def send_text(self, message, setting):
            return AiResponse("", raw_response=_Raw(), reason="출력 한도")

    route = AiRoute()
    monkeypatch.setattr(route, "get_model", lambda target=None: _Model())
    asyncio.run(route.send_text("x", {"model_name": "gemini-x", "ai_target": 0}))
    end = [r for r in read() if r["evt"] == "ai.req.end"][0]
    assert end["finish"] == "MAX_TOKENS" and end["empty"] is True and end["why"] == "출력 한도"


def test_lat_groups_by_model_from_start_line(ev):
    read, path = ev
    import time as _t
    with events.span("ai.req", model="fast"):
        pass
    with events.span("ai.req", model="slow"):
        _t.sleep(0.05)
    recs, _ = events_query.pick_run(events_query.load(path), None)
    lat = {row["model"]: row for row in events_query.latency(recs)}
    assert set(lat) == {"fast", "slow"} and lat["fast"]["n"] == 1 and lat["slow"]["n"] == 1
    assert lat["slow"]["max_s"] >= lat["fast"]["max_s"]


def test_fingerprint_stable_after_propagation(ev):
    def inner():
        with events.span("ai.req"):
            _boom()

    try:
        inner()                      # 한 단계 더 올라온 곳에서 다시 계산해도 span의 지문과 같아야 한다
    except _Err503 as e:
        caught = e
    end = [r for r in ev[0]() if r["evt"] == "ai.req.end"][0]
    assert events.fingerprint(caught) == end["fp"]


def test_daily_handler_switches_file_at_midnight(tmp_path, monkeypatch):
    import logging
    from system import debug_log
    monkeypatch.setattr(debug_log, "LOG_DIR", str(tmp_path))
    h = debug_log._DailyFileHandler("app", encoding="utf-8")
    h.setFormatter(debug_log._formatter())
    rec = logging.LogRecord("app", logging.INFO, "", 0, "before", None, None)
    h.emit(rec)
    h._day = "20000101"              # 어제 파일이 열린 상태로 자정이 지났다고 친다
    rec2 = logging.LogRecord("app", logging.INFO, "", 0, "after", None, None)
    h.emit(rec2)
    h.close()
    import re as _re
    files = sorted(os.listdir(tmp_path))
    assert len(files) == 1 and files[0].startswith("app_")   # 오늘 파일로 다시 열어 이어 씀
    text = open(os.path.join(tmp_path, files[0]), encoding="utf-8").read()
    assert "after" in text and _re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} INFO", text)


def test_snapshot_groups_batch_and_limits_oldest(ev):
    read, _ = ev
    cms = [events.span("ai.req", model="b", batch=True) for _ in range(30)]
    cms.append(events.span("ai.req", model="n"))
    for cm in cms:
        cm.__enter__()
    events.snapshot("periodic")
    for cm in cms:
        cm.__exit__(None, None, None)
    snap = [r for r in read() if r["evt"] == "snapshot"][0]
    assert snap["n"] == 31 and len(snap["oldest"]) == 5
    assert {(g["model"], g["batch"]): g["n"] for g in snap["groups"]} == {("b", True): 30, ("n", False): 1}


def test_route_marks_batch_and_key_tag(ev, monkeypatch):
    read, _ = ev
    from ai import AiRoute, usage
    from ai.models.base import AiResponse

    class _Model:
        api_key = ""

        async def send_text(self, message, setting):
            return AiResponse("ok")

    class _Run:
        def is_batch(self, target):
            return int(target) == 3

    route = AiRoute()
    monkeypatch.setattr(route, "get_model", lambda target=None: _Model())
    monkeypatch.setattr(usage, "current_run", lambda: _Run())
    from ai.targets import AiTarget
    asyncio.run(route.send_text("x", {"model_name": "claude-x", "ai_target": int(AiTarget.CLAUDE), "api_key": "sk-ant-SECRET"}))
    asyncio.run(route.send_text("x", {"model_name": "claude-x", "ai_target": int(AiTarget.CLAUDE), "no_batch": True}))
    starts = [r for r in read() if r["evt"] == "ai.req.start"]
    monkeypatch.undo()
    assert "SECRET" not in json.dumps(starts)
    assert starts[0].get("key") and len(starts[0]["key"]) == 6 and "key" not in starts[1]
    assert starts[1].get("batch") is None


def test_run_field_on_every_line_and_query_default_run(ev, tmp_path):
    read, path = ev
    with events.span("ai.req", model="m"):
        pass
    recs = read()
    assert {r["run"] for r in recs} == {events.RUN_ID} and len(events.RUN_ID) == 8
    other = [{"run": "zzzzzzzz", "pid": 1, "evt": "run.start", "t": 0, "ts": "2026-01-01T00:00:00.000"}]
    allrecs = recs + other           # 마지막 실행에 ai.req가 없으면 ai.req가 있는 실행을 고른다
    picked, run = events_query.pick_run(allrecs, None)
    assert run == events.RUN_ID and all(r["run"] == events.RUN_ID for r in picked)
    picked, run = events_query.pick_run(allrecs, "zzzzzzzz")
    assert run == "zzzzzzzz" and len(picked) == 1


def test_span_keys_are_per_run_not_per_span_id():
    a = [{"run": "A", "pid": 1, "evt": "ai.req.start", "span": "1", "t": 1, "ts": "2026-01-01T00:00:00.000", "model": "m"},
         {"run": "A", "pid": 1, "evt": "ai.req.end", "span": "1", "t": 2, "ok": True, "dur_ms": 1000}]
    b = [{"run": "B", "pid": 1, "evt": "ai.req.start", "span": "1", "t": 1, "ts": "2026-01-02T00:00:00.000", "model": "m"}]
    flying = events_query.inflight(a + b)
    assert [r["run"] for r in flying] == ["B"]     # A의 end가 B의 같은 span id를 닫지 않는다


def test_rollover_rewrites_header_and_refs(ev):
    read, _ = ev
    events.ref("work", "작품 A")
    events._day = "20000101"        # 어제 파일이 열린 상태에서 자정이 지났다고 친다
    events.emit("after")
    recs = read()
    i = [n for n, r in enumerate(recs) if r["evt"] == "run.start" and r.get("rollover")]
    assert len(i) == 1
    assert recs[i[0] + 1]["evt"] == "ref" and recs[i[0] + 1]["text"] == "작품 A"
    assert recs[-1]["evt"] == "after"


def test_query_reads_multiple_files_and_resolves_work_title(tmp_path, monkeypatch):
    d = tmp_path
    (d / "events_20260101.jsonl").write_text(
        json.dumps({"run": "R", "pid": 1, "evt": "ref", "kind": "work", "id": "w1", "text": "긴 제목", "t": 0}) + "\n"
        + json.dumps({"run": "R", "pid": 1, "evt": "translate.job.start", "span": "1", "work": "w1", "t": 1}) + "\n",
        encoding="utf-8")
    (d / "events_20260102.jsonl").write_text(
        json.dumps({"run": "R", "pid": 1, "evt": "translate.job.end", "span": "1", "ok": True, "t": 2}) + "\n",
        encoding="utf-8")
    monkeypatch.setattr(events_query, "_DIRS", [str(d)])
    assert len(events_query.latest_files(2)) == 2 and len(events_query.latest_files(1)) == 1
    recs = [r for p in events_query.latest_files(2) for r in events_query.load(p)]
    (job,) = events_query.jobs(recs)
    assert job["work_title"] == "긴 제목" and job["ok"] is True


def test_cancel_is_not_an_error(ev):
    read, path = ev

    class RecommendationCancelled(Exception):
        pass

    for exc in (asyncio.CancelledError(), RecommendationCancelled("x")):
        with pytest.raises(BaseException):
            with events.span("ai.req", model="m"):
                raise exc
    recs = read()
    ends = [r for r in recs if r["evt"] == "ai.req.end"]
    assert all(e["ok"] is False and e["cancelled"] is True and "fp" not in e and "err" not in e for e in ends)
    assert not [r for r in recs if r["evt"] == "err.def"]
    assert events_query.errors(recs) == []


def test_refs_assigned_concurrently_are_unique(ev):
    import threading
    read, _ = ev
    ids = []

    def work(n):
        ids.append(events.ref("work", f"t{n}"))

    ts = [threading.Thread(target=work, args=(n,)) for n in range(50)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(set(ids)) == 50
    assert len([r for r in read() if r["evt"] == "ref"]) == 50


def test_secrets_are_masked(ev):
    read, _ = ev
    key = "AIza" + "a" * 35
    events.emit("x", msg=f"bad {key} and sk-ant-abc_123-x, Authorization: Bearer tok123 url?key=XYZ&a=1",
                path=r"C:\Users\홍길동\AppData\x", nested={"a": [f"api_key=abc {key}"]})
    r = [r for r in read() if r["evt"] == "x"][0]
    text = json.dumps(r, ensure_ascii=False)
    for secret in (key, "abc_123", "tok123", "XYZ", "홍길동", "api_key=abc"):
        assert secret not in text
    assert "<user>" in r["path"]


def test_batch_events_use_clean_context(ev):
    read, _ = ev

    async def main():
        with events.bind(chunk=7, attempt=2):
            async def collector():
                events.clean_context()
                events.emit("batch.submit", job_name="b1", n=3)
            await asyncio.ensure_future(collector())
            events.emit("normal")

    asyncio.run(main())
    recs = read()
    sub = [r for r in recs if r["evt"] == "batch.submit"][0]
    assert "chunk" not in sub and "attempt" not in sub
    assert [r for r in recs if r["evt"] == "normal"][0]["chunk"] == 7


def test_client_once_per_target(ev):
    read, _ = ev
    events.client_once(1, http_timeout=600, sdk_retry="none")
    events.client_once(1, http_timeout=600, sdk_retry="none")
    events.client_once(2, http_timeout="none", sdk_retry="none")
    cl = [r for r in read() if r["evt"] == "ai.client"]
    assert [r["target"] for r in cl] == [1, 2]


def test_runs_unknown_clean_for_old_versions():
    recs = [{"run": "a", "pid": 1, "evt": "run.start", "app": "v1.1.26", "ts": "x"},
            {"run": "b", "pid": 2, "evt": "run.start", "app": "v1.1.27", "ts": "x"}]
    assert [r["clean"] for r in events_query.runs(recs)] == ["unknown", False]


def test_lat_and_inflight_exclude_batch_by_default():
    recs = [{"run": "A", "evt": "ai.req.start", "span": "1", "t": 1, "ts": "2026-01-01T00:00:00.000", "model": "m", "batch": True},
            {"run": "A", "evt": "ai.req.start", "span": "2", "t": 1, "ts": "2026-01-01T00:00:00.000", "model": "m"},
            {"run": "A", "evt": "ai.req.end", "span": "1", "t": 9, "ok": True, "dur_ms": 8000}]
    assert [r["span"] for r in events_query.inflight(recs)] == ["2"]
    assert events_query.latency(recs) == []
    assert events_query.latency(recs, batch=True)[0]["n"] == 1

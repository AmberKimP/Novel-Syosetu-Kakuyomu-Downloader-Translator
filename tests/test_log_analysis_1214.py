"""2026-12-14 로그 분석 후속.

- 용어집 추출: 서버 혼잡(503)이면 기다렸다 같은 청크를 다시 보낸다 (전에는 40초 만에 청크를 버렸다)
- 빈 용어집 자동 생성: 중지 직후 모든 청크 응답이 도착했으면 결과를 저장한다 (일부만 받은 결과는 버린다)
"""
import asyncio
import os

import pytest
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from ai import AiTarget
from ai.models.base import AiResponse
from glossary import glossary_text as gt

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class _RL:
    async def wait(self):
        pass


class _Err(Exception):
    def __init__(self, msg, code):
        super().__init__(msg)
        self.code = code


class _Route:
    """send_text 가 errors 를 차례로 던지고, 다 던지면 용어 응답을 돌려준다."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    async def send_text(self, message, setting=None):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return AiResponse("アルベルト|알베르트|이름")

    def is_overload_error(self, err, target=None):
        return getattr(err, "code", None) in (500, 503, 504)

    def is_busy_error(self, err, target=None):
        return getattr(err, "code", None) == 503

    def is_connection_error(self, err, target=None):
        return False

    def refresh_client(self, *a, **k):
        pass


@pytest.fixture
def waits(monkeypatch):
    out = []

    async def fake_sleep(seconds, check):
        out.append(seconds)
        return not (check and check())
    monkeypatch.setattr(gt, "_sleep_unless_checked", fake_sleep)
    monkeypatch.setattr(gt, "_parse_glossary_response", lambda text, log=None, chunk_text=None: {"アルベルト": ("알베르트", "이름")})
    return out


def _call(monkeypatch, route, check=None):
    monkeypatch.setattr(gt, "_get_route", lambda m, t: (route, AiTarget.PLAYGROUND, "m"))
    logs = []
    res = asyncio.run(gt._call_chunk_api_once("アルベルト", 1, 1, _RL(), log_callback=logs.append,
                                              model="m", ai_target=AiTarget.PLAYGROUND, check=check))
    return res, logs


BUSY = "503 UNAVAILABLE. This model is currently experiencing high demand."


def test_glossary_overload_waits_then_succeeds(monkeypatch, waits):
    route = _Route([_Err(BUSY, 503), _Err(BUSY, 503)])
    (ok, parsed, censored), logs = _call(monkeypatch, route)
    assert ok and parsed and not censored
    assert route.calls == 3
    assert waits == [10.0, 20.0]                       # 번역처럼 두 배씩 늘린다
    assert any("서버 혼잡" in l and "혼잡 대기 1/" in l for l in logs)


def test_glossary_overload_gives_up_after_limit(monkeypatch, waits):
    route = _Route([_Err(BUSY, 503)] * (gt.GLOSSARY_OVERLOAD_WAITS + 1))
    (ok, parsed, censored), logs = _call(monkeypatch, route)
    assert not ok and parsed is None and not censored    # 다음 라운드(후순위 재시도)로 넘긴다
    assert len(waits) == gt.GLOSSARY_OVERLOAD_WAITS
    assert route.calls == gt.GLOSSARY_OVERLOAD_WAITS + 1
    assert "일시 오류" in logs[-1]


def test_glossary_500_waits_less_than_busy(monkeypatch, waits):
    # 500·504는 요청 자체 문제일 수 있다: 번역과 같이 짧게만 기다린다
    route = _Route([_Err("500 INTERNAL", 500)] * 5)
    (ok, _, _), _ = _call(monkeypatch, route)
    assert not ok and len(waits) == gt.GLOSSARY_SOFT_OVERLOAD_WAITS


def test_glossary_non_overload_error_does_not_wait(monkeypatch, waits):
    route = _Route([_Err("400 bad request", 400)])
    (ok, _, _), _ = _call(monkeypatch, route)
    assert not ok and waits == [] and route.calls == 1


def test_glossary_stop_during_overload_wait(monkeypatch, waits):
    stopped = []
    route = _Route([_Err(BUSY, 503)] * 3)
    # 첫 호출 전 확인 2번은 통과, 대기 중에 중지된다
    (ok, _, _), _ = _call(monkeypatch, route, check=lambda: stopped.append(1) or len(stopped) > 2)
    assert not ok and route.calls == 1 and len(waits) == 1


# ---- 추출 결과의 complete ----
def _body(monkeypatch, fake_once, check=None):
    text = "".join(f"アルベルトは{i}番目の道を歩いた。\n" for i in range(60))
    monkeypatch.setattr(gt, "_call_chunk_api_once", fake_once)
    monkeypatch.setattr(gt, "_get_route", lambda m, t: (None, t, m))
    return asyncio.run(gt._extract_glossary_body(
        text, 100, 400, model="m", RPM=1000, ai_target=AiTarget.GEMINI, check=check, max_retries=0))


def test_result_complete_when_every_chunk_read(monkeypatch):
    async def fake_once(chunk_text, chunk_idx, *a, **k):
        if chunk_idx == 2:
            return False, None, True                   # 검열(반으로 나눠도 막힘)은 읽은 것으로 친다
        return True, {"アルベルト": ("알베르트", "이름")}, False
    out = _body(monkeypatch, fake_once)
    assert out.complete and out.get("アルベルト") == "알베르트"


def test_result_incomplete_when_a_chunk_failed(monkeypatch):
    async def fake_once(chunk_text, chunk_idx, *a, **k):
        if chunk_idx == 1:
            return False, None, False                  # 일시 오류로 끝내 못 읽음
        return True, {"アルベルト": ("알베르트", "이름")}, False
    out = _body(monkeypatch, fake_once)
    assert not out.complete and out.get("アルベルト") == "알베르트"


def test_result_incomplete_when_stopped_before_all_chunks(monkeypatch):
    sent = []

    async def fake_once(chunk_text, chunk_idx, *a, **k):
        sent.append(chunk_idx)
        return True, {"アルベルト": ("알베르트", "이름")}, False
    out = _body(monkeypatch, fake_once, check=lambda: len(sent) >= 1)
    assert sent == [1] and not out.complete


# ---- 자동 생성: 중지 후 도착한 결과 ----
@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class _Thread(QThread):
    log_signal = Signal(str)
    chunk_signal = Signal(dict)
    finished_signal = Signal(dict, str)

    def __init__(self, *a, **k):
        super().__init__()
        self.complete = False


def _wait(cond, ms=3000):
    for _ in range(ms // 20):
        QApplication.processEvents()
        if cond():
            return True
        QTest.qWait(20)
    return cond()


@pytest.mark.parametrize("complete,saved_expected", [(True, True), (False, False)])
def test_cancel_keeps_result_only_when_complete(app, tmp_path, monkeypatch, complete, saved_expected):
    import glossary.glossary_auto as ga
    saved = []
    monkeypatch.setattr(ga, "GlossaryExtractThread", _Thread)
    monkeypatch.setattr(ga, "start_glossary_thread", lambda th: None)   # 요청 중 상태로 멈춰 둔다
    monkeypatch.setattr(ga, "save_new_terms", lambda key, g: saved.append((key, dict(g))) or (dict(g), len(g)))
    p = tmp_path / "a.txt"
    p.write_text("A\n本文", encoding="utf-8")
    r = ga.GlossaryAutoRunner([("kA", "A", [str(p)]), ("kB", "B", [str(p)])], "m", 5, 0)
    results = []
    r.finished.connect(results.append)
    r.start()
    th = r.extract_thread
    r.cancel()
    th.complete = complete
    th.finished_signal.emit({"アルベルト": "알베르트"}, "")
    assert _wait(lambda: bool(results))
    res = results[0]
    assert res["cancelled"]
    assert bool(saved) == saved_expected
    assert res["ok"] == (["A"] if saved_expected else [])
    if saved_expected:
        assert saved == [("kA", {"アルベルト": "알베르트"})]   # 다음 작품(B)은 시작하지 않는다

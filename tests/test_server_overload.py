"""서버 혼잡(503 등)은 시도 횟수·청크 분할과 별개로 점점 길게 기다리고, 끝내 안 되면 원문이 아니라 번역 실패로 남긴다."""
import asyncio

import pytest
from google.genai import errors

from ai import AiTarget
from ai.models.base import AiResponse
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator as ct

SRC = "これは日本語の文章です。\n二行目の文章です。\n三行目です。\n"


class _RL:
    async def wait(self):
        pass


def _503():
    return errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE",
                                              "message": "This model is currently experiencing high demand."}})


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(config, "load_data", lambda: {})
    monkeypatch.setattr(config, "save_data", lambda d: None)
    monkeypatch.setattr(config, "USE_ADVANCED_CENSOR", False)
    config._reset_switch_state(AiTarget.GEMINI)
    config.set_api_keys(["g1"], 0)
    waits = []

    async def fake_sleep(seconds, check, check_i):
        waits.append(seconds)
        return True
    monkeypatch.setattr(ct, "_sleep_unless_stopped", fake_sleep)
    return waits


def _run(monkeypatch, replies):
    logs, sent = [], []
    replies = list(replies)

    async def fake_send(message, setting=None):
        sent.append(message)
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    res = asyncio.run(ct.translate_chunk_safe_async(
        SRC, "gemini-3.5-flash-lite", None, _RL(), max_retries=3,
        ai_target=AiTarget.GEMINI, log_callback=logs.append))
    return res, logs, sent


def test_overload_waits_with_backoff_without_using_attempts(env, monkeypatch):
    ok = "이것은 일본어 문장입니다.\n두 번째 줄 문장입니다.\n세 번째 줄입니다.\n"
    (text, _, ignore), logs, sent = _run(monkeypatch, [_503()] * 4 + [AiResponse(ok)])
    assert not ignore and text.strip() == ok.strip()
    assert env == [10.0, 20.0, 40.0, 80.0]                          # 10 → 20 → 40 → 80초
    assert all('[시도 1/3]' in l for l in logs if '서버 혼잡' in l)   # 시도 횟수를 쓰지 않는다
    assert not any('청크 분할 처리' in l or '원문 유지' in l for l in logs)


def test_overload_gives_up_as_failure_not_japanese(env, monkeypatch):
    with pytest.raises(ct.ServerOverloadError):
        _run(monkeypatch, [_503()] * (ct.OVERLOAD_MAX_RETRIES + 1))
    assert env[-1] == ct.OVERLOAD_MAX_WAIT                          # 대기는 최대 300초에서 멈춘다


def test_overload_classification():
    from ai.models.base import BaseAiModel

    class _M(BaseAiModel):
        async def send_text(self, message, setting=None):
            return AiResponse("")
    m = _M.__new__(_M)
    assert m.is_overload_error(_503())
    assert m.is_overload_error(RuntimeError("Error code: 529 - {'type': 'overloaded_error'}"))
    assert not m.is_overload_error(errors.ClientError(400, {"error": {"code": 400, "message": "bad", "status": "INVALID_ARGUMENT"}}))
    assert not m.is_overload_error(RuntimeError("429 RESOURCE_EXHAUSTED"))


def test_pipeline_marks_overload_chunk_failed(monkeypatch, tmp_path):
    """포기한 청크는 원문 대신 번역 실패 표시로 남는다 (다시 실행하면 그 청크만 재번역)."""
    import trans.trans_ai.pipeline as pipeline

    class _W:
        model_name = "fake"; rpm = 60; temperature = 0.1; br_start = 0; isno_x = True
        thinking_budget = None; ai_target = int(AiTarget.OLLAMA); max_concurrent = 1
        semaphore = None; rate_limiter = _RL()

    async def giving_up(chunk, **kw):
        raise ct.ServerOverloadError('서버 혼잡')
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", giving_up)
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "s", str(tmp_path)))
    result, _ = asyncio.run(pipeline.run_translation_batch(
        [pipeline.TranslationItem(1, SRC)], [_W()], "t", 5000, str(tmp_path / "o.json"), "t"))
    assert '[번역 실패: 1번째 청크]' in result and 'これは' not in result
    assert not (tmp_path / "1.txt").exists()


def _run_keys(monkeypatch, replies):
    """보낼 때마다 그때 쓰인 키를 기록한다."""
    keys_used, logs = [], []
    replies = list(replies)

    async def fake_send(message, setting=None):
        keys_used.append(config.get_active_key(AiTarget.GEMINI))
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    res = asyncio.run(ct.translate_chunk_safe_async(
        SRC, "gemini-3.5-flash-lite", None, _RL(), max_retries=3,
        ai_target=AiTarget.GEMINI, log_callback=logs.append))
    return res, logs, keys_used


OK = AiResponse("이것은 일본어 문장입니다.\n두 번째 줄 문장입니다.\n세 번째 줄입니다.\n")


def test_overload_switches_key_after_repeated_503(env, monkeypatch):
    """같은 청크가 503을 연달아 맞으면 대기는 그대로 하고, 다음에는 다른 키로 보낸다."""
    config.set_api_keys(["g1", "g2"], 0)
    (text, _, ignore), logs, keys_used = _run_keys(monkeypatch, [_503()] * 3 + [OK])
    assert not ignore and '세 번째' in text
    assert keys_used == ["g1", "g1", "g2", "g1"]                    # 503 두 번째부터 매번 다른 키로
    assert env == [10.0, 20.0, 40.0]                                # 대기 시간은 바뀌지 않는다
    assert any('[1]번 키로 바꿔서' in l for l in logs)
    assert config.is_key_usable(AiTarget.GEMINI, "g1")              # 503은 키를 막아 두지 않는다


def test_overload_single_key_does_not_switch(env, monkeypatch):
    (text, _, ignore), logs, keys_used = _run_keys(monkeypatch, [_503()] * 3 + [OK])
    assert not ignore and set(keys_used) == {"g1"}
    assert not any('키로 바꿔서' in l for l in logs)


def test_soft_overload_500_does_not_switch_key(env, monkeypatch):
    """500·504는 키 문제가 아니라 원문 크기 문제일 수 있어 키를 바꾸지 않는다."""
    config.set_api_keys(["g1", "g2"], 0)
    e500 = errors.ServerError(500, {"error": {"code": 500, "status": "INTERNAL", "message": "internal"}})
    (text, _, ignore), logs, keys_used = _run_keys(monkeypatch, [e500] * 2 + [OK])
    assert not ignore and set(keys_used) == {"g1"}


# ---------- 그 밖의 오류 대응 ----------
def _ko_for(message):
    body = message.split('\n', 1)[1]
    return AiResponse('\n'.join('번역된 한국어 문장입니다.' for l in body.splitlines() if l.strip()) + '\n')


def test_fatal_404_halts_after_one_request(env, monkeypatch):
    err = errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND",
                                             "message": "models/gemini-x is not found for API version v1beta"}})
    (text, _, ignore), logs, sent = _run(monkeypatch, [err])
    assert ignore and text is None and len(sent) == 1                 # 다시 보내거나 나누지 않는다
    assert any('재시도로 해결되지 않는 오류' in l for l in logs)


def test_connection_errors_are_bounded(env, monkeypatch):
    (text, _, ignore), logs, sent = _run(monkeypatch, [ConnectionResetError()] * (ct.CONN_MAX_RETRIES + 1))
    assert ignore and len(sent) == ct.CONN_MAX_RETRIES + 1
    assert env == [2.0, 4.0, 8.0, 16.0, 32.0]  # 짧은 끊김을 버티도록 두 배씩
    assert any('서버에 연결할 수 없습니다' in l and 'ConnectionResetError' in l for l in logs)


def test_rate_limit_waits_without_split(env, monkeypatch):
    async def no_switch(*a, **k):
        return False, 0, False, False
    monkeypatch.setattr(config, "switch_api_key_safe", no_switch)
    rl = errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "rate limit"}})
    ok = AiResponse("이것은 일본어 문장입니다.\n두 번째 줄 문장입니다.\n세 번째 줄입니다.\n")
    (text, _, ignore), logs, sent = _run(monkeypatch, [rl] * 4 + [ok])
    assert not ignore and '세 번째' in text and len(sent) == 5
    assert not any('청크 분할 처리' in l for l in logs)


def test_unknown_error_fails_instead_of_japanese(env, monkeypatch):
    with pytest.raises(ct.ChunkFailedError):
        _run(monkeypatch, [ValueError('weird')] * 30)


def test_too_long_splits_immediately(env, monkeypatch):
    sent = []
    too_long = errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                  "message": "The input token count exceeds the maximum number of tokens allowed"}})

    async def fake_send(message, setting=None):
        sent.append(message)
        if len(sent) == 1:
            raise too_long
        return _ko_for(message)
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    text, _, ignore = asyncio.run(ct.translate_chunk_safe_async(
        SRC, "gemini-3.5-flash-lite", None, _RL(), max_retries=3, ai_target=AiTarget.GEMINI))
    assert not ignore and len(sent) == 3 and 'これは' not in text   # 한 번 실패 → 곧바로 두 조각


def test_ollama_errors_classified():
    from ai.models.base import ProviderError
    from ai.models.ollama import OllamaModel
    m = OllamaModel.__new__(OllamaModel)
    assert m.is_fatal_error(ProviderError("서버 꺼짐", fatal=True))
    assert m.is_fatal_error(ProviderError("Ollama 오류 (404): model 'x' not found", status_code=404))
    assert m.is_busy_error(ProviderError("Ollama 오류 (503): busy", status_code=503))


def test_pipeline_retries_overload_chunk_after_queue(monkeypatch, tmp_path):
    """서버 혼잡으로 포기한 청크는 다른 청크를 다 번역한 뒤 한 번 더 보낸다 (2026-12-11 로그: 4개가 그대로 실패)."""
    import trans.trans_ai.pipeline as pipeline

    class _W:
        model_name = "fake"; rpm = 60; temperature = 0.1; br_start = 0; isno_x = True
        thinking_budget = None; ai_target = int(AiTarget.OLLAMA); max_concurrent = 1
        semaphore = None; rate_limiter = _RL()
    order = []

    async def flaky(chunk, **kw):
        order.append(kw.get("chunk_idx"))
        if kw.get("chunk_idx") == 1 and order.count(1) == 1:
            raise ct.ServerOverloadError('서버 혼잡')
        return "번역된 한국어 문장입니다.\n", 1, False
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", flaky)
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "s", str(tmp_path)))
    logs = []
    result, _ = asyncio.run(pipeline.run_translation_batch(
        [pipeline.TranslationItem(1, SRC), pipeline.TranslationItem(2, SRC)], [_W()], "t", 5000,
        str(tmp_path / "o.json"), "t", log_callback=logs.append))
    assert order == [1, 2, 1]                     # 청크 2를 먼저 끝내고 청크 1을 다시
    assert '번역 실패' not in result and (tmp_path / "1.txt").exists()
    assert any("한 번 더 번역합니다" in l for l in logs)

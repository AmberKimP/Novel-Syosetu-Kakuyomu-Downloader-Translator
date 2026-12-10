"""빈 응답의 이유를 로그에 남기고, 출력 한도(MAX_TOKENS)로 빈 응답은 검열이 아니라 재시도로 보낸다."""
import asyncio

import pytest
from google.genai import types

from ai import AiTarget
from ai.models.base import AiResponse
from ai.models.gemini import (
    GeminiMaxTokensError,
    empty_response_reason,
    to_ai_response,
)
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator


def _resp(block=None, finish=None, text=None, candidates=True):
    kw = {}
    if block is not None:
        kw["prompt_feedback"] = types.GenerateContentResponsePromptFeedback(block_reason=block)
    if candidates:
        content = types.Content(role="model", parts=[types.Part(text=text)]) if text else None
        kw["candidates"] = [types.Candidate(finish_reason=finish, content=content)]
    return types.GenerateContentResponse(**kw)


# ---- 이유 문구 ----
def test_reason_prompt_blocked():
    r = _resp(block=types.BlockedReason.PROHIBITED_CONTENT, candidates=False)
    assert empty_response_reason(r) == "입력 차단: PROHIBITED_CONTENT"


def test_reason_output_stopped():
    assert empty_response_reason(_resp(finish=types.FinishReason.SAFETY)) == "출력 중단: SAFETY"
    assert empty_response_reason(_resp(finish=types.FinishReason.RECITATION)) == "출력 중단: RECITATION"


def test_reason_unknown():
    assert empty_response_reason(_resp(candidates=False)) == "후보 없음 (이유 표시 없음)"
    assert empty_response_reason(_resp(finish=None)) == "이유 표시 없음"
    assert empty_response_reason(None) == "응답 없음"


# ---- AiResponse 변환 ----
def test_to_ai_response_text_has_no_reason():
    r = to_ai_response(_resp(finish=types.FinishReason.STOP, text="번역"))
    assert r.text == "번역" and r.reason == ""


def test_to_ai_response_blocked_keeps_reason():
    r = to_ai_response(_resp(block=types.BlockedReason.PROHIBITED_CONTENT, candidates=False))
    assert not r and r.reason == "입력 차단: PROHIBITED_CONTENT"


def test_to_ai_response_max_tokens_raises():
    with pytest.raises(GeminiMaxTokensError, match="MAX_TOKENS"):
        to_ai_response(_resp(finish=types.FinishReason.MAX_TOKENS))


def test_ai_response_reason_default_empty():
    assert AiResponse("x").reason == ""


# ---- 번역 루프 ----
class _RL:
    async def wait(self): pass


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setattr(config, "load_data", lambda: {})
    monkeypatch.setattr(config, "save_data", lambda d: None)
    monkeypatch.setattr(config, "USE_ADVANCED_CENSOR", False)
    config._reset_switch_state(AiTarget.GEMINI)
    config.set_api_keys(["g1", "g2"], 0)


def _run(monkeypatch, replies):
    """replies를 차례로 돌려주고(예외면 던지고), 다 쓰면 작업을 멈춘다. (로그, 보낸 메시지)를 돌려준다."""
    logs, sent = [], []
    replies = list(replies)

    async def fake_send(message, setting=None):
        sent.append(message)
        if not replies:
            raise config.ForceStopException()
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    try:
        # 한 줄짜리 청크는 나눌 수 없어 '원문 유지'로 정상 반환될 수도 있다
        asyncio.run(chunk_translator.translate_chunk_safe_async(
            "これは日本語の文章です。\n", "gemini-3.5-flash-lite", None, _RL(),
            max_retries=3, ai_target=AiTarget.GEMINI, log_callback=logs.append))
    except config.ForceStopException:
        pass
    return logs, sent


def test_chunk_logs_block_reason(gemini_keys, monkeypatch):
    logs, _ = _run(monkeypatch, [AiResponse("", reason="입력 차단: PROHIBITED_CONTENT")])
    hit = [l for l in logs if "기본 검열 실행" in l]
    assert hit and "(사유: 입력 차단: PROHIBITED_CONTENT)" in hit[0]


def test_chunk_logs_empty_after_censor(gemini_keys, monkeypatch):
    logs, _ = _run(monkeypatch, [
        AiResponse("", reason="입력 차단: PROHIBITED_CONTENT"),
        AiResponse("", reason="출력 중단: SAFETY"),
    ])
    # 짧은 청크(2줄 이하)는 더 나눌 수 없다: '청크 분할'이라고 쓰지 않는다
    assert any("검열 후에도 응답 비어있음 (사유: 출력 중단: SAFETY) -> 더 나눌 수 없음 (분할 한계)" in l for l in logs)


def test_chunk_without_reason_logs_as_before(gemini_keys, monkeypatch):
    logs, _ = _run(monkeypatch, [AiResponse("")])
    assert any(l.endswith("경고: API 응답 비어있음 -> 기본 검열 실행") for l in logs)


def _quota_error(quota_id, value="1000"):
    from google.genai import errors
    return errors.ClientError(429, {"error": {
        "code": 429, "message": "You exceeded your current quota.", "status": "RESOURCE_EXHAUSTED",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
                {"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                 "quotaId": quota_id, "quotaValue": value}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "1s"},
        ]}})


# ---- 한도 오류 원인 ----
def test_rate_limit_detail_gemini(gemini_keys):
    d = chunk_translator.rate_limit_detail(
        _quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier"), AiTarget.GEMINI, "g2")
    assert d == " ([1]번 키 / 한도: GenerateRequestsPerDayPerProjectPerModel-FreeTier = 1000)"


def test_rate_limit_detail_without_quota_id(gemini_keys):
    d = chunk_translator.rate_limit_detail(RuntimeError("429 too many\n requests"), AiTarget.GEMINI, "zz")
    assert d == " (오류: 429 too many requests)"
    long = chunk_translator.rate_limit_detail(RuntimeError("x" * 300), AiTarget.GEMINI, None)
    assert long.endswith("…)") and len(long) < 230


def test_chunk_logs_daily_quota_detail(gemini_keys, monkeypatch):
    logs, _ = _run(monkeypatch, [_quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier")])
    hit = [l for l in logs if "일일 할당량 소진" in l]
    assert hit and "([0]번 키 / 한도: GenerateRequestsPerDayPerProjectPerModel-FreeTier = 1000)" in hit[0]
    assert "[1]번 키로 재시도" in hit[0]


def test_chunk_logs_per_minute_detail(gemini_keys, monkeypatch):
    logs, _ = _run(monkeypatch, [_quota_error("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "15")])
    hit = [l for l in logs if "Rate Limit 감지" in l]
    assert hit and "([0]번 키 / 한도: GenerateRequestsPerMinutePerProjectPerModel-FreeTier = 15)" in hit[0]


def test_chunk_max_tokens_splits_without_resend_or_censor(gemini_keys, monkeypatch):
    # 출력 한도에서 잘리면 같은 크기로 다시 보내지(유료 요청 낭비) 않고 바로 나눈다.
    # 한 줄짜리 청크는 나눌 수 없으므로 원문(일본어)이 아니라 번역 실패로 끝난다.
    with pytest.raises(chunk_translator.ChunkFailedError):
        _run(monkeypatch, [GeminiMaxTokensError("출력 한도 MAX_TOKENS")])

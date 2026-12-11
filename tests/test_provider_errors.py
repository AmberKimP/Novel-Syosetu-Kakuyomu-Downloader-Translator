"""Gemini·Claude·Ollama가 실제로 내는 오류가 번역기에서 맞는 경로(중지·키 교체·대기·분할·검열)로 가는지 확인한다.

route()는 chunk_translator.translate_chunk_safe_async 의 오류 분기 순서를 그대로 따른다.
"""
import asyncio

import aiohttp
import anthropic
import httpx2
import pytest
import requests
from anthropic._error_classes import make_status_error
from google.genai import errors as gerr

from ai.models.base import ProviderError
from ai.models.claude import ClaudeBatchRequestError, ClaudeModel
from ai.models.gemini import GeminiModel
from ai.models.ollama import OllamaModel


def route(m, e, needs_key=True):
    if m.is_batch_unavailable_error(e):
        return "halt-batch"
    if m.is_billing_error(e):
        return "halt-billing"
    if needs_key and m.is_auth_error(e):
        return "auth-perm" if m.is_permanent_auth_error(e) else "auth-temp"
    if needs_key and m.is_rate_limit_error(e) and m.is_daily_quota_error(e):
        return "daily"
    if m.is_fatal_error(e):
        return "fatal"
    if m.is_too_long_error(e):
        return "split"
    if m.is_connection_error(e):
        return "conn"
    if m.is_rate_limit_error(e):
        return "rate"
    if m.is_overload_error(e):
        return "busy" if m.is_busy_error(e) else "overload"
    return "generic"


def ge(code, status, msg, details=None):
    body = {"error": {"code": code, "status": status, "message": msg}}
    if details:
        body["error"]["details"] = details
    return (gerr.ClientError if code < 500 else gerr.ServerError)(code, body)


def ce(code, etype, msg, headers=None, error_code=None):
    # SDK는 error.details.error_code 로 세부 예외 클래스(예: EnforcedSpendLimitReachedError)를 고른다
    body = {"type": "error", "error": {"type": etype, "message": msg}}
    if error_code:
        body["error"]["details"] = {"error_code": error_code}
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return make_status_error(f"Error code: {code} - {body}", body=body,
                             response=httpx2.Response(code, headers=headers or {}, request=req))


_QUOTA = "You exceeded your current quota, please check your plan and billing details."


@pytest.mark.parametrize("err, expected", [
    (ge(400, "INVALID_ARGUMENT", "API key not valid.", [{"reason": "API_KEY_INVALID"}]), "auth-perm"),
    (ge(403, "PERMISSION_DENIED", "Your API key was reported as leaked. Please use another API key."), "auth-perm"),
    (ge(403, "PERMISSION_DENIED", "Generative Language API has not been used in project 1 or it is disabled."), "auth-temp"),
    (ge(400, "FAILED_PRECONDITION", "User location is not supported for the API use."), "fatal"),
    (ge(404, "NOT_FOUND", "models/gemini-9 is not found for API version v1beta"), "fatal"),
    (ge(400, "INVALID_ARGUMENT", "The input token count (1200000) exceeds the maximum number of tokens allowed (1048576)."), "split"),
    (ge(429, "RESOURCE_EXHAUSTED", _QUOTA, [{"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}]), "rate"),
    (ge(429, "RESOURCE_EXHAUSTED", _QUOTA, [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]), "daily"),
    (ge(429, "RESOURCE_EXHAUSTED", _QUOTA + " Quota exceeded for metric: generate_content_free_tier_requests, limit: 0, model: gemini-2.5-pro"), "daily"),
    (ge(429, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted. Please go to AI Studio to manage your project and billing."), "halt-billing"),
    (ge(503, "UNAVAILABLE", "The model is overloaded. Please try again later."), "busy"),
    (ge(500, "INTERNAL", "An internal error has occurred."), "overload"),
    (httpx2.WriteTimeout("timed out"), "conn"),
    (httpx2.PoolTimeout("timed out"), "conn"),
    (httpx2.ReadError(""), "conn"),
    (aiohttp.ClientPayloadError("Response payload is not completed"), "conn"),
])
def test_gemini_errors(err, expected):
    assert route(GeminiModel(), err) == expected


@pytest.mark.parametrize("err, expected", [
    (ce(400, "invalid_request_error", "max_tokens: 64000 > 32000, which is the maximum allowed number of output tokens"), "fatal"),
    (ce(400, "invalid_request_error", "prompt is too long: 250000 tokens > 200000 maximum"), "split"),
    (ce(400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."), "halt-billing"),
    (ce(400, "invalid_request_error", "You have reached your specified API usage limits. You will regain access on 2027-01-01."), "halt-billing"),
    (ce(402, "payment_required", "Payment required."), "halt-billing"),
    (ce(402, "billing_error", "Linked org limit.", error_code="linked_organization_spend_limit_reached"), "halt-billing"),
    (ce(429, "rate_limit_error", "Enforced limit reached.", error_code="enforced_spend_limit_reached"), "halt-billing"),
    (ce(429, "rate_limit_error", "Contract limit reached.", error_code="contract_spend_limit_reached"), "halt-billing"),
    (ce(429, "rate_limit_error", "Ramp limit exceeded.", {"retry-after": "30"}, error_code="ramp_limit_exceeded"), "rate"),
    (ce(400, "invalid_request_error", "input length and `max_tokens` exceed context limit: 180000 + 64000 > 200000, decrease input length or `max_tokens` and try again"), "split"),
    (ce(200, "invalid_request_error", "Output blocked by content filtering policy"), "generic"),  # send_text가 검열 경로로 바꾼다
    (ce(429, "rate_limit_error", "rate limit", {"retry-after": "12"}), "rate"),
    (ce(401, "authentication_error", "invalid x-api-key"), "auth-perm"),
    (ce(403, "permission_error", "no permission"), "auth-temp"),
    (ce(404, "not_found_error", "model: claude-9"), "fatal"),
    (ce(413, "request_too_large", "Request exceeds the maximum allowed number of bytes."), "split"),
    (ce(529, "overloaded_error", "Overloaded"), "busy"),
    (ce(200, "overloaded_error", "Overloaded"), "busy"),  # 스트리밍 도중 error 이벤트
    (anthropic.APITimeoutError(request=httpx2.Request("POST", "https://x")), "conn"),
    (ClaudeBatchRequestError("invalid_request_error", "max_tokens: bad value"), "fatal"),  # 배치 재시도는 한 바퀴가 비싸다
    (ClaudeBatchRequestError("overloaded_error", "Overloaded"), "busy"),
])
def test_claude_errors(err, expected):
    assert route(ClaudeModel("k"), err) == expected


def test_claude_missing_key_is_fatal():
    with pytest.raises(ValueError) as ei:  # 기존 호출부의 ValueError 처리와 호환
        ClaudeModel("gemini-key").get_client(None)
    assert route(ClaudeModel("k"), ei.value) == "fatal"


class _Stream:
    def __init__(self, err):
        self.err = err

    async def __aenter__(self):
        raise self.err

    async def __aexit__(self, *a):
        return False


class _Client:
    def __init__(self, err):
        self.messages = self
        self.beta = self
        self.err = err

    def stream(self, **kw):
        return _Stream(self.err)


@pytest.mark.parametrize("err", [
    ce(400, "invalid_request_error", "Output blocked by content filtering policy"),
    ClaudeBatchRequestError("invalid_request_error", "Output blocked by content filtering policy"),
])
def test_claude_content_filter_goes_to_censor_path(err, monkeypatch):
    m = ClaudeModel("k")
    monkeypatch.setattr(m, "get_client", lambda key=None: _Client(err))
    res = asyncio.run(m.send_text("번역:\nテスト", {"api_key": "k", "model_name": "claude-opus-5-5"}))
    assert res.text == "" and "content filtering" in res.reason


class _Resp:
    def __init__(self, code=200, data=None):
        self.status_code, self._data = code, data or {}
        self.text = __import__("json").dumps(self._data, ensure_ascii=False) if data else ""

    def json(self):
        return self._data


def _ollama(monkeypatch, behavior):
    def fake_post(*a, **k):
        if isinstance(behavior, Exception):
            raise behavior
        return behavior
    monkeypatch.setattr(requests, "post", fake_post)
    m = OllamaModel()
    monkeypatch.setattr(m, "_get_base_url", lambda: "http://localhost:11434")
    with pytest.raises(Exception) as ei:
        asyncio.run(m.send_text("x", {"model_name": "gemma4:12b"}))
    return m, ei.value


def test_ollama_read_timeout_splits(monkeypatch):
    m, err = _ollama(monkeypatch, requests.exceptions.ReadTimeout("Read timed out. (read timeout=600)"))
    assert route(m, err, needs_key=False) == "split"


def test_ollama_length_truncation_splits(monkeypatch):
    m, err = _ollama(monkeypatch, _Resp(200, {"response": "잘린 번", "done_reason": "length"}))
    assert route(m, err, needs_key=False) == "split"


def test_ollama_connection_refused_halts(monkeypatch):
    m, err = _ollama(monkeypatch, requests.exceptions.ConnectionError(
        "HTTPConnectionPool(host='localhost', port=11434): Max retries exceeded (Caused by NewConnectionError("
        "'Failed to establish a new connection: [WinError 10061]'))"))
    assert route(m, err, needs_key=False) == "fatal"


def test_ollama_mid_generation_disconnect_retries(monkeypatch):
    m, err = _ollama(monkeypatch, requests.exceptions.ConnectionError(
        "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"))
    assert route(m, err, needs_key=False) == "conn"


@pytest.mark.parametrize("code, body, expected", [
    (404, '{"error":"model \\"x\\" not found, try pulling it first"}', "fatal"),
    (500, '{"error":"model requires more system memory (12 GiB) than is available"}', "fatal"),
    (503, '{"error":"server busy, please try again."}', "busy"),
])
def test_ollama_status_errors(code, body, expected):
    err = ProviderError(f"Ollama 오류 ({code}): {body}", status_code=code)
    assert route(OllamaModel(), err, needs_key=False) == expected


def test_gemini_batch_entry_grpc_codes():
    from ai.models.gemini import GeminiBatchRequestError
    g = GeminiModel()
    assert route(g, GeminiBatchRequestError("14", "The service is currently unavailable.")) == "busy"
    assert route(g, GeminiBatchRequestError("4", "Deadline expired.")) == "overload"
    assert route(g, GeminiBatchRequestError("7", "Permission denied.")) == "auth-temp"
    assert route(g, GeminiBatchRequestError("8", "Resource has been exhausted.")) == "rate"


def test_status_code_beats_429_digits_in_message():
    err = ge(503, "UNAVAILABLE", "overloaded (request id 429a-11)")
    assert route(GeminiModel(), err) == "busy"


def test_playground_selenium_timeout_is_not_a_connection_error():
    TimeoutException = type("TimeoutException", (Exception,), {"__module__": "selenium.common.exceptions"})
    assert not GeminiModel().is_connection_error(TimeoutException("AI Studio 응답 대기 시간 초과"))


class _Cand:
    def __init__(self, finish):
        self.finish_reason = finish
        self.finish_message = None


class _GResp:
    def __init__(self, text, finish):
        self.text, self.candidates, self.prompt_feedback = text, [_Cand(finish)], None


def test_gemini_partial_text_with_max_tokens_raises():
    from ai.models.gemini import GeminiMaxTokensError, to_ai_response
    with pytest.raises(GeminiMaxTokensError):
        to_ai_response(_GResp("잘린 번역", "MAX_TOKENS"))


def test_gemini_partial_text_blocked_goes_to_censor_path():
    from ai.models.gemini import to_ai_response
    res = to_ai_response(_GResp("일부만", "SAFETY"))
    assert res.text == "" and "SAFETY" in res.reason
    assert to_ai_response(_GResp("정상 번역", "STOP")).text == "정상 번역"


def test_claude_context_window_stop_raises(monkeypatch):
    class _Msg:
        stop_reason = "model_context_window_exceeded"
        content, model, usage = [], "claude-opus-5-5", None

    class _S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get_final_message(self): return _Msg()

    class _C:
        def __init__(self): self.messages = self.beta = self
        def stream(self, **kw): return _S()

    m = ClaudeModel("k")
    monkeypatch.setattr(m, "get_client", lambda key=None: _C())
    with pytest.raises(RuntimeError) as ei:
        asyncio.run(m.send_text("x", {"api_key": "k", "model_name": "claude-opus-5-5"}))
    assert route(m, ei.value) == "split"


def test_ollama_disables_thinking(monkeypatch):
    sent = []

    def fake_post(url, json=None, timeout=None):
        sent.append(dict(json))
        return _Resp(200, {"response": "번역", "done_reason": "stop"})
    monkeypatch.setattr(requests, "post", fake_post)
    m = OllamaModel()
    monkeypatch.setattr(m, "_get_base_url", lambda: "http://localhost:11434")
    r = asyncio.run(m.send_text("x", {"model_name": "qwen3.5:9b"}))
    assert r.text == "번역"
    assert sent[0]["think"] is False


def test_ollama_think_unsupported_retries_without_it(monkeypatch):
    sent = []

    def fake_post(url, json=None, timeout=None):
        sent.append(dict(json))
        if "think" in json:
            return _Resp(400, {"error": "think value \"false\" is not supported for this model"})
        return _Resp(200, {"response": "번역", "done_reason": "stop"})
    monkeypatch.setattr(requests, "post", fake_post)
    m = OllamaModel()
    monkeypatch.setattr(m, "_get_base_url", lambda: "http://localhost:11434")
    r = asyncio.run(m.send_text("x", {"model_name": "gpt-oss:20b"}))
    assert r.text == "번역"
    assert len(sent) == 2 and "think" not in sent[1]

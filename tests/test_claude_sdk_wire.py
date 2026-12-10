"""Real anthropic SDK + mocked HTTP transport: verifies the actual wire request."""
import sys, os, asyncio, json

import httpx2 as httpx
import anthropic
from ai.models.claude import ClaudeModel


def _sse(stop_reason="end_turn", text="안녕하세요"):
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                           "usage": {"output_tokens": 5}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()


def _run(model_name, thinking, stop="end_turn", status=200, headers=None):
    captured = []

    def handler(request: httpx.Request):
        captured.append(request)
        if status != 200:
            return httpx.Response(status, headers=headers or {},
                                  json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(stop))

    m = ClaudeModel("sk-ant-test")

    async def go():
        client = anthropic.AsyncAnthropic(
            api_key="sk-ant-test", max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx.MockTransport(handler)))
        m.get_client = lambda key=None: client
        return await m.send_text("번역:\n本文", {
            "model_name": model_name, "system_instruction": "SYS",
            "temperature": 0.5, "top_p": 0.8, "thinking_budget": thinking})

    return m, asyncio.run(go()), captured


def test_wire_opus_with_fallback_and_effort():
    _, res, cap = _run("claude-opus-5-5", "medium")
    assert res.text == "안녕하세요"
    body = json.loads(cap[0].content)
    assert cap[0].url.path == "/v1/messages"
    assert "server-side-fallback-2026-07-01" in cap[0].headers.get("anthropic-beta", "")
    assert body["fallbacks"] == "default"
    assert body["output_config"] == {"effort": "medium"}
    assert body["stream"] is True and body["system"] == "SYS"
    assert "temperature" not in body and "top_p" not in body


def test_wire_haiku_plain_endpoint():
    _, res, cap = _run("claude-haiku-5-5", "기본값")
    body = json.loads(cap[0].content)
    assert "anthropic-beta" not in cap[0].headers
    assert "fallbacks" not in body
    assert body["output_config"] == {"effort": "low"}
    assert res.text == "안녕하세요"


def test_wire_refusal_empty():
    _, res, _ = _run("claude-opus-5-5", "기본값", stop="refusal")
    assert res.text == ""


def test_wire_rate_limit_classified():
    m = ClaudeModel("k")
    try:
        _run("claude-opus-5-5", "기본값", status=429, headers={"retry-after": "3"})
        raise AssertionError("expected RateLimitError")
    except anthropic.RateLimitError as e:
        assert m.is_rate_limit_error(e)
        assert m.extract_retry_delay(e) == 4.0

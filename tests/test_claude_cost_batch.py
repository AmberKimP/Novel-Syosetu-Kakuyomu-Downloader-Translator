"""Claude 사용량 계측, 비용 상한, 배치 모드."""
import asyncio
import json

import httpx2 as httpx
import anthropic
import pytest

from ai import AiTarget, usage
from ai.models import claude as claude_mod
from ai.models.claude import ClaudeModel, ClaudeBatchRequestError
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator
from trans.trans_ai.model_worker import ModelWorker, apply_claude_batch_mode


# ---------- 비용 계산 ----------
def test_usage_cost_prices_and_batch_discount():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert usage.usage_cost("claude-opus-5-5", u) == pytest.approx(24.0)
    assert usage.usage_cost("claude-opus-5-5", u, batch=True) == pytest.approx(12.0)
    # 긴 접두어가 먼저: sonnet-5-5 와 sonnet-5 의 캐시 읽기 단가가 다르다
    cr = {"cache_read_input_tokens": 1_000_000}
    assert usage.usage_cost("claude-sonnet-5-5", cr) == pytest.approx(0.10)
    assert usage.usage_cost("claude-sonnet-5", cr) == pytest.approx(0.20)
    assert usage.usage_cost("claude-opus-5-5", dict(u, speed="fast")) == pytest.approx(48.0)


def test_parse_budget():
    assert config.parse_budget("20") == 20.0
    assert config.parse_budget("0 (무제한)") == 0.0
    assert config.parse_budget(" 7.5 ") == 7.5
    assert config.parse_budget("abc") == 20.0
    assert config.parse_budget(None) == 20.0


def _in_run(fn, **kw):
    """새 컨텍스트 안에서 계측기를 걸고 fn(run)을 실행한다(다른 테스트에 새지 않게)."""
    async def go():
        run = usage.start_run(**kw)
        return await fn(run)
    return asyncio.run(go())


def test_run_records_and_budget_states():
    async def body(run):
        assert run.budget_state() == "ok"
        run.reserve(12.0)
        assert run.budget_state() == "wait"      # 진행 중 요청이 끝나야 판단 가능
        run.release(12.0)
        usage.record("claude-opus-5-5", {"input_tokens": 0, "output_tokens": 500_000})  # $10
        assert run.requests == 1 and run.cost == pytest.approx(10.0)
        assert run.budget_state() == "exceeded"
        assert "$10.00" in run.cost_suffix() and "요청 1건" in run.summary()
        return True
    assert _in_run(body, budget_usd=10)


def test_no_budget_means_unlimited():
    async def body(run):
        usage.record("claude-opus-5-5", {"output_tokens": 10_000_000})
        return run.budget_state()
    assert _in_run(body, budget_usd=0) == "ok"


# ---------- 청크 번역: 상한 도달 시 요청하지 않음 ----------
class _RL:
    async def wait(self):
        pass


def test_chunk_translator_stops_at_budget(monkeypatch):
    calls = []

    async def fake_send(message, setting=None):
        calls.append(message)
        raise AssertionError("상한 도달 후에는 요청하면 안 된다")

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []

    async def body(run):
        usage.record("claude-opus-5-5", {"output_tokens": 1_000_000})  # $20 > $5
        return await chunk_translator.translate_chunk_safe_async(
            "これは日本語の文章です。\n", "claude-opus-5-5", None, _RL(),
            max_retries=3, ai_target=AiTarget.CLAUDE, log_callback=logs.append)

    res = _in_run(body, budget_usd=5)
    assert res == (None, 0, True) and calls == []
    assert any("비용 상한" in m for m in logs)


def _credit_error():
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "invalid_request_error",
            "message": "Your credit balance is too low to access the Anthropic API."}}
    return anthropic.BadRequestError("credit", response=httpx.Response(400, request=req, json=body), body=body)


def _claude_keys(monkeypatch, keys):
    saved = {}
    monkeypatch.setattr(config, "load_data", lambda: dict(saved))
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d))
    config._reset_switch_state(AiTarget.CLAUDE)
    config.set_target_keys(AiTarget.CLAUDE, keys, 0)


def test_credit_exhaustion_halts_whole_run(monkeypatch):
    _claude_keys(monkeypatch, ["c1"])  # 남은 키가 없으면 이 AI 전체를 멈춘다
    calls = []

    async def fake_send(message, setting=None):
        calls.append(message)
        raise _credit_error()

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []

    async def body(run):
        first = await chunk_translator.translate_chunk_safe_async(
            "これは日本語の文章です。\n", "claude-opus-5-5", None, _RL(),
            max_retries=3, ai_target=AiTarget.CLAUDE, log_callback=logs.append)
        second = await chunk_translator.translate_chunk_safe_async(
            "これも日本語です。\n", "claude-opus-5-5", None, _RL(),
            max_retries=3, ai_target=AiTarget.CLAUDE, log_callback=logs.append)
        return first, second, run.is_halted(AiTarget.CLAUDE) and not run.is_halted(AiTarget.GEMINI)

    first, second, state_ = _in_run(body)
    assert first == (None, 0, True) and second == (None, 0, True)
    assert len(calls) == 1  # 재시도·분할 없이 한 번에 멈추고, 다음 청크는 보내지도 않는다
    assert state_ is True  # Claude만 멈추고 다른 AI는 막지 않는다
    assert sum("크레딧" in m for m in logs) == 1


def test_credit_exhaustion_switches_to_next_key_first(monkeypatch):
    """결제는 키(조직·프로젝트)마다 따로다: 다른 키가 남아 있으면 그 키로 이어서 보낸다."""
    _claude_keys(monkeypatch, ["c1", "c2"])
    sent_keys = []

    class _R:
        text = "이것은 한국어 문장입니다."

    async def fake_send(message, setting=None):
        sent_keys.append(setting["api_key"])
        if setting["api_key"] == "c1":
            raise _credit_error()
        return _R()

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []

    async def body(run):
        res = await chunk_translator.translate_chunk_safe_async(
            "これは日本語の文章です。\n", "claude-opus-5-5", None, _RL(),
            max_retries=3, ai_target=AiTarget.CLAUDE, log_callback=logs.append)
        return res, run.is_halted(AiTarget.CLAUDE)

    (text, _, ignore), halted = _in_run(body)
    assert sent_keys == ["c1", "c2"] and not ignore and not halted
    assert not config.is_key_usable(AiTarget.CLAUDE, "c1")


def test_billing_error_classification():
    m = ClaudeModel()
    assert m.is_billing_error(_credit_error())
    assert not m.is_billing_error(RuntimeError("credit balance"))  # SDK 오류만
    assert not m.is_billing_error(ClaudeBatchRequestError("overloaded_error", "busy"))


def test_budget_gate_only_applies_to_capped_ai(monkeypatch):
    """Claude 비용 상한에 닿아도 Gemini 청크는 요청한다."""
    calls = []

    class _R:
        text = "이것은 한국어 문장입니다."

    async def fake_send(message, setting=None):
        calls.append(setting["ai_target"])
        return _R()

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)

    async def body(run):
        usage.record("claude-opus-5-5", {"output_tokens": 1_000_000})  # $20 > $5
        assert run.blocked(AiTarget.CLAUDE) and not run.blocked(AiTarget.GEMINI)
        return await chunk_translator.translate_chunk_safe_async(
            "これは日本語の文章です。\n", "gemini-3.5-flash-lite", None, _RL(),
            max_retries=3, ai_target=AiTarget.GEMINI)

    res = _in_run(body, budget_usd=5)
    assert res[0] and calls == [AiTarget.GEMINI]


class _PWorker:
    rpm = 60
    temperature = 0.1
    br_start = 0
    isno_x = True
    thinking_budget = None
    max_concurrent = 1
    semaphore = None
    rate_limiter = _RL()

    def __init__(self, model_name, target):
        self.model_name = model_name
        self.ai_target = int(target)


def _run_pipeline(monkeypatch, tmp_path, workers, n_items, fake_send):
    from trans.trans_ai import pipeline
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "safe", str(ai_dir)))
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    monkeypatch.setattr(config, "CLAUDE_BATCH", False)
    logs = []
    items = [pipeline.TranslationItem(i, f"これは{i}番目の日本語の文章です。\n") for i in range(1, n_items + 1)]
    asyncio.run(pipeline.run_translation_batch(
        items, workers, "작품", 5000, str(tmp_path / "out.json"), "작품", log_callback=logs.append))
    return ai_dir, logs


def test_pipeline_hands_chunks_to_other_ai_after_credit_exhaustion(monkeypatch, tmp_path):
    sent = []

    class _R:
        text = "이것은 한국어 번역 문장입니다."

    async def fake_send(message, setting=None):
        sent.append(int(setting["ai_target"]))
        if int(setting["ai_target"]) == int(AiTarget.CLAUDE):
            raise _credit_error()
        await asyncio.sleep(0)
        return _R()

    workers = [_PWorker("claude-opus-5-5", AiTarget.CLAUDE), _PWorker("local", AiTarget.OLLAMA)]
    ai_dir, logs = _run_pipeline(monkeypatch, tmp_path, workers, 4, fake_send)
    assert sorted(p.name for p in ai_dir.glob("*.txt") if not p.name.endswith("_error.txt")) == [
        "1.txt", "2.txt", "3.txt", "4.txt"], "\n".join(logs) + str(sent)
    assert sent.count(int(AiTarget.CLAUDE)) == 1  # Claude는 한 번 실패 후 더 요청하지 않음
    assert any("다른 AI가 이어서" in m for m in logs)


def test_gemini_takes_all_chunks_claude_grabbed_before_credit_ran_out(monkeypatch, tmp_path):
    """2026-12-09 13:02 실행 재현: Claude(동시 10)가 9개 청크를 모두 먼저 가져간 뒤 크레딧 소진.
    예전에는 Gemini(동시 4)가 한 건도 요청하지 못하고 끝났다."""
    sent = []

    class _R:
        text = "이것은 한국어 번역 문장입니다."

    async def fake_send(message, setting=None):
        t = int(setting["ai_target"])
        sent.append(t)
        await asyncio.sleep(0.01)  # 실제 네트워크처럼 응답 전에 양보
        if t == int(AiTarget.CLAUDE):
            raise _credit_error()
        return _R()

    c = _PWorker("claude-opus-5-5", AiTarget.CLAUDE)
    c.max_concurrent = 10
    g = _PWorker("gemini-3.5-flash-lite", AiTarget.GEMINI)
    g.max_concurrent = 4
    ai_dir, logs = _run_pipeline(monkeypatch, tmp_path, [c, g], 9, fake_send)
    done = sorted(int(p.stem) for p in ai_dir.glob("*.txt") if p.stem.isdigit())
    assert done == list(range(1, 10)), "\n".join(logs)
    assert sent.count(int(AiTarget.GEMINI)) == 9
    assert sum("크레딧" in m for m in logs) == 1


def test_pipeline_leftover_chunks_marked_incomplete_when_all_ai_blocked(monkeypatch, tmp_path):
    async def fake_send(message, setting=None):
        raise _credit_error()

    ai_dir, logs = _run_pipeline(monkeypatch, tmp_path, [_PWorker("claude-opus-5-5", AiTarget.CLAUDE)], 3, fake_send)
    assert not list(ai_dir.glob("[0-9].txt"))
    assert any("EPUB" in m or "요청하지 않았습니다" in m for m in logs)


# ---------- 배치 모드 워커 ----------
def test_apply_batch_mode_only_touches_claude_workers():
    c = ModelWorker("claude-opus-5-5", 15, 4, 0.1, ai_target=AiTarget.CLAUDE)
    g = ModelWorker("gemini-2.5-flash", 15, 4, 0.1, ai_target=AiTarget.GEMINI)
    changed = apply_claude_batch_mode([c, g], 150)
    assert changed == [c]
    assert c.max_concurrent == 150 and g.max_concurrent == 4
    asyncio.run(c.rate_limiter.wait())  # 대기 없이 바로 돌아온다


# ---------- 배치 API (실제 SDK + 모의 HTTP) ----------
def _batch_json(bid, status, n=2):
    return {
        "id": bid, "type": "message_batch", "processing_status": status,
        "request_counts": {"processing": 0 if status == "ended" else n, "succeeded": n if status == "ended" else 0,
                           "errored": 0, "canceled": 0, "expired": 0},
        "created_at": "2026-12-09T00:00:00Z", "expires_at": "2026-12-10T00:00:00Z",
        "ended_at": "2026-12-09T00:01:00Z" if status == "ended" else None,
        "archived_at": None, "cancel_initiated_at": None,
        "results_url": f"https://api.anthropic.com/v1/messages/batches/{bid}/results" if status == "ended" else None,
    }


def _message(text):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 2000}}


class _BatchServer:
    def __init__(self, end=True, errored=()):
        self.end, self.errored = end, set(errored)
        self.created, self.cancelled, self.requests = [], [], []

    def handler(self, request: httpx.Request):
        path = request.url.path
        self.requests.append((request.method, path))
        if request.method == "POST" and path == "/v1/messages/batches":
            body = json.loads(request.content)
            self.created.append(body)
            return httpx.Response(200, json=_batch_json("msgbatch_1", "in_progress", len(body["requests"])))
        if request.method == "POST" and path.endswith("/cancel"):
            self.cancelled.append(path)
            return httpx.Response(200, json=_batch_json("msgbatch_1", "canceling"))
        if request.method == "GET" and path.endswith("/results"):
            lines = []
            for req in self.created[-1]["requests"]:
                cid = req["custom_id"]
                if cid in self.errored:
                    result = {"type": "errored", "error": {"type": "error", "error": {
                        "type": "invalid_request_error", "message": "bad request"}}}
                else:
                    text = req["params"]["messages"][0]["content"].replace("번역:\n", "KO:")
                    result = {"type": "succeeded", "message": _message(text)}
                lines.append(json.dumps({"custom_id": cid, "result": result}))
            return httpx.Response(200, content=("\n".join(lines) + "\n").encode(),
                                  headers={"content-type": "application/x-jsonl"})
        if request.method == "GET" and path.startswith("/v1/messages/batches/"):
            return httpx.Response(200, json=_batch_json("msgbatch_1", "ended" if self.end else "in_progress"))
        return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": path}})


@pytest.fixture
def fast_batch(monkeypatch):
    monkeypatch.setattr(claude_mod._BatchCollector, "FLUSH_DELAY", 0.05)
    monkeypatch.setattr(claude_mod._BatchCollector, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(claude_mod._BatchCollector, "CHECK_INTERVAL", 0.01)


def _model_with(server):
    m = ClaudeModel("k")
    holder = {}

    def get_client(key=None):
        if "c" not in holder:
            holder["c"] = anthropic.AsyncAnthropic(
                api_key="sk-ant-test", max_retries=0,
                http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx.MockTransport(server.handler)))
        return holder["c"]

    m.get_client = get_client
    return m


_SETTING = {"model_name": "claude-opus-5-5", "api_key": "sk-ant-test", "system_instruction": "SYS",
            "thinking_budget": "기본값"}


def test_batch_mode_groups_requests_and_discounts_cost(fast_batch):
    server = _BatchServer()
    m = _model_with(server)

    async def body(run):
        res = await asyncio.gather(m.send_text("번역:\nA", dict(_SETTING)), m.send_text("번역:\nB", dict(_SETTING)))
        return run, [r.text for r in res]

    run, texts = _in_run(body, batch=True)
    assert texts == ["KO:A", "KO:B"]
    assert len(server.created) == 1 and len(server.created[0]["requests"]) == 2   # 한 배치로 묶임
    params = server.created[0]["requests"][0]["params"]
    assert "stream" not in params and "fallbacks" not in params
    assert params["output_config"] == {"effort": "low"} and params["system"] == "SYS"
    # (1000*$4 + 2000*$20)/1M = $0.044, 배치 50% -> $0.022 x 2건
    assert run.requests == 2 and run.cost == pytest.approx(0.044)
    assert run.reserved == pytest.approx(0.0)


def test_batch_errored_request_raises(fast_batch):
    server = _BatchServer(errored={"r1"})
    m = _model_with(server)

    async def body(run):
        return await m.send_text("번역:\nA", dict(_SETTING))

    with pytest.raises(ClaudeBatchRequestError) as ei:
        _in_run(body, batch=True)
    assert ei.value.error_type == "invalid_request_error"


def test_batch_cancelled_when_caller_stops(fast_batch):
    server = _BatchServer(end=False)   # 끝나지 않는 배치
    m = _model_with(server)

    async def body(run):
        task = asyncio.ensure_future(m.send_text("번역:\nA", dict(_SETTING)))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if server.created:
                break
        task.cancel()                   # 사용자 중지
        for _ in range(200):
            await asyncio.sleep(0.01)
            if server.cancelled:
                break
        return True

    _in_run(body, batch=True)
    assert server.cancelled == ["/v1/messages/batches/msgbatch_1/cancel"]


def test_realtime_mode_records_usage_without_discount():
    """배치가 아니면 기존 스트리밍 경로 + 정가 기록."""
    from tests.test_claude_sdk_wire import _sse

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    m = ClaudeModel("k")
    client = None

    async def body(run):
        nonlocal client
        client = anthropic.AsyncAnthropic(api_key="sk-ant-test", max_retries=0,
                                          http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx.MockTransport(handler)))
        m.get_client = lambda key=None: client
        await m.send_text("번역:\nA", dict(_SETTING))
        return run

    run = _in_run(body)
    # _sse: input 10, output 5 -> (10*4 + 5*20)/1M
    assert run.requests == 1 and run.cost == pytest.approx(140 / 1_000_000)


class _FlakyPollServer(_BatchServer):
    """상태 조회가 fail_polls번 503으로 실패한다(일시 오류)."""

    def __init__(self, fail_polls, **kw):
        super().__init__(**kw)
        self.fail_polls = fail_polls

    def handler(self, request: httpx.Request):
        path = request.url.path
        if (request.method == "GET" and path.startswith("/v1/messages/batches/")
                and not path.endswith("/results") and self.fail_polls > 0):
            self.fail_polls -= 1
            self.requests.append((request.method, path))
            return httpx.Response(503, json={"type": "error", "error": {"type": "api_error", "message": "unavailable"}})
        return super().handler(request)


def test_batch_poll_transient_error_keeps_same_batch(fast_batch, monkeypatch):
    """폴링 한 번 실패로 배치를 버리고 다시 제출하면 이중 청구된다: 같은 배치를 계속 기다린다."""
    monkeypatch.setattr(claude_mod, "BATCH_RETRY_BASE", 0.0)
    server = _FlakyPollServer(fail_polls=2)
    m = _model_with(server)

    async def body(run):
        return (await m.send_text("번역:\nA", dict(_SETTING))).text

    assert _in_run(body, batch=True) == "KO:A"
    assert len(server.created) == 1 and server.cancelled == []


def test_batch_cancelled_when_polling_gives_up(fast_batch, monkeypatch):
    """조회가 계속 실패해 포기할 때는 서버 쪽 배치를 취소한다(남겨 두면 끝까지 청구된다)."""
    monkeypatch.setattr(claude_mod, "BATCH_RETRY_BASE", 0.0)
    server = _FlakyPollServer(fail_polls=100, end=False)
    m = _model_with(server)

    async def body(run):
        return await m.send_text("번역:\nA", dict(_SETTING))

    with pytest.raises(anthropic.InternalServerError):
        _in_run(body, batch=True)
    assert server.cancelled == ["/v1/messages/batches/msgbatch_1/cancel"]


def test_no_batch_setting_sends_immediately_even_in_batch_run():
    """용어 충돌 판단처럼 짧은 요청은 배치 모드 실행 중에도 배치를 기다리지 않고 바로 보낸다."""
    from tests.test_claude_sdk_wire import _sse
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    m = ClaudeModel("k")

    async def body(run):
        client = anthropic.AsyncAnthropic(api_key="sk-ant-test", max_retries=0,
                                          http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx.MockTransport(handler)))
        m.get_client = lambda key=None: client
        await m.send_text("A", dict(_SETTING, no_batch=True))
        return run

    run = _in_run(body, batch=True)
    assert paths == ["/v1/messages"] and run.cost == pytest.approx(140 / 1_000_000)   # 정가: 배치 할인 없음

import asyncio
import datetime
import os

import pytest

from ai import AiTarget, usage


# ---------- Gemini 비용 ----------
def test_gemini_cost_counts_cache_and_thinking():
    u = {"prompt_token_count": 1_000_000, "cached_content_token_count": 400_000,
         "candidates_token_count": 500_000, "thoughts_token_count": 500_000}
    # 3.5-flash-lite: 입력 0.30 / 캐시 0.03 / 출력 2.50
    expected = 0.6 * 0.30 + 0.4 * 0.03 + 1.0 * 2.50
    assert usage.usage_cost("gemini-3.5-flash-lite", u) == pytest.approx(expected)
    # Vertex 경로 이름도 같은 단가
    assert usage.usage_cost("publishers/google/models/gemini-3.5-flash-lite", u) == pytest.approx(expected)


def test_gemini_long_context_and_unknown_and_2027():
    short = {"prompt_token_count": 100_000, "candidates_token_count": 0}
    long_ = {"prompt_token_count": 300_000, "candidates_token_count": 0}
    assert usage.usage_cost("gemini-3.1-pro-preview", short) == pytest.approx(0.1 * 2.00)
    assert usage.usage_cost("gemini-3.1-pro-preview", long_) == pytest.approx(0.3 * 4.00)
    # 2.5-flash-lite 는 2.5-flash 보다 긴 키가 먼저 매칭
    assert usage.gemini_rates("gemini-2.5-flash-lite")[0] == 0.10
    assert usage.gemini_rates("gemini-2.5-flash")[0] == 0.30
    # 표에 없는 모델은 가장 비싼 단가
    assert usage.gemini_rates("gemini-99-ultra") == usage.gemini_rates("gemini-4-carbon")
    # 3.8-flash 는 2027-01-01부터 두 배
    assert usage.gemini_rates("gemini-3.8-flash", today=datetime.date(2026, 12, 31))[0] == 0.75
    assert usage.gemini_rates("gemini-3.8-flash", today=datetime.date(2027, 1, 1))[0] == 1.50


def _in_run(fn, **kw):
    async def go():
        run = usage.start_run(**kw)
        return await fn(run)
    return asyncio.run(go())


def test_budget_includes_gemini_only_when_capped():
    g = {"prompt_token_count": 0, "candidates_token_count": 4_000_000}  # 3.5-flash-lite $10

    async def included(run):
        usage.record("gemini-3.5-flash-lite", g, target=AiTarget.GEMINI)
        return run.budget_state(), run.blocked(AiTarget.CLAUDE), run.blocked(AiTarget.OLLAMA)

    caps = {int(AiTarget.CLAUDE), int(AiTarget.GEMINI), int(AiTarget.VERTEX)}
    assert _in_run(included, budget_usd=10, capped_targets=caps) == ("exceeded", True, False)

    async def excluded(run):
        usage.record("gemini-3.5-flash-lite", g, target=AiTarget.GEMINI)
        return run.budget_state(), run.cost, run.blocked(AiTarget.GEMINI)

    state, cost, blocked = _in_run(excluded, budget_usd=10, capped_targets={int(AiTarget.CLAUDE)})
    assert state == "ok" and cost == pytest.approx(10.0) and blocked is False


def test_reserve_ignored_for_uncapped_ai():
    async def body(run):
        run.reserve(100.0, AiTarget.GEMINI)
        return run.budget_state()
    assert _in_run(body, budget_usd=10, capped_targets={int(AiTarget.CLAUDE)}) == "ok"


def test_gemini_model_records_usage(monkeypatch):
    from ai.models.gemini import GeminiModel

    class _Meta:
        prompt_token_count = 1000
        cached_content_token_count = 0
        candidates_token_count = 2000
        thoughts_token_count = 0
        tool_use_prompt_token_count = 0

    class _Resp:
        text = "번역"
        usage_metadata = _Meta()

    class _Models:
        async def generate_content(self, **kw):
            return _Resp()

    class _Client:
        class aio:
            models = _Models()

    m = GeminiModel()
    monkeypatch.setattr(m, "get_client", lambda key=None: _Client())

    async def body(run):
        await m.send_text("こんにちは", {"model_name": "gemini-3.5-flash-lite", "api_key": "k"})
        return run.requests, run.cost_by_target.get(int(AiTarget.GEMINI)), run.reserved

    n, cost, reserved = _in_run(body, budget_usd=10, capped_targets={int(AiTarget.GEMINI)})
    assert n == 1 and cost == pytest.approx((1000 * 0.30 + 2000 * 2.50) / 1e6) and reserved == 0


# ---------- 선택한 모델만 번역 ----------
def test_active_model_config_is_only_the_selected_one():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from UI.trans_view.model_panel import ModelPanel
    p = ModelPanel()
    p.selected_models = [
        {"ai_target": int(AiTarget.CLAUDE), "model": "claude-opus-5-5"},
        {"ai_target": int(AiTarget.GEMINI), "model": "gemini-3.5-flash-lite"},
    ]
    p.active_model_index = -1
    assert p.get_active_model_config() is None
    p.active_model_index = 1
    cfg = p.get_active_model_config()
    assert cfg["model"] == "gemini-3.5-flash-lite" and cfg["ai_target"] == int(AiTarget.GEMINI)
    assert len(p.get_model_configs()) == 2  # 저장용 목록은 그대로 전부

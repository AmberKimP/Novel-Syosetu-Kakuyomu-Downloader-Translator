"""토큰 낭비 줄이기: 앞뒤 구분자 떼기, 구분자 불일치 시 회차 경계 분할, 일본어 소량 허용,
검열 분할 깊이 제한, 프롬프트 순서, 추론 토큰 기록, 용어집 추출의 입력 차단 감지."""
import asyncio
import logging

import pytest

from ai import AiTarget
from ai import usage as ai_usage
from ai.models.base import AiResponse
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator
from trans.trans_ai.chunk_utils import peel_edge_delimiters, delimiter_split_index
from trans.trans_ai.validator import validate_translation_ratios
from trans.prom import SPLIT_PROMPT_RULE, NEW_TERMS_START, SYSTEM_PROMPT_NO_SPLIT
from glossary.glossary_text import _is_blocked_by_safety


class _RL:
    async def wait(self):
        pass


@pytest.fixture
def gemini_keys(monkeypatch):
    monkeypatch.setattr(config, "load_data", lambda: {})
    monkeypatch.setattr(config, "save_data", lambda d: None)
    monkeypatch.setattr(config, "USE_ADVANCED_CENSOR", False)
    monkeypatch.setattr(config, "CUSTOM_AI_PROMPT", "")
    monkeypatch.setattr(config, "MAX_SPLIT_DEPTH", 4)
    config._reset_switch_state(AiTarget.GEMINI)
    config.set_api_keys(["g1"], 0)


def _translate(chunk, logs=None):
    return asyncio.run(chunk_translator.translate_chunk_safe_async(
        chunk, "gemini-3.5-flash-lite", None, _RL(), max_retries=3,
        ai_target=AiTarget.GEMINI, log_callback=(logs.append if logs is not None else None)))


JP1 = "これは一話目の本文です。彼は走った。\n"
JP2 = "これは二話目の本文です。彼女は笑った。\n"
KO = "이것은 번역된 한국어 본문입니다 그는 달렸다"


# ---- 앞뒤 구분자 ----
def test_peel_edge_delimiters():
    head, core, tail = peel_edge_delimiters("+---+\n\n제목\n본문\n\n+---+\n")
    assert head == "+---+\n\n" and core == "제목\n본문\n" and tail == "\n+---+\n"
    # 구분자가 없으면 아무것도 떼지 않는다(빈 줄만 있어도 그대로)
    assert peel_edge_delimiters("\n본문\n\n") == ("", "\n본문\n\n", "")
    # 가운데 구분자는 남는다
    assert peel_edge_delimiters("+---+\nA\n+---+\nB\n") == ("+---+\n", "A\n+---+\nB\n", "")


def test_delimiter_split_index():
    lines = ["a\n", "b\n", "+---+\n", "c\n", "d\n", "e\n", "+---+\n", "f\n"]
    assert delimiter_split_index(lines) in (2, 6)
    assert delimiter_split_index(["+---+\n", "a\n"]) is None  # 맨 앞 줄은 나눌 자리가 아니다
    assert delimiter_split_index(["a\n", "b\n"]) is None


def test_leading_delimiter_not_sent_and_restored(gemini_keys, monkeypatch):
    sent, prompts = [], []

    async def fake_send(message, setting=None):
        sent.append(message)
        prompts.append(setting["system_instruction"])
        return AiResponse("제목\n" + KO)

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    text, n, ignore = _translate("+---+\n第一話\n" + JP1)
    assert not ignore and n == 3
    assert len(sent) == 1 and "+---+" not in sent[0]
    assert SPLIT_PROMPT_RULE not in prompts[0]  # 구분자가 없으니 구분자 규칙도 빠진다
    assert text == "+---+\n제목\n" + KO


def test_delimiter_mismatch_splits_at_episode_boundary(gemini_keys, monkeypatch):
    sent = []

    async def fake_send(message, setting=None):
        sent.append(message)
        if "+---+" in message:
            return AiResponse(KO + "\n" + KO)  # 가운데 구분자를 빠뜨린 응답
        return AiResponse(KO)

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []
    text, _, ignore = _translate("+---+\n" + JP1 * 3 + "+---+\n" + JP2 * 3, logs)
    assert not ignore
    # 같은 크기로 다시 보내지 않고, 바로 두 화로 나눠 각각 한 번씩 보낸다
    assert len(sent) == 3
    assert all("+---+" not in m for m in sent[1:])
    assert text.count("+---+") == 2
    assert any("회차 경계에서 분할" in l for l in logs)
    assert not any("-> 재시도" in l for l in logs)


# ---- 일본어 소량 허용 ----
def test_lenient_ratio_accepts_nearly_translated():
    src = "あ" * 2000
    ko = "가" * 984 + "あ" * 16  # 한글 98.4%, 일본어 1.6% (엄격 기준 <1.2% 초과)
    ok, jp, kr, _, max_jp, _ = validate_translation_ratios(src, ko, False)
    assert ok and jp > max_jp
    half = "가" * 600 + "あ" * 400
    assert not validate_translation_ratios(src, half, False)[0]
    mostly = "가" * 960 + "あ" * 40  # 일본어 4%: 허용 안 함
    assert not validate_translation_ratios(src, mostly, False)[0]


def test_lenient_success_logged_without_retry(gemini_keys, monkeypatch):
    calls = []

    async def fake_send(message, setting=None):
        calls.append(1)
        return AiResponse("가" * 984 + "あ" * 16)

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []
    text, _, ignore = _translate("あ" * 2000 + "\n", logs)
    assert not ignore and len(calls) == 1
    assert any("일본어가 조금 남았지만 허용" in l for l in logs)


# ---- 검열 분할 깊이 ----
def test_block_split_stops_at_block_depth(gemini_keys, monkeypatch):
    depths = []

    async def fake_send(message, setting=None):
        return AiResponse("", reason="입력 차단: PROHIBITED_CONTENT")

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []
    chunk = "".join(f"これは{i}行目の文章です。\n" for i in range(64))
    text, _, ignore = _translate(chunk, logs)
    assert not ignore and text  # 원문 유지로 끝난다
    split_depths = {int(l.split("] [")[1].split("]")[0].split("-")[0]) for l in logs if "청크 분할 처리" in l}
    assert any("] [1-a] " in l for l in logs) and any("] [1-b] " in l for l in logs)   # 형제 조각을 로그에서 구분한다
    # 분할 한계 단계에서는 '-> 청크 분할'이라고 쓰지 않는다
    assert not any(f"] [{chunk_translator.BLOCK_SPLIT_MAX_DEPTH}-" in l and l.endswith("-> 청크 분할") for l in logs)
    assert max(split_depths) == chunk_translator.BLOCK_SPLIT_MAX_DEPTH - 1
    assert any("차단 분할 한계" in l for l in logs)


# ---- 프롬프트 순서 ----
def test_prompt_static_parts_first(monkeypatch):
    monkeypatch.setattr(config, "CUSTOM_AI_PROMPT", "사용자지침")
    monkeypatch.setattr(config, "AUTO_NEW_TERMS", True)

    class _Collector:
        def snapshot(self):
            return {"アリス": "앨리스"}

    src = "アリスは笑った。\n+---+\n次の話。\n"
    p = chunk_translator._build_chunk_system_prompt(src, src, False, 0, False, {}, None, "", None, _Collector())
    assert p.startswith(SYSTEM_PROMPT_NO_SPLIT)
    order = [p.index("사용자지침"), p.index(SPLIT_PROMPT_RULE), p.index(NEW_TERMS_START), p.index("앨리스")]
    assert order == sorted(order)


# ---- 추론 토큰 기록 ----
def test_thoughts_tokens_logged(caplog):
    run = ai_usage.start_run()
    usage = {"prompt_token_count": 100, "candidates_token_count": 50, "thoughts_token_count": 30}
    with caplog.at_level(logging.INFO, logger="app.usage"):
        ai_usage.record("gemini-3.5-flash-lite", usage)
    assert "요청 model=" not in caplog.text  # 요청마다 줄을 남기지 않는다
    assert run.thoughts_tokens == 30 and "(추론 30)" in run.summary()


# ---- 용어집 추출: 입력 차단은 다시 보내지 않는다 ----
def test_glossary_detects_input_block():
    assert _is_blocked_by_safety(response=AiResponse("", reason="입력 차단: PROHIBITED_CONTENT"))
    assert _is_blocked_by_safety(response=AiResponse("", reason="출력 중단: SAFETY"))
    assert not _is_blocked_by_safety(response=AiResponse("", reason="이유 표시 없음"))
    assert not _is_blocked_by_safety(response=AiResponse("", reason="출력 중단: STOP"))


def test_extra_delimiter_in_single_episode_is_rejected(gemini_keys, monkeypatch):
    replies = [AiResponse("제목\n" + KO + "\n+---+\n" + KO), AiResponse("제목\n" + KO)]
    sent = []

    async def fake_send(message, setting=None):
        sent.append(message)
        return replies.pop(0)

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    text, _, ignore = _translate("+---+\n第一話\n" + JP1)
    assert not ignore and len(sent) == 2  # 구분자를 새로 만든 응답은 버리고 다시 받는다
    assert text.count("+---+") == 1


def test_kept_original_core_no_extra_blank_lines(gemini_keys, monkeypatch):
    text, _, _ = _translate("+---+\nabc def\n\n+---+\n")  # 일본어가 없어 번역 생략(원문 유지)
    assert text == "+---+\nabc def\n\n+---+"


def test_lenient_has_absolute_jp_char_cap():
    src = "あ" * 9000
    ko = "가" * 8750 + "あ" * 250  # 일본어 2.8%지만 250자: 문단째 빠졌을 수 있다
    assert not validate_translation_ratios(src, ko, False)[0]


def test_glossary_recitation_is_retried():
    assert not _is_blocked_by_safety(response=AiResponse("", reason="출력 중단: RECITATION"))

"""번역 로그 분석(2026-12-10) 후속 수정.

K: 분할 한계에서 원문을 성공처럼 돌려주지 않는다 / 원문이 남은 청크 파일은 다시 번역한다.
H/I: 화 캐시·JSON 복원 기준은 일본어 3% (get_japanese_ratio 는 0~100 백분율) / 저장하지 않은 이유를 구분한다.
A: 번역되지 않은 응답은 바로 나눈다 / 실패 응답을 로그에 남긴다 / 긴 청크는 남은 일본어 허용치를 늘린다.
그 밖: 일일 할당량 차단은 다음 리셋까지 / 서버 혼잡 대기는 이 AI 공용.
"""
import asyncio
import datetime as dt

import pytest

from ai import AiTarget
from ai.models.base import AiResponse
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator as ct
from trans.trans_ai import chunk_utils as cu
from trans.trans_ai import episode_cache as ec
from trans.trans_ai import pipeline
from trans.trans_ai.validator import validate_translation_ratios, lenient_max_jp_chars


class _RL:
    async def wait(self):
        pass


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(config, "load_data", lambda: {})
    monkeypatch.setattr(config, "save_data", lambda d: None)
    monkeypatch.setattr(config, "USE_ADVANCED_CENSOR", False)
    monkeypatch.setattr(config, "CUSTOM_AI_PROMPT", "")
    monkeypatch.setattr(config, "MAX_SPLIT_DEPTH", 4)
    config._reset_switch_state(AiTarget.GEMINI)
    config.set_api_keys(["g1"], 0)

    async def no_sleep(seconds, check, check_i):
        return True
    monkeypatch.setattr(ct, "_sleep_unless_stopped", no_sleep)


def _translate(monkeypatch, chunk, reply):
    """reply(보낸 원문) -> 응답 글. (결과, 로그, 보낸 원문 목록)."""
    logs, sent = [], []

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        sent.append(src)
        return AiResponse(reply(src))
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    res = asyncio.run(ct.translate_chunk_safe_async(
        chunk, "gemini-3.5-flash-lite", None, _RL(), max_retries=3,
        ai_target=AiTarget.GEMINI, log_callback=logs.append))
    return res, logs, sent


def _jp_lines(n, body="これは日本語の長い文章の行です。彼は静かに走り出した。"):
    return "".join(f"{body}{i}\n" for i in range(n))


def _ko_of(src):
    return "\n".join("이것은 번역된 한국어 문장입니다 그는 조용히 달려 나갔다" for _ in src.splitlines()) + "\n"


# ---- 공용 기준 3% ----
def test_shared_threshold_is_percent():
    ko = "가" * 990 + "あ" * 10          # 일본어 1%: 번역 검증이 통과시키는 수준
    assert not cu.too_much_japanese(ko)
    assert cu.too_much_japanese("가" * 950 + "あ" * 50)   # 5%
    assert cu.MAX_KEEP_JP_RATIO == 3.0


def test_classify_json_chunk_uses_3_percent():
    assert cu.classify_json_chunk("가" * 990 + "あ" * 10, 1, set()) == (False, None)
    text = "가" * 950 + "あ" * 50
    assert cu.classify_json_chunk(text, 1, set()) == (True, text)


# ---- 화 캐시 ----
def _wc(tmp_path):
    c = ec.WorkCache(str(tmp_path / "w"), False, "作品A")
    c.range = ec.parse_range("1 ~ 3")
    return c


def test_episode_cache_accepts_small_japanese_and_reports_reasons(tmp_path):
    c = _wc(tmp_path)
    (src, _, meta), = c.plan("第1話\n本文1です。\n", 5000)
    assert c.harvest_check(meta, "제1화\n" + "가" * 300 + "あ" * 3 + "\n") == ""   # 1%: 예전 기준(0.1%)이면 거부됐다
    assert c.has_all(meta)
    c2 = _wc(tmp_path / "b")
    (src, _, meta), = c2.plan("第1話\n本文1です。\n", 5000)
    assert "일본어" in c2.harvest_check(meta, src) and not c2.has_all(meta)


def test_episode_cache_boundary_reason(tmp_path):
    c = _wc(tmp_path)
    body = "".join(f"+---+\n第{n}話\n本文{n}です。\n" for n in (1, 2, 3)).split("+---+\n", 1)[1]
    (src, _, meta), = c.plan(body, 5000)
    why = c.harvest_check(meta, "제1화\n본문\n")
    assert why.startswith("화 경계가 원문과 다름") and "원문 3화" in why


def test_pipeline_harvest_logs_reason_and_skips_cached(tmp_path):
    c = _wc(tmp_path)
    (src, _, meta), = c.plan("第1話\n本文1です。\n", 5000)
    item = pipeline.TranslationItem(1, source_text=src, ep_meta=meta)
    logs = []
    pipeline._harvest(c, item, src, logs.append, None)
    assert logs and "화 캐시에 저장하지 않음: 일본어" in logs[0]
    ok = "제1화\n본문1입니다.\n"
    pipeline._harvest(c, item, ok, logs.append, None)
    assert len(logs) == 1 and c.has_all(meta)
    calls = []
    c.harvest_check = lambda m, t: calls.append(1) or ""
    pipeline._harvest(c, item, ok, logs.append, None, skip_cached=True)   # 이미 캐시에 있음: 다시 저장 안 함
    assert calls == []


# ---- K: 원문이 남은 청크 파일 ----
def test_stale_untranslated_chunk_file_is_retranslated():
    jp = _jp_lines(3)
    item = pipeline.TranslationItem(1, source_text=jp)
    logs = []
    assert pipeline._stale_untranslated(jp, item, "[1] ", logs.append, None)
    assert "다시 번역" in logs[0]
    assert not pipeline._stale_untranslated(_ko_of(jp), item, "", None, None)
    # 원문에도 일본어가 거의 없으면(번역 생략한 청크) 그대로 쓴다
    plain = pipeline.TranslationItem(2, source_text="abc 123\n")
    assert not pipeline._stale_untranslated("abc 123\n", plain, "", None, None)


def test_last_success_skips_untranslated(tmp_path):
    import json
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"0": "これは日本語のままです", "0-j": "原文", "1": "좋은 번역", "1-j": "原文2"}),
                 encoding="utf-8")
    assert cu.load_last_success(str(p)) == {2: ("原文2", "좋은 번역")}


# ---- K: 분할 한계 ----
def test_split_limit_raises_instead_of_keeping_japanese(env, monkeypatch):
    monkeypatch.setattr(config, "MAX_SPLIT_DEPTH", 1)
    with pytest.raises(ct.ChunkFailedError):
        _translate(monkeypatch, _jp_lines(8), lambda src: "Sorry, I cannot help with that.")


def test_split_limit_keeps_short_piece(env, monkeypatch):
    monkeypatch.setattr(config, "MAX_SPLIT_DEPTH", 0)
    (text, _, ignore), logs, _ = _translate(monkeypatch, "短い歌詞です。\n", lambda src: "Sorry.")
    assert not ignore and text.strip() == "短い歌詞です。"
    assert any("짧은 조각" in l for l in logs)


# ---- A: 번역되지 않은 응답 ----
def test_untranslated_reply_splits_immediately(env, monkeypatch):
    chunk = _jp_lines(8)

    def reply(src):
        return src if src == chunk else _ko_of(src)    # 통째로는 원문을 돌려주고, 나누면 번역한다
    (text, _, ignore), logs, sent = _translate(monkeypatch, chunk, reply)
    assert not ignore and not cu.too_much_japanese(text)
    assert sent.count(chunk) == 1                       # 같은 입력을 세 번 보내지 않는다
    assert any("번역되지 않은 응답이라 바로 청크 분할" in l for l in logs)
    assert any("[번역되지 않은 응답: 분할]" in l for l in logs)
    assert any("[응답 " in l and "자: \"これは" in l for l in logs)  # 실패 응답의 길이·앞부분


def test_partial_translation_still_retries(env, monkeypatch):
    chunk = _jp_lines(8)
    replies = iter([chunk[: len(chunk) // 2] + _ko_of(chunk)[: 60], _ko_of(chunk)])
    (text, _, _), logs, sent = _translate(monkeypatch, chunk, lambda src: next(replies))
    assert len(sent) == 2 and sent[0] == sent[1]        # 한글이 있는 부분 번역은 예전처럼 다시 요청
    assert any("-> 재시도" in l for l in logs)


def test_lenient_allowance_scales_with_length():
    assert lenient_max_jp_chars(1000) == 80
    assert lenient_max_jp_chars(10000) == 150
    src = "あ" * 10000
    reply = "가" * 9880 + "あ" * 120                    # 1.2%, 120자: 예전 80자 제한이면 다시 요청했다
    assert validate_translation_ratios(src, reply, False)[0]
    assert not validate_translation_ratios(src, "가" * 9750 + "あ" * 250, False)[0]


# ---- 일일 할당량 ----
def _ts(*a):
    return dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp()


def test_daily_quota_block_until_pacific_midnight():
    # 2026-12-10 20:00 UTC = 12:00 PST -> 다음 자정 08:00 UTC 까지 12시간(+1분)
    assert config.daily_quota_block_sec(_ts(2026, 12, 10, 20, 0)) == 12 * 3600 + 60
    # 서머타임(PDT, UTC-7): 2026-07-01 06:30 UTC = 6/30 23:30 PDT -> 30분 남음이라 최소 1시간
    assert config.daily_quota_block_sec(_ts(2026, 7, 1, 6, 30)) == config.DAILY_QUOTA_BLOCK_SEC
    assert config._us_pacific_offset_hours(dt.datetime(2026, 3, 8, 9, 59)) == -8
    assert config._us_pacific_offset_hours(dt.datetime(2026, 3, 8, 10, 0)) == -7
    assert config._us_pacific_offset_hours(dt.datetime(2026, 11, 1, 9, 0)) == -8


# ---- 서버 혼잡 공용 대기 ----
def test_overload_pause_is_shared_and_respected(env, monkeypatch):
    waits = []

    async def rec_sleep(seconds, check, check_i):
        waits.append(round(seconds))
        return True
    monkeypatch.setattr(ct, "_sleep_unless_stopped", rec_sleep)
    config.set_overload_pause(30, AiTarget.GEMINI)          # 다른 청크가 503 으로 걸어 둔 대기
    assert 29 < config.get_overload_pause_remaining(AiTarget.GEMINI) <= 30
    (text, _, _), _, _ = _translate(monkeypatch, _jp_lines(2), _ko_of)
    assert waits and 29 <= waits[0] <= 30 and text


def test_overload_pause_set_while_waiting_for_slot_is_respected(env, monkeypatch):
    """슬롯·속도 제한을 기다리는 사이 다른 청크가 503 대기를 걸면, 보내지 않고 기다렸다가 같은 시도로 보낸다."""
    waits, sent, logs = [], [], []

    async def rec_sleep(seconds, check, check_i):
        waits.append(round(seconds))
        return True
    monkeypatch.setattr(ct, "_sleep_unless_stopped", rec_sleep)

    class PausingRL:
        calls = 0

        async def wait(self):
            PausingRL.calls += 1
            if PausingRL.calls == 1:
                config.set_overload_pause(30, AiTarget.GEMINI)   # 기다리는 동안 다른 청크가 503을 맞음
            else:
                config._overload_until.clear()                    # 대기가 끝난 뒤

    async def fake_send(message, setting=None):
        sent.append(message)
        return AiResponse(_ko_of(message.split("\n", 1)[1]))
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    text, _, _ = asyncio.run(ct.translate_chunk_safe_async(
        _jp_lines(2), "gemini-3.5-flash-lite", None, PausingRL(), max_retries=3,
        ai_target=AiTarget.GEMINI, log_callback=logs.append))
    assert text and len(sent) == 1
    assert waits and 29 <= waits[0] <= 30
    assert not any("시도 2/3" in l for l in logs)

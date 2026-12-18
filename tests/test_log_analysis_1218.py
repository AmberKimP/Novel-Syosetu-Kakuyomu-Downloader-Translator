"""번역 로그 분석(2026-12-11, v1.1.18) 후속 수정.

1: 이름 판정이 뒤집혀 같은 청크를 여러 번 다시 번역하지 않는다 (한 번 정한 원어는 고정).
2: 한 글자·조각 원어는 용어집에 자동으로 넣지 않는다.
3: 번역문 없이 새 용어 블록만 온 응답을 로그에서 구분한다.
4: 세분화 검열이 켜져 있어도 입력 차단은 바로 나눈다.
5: 다시 받은 응답은 남은 일본어 글자 수를 더 너그럽게 본다.
8: 조사, 아이콘 버튼 클릭, 사용량 로그 분리, 용어집 추출 검열 반 나눔.
"""
import asyncio
import logging

import pytest

from ai import AiTarget
from ai.models.base import AiResponse
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator as ct
from trans.trans_ai import new_terms, term_conflicts
from trans.trans_ai.validator import validate_translation_ratios, lenient_max_jp_chars
from glossary import glossary_text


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


def _jp_lines(n, body="これは日本語の長い文章の行です。彼は静かに走り出した。"):
    return "".join(f"{body}{i}\n" for i in range(n))


def _ko_of(src):
    return "\n".join("이것은 번역된 한국어 문장입니다 그는 조용히 달려 나갔다" for _ in src.splitlines()) + "\n"


def _run(jp, fake_send, monkeypatch):
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []
    res = asyncio.run(ct.translate_chunk_safe_async(
        jp, "gemini-3.5-flash-lite", None, _RL(), max_retries=3, isno_x=False,
        ai_target=AiTarget.GEMINI, log_callback=logs.append))
    return res, logs


# ---- 1: 한 번 정한 이름은 다시 묻지 않는다 ----
@pytest.fixture
def col(monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "load_data", lambda: {"dictionary": dict(saved)})
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d.get("dictionary", {})))
    monkeypatch.setattr(config, "AUTO_NEW_TERMS", True)
    return new_terms.NewTermCollector("작품", dicts={})


def _judge(answer, calls):
    async def j(src, existing, proposed, ctx):
        calls.append((src, existing, proposed))
        return answer
    return j


def test_settled_name_is_not_flipped_back(col):
    src = "サニッシュは笑った。\n"
    col.offer([("サニッシュ", "사니슈")], src, chunk_key=1)
    col.offer([("サニッシュ", "사니쉬")], src, chunk_key=2)
    calls = []
    _, replaced = asyncio.run(term_conflicts.resolve(col, 2, "사니쉬는 웃었다.", src, _judge("proposed", calls)))
    assert replaced and col.current("サニッシュ") == "사니쉬"
    # 늦게 끝난 청크 3이 옛 이름을 보고해도 AI에게 다시 묻지 않고 정한 이름을 지킨다
    col.offer([("サニッシュ", "사니슈")], src, chunk_key=3)
    redo, replaced = asyncio.run(term_conflicts.resolve(col, 3, "사니슈는 웃었다.", src, _judge("proposed", calls)))
    assert redo and replaced == [] and len(calls) == 1 and col.current("サニッシュ") == "사니쉬"


def test_existing_win_also_settles(col):
    src = "サニッシュは笑った。\n"
    col.offer([("サニッシュ", "사니슈")], src, chunk_key=1)
    col.offer([("サニッシュ", "사니쉬")], src, chunk_key=2)
    calls = []
    asyncio.run(term_conflicts.resolve(col, 2, "사니쉬는 웃었다.", src, _judge("existing", calls)))
    col.offer([("サニッシュ", "사니쉬")], src, chunk_key=4)
    redo, _ = asyncio.run(term_conflicts.resolve(col, 4, "사니쉬는 웃었다.", src, _judge("proposed", calls)))
    assert redo and len(calls) == 1 and col.current("サニッシュ") == "사니슈"


# ---- 2: 한 글자·조각 원어 ----
@pytest.mark.parametrize("src", ["雪", "市", "ッド", "ーラ", "ャン"])
def test_fragment_and_single_char_sources_rejected(src):
    assert not glossary_text._is_valid_source_term(src)


@pytest.mark.parametrize("src", ["ラティアス", "南部", "レッド"])
def test_normal_sources_still_accepted(src):
    assert glossary_text._is_valid_source_term(src)


def test_new_terms_filter_drops_fragments():
    text = "レッドとラティアスは雪の中を歩いた。\n"
    got = new_terms.filter_new_terms([("ッド", "드"), ("雪", "유키"), ("ラティアス", "라티아스")], text, {})
    assert got == {"ラティアス": "라티아스"}


def test_warns_about_short_keys_in_user_glossary():
    from trans.trans_ai import pipeline
    logs = []
    pipeline._warn_short_glossary_keys({"雪": "유키", "ラティアス": "라티아스"}, logs.append)
    assert len(logs) == 1 and "雪→유키" in logs[0] and "1개" in logs[0]
    logs.clear()
    pipeline._warn_short_glossary_keys({"ラティアス": "라티아스"}, logs.append)
    assert logs == []


# ---- 3: 새 용어 블록만 온 응답 ----
def test_terms_only_reply_is_named_in_log(env, monkeypatch):
    jp = _jp_lines(8)
    calls = []

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        calls.append(src)
        if len(calls) == 1:
            return AiResponse("<<<NEW_TERMS>>>\nアリス => 앨리스 | 인물\n<<<END_TERMS>>>")
        return AiResponse(_ko_of(src))
    (text, _n, ignored), logs = _run(jp, fake_send, monkeypatch)
    assert text and not ignored
    assert any("번역문 없이 새 용어 블록만 옴" in l for l in logs)
    assert not any("[응답 0자" in l for l in logs)


# ---- 4: 세분화 검열이 켜져 있어도 입력 차단은 바로 나눈다 ----
def test_input_block_splits_before_advanced_censor(env, monkeypatch):
    monkeypatch.setattr(config, "USE_ADVANCED_CENSOR", True)
    jp = _jp_lines(8)
    calls = []

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        calls.append(src)
        if len(calls) == 1:
            return AiResponse("", reason="입력 차단: PROHIBITED_CONTENT")
        return AiResponse(_ko_of(src))
    (text, _n, ignored), logs = _run(jp, fake_send, monkeypatch)
    assert text and not ignored
    assert not any("세분화 검열 모드 진입" in l for l in logs)
    assert any("바로 청크 분할" in l for l in logs)
    assert len(calls) == 3


# ---- 5: 다시 받은 응답의 일본어 글자 수 ----
def test_retry_doubles_jp_char_cap():
    assert lenient_max_jp_chars(7000) == 105
    assert lenient_max_jp_chars(7000, retry=True) == 210
    src = "あ" * 7000
    reply = "가" * 9850 + "あ" * 150     # 한글 98.5%, 일본어 1.5%, 150자 (상한 105자 초과)
    assert not validate_translation_ratios(src, reply, False)[0]
    assert validate_translation_ratios(src, reply, False, retry=True)[0]
    # 문단째 빠진 응답은 다시 받아도 받지 않는다
    assert not validate_translation_ratios(src, "가" * 9700 + "あ" * 300, False, retry=True)[0]


# ---- 8: 조사 ----
@pytest.mark.parametrize("word,pair,expected", [
    ("벨살테일", "이/가", "이"), ("사니쉬", "이/가", "가"),
    ("91", "을/를", "을"), ("132", "을/를", "를"), ("130", "을/를", "을"),
    ("카렐렌", "으로/로", "으로"), ("오이치", "으로/로", "로"), ("미하일", "으로/로", "로"),
    ("ABC", "을/를", "을(를)"),
])
def test_josa(word, pair, expected):
    assert term_conflicts.josa(word, pair) == expected


# ---- 8: 용어집 추출 검열은 반으로 나눠 한 번 더 ----
def test_split_in_half_on_line_boundary():
    text = "".join(f"これは{i}番目の行です。" * 5 + "\n" for i in range(30))
    a, b = glossary_text._split_in_half(text)
    assert a + b == text and a.endswith("\n") and abs(len(a) - len(b)) < 200
    assert glossary_text._split_in_half("短い\n文") is None


def test_glossary_censored_chunk_retries_halves(monkeypatch):
    text = "".join(f"アルベルトは{i}番目の道を歩いた。" * 4 + "\n" for i in range(40))
    sent = []

    async def fake_once(chunk_text, chunk_idx, total_chunks, rate_limiter, log_callback=None, model=None,
                        ai_target=None, session_id=None, check=None, chunk_callback=None, concurrency=1):
        sent.append(str(chunk_idx))
        if str(chunk_idx) == "1":
            return False, None, True            # 통째로는 검열
        if str(chunk_idx) == "1a":
            return True, {"アルベルト": ("알베르트", "이름")}, False
        return False, None, True                # 1b 는 또 검열

    monkeypatch.setattr(glossary_text, "_call_chunk_api_once", fake_once)
    monkeypatch.setattr(glossary_text, "_get_route", lambda m, t: (None, t, m))
    logs = []
    out = asyncio.run(glossary_text._extract_glossary_body(
        text, 100, len(text) + 10, log_callback=logs.append, model="m", RPM=1000, ai_target=AiTarget.GEMINI))
    assert sent == ["1", "1a", "1b"]
    assert out.get("アルベルト") == "알베르트"



# ---- 리뷰 후속: 동시에 판정한 두 청크 ----
def test_concurrent_judges_redo_the_loser(col):
    src = "サニッシュは笑った。\n"
    col.offer([("サニッシュ", "사니슈")], src, chunk_key=1)
    col.offer([("サニッシュ", "사니쉬")], src, chunk_key=2)
    col.offer([("サニッシュ", "사니시")], src, chunk_key=3)
    gate = asyncio.Event()

    async def slow_proposed(s, existing, proposed, ctx):
        await gate.wait()
        return "proposed"

    async def fast_existing(s, existing, proposed, ctx):
        return "existing"

    async def both():
        t3 = asyncio.create_task(term_conflicts.resolve(col, 3, "사니시는 웃었다.", src, slow_proposed))
        await asyncio.sleep(0)
        r2 = await term_conflicts.resolve(col, 2, "사니쉬는 웃었다.", src, fast_existing)
        gate.set()
        return r2, await t3
    (redo2, _), (redo3, replaced3) = asyncio.run(both())
    assert redo2 and redo3 and replaced3 == [] and col.current("サニッシュ") == "사니슈"


def test_terms_only_reply_retries_once_before_split(env, monkeypatch):
    jp = _jp_lines(8)
    calls = []

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        calls.append(src)
        if len(calls) == 1:
            return AiResponse("<<<NEW_TERMS>>>\nアリス => 앨리스 | 인물\n<<<END_TERMS>>>")
        return AiResponse(_ko_of(src))
    (text, _n, ignored), logs = _run(jp, fake_send, monkeypatch)
    assert text and not ignored and len(calls) == 2 and calls[1] == calls[0]   # 같은 크기로 한 번 더


def test_terms_only_retry_drops_new_terms_rule(env, monkeypatch):
    """새 용어 블록만 온 뒤에는 새 용어 규칙을 빼고 다시 보낸다 (2026-12-17 로그: 같은 요청은 17번 중 12번 또 블록만 옴)."""
    monkeypatch.setattr(config, "AUTO_NEW_TERMS", True)
    collector = new_terms.NewTermCollector("작품", dicts={})
    jp = _jp_lines(8)
    prompts = []

    async def fake_send(message, setting=None):
        prompts.append(setting["system_instruction"])
        if len(prompts) == 1:
            return AiResponse("<<<NEW_TERMS>>>\nアリス => 앨리스 | 인물\n<<<END_TERMS>>>")
        return AiResponse(_ko_of(message.split("\n", 1)[1]))
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    logs = []
    text, _n, ignored = asyncio.run(ct.translate_chunk_safe_async(
        jp, "gemini-3.5-flash-lite", None, _RL(), max_retries=3, isno_x=False,
        ai_target=AiTarget.GEMINI, log_callback=logs.append, term_collector=collector))
    assert text and not ignored and len(prompts) == 2
    assert ct.NEW_TERMS_PROMPT_RULE in prompts[0]
    assert ct.NEW_TERMS_PROMPT_RULE not in prompts[1]
    assert any("새 용어 요청을 빼고 재시도" in l for l in logs)


def test_glossary_halves_no_key_is_not_an_exception(monkeypatch):
    text = "".join(f"アルベルトは{i}番目の道を歩いた。" * 4 + "\n" for i in range(40))

    async def fake_once(chunk_text, chunk_idx, total_chunks, rate_limiter, log_callback=None, model=None,
                        ai_target=None, session_id=None, check=None, chunk_callback=None, concurrency=1):
        if str(chunk_idx) == "1":
            return False, None, True
        raise glossary_text._NoUsableKey()

    monkeypatch.setattr(glossary_text, "_call_chunk_api_once", fake_once)
    monkeypatch.setattr(glossary_text, "_get_route", lambda m, t: (None, t, m))
    out = asyncio.run(glossary_text._extract_glossary_body(
        text, 100, len(text) + 10, model="m", RPM=1000, ai_target=AiTarget.GEMINI))
    assert out == {}


# ==== 로그 분석 2 (18:27 이후) ====
def test_part_name_mismatch_rejected():
    text = "川崎大志と大志が来た。\n"
    rej = []
    got = new_terms.filter_new_terms([("大志", "다이시")], text, {"川崎大志": "카와사키 타이시"}, rejected=rej)
    assert got == {} and rej and rej[0][2] == "川崎大志"
    assert new_terms.filter_new_terms([("大志", "타이시")], text, {"川崎大志": "카와사키 타이시"}) == {"大志": "타이시"}
    # 한 글자 키는 다른 용어를 막지 않는다
    assert new_terms.filter_new_terms([("市場", "시장")], "市場へ行く。\n", {"市": "오이치"}) == {"市場": "시장"}


def test_near_done_reply_accepted():
    src = "あ" * 600
    reply = "가" * 300 + "abc" * 10 + "あ" * 24     # 영문이 섞여 한글 95% 미만, 일본어 24자
    assert validate_translation_ratios(src, reply, False)[0]
    assert not validate_translation_ratios(src, "가" * 100 + "あ" * 31, False)[0]


def test_token_repeat_is_not_overload():
    from ai.models.base import BaseAiModel

    class _M(BaseAiModel):
        async def send_text(self, message, setting=None):
            pass
    m = _M.__new__(_M)
    assert not m.is_overload_error(Exception('Ollama 오류 (500): {"error":"prediction aborted, token repeat limit reached"}'))
    assert m.is_overload_error(Exception("503 UNAVAILABLE high demand"))


def test_ollama_fallback_keeps_best_reply(env, monkeypatch):
    monkeypatch.setattr(ct, "_ollama_fallback_model", lambda t: "qwen")
    jp = "これは日本語の長い文章です。" * 10 + "\n"   # 한 줄: 더 나눌 수 없다, 일본어 80자 초과
    seen = []

    async def fake_send(message, setting=None):
        target = int(setting.get("ai_target")) if setting else -1
        seen.append(target)
        if target != int(AiTarget.OLLAMA):
            return AiResponse("", reason="입력 차단: PROHIBITED_CONTENT")
        return AiResponse("가" * 400 + "あ" * 40)   # 한글 약 91%, 일본어 40자: 조건 미달
    (text, _n, ignored), logs = _run(jp, fake_send, monkeypatch)
    assert int(AiTarget.OLLAMA) in seen
    assert text and not ignored and text.startswith("가")
    assert any("일본어 검사로 고치세요" in l for l in logs)


def test_fix_names_skips_when_more_hits_than_source():
    from trans.trans_ai import term_conflicts as tc
    logs = []
    # 원문에 愛가 1번인데 번역문의 '아이'는 2곳 (하나는 일반 단어 '아이'): 바꾸지 않고 알린다
    out = tc.fix_names("아이가 울었다. 아이는 웃었다.", [("愛", "아이", "아이리")], source="愛は笑った。", log=logs.append)
    assert out == "아이가 울었다. 아이는 웃었다." and logs
    assert tc.fix_names("아이는 웃었다.", [("愛", "아이", "아이리")], source="愛は笑った。") == "아이리는 웃었다."


def test_near_done_needs_korean_reply():
    src = "彼は言った。" * 20
    assert not validate_translation_ratios(src, "He said that he would go there every day and night. 철수", False)[0]

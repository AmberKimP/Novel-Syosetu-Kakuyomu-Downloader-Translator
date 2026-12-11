"""검열 차단 청크: 분할 중 성공한 조각을 남겨 다음 실행은 막힌 조각만 다시 요청한다 / 연속 차단은 수동 확인을 권한다.
로그 추적: 서버 혼잡 오류는 짧게, 화 캐시 로그에는 전체 번호도.
"""
import asyncio
import os

import pytest

from ai import AiTarget
from ai.models.base import AiResponse
import trans.trans_ai.config as config
import trans.trans_ai.pipeline as pipeline
from trans.trans_ai import chunk_translator as ct
from trans.trans_ai import chunk_utils as cu

BLOCK = "ブロック行"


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


def _chunk(n=16, blocked=(5,)):
    # 줄마다 일본어 70자 이상: 분할 한계의 두 줄 조각도 '짧은 조각 원문 유지'(80자 이하)에 걸리지 않는다
    body = "これは日本語の長い文章の行です。彼は静かに走り出した。そして遠くの空を見上げた。" * 2
    return "".join(f"{body}{BLOCK if i in blocked else ''}{i}\n" for i in range(n))


def _run(monkeypatch, chunk, piece_dir, blocked=True):
    logs, sent = [], []

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        sent.append(src)
        if blocked and BLOCK in message:
            return AiResponse("")          # 검열 차단(빈 응답)
        return AiResponse("\n".join("이것은 번역된 한국어 문장입니다 그는 조용히 달려 나갔다" for _ in src.splitlines()) + "\n")
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    try:
        res = asyncio.run(ct.translate_chunk_safe_async(
            chunk, "gemini-3.5-flash-lite", None, _RL(), max_retries=1,
            ai_target=AiTarget.GEMINI, log_callback=logs.append, piece_dir=piece_dir))
        return res, None, logs, sent
    except ct.ChunkFailedError as e:
        return None, e, logs, sent


def test_blocked_piece_keeps_siblings_and_next_run_sends_only_blocked(env, monkeypatch, tmp_path):
    pdir = str(tmp_path / "pieces")
    chunk = _chunk()
    _, err, logs, sent1 = _run(monkeypatch, chunk, pdir)
    assert isinstance(err, ct.CensorBlockedError)
    files = os.listdir(pdir)
    assert any(f.endswith(".txt") for f in files) and any(f.endswith(".split") for f in files)

    # 다음 실행: 통째로 보내지 않고 같은 자리에서 나눠, 막혔던 조각이 든 원문만 다시 요청한다
    _, err, logs, sent2 = _run(monkeypatch, chunk, pdir)
    assert isinstance(err, ct.CensorBlockedError)
    assert sent2 and all(BLOCK in s for s in sent2)
    assert len(sent2) < len(sent1)
    assert any("지난 실행에서 번역해 둔 조각 사용" in l for l in logs)
    assert any("같은 자리 분할" in l for l in logs)

    # 차단이 풀리면 저장해 둔 조각과 합쳐 청크 전체가 완성된다
    res, err, logs, sent3 = _run(monkeypatch, chunk, pdir, blocked=False)
    assert err is None
    text, n_lines, ignore = res
    assert not ignore and n_lines == 16
    assert len([l for l in text.splitlines() if l.strip()]) == 16
    assert "これは" not in text
    assert all(BLOCK in s for s in sent3)


def test_without_piece_dir_nothing_is_saved(env, monkeypatch, tmp_path):
    _, err, _, _ = _run(monkeypatch, _chunk(), None)
    assert isinstance(err, ct.CensorBlockedError)
    assert not os.listdir(tmp_path)


def test_failed_reasons_count_streaks_and_cleanup(tmp_path):
    d = str(tmp_path)
    os.makedirs(cu.pieces_dir_of(d))
    for n in (1, 2, 3):
        state = cu.update_failed(d, {2: "src2"}, set(), {2: cu.REASON_CENSOR})
        assert state[2] == (cu.REASON_CENSOR, n)
    state = cu.update_failed(d, {2: "src2"}, set(), {2: cu.REASON_OVERLOAD})   # 서버 혼잡은 검열 연속 횟수를 지우지 않는다
    assert state[2] == (cu.REASON_CENSOR, 3)
    state = cu.update_failed(d, {2: "src2"}, set(), {2: cu.REASON_OTHER})      # 다른 사유로 바뀌면 처음부터
    assert state[2] == (cu.REASON_OTHER, 1)
    state = cu.update_failed(d, {2: "바뀐 원문"}, set(), {2: cu.REASON_OVERLOAD})  # 원문이 바뀌어도 처음부터
    assert state[2] == (cu.REASON_OVERLOAD, 1)
    assert cu.load_failed_reasons(d) == {2: (cu.REASON_OVERLOAD, 1)}
    cu.update_failed(d, {}, {2})
    assert cu.load_failed(d) == {} and cu.load_failed_reasons(d) == {}
    assert not os.path.exists(cu.pieces_dir_of(d))     # 실패가 남지 않으면 조각 저장소도 지운다


class _W:
    model_name = "fake"; rpm = 60; temperature = 0.1; br_start = 0; isno_x = True
    thinking_budget = None; ai_target = int(AiTarget.OLLAMA); max_concurrent = 1
    semaphore = None; rate_limiter = _RL()


def test_pipeline_records_reason_and_warns_after_streak(monkeypatch, tmp_path):
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "s", str(ai_dir)))
    got = {}

    async def fake_translate(chunk, **kw):
        got["piece_dir"] = kw.get("piece_dir")
        raise ct.CensorBlockedError("나눠도 검열 차단")
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", fake_translate)

    def run():
        logs = []
        asyncio.run(pipeline.run_translation_batch(
            [pipeline.TranslationItem(1, "一つ目の文章です。\n", check_disk_cache=True)], [_W()], "t", 5000,
            str(tmp_path / "save.json"), "t", log_callback=logs.append))
        return logs

    logs = run()
    assert got["piece_dir"] == cu.pieces_dir_of(str(ai_dir), 1)
    assert any("[사유: 검열 차단 1개]" in l for l in logs)
    assert not any("연속 실패" in l for l in logs)
    run()
    logs = run()
    assert cu.load_failed_reasons(str(ai_dir)) == {1: (cu.REASON_CENSOR, 3)}
    assert any(f"검열 차단으로 {cu.CENSOR_MANUAL_STREAK}번 이상 연속 실패" in l for l in logs)


def test_short_err_keeps_code_and_message():
    e = Exception("503 UNAVAILABLE. {'error': {'code': 503, 'message': 'The model is overloaded. Please try again later.', "
                  "'status': 'UNAVAILABLE', 'details': [" + "x" * 500 + "]}}")
    assert ct._short_err(e) == "503 The model is overloaded. Please try again later."
    assert len(ct._short_err(Exception("y" * 400))) <= 161
    # 아포스트로피가 든 메시지(repr에서 큰따옴표)와 메시지 안의 숫자
    e = Exception("""UNAVAILABLE {'error': {'code': 503, 'message': "The model's overloaded, retry in 120s"}}""")
    assert ct._short_err(e) == "503 The model's overloaded, retry in 120s"


def test_looks_censored_only_for_block_reasons():
    assert ct._looks_censored("")
    assert ct._looks_censored("입력 차단: PROHIBITED_CONTENT")
    assert ct._looks_censored("출력 중단: SAFETY")
    assert ct._looks_censored("Claude 거절 (refusal)")
    assert not ct._looks_censored("출력 중단: OTHER")


def test_original_text_piece_is_not_saved_as_success(env, monkeypatch, tmp_path):
    # 짧은 조각(일본어 80자 이하)은 분할 한계에서 원문 그대로 돌아온다: 성공 조각으로 저장하면 다시 번역할 기회가 없어진다
    pdir = str(tmp_path / "pieces")
    short = "短い文です。ブロック行\n" * 2
    long_blocked = _chunk(2, blocked=(0, 1))
    _, err, logs, _ = _run(monkeypatch, short + long_blocked, pdir)
    assert isinstance(err, ct.CensorBlockedError)
    assert any("짧은 조각" in l and "원문 유지" in l for l in logs)   # 실제로 원문 유지 조각이 생겼다
    saved = [open(os.path.join(pdir, f), encoding="utf-8").read() for f in os.listdir(pdir) if f.endswith(".txt")]
    assert not any("短い" in s for s in saved)
    assert any(f.endswith(".split") for f in os.listdir(pdir))       # 나눈 위치는 남는다


def test_chunk_pieces_removed_when_chunk_succeeds(tmp_path):
    d = str(tmp_path)
    cu.save_piece(cu.pieces_dir_of(d, 5), "src", False, "번역")
    cu.save_piece(cu.pieces_dir_of(d, 9), "src9", False, "번역9")
    cu.update_failed(d, {9: "x"}, {5}, {9: cu.REASON_CENSOR})
    assert not os.path.exists(cu.pieces_dir_of(d, 5))      # 성공한 청크: 다음 재번역에 옛 조각이 섞이지 않게
    assert cu.load_piece(cu.pieces_dir_of(d, 9), "src9", False) == "번역9"
    cu.clear_failed_chunk(d, 9)                              # 청크 탭에서 고침
    assert not os.path.exists(cu.pieces_dir_of(d))


def test_chunk_tag_shows_global_number():
    it = pipeline.TranslationItem(33, "x")
    assert pipeline._chunk_tag(it) == "33번 청크"
    it.global_idx = 281
    assert pipeline._chunk_tag(it) == "33번 청크 (번역 로그 번호 281)"


def test_done_piece_saved_even_when_sibling_stops_on_overload(env, monkeypatch, tmp_path):
    """서버 혼잡으로 두 조각이 함께 멈춰도(또는 PC 종료로 끊겨도) 이미 성공한 조각은 끝나는 즉시 저장돼 있다."""
    from google.genai import errors
    pdir = str(tmp_path / "pieces")
    chunk = _chunk(blocked=(12,))   # 뒤 조각에만 막히는 줄
    n_lines = len(chunk.splitlines())

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        if BLOCK in message:
            if len(src.splitlines()) >= n_lines:
                return AiResponse("")   # 통째로는 검열 차단 -> 나눈다
            await asyncio.sleep(0)
            raise errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "high demand"}})
        return AiResponse("\n".join("이것은 번역된 한국어 문장입니다 그는 조용히 달려 나갔다" for _ in src.splitlines()) + "\n")
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)

    with pytest.raises(ct.ServerOverloadError):
        asyncio.run(ct.translate_chunk_safe_async(
            chunk, "gemini-3.5-flash-lite", None, _RL(), max_retries=1,
            ai_target=AiTarget.GEMINI, log_callback=lambda m: None, piece_dir=pdir))
    files = os.listdir(pdir)
    assert any(f.endswith(".txt") for f in files) and any(f.endswith(".split") for f in files)

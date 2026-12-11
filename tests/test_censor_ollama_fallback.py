"""나눠도 검열 차단이 풀리지 않는 가장 작은 조각만 Ollama로 번역한다 (설정 CENSOR_OLLAMA)."""
import asyncio

import pytest

from ai import AiTarget
from ai.models.base import AiResponse, ProviderError
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator as ct

BLOCK = "ブロック行"
KO = "이것은 번역된 한국어 문장입니다 그는 조용히 달려 나갔다"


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
    monkeypatch.setattr(config, "CENSOR_OLLAMA", True)
    monkeypatch.setattr(config, "CENSOR_OLLAMA_MODEL", "qwen3.5:9b")
    monkeypatch.setattr(ct, "_OLLAMA_FALLBACK_LIMITER", _RL())
    config._reset_switch_state(AiTarget.GEMINI)
    config.set_api_keys(["g1"], 0)

    async def no_sleep(seconds, check, check_i):
        return True
    monkeypatch.setattr(ct, "_sleep_unless_stopped", no_sleep)


def _chunk(n=16, blocked=(5,)):
    body = "これは日本語の長い文章の行です。彼は静かに走り出した。そして遠くの空を見上げた。" * 2
    return "".join(f"{body}{BLOCK if i in blocked else ''}{i}\n" for i in range(n))


def _run(monkeypatch, ollama):
    """ollama: 'ok' 번역 성공 / 'block' Ollama도 빈 응답 / 'down' 서버 꺼짐"""
    logs, sent = [], []

    async def fake_send(message, setting=None):
        src = message.split("\n", 1)[1]
        target = int(setting["ai_target"])
        sent.append((target, setting["model_name"], src))
        if target == int(AiTarget.OLLAMA):
            if ollama == "down":
                raise ProviderError("로컬 Ollama 서버에 연결할 수 없습니다.", fatal=True)
            if ollama == "block":
                return AiResponse("")
        elif BLOCK in message:
            return AiResponse("")  # Gemini 검열 차단
        return AiResponse("\n".join(KO for _ in src.splitlines()) + "\n")
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    try:
        res = asyncio.run(ct.translate_chunk_safe_async(
            _chunk(), "gemini-3.5-flash-lite", None, _RL(), max_retries=1,
            ai_target=AiTarget.GEMINI, log_callback=logs.append))
        return res, None, logs, sent
    except ct.ChunkFailedError as e:
        return None, e, logs, sent


def test_blocked_smallest_piece_goes_to_ollama(env, monkeypatch):
    res, err, logs, sent = _run(monkeypatch, "ok")
    assert err is None
    text, n_lines, ignore = res
    assert not ignore and n_lines == 16 and "これは" not in text
    ollama = [s for s in sent if s[0] == int(AiTarget.OLLAMA)]
    # Ollama에는 막힌 줄이 든 가장 작은 조각 하나만 간다
    assert len(ollama) == 1 and ollama[0][1] == "qwen3.5:9b"
    assert BLOCK in ollama[0][2] and len(ollama[0][2].splitlines()) == 2
    assert any("Ollama(qwen3.5:9b)로 번역 시도" in l for l in logs)


def test_ollama_also_blocked_keeps_censor_failure(env, monkeypatch):
    _, err, _, sent = _run(monkeypatch, "block")
    assert isinstance(err, ct.CensorBlockedError)
    assert any(s[0] == int(AiTarget.OLLAMA) for s in sent)


def test_ollama_server_down_keeps_censor_failure(env, monkeypatch):
    _, err, logs, _ = _run(monkeypatch, "down")
    assert isinstance(err, ct.CensorBlockedError)


def test_setting_off_never_calls_ollama(env, monkeypatch):
    monkeypatch.setattr(config, "CENSOR_OLLAMA", False)
    _, err, _, sent = _run(monkeypatch, "ok")
    assert isinstance(err, ct.CensorBlockedError)
    assert all(s[0] != int(AiTarget.OLLAMA) for s in sent)


def test_fallback_failure_does_not_halt_ollama_worker(env, monkeypatch):
    # 대체 번역 중 서버 꺼짐(중지급 오류): 사용자의 Ollama 워커는 멈추지 않고 이번 실행의 대체 번역만 꺼진다
    from ai import usage as ai_usage
    run = ai_usage.CostRun(0.0, False, None, None)   # start_run은 전역에 남아 다른 테스트에 샌다
    monkeypatch.setattr(ai_usage, "current_run", lambda: run)
    _, err, _, sent = _run(monkeypatch, "down")
    assert isinstance(err, ct.CensorBlockedError)
    assert not run.is_halted(AiTarget.OLLAMA)
    assert run in ct._OLLAMA_FALLBACK_OFF
    # 같은 실행의 다음 차단 조각은 Ollama로 보내지 않는다
    _, err, _, sent = _run(monkeypatch, "ok")
    assert isinstance(err, ct.CensorBlockedError)
    assert all(s[0] != int(AiTarget.OLLAMA) for s in sent)

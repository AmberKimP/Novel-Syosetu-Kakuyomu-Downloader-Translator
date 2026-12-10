import sys, os, asyncio, json

import pytest
import httpx2 as httpx
import anthropic

from ai import AiRoute, AiTarget
from ai.models.claude import ClaudeModel, build_effort, MAX_OUTPUT_TOKENS
import trans.trans_ai.config as config
import trans.trans_ai as trans_ai
from trans.trans_ai import chunk_translator, novel_translator
from system import data_clean
from system.config import DATA_FILE_API


# ---------- AC1: registry / detection ----------
def test_claude_registered_and_detected():
    assert AiRoute.get_target_name(AiTarget.CLAUDE) == "Claude"
    assert AiRoute.detect_target("claude-sonnet-5-5") == AiTarget.CLAUDE
    assert AiRoute.detect_target("gemini-2.5-flash") == AiTarget.GEMINI
    assert AiRoute.get_default_model(AiTarget.CLAUDE) == "claude-opus-5-5"
    assert AiRoute.DEFAULT_TARGET == AiTarget.GEMINI
    assert AiRoute.get_storage_keys(AiTarget.CLAUDE) == ("api_claude", "api_keys_claude", "api_index_claude")


# ---------- AC5: request shape ----------
@pytest.mark.parametrize("val,expected", [
    ("기본값", None), (None, None), ("minimal", "low"), ("low", "low"),
    ("medium", "medium"), ("high", "high"), ("xhigh", "xhigh"),
])
def test_effort_mapping(val, expected):
    assert build_effort(val) == expected


class _Block:
    def __init__(self, t, text=""):
        self.type, self.text = t, text


class _Msg:
    def __init__(self, text="번역 결과", stop="end_turn"):
        self.content = [_Block("thinking"), _Block("text", text)]
        self.stop_reason = stop


class _FakeStream:
    def __init__(self, msg):
        self.msg = msg
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def get_final_message(self): return self.msg


class _FakeMessages:
    def __init__(self, calls, msg, fail_first=None):
        self.calls, self.msg, self.fail_first = calls, msg, fail_first
    def stream(self, **kw):
        self.calls.append(kw)
        if self.fail_first is not None:
            err, self.fail_first = self.fail_first, None
            raise err
        return _FakeStream(self.msg)


class _FakeClient:
    def __init__(self, msg=None, fail_first=None):
        self.calls = []
        m = _FakeMessages(self.calls, msg or _Msg(), fail_first)
        self.messages = m
        self.beta = type("B", (), {"messages": m})()


def _run(model, setting, client):
    model.get_client = lambda key=None: client
    return asyncio.run(model.send_text("번역:\n本文", setting))


def test_request_has_no_sampling_params_and_uses_fallback():
    client = _FakeClient()
    res = _run(ClaudeModel("k"), {
        "model_name": "claude-opus-5-5", "system_instruction": "SYS",
        "temperature": 0.3, "top_p": 0.8, "safety_settings": [1], "thinking_budget": "high",
    }, client)
    kw = client.calls[0]
    assert res.text == "번역 결과"
    assert "temperature" not in kw and "top_p" not in kw and "safety_settings" not in kw
    assert kw["system"] == "SYS"
    assert kw["max_tokens"] == MAX_OUTPUT_TOKENS
    assert kw["output_config"] == {"effort": "high"}
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]


def test_no_fallback_for_unsupported_model_and_default_effort_is_low():
    client = _FakeClient()
    _run(ClaudeModel("k"), {"model_name": "claude-haiku-5-5", "thinking_budget": "기본값"}, client)
    kw = client.calls[0]
    assert "fallbacks" not in kw and "betas" not in kw
    # '기본값'은 모델 기본(medium)이 아니라 low로 보낸다: 추론 토큰도 출력 요금이다
    assert kw["output_config"] == {"effort": "low"}


def _status_error(cls, code, headers=None):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx.Response(code, request=req, headers=headers or {})
    return cls(f"Error code: {code} - effort is not supported", response=resp, body=None)


def test_effort_rejected_retries_without_effort():
    err = _status_error(anthropic.BadRequestError, 400)
    client = _FakeClient(fail_first=err)
    res = _run(ClaudeModel("k"), {"model_name": "claude-haiku-4-5", "thinking_budget": "low"}, client)
    assert res.text == "번역 결과"
    assert "output_config" in client.calls[0] and "output_config" not in client.calls[1]


def test_refusal_returns_empty():
    client = _FakeClient(msg=_Msg(stop="refusal"))
    res = _run(ClaudeModel("k"), {"model_name": "claude-opus-5-5"}, client)
    assert res.text == ""


def test_truncation_raises_instead_of_censor_path():
    client = _FakeClient(msg=_Msg(stop="max_tokens"))
    with pytest.raises(RuntimeError, match="출력 한도"):
        _run(ClaudeModel("k"), {"model_name": "claude-opus-5-5"}, client)


def test_data_clean_without_ai_loaded_keeps_keys(monkeypatch):
    monkeypatch.setitem(sys.modules, "ai.route", None)  # simulate ai not imported yet
    out = data_clean.data_clean({"api_keys_claude": ["c"], "api_claude": "c",
                                 "api_index_claude": 2, "api_timeout": 30,
                                 "api_flag": True})[DATA_FILE_API]
    assert out["api_keys_claude"].startswith("gAAAAA") and out["api_claude"].startswith("gAAAAA")
    assert out["api_index_claude"] == 2
    assert "api_timeout" not in out and "api_flag" not in out


def test_error_classification():
    m = ClaudeModel("k")
    rl = _status_error(anthropic.RateLimitError, 429, {"retry-after": "7"})
    ov = _status_error(anthropic.OverloadedError, 529)
    assert m.is_rate_limit_error(rl)
    assert not m.is_rate_limit_error(ov)  # 529 is server-wide: no key rotation
    assert m.extract_retry_delay(rl) == 8.0
    assert m.extract_retry_delay(ov) == 20.0
    assert not m.is_rate_limit_error(_status_error(anthropic.AuthenticationError, 401))


def test_never_falls_back_to_other_provider_key():
    m = ClaudeModel("AIza-gemini-key")  # route.set_api copies the Gemini key into every model
    with pytest.raises(ValueError):
        asyncio.run(m.send_text("x", {"model_name": "claude-opus-5-5", "api_key": None}))
    with pytest.raises(ValueError):
        asyncio.run(m.send_text("x", {"model_name": "claude-opus-5-5"}))
    with pytest.raises(ValueError):
        m.get_raw_client(None)


def test_data_clean_ignores_unrelated_api_prefixed_keys():
    out = data_clean.data_clean({"api_timeout": 30, "api_keys_unknown": ["z"],
                                 "api_keys_claude": ["c"]})[DATA_FILE_API]
    # 이름 규칙으로만 판별: 등록되지 않은 타깃(예: anthropic 미설치로 Claude 비활성) 키도 보존·암호화
    assert "api_timeout" not in out
    assert out["api_keys_unknown"].startswith("gAAAAA")
    assert out["api_keys_claude"].startswith("gAAAAA")


# ---------- AC2/AC3/AC7: per-target key pools ----------
@pytest.fixture
def pools(monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "load_data", lambda: dict(saved))
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d))
    for _t in (AiTarget.GEMINI, AiTarget.CLAUDE):
        config._reset_switch_state(_t)  # 앱 재시작과 같은 초기 상태
    config.set_api_keys(["g1", "g2"], 0)
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2", "c3"], 1)
    return saved


def test_active_keys_are_per_target(pools):
    assert config.get_active_key(AiTarget.GEMINI) == "g1" == config.API
    assert config.get_active_key(AiTarget.CLAUDE) == "c2"
    assert config.get_keys(AiTarget.CLAUDE) == ["c1", "c2", "c3"]
    assert trans_ai.get_active_key(AiTarget.CLAUDE) == "c2"


def test_claude_rotation_does_not_touch_gemini(pools):
    ok, idx, leader, wrapped = asyncio.run(
        config.switch_api_key_safe("c2", 5, None, target=AiTarget.CLAUDE))
    assert (ok, idx, leader, wrapped) == (True, 2, True, False)
    assert config.get_active_key(AiTarget.CLAUDE) == "c3"
    assert config.API == "g1" and config.API_INDEX == 0
    assert "api_index_claude" not in pools  # AC5: 로테이션은 메모리에서만
    assert config.persist_key_state() is True
    assert pools["api_index_claude"] == 2 and pools["api_claude"] == "c3"
    # cycle through all claude keys -> cooldown only on claude
    asyncio.run(config.switch_api_key_safe("c3", 5, None, target=AiTarget.CLAUDE))
    asyncio.run(config.switch_api_key_safe("c1", 5, None, target=AiTarget.CLAUDE))
    assert config.get_cooldown_remaining(AiTarget.CLAUDE) > 0
    assert config.get_cooldown_remaining(AiTarget.GEMINI) == 0
    assert config.get_cooldown_remaining() == 0


def test_gemini_rotation_unchanged(pools):
    ok, idx, leader, wrapped = asyncio.run(config.switch_api_key_safe("g1", 5, None))
    assert (ok, idx, leader) == (True, 1, True)
    assert config.API == "g2" and config.API_KEYS == ["g1", "g2"]
    assert pools["api"] == "g1"  # AC5: 아직 저장 안 됨
    config.persist_key_state()
    assert pools["api"] == "g2" and pools["api_index"] == 1
    assert config.get_active_key(AiTarget.CLAUDE) == "c2"


def test_chunk_translator_sends_claude_key(pools, monkeypatch):
    seen = {}

    async def fake_send(message, setting=None):
        seen.update(setting)
        raise RuntimeError("stop-here")

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)

    class RL:
        async def wait(self): pass

    try:
        asyncio.run(chunk_translator.translate_chunk_safe_async(
            "これは日本語の文章です。\n", "claude-opus-5-5", None, RL(), max_retries=1,
            ai_target=AiTarget.CLAUDE))
    except RuntimeError as e:
        assert "stop-here" in str(e)
    assert seen.get("api_key") == "c2"
    assert seen.get("ai_target") == AiTarget.CLAUDE


def test_missing_key_reports_target_name(pools):
    config.set_target_keys(AiTarget.CLAUDE, [], 0)
    assert config.prepare_target_keys([AiTarget.CLAUDE]) == "Claude"
    assert config.prepare_target_keys([AiTarget.GEMINI, AiTarget.OLLAMA]) is None


def test_rest_loads_target_pools(monkeypatch):
    data = {"api": "g", "api_keys": ["g"], "api_index": 0,
            "api_keys_claude": ["x", "y"], "api_index_claude": 1}
    monkeypatch.setattr(config, "load_data", lambda: dict(data))
    config.rest()
    assert config.get_active_key(AiTarget.CLAUDE) == "y"
    assert config.API == "g"


# ---------- AC4: persistence ----------
def test_target_keys_survive_save_and_are_encrypted():
    data = {"api": "g", "api_keys": ["g"], "api_index": 0,
            "api_claude": "sk-ant-x", "api_keys_claude": ["sk-ant-x", "sk-ant-y"],
            "api_index_claude": 1, "ollama_url": "http://localhost:11434"}
    out = data_clean.data_clean(data)[DATA_FILE_API]
    assert out["api_keys_claude"].startswith("gAAAAA") and "sk-ant" not in out["api_keys_claude"]
    assert out["api_claude"].startswith("gAAAAA")
    assert out["api_index_claude"] == 1 and out["ollama_url"] == "http://localhost:11434"
    os.makedirs(os.path.dirname(DATA_FILE_API), exist_ok=True)
    with open(DATA_FILE_API, "w", encoding="utf-8") as f:
        json.dump(out, f)
    r = data_clean.Read_data()
    r.get_path_api(DATA_FILE_API, data_clean.KEY_FILE_PATH)
    assert r.data["api_keys_claude"] == ["sk-ant-x", "sk-ant-y"]
    assert r.data["api_claude"] == "sk-ant-x"
    assert r.data["api_keys"] == ["g"]


def test_glossary_uses_target_key(pools):
    from glossary import glossary_text
    assert glossary_text._target_api_key(AiTarget.CLAUDE) == "c2"
    assert glossary_text._target_api_key(AiTarget.GEMINI) == "g1"
    assert glossary_text._target_api_key(AiTarget.PLAYGROUND) is None

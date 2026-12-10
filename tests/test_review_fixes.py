import sys, os, asyncio, json

import pytest
import httpx2 as httpx
import anthropic

from ai import AiRoute, AiTarget
from ai.models.base import BaseAiModel
from ai.models.claude import ClaudeModel
import trans.trans_ai.config as config
from trans.trans_ai import chunk_translator, novel_translator
from system import data_clean, load_save
from system.config import DATA_FILE_API


@pytest.fixture
def pools(monkeypatch):
    saved, calls = {}, {"save": 0}
    def _save(d):
        calls["save"] += 1
        saved.update(d)
    monkeypatch.setattr(config, "load_data", lambda: dict(saved))
    monkeypatch.setattr(config, "save_data", _save)
    for _t in (AiTarget.GEMINI, AiTarget.CLAUDE):
        config._reset_switch_state(_t)  # 앱 재시작과 같은 초기 상태
    config.set_api_keys(["g1", "g2"], 0)
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2", "c3"], 0)
    calls["save"] = 0
    return saved, calls


def _status_error(cls, code, msg="err"):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx.Response(code, request=req, headers={})
    return cls(msg, response=resp, body=None)


class _RL:
    async def wait(self): pass


def _run_chunk(target, model):
    return asyncio.run(chunk_translator.translate_chunk_safe_async(
        "これは日本語の文章です。\n", model, None, _RL(), max_retries=3, ai_target=target))


# ---- AC5: 50 rate-limit switches -> at most one save ----
def test_ac5_rotation_saves_once(pools):
    saved, calls = pools
    for _ in range(50):
        cur = config.get_active_key(AiTarget.CLAUDE)
        asyncio.run(config.switch_api_key_safe(cur, 0.01, None, target=AiTarget.CLAUDE))
        config._cooldown_until.clear()
        cur = config.API
        asyncio.run(config.switch_api_key_safe(cur, 0.01, None))
        config._cooldown_until.clear()
    assert calls["save"] == 0
    assert config.persist_key_state() is True
    assert config.persist_key_state() is False  # 변경 없으면 저장 안 함
    assert calls["save"] == 1
    assert saved["api_index_claude"] == config._get_index(AiTarget.CLAUDE)
    assert saved["api_index"] == config.API_INDEX


def test_ac5_translate_entry_persists(pools, monkeypatch):
    saved, calls = pools
    async def fake_async(*a, **k):
        config._set_index(AiTarget.CLAUDE, 2)
        return "ok", ""
    monkeypatch.setattr(novel_translator, "_translate_light_novel_async", fake_async)
    assert novel_translator.translate_light_novel("x", ai_target=AiTarget.CLAUDE) == ("ok", "")
    assert calls["save"] == 1 and saved["api_index_claude"] == 2


def test_atomic_save_keeps_old_file_on_failure(tmp_path):
    p = tmp_path / "a.json"
    load_save.save_data({"v": 1}, str(p))
    load_save.save_data({"bad": object()}, str(p))  # json.dump 실패
    assert json.loads(p.read_text(encoding="utf-8")) == {"v": 1}
    assert not (tmp_path / "a.json.tmp").exists()


# ---- AC4: auth / daily quota ----
def test_classifiers():
    m = ClaudeModel("k")
    assert m.is_auth_error(_status_error(anthropic.AuthenticationError, 401))
    assert m.is_auth_error(_status_error(anthropic.PermissionDeniedError, 403))
    assert not m.is_auth_error(_status_error(anthropic.RateLimitError, 429))
    assert not m.is_daily_quota_error(_status_error(anthropic.RateLimitError, 429, "per day"))
    b = ClaudeModel.__mro__[1]  # BaseAiModel
    class G(b):
        async def send_text(self, *a, **k): pass
    g = G("")
    assert g.is_auth_error(Exception("400 INVALID_ARGUMENT. API key not valid. reason: API_KEY_INVALID"))
    assert g.is_auth_error(Exception("403 PERMISSION_DENIED"))
    assert not g.is_auth_error(Exception("429 RESOURCE_EXHAUSTED"))
    assert g.is_daily_quota_error(Exception("429 quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
    assert not g.is_daily_quota_error(Exception("429 GenerateRequestsPerMinutePerProjectPerModel"))


def test_ac4_invalid_key_excluded_for_session(pools, monkeypatch):
    sent = []
    async def fake_send(message, setting=None):
        sent.append(setting["api_key"])
        if setting["api_key"] == "c1":
            raise _status_error(anthropic.AuthenticationError, 401, "invalid x-api-key")
        raise config.ForceStopException()
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    with pytest.raises(config.ForceStopException):
        _run_chunk(AiTarget.CLAUDE, "claude-opus-5-5")
    assert sent[:2] == ["c1", "c2"]
    assert not config.is_key_usable(AiTarget.CLAUDE, "c1")
    assert config.get_usable_keys(AiTarget.CLAUDE) == ["c2", "c3"]
    # 로테이션이 무효 키로 돌아가지 않음
    asyncio.run(config.switch_api_key_safe("c2", 1, None, target=AiTarget.CLAUDE))
    asyncio.run(config.switch_api_key_safe("c3", 1, None, target=AiTarget.CLAUDE))
    config._cooldown_until.clear()
    assert config.get_active_key(AiTarget.CLAUDE) != "c1"
    # Gemini 풀은 영향 없음
    assert config.get_usable_keys(AiTarget.GEMINI) == ["g1", "g2"]


def test_ac4_all_keys_invalid_stops(pools, monkeypatch):
    logs = []
    async def fake_send(message, setting=None):
        raise _status_error(anthropic.AuthenticationError, 401)
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    res = asyncio.run(chunk_translator.translate_chunk_safe_async(
        "これは日本語の文章です。\n", "claude-opus-5-5", None, _RL(), log_callback=logs.append,
        max_retries=3, ai_target=AiTarget.CLAUDE))
    assert res == (None, 0, True)
    assert any("유효한 API 키 없음" in l for l in logs)
    assert config.get_usable_keys(AiTarget.CLAUDE) == []
    assert config.prepare_target_keys([AiTarget.CLAUDE]) == "Claude"


def test_ac4_daily_quota_blocks_until_reset(pools, monkeypatch):
    sent = []
    async def fake_send(message, setting=None):
        sent.append(setting["api_key"])
        if setting["api_key"] == "g1":
            raise Exception("429 RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerDayPerProjectPerModel")
        raise config.ForceStopException()
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    with pytest.raises(config.ForceStopException):
        _run_chunk(AiTarget.GEMINI, "gemini-2.5-flash")
    assert sent[:2] == ["g1", "g2"]
    until = config._key_blocks[int(AiTarget.GEMINI)]["g1"]
    import time
    # 다음 리셋(태평양 시간 자정)까지, 최소 1시간
    assert abs((until - time.time()) - config.daily_quota_block_sec()) < 5
    assert config.DAILY_QUOTA_BLOCK_SEC - 5 < until - time.time() <= 25 * 3600


def test_changed_keys_clear_blocks_same_keys_keep_them(pools):
    config.block_key(AiTarget.CLAUDE, "c1")
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2", "c3"], 0)  # 시작 시 같은 목록 재저장
    assert not config.is_key_usable(AiTarget.CLAUDE, "c1")
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2"], 0)  # 사용자가 목록을 바꿈
    assert config.is_key_usable(AiTarget.CLAUDE, "c1")
    config.block_key(AiTarget.GEMINI, "g1")
    config.set_api_keys(["g1", "g2"], 0)
    assert not config.is_key_usable(AiTarget.GEMINI, "g1")
    config.set_api_keys(["g1", "g3"], 0)
    assert config.is_key_usable(AiTarget.GEMINI, "g1")


def test_changed_keys_keep_daily_quota_blocks(pools):
    # 시간제 제외(일일 할당량 소진)는 목록을 바꿔도 남은 키에 유지된다. 빠진 키의 제외는 버린다.
    config.block_key(AiTarget.CLAUDE, "c2", 3600, "일일 할당량 소진")
    config.block_key(AiTarget.CLAUDE, "c3", 3600, "일일 할당량 소진")
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2", "new"], 0)
    assert not config.is_key_usable(AiTarget.CLAUDE, "c2")
    assert config.key_block_info(AiTarget.CLAUDE, "c2")[0] == "일일 할당량 소진"
    assert "c3" not in config._key_blocks.get(int(AiTarget.CLAUDE), {})
    assert config.is_key_usable(AiTarget.CLAUDE, "new")


def test_daily_quota_block_survives_restart(pools, monkeypatch):
    store = {"api": "g1", "api_keys": ["g1", "g2"], "api_index": 0}
    monkeypatch.setattr(config, "load_data", lambda: dict(store))
    monkeypatch.setattr(config, "save_data", lambda d: (store.clear(), store.update(d)))
    config.rest()
    config.block_key(AiTarget.GEMINI, "g2", 3600, "일일 할당량 소진")
    config.block_key(AiTarget.GEMINI, "g1", None, "인증 실패")      # 세션 동안 제외는 저장하지 않는다
    saved = store[config.KEY_BLOCKS_DATA_KEY][str(int(AiTarget.GEMINI))]
    assert len(saved) == 1 and "g2" not in str(saved)               # 키 자체는 남기지 않는다
    config.rest()                                                    # 앱 재시작
    assert not config.is_key_usable(AiTarget.GEMINI, "g2")
    assert config.key_block_info(AiTarget.GEMINI, "g2")[0] == "일일 할당량 소진"
    assert config.is_key_usable(AiTarget.GEMINI, "g1")
    config.block_key(AiTarget.GEMINI, "g1", None, "인증 실패")
    config.set_api_index(1)                                          # 사용자가 직접 고른 키는 다시 사용 가능
    assert config.is_key_usable(AiTarget.GEMINI, "g2")
    assert not config.is_key_usable(AiTarget.GEMINI, "g1")           # 고르지 않은 키의 제외는 그대로
    assert config.KEY_BLOCKS_DATA_KEY not in store


def test_key_blocks_pass_real_save_filter(pools, monkeypatch):
    # 실제 저장(data_clean 허용 목록)을 거쳐도 남는가 (conftest가 작업 폴더를 임시 폴더로 옮겨 둔다)
    from system import load_save
    monkeypatch.setattr(config, "load_data", load_save.load_data)
    monkeypatch.setattr(config, "save_data", load_save.save_data)
    config.block_key(AiTarget.GEMINI, "g2", 3600, "일일 할당량 소진")
    saved = load_save.load_data().get(config.KEY_BLOCKS_DATA_KEY)
    assert saved and str(int(AiTarget.GEMINI)) in saved
    config._key_blocks.clear()
    config._key_block_reasons.clear()
    config._restore_key_blocks(load_save.load_data())
    assert config.key_block_info(AiTarget.GEMINI, "g2")[0] == "일일 할당량 소진"


def test_prepare_moves_off_blocked_active_key(pools):
    config.block_key(AiTarget.CLAUDE, "c1")
    assert config.get_active_key(AiTarget.CLAUDE) == "c1"
    assert config.prepare_target_keys([AiTarget.CLAUDE, AiTarget.OLLAMA]) is None
    assert config.get_active_key(AiTarget.CLAUDE) == "c2"


def test_json_entry_persists(pools, monkeypatch):
    from trans.trans_ai import json_translator
    saved, calls = pools
    async def fake_async(*a, **k):
        config._set_index(AiTarget.CLAUDE, 1)
        return "ok"
    monkeypatch.setattr(json_translator, "_TransAi_From_Json_async", fake_async)
    json_translator.TransAi_From_Json("x.json", ai_target=AiTarget.CLAUDE)
    assert calls["save"] == 1 and saved["api_index_claude"] == 1


# ---- registry single source / glossary / claude ----
def test_requires_key_registry():
    assert AiRoute.requires_key(AiTarget.CLAUDE) and AiRoute.requires_key(AiTarget.GEMINI)
    assert not AiRoute.requires_key(AiTarget.OLLAMA) and not AiRoute.requires_key(AiTarget.PLAYGROUND)


def test_claude_refresh_without_key_is_noop_and_check_login():
    m = ClaudeModel("gemini-key-copied")
    assert m.refresh_client(None) is None
    assert m.check_login() is False          # 복사된 Gemini 키를 쓰지 않음
    assert m.check_login("sk-ant-x") is True


def test_glossary_connection_error_refreshes_target(pools, monkeypatch):
    from glossary import glossary_text
    calls = []
    route = config.ai_route
    monkeypatch.setattr(route, "is_connection_error", lambda e, target=None: calls.append(("conn", target)) or True)
    monkeypatch.setattr(route, "refresh_client", lambda key=None, session_id=None, target=None: calls.append(("refresh", key, target)))
    async def boom(message, setting=None):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(route, "send_text", boom)
    res = asyncio.run(glossary_text._call_chunk_api_once(
        "テキスト", 1, 1, _RL(), model="claude-opus-5-5", ai_target=AiTarget.CLAUDE))
    assert ("refresh", "c1", AiTarget.CLAUDE) in calls


def test_data_clean_index_string_kept_and_deterministic(monkeypatch):
    d = {"api_keys_claude": ["c"], "api_index_claude": "1"}
    a = data_clean.data_clean(dict(d))[DATA_FILE_API]
    monkeypatch.setitem(sys.modules, "ai.route", None)
    b = data_clean.data_clean(dict(d))[DATA_FILE_API]
    assert a["api_index_claude"] == b["api_index_claude"] == 1
    assert set(a) == set(b)


def test_models_all_is_importable():
    import ai.models as m
    for n in m.__all__:
        assert hasattr(m, n), n


def test_403_blocks_temporarily_401_permanently(pools, monkeypatch):
    import time
    async def fake_send(message, setting=None):
        k = setting["api_key"]
        if k == "c1":
            raise _status_error(anthropic.PermissionDeniedError, 403)
        if k == "c2":
            raise _status_error(anthropic.AuthenticationError, 401)
        raise config.ForceStopException()
    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    with pytest.raises(config.ForceStopException):
        _run_chunk(AiTarget.CLAUDE, "claude-opus-5-5")
    blocks = config._key_blocks[int(AiTarget.CLAUDE)]
    assert 0 < blocks["c1"] - time.time() <= config.PERMISSION_BLOCK_SEC
    assert blocks["c2"] == float("inf")


def test_concurrent_atomic_saves(tmp_path):
    import threading
    p = str(tmp_path / "c.json")
    def w(n):
        for i in range(30):
            load_save.save_data({"n": n, "i": i, "pad": "x" * 2000}, p)
    ts = [threading.Thread(target=w, args=(n,)) for n in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    json.loads(open(p, encoding="utf-8").read())  # 항상 온전한 JSON
    assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []


def test_user_selecting_blocked_key_reactivates_it(pools):
    config.block_key(AiTarget.CLAUDE, "c2")
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2", "c3"], 0)   # 같은 인덱스: 유지
    assert not config.is_key_usable(AiTarget.CLAUDE, "c2")
    config.set_target_keys(AiTarget.CLAUDE, ["c1", "c2", "c3"], 1)   # 사용자가 c2 선택
    assert config.is_key_usable(AiTarget.CLAUDE, "c2")

import sys, os

import pytest

from ai import AiTarget
import trans.trans_ai.config as config


@pytest.fixture
def pools(monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "load_data", lambda: dict(saved))
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d))
    for t in (AiTarget.GEMINI, AiTarget.CLAUDE):
        config._reset_switch_state(t)
    return saved


def test_dedupe_helper():
    assert config._dedupe_keys([" a ", "", "b", "a", "c", "b"], 0) == (["a", "b", "c"], 0)
    # 활성 항목이 중복이면 첫 등장 위치로
    assert config._dedupe_keys(["a", "b", "a"], 2) == (["a", "b"], 0)
    # 활성 키가 같은 키를 계속 가리킴
    assert config._dedupe_keys(["a", "a", "b"], 2) == (["a", "b"], 1)
    assert config._dedupe_keys(["", " "], 1) == ([], 0)
    assert config._dedupe_keys(None, 3) == ([], 0)


def test_target_keys_dedupe_and_unchanged(pools):
    t = AiTarget.CLAUDE
    config.set_target_keys(t, ["c1", "c2"], 1)
    config._set_index(t, 0)
    config.set_target_keys(t, ["c1", "c1", "c2"], 0)  # 중복만 다른 목록 = 변경 없음
    assert config.get_keys(t) == ["c1", "c2"]
    assert config.get_active_index(t) == 0
    config.set_target_keys(t, ["c1", "c2", "c2", " c3 "], 3)
    assert config.get_keys(t) == ["c1", "c2", "c3"]
    assert config.get_active_key(t) == "c3"


def test_unchanged_by_duplicates_keeps_block_state(pools):
    t = AiTarget.CLAUDE
    config.set_target_keys(t, ["c1", "c2"], 0)
    config._block_key(t, "c2") if hasattr(config, "_block_key") else None
    before = config.is_key_usable(t, "c2")
    config.set_target_keys(t, ["c1", "c2", "c2"], 0)
    assert config.is_key_usable(t, "c2") == before


def test_default_target_dedupe_saves(pools):
    config.set_api_keys(["g1", "g2", "g1", "g3"], 3)
    assert config.API_KEYS == ["g1", "g2", "g3"]
    assert config.API_INDEX == 2 and config.API == "g3"
    assert pools["api_keys"] == ["g1", "g2", "g3"]
    assert pools["api"] == config.API_KEYS[config.API_INDEX]


def test_persist_after_dedupe(pools):
    t = AiTarget.CLAUDE
    config.set_target_keys(t, ["c1", "c1", "c2"], 2)
    assert config.get_active_key(t) == "c2"
    config._set_index(t, 0)
    assert config.persist_key_state() is True
    from ai import AiRoute
    _, list_k, idx_k = AiRoute.get_storage_keys(t)
    assert pools[list_k] == ["c1", "c2"] and pools[idx_k] == 0

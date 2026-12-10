"""[10] API 설정 탭 키 목록: 키 내용 없이 앞 3글자, 활성 여부, 사용량 소진 여부."""
import time

import pytest

from ai import AiRoute, AiTarget
import trans.trans_ai.config as config
from UI.trans_view import api_key_status as aks

G = int(AiTarget.GEMINI)


def _data(keys, idx=0):
    single_k, list_k, idx_k = AiRoute.get_storage_keys(G)
    return {single_k: keys[idx] if keys else '', list_k: list(keys), idx_k: idx}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(config, "load_data", lambda: {})
    monkeypatch.setattr(config, "save_data", lambda d: None)
    config._reset_switch_state(G)
    config.set_api_keys([], 0)
    yield
    config._reset_switch_state(G)


def test_mask_key_shows_only_three_chars():
    assert aks.mask_key("AIzaSyD-secret") == "AIz…"
    assert aks.mask_key("ab") == "ab"
    assert "secret" not in aks.row_text(aks.key_rows(G, _data(["AIzaSyD-secret"]))[0])


def test_rows_active_and_exhausted():
    data = _data(["AAA111", "BBB222", "CCC333"], 1)
    config.block_key(G, "CCC333", 3600, "일일 할당량 소진")
    rows = aks.key_rows(G, data)
    assert [r["name"] for r in rows] == ["AAA…", "BBB…", "CCC…"]
    assert [r["active"] for r in rows] == [False, True, False]
    assert [r["exhausted"] for r in rows] == [False, False, True]
    text = aks.row_text(rows[2])
    assert "○ 대기" in text and "사용량 소진 (일일 할당량 소진" in text and "까지)" in text
    assert aks.row_text(rows[1]).endswith("● 활성 · 사용 가능")
    assert aks.summary_text(rows) == "키 3개 · 사용 가능 2개 · 소진 1개"
    assert aks.status_text("Gemini", 3, 2, 1) == "등록된 Gemini API: 총 3개 · 사용 가능 2개 / 활성 [1]번 키"
    assert aks.status_text("Gemini", 1, None, 0) == "등록된 Gemini API: 총 1개 / 활성 [0]번 키"


def test_active_follows_translator_rotation():
    data = _data(["AAA111", "BBB222"], 0)
    config.set_api_keys(["AAA111", "BBB222"], 1)      # 번역 중 키를 돌렸다
    assert [r["active"] for r in aks.key_rows(G, data)] == [False, True]


def test_block_reason_and_expiry():
    config.block_key(G, "k1", None, "크레딧·지출 한도 소진")
    assert config.key_block_info(G, "k1") == ("크레딧·지출 한도 소진", float("inf"))
    assert "이번 실행 동안" in aks.row_text(aks.key_rows(G, _data(["k1"]))[0])
    config.block_key(G, "k2", -1, "일일 할당량 소진")  # 이미 풀린 차단
    assert config.key_block_info(G, "k2") is None
    config.block_key(G, "k3", 60)                      # 사유 없이 막은 키
    assert config.key_block_info(G, "k3")[0] == "사용 불가"


def test_settings_panel_key_list(monkeypatch):
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from UI.trans_view import settings_panel as sp
    data = _data(["AAA111", "BBB222"], 0)
    monkeypatch.setattr(aks, "load_data", lambda: data)
    config.block_key(G, "BBB222", 3600, "일일 할당량 소진")
    panel = sp.SettingsPanel()
    try:
        assert G in panel.api_key_lists
        assert int(AiTarget.OLLAMA) not in panel.api_key_lists     # 로컬·Playground는 키가 없다
        panel.update_api_status_display(G, 2, 0)
        lst = panel.api_key_lists[G]
        texts = [lst.item(i).text() for i in range(lst.count())]
        assert texts[0].startswith("[0] AAA…") and "● 활성" in texts[0]
        assert texts[1].startswith("[1] BBB…") and "사용량 소진" in texts[1]
        assert all("111" not in t and "222" not in t for t in texts)
        # 라벨은 목록과 같은 행으로 센다: [n]은 개수가 아니라 활성 키 번호
        name = AiRoute.get_target_name(G)
        assert panel.api_status_lbls[G].text() == f"등록된 {name} API: 총 2개 · 사용 가능 1개 / 활성 [0]번 키"
    finally:
        panel.deleteLater()


# ---------- 키 순서 바꾸기 · 이름 붙이기 ----------
@pytest.fixture
def store(monkeypatch):
    """update_data/load_data를 메모리 사본으로 바꾼다."""
    box = {"data": _data(["k1", "k2", "k3"], idx=1)}

    def fake_update(mutator):
        d = dict(box["data"])
        r = mutator(d)
        if r is not False:
            box["data"] = d
        return r
    monkeypatch.setattr(aks, "update_data", fake_update)
    monkeypatch.setattr(aks, "load_data", lambda: dict(box["data"]))
    config.set_api_keys(["k1", "k2", "k3"], 1)
    return box


def test_move_key_keeps_active_key_and_blocks(store):
    config.block_key(G, "k3")                          # 무효 키처럼 이번 실행 동안 제외
    assert aks.move_key(G, 2, -1) == 1                 # k3를 위로
    _, list_k, idx_k = AiRoute.get_storage_keys(G)
    assert store["data"][list_k] == ["k1", "k3", "k2"]
    assert store["data"][idx_k] == 2                   # 활성 키 k2는 그대로 (번호만 바뀜)
    assert config.get_active_key(G) == "k2" and config.get_keys(G) == ["k1", "k3", "k2"]
    assert config.key_block_info(G, "k3") is not None  # 순서만 바꿨으니 제외 기록 유지
    assert aks.move_key(G, 0, -1) is None              # 맨 위는 더 못 올린다


def test_key_name_shown_and_cleared(store):
    assert aks.set_key_name(G, 0, "  메인   계정 ")
    assert "secret" not in str(store["data"][aks.NAMES_KEY])   # 키 원문 대신 지문으로 저장
    assert "k1" not in str(store["data"][aks.NAMES_KEY])
    row = aks.key_rows(G, store["data"])[0]
    assert aks.row_text(row).startswith("[0] 메인 계정 (k1)")
    aks.move_key(G, 0, 1)                               # 순서가 바뀌어도 이름은 키를 따라간다
    assert aks.key_rows(G, store["data"])[1]["label"] == "메인 계정"
    aks.set_key_name(G, 1, "")
    assert aks.key_rows(G, store["data"])[1]["label"] == ""

"""잠금 저장 통일 (리뷰 H4, M3).

설정 창이나 제목 수정 창이 열려 있는 동안 다른 곳(다운로드 완료, 번역 중 용어 자동 추가)이
저장한 값을, 창을 닫을 때 오래된 사본으로 덮어쓰지 않는다.
"""
import copy
import types

import pytest
from PySide6.QtWidgets import QApplication

from system.data import load_data, save_data
from system.load_save import update_data

_app = QApplication.instance() or QApplication([])


@pytest.fixture
def real_data():
    """실제 저장 경로(임시 작업 폴더의 DATA/)를 쓰고, 끝나면 되돌린다."""
    original = copy.deepcopy(load_data())
    data = load_data()
    data["list"] = {"작품": {"src": "https://kakuyomu.jp/works/1", "down": "10", "down_time": "0"}}
    data["dictionary"] = {"작품": {"勇者": "용사"}}
    save_data(data)
    yield
    original.setdefault("list", {})
    original.setdefault("groups", [])
    save_data(original)


def _concurrent_changes():
    """창이 열려 있는 동안 다른 스레드가 저장하는 값들."""
    def mutate(d):
        d["list"]["작품"]["down"] = "20"
        d["dictionary"]["작품"]["魔王"] = "마왕"
    update_data(mutate)


def test_settings_dialog_keeps_changes_made_while_open(real_data, monkeypatch):
    import UI.home.handlers as handlers

    class FakeDialog:
        def __init__(self, data, parent):
            self.data = data

        def exec(self):
            _concurrent_changes()      # 대화상자가 열려 있는 동안 다운로드 완료 + 용어 추가
            return True

        def get_data(self):
            return {"RAW_TEXT": False, "USE_RUBY": False, "origin_name": False, "MAX_RETRIES": 5}

    monkeypatch.setattr(handlers.setting_ui, "PathSettingsDialog", FakeDialog)
    monkeypatch.setattr(handlers.down.downin.base_data, "EXPORT_TEXT", False, raising=False)
    monkeypatch.setattr(handlers.down.downin.base_data, "USE_RUBY", False, raising=False)
    monkeypatch.setattr(handlers.down.downin.base_data, "ORIGIN_NAME", False, raising=False)
    monkeypatch.setattr(handlers.trans_view.trans_ai, "MAX_RETRIES", 3, raising=False)
    handlers.handle_settings_dialog(types.SimpleNamespace())

    after = load_data()
    assert after["list"]["작품"]["down"] == "20"               # 되돌아가지 않았다
    assert after["dictionary"]["작품"].get("魔王") == "마왕"    # 자동 추가 용어도 남았다
    assert after.get("MAX_RETRIES") == 5                         # 설정은 반영됐다


def test_check_app_version_saves_only_when_changed(real_data, monkeypatch):
    import UI.home.handlers as handlers
    shown = []
    monkeypatch.setattr(handlers.update_ui, "UpdateView", lambda p: types.SimpleNamespace(show=lambda: shown.append(1)))
    update_data(lambda d: d.update({"V": "old"}))
    handlers.check_app_version(None)
    assert load_data()["V"] == handlers.V and shown == [1]
    handlers.check_app_version(None)
    assert shown == [1]


def test_list_service_entries_use_locked_save(real_data):
    import UI.home.list_service as ls
    ls.save_novel_entry("새 작품", "https://ncode.syosetu.com/n1234ab/")
    d = load_data()
    assert d["list"]["새 작품"]["src"].endswith("n1234ab/") and "작품" in d["list"]
    ls.delete_novel_entry("새 작품")
    assert "새 작품" not in load_data()["list"]
    ls.delete_novel_entry("없는 작품")   # 없는 작품은 조용히 넘어간다


def _fake_row(rw, title="작품"):
    row = types.SimpleNamespace(
        title_text=title, site_url="https://kakuyomu.jp/works/1",
        title_raw_text="원제", act_massage="",
        title_lbl=types.SimpleNamespace(setText=lambda t: None))
    return row


def _dialog(value, during=None, method="get_new_title"):
    class D:
        def __init__(self, *a):
            pass

        def exec(self):
            if during:
                during()
            return True
    setattr(D, method, lambda self: value)
    return D


def test_edit_title_keeps_changes_made_while_open(real_data, monkeypatch):
    import UI.home.row_widget as rw
    monkeypatch.setattr(rw, "EditTitleDialog", _dialog("새 제목", _concurrent_changes))
    row = _fake_row(rw)
    rw.AddressRowWidget.open_edit_title_dialog(row)
    d = load_data()
    assert row.title_text == "새 제목"
    assert d["list"]["새 제목"]["down"] == "20" and "작품" not in d["list"]
    assert d["dictionary"]["새 제목"].get("魔王") == "마왕"


def test_edit_title_glossary_conflict_saves_nothing(real_data, monkeypatch):
    import UI.home.row_widget as rw
    update_data(lambda d: d["dictionary"].update({"새 제목": {}}))
    warned = []
    monkeypatch.setattr(rw.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    monkeypatch.setattr(rw, "EditTitleDialog", _dialog("새 제목"))
    row = _fake_row(rw)
    rw.AddressRowWidget.open_edit_title_dialog(row)
    d = load_data()
    assert warned and row.title_text == "작품"
    assert "작품" in d["list"] and "새 제목" not in d["list"]


def test_edit_act_message_keeps_changes_made_while_open(real_data, monkeypatch):
    import UI.home.row_widget as rw
    monkeypatch.setattr(rw, "EditActDialog", _dialog("후기", _concurrent_changes, "get_new_massage"))
    row = _fake_row(rw)
    rw.AddressRowWidget.open_edit_act_massege_dialog(row)
    d = load_data()
    assert d["list"]["작품"]["act_masseage"] == "후기" and d["list"]["작품"]["down"] == "20"


def test_download_finish_keeps_concurrent_glossary(real_data, monkeypatch):
    import UI.home.download_manager as dm

    class _Bar:
        def __getattr__(self, n):
            return lambda *a, **k: None
    from system import progress
    monkeypatch.setattr(progress, "record_download", lambda *a, **k: None)
    m = dm.DownloadManager(None, _Bar())
    m.process_next = lambda: None
    update_data(lambda d: d["dictionary"]["작품"].update({"聖女": "성녀"}))
    m.on_finished(True, "", {"start": "11", "end": "15", "title_text": "작품", "row_widget": None},
                  {"start": 11, "ok": [11, 12, 13, 14, 15], "failed": [], "last": 15})
    d = load_data()
    assert d["list"]["작품"]["down"] == "15" and d["dictionary"]["작품"]["聖女"] == "성녀"

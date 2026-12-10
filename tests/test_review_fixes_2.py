"""두 번째 리뷰에서 고친 것: 제목 변경 중 다운로드 기록, 시작 시 저장 실패, 목록 저장 실패."""
import types

import pytest


def _bar():
    class _Bar:
        def __getattr__(self, name):
            return lambda *a, **k: None
    return _Bar()


def test_download_record_follows_renamed_title(monkeypatch):
    import UI.home.download_manager as dm
    data = {"list": {"새 제목": {"src": "https://kakuyomu.jp/works/1", "down": "0"}}}
    monkeypatch.setattr(dm, "update_data", lambda f: f(data))
    monkeypatch.setattr("system.progress.record_download", lambda *a, **k: None, raising=False)
    m = dm.DownloadManager(None, _bar())
    m.process_next = lambda: None
    m.on_finished(True, "", {"site_url": "https://kakuyomu.jp/works/1", "start": "1", "end": "5",
                             "title_text": "옛 제목", "row_widget": None})
    assert data["list"]["새 제목"]["down"] == "5"


def test_download_record_missing_item_is_not_reported_saved(monkeypatch):
    import UI.home.download_manager as dm
    calls = []
    row = types.SimpleNamespace(last="0", title_text="없음", set_download_state=lambda *a: None,
                                update_download_info=lambda *a: calls.append("info"),
                                check_done_after_download=lambda *a: calls.append("check"))
    monkeypatch.setattr(dm, "update_data", lambda f: f({"list": {}}))
    m = dm.DownloadManager(None, _bar())
    m.process_next = lambda: None
    m.on_finished(True, "", {"site_url": "u", "start": "1", "end": "5", "title_text": "없음", "row_widget": row})
    assert calls == []


def test_check_app_version_survives_save_failure(monkeypatch):
    import UI.home.handlers as handlers

    def boom(mutator):
        raise OSError("데이터 저장 실패")
    shown = []
    monkeypatch.setattr(handlers, "update_data", boom)
    monkeypatch.setattr(handlers.update_ui, "UpdateView", lambda p: types.SimpleNamespace(show=lambda: shown.append(1)))
    handlers.check_app_version(None)   # 예외가 나가지 않는다
    assert shown == [1]


@pytest.mark.parametrize("call", [
    lambda ls: ls.delete_novel_entry("가"),
    lambda ls: ls.delete_group("그룹"),
    lambda ls: ls.set_group("가", "그룹"),
    lambda ls: ls.auto_mark_done("가", "10"),
])
def test_list_saves_return_false_on_failure(monkeypatch, call):
    import UI.home.list_service as ls

    def boom(mutator):
        mutator({"list": {"가": {}}, "groups": ["그룹"]})
        raise OSError("데이터 저장 실패")
    monkeypatch.setattr(ls, "_update_data", boom)
    assert call(ls) is False


def test_delete_missing_entry_counts_as_done(monkeypatch):
    import UI.home.list_service as ls
    monkeypatch.setattr(ls, "_update_data", lambda f: f({"list": {}}))
    assert ls.delete_novel_entry("없음") is True


@pytest.mark.parametrize("dialog_name, method, attr", [
    ("EditTitleDialog", "get_new_title", "title_text"),
    ("EditActDialog", "get_new_massage", "act_massage"),
])
def test_row_edit_save_failure_warns_and_keeps_value(monkeypatch, dialog_name, method, attr):
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    import UI.home.row_widget as rw

    class D:
        def __init__(self, *a):
            pass

        def exec(self):
            return True
    setattr(D, method, lambda self: "새 값")
    monkeypatch.setattr(rw, dialog_name, D)

    def boom(mutator):
        raise OSError("데이터 저장 실패")
    monkeypatch.setattr(rw, "update_data", boom)
    warned = []
    monkeypatch.setattr(rw.QMessageBox, "warning", lambda *a: warned.append(a[1]))
    row = types.SimpleNamespace(title_text="작품", site_url="https://kakuyomu.jp/works/1", act_massage="",
                                title_lbl=types.SimpleNamespace(setText=lambda t: None))
    before = getattr(row, attr)
    fn = {"EditTitleDialog": rw.AddressRowWidget.open_edit_title_dialog,
          "EditActDialog": rw.AddressRowWidget.open_edit_act_massege_dialog}[dialog_name]
    fn(row)
    assert warned == ["저장 실패"] and getattr(row, attr) == before

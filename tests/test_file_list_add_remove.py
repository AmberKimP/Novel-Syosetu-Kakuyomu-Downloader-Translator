"""10-01 '파일 찾기'는 번역 목록에 더하고, 용어집 탭 '제거'는 그 작품 파일을 목록에서 뺀다.
번역 중에 바꿔도 진행 중인 번역(시작할 때 넘긴 목록)은 그대로다."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tests.test_glossary_work_key import store, _txt, _dialog  # noqa: E402,F401


def _browse(monkeypatch, d, paths):
    from PySide6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: (list(paths), ""))
    d.file_panel.browse_file()


def _rows(d):
    """용어집 탭 각 줄의 (글자, 버튼 글자들)."""
    from PySide6.QtWidgets import QLabel, QPushButton
    out = []
    lay = d.settings_panel.dict_list_layout
    for i in range(lay.count()):
        w = lay.itemAt(i).widget()
        if w is None:
            continue
        lbl = w.findChild(QLabel)
        out.append((lbl.text() if lbl else "", [b.text() for b in w.findChildren(QPushButton)]))
    return out


def _paths(d):
    return [os.path.basename(e["path"]) for e in d.file_entries]


def test_browse_adds_to_list(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    b = _txt(tmp_path, "Bar.txt", "Bar")
    c = _txt(tmp_path, "Baz.txt", "Baz")
    d = _dialog(monkeypatch)
    _browse(monkeypatch, d, [a])
    _browse(monkeypatch, d, [b, c])
    assert _paths(d) == ["Foo _ 1~15.txt", "Bar.txt", "Baz.txt"]
    assert d.file_path == a                      # 첫 파일은 그대로
    _browse(monkeypatch, d, [b])                 # 이미 있는 파일은 다시 넣지 않는다
    assert _paths(d) == ["Foo _ 1~15.txt", "Bar.txt", "Baz.txt"]


def test_set_files_still_replaces(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "A.txt", "A")
    b = _txt(tmp_path, "B.txt", "B")
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a])
    d.preselect_files([b])                       # 메인 창에서 넘긴 파일은 목록을 바꾼다
    assert _paths(d) == ["B.txt"]


def test_glossary_rows_have_remove_button(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    b = _txt(tmp_path, "Bar.txt", "Bar")
    d = _dialog(monkeypatch)
    assert _rows(d) == [("선택된 작품 없음", ["설정"])]   # 빈 목록에는 제거 없음
    d.file_panel.set_files([a, b])
    assert [btns for _, btns in _rows(d)] == [["설정", "제거"], ["설정", "제거"]]


def test_remove_drops_all_files_of_work(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    a2 = _txt(tmp_path, "Foo _ 16~18.txt", "Foo")
    b = _txt(tmp_path, "Bar.txt", "Bar")
    store["dictionary"] = {"Bar": {"勇者": "용사"}}
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a, b, a2])
    d.remove_work_from_list("Foo")
    assert _paths(d) == ["Bar.txt"]
    assert d.file_path == b and d.file_key == "Bar"
    assert d.current_dictionary == {"勇者": "용사"}
    assert [t for t, _ in _rows(d)] == ["Bar (1개)"]


def test_remove_last_work_empties_list(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo.txt", "Foo")
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a])
    d.remove_work_from_list("Foo")
    assert d.file_entries == [] and d.file_path == "" and d.file_key == ""
    assert d.file_panel.file_edit.text() == ""
    assert _rows(d) == [("선택된 작품 없음", ["설정"])]
    assert d.status_label.text() == "파일을 선택하세요."


def test_click_remove_button(store, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QPushButton
    a = _txt(tmp_path, "Foo.txt", "Foo")
    b = _txt(tmp_path, "Bar.txt", "Bar")
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a, b])
    lay = d.settings_panel.dict_list_layout
    first_row = lay.itemAt(0).widget()
    [rm] = [x for x in first_row.findChildren(QPushButton) if x.text() == "제거"]
    rm.click()
    assert _paths(d) == ["Bar.txt"]


def test_change_during_translation_keeps_running_list(store, tmp_path, monkeypatch):
    """번역 중 목록을 바꿔도 이미 넘긴 목록은 그대로이고, 상태 줄도 덮지 않는다."""
    a = _txt(tmp_path, "Foo.txt", "Foo")
    b = _txt(tmp_path, "Bar.txt", "Bar")
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a])
    running = list(d.file_entries)               # 시작할 때 넘긴 목록의 사본(번역 스레드가 가진 것)
    d.is_trans = True
    d.status_label.setText("청크 3/10")
    logs = []
    monkeypatch.setattr(d.log_panel, "add_log", logs.append)
    _browse(monkeypatch, d, [b])
    assert _paths(d) == ["Foo.txt", "Bar.txt"]
    assert [os.path.basename(e["path"]) for e in running] == ["Foo.txt"]
    assert d.status_label.text() == "청크 3/10"
    assert any("진행 중인 번역에는 영향 없음" in l for l in logs)
    d.remove_work_from_list("Foo")
    d.remove_work_from_list("Bar")
    assert d.file_entries == [] and d.status_label.text() == "청크 3/10"
    d.is_trans = False

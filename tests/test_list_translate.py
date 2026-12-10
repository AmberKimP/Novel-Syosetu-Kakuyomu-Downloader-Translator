import sys, os, time

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from app_state import state
import UI.home.row_widget as rw
import main.thread_pyqt as thread_pyqt
import down.down as down

_app = QApplication.instance() or QApplication([])


class _FakeWorker:
    def __init__(self, *a, **k):
        class _S:
            def connect(self, *a, **k): pass
        self.finished = _S()
    def start(self): pass


def _write(folder, name, first="테스트 작품", mtime=None):
    p = os.path.join(folder, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(f"{first}\n1-2\n(raw)\n+---+\n{first} _ 1-2\n\n본문")
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


@pytest.fixture
def out(tmp_path, monkeypatch):
    # state 에는 __delitem__ 이 없어서, 키가 없던 상태면 monkeypatch 가 되돌릴 때 실패한다.
    if "minedown_setting_src" not in state:
        state["minedown_setting_src"] = ""
    monkeypatch.setitem(state, "minedown_setting_src", str(tmp_path))
    monkeypatch.setattr(thread_pyqt, "FetchNewNumberWorker", _FakeWorker)
    return str(tmp_path)


def test_find_downloaded_txt_latest(out):
    now = time.time()
    _write(out, "테스트 작품 _ 1 ~ 5.txt", mtime=now - 100)
    new = _write(out, "테스트 작품 _ 1 ~ 9.txt", mtime=now)
    _write(out, "다른 작품 _ 1 ~ 9.txt", mtime=now + 50)
    assert rw.find_downloaded_txt("테스트 작품", "", "http://x") == new
    assert rw.find_downloaded_txt("없음", "", "http://x") is None


def test_find_by_raw_title(out):
    p = _write(out, "原題 _ 1.txt")
    assert rw.find_downloaded_txt("번역제목", "【R】原題", "http://x") == p


def test_preselect_files(out):
    from UI.trans_view import TranslateDialog
    p = _write(out, "테스트 작품 _ 1 ~ 2.txt")
    d = TranslateDialog()
    d.preselect_files([p])
    assert d.file_path == p
    assert d.file_title == "테스트 작품"
    assert d.file_panel.file_path == p


def test_row_button_no_file(out, monkeypatch):
    calls = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: calls.append(a))
    row = rw.AddressRowWidget("http://x/", title_text="테스트 작품")
    row.trans_btn.click()
    assert len(calls) == 1 and out in calls[0][2]


def test_row_button_with_file(out, monkeypatch):
    import UI.trans_view as tv
    p = _write(out, "테스트 작품 _ 1 ~ 2.txt")
    opened = []
    class Spy(tv.TranslateDialog):
        def show(self):
            opened.append(self)
    monkeypatch.setattr(tv.dialog, "TranslateDialog", Spy)  # open_translate_dialog 가 만드는 클래스
    row = rw.AddressRowWidget("http://x/", title_text="테스트 작품")
    row.trans_btn.click()
    assert len(opened) == 1 and opened[0].file_path == p


def test_empty_row_has_no_button():
    row = rw.AddressRowWidget("")
    assert not hasattr(row, "trans_btn")

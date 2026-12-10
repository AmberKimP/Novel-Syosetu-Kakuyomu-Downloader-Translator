"""메인 창 다운로드 대기열: 행을 빼거나 기록 저장이 실패해도 대기열이 끝까지 진행된다."""
from PySide6.QtWidgets import QApplication, QMessageBox

import UI.home.download_manager as dm

_app = QApplication.instance() or QApplication([])


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *a):
        for s in self.slots:
            s(*a)


class _FakeThread:
    created = []

    def __init__(self, *a, **k):
        self.finished_signal = _Signal()
        _FakeThread.created.append(self)

    def start(self):
        pass


class _Bar:
    def __getattr__(self, name):
        return lambda *a, **k: None


def _task(title):
    return {"site_url": "http://x/" + title, "start": "1", "end": "3", "title_text": title,
            "act_massage": "", "row_widget": None, "raw_title": ""}


def _manager(monkeypatch, tmp_path):
    _FakeThread.created = []
    monkeypatch.setattr(dm.thread_pyqt, "DownloadThread", _FakeThread)
    monkeypatch.setattr(dm, "update_data", lambda f: f({"list": {}}))
    monkeypatch.setattr(dm, "ThreadProgressBridge", lambda: type("B", (), {"progress_updated": _Signal()})())
    return dm.DownloadManager(None, _Bar())


def test_remove_queued_rows(monkeypatch, tmp_path):
    m = _manager(monkeypatch, tmp_path)
    row = object()
    m.add_task(_task("a"))
    m.queue.append(dict(_task("b"), row_widget=row))   # 대기 중인 행
    m.remove_tasks_by_widget(row)
    _FakeThread.created[0].finished_signal.emit(True, "")
    assert len(_FakeThread.created) == 1 and m.current_task is None


def test_save_error_does_not_stall_queue(monkeypatch, tmp_path):
    m = _manager(monkeypatch, tmp_path)
    shown = []
    monkeypatch.setattr(m, "show_message", lambda title, text: shown.append(text))

    def boom(f):
        raise OSError("disk")
    monkeypatch.setattr(dm, "update_data", boom)
    m.add_task(_task("a"))
    m.add_task(_task("b"))
    _FakeThread.created[0].finished_signal.emit(True, "")
    assert shown and "저장하지 못했습니다" in shown[0] and "disk" in shown[0]   # 사용자에게 알린다
    assert len(_FakeThread.created) == 2      # 다음 다운로드가 시작됨
    monkeypatch.setattr(dm, "update_data", lambda f: f({"list": {}}))
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert m.current_task is None


def test_deleted_row_does_not_stall_queue(monkeypatch, tmp_path):
    """다운로드 중인 행을 삭제해도(C++ 객체 삭제) 다음 다운로드가 시작된다 (리뷰 H3)."""
    import shiboken6
    from PySide6.QtWidgets import QPushButton, QWidget

    class Row(QWidget):
        def __init__(self):
            super().__init__()
            self.select_btn = QPushButton(self)
            self.last = "0"

        def set_download_state(self, text, enabled=True):
            self.select_btn.setText(text)

    m = _manager(monkeypatch, tmp_path)
    row = Row()
    m.add_task(dict(_task("a"), row_widget=row))
    m.add_task(_task("b"))
    shiboken6.delete(row)                       # 다운로드 중에 행 삭제
    assert not shiboken6.isValid(row)
    _FakeThread.created[0].finished_signal.emit(True, "", {"ok": [1, 2, 3], "failed": [], "last": 3})
    assert len(_FakeThread.created) == 2        # 다음 다운로드가 시작됨
    assert m.current_task["title_text"] == "b"


def test_row_error_does_not_stall_queue(monkeypatch, tmp_path):
    """행 갱신이 예외를 내도 대기열은 다음 작업으로 넘어간다."""
    import pytest

    class BrokenRow:
        def set_download_state(self, *a):
            if a[0] == "다운로드":
                raise RuntimeError("Internal C++ object already deleted.")

    m = _manager(monkeypatch, tmp_path)
    m.add_task(dict(_task("a"), row_widget=BrokenRow()))
    m.add_task(_task("b"))
    with pytest.raises(RuntimeError):
        _FakeThread.created[0].finished_signal.emit(True, "", {"ok": [1], "failed": [], "last": 1})
    assert len(_FakeThread.created) == 2

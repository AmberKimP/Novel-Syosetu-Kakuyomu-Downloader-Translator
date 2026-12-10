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
    monkeypatch.setattr(dm, "load_data", lambda: {"list": {}})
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
    import pytest
    m = _manager(monkeypatch, tmp_path)

    def boom():
        raise OSError("disk")
    monkeypatch.setattr(dm, "load_data", boom)
    m.add_task(_task("a"))
    m.add_task(_task("b"))
    with pytest.raises(OSError):
        _FakeThread.created[0].finished_signal.emit(True, "")
    assert len(_FakeThread.created) == 2      # 다음 다운로드가 시작됨
    monkeypatch.setattr(dm, "load_data", lambda: {"list": {}})
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert m.current_task is None

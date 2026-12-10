"""메인 창 다운로드 대기열: 모든 다운로드가 끝난 뒤에만 탐색기 창을 연다."""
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
    opened = []
    monkeypatch.setattr(dm.thread_pyqt, "DownloadThread", _FakeThread)
    monkeypatch.setattr(dm, "open_folder", opened.append)
    monkeypatch.setattr(dm, "load_data", lambda: {"list": {}})
    monkeypatch.setattr(dm.down.downin.base_data, "OUTFOLDER", str(tmp_path))
    monkeypatch.setattr(dm, "ThreadProgressBridge", lambda: type("B", (), {"progress_updated": _Signal()})())
    return dm.DownloadManager(None, _Bar()), opened


def test_folder_opens_once_after_all_downloads(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    for t in ("a", "b", "c"):
        m.add_task(_task(t))

    _FakeThread.created[0].finished_signal.emit(True, "")
    assert opened == []          # 1번째 완료: 아직 대기열 남음
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert opened == []
    _FakeThread.created[2].finished_signal.emit(True, "")
    assert opened == [str(tmp_path) + "/"]


def test_task_added_mid_batch_delays_open(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    m.add_task(_task("a"))
    m.add_task(_task("b"))   # 첫 다운로드 진행 중에 추가
    _FakeThread.created[0].finished_signal.emit(True, "")
    assert opened == []
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert len(opened) == 1


def test_failure_in_batch_still_opens_for_successes(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    m.add_task(_task("a"))
    m.add_task(_task("b"))
    _FakeThread.created[0].finished_signal.emit(False, "err")
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert len(opened) == 1


def test_all_failed_opens_nothing(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    m.add_task(_task("a"))
    _FakeThread.created[0].finished_signal.emit(False, "err")
    assert opened == []


def test_failure_last_after_success_opens_once(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    m.add_task(_task("a"))
    m.add_task(_task("b"))
    _FakeThread.created[0].finished_signal.emit(True, "")
    _FakeThread.created[1].finished_signal.emit(False, "err")
    assert opened == [str(tmp_path) + "/"]


def test_remove_queued_rows_opens_after_current(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    row = object()
    m.add_task(_task("a"))
    m.queue.append(dict(_task("b"), row_widget=row))   # 대기 중인 행
    m.remove_tasks_by_widget(row)
    _FakeThread.created[0].finished_signal.emit(True, "")
    assert len(opened) == 1 and len(_FakeThread.created) == 1


def test_outfolder_changed_mid_batch_opens_both_in_order(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    other = tmp_path / "other"
    m.add_task(_task("a"))
    m.add_task(_task("b"))
    _FakeThread.created[0].finished_signal.emit(True, "")
    monkeypatch.setattr(dm.down.downin.base_data, "OUTFOLDER", str(other))
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert opened == [str(tmp_path) + "/", str(other) + "/"]


def test_same_folder_different_spelling_opens_once(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    m.add_task(_task("a"))
    m.add_task(_task("b"))
    _FakeThread.created[0].finished_signal.emit(True, "")
    monkeypatch.setattr(dm.down.downin.base_data, "OUTFOLDER", str(tmp_path).replace("\\", "/") + "/")
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert len(opened) == 1


def test_save_error_does_not_stall_queue(monkeypatch, tmp_path):
    import pytest
    m, opened = _manager(monkeypatch, tmp_path)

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
    assert len(opened) == 1


def test_next_batch_opens_again(monkeypatch, tmp_path):
    m, opened = _manager(monkeypatch, tmp_path)
    m.add_task(_task("a"))
    _FakeThread.created[0].finished_signal.emit(True, "")
    m.add_task(_task("b"))
    _FakeThread.created[1].finished_signal.emit(True, "")
    assert len(opened) == 2

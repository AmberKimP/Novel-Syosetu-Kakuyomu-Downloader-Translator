"""작품 추가 시 제목 조회를 GUI 스레드 밖에서 한다 (리뷰 H6)."""
import copy
import types

import pytest
from PySide6.QtWidgets import QApplication

from system.data import load_data, save_data

_app = QApplication.instance() or QApplication([])


class _NoFetch:
    def __init__(self, *a):
        self.finished = types.SimpleNamespace(connect=lambda f: None)

    def start(self):
        pass

    def isRunning(self):
        return False


class _FakeTitleThread:
    created = []

    def __init__(self, url):
        self.site_url = url
        self.slots = []
        self.title_ready = types.SimpleNamespace(connect=self.slots.append)
        self.started = False
        _FakeTitleThread.created.append(self)

    def start(self):
        self.started = True

    def wait(self, *a):
        return True

    def finish(self, title):
        for s in self.slots:
            s(self.site_url, title)


@pytest.fixture
def window(monkeypatch):
    original = copy.deepcopy(load_data())
    data = load_data()
    data["list"] = {}
    save_data(data)
    import UI.home as main_ui
    import UI.home.row_widget as rw
    import UI.home.main_window as mw
    _FakeTitleThread.created = []
    monkeypatch.setattr(rw.thread_pyqt, "FetchNewNumberWorker", _NoFetch)
    monkeypatch.setattr(mw.thread_pyqt, "TitleFetchThread", _FakeTitleThread)

    def no_sync(url):
        raise AssertionError("GUI 스레드에서 제목을 조회하면 안 된다")
    monkeypatch.setattr(rw.down.downin, "CheckTitle", no_sync)
    monkeypatch.setattr(mw.QMessageBox, "information", lambda *a: None)
    w = main_ui.MainWindow(app=_app)
    yield w
    w.click_watcher.stop()
    w.hide()
    w.deleteLater()
    original.setdefault("list", {})
    original.setdefault("groups", [])
    save_data(original)


def test_add_runs_title_lookup_in_worker(window):
    w = window
    w.main_address_edit.setText("https://ncode.syosetu.com/n1234ab/")
    w.add_address_row()
    t = _FakeTitleThread.created[0]
    assert t.started and not w.add_btn.isEnabled() and "확인 중" in w.add_btn.text()
    assert "작품 A" not in load_data()["list"]     # 결과가 오기 전엔 저장하지 않는다

    t.finish("작품 A")
    assert w.add_btn.isEnabled() and w.add_btn.text() == "추가"
    assert load_data()["list"]["작품 A"]["src"] == "https://ncode.syosetu.com/n1234ab/"
    assert w.row_widgets[0].title_text == "작품 A"


def test_title_failure_uses_code_and_same_title_gets_suffix(window):
    w = window
    w.main_address_edit.setText("https://ncode.syosetu.com/n1111aa/")
    w.add_address_row()
    _FakeTitleThread.created[-1].finish("")          # 제목을 못 가져옴
    w.main_address_edit.setText("https://ncode.syosetu.com/n2222bb/")
    w.add_address_row()
    _FakeTitleThread.created[-1].finish("n1111aa")   # 우연히 같은 제목
    lst = load_data()["list"]
    assert lst["n1111aa"]["src"].endswith("n1111aa/")
    assert lst["n1111aa (2)"]["src"].endswith("n2222bb/")


def test_add_during_lookup_is_queued(window, monkeypatch):
    import UI.home.main_window as mw
    later = []
    monkeypatch.setattr(mw.QTimer, "singleShot", lambda ms, f: later.append(f))
    w = window
    w.main_address_edit.setText("https://ncode.syosetu.com/n1111aa/")
    w.add_address_row()
    # 조회 중에 검색 창에서 다른 작품 추가
    w.main_address_edit.setText("https://ncode.syosetu.com/n2222bb/")
    w.add_address_row()
    assert len(_FakeTitleThread.created) == 1
    _FakeTitleThread.created[0].finish("가")
    assert w.main_address_edit.text() == "https://ncode.syosetu.com/n2222bb/"
    later[0]()
    assert _FakeTitleThread.created[-1].site_url == "https://ncode.syosetu.com/n2222bb/"


def test_title_thread_maps_failures_to_empty(monkeypatch):
    import main.thread_pyqt as tp
    got = []
    t = tp.TitleFetchThread("u")
    t.title_ready.connect(lambda url, title: got.append(title))
    for fn in (lambda u: "  제목 ", lambda u: "error", lambda u: (_ for _ in ()).throw(ConnectionError("403"))):
        monkeypatch.setattr(tp.DOWN.downin, "CheckTitle", fn)
        t.run()
    assert got == ["제목", "", ""]


def test_papago_request_has_timeout(monkeypatch):
    import trans.trans as tr
    seen = {}

    def post(url, data=None, **k):
        seen.update(k)
        return types.SimpleNamespace(status_code=500)
    monkeypatch.setattr(tr.session, "post", post)
    assert tr.Translator("テスト") == "error"
    assert seen.get("timeout") == tr.PAPAGO_TIMEOUT == 10


def test_close_while_downloading_asks_and_stops(window, monkeypatch):
    """종료 시 다운로드 중이면 묻고, 종료하면 중지 후 스레드를 기다린다 (리뷰 H7)."""
    import UI.home.main_window as mw
    from PySide6.QtWidgets import QMessageBox
    w = window
    assert w._confirm_stop_download() is True          # 다운로드 중이 아니면 묻지 않는다

    calls = []
    monkeypatch.setattr(w.download_manager, "is_busy", lambda: True)
    monkeypatch.setattr(w.download_manager, "shutdown", lambda: calls.append("shutdown") or True)
    monkeypatch.setattr(mw.QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    assert w._confirm_stop_download() is False and calls == []
    monkeypatch.setattr(mw.QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    assert w._confirm_stop_download() is True and calls == ["shutdown"]


def test_stop_button_cancels_current_download(window, monkeypatch):
    w = window
    calls = []
    monkeypatch.setattr(w.download_manager, "current_task", {"title_text": "a"})
    monkeypatch.setattr(w.download_manager, "current_thread",
                        types.SimpleNamespace(cancel=lambda: calls.append("cancel")))
    w.bottom_bar.stop_btn.click()
    assert calls == ["cancel"] and not w.bottom_bar.stop_btn.isEnabled()


def test_several_adds_during_lookup_are_all_kept(window, monkeypatch):
    """제목 조회 중에 B, C 를 연달아 추가해도 둘 다 차례대로 추가된다 (리뷰 8)."""
    import UI.home.main_window as mw
    later = []
    monkeypatch.setattr(mw.QTimer, "singleShot", lambda ms, f: later.append(f))
    w = window
    urls = [f"https://ncode.syosetu.com/n{i}111aa/" for i in range(1, 4)]
    w.main_address_edit.setText(urls[0])
    w.add_address_row()
    for u in urls[1:] + [urls[1]]:          # B, C, (B 중복)
        w.main_address_edit.setText(u)
        w.add_address_row()
    for i in range(3):
        _FakeTitleThread.created[-1].finish(f"작품{i}")
        if later:
            later.pop(0)()
    assert [t.site_url for t in _FakeTitleThread.created] == urls
    lst = load_data()["list"]
    assert {lst[f"작품{i}"]["src"] for i in range(3)} == set(urls)


def test_add_save_error_is_reported(window, monkeypatch):
    import UI.home.main_window as mw
    warned = []
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a: warned.append(a[2]))

    def boom(title, url):
        raise OSError("locked")
    monkeypatch.setattr(mw, "save_novel_entry", boom)
    w = window
    n = len(w.row_widgets)
    w.main_address_edit.setText("https://ncode.syosetu.com/n1234ab/")
    w.add_address_row()
    _FakeTitleThread.created[-1].finish("작품")
    assert warned and "locked" in warned[0]
    assert len(w.row_widgets) == n and w.add_btn.isEnabled()


def test_close_waits_for_running_threads(window, monkeypatch):
    """도는 스레드가 있으면 창만 숨기고, 다 끝난 뒤 종료한다 (리뷰 6, 7)."""
    from PySide6.QtCore import QThread
    w = window
    done = []
    monkeypatch.setattr(w, "_shutdown_app", lambda: done.append(1))

    class Slow(QThread):
        def run(self):
            self.msleep(150)
    t = Slow()
    monkeypatch.setattr(w, "_running_threads", lambda: [t] if t.isRunning() else [])
    w.show()
    t.start()
    w.close()
    assert not w.isVisible() and done == []      # 아직 종료하지 않았다
    t.wait()
    for _ in range(50):
        QApplication.processEvents()
        if done:
            break
    assert done == [1]

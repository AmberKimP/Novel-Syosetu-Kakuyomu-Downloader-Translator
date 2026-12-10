"""목록 키(작품 제목) 충돌 (리뷰 H5): 다른 작품의 기록을 조용히 덮지 않는다."""
import copy
import types

import pytest
from PySide6.QtWidgets import QApplication

from system.data import load_data, save_data
from system.load_save import update_data
import UI.home.list_service as ls

_app = QApplication.instance() or QApplication([])


@pytest.fixture
def real_data():
    original = copy.deepcopy(load_data())
    data = load_data()
    data["list"] = {"작품": {"src": "https://kakuyomu.jp/works/1", "down": "10", "down_time": "0", "group": "읽는 중"}}
    data["dictionary"] = {}
    save_data(data)
    yield
    original.setdefault("list", {})
    original.setdefault("groups", [])
    save_data(original)


def test_unique_title():
    assert ls.unique_title({}, "가") == "가"
    assert ls.unique_title({"가": 1}, "가") == "가 (2)"
    assert ls.unique_title({"가": 1, "가 (2)": 1, "가 (3)": 1}, "가") == "가 (4)"


def test_add_same_title_gets_suffix_and_keeps_first(real_data):
    saved = ls.save_novel_entry("작품", "https://ncode.syosetu.com/n9999zz/")
    assert saved == "작품 (2)"
    lst = load_data()["list"]
    assert lst["작품"]["src"] == "https://kakuyomu.jp/works/1"     # 앞 작품 기록 그대로
    assert lst["작품"]["down"] == "10" and lst["작품"]["group"] == "읽는 중"
    assert lst["작품 (2)"]["src"] == "https://ncode.syosetu.com/n9999zz/"


def test_edit_title_to_existing_is_refused(real_data, monkeypatch):
    import UI.home.row_widget as rw
    ls.save_novel_entry("다른 작품", "https://ncode.syosetu.com/n1111aa/")

    class D:
        def __init__(self, *a):
            pass

        def exec(self):
            return True

        def get_new_title(self):
            return "작품"
    warned = []
    monkeypatch.setattr(rw, "EditTitleDialog", D)
    monkeypatch.setattr(rw.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    row = types.SimpleNamespace(title_text="다른 작품", site_url="https://ncode.syosetu.com/n1111aa/",
                                title_lbl=types.SimpleNamespace(setText=lambda t: None))
    rw.AddressRowWidget.open_edit_title_dialog(row)
    lst = load_data()["list"]
    assert warned and "이미 목록에" in warned[0]
    assert row.title_text == "다른 작품"
    assert lst["작품"]["src"] == "https://kakuyomu.jp/works/1" and "다른 작품" in lst


def test_check_title_falls_back_to_raw_when_translation_fails(monkeypatch):
    import site_web.down.down as down
    handler = types.SimpleNamespace(get_title=lambda code: "転生したら剣でした")
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (handler, "code")))
    monkeypatch.setattr(down, "Translator", lambda t, c: "error")
    assert down.CheckTitle("x") == "転生したら剣でした"
    monkeypatch.setattr(down, "Translator", lambda t, c: "전생했더니 검이었습니다")
    assert down.CheckTitle("x") == "전생했더니 검이었습니다"


class _NoFetch:
    """최신화 조회 스레드 대역: 네트워크에 나가지 않는다."""

    def __init__(self, *a):
        self.finished = types.SimpleNamespace(connect=lambda f: None)

    def start(self):
        pass

    def isRunning(self):
        return False


def test_row_title_failure_uses_work_code(monkeypatch):
    import UI.home.row_widget as rw

    def boom(url):
        raise ConnectionError("403")
    monkeypatch.setattr(rw.thread_pyqt, "FetchNewNumberWorker", _NoFetch)
    monkeypatch.setattr(rw.down.downin, "CheckTitle", boom)
    a = rw.AddressRowWidget("https://ncode.syosetu.com/n1234ab/")
    b = rw.AddressRowWidget("https://kakuyomu.jp/works/1177354054000000000")
    assert a.title_text == "n1234ab"
    assert b.title_text == "1177354054000000000"
    monkeypatch.setattr(rw.down.downin, "CheckTitle", lambda url: "error")
    c = rw.AddressRowWidget("https://ncode.syosetu.com/n5678cd/")
    assert c.title_text == "n5678cd"
    for r in (a, b, c):
        r.deleteLater()

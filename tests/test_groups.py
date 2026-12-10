"""다운로드 창(01) 그룹: 완결이면 완료 그룹에 자동으로 넣고, 완료 그룹은 최신화를 확인하지 않는다."""
import types

import pytest
from PySide6.QtWidgets import QApplication

import UI.home.list_service as ls
import UI.home.row_widget as rw


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def store(monkeypatch):
    data = {"list": {
        "가": {"src": "https://kakuyomu.jp/works/1", "down": "10"},
        "나": {"src": "https://ncode.syosetu.com/n1111aa/", "down": "5", "group": "읽는 중"},
    }}
    load = lambda: data
    save = lambda d: data.update(d)
    for mod in (ls, rw):
        monkeypatch.setattr(mod, "load_data", load, raising=False)
    monkeypatch.setattr(ls, "save_data", save)

    def update(mutator):
        res = mutator(data)
        if res is not False:
            update.saves += 1
        return res
    update.saves = 0
    monkeypatch.setattr(ls, "update_data", update)
    data["_update"] = update
    return data


def test_group_names_and_add_delete(store):
    assert ls.group_names(store) == ["완료", "읽는 중"]
    assert ls.add_group("나중에")
    assert not ls.add_group("나중에")          # 중복
    assert not ls.add_group(ls.ALL_GROUPS)     # 콤보 전용 이름
    assert ls.group_names(store) == ["완료", "나중에", "읽는 중"]   # 작품이 없는 그룹도 남는다
    assert not ls.delete_group(ls.DONE_GROUP)  # 완료는 못 지운다
    assert ls.delete_group("읽는 중")
    assert "group" not in store["list"]["나"]


def test_auto_done_respects_manual_choice(store):
    assert ls.auto_mark_done("가", "120")
    assert store["list"]["가"]["group"] == "완료" and store["list"]["가"]["total"] == "120"
    assert not ls.auto_mark_done("가", "120")  # 이미 완료
    # 손으로 완료에서 빼면 다시 자동으로 넣지 않는다
    ls.set_group("가", "")
    assert not ls.auto_mark_done("가", "120")
    assert "group" not in store["list"]["가"]
    # 손으로 다시 완료에 넣으면 기록한 전체 화수를 갱신한다
    ls.set_group("가", "완료", "121", "2026-12-01")
    assert store["list"]["가"]["total"] == "121" and "done_manual_out" not in store["list"]["가"]
    assert store["list"]["가"]["total_time"] == "2026-12-01"


def test_manual_out_only_when_leaving_done(store):
    # 완료와 상관없는 그룹 이동은 자동 완료를 막지 않는다
    ls.set_group("나", "")
    ls.set_group("나", "나중에")
    ls.set_group("나", "")
    assert "done_manual_out" not in store["list"]["나"]
    assert ls.auto_mark_done("나", "50")       # 사용자 그룹에 있어도 완료로 옮긴다
    assert store["list"]["나"]["group"] == "완료"


def test_groups_key_is_saved_to_list_file():
    from system import data_clean
    import inspect
    assert 'd.get_data("groups", [])' in inspect.getsource(data_clean)


def test_filter_by_group():
    class R:
        def __init__(self, t, g):
            self.title_text, self.group, self.shown = t, g, None
        def hide(self): self.shown = False
        def show(self): self.shown = True
    rows = [R("a", ""), R("b", "완료"), R("c", "읽는 중")]
    names = lambda g: [r.title_text for r in ls.filter_and_sort_rows(rows, "", 0, False, None, group=g)]
    assert names(ls.ALL_GROUPS) == ["a", "b", "c"]
    assert names(ls.NO_GROUP) == ["a"]
    assert names("완료") == ["b"]


def _row(monkeypatch, created, **kw):
    class FakeWorker:
        def __init__(self, *a):
            self.args, self.cb, self.running = a, None, False
            created.append(self)
            self.finished = types.SimpleNamespace(connect=lambda f: setattr(self, "cb", f))
        def __getitem__(self, i): return self.args[i]
        def start(self): self.running = True
        def isRunning(self): return self.running
        def done(self, result):
            self.running = False
            self.cb(result)
    monkeypatch.setattr(rw.thread_pyqt, "FetchNewNumberWorker", FakeWorker)
    return rw.AddressRowWidget(kw.pop("src", "https://kakuyomu.jp/works/1"), title_text="가", **kw)


def test_done_group_skips_latest_check(app, monkeypatch, store):
    created = []
    row = _row(monkeypatch, created, last="100", group="완료", total="120")
    assert created == []                       # 처음에도
    row.start_async_fetch()                    # 새로고침에도 조회하지 않는다
    assert created == [] and not row.is_loading
    assert row.now == "120" and row.get_remaining_episodes() == 20
    assert "100 / 120 화" in row.new_and_now.text()

    other = _row(monkeypatch, created, last="1")
    assert len(created) == 1                   # 그룹 없는 작품은 조회한다
    other.deleteLater(); row.deleteLater()


def test_latest_check_alone_never_moves(app, monkeypatch, store):
    """시작/새로고침 조회는 완료 그룹으로 옮기지 않는다 (다운로드가 끝났을 때만)."""
    created = []
    row = _row(monkeypatch, created, last="30")
    assert created[-1][2] is False             # 평소 조회는 완결 여부를 묻지 않는다
    created[-1].done(("30", "2026-12-01", True))
    assert row.group == "" and "group" not in store["list"]["가"]
    row.deleteLater()


def test_download_finish_moves_completed_work(app, monkeypatch, store):
    created = []
    row = _row(monkeypatch, created, last="10")
    changed = []
    row.group_changed.connect(lambda: changed.append(1))
    created[-1].done(("30", "", None))

    # 일부만 받았으면 완결이어도 옮기지 않는다
    row.update_download_info("20", "2026-12-10 10:00:00")
    row.check_done_after_download("11", "10")
    assert created[-1][2] is True              # 다운로드 직후 조회는 완결 여부도 묻는다
    created[-1].done(("30", "2026-12-01", True))
    assert row.group == "" and changed == []

    # 연재 중이면 끝까지 받아도 옮기지 않는다
    row.update_download_info("30", "2026-12-10 11:00:00")
    row.check_done_after_download("21", "20")
    created[-1].done(("30", "2026-12-01", False))
    assert row.group == ""

    # 완결 + 끝까지 받음 -> 완료 그룹
    row.check_done_after_download("21", "20")
    created[-1].done(("30", "2026-12-01", True))
    assert row.group == "완료" and changed == [1]
    assert store["list"]["가"]["group"] == "완료" and store["list"]["가"]["total"] == "30"
    assert store["list"]["가"]["total_time"] == "2026-12-01"

    # 완료 작품은 다운로드 후에도 조회하지 않는다
    n = len(created)
    row.check_done_after_download("1", "30")
    assert len(created) == n
    # 완료에서 빼면 다시 조회한다 (완결 여부는 묻지 않음)
    row.move_to_group("")
    assert row.group == "" and len(created) == n + 1 and created[-1][2] is False
    row.deleteLater()


def test_tail_only_download_is_not_full(app, monkeypatch, store):
    """처음인데 90~100화만 받았으면 끝까지 받은 것으로 보지 않는다 (조회도 안 함)."""
    created = []
    row = _row(monkeypatch, created, last="0")
    created[-1].done(("100", "", None))
    row.update_download_info("100", "2026-12-10 10:00:00")
    row.check_done_after_download("90", "0")
    assert len(created) == 1 and row.group == ""
    row.deleteLater()


def test_overlapping_fetch_is_not_replaced(app, monkeypatch, store):
    """조회 중에 새로고침/다운로드 완료가 와도 돌고 있는 스레드를 바꾸지 않고, 끝난 뒤 완결 확인을 한다."""
    created = []
    row = _row(monkeypatch, created, last="30")
    first = created[-1]
    row.start_async_fetch()                    # 새로고침: 이미 조회 중이라 새로 만들지 않는다
    row.check_done_after_download("1", "0")    # 다운로드 완료: 지금 조회가 끝난 뒤로 미룬다
    assert created == [first]
    first.done(("30", "2026-12-01", None))     # 평소 조회 결과로는 옮기지 않는다
    assert row.group == "" and len(created) == 2 and created[-1][2] is True
    assert first in row._old_workers or not first.isRunning()
    created[-1].done(("30", "2026-12-01", True))
    assert row.group == "완료"
    row.deleteLater()


def test_download_manager_triggers_done_check(monkeypatch):
    import UI.home.download_manager as dm
    calls = []
    row = types.SimpleNamespace(
        last="0",
        set_download_state=lambda *a: None,
        update_download_info=lambda *a: calls.append("info"),
        check_done_after_download=lambda start, prev: calls.append(("check", start, prev)))
    mgr = dm.DownloadManager.__new__(dm.DownloadManager)
    mgr.current_task, mgr.process_next = {"x": 1}, lambda: None
    monkeypatch.setattr(dm, "load_data", lambda: {"list": {}})
    monkeypatch.setattr(dm, "save_data", lambda d: None)
    mgr.on_finished(True, "", {"start": "1", "end": "30", "title_text": "가", "row_widget": row, "site_url": ""})
    assert calls == ["info", ("check", "1", "0")]   # 받은 범위 시작과 그 전까지 받은 화를 넘긴다


def test_new_status_checks_completed_only_when_asked(monkeypatch):
    from site_web.down import down

    class H:
        asked = 0
        def get_new_number(self, code, have):
            return (12, "2026-12-01")
        def fetch_completed(self, code):
            H.asked += 1
            return True
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (H(), "x")))
    assert down.new_status("x") == (12, "2026-12-01", None) and H.asked == 0
    assert down.new_status("x", True) == (12, "2026-12-01", True) and H.asked == 1


def test_hameln_detail_parser():
    from site_web.down.site.hameln import parse_completed_from_detail as parse
    table = "<table><tr><td>話数</td><td>{}</td></tr></table>"
    assert parse(table.format("完結 全37話")) is True
    assert parse(table.format("連載(連載中) 12話")) is False
    assert parse(table.format("短編 1話")) is True
    # 줄거리에 '完結'이 있어도 표 칸이 없으면 모른다
    assert parse("<div>【完結しました】</div>") is None
    assert parse(table.format("連載(未完結) 10話")) is False
    assert parse(table.format("連載(完結) 20話")) is True


def test_syosetu_fetch_completed():
    from site_web.down.site.syosetu import SyosetuSite

    class Res:
        def __init__(self, body): self.status_code, self._b = 200, body
        def json(self): return self._b

    class S:
        def __init__(self, bodies): self.bodies, self.urls = list(bodies), []
        def get(self, url, **kw):
            self.urls.append(url)
            return Res(self.bodies.pop(0))

    site = SyosetuSite()
    assert site.fetch_completed("n1", S([[{"allcount": 1}, {"end": 0}]])) is True
    assert site.fetch_completed("n1", S([[{"allcount": 1}, {"end": 1}]])) is False
    s = S([[{"allcount": 0}], [{"allcount": 1}, {"end": 0}]])  # 일반 API 에 없으면 18금 API
    assert site.fetch_completed("n1", s) is True and "novel18api" in s.urls[1]
    assert site.fetch_completed("n1", S([[{"allcount": 0}], [{"allcount": 0}]])) is None


def test_done_without_total_fetches_once_and_remembers(app, monkeypatch, store):
    created = []
    store["list"]["가"]["group"] = "완료"
    row = _row(monkeypatch, created, last="3", group="완료")   # 화수를 모르고 완료에 들어온 작품
    assert len(created) == 1
    created[-1].done(("40", "2026-11-30", None))
    assert row.total == "40" and store["list"]["가"]["total"] == "40"
    row.start_async_fetch()
    assert len(created) == 1 and row.now == "40"               # 이후로는 조회하지 않는다
    assert "2026-11-30" in row.new_and_now.text()
    row.deleteLater()


def test_empty_group_survives_real_save():
    """groups 는 목록 파일에 저장되어, 작품이 없는 그룹도 다시 읽을 때 남는다."""
    import copy
    from system.data import load_data, save_data
    original = copy.deepcopy(load_data())
    try:
        data = load_data()
        data["list"] = {"가": {"src": "https://kakuyomu.jp/works/1", "down": "1"}}
        save_data(data)
        assert ls.add_group("빈 그룹")
        assert "빈 그룹" in (load_data().get("groups") or [])
        assert "빈 그룹" in ls.group_names(load_data())
    finally:
        original.setdefault("list", {})
        original.setdefault("groups", [])
        save_data(original)   # 다른 테스트(메인 창 번호 고정)가 빈 목록을 쓰므로 되돌린다

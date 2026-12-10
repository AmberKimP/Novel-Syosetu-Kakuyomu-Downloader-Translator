"""다운로드 실패 경로 (리뷰 C1, M2).

- 목차 실패 / 받을 화 없음 / 전부 실패 / 병합 0개는 예외로 실패 처리된다.
- 일부 실패는 결과에 담겨 올라오고, 'down'은 start 부터 끊김 없이 받은 마지막 화만 기록한다.
- 빠진 화가 있으면 완료 그룹 자동 이동을 하지 않는다.
- 재시도는 while 루프 + 지수 백오프, 429/503 은 Retry-After 를 따르고 따로 센다.
"""
import os
import types

import pytest
from bs4 import BeautifulSoup

import site_web.down.base as base
import site_web.down.down as down
from site_web.down.base import BaseSite, DownloadError


# ---------- 공용 대역 ----------
class _Res:
    def __init__(self, status=200, text="", headers=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}


class _Label:
    def __init__(self):
        self.texts = []

    def setText(self, t):
        self.texts.append(t)


class _Clock:
    """time 모듈 대역: sleep 은 기다리지 않고 시계만 앞으로 돌린다."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s

    def monotonic(self):
        return self.now


class FakeSite(BaseSite):
    site_name = "fake"

    def __init__(self, n_episodes=5, fail=(), toc_error=None, responses=None):
        self.episodes = [{"id": str(i), "url": f"http://x/{i}"} for i in range(1, n_episodes + 1)]
        self.fail = set(fail)            # 매번 실패하는 화 id
        self.toc_error = toc_error
        self.responses = responses or {}  # id -> 응답 목록(차례대로)
        self.calls = {}

    def get_novel_info(self, novel_code, session):
        if self.toc_error:
            raise self.toc_error
        return "책 제목", self.episodes

    def request_episode(self, ep, session):
        self.calls[ep["id"]] = self.calls.get(ep["id"], 0) + 1
        queue = self.responses.get(ep["id"])
        if queue:
            r = queue.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        if ep["id"] in self.fail:
            raise ConnectionError("timeout")
        return _Res(200, f"<div><p>본문 {ep['id']}</p></div>")

    def parse_episode_content(self, html, ep, current_idx):
        el = BeautifulSoup(html, "html.parser").div
        return f"부제 {ep['id']}", el, ep["url"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    clock = _Clock()
    monkeypatch.setattr(base, "time", clock)
    monkeypatch.setattr(base.MediaHandler, "process_images", staticmethod(lambda *a, **k: False))
    backup = tmp_path / "backup"
    backup.mkdir()
    monkeypatch.setattr(base, "prepare_title_path", lambda t, raw, bd: (t, str(backup)))
    trs = tmp_path / "trs"
    trs.mkdir()
    return types.SimpleNamespace(clock=clock, trs=str(trs), backup=str(backup), tmp=tmp_path)


def _download(site, env, start=1, end=5):
    return site.download("code", start, end, env.trs, _Label(), "")


# ---------- 작은 함수 ----------
def test_contiguous_last():
    assert base.contiguous_last(1, [1, 2, 3, 5]) == 3
    assert base.contiguous_last(1, [2, 3]) == 0
    assert base.contiguous_last(10, list(range(10, 21))) == 20


def test_format_episode_ranges():
    assert base.format_episode_ranges([9, 1, 2, 3, 7, 10]) == "1~3, 7, 9~10"
    assert base.format_episode_ranges(range(1, 100, 2), limit=2).endswith("외 48개 구간")


def test_retry_after_parsing():
    assert base._retry_after_seconds(_Res(headers={"Retry-After": "7"})) == 7.0
    assert base._retry_after_seconds(_Res(headers={"Retry-After": "9999"})) == 120.0
    assert base._retry_after_seconds(_Res(headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})) == 0.0
    assert base._retry_after_seconds(_Res(headers={"Retry-After": "nonsense"})) is None
    assert base._retry_after_seconds(_Res()) is None


# ---------- base.download ----------
def test_toc_failure_raises(env):
    with pytest.raises(DownloadError, match="목차"):
        _download(FakeSite(toc_error=RuntimeError("403")), env)


def test_empty_toc_raises(env):
    with pytest.raises(DownloadError, match="에피소드를 찾지"):
        _download(FakeSite(n_episodes=0), env)


def test_start_beyond_toc_raises(env):
    with pytest.raises(DownloadError, match="받을 화가 없습니다"):
        _download(FakeSite(n_episodes=3), env, start=5, end=8)


def test_all_success(env):
    r = _download(FakeSite(), env)
    assert r["ok"] == [1, 2, 3, 4, 5] and r["failed"] == [] and r["title"] == "책 제목"
    assert len(os.listdir(env.trs)) == 5


def test_partial_failure_reported(env):
    site = FakeSite(fail={"2", "4"})
    r = _download(site, env)
    assert r["ok"] == [1, 3, 5]
    assert r["failed"] == [2, 4]
    assert "timeout" in r["errors"][2] and "재시도 3회 초과" in r["errors"][2]
    assert site.calls["2"] == 3   # 일반 오류는 3번까지


def test_episodes_missing_from_toc_are_separate_from_failures(env):
    r = _download(FakeSite(n_episodes=3), env, start=1, end=5)
    assert r["ok"] == [1, 2, 3] and r["failed"] == [] and r["missing"] == [4, 5]


def test_unexpected_exception_in_episode_is_failure(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")
    site = FakeSite(n_episodes=2)
    monkeypatch.setattr(site, "fetch_episode_common", boom)
    r = _download(site, env, 1, 2)
    assert r["ok"] == [] and r["failed"] == [1, 2] and r["errors"][1] == "bug"


# ---------- 재시도 (M2) ----------
def test_503_uses_retry_after_and_does_not_eat_normal_retries(env):
    busy = [_Res(503, headers={"Retry-After": "4"}) for _ in range(4)]
    site = FakeSite(n_episodes=1, responses={"1": busy + [ConnectionError("x"), ConnectionError("y")]})
    r = _download(site, env, 1, 1)
    assert r["ok"] == [1]                       # 503 4번 + 일반 오류 2번 뒤 성공
    assert env.clock.sleeps[:4] == [4.0] * 4    # Retry-After 를 따랐다
    assert site.calls["1"] == 7


def test_503_gives_up_after_busy_limit(env):
    site = FakeSite(n_episodes=1, responses={"1": [_Res(503) for _ in range(20)]})
    r = _download(site, env, 1, 1)
    assert r["failed"] == [1] and site.calls["1"] == BaseSite.SERVER_BUSY_RETRIES
    assert "HTTP status 503" in r["errors"][1]


def test_backoff_is_exponential_and_capped(env):
    site = FakeSite(n_episodes=1)
    assert [site._backoff(n) for n in (1, 2, 3)] == [3.0, 6.0, 12.0]
    assert site._backoff(10) == BaseSite.RETRY_BACKOFF_CAP


def test_total_retry_time_limit(env, monkeypatch):
    monkeypatch.setattr(FakeSite, "RETRY_TOTAL_LIMIT", 10.0)
    site = FakeSite(n_episodes=1, responses={"1": [_Res(429, headers={"Retry-After": "8"}) for _ in range(5)]})
    r = _download(site, env, 1, 1)
    assert r["failed"] == [1] and "재시도 시간" in r["errors"][1]
    assert site.calls["1"] == 2   # 8초 기다린 뒤 또 8초는 10초 상한을 넘는다


# ---------- down.Download ----------
@pytest.fixture
def dl(monkeypatch, tmp_path):
    out = tmp_path / "out"
    holder = {}
    merged = {"ret": True, "calls": []}

    def fake_merge(folder, out_txt, book_title):
        merged["calls"].append((out_txt, book_title))
        if merged["ret"]:
            with open(out_txt, "w", encoding="utf-8") as f:
                f.write(book_title)
        return merged["ret"]

    monkeypatch.setattr(down, "create_merged_txt", fake_merge)
    monkeypatch.setattr(down, "load_data", lambda: {})
    monkeypatch.setattr(down, "state", {"minedown_setting_src": str(out)})
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (holder["site"], "code")))
    import glossary.glossary_key as gk
    monkeypatch.setattr(gk, "record_download", lambda *a, **k: None)
    monkeypatch.chdir(tmp_path)

    def run(site_result, start=1, end=5):
        holder["site"] = types.SimpleNamespace(site_name="fake", download=lambda *a, **k: site_result)
        return down.Download("http://x", start, end, _Label(), "작품", "")

    return types.SimpleNamespace(run=run, merged=merged, out=out)


def test_download_all_failed_raises(dl):
    with pytest.raises(DownloadError, match="받은 화가 하나도"):
        dl.run({"title": "t", "ok": [], "failed": [1, 2, 3, 4, 5], "errors": {1: "503"}})
    assert dl.merged["calls"] == []


def test_download_merge_nothing_raises(dl):
    dl.merged["ret"] = False
    with pytest.raises(DownloadError, match="병합"):
        dl.run({"title": "t", "ok": [1, 2, 3, 4, 5], "failed": [], "errors": {}})


def test_download_full_success_name_and_result(dl):
    r = dl.run({"title": "t", "ok": [1, 2, 3, 4, 5], "failed": [], "errors": {}})
    assert os.path.basename(r["out_txt"]) == "작품 _ 1 ~ 5.txt"
    assert r["last"] == 5 and r["failed"] == []


def test_download_partial_hole_marks_file_name(dl):
    r = dl.run({"title": "t", "ok": [1, 2, 4, 5], "failed": [3], "errors": {3: "timeout"}})
    name = os.path.basename(r["out_txt"])
    assert name == "작품 (일부 누락) _ 1 ~ 5.txt"
    assert r["last"] == 2
    # txt 머리줄(작품명 | 범위)은 그대로: 번역·용어집이 읽는 형식
    assert dl.merged["calls"][0][1] == "작품 | 1 ~ 5"
    # 범위는 파일 이름 끝에 그대로 남아 번역 파일 고르기가 읽을 수 있다
    from system.progress import file_range
    assert file_range(r["out_txt"]) == (1, 5)


def test_download_tail_failure_uses_actual_range(dl):
    r = dl.run({"title": "t", "ok": [1, 2, 3], "failed": [4, 5], "errors": {}})
    assert os.path.basename(r["out_txt"]) == "작품 _ 1 ~ 3.txt"
    assert r["last"] == 3


# ---------- DownloadManager.on_finished ----------
class _Row:
    def __init__(self):
        self.last = "0"
        self.done_checks = []
        self.infos = []

    def set_download_state(self, *a):
        pass

    def update_download_info(self, last, when):
        self.infos.append(last)
        self.last = str(last)

    def check_done_after_download(self, start, prev_last):
        self.done_checks.append((start, prev_last))


@pytest.fixture
def mgr(monkeypatch):
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    import UI.home.download_manager as dm
    store = {"list": {"작품": {"down": "0"}}}
    saved = []
    notes = []
    def fake_update(f):
        if f(store) is not False:
            saved.append(store["list"]["작품"]["down"])
    monkeypatch.setattr(dm, "update_data", fake_update)
    from system import progress
    recorded = []
    monkeypatch.setattr(progress, "record_download", lambda url, t, last, when: recorded.append(last))

    class _Bar:
        def __getattr__(self, n):
            return lambda *a, **k: None

    m = dm.DownloadManager(None, _Bar())
    monkeypatch.setattr(m, "notify_partial_failure", lambda t, r: notes.append(m.partial_failure_text(t, r)))
    row = _Row()

    def finish(result, success=True, start="1", end="5"):
        task = {"start": start, "end": end, "title_text": "작품", "row_widget": row, "site_url": "http://x"}
        m.on_finished(success, "" if success else "boom", task, result)

    def set_down(v):
        store["list"]["작품"]["down"] = v

    return types.SimpleNamespace(finish=finish, saved=saved, notes=notes, row=row, recorded=recorded,
                                 manager=m, set_down=set_down, down=lambda: store["list"]["작품"]["down"])


def test_on_finished_full_success_records_end_and_checks_done(mgr):
    mgr.finish({"start": 1, "ok": [1, 2, 3, 4, 5], "failed": [], "errors": {}, "last": 5})
    assert mgr.saved == ["5"] and mgr.row.infos == [5] and mgr.recorded == [5]
    assert mgr.row.done_checks == [("1", "0")]
    assert mgr.notes == []


def test_on_finished_partial_records_contiguous_and_skips_done(mgr):
    mgr.finish({"start": 1, "ok": [1, 2, 4, 5], "failed": [3], "errors": {3: "HTTP status 503"}, "last": 2})
    assert mgr.saved == ["2"] and mgr.row.infos == [2] and mgr.recorded == [2]
    assert mgr.row.done_checks == []          # 빠진 화가 있으면 완료 그룹으로 옮기지 않는다
    assert len(mgr.notes) == 1
    assert "빠진 화: 3" in mgr.notes[0] and "3화: HTTP status 503" in mgr.notes[0]
    assert "2화까지" in mgr.notes[0]


def test_on_finished_first_episode_failed_keeps_record(mgr):
    mgr.finish({"start": 1, "ok": [2, 3], "failed": [1], "errors": {}, "last": 0})
    assert mgr.saved == [] and mgr.row.infos == [] and mgr.recorded == []
    assert mgr.row.done_checks == []
    assert "바꾸지 않았습니다" in mgr.notes[0]


def test_on_finished_failure_does_not_record(mgr, monkeypatch):
    import UI.home.download_manager as dm
    shown = []
    monkeypatch.setattr(dm.QMessageBox, "critical", lambda *a: shown.append(a[2]))
    mgr.finish(None, success=False)
    assert mgr.saved == [] and mgr.row.infos == [] and mgr.row.done_checks == []
    assert "boom" in shown[0]


def test_download_thread_emits_result(monkeypatch):
    import main.thread_pyqt as tp
    got = []
    fake = {"ok": [1], "failed": [], "last": 1}
    monkeypatch.setattr(tp.DOWN.downin, "Download", lambda *a, **k: fake)
    t = tp.DownloadThread("u", 1, 1, None, "t", "", "")
    t.finished_signal.connect(lambda *a: got.append(a))
    t.run()
    assert got == [(True, "", fake)]

    def boom(*a, **k):
        raise DownloadError("목차 실패")
    monkeypatch.setattr(tp.DOWN.downin, "Download", boom)
    t.run()
    assert got[-1] == (False, "목차 실패", None)


# ---------- 임시 폴더 (H1) ----------
def _site_writing(files, seen, raise_exc=None):
    """trs_path 에 화 파일을 쓰는 download 대역. 받을 때 폴더가 비어 있었는지 seen 에 남긴다."""
    def download(code, start, end, trs_path, label, raw_title, act="", **k):
        seen.append((trs_path, sorted(os.listdir(trs_path))))
        for n in files:
            with open(os.path.join(trs_path, f"{n}번_부제.txt"), "w", encoding="utf-8") as f:
                f.write(f"부제\n\n본문 {n}\n")
        if raise_exc:
            raise raise_exc
        return {"title": "t", "ok": list(files), "failed": [], "errors": {}}
    return types.SimpleNamespace(site_name="fake", download=download)


def test_temp_folder_is_fresh_and_removed(dl, monkeypatch, tmp_path):
    # 예전 방식의 고정 이름 폴더에 중단된 다운로드의 1~3화가 남아 있다
    stale = tmp_path / "temp_trs_fake_code"
    stale.mkdir()
    (stale / "1번_old.txt").write_text("old", encoding="utf-8")
    seen = []
    site = _site_writing([101, 102], seen)
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (site, "code")))
    down.Download("http://x", 101, 102, _Label(), "작품", "")
    trs_path, files_at_start = seen[0]
    assert files_at_start == []                 # 남은 파일 없이 시작
    assert os.path.abspath(trs_path) != str(stale)
    assert not os.path.exists(trs_path)         # 끝나면 지운다


def test_temp_folder_removed_on_error(dl, monkeypatch):
    seen = []
    site = _site_writing([1], seen, raise_exc=RuntimeError("중단"))
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (site, "code")))
    with pytest.raises(RuntimeError):
        down.Download("http://x", 1, 2, _Label(), "작품", "")
    assert not os.path.exists(seen[0][0])


def test_temp_folder_removed_when_all_failed(dl, monkeypatch):
    seen = []
    def download(code, start, end, trs_path, *a, **k):
        seen.append(trs_path)
        return {"title": "t", "ok": [], "failed": [1], "errors": {}}
    site = types.SimpleNamespace(site_name="fake", download=download)
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (site, "code")))
    with pytest.raises(DownloadError):
        down.Download("http://x", 1, 1, _Label(), "작품", "")
    assert not os.path.exists(seen[0])


# ---------- 다운로드 중지 (H7) ----------
import threading


def test_cancel_stops_remaining_episodes(env):
    cancel = threading.Event()

    class Site(FakeSite):
        def request_episode(self, ep, session):
            if ep["id"] == "2":
                cancel.set()            # 2화를 받는 중에 사용자가 중지
            return super().request_episode(ep, session)

    site = Site(n_episodes=20)
    with pytest.raises(base.DownloadCancelled):
        site.download("code", 1, 20, env.trs, _Label(), "", cancel_event=cancel)
    assert sum(site.calls.values()) < 20     # 남은 화는 요청하지 않았다


def test_cancel_interrupts_retry_wait(env):
    cancel = threading.Event()

    class Clock(_Clock):
        def sleep(self, s):
            super().sleep(s)
            if self.now >= 1.0:
                cancel.set()            # 재시도 대기 중에 중지
    base.time = Clock()   # env 픽스처가 monkeypatch 로 되돌린다
    site = FakeSite(n_episodes=1, responses={"1": [_Res(503) for _ in range(10)]})
    with pytest.raises(base.DownloadCancelled):
        site.download("code", 1, 1, env.trs, _Label(), "", cancel_event=cancel)
    assert site.calls["1"] == 1
    assert base.time.now < 2.0               # 3초 백오프를 끝까지 기다리지 않았다


def test_download_cancelled_before_merge(dl, monkeypatch):
    cancel = threading.Event()
    seen = []

    def download(code, start, end, trs_path, *a, cancel_event=None, **k):
        seen.append(trs_path)
        cancel_event.set()
        return {"title": "t", "ok": [1], "failed": [], "errors": {}}
    site = types.SimpleNamespace(site_name="fake", download=download)
    monkeypatch.setattr(down.SiteRegistry, "resolve", classmethod(lambda cls, s: (site, "code")))
    with pytest.raises(base.DownloadCancelled):
        down.Download("http://x", 1, 1, _Label(), "작품", "", cancel_event=cancel)
    assert dl.merged["calls"] == [] and not os.path.exists(seen[0])


def test_download_thread_cancel_reports_cancelled(monkeypatch):
    import main.thread_pyqt as tp
    got = []

    def dl(*a, cancel_event=None, **k):
        assert cancel_event.is_set()
        raise base.DownloadCancelled()
    monkeypatch.setattr(tp.DOWN.downin, "Download", dl)
    t = tp.DownloadThread("u", 1, 1, None, "t", "", "")
    t.finished_signal.connect(lambda *a: got.append(a))
    t.cancel()
    t.run()
    assert got == [(False, "다운로드를 중지했습니다.", {"cancelled": True})]


def test_on_finished_cancel_shows_no_error_and_records_nothing(mgr, monkeypatch):
    import UI.home.download_manager as dm
    shown = []
    monkeypatch.setattr(dm.QMessageBox, "critical", lambda *a: shown.append(a))
    mgr.finish({"cancelled": True}, success=False)
    assert shown == [] and mgr.saved == [] and mgr.row.done_checks == []


def test_manager_cancel_and_shutdown(monkeypatch):
    import UI.home.download_manager as dm

    class Bar:
        stopping = 0

        def __getattr__(self, n):
            return lambda *a, **k: None

        def set_stopping(self):
            Bar.stopping += 1

    class Thread:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

        def wait(self, ms):
            return True

    m = dm.DownloadManager(None, Bar())
    assert not m.is_busy() and m.cancel_current() is False
    m.current_task, m.current_thread = {"title_text": "a"}, Thread()
    m.queue.append({"title_text": "b"})
    assert m.is_busy() and m.cancel_current() and m.current_thread.cancelled and Bar.stopping == 1
    assert len(m.queue) == 1                 # 중지 버튼은 지금 작품만: 대기열은 이어서
    assert m.shutdown() is True and len(m.queue) == 0


# ---------- 코드 리뷰 후속 ----------
def test_on_finished_never_lowers_down(mgr):
    """이미 100화까지 받은 작품을 다시 받다가 5화가 빠져도 기록은 100 그대로 (리뷰 1)."""
    mgr.row.last = "100"
    mgr.set_down("100")
    mgr.finish({"start": 1, "ok": [1, 2, 3, 4] + list(range(6, 101)), "failed": [5], "errors": {}, "last": 4},
               end="100")
    assert mgr.down() == "100" and mgr.row.infos == [100]


def test_on_finished_missing_only_moves_to_done(mgr):
    """목차에 없는 화(삭제 등)만 있으면 경고 없이 완료 확인을 한다 (리뷰 3)."""
    mgr.finish({"start": 1, "ok": [1, 2, 3], "failed": [], "missing": [4, 5], "errors": {}, "last": 3})
    assert mgr.notes == [] and mgr.row.done_checks == [("1", "0")] and mgr.saved == ["3"]


def test_partial_text_lists_missing_separately(mgr):
    mgr.finish({"start": 1, "ok": [1, 3], "failed": [2], "missing": [4, 5], "errors": {}, "last": 1})
    assert "목차에 없는 화(삭제 등): 4~5" in mgr.notes[0]


def test_on_finished_save_error_is_reported(mgr, monkeypatch):
    import UI.home.download_manager as dm
    shown = []

    def boom(f):
        raise OSError("locked")
    monkeypatch.setattr(dm, "update_data", boom)
    mgr.manager.show_message = lambda title, text: shown.append(text)
    mgr.finish({"start": 1, "ok": [1, 2, 3, 4, 5], "failed": [], "errors": {}, "last": 5})
    assert shown and "locked" in shown[0]
    assert mgr.row.infos == [] and mgr.recorded == [] and mgr.row.done_checks == []


def test_progress_after_cancel_is_dropped(env):
    """중지 뒤 늦게 끝난 화는 진행률을 보내지 않는다 (리뷰 5)."""
    cancel = threading.Event()
    label = _Label()

    class Site(FakeSite):
        def request_episode(self, ep, session):
            cancel.set()
            return super().request_episode(ep, session)
    with pytest.raises(base.DownloadCancelled):
        Site(n_episodes=3).download("code", 1, 3, env.trs, label, "", cancel_event=cancel)
    assert label.texts == [] and os.listdir(env.trs) == []   # 임시 폴더에도 쓰지 않았다


def test_cancel_during_toc_fetch_raises(env):
    cancel = threading.Event()

    class Site(FakeSite):
        def get_novel_info(self, code, session):
            cancel.set()     # 목차를 받는 중(하멜른 우회 등)에 중지
            return super().get_novel_info(code, session)
    site = Site()
    with pytest.raises(base.DownloadCancelled):
        site.download("code", 1, 5, env.trs, _Label(), "", cancel_event=cancel)
    assert site.calls == {}


def test_progress_bridge_disconnected_after_finish(monkeypatch):
    import UI.home.download_manager as dm
    from PySide6.QtCore import QObject, Signal

    class Bridge(QObject):
        progress_updated = Signal(str)

    class Bar:
        texts = []

        def __getattr__(self, n):
            return lambda *a, **k: None

        def update_progress(self, text, val=None):
            Bar.texts.append(text)

    class Thread:
        def __init__(self, *a):
            self.finished_signal = types.SimpleNamespace(connect=lambda f: setattr(self, "cb", f))

        def start(self):
            pass

    monkeypatch.setattr(dm, "ThreadProgressBridge", Bridge)
    monkeypatch.setattr(dm.thread_pyqt, "DownloadThread", Thread)
    m = dm.DownloadManager(None, Bar())
    m.add_task({"site_url": "u", "start": "1", "end": "3", "title_text": "A", "act_massage": "",
                "row_widget": None, "raw_title": ""})
    bridge_a = m.progress_bridge
    thread_a = m.current_thread
    bridge_a.progress_updated.emit("10.0%")
    thread_a.cb(False, "중지", {"cancelled": True})
    bridge_a.progress_updated.emit("99.0%")     # 중지된 A의 늦은 진행률
    assert Bar.texts == ["10.0%"]


def test_partial_file_is_found_and_keyed(tmp_path):
    """'(일부 누락)' 파일도 작품 파일로 찾고, 용어집 키는 같은 작품명이다 (리뷰 2)."""
    from UI.home.row_widget import find_downloaded_txts
    from glossary.glossary_key import strip_range
    (tmp_path / "작품 (일부 누락) _ 1 ~ 100.txt").write_text("x", encoding="utf-8")
    (tmp_path / "작품 _ 101 ~ 120.txt").write_text("x", encoding="utf-8")
    (tmp_path / "작품2 _ 1 ~ 5.txt").write_text("x", encoding="utf-8")
    found = sorted(os.path.basename(p) for p in find_downloaded_txts("작품", "", str(tmp_path)))
    assert found == ["작품 (일부 누락) _ 1 ~ 100.txt", "작품 _ 101 ~ 120.txt"]
    assert strip_range("작품 (일부 누락) _ 1 ~ 100.txt") == "작품"

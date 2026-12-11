"""작품 진행 기록(DATA/progress.json)과 배치 번역 창 [18]."""
import json
import os

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from system import progress

_app = QApplication.instance() or QApplication([])

KAKU = "https://kakuyomu.jp/works/111"
NAROU = "https://ncode.syosetu.com/n1234ab/"


@pytest.fixture
def pfile(tmp_path, monkeypatch):
    path = str(tmp_path / "progress.json")
    monkeypatch.setattr(progress, "PROGRESS_FILE", path)
    return path


def _touch(path, mtime=None):
    with open(path, "w", encoding="utf-8") as f:
        f.write("x")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return str(path)


def _cache(root, name, work_key, numbers, translated):
    d = root / "trs" / "works" / name
    (d / "ep").mkdir(parents=True)
    (d / "index.json").write_text(json.dumps({
        "normal": {str(n): f"k{n}" for n in numbers}, "work_key": work_key, "book": {"normal": "책"},
    }), encoding="utf-8")
    for n in translated:
        (d / "ep" / f"k{n}.txt").write_text("번역", encoding="utf-8")
    return str(d)


# ---- 기록 ----
def test_record_download_keeps_max(pfile):
    assert progress.record_download(KAKU, "작품", 10) == "work:kakuyomu:111"
    progress.record_download(KAKU, "작품", 5)            # 앞 화를 다시 받아도 줄지 않는다
    w = progress.load_works()["work:kakuyomu:111"]
    assert w["downloaded"] == 10 and w["title"] == "작품" and w["src"] == KAKU
    assert progress.record_download("https://example.com/x", "모름", 3) == ""  # ID를 모르면 기록 안 함


def test_translation_from_cache(pfile, tmp_path):
    d = _cache(tmp_path, "w1", "work:syosetu:n1234ab", range(1, 11), [1, 2, 3, 5])
    # 4화가 빠졌으니 마지막 화(5)가 아니라 그 앞 화(3)까지 번역된 것으로 본다
    assert progress.cache_stats(d) == ("work:syosetu:n1234ab", 3, 4, "책")
    assert progress.record_translation_from_cache(d)
    w = progress.load_works()["work:syosetu:n1234ab"]
    assert (w["translated"], w["translated_count"]) == (3, 4)


def test_sync_all_and_rows(pfile, tmp_path):
    _cache(tmp_path, "w1", "work:kakuyomu:111", range(1, 21), range(1, 21))
    lst = {"카쿠 작품": {"src": KAKU, "down": "30", "down_time": "t"},
           "나로우 작품": {"src": NAROU, "down": "8"},
           "모르는 작품": {"src": "https://example.com/x", "down": "3"}}
    works = progress.sync_all(lst, str(tmp_path))
    rows = {r["title"]: r for r in progress.rows(works, lst)}
    assert set(rows) == {"카쿠 작품", "나로우 작품"}
    assert (rows["카쿠 작품"]["downloaded"], rows["카쿠 작품"]["translated"], rows["카쿠 작품"]["pending"]) == (30, 20, True)
    assert (rows["나로우 작품"]["translated"], rows["나로우 작품"]["pending"]) == (0, True)
    # 목록에서 지운 작품도 기록이 있으면 보인다
    assert any(r["key"] == "work:kakuyomu:111" for r in progress.rows(works, {}))


# ---- 파일 고르기 ----
def test_file_range():
    assert progress.file_range("C:/o/작품 _ 51 ~ 78.txt") == (51, 78)
    assert progress.file_range("작품 _ 78.txt") == (78, 78)
    assert progress.file_range("작품_2.txt") is None


def test_pick_files_covers_untranslated(tmp_path):
    a = _touch(tmp_path / "작품 _ 1 ~ 50.txt", 100)
    b = _touch(tmp_path / "작품 _ 1 ~ 78.txt", 200)
    c = _touch(tmp_path / "작품 _ 79 ~ 90.txt", 300)
    assert progress.pick_files([a, b, c], 40, 90) == [b, c]
    assert progress.pick_files([a, b, c], 78, 90) == [c]
    assert progress.pick_files([a, b, c], 90, 90) == []
    d = _touch(tmp_path / "작품.txt", 400)
    assert progress.pick_files([d], 0, 5) == [d]       # 범위를 모르면 최근 파일


# ---- 배치 창 ----
def test_batch_dialog_filter_and_send(pfile, tmp_path, monkeypatch):
    from UI.trans_view import batch_dialog
    import UI.trans_view as trans_view
    lst = {"카쿠 작품": {"src": KAKU, "down": "30"}, "나로우 작품": {"src": NAROU, "down": "8"}}
    progress.sync_all(lst, str(tmp_path))
    progress.record_translation("work:syosetu:n1234ab", 8, 8)
    monkeypatch.setattr(progress, "sync_all", lambda *a, **k: progress.load_works())
    monkeypatch.setattr(progress, "rows", lambda works=None, list_data=None, _r=progress.rows: _r(works, lst))
    f1 = _touch(tmp_path / "카쿠 작품 _ 1 ~ 30.txt")
    monkeypatch.setattr("UI.home.row_widget.find_downloaded_txts",
                        lambda title, raw, outfolder=None: [f1] if title == "카쿠 작품" else [])
    monkeypatch.setattr("glossary.glossary_key.record_download", lambda *a, **k: "")
    sent = []
    monkeypatch.setattr(trans_view, "open_translate_dialog", lambda parent, paths: sent.append(paths))

    d = batch_dialog.BatchTranslateDialog()
    try:
        from UI import ui_codes
        assert ui_codes.code_of(d) == "18"
        assert [r["title"] for r in d._rows] == ["나로우 작품", "카쿠 작품"]
        assert d.table.item(1, batch_dialog.COL_STATE).text().startswith("추가 번역 가능 (+30")
        # 기본 보기: 추가 번역 가능한 작품만 (18-01)
        assert d.current_view() == batch_dialog.VIEW_PENDING
        assert ui_codes.button_code(d.view_buttons[batch_dialog.VIEW_PENDING]) == "18-b01"
        assert d.table.isRowHidden(0) and not d.table.isRowHidden(1)
        d.set_view(batch_dialog.VIEW_DONE)          # 번역 완료: 8화까지 받고 8화까지 번역한 나로우 작품만
        assert not d.table.isRowHidden(0) and d.table.isRowHidden(1)
        assert "번역 완료 1개" in d.summary_lbl.text() and "표시 1개" in d.summary_lbl.text()
        d.set_view(batch_dialog.VIEW_PENDING)
        d.show()
        d.translate_all()
        assert sent == [[f1]]
        assert not d.isVisible()                    # 번역창을 열면 배치 번역 창은 닫는다 (18-07 체크 항목 번역·18-08 전체 번역)
        d.show()
        d.set_view(batch_dialog.VIEW_ALL)
        assert not d.table.isRowHidden(0) and not d.table.isRowHidden(1)
        d.table.item(0, batch_dialog.COL_CHECK).setCheckState(Qt.CheckState.Checked)
        monkeypatch.setattr(batch_dialog.QMessageBox, "information", lambda *a, **k: None)
        d.translate_checked()                       # 파일 없는 작품만 체크: 번역창을 열지 않는다
        assert sent == [[f1]]
        assert d.isVisible()                        # 번역창을 열지 않았으면 닫지 않는다
    finally:
        d.deleteLater()


def test_download_finish_records_progress(pfile, monkeypatch):
    import UI.home.download_manager as dm

    class _Bar:
        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setattr(dm, "update_data", lambda f: f({"list": {"작품": {"src": KAKU, "down": "0"}}}))
    m = dm.DownloadManager(None, _Bar())
    m.on_finished(True, "", {"site_url": KAKU, "start": "1", "end": "12", "title_text": "작품", "row_widget": None})
    assert progress.load_works()["work:kakuyomu:111"]["downloaded"] == 12


def test_sync_old_translations_from_merged_txt(pfile, tmp_path):
    txt = tmp_path / "epub" / "txt"
    txt.mkdir(parents=True)
    _touch(txt / "카쿠 작품_번역 _ 1 ~ 25.txt")
    _touch(txt / "카쿠 작품_번역 _ 1 ~ 12.txt")
    _touch(txt / "다른 작품_번역 _ 1 ~ 99.txt")
    _touch(txt / "카쿠 작품_번역 _ 27 ~ 29.txt")   # 26화가 빠짐: 25까지만
    # 화 캐시가 있는 작품은 100화 단위 권 파일(1 ~ 100)로 부풀리지 않는다
    _cache(tmp_path, "w2", "work:syosetu:n1234ab", range(1, 41), range(1, 41))
    _touch(txt / "나로우 작품_번역 _ 1 ~ 100.txt")
    lst = {"카쿠 작품": {"src": KAKU, "down": "30"}, "나로우 작품": {"src": NAROU, "down": "40"}}
    works = progress.sync_all(lst, str(tmp_path))
    assert works["work:kakuyomu:111"]["translated"] == 25
    assert works["work:syosetu:n1234ab"]["translated"] == 40


def test_unreadable_progress_file_not_overwritten(pfile):
    with open(pfile, "w", encoding="utf-8") as f:
        f.write("{깨짐")
    progress.record_download(KAKU, "작품", 3)
    assert open(pfile, encoding="utf-8").read() == "{깨짐"
    assert progress.load_works() == {}


# ---- 번역 오류 열 ----
def test_record_translation_failures_per_folder(pfile):
    key = "work:syosetu:n1234ab"
    progress.record_translation_failures(key, "ai_a_1 ~ 100", 3, when="2026-12-10 10:00:00")
    progress.record_translation_failures(key, "ai_a_101 ~ 200", 2, when="2026-12-10 11:00:00")
    total, detail = progress.failures_of(progress.load_works()[key])
    assert total == 5 and detail[0] == ("ai_a_101 ~ 200", 2, "2026-12-10 11:00:00")  # 최근 순
    progress.record_translation_failures(key, "ai_a_1 ~ 100", 0)          # 고치면 그 폴더 기록만 지운다
    assert progress.failures_of(progress.load_works()[key])[0] == 2
    progress.record_translation_failures(key, "ai_a_101 ~ 200", 0)
    assert "failed_chunks" not in progress.load_works()[key]
    progress.record_translation_failures("work:kakuyomu:999", "x", 0)     # 기록 없는 작품의 0은 만들지 않는다
    assert "work:kakuyomu:999" not in progress.load_works()


def test_failed_json_updates_work_record(pfile, tmp_path):
    """청크 폴더의 failed.json 이 바뀌면(번역 끝·청크 탭 수정) 작품 기록의 실패 청크 수도 같이 바뀐다."""
    from trans.trans_ai import chunk_utils
    from trans.trans_ai.episode_cache import PLAN_FILE
    work_dir = _cache(tmp_path, "w1", "work:syosetu:n1234ab", [1], [1])
    ai_dir = tmp_path / "ai_dir_1 ~ 3"
    ai_dir.mkdir()
    (ai_dir / PLAN_FILE).write_text(json.dumps({"work_dir": work_dir, "chunks": {}}), encoding="utf-8")
    chunk_utils.update_failed(str(ai_dir), {2: "원문2", 3: "원문3"}, set())
    w = progress.load_works()["work:syosetu:n1234ab"]
    assert progress.failures_of(w)[0] == 2
    chunk_utils.clear_failed_chunk(str(ai_dir), 2)
    assert progress.failures_of(progress.load_works()["work:syosetu:n1234ab"])[0] == 1
    chunk_utils.update_failed(str(ai_dir), {}, {3})
    assert progress.failures_of(progress.load_works()["work:syosetu:n1234ab"])[0] == 0
    # 화 캐시 없이 번역한 폴더(계획 없음)는 기록하지 않는다
    plain = tmp_path / "plain"
    plain.mkdir()
    chunk_utils.update_failed(str(plain), {1: "x"}, set())


def test_batch_dialog_error_column(pfile, tmp_path, monkeypatch):
    from UI.trans_view import batch_dialog
    lst = {"카쿠 작품": {"src": KAKU, "down": "30"}, "나로우 작품": {"src": NAROU, "down": "8"}}
    progress.sync_all(lst, str(tmp_path))
    progress.record_translation_failures("work:kakuyomu:111", "ai_카쿠_1 ~ 30", 4, when="2026-12-10 12:00:00")
    monkeypatch.setattr(progress, "sync_all", lambda *a, **k: progress.load_works())
    monkeypatch.setattr(progress, "rows", lambda works=None, list_data=None, _r=progress.rows: _r(works, lst))
    d = batch_dialog.BatchTranslateDialog()
    try:
        assert d.table.horizontalHeaderItem(batch_dialog.COL_ERROR).text() == "번역 오류"
        kaku = d.table.item(1, batch_dialog.COL_ERROR)
        assert kaku.text() == "실패 청크 4개"
        assert "ai_카쿠_1 ~ 30: 4개" in kaku.toolTip() and "2026-12-10 12:00:00" in kaku.toolTip()
        assert d.table.item(0, batch_dialog.COL_ERROR).text() == "-"
        assert "번역 오류 1개" in d.summary_lbl.text()
    finally:
        d.deleteLater()


# ---------- 실패 청크가 남은 작품 ----------
def test_folder_range_and_retry_files(tmp_path):
    assert progress.folder_range("ai_down_제목_1 ~ 225_10000") == (1, 225)
    assert progress.folder_range("ai_down_제목_50_10000") == (50, 50)
    assert progress.folder_range("ai_down_제목") is None
    a = tmp_path / "제목 _ 1 ~ 225.txt"; a.write_text("x", encoding="utf-8")
    b = tmp_path / "제목 _ 226 ~ 300.txt"; b.write_text("x", encoding="utf-8")
    detail = [("ai_down_제목_1 ~ 225_10000", 3, "")]
    assert progress.pick_retry_files([str(a), str(b)], detail) == [str(a)]


def test_failed_work_needs_work_even_if_fully_translated():
    from UI.trans_view import batch_dialog
    done = {"pending": False, "failed": 0, "downloaded": 10}
    failed = {"pending": False, "failed": 2, "downloaded": 10}
    assert not batch_dialog.needs_work(done) and batch_dialog.needs_work(failed)
    assert batch_dialog.row_visible(failed, batch_dialog.VIEW_PENDING)
    assert not batch_dialog.row_visible(failed, batch_dialog.VIEW_DONE)
    assert batch_dialog.row_visible(done, batch_dialog.VIEW_DONE)



def test_batch_dialog_check_error_rows(monkeypatch):
    """'번역 오류 있는 항목 모두 체크': 실패 청크가 남은 작품만 체크하고, 다른 체크는 그대로 둔다."""
    from UI.trans_view import batch_dialog
    from UI import ui_codes

    def row(title, failed=0, pending=False):
        return {"title": title, "downloaded": 10, "translated": 10 if not pending else 5, "translated_count": 10,
                "pending": pending, "failed": failed, "failed_detail": []}
    rows = [row("오류 작품", failed=3), row("새 화 작품", pending=True), row("오류 작품2", failed=1), row("완료 작품")]
    monkeypatch.setattr(progress, "sync_all", lambda *a, **k: {})
    monkeypatch.setattr(progress, "rows", lambda works=None, list_data=None: [dict(r) for r in rows])
    d = batch_dialog.BatchTranslateDialog()
    try:
        assert d.check_errors_btn.text() == "번역 오류 있는 항목 모두 체크" and d.check_errors_btn.isEnabled()
        assert ui_codes.button_code(d.view_buttons[batch_dialog.VIEW_PENDING]) == "18-b01"
        assert ui_codes.button_code(d.trans_all_btn) == "18-b08"           # 기존 번호 그대로
        assert ui_codes.button_code(d.check_errors_btn) == "18-b09"        # 새 버튼은 맨 뒤 번호
        d.table.item(1, batch_dialog.COL_CHECK).setCheckState(Qt.CheckState.Checked)
        d.set_view(batch_dialog.VIEW_DONE)                                # 오류 작품이 숨은 보기
        d.check_errors_btn.click()
        assert d.current_view() == batch_dialog.VIEW_PENDING              # 체크한 작품이 보이도록
        assert [r["title"] for r in d.checked_rows()] == ["오류 작품", "새 화 작품", "오류 작품2"]
    finally:
        d.deleteLater()
    rows[:] = [row("완료 작품")]
    d = batch_dialog.BatchTranslateDialog()
    try:
        assert not d.check_errors_btn.isEnabled()                         # 번역 오류 작품이 없으면 누를 수 없다
    finally:
        d.deleteLater()

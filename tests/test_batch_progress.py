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
        assert ui_codes.button_code(d.view_buttons[batch_dialog.VIEW_PENDING]) == "18-01"
        assert d.table.isRowHidden(0) and not d.table.isRowHidden(1)
        d.set_view(batch_dialog.VIEW_DONE)          # 번역 완료: 8화까지 받고 8화까지 번역한 나로우 작품만
        assert not d.table.isRowHidden(0) and d.table.isRowHidden(1)
        assert "번역 완료 1개" in d.summary_lbl.text() and "표시 1개" in d.summary_lbl.text()
        d.set_view(batch_dialog.VIEW_PENDING)
        d.translate_all()
        assert sent == [[f1]]
        d.set_view(batch_dialog.VIEW_ALL)
        assert not d.table.isRowHidden(0) and not d.table.isRowHidden(1)
        d.table.item(0, batch_dialog.COL_CHECK).setCheckState(Qt.CheckState.Checked)
        monkeypatch.setattr(batch_dialog.QMessageBox, "information", lambda *a, **k: None)
        d.translate_checked()                       # 파일 없는 작품만 체크: 번역창을 열지 않는다
        assert sent == [[f1]]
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

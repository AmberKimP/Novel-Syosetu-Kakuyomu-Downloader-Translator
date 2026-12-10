"""번역 후 EPUB 생성: 표준 출력 인코딩 때문에 EPUB이 만들어지지 않던 문제."""
import contextlib
import io
import logging
import os
import sys

import pytest

import down.down as down
from trans.trans_ai import chunk_utils

SAMPLE = "테스트 작품_번역\n1 ~ 2\n+---+\n1화 시작\n첫 줄입니다.\n「대사」\n+---+\n2화\n둘째 화 본문.\n"


@contextlib.contextmanager
def cp949_stdout():
    # 콘솔/파이프에 연결된 Windows exe 와 같은 상태: cp949, errors='strict'.
    # pytest 는 테스트 본문 직전에 sys.stdout 을 캡처 스트림으로 다시 바꾸므로 fixture 가 아니라 본문에서 바꾼다.
    saved = sys.stdout
    sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp949", errors="strict")
    try:
        yield
    finally:
        sys.stdout = saved


@pytest.fixture
def outfolder(tmp_path, monkeypatch):
    monkeypatch.setattr(down.downin.base_data, "OUTFOLDER", str(tmp_path))
    return tmp_path


def test_print_progress_survives_cp949_stdout():
    with cp949_stdout():
        down.print_progress(1, 2, "EPUB 변환")   # █/░ 는 cp949 로 못 쓴다


def test_epub_created_with_cp949_stdout(outfolder):
    with cp949_stdout():
        ok = down.create_epub_from_merged_txt(txt_value=SAMPLE, RAW=False)
    assert ok is True
    assert os.path.exists(outfolder / "epub" / "테스트 작품_번역 _ 1 ~ 2.epub")


def test_emit_logs_exception_to_app_log(monkeypatch, outfolder, caplog):
    def boom(**kw):
        raise RuntimeError("변환 오류")
    monkeypatch.setattr(down, "create_epub_from_merged_txt", boom)
    with caplog.at_level(logging.WARNING, logger="app.epub"):
        with pytest.raises(RuntimeError):
            chunk_utils.emit_translation_output(SAMPLE, False)
    assert any("EPUB 생성 중 예외" in r.getMessage() and r.exc_info for r in caplog.records)


def test_emit_logs_false_result(monkeypatch, outfolder, caplog):
    monkeypatch.setattr(down, "create_epub_from_merged_txt", lambda **kw: False)
    with caplog.at_level(logging.WARNING, logger="app.epub"):
        assert chunk_utils.emit_translation_output(SAMPLE, False) is False
    assert any("EPUB 생성 실패" in r.getMessage() for r in caplog.records)


def test_rebuild_failure_is_logged(monkeypatch, tmp_path, caplog):
    from trans.trans_ai import change_translator
    backup = tmp_path / "ai_down_테스트_1 ~ 2_10000"
    backup.mkdir()
    (backup / "1.txt").write_text("본문", encoding="utf-8")

    def boom(*a, **k):
        raise RuntimeError("변환 오류")
    monkeypatch.setattr(change_translator, "emit_translation_output", boom)
    with caplog.at_level(logging.ERROR, logger="app.epub"):
        assert change_translator.Change_file(str(backup), chunk=10000) == ""
    assert any("EPUB 재생성 실패" in r.getMessage() and r.exc_info for r in caplog.records)

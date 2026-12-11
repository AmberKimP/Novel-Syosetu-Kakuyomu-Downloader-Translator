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


def test_translated_epub_goes_to_subfolder(outfolder):
    # 번역 결과는 RAW 형식이어도 번역 폴더로: 같은 이름의 원문 EPUB을 덮어쓰지 않는다
    raw_text = "작품\n작가\n(raw)\n+---+\n1화\n본문\n"
    assert down.create_epub_from_merged_txt(txt_value=raw_text, RAW=True) is True
    assert down.create_epub_from_merged_txt(txt_value=raw_text, RAW=True, translated=True) is True
    assert os.path.exists(outfolder / "epub" / "작품 _ 작가.epub")
    assert os.path.exists(outfolder / "epub" / "번역" / "작품 _ 작가.epub")


def test_manual_conversion_of_translated_txt_goes_to_subfolder(outfolder):
    txt_dir = outfolder / "epub" / "txt"
    txt_dir.mkdir(parents=True)
    src = txt_dir / "작품 _ 1 ~ 2.txt"
    src.write_text(SAMPLE, encoding="utf-8")
    assert down.is_translated_txt(str(src))
    assert not down.is_translated_txt(str(outfolder / "작품.txt"))
    assert down.create_epub_from_merged_txt(str(src)) is True
    assert os.path.exists(outfolder / "epub" / "번역" / "테스트 작품_번역 _ 1 ~ 2.epub")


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


def test_plain_txt_keeps_all_chapters(outfolder, monkeypatch):
    # 앱 형식(+---+)이 아닌 일반 TXT: 예전에는 장이 0개가 되어 본문이 통째로 빠졌다
    monkeypatch.chdir(outfolder)
    import xml.dom.minidom
    import zipfile
    src = outfolder / "평범한 소설 1-2.txt"
    src.write_text("﻿## 프롤로그: 시작\n\n첫 줄 & 둘째.\n\n========\n\n## 제1장: 끝\n\n마지막 줄.\n", encoding="utf-8")
    assert down.create_epub_from_merged_txt(str(src)) is True
    with zipfile.ZipFile(outfolder / "epub" / "평범한 소설 1-2.epub") as z:
        chapters = sorted(n for n in z.namelist() if "chapter_" in n)
        assert len(chapters) == 2
        for n in chapters:
            xml.dom.minidom.parseString(z.read(n))  # 맨 & 가 있으면 여기서 깨진다
        body = "".join(z.read(n).decode("utf-8") for n in chapters)
    assert "프롤로그: 시작" in body and "제1장: 끝" in body
    assert "첫 줄 &amp; 둘째." in body and "마지막 줄." in body
    assert "========" not in body and "## " not in body

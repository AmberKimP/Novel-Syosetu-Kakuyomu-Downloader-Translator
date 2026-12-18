"""사람이 읽는 로그 개선(A3~A7) 검사."""
import datetime
import logging
import os
import time

import pytest
from PySide6.QtWidgets import QApplication, QCheckBox, QHBoxLayout, QLabel, QMessageBox, QPushButton, QWidget

from ai import usage as ai_usage
from system import trans_log, debug_log
from trans.trans_ai import chunk_translator as ct
from trans.trans_ai.pipeline import work_tag, _chunk_logger
from glossary import glossary_text


# ---- A3 (a) 보관 기한 ----
def test_prune_backups_by_age_and_size(tmp_path):
    now = datetime.datetime(2026, 12, 19, 12, 0, 0)

    def mk(name, age_days, size):
        p = tmp_path / name
        p.write_bytes(b"x" * size)
        t = now.timestamp() - age_days * 86400
        os.utime(p, (t, t))

    mk("translate_old.log", 31, 10)
    mk("translate_a.log", 5, 60)
    mk("translate_b.log", 3, 60)
    mk("translate.log", 100, 10)   # 현재 파일은 건드리지 않는다
    removed = trans_log.prune_backups(str(tmp_path), now, keep_days=30, max_bytes=100)
    left = sorted(os.listdir(tmp_path))
    assert removed == 2 and left == ["translate.log", "translate_b.log"]  # 기한 지난 것 + 용량 넘어 가장 오래된 것


def test_trim_crash_log(tmp_path):
    p = tmp_path / "crash.log"
    p.write_bytes(b"old line\n" * 200 + b"last\n")
    assert debug_log.trim_crash_log(str(p), max_bytes=1000, keep_bytes=100) is True
    data = p.read_bytes()
    assert len(data) <= 100 and data.endswith(b"last\n") and data.startswith(b"old line")
    assert debug_log.trim_crash_log(str(p), max_bytes=1000, keep_bytes=100) is False


# ---- A3 (b) 작품 이름표 ----
def test_work_tag_and_chunk_logger():
    assert work_tag(2, "이세계 식당_1 ~ 127") == "#2 이세계 식당_1 ~"
    out = []
    _chunk_logger(out.append, "#2 이세계")("[467 - m] [0] [시도 1/3] 번역 시작")
    assert out == ["[#2 이세계] [467 - m] [0] [시도 1/3] 번역 시작"]
    f = out.append
    assert _chunk_logger(f, "") is f   # 작품이 하나면 그대로


# ---- A3 (c) 오류 요약 ----
def test_error_summary():
    e = Exception("503 UNAVAILABLE. {'error': {'code': 503, 'message': 'overloaded', 'status': 'UNAVAILABLE'}}")
    assert ct._short_err(e) == "서버 혼잡(503)"
    assert ct._err_text(e) == "서버 혼잡(503)"
    assert glossary_text._short_err(e) == "서버 혼잡(503)"
    assert trans_log.summarize_api_error("429 RESOURCE_EXHAUSTED. quota") == "한도 초과(429)"
    assert trans_log.summarize_api_error("연결이 끊겼습니다") is None


# ---- A4 클릭 로그 ----
@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    return a


def test_click_label_mnemonic_and_toggle(app):
    from UI import ui_codes
    w = QWidget()
    lay = QHBoxLayout(w)
    lbl = QLabel("자동 저장")
    sw = QCheckBox()
    sw.setCheckable(True)
    lay.addWidget(lbl)
    lay.addWidget(sw)
    w.show()
    app.processEvents()
    assert ui_codes.click_label(sw) == "(아이콘: 자동 저장) → 켬"
    sw.setChecked(True)
    assert ui_codes.click_label(sw).endswith("→ 끔")
    sw.setAccessibleName("고급 모드")
    assert ui_codes.click_label(sw) == "(아이콘: 고급 모드) → 끔"
    assert ui_codes.click_label(QPushButton("&Yes")) == "Yes"
    assert ui_codes.click_label(QPushButton("A && B")) == "A & B"
    w.close()


def test_click_window_title_dialog_inherits_parent(app, monkeypatch):
    from UI import ui_codes

    class TstOwner(QWidget):
        pass

    monkeypatch.setitem(ui_codes.WINDOW_CODES, "TstOwner", ("F9", "소유창"))
    owner = TstOwner()
    owner.setWindowTitle("[F9] 소유창 - v1.2.3")
    box = QMessageBox(owner)
    box.setWindowTitle("용어집 자동 생성 중")
    yes = box.addButton("예", QMessageBox.ButtonRole.YesRole)
    assert ui_codes.click_window_title(yes) == "[F9] 소유창 › 용어집 자동 생성 중"
    assert ui_codes._clean_title("[01] MINE DOWNLOADER - v1.1.27") == "[01] MINE DOWNLOADER"


# ---- A5 중지 안내 ----
def test_waiting_note(monkeypatch):
    from system import events
    monkeypatch.setattr(events, "enabled", lambda: False)
    assert trans_log.waiting_note() == ""
    monkeypatch.setattr(events, "enabled", lambda: True)
    monkeypatch.setattr(events, "inflight", lambda: [])
    assert trans_log.waiting_note() == ""
    monkeypatch.setattr(events, "inflight", lambda: [
        {"span": 1, "name": "ai.req", "age_s": 12.4}, {"span": 2, "name": "ai.req", "age_s": 80.0},
        {"span": 3, "name": "net.req", "age_s": 500.0}])
    note = trans_log.waiting_note()
    assert "2개" in note and "80초" in note


# ---- A7 사용량 ----
def test_usage_no_per_request_line_but_summary(caplog):
    ai_usage._current_run.set(None)
    run = ai_usage.start_run()
    with caplog.at_level(logging.INFO, logger="app.usage"):
        ai_usage.record("gemini-3.5-flash-lite", {"prompt_token_count": 100, "candidates_token_count": 50})
        assert "실행누적" not in caplog.text and "요청 model=" not in caplog.text
        run.log_summary("번역", 1)
    assert "번역 완료 요약: 요청 1 / 실패 1 / 비용 $" in caplog.text and "출력 토큰 50" in caplog.text


def test_usage_log_handler_removed():
    names = [type(h).__name__ for h in debug_log.get_logger().handlers]
    assert "_DailyFileHandler" in names or not names
    assert all(getattr(h, "_prefix", "app") != "usage" for h in debug_log.get_logger().handlers)


@pytest.fixture(autouse=True)
def _reset_run():
    yield
    ai_usage._current_run.set(None)

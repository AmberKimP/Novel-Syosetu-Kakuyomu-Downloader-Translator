import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from system import trans_log
from UI.trans_view import log_panel as lp


def test_log_window_shows_last_100_lines(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    written = []
    monkeypatch.setattr(trans_log, "write", written.append)
    panel = lp.LogPanel()
    for i in range(300):
        panel.add_log(f"줄 {i}")
    doc = panel.log_edit.document()
    assert doc.blockCount() == lp.DISPLAY_LINES
    assert "줄 299" in doc.toPlainText() and "줄 199" not in doc.toPlainText()
    assert len(written) == 300  # 파일에는 전부 기록
    panel.filter_logs("전체")
    assert panel.log_edit.document().blockCount() == lp.DISPLAY_LINES

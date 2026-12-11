"""Windows 종료 요청: 로그를 남기고 번역 중이면 짧게 정리한다 (종료를 막지 않는다)."""
import logging
import types

from UI.home.main_window import MainWindow


class _Dlg:
    def __init__(self, is_trans):
        self.is_trans = is_trans
        self.stopped_with = None

    def _auto_glossary_running(self):
        return False

    def stop_for_exit(self, timeout_ms=20000):
        self.stopped_with = timeout_ms
        return True


def _call(dlg, caplog):
    stub = types.SimpleNamespace(_translate_dialog=dlg)
    with caplog.at_level(logging.WARNING, logger="app"):
        logging.getLogger("app").addHandler(caplog.handler)
        try:
            MainWindow.on_os_session_end(stub, None)
        finally:
            logging.getLogger("app").removeHandler(caplog.handler)
    return caplog.text


def test_session_end_stops_running_translation_briefly(caplog):
    dlg = _Dlg(is_trans=True)
    text = _call(dlg, caplog)
    assert dlg.stopped_with == 3000
    assert "Windows 종료/로그오프 요청 받음 (번역 중=True)" in text
    assert "정리 완료" in text


def test_session_end_idle_only_logs(caplog):
    dlg = _Dlg(is_trans=False)
    text = _call(dlg, caplog)
    assert dlg.stopped_with is None
    assert "번역 중=False" in text

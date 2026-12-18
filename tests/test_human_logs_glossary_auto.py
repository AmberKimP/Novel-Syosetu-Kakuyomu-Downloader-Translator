"""glossary_auto: 작품마다 done 이벤트, 끝에 end 요약 (A5 중지 안내 포함)."""
import pytest
from PySide6.QtWidgets import QApplication

from glossary import glossary_auto
from system import events


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_done_and_end_events(app, monkeypatch):
    got = []
    monkeypatch.setattr(events, "emit", lambda evt, **kw: got.append((evt, kw)))
    r = glossary_auto.GlossaryAutoRunner([("k", "작품", [])], "m", 10, 0)
    r.running = True
    r.current = ("k", "작품")
    r.session_id = "glossary_auto_x"
    monkeypatch.setattr(glossary_auto.QTimer, "singleShot", staticmethod(lambda *a: None))
    r._on_done({}, None)
    done = [kw for e, kw in got if e == "glossary_auto.done"]
    assert done and done[0]["sid"] == "glossary_auto_x" and done[0]["result"] == "empty" and done[0]["terms"] == 0
    r._finish()
    end = [kw for e, kw in got if e == "glossary_auto.end"]
    assert end and end[0]["empty"] == 1 and end[0]["cancelled"] is False


def test_cancel_message_has_waiting_note(app, monkeypatch):
    from system import trans_log
    monkeypatch.setattr(events, "emit", lambda *a, **k: None)
    monkeypatch.setattr(events, "snapshot", lambda *a, **k: None)
    monkeypatch.setattr(trans_log, "waiting_note", lambda: " 응답을 기다리는 AI 요청 2개 (가장 오래 30초)")
    r = glossary_auto.GlossaryAutoRunner([], "m", 10, 0)
    r.running = True
    r.extract_thread = object()
    msgs = []
    r.log.connect(msgs.append)
    r.cancel()
    assert msgs and "AI 요청 2개" in msgs[0]

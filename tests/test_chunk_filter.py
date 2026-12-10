"""작업 현황 청크 카드 보기 필터 (전체 / 완료 제외 / 진행 중 / 에러 발생)."""
import pytest

from UI.trans_view import chunk_log_ui as cl


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _session(app):
    w = cl.ChunkSessionWidget("s", "번역", "t", {})
    w.set_chunks([
        {"idx": 1, "source": "a", "status": "완료", "result": "A"},
        {"idx": 2, "source": "b", "status": "진행중"},
        {"idx": 3, "source": "c", "status": "대기중"},
        {"idx": 4, "source": "d", "status": "오류"},
    ])
    return w


def test_status_visible_rules():
    v = cl.chunk_status_visible
    assert all(v(s, "전체") for s in ("완료", "진행중", "대기중", "오류"))
    assert [s for s in ("완료", "진행중", "대기중", "오류") if v(s, "완료 제외")] == ["진행중", "대기중", "오류"]
    assert [s for s in ("완료", "진행중", "대기중", "오류") if v(s, "진행 중")] == ["진행중"]
    assert [s for s in ("완료", "진행중", "대기중", "오류") if v(s, "에러 발생")] == ["오류"]


def test_default_is_all(app):
    w = _session(app)
    assert w.current_filter() == "전체"
    assert w.visible_chunk_indices() == [1, 2, 3, 4]


def test_filter_switch(app):
    w = _session(app)
    w.set_filter("완료 제외")
    assert w.visible_chunk_indices() == [2, 3, 4]
    w.set_filter("진행 중")
    assert w.visible_chunk_indices() == [2]
    w.set_filter("에러 발생")
    assert w.visible_chunk_indices() == [4]
    w.set_filter("전체")
    assert w.visible_chunk_indices() == [1, 2, 3, 4]


def test_status_change_follows_filter(app):
    w = _session(app)
    w.set_filter("에러 발생")
    w.update_chunk(4, "완료", "D")          # 재번역 성공 → 목록에서 빠진다
    assert w.visible_chunk_indices() == []
    assert not w.filter_empty_lbl.isHidden()
    w.update_chunk(2, "오류")               # 새로 실패 → 나타난다
    assert w.visible_chunk_indices() == [2]
    assert w.filter_empty_lbl.isHidden()
    w.update_chunk(5, "오류", source_text="e")  # 새 카드도 필터를 따른다
    w.update_chunk(6, "대기중", source_text="f")
    assert w.visible_chunk_indices() == [2, 5]
    w.cards[5].set_status("완료")          # 카드에서 직접 바뀐 상태도 반영
    assert w.visible_chunk_indices() == [2]


def test_count_label_shows_errors(app):
    w = _session(app)
    assert "오류 1" in w.count_lbl.text()

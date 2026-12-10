import sys, os
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _dialog():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from glossary.trans_glossary import DictionaryDialog
    d = DictionaryDialog(None, '작품', {'勇者': '용사'}, 'm', 5)
    return d


def test_save_while_extracting_asks_and_keeps_window_on_no():
    from PySide6.QtWidgets import QMessageBox
    import glossary.trans_glossary as tg
    d = _dialog()
    accepted = []
    d.accepted.connect(lambda: accepted.append(True))
    with mock.patch.object(tg.DictionaryDialog, '_glossary_thread_running', return_value=True), \
         mock.patch.object(tg.QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as q, \
         mock.patch.object(tg.DictionaryDialog, '_stop_ai_glossary_thread') as stop:
        d.save_dictionary()
    assert q.called and not stop.called and not accepted


def test_save_while_extracting_yes_stops_then_saves():
    from PySide6.QtWidgets import QMessageBox
    import glossary.trans_glossary as tg
    d = _dialog()
    accepted = []
    d.accepted.connect(lambda: accepted.append(True))
    with mock.patch.object(tg.DictionaryDialog, '_glossary_thread_running', return_value=True), \
         mock.patch.object(tg.QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
         mock.patch.object(tg.DictionaryDialog, '_stop_ai_glossary_thread') as stop:
        d.save_dictionary()
    assert stop.called and accepted and d.dictionary == {'勇者': '용사'}


def test_save_when_idle_does_not_ask():
    import glossary.trans_glossary as tg
    d = _dialog()
    with mock.patch.object(tg.QMessageBox, 'question') as q:
        d.save_dictionary()
    assert not q.called and d.result() == 1


def test_extracting_state_updates_button_and_title():
    d = _dialog()
    title = d.windowTitle()
    d._set_extracting(True)
    assert not d.ai_add_btn.isEnabled() and '추출 중' in d.ai_add_btn.text() and '추출 중' in d.windowTitle()
    d._set_extracting(False)
    assert d.ai_add_btn.isEnabled() and d.ai_add_btn.text() == 'AI 용어집 추가' and d.windowTitle() == title


def test_finished_result_is_added_and_button_restored():
    import glossary.trans_glossary as tg
    d = _dialog()
    d._set_extracting(True)
    with mock.patch.object(tg.QMessageBox, 'information'):
        d.on_ai_glossary_finished({'魔王': '마왕', '勇者': '용사2'}, '')
    assert d.dictionary['魔王'] == '마왕' and d.dictionary['勇者'] == '용사'
    assert d.ai_add_btn.isEnabled()


def test_reads_only_this_works_files_not_parents_first_file(tmp_path):
    """[20-02] 목록 첫 파일(다른 작품)이 아니라 이 용어집에 속한 파일들의 원문을 읽는다."""
    from PySide6.QtWidgets import QApplication, QWidget
    QApplication.instance() or QApplication([])
    from glossary.trans_glossary import DictionaryDialog
    other = tmp_path / 'other.txt'; other.write_text('다른작품\n他の作品', encoding='utf-8')
    a1 = tmp_path / 'a1.txt'; a1.write_text('작품A\n第一話', encoding='utf-8')
    a2 = tmp_path / 'a2.txt'; a2.write_text('작품A\n第二話', encoding='utf-8')
    parent = QWidget(); parent.file_path = str(other)
    d = DictionaryDialog(parent, '작품A', {}, 'm', 5, source_paths=[str(a1), str(a2)])
    text = d.read_source_text()
    assert '第一話' in text and '第二話' in text and '他の作品' not in text
    # source_paths 를 안 주면 예전처럼 부모의 첫 파일
    assert '他の作品' in DictionaryDialog(parent, 'x', {}, 'm', 5).read_source_text()


def test_reset_restores_opened_glossary():
    from PySide6.QtWidgets import QMessageBox
    import glossary.trans_glossary as tg
    d = _dialog()
    d.add_row('魔王', '마왕')
    d.rows[0][2].setText('바뀜')
    with mock.patch.object(tg.QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
        d.reset_rows()
    assert len(d.rows) == 2
    with mock.patch.object(tg.QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
        d.reset_rows()
    assert [(s.text(), t.text()) for _w, s, t in d.rows] == [('勇者', '용사')] and d.count_label.text() == '1개'


def test_ai_result_not_skipped_after_clear_all():
    """전체 삭제 뒤 AI 추출 결과가 옛 용어로 오인돼 건너뛰어지지 않는다."""
    from PySide6.QtWidgets import QMessageBox
    import glossary.trans_glossary as tg
    d = _dialog()
    with mock.patch.object(tg.QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
        d.clear_all_rows()
    with mock.patch.object(tg.QMessageBox, 'information'):
        d.on_ai_glossary_finished({'勇者': '용사'}, '')
    assert [s.text() for _w, s, _t in d.rows] == ['勇者']

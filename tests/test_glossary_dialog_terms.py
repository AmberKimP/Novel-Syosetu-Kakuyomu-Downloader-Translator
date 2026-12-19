"""[20] 용어집 설정: 같은 용어 고르기, 추가한 용어는 맨 뒤 / 저장하면 정렬, 위키 인물 추가."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPushButton
from PySide6.QtTest import QTest

import glossary.trans_glossary as tg


@pytest.fixture
def dialog():
    QApplication.instance() or QApplication([])
    made = []

    def make(terms):
        d = tg.DictionaryDialog(None, '작품', dict(terms), 'm', 5)
        made.append(d)
        return d
    yield make
    for d in made:
        d.hide()
        d.deleteLater()


def _rows(d):
    return [(s.text(), t.text()) for _w, s, t in d.rows]


def _type_new(d, src, dst):
    d.add_new_term()
    d.rows[-1][1].setText(src)
    d.rows[-1][2].setText(dst)


def _answer(monkeypatch, *answers):
    asked, left = [], list(answers)

    def ask(self, source, old, new):
        asked.append((source, old, new))
        return left.pop(0)
    monkeypatch.setattr(tg.DictionaryDialog, '_ask_duplicate', ask)
    return asked


@pytest.mark.parametrize('answer, expected', [('old', '용사'), ('new', '영웅')])
def test_save_asks_which_translation(dialog, monkeypatch, answer, expected):
    asked = _answer(monkeypatch, answer)
    d = dialog({'勇者': '용사'})
    _type_new(d, ' 勇者 ', '영웅')
    d.save_dictionary()
    assert asked == [('勇者', '용사', '영웅')]
    assert d.result() == 1 and d.dictionary == {'勇者': expected}


def test_edit_again_keeps_both_and_does_not_save(dialog, monkeypatch):
    asked = _answer(monkeypatch, None, None)
    d = dialog({'勇者': '용사'})
    _type_new(d, '勇者', '영웅')
    d.save_dictionary()
    assert d.result() == 0 and len(d.rows) == 2
    d.add_new_term()                                   # 고르기 전에는 새 줄도 만들지 않는다
    assert len(asked) == 2 and len(d.rows) == 2


def test_asks_when_leaving_field_and_only_once_after_edit_again(dialog, monkeypatch):
    asked = _answer(monkeypatch, None, 'new')
    d = dialog({'勇者': '용사'})
    d.show()
    _type_new(d, '勇者', '')
    d.rows[-1][1].editingFinished.emit()
    QTest.qWait(20)
    assert asked == []                                 # 번역을 쓰기 전에는 고를 것이 없다
    d.rows[-1][2].setText('영웅')
    for _ in range(2):
        d.rows[-1][2].editingFinished.emit()
        QTest.qWait(20)
    assert len(asked) == 1
    d.rows[-1][2].setText('용자')                      # 내용을 바꾸면 다시 묻는다
    d.rows[-1][2].editingFinished.emit()
    QTest.qWait(20)
    assert asked[-1] == ('勇者', '용사', '용자') and _rows(d) == [('勇者', '용자')]


def test_editing_existing_row_is_the_new_one(dialog, monkeypatch):
    asked = _answer(monkeypatch, 'new')
    d = dialog({'a': '가', 'b': '나'})
    d.show()
    d.rows[0][1].setText('b')
    d.rows[0][1].editingFinished.emit()
    QTest.qWait(20)
    assert asked == [('b', '나', '가')] and _rows(d) == [('b', '가')]


def test_tab_out_of_translation_asks(dialog, monkeypatch):
    asked = _answer(monkeypatch, 'old')
    d = dialog({'勇者': '용사'})
    d.show()
    d.activateWindow()
    assert QTest.qWaitForWindowActive(d)
    _type_new(d, '勇者', '')
    d.rows[-1][2].setFocus()
    QTest.keyClicks(d.rows[-1][2], '9')
    QTest.keyClick(d.rows[-1][2], Qt.Key.Key_Tab)
    QTest.qWait(20)
    assert asked == [('勇者', '용사', '9')] and len(d.rows) == 1


def test_clicking_another_field_asks_after_release(dialog, monkeypatch):
    asked = _answer(monkeypatch, 'old')
    d = dialog({'勇者': '용사'})
    d.show()
    d.activateWindow()
    assert QTest.qWaitForWindowActive(d)
    _type_new(d, '勇者', '')
    d.rows[-1][2].setFocus()
    QTest.qWait(20)
    QTest.keyClicks(d.rows[-1][2], '9')
    monkeypatch.setattr(tg.QApplication, 'mouseButtons', lambda: Qt.MouseButton.LeftButton)
    d.rows[0][1].setFocus()                            # 마우스를 누르는 순간 포커스가 옮겨 간다
    QTest.qWait(120)
    assert asked == []
    monkeypatch.setattr(tg.QApplication, 'mouseButtons', lambda: Qt.MouseButton.NoButton)
    QTest.qWait(120)
    assert asked == [('勇者', '용사', '9')] and len(d.rows) == 1


def test_save_labels_edited_row_as_new(dialog, monkeypatch):
    asked = _answer(monkeypatch, 'new')
    d = dialog({'a': '1', 'b': '2'})
    d.rows[0][1].clear()
    QTest.keyClicks(d.rows[0][1], 'b')                 # 앞쪽 줄을 고쳐 뒤쪽 줄과 겹치게 한다
    d.save_dictionary()
    assert asked == [('b', '2', '1')] and d.dictionary == {'b': '1'}


def test_same_translation_keeps_one_without_choice(dialog, monkeypatch):
    asked = _answer(monkeypatch)
    _no_box(monkeypatch)
    d = dialog({'勇者': '용사'})
    _type_new(d, '勇者', '용사')
    d.save_dictionary()
    assert asked == [] and d.dictionary == {'勇者': '용사'}


def test_three_duplicates_are_all_resolved(dialog, monkeypatch):
    asked = _answer(monkeypatch, 'new', 'new')
    d = dialog({'勇者': '용사'})
    d.add_row('勇者', '영웅')
    d.add_row('勇者', '용자')
    d.save_dictionary()
    assert len(asked) == 2 and d.dictionary == {'勇者': '용자'}


def test_choice_box_buttons(dialog, monkeypatch):
    d = dialog({})
    for label, expected in (('기존 번역 사용', 'old'), ('새 번역 사용', 'new'), ('다시 편집', None)):
        def click(box, label=label):
            next(b for b in box.findChildren(QPushButton) if b.text() == label).click()
        monkeypatch.setattr(tg.QMessageBox, 'exec', click)
        assert d._ask_duplicate('勇者', '용사', '영웅') == expected


def test_new_term_stays_last_until_save_then_sorted(dialog):
    d = dialog({'う': '3', 'い': '2'})
    assert [s for s, _ in _rows(d)] == ['い', 'う']
    _type_new(d, 'あ', '1')
    assert [s for s, _ in _rows(d)] == ['い', 'う', 'あ']
    d.save_dictionary()
    assert list(d.dictionary) == ['あ', 'い', 'う']


def test_scrolls_to_new_row(dialog):
    d = dialog({f'語{i:02d}': '말' for i in range(40)})
    d.show()
    QTest.qWait(50)
    d.add_new_term()
    QTest.qWait(100)
    bar = d.scroll.verticalScrollBar()
    assert bar.maximum() > 0 and bar.value() == bar.maximum()
    assert not d.rows[-1][0].visibleRegion().isEmpty()


# ---------- 위키 ----------
def _no_box(monkeypatch):
    shown = []
    monkeypatch.setattr(tg.QMessageBox, 'exec', lambda box: shown.append(box.text()))
    monkeypatch.setattr(tg.QMessageBox, 'warning', lambda *a, **k: shown.append(a[2]))
    monkeypatch.setattr(tg.QMessageBox, 'information', lambda *a, **k: shown.append(a[2]))
    return shown


def test_wiki_button_adds_names_at_end_and_keeps_existing(dialog, monkeypatch):
    shown = _no_box(monkeypatch)
    monkeypatch.setattr(tg.QInputDialog, 'getText', lambda *a, **k: ('https://ja.wikipedia.org/wiki/X', True))
    monkeypatch.setattr('glossary.wiki_names.fetch_character_terms',
                        lambda url: ({'銀子': '긴코', '八一': '야이치', 'あ': '아'}, ['名人']))
    d = dialog({'銀子': '은자', '龍': '용'})
    d.wiki_btn.click()
    assert not d.wiki_btn.isEnabled()
    d.save_dictionary()                                # 가져오는 중에는 저장하지 않는다
    assert d.result() == 0
    for _ in range(100):
        if d.wiki_btn.isEnabled():
            break
        QTest.qWait(20)
    assert _rows(d) == [('銀子', '은자'), ('龍', '용'), ('八一', '야이치'), ('あ', '아')]   # 문서에 나온 순서 그대로
    assert '名人' in shown[-1] and d.wiki_btn.text() == '위키 인물 추가'


def test_wiki_bad_link_and_error(dialog, monkeypatch):
    shown = _no_box(monkeypatch)
    monkeypatch.setattr(tg.QInputDialog, 'getText', lambda *a, **k: ('https://example.com/wiki/X', True))
    d = dialog({})
    d.open_wiki_import()
    assert d.wiki_thread is None and 'ja.wikipedia.org' in shown[-1]
    d.on_wiki_finished({}, [], '실패')
    assert shown[-1] == '실패' and d.rows == []


def test_notice_is_plain_text(dialog, monkeypatch):
    formats = []
    monkeypatch.setattr(tg.QMessageBox, 'exec', lambda box: formats.append(box.textFormat()))
    dialog({}).on_wiki_finished({}, [], "위키에 '<img src=\"//host/x.png\">' 문서가 없습니다.")
    assert formats == [tg.Qt.TextFormat.PlainText]

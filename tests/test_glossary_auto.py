"""[10] 용어집 탭 '빈 용어집 자동 생성'."""
import os
from unittest import mock

import pytest
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtTest import QTest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeExtract(QThread):
    """GlossaryExtractThread 대역: 원문 첫 줄을 보고 결과를 돌려준다."""
    log_signal = Signal(str)
    chunk_signal = Signal(dict)
    finished_signal = Signal(dict, str)
    calls = []

    def __init__(self, all_text, percent, chunk, model, rpm, parent=None, **kw):
        super().__init__(parent)
        self.text = all_text
        FakeExtract.calls.append({'text': all_text, 'chunk': chunk, 'model': model, 'rpm': rpm, **kw})

    def run(self):
        first = self.text.splitlines()[0]
        if first == 'ERR':
            self.finished_signal.emit({}, '서버 오류')
        elif first == 'NONE':
            self.finished_signal.emit({}, '')
        else:
            self.finished_signal.emit({f'{first}語': f'{first}어', '共通': '공통'}, '')


def _wait(cond, ms=3000):
    for _ in range(ms // 20):
        QApplication.processEvents()
        if cond():
            return True
        QTest.qWait(20)
    return cond()


def test_default_values_match_ai_dialog(app):
    from glossary.trans_glossary import GlossaryAiDialog, default_ai_values
    for length in (0, 4000, 15000, 15001, 120000):
        d = GlossaryAiDialog(None, text_length=length)
        assert d.get_values() == default_ai_values(length), length
        d.deleteLater()
    assert default_ai_values(120000) == (3, 5000, 3)
    assert default_ai_values(9000) == (None, 5000, 3)    # 3청크 이하이면 전체


def test_save_new_terms_keeps_existing(app):
    from system.load_save import load_data, update_data
    from glossary.glossary_auto import save_new_terms
    update_data(lambda d: d.setdefault('dictionary', {}).update({'kA': {'勇者': '용사'}}))
    full, added = save_new_terms('kA', {'勇者': '다른 번역', '魔王': '마왕', ' ': 'x'})
    assert added == 1 and full == {'勇者': '용사', '魔王': '마왕'}
    assert load_data()['dictionary']['kA'] == full
    assert save_new_terms('kA', {'勇者': '또'}) == (None, 0)   # 더할 것이 없으면 저장 안 함


def test_runner_processes_jobs_in_order(app, tmp_path, monkeypatch):
    import glossary.glossary_auto as ga
    from system.load_save import load_data
    FakeExtract.calls = []
    monkeypatch.setattr(ga, 'GlossaryExtractThread', FakeExtract)
    files = {}
    for name, body in (('a', 'A\n本文'), ('b', 'ERR\n本文'), ('c', 'NONE\n本文'), ('e', '   ')):
        files[name] = tmp_path / f'{name}.txt'
        files[name].write_text(body, encoding='utf-8')
    jobs = [('kRa', '작품A', [str(files['a'])]), ('kRb', '작품B', [str(files['b'])]),
            ('kRc', '작품C', [str(files['c'])]), ('kRe', '작품E', [str(files['e']), str(tmp_path / 'none.txt')])]
    r = ga.GlossaryAutoRunner(jobs, 'model-x', 7, 2)
    progress, saved, done = [], [], []
    r.progress.connect(lambda i, n, name: progress.append((i, n, name)))
    r.saved.connect(lambda k, d: saved.append((k, dict(d))))
    r.finished.connect(done.append)
    r.start()
    assert _wait(lambda: done)
    res = done[0]
    assert res['ok'] == ['작품A'] and res['failed'] == ['작품B'] and res['empty'] == ['작품C']
    assert res['skipped'] == ['작품E'] and not res['cancelled']
    assert progress == [(1, 4, '작품A'), (2, 4, '작품B'), (3, 4, '작품C'), (4, 4, '작품E')]
    assert saved == [('kRa', {'A語': 'A어', '共通': '공통'})]
    assert load_data()['dictionary']['kRa'] == {'A語': 'A어', '共通': '공통'}
    c = FakeExtract.calls[0]
    assert (c['model'], c['rpm'], c['ai_target'], c['chunk'], c['max_chunks'], c['concurrency']) == \
        ('model-x', 7, 2, 5000, None, 3)
    assert len(FakeExtract.calls) == 3 and not r.running


def test_runner_cancel_stops_after_current(app, tmp_path, monkeypatch):
    import glossary.glossary_auto as ga
    FakeExtract.calls = []
    monkeypatch.setattr(ga, 'GlossaryExtractThread', FakeExtract)
    paths = []
    for name in ('X', 'Y'):
        p = tmp_path / f'{name}.txt'
        p.write_text(f'{name}\n本文', encoding='utf-8')
        paths.append(str(p))
    r = ga.GlossaryAutoRunner([('kCx', 'X', [paths[0]]), ('kCy', 'Y', [paths[1]])], 'm', 5, 0)
    done = []
    r.finished.connect(done.append)
    r.start()
    r.cancel()                       # 첫 작품 요청 중에 중지
    assert _wait(lambda: done)
    assert done[0]['cancelled'] and done[0]['ok'] == []
    assert len(FakeExtract.calls) == 1


def test_translate_dialog_button_runs_only_empty_works(app, tmp_path, monkeypatch):
    import glossary.glossary_auto as ga
    import UI.trans_view.dialog as dlg_mod
    from system.load_save import load_data
    FakeExtract.calls = []
    monkeypatch.setattr(ga, 'GlossaryExtractThread', FakeExtract)
    asked, infos = [], []
    monkeypatch.setattr(dlg_mod.QMessageBox, 'question',
                        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(dlg_mod.QMessageBox, 'information', lambda *a, **k: infos.append(a[2]))
    d = dlg_mod.TranslateDialog()
    try:
        a = tmp_path / 'full.txt'; a.write_text('有る作品\n本文', encoding='utf-8')
        b = tmp_path / 'empty.txt'; b.write_text('B\n本文', encoding='utf-8')
        d.file_entries = [{'path': str(a), 'title': '有る作品', 'kind': 'TXT'},
                          {'path': str(b), 'title': '빈작품', 'kind': 'TXT'}]
        d.load_dictionary_for_title()
        key_a = d.file_entries[0]['key']
        key_b = d.file_entries[1]['key']
        from system.load_save import update_data
        update_data(lambda data: data.setdefault('dictionary', {}).update({key_a: {'既存': '기존'}}))
        btn = d.settings_panel.auto_glossary_btn
        btn.click()
        assert asked and '빈작품' in asked[0] and '有る作品' not in asked[0]
        assert d._auto_glossary_running()
        # 진행 중에는 번역 시작이 막힌다
        d.file_path = str(a)
        d.start_translate()
        assert any('자동 생성 중' in t for t in infos)
        assert _wait(lambda: not d._auto_glossary_running())
        assert len(FakeExtract.calls) == 1 and FakeExtract.calls[0]['text'].startswith('B')
        assert load_data()['dictionary'][key_b] == {'B語': 'B어', '共通': '공통'}
        assert d.dictionaries_by_title[key_b] == {'B語': 'B어', '共通': '공통'}
        assert '(2개)' in d.settings_panel.dictionary_rows[key_b].text()
        assert btn.text() == '빈 용어집 자동 생성'
        # 다시 누르면 빈 작품이 없다
        infos.clear()
        btn.click()
        assert infos == ['용어가 없는 작품이 없습니다.']
    finally:
        d.hide(); d.deleteLater()


def test_close_while_running_asks(app, tmp_path, monkeypatch):
    import glossary.glossary_auto as ga
    import UI.trans_view.dialog as dlg_mod
    FakeExtract.calls = []
    monkeypatch.setattr(ga, 'GlossaryExtractThread', FakeExtract)
    p = tmp_path / 'c.txt'; p.write_text('C\n本文', encoding='utf-8')
    d = dlg_mod.TranslateDialog()
    try:
        r = ga.GlossaryAutoRunner([('kClose', 'C', [str(p)])], 'm', 5, 0, parent=d)
        r.finished.connect(d._on_auto_glossary_finished)
        d.auto_glossary_runner = r
        monkeypatch.setattr(ga, 'start_glossary_thread', lambda th: None)  # 요청 중 상태로 멈춰 둔다
        r.start()
        assert d._auto_glossary_running()
        d.show()
        monkeypatch.setattr(dlg_mod.QMessageBox, 'question', lambda *a, **k: QMessageBox.StandardButton.No)
        d.reject()
        assert d.isVisible() and d._auto_glossary_running()      # 아니요: 계속
        infos = []
        monkeypatch.setattr(dlg_mod.QMessageBox, 'information', lambda *a, **k: infos.append(a[2]))
        monkeypatch.setattr(dlg_mod.QMessageBox, 'question', lambda *a, **k: QMessageBox.StandardButton.Yes)
        th = r.extract_thread
        d.reject()                                               # 예: 중지하고 닫기
        assert not d.isVisible() and r.cancelled
        th.finished_signal.emit({'X': 'x'}, '')                  # 중지된 요청이 끝남: 결과는 버린다
        assert _wait(lambda: d.auto_glossary_runner is None)
        assert infos == []                                       # 닫으면서 중지: 알림 창 없음
        from system.load_save import load_data
        assert 'kClose' not in load_data().get('dictionary', {})
    finally:
        d.hide(); d.deleteLater()

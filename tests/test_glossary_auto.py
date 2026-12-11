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


def test_first_batch_text_is_head_of_translation(app):
    """번역 시작 때 동시에 번역될 앞부분(청크 글자수 x (동시 작업 수 + 1))만: 작품 뒤쪽은 넣지 않는다."""
    from glossary.glossary_auto import first_batch_text
    line = "あ" * 499 + "\n"                 # 500자
    text = "".join(f"{i:02d}" + line[2:] for i in range(20))   # 10,000자
    head, chunk = first_batch_text(text, 1000, 3)
    assert chunk == 1000 and head == text[:4000]
    assert first_batch_text(text, 100, 2) == (text[:3000], 1000)   # 청크 최소 1,000자
    assert first_batch_text("短い\n", 5000, 4) == ("短い\n", 5000)  # 짧으면 전체


def test_translate_start_builds_empty_glossaries_first(app, tmp_path, monkeypatch):
    import glossary.glossary_auto as ga
    import UI.trans_view.dialog as dlg_mod
    from system.load_save import load_data, update_data
    FakeExtract.calls = []
    monkeypatch.setattr(ga, 'GlossaryExtractThread', FakeExtract)
    monkeypatch.setattr(dlg_mod.QMessageBox, 'information', lambda *a, **k: None)
    d = dlg_mod.TranslateDialog()
    sp = d.settings_panel
    try:
        a = tmp_path / 'full.txt'; a.write_text('有る作品\n本文', encoding='utf-8')
        b = tmp_path / 'empty.txt'; b.write_text('B\n本文', encoding='utf-8')
        d.file_entries = [{'path': str(a), 'title': '有る作品', 'kind': 'TXT'},
                          {'path': str(b), 'title': '빈작품', 'kind': 'TXT'}]
        d.load_dictionary_for_title()
        key_a, key_b = d.file_entries[0]['key'], d.file_entries[1]['key']
        update_data(lambda data: data.setdefault('dictionary', {}).update({key_a: {'既存': '기존'}}))

        # 용어집 사용(10-07)이 꺼져 있으면 체크박스도 못 쓰고 생성하지 않는다
        sp.auto_glossary_check.setChecked(True)
        sp.glossary_check.setChecked(False)
        assert not sp.auto_glossary_check.isEnabled() and not sp.auto_glossary_enabled
        assert d._start_auto_glossary() is False
        sp.glossary_check.setChecked(True)
        assert sp.auto_glossary_check.isEnabled() and sp.auto_glossary_enabled

        sp.chars_combo.setCurrentText('2000')
        sp.concurrency_combo.setCurrentText('2')
        started = []
        d.start_translate = lambda: started.append(d._skip_auto_glossary_once)
        d.show(); QApplication.processEvents()   # 숨은 창이면 이어서 번역하지 않는다

        # 생성 중에 [번역 시작](=용어집 생성 중지)을 누르면 멈추고 번역도 시작하지 않는다
        assert d._start_auto_glossary() is True
        assert d._auto_glossary_running() and d.start_btn.text().startswith('용어집 생성 중지')
        dlg_mod.TranslateDialog.start_translate(d)
        assert _wait(lambda: not d._auto_glossary_running())
        QTest.qWait(50)
        assert started == [] and d.start_btn.text() == '번역 시작'
        assert not load_data()['dictionary'].get(key_b)

        # 끝까지 만들면 빈 작품만 추출해 저장하고 번역을 이어서 시작한다
        FakeExtract.calls = []
        assert d._start_auto_glossary() is True
        assert _wait(lambda: started)
        assert started == [True]
        assert len(FakeExtract.calls) == 1 and FakeExtract.calls[0]['text'].startswith('B')
        c = FakeExtract.calls[0]
        assert (c['chunk'], c['concurrency'], c['max_chunks']) == (2000, 3, None)   # 동시 2 + 1
        assert c['text'] == 'B\n本文'   # 앞부분(2,000자 x 3)보다 짧은 원문: 전체
        assert load_data()['dictionary'][key_b] == {'B語': 'B어', '共通': '공통'}
        assert d.dictionaries_by_title[key_b] == {'B語': 'B어', '共通': '공통'}
        # 이제 빈 작품이 없다: 바로 번역
        assert d._start_auto_glossary() is False

        # '닫을까요?' 질문 중에 생성이 끝나면 기다렸다가, 아니요면 그때 번역을 이어서 시작한다
        update_data(lambda data: data['dictionary'].pop(key_b, None))
        d.dictionaries_by_title.pop(key_b, None)
        started.clear()
        assert d._start_auto_glossary() is True
        d.begin_close_prompt()
        assert _wait(lambda: not d._auto_glossary_running())
        QTest.qWait(50)
        assert started == []
        d.end_close_prompt(False)
        assert _wait(lambda: started) and started == [True]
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

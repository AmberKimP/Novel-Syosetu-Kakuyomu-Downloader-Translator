import os
import time

import pytest
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox,
    QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)
from PySide6.QtTest import QTest

from system import debug_log
from UI import ui_codes


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    debug_log.install(a)
    ui_codes.install(a)
    return a


class TstWin(QWidget):
    pass


class TstDlg(QDialog):
    pass


class TstChild(QDialog):
    pass


@pytest.fixture(autouse=True)
def codes(app, monkeypatch):
    monkeypatch.setitem(ui_codes.WINDOW_CODES, "TstWin", ("F0", "테스트창"))
    monkeypatch.setitem(ui_codes.WINDOW_CODES, "TstDlg", ("F1", "엔터창"))
    monkeypatch.setitem(ui_codes.WINDOW_CODES, "TstChild", ("F2", "자식창"))
    f = ui_codes._instance
    yield f
    if ui_codes._instance is not None and ui_codes._instance.enabled:
        ui_codes._instance.toggle()


def _f():
    return ui_codes._instance


def _log_text():
    path = os.path.join(debug_log.LOG_DIR, f"app_{time.strftime('%Y%m%d')}.log")
    for h in debug_log.get_logger().handlers:
        h.flush()
    return open(path, encoding="utf-8").read()


def _window():
    w = TstWin()
    w.setWindowTitle("테스트창")
    lay = QVBoxLayout(w)
    row = QHBoxLayout()
    w.b_a, w.b_b = QPushButton("가"), QPushButton("나")
    row.addWidget(w.b_a); row.addWidget(w.b_b)
    w.b_c = QPushButton("다")
    w.edit = QLineEdit()
    lay.addLayout(row); lay.addWidget(w.b_c); lay.addWidget(w.edit)
    w.fired = []
    for b in (w.b_a, w.b_b, w.b_c):
        b.clicked.connect(lambda *_, b=b: w.fired.append(b.text()))
    w.show()
    QApplication.processEvents()
    return w


def _ctrl_d(w):
    QTest.keyClick(w, Qt.Key.Key_D, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()


def _badge(field):
    return field.findChild(QLabel, ui_codes.BADGE_NAME, Qt.FindChildOption.FindDirectChildrenOnly)


def _describe(owner):
    """번호 고정 테스트용: LATE/LAST 가 아닌 버튼/입력칸의 (번호, 원래 글자)."""
    out = [(ui_codes.button_code(b), ui_codes._orig_text(b))
           for b in ui_codes.buttons_of(owner) if ui_codes._rank(b, owner) == 0]
    fields = ui_codes.fields_of(owner)
    for kind in ("E", "C", "L"):   # 라벨/진행 막대/탭(T/P/B)은 따로 검사한다
        out += [(ui_codes.field_code(f), f.objectName() or type(f).__name__)
                for f in fields[kind] if ui_codes._rank(f, owner) == 0]
    return out


# ---------- 창 제목 ----------
def test_title_prefix_always_and_not_doubled(app):
    w = TstWin()
    w.setWindowTitle("테스트창")
    assert w.windowTitle() == "[F0] 테스트창"          # 디버그 꺼짐, 보이기 전에도
    w.setWindowTitle(w.windowTitle())
    assert w.windowTitle() == "[F0] 테스트창"
    w.setWindowTitle("다른 제목")
    assert w.windowTitle() == "[F0] 다른 제목"
    w.show(); QApplication.processEvents()
    assert w.windowTitle() == "[F0] 다른 제목"
    assert ui_codes.strip_code(w.windowTitle()) == "다른 제목"
    assert ui_codes.strip_code("[完結] 작품") == "[完結] 작품"
    plain = QWidget(); plain.setWindowTitle("코드 없음")
    assert plain.windowTitle() == "코드 없음"
    w.close()


def test_glossary_title_suffix_keeps_single_prefix(app):
    from glossary.trans_glossary import DictionaryDialog
    d = DictionaryDialog(None, "작품", {}, "m", 5)
    assert d.windowTitle() == "[20] 용어집 설정"
    d._set_extracting(True)
    assert d.windowTitle() == "[20] 용어집 설정 (AI 용어집 추출 중…)"
    d._set_extracting(False)
    assert d.windowTitle() == "[20] 용어집 설정"


# ---------- 토글 ----------
def test_toggle_relabels_and_restores(app):
    w = _window()
    w.b_a.setMinimumSize(10, 5)
    QApplication.processEvents()
    size_a = w.b_a.size()
    _ctrl_d(w)
    assert (w.b_a.text(), w.b_b.text(), w.b_c.text()) == ("F0-b01", "F0-b02", "F0-b03")
    assert w.b_a.minimumSize() == size_a
    assert w.b_a.property("_ui_code_orig_text") == "가"
    assert _badge(w.edit) is not None and _badge(w.edit).text() == "F0-E01"
    assert w.windowTitle() == "[F0] 테스트창"
    _ctrl_d(w)
    assert (w.b_a.text(), w.b_b.text(), w.b_c.text()) == ("가", "나", "다")
    assert (w.b_a.minimumWidth(), w.b_a.minimumHeight()) == (10, 5)
    assert w.b_a.property("_ui_code_orig_text") is None
    assert _badge(w.edit) is None
    w.close()


def test_new_window_labeled_and_app_text_change_kept(app):
    w1 = _window()
    _ctrl_d(w1)
    w2 = _window()
    QTest.qWait(50)
    assert w2.b_a.text() == "F0-b01"
    w2.b_a.setText("바뀜")
    _ctrl_d(w1)
    assert w2.b_a.text() == "바뀜" and w2.b_b.text() == "나"
    w1.close(); w2.close()


# ---------- 디버그 중 클릭/키 ----------
def test_click_in_debug_copies_and_swallows(app):
    w = _window()
    _ctrl_d(w)
    QTest.mouseClick(w.b_b, Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == "F0-b02"
    assert w.fired == []
    w.b_c.setFocus()
    QTest.keyClick(w.b_c, Qt.Key.Key_Space)
    QTest.keyClick(w.b_c, Qt.Key.Key_Return)
    assert QApplication.clipboard().text() == "F0-b03"
    assert w.fired == []
    assert "[DEBUG-COPY] F0-b02" in _log_text()
    _ctrl_d(w)
    QTest.mouseClick(w.b_b, Qt.MouseButton.LeftButton)
    assert w.fired == ["나"]
    w.close()


def test_badge_click_copies(app):
    w = _window()
    _ctrl_d(w)
    QApplication.clipboard().setText("")
    QTest.mouseClick(_badge(w.edit), Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == "F0-E01"
    _ctrl_d(w)
    w.close()


def test_click_logged_outside_debug(app):
    w = _window()
    w.b_c.setText("고유버튼")
    QTest.mouseClick(w.b_c, Qt.MouseButton.LeftButton)
    assert w.fired == ["고유버튼"]
    assert "[CLICK] [F0] 테스트창 | 고유버튼 | F0-b03" in _log_text()
    w.close()


def _enter_dialog():
    d = TstDlg()
    d.setWindowTitle("엔터창")
    lay = QVBoxLayout(d)
    d.edit, d.text = QLineEdit(), QPlainTextEdit()
    d.btn = QPushButton("ok")
    d.btn.setDefault(True)
    d.count = 0
    d.btn.clicked.connect(lambda *_: setattr(d, "count", d.count + 1))
    for x in (d.edit, d.text, d.btn):
        lay.addWidget(x)
    d.show()
    QApplication.processEvents()
    return d


def test_enter_in_lineedit_swallowed_in_debug(app):
    d = _enter_dialog()
    d.edit.setFocus()
    QTest.keyClick(d.edit, Qt.Key.Key_Return)
    assert d.count == 1                      # 디버그 꺼짐: 동작
    _ctrl_d(d)
    QTest.keyClick(d.edit, Qt.Key.Key_Return)
    QTest.keyClick(d.edit, Qt.Key.Key_Enter)
    assert d.count == 1                      # 디버그 켜짐: 차단
    QTest.keyClicks(d.edit, "abc")
    assert d.edit.text() == "abc"            # 글자 입력은 그대로
    QTest.keyClick(d.text, Qt.Key.Key_Return)
    assert "\n" in d.text.toPlainText()
    assert d.count == 1
    _ctrl_d(d)
    d.close()


def test_shortcuts_blocked_but_ctrl_d_toggles(app):
    w = _window()
    hits = []
    s = QShortcut(QKeySequence("Ctrl+S"), w)
    s.activated.connect(lambda: hits.append("s"))
    d = QShortcut(QKeySequence("Ctrl+D"), w)       # 앱이 Ctrl+D 를 써도 토글이 이긴다
    d.activated.connect(lambda: hits.append("d"))
    w.activateWindow(); w.edit.setFocus()
    QTest.keyClick(w.edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert hits == ["s"]                          # 디버그 꺼짐: 단축키 동작
    _ctrl_d(w.edit)
    assert _f().enabled and hits == ["s"]
    QTest.keyClick(w.edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert hits == ["s"]                          # 디버그 켜짐: 차단
    _ctrl_d(w.edit)
    assert not _f().enabled and hits == ["s"]
    w.close()


# ---------- 번호 규칙 ----------
def test_late_button_does_not_shift_others(app):
    w = TstWin()
    lay = QVBoxLayout(w)
    box = QWidget()                               # 트리상 버튼들보다 앞에 있는 컨테이너
    box_lay = QVBoxLayout(box)
    lay.addWidget(box)
    btns = [QPushButton(t) for t in ("가", "나", "다")]
    for b in btns:
        lay.addWidget(b)
    late = QPushButton("늦게")
    late.setProperty(ui_codes.LATE, True)
    box_lay.addWidget(late)
    last = QPushButton("맨끝")
    last.setProperty(ui_codes.LAST, True)
    box_lay.addWidget(last)
    row = QWidget(); row.setProperty(ui_codes.LATE, True)
    row_btn = QPushButton("행버튼", row)
    box_lay.addWidget(row)                        # 조상에 붙은 LATE 도 적용
    assert [ui_codes.button_code(b) for b in btns] == ["F0-b01", "F0-b02", "F0-b03"]
    assert ui_codes.button_code(late) == "F0-b04"
    assert ui_codes.button_code(row_btn) == "F0-b05"
    assert ui_codes.button_code(last) == "F0-b06"
    box_lay.addWidget(QPushButton("표시 없음"))
    assert ui_codes.button_code(btns[0]) == "F0-b02"  # 표시가 없으면 밀린다(대조)
    w.deleteLater()


def test_late_button_shown_in_debug_gets_label(app):
    w = _window()
    _ctrl_d(w)
    late = QPushButton("늦게")
    late.setProperty(ui_codes.LATE, True)
    w.layout().insertWidget(0, late)
    late.show()
    QTest.qWait(30)
    assert late.text() == "F0-b04" and w.b_a.text() == "F0-b01"
    _ctrl_d(w)
    assert late.text() == "늦게"
    w.close()


def test_owner_stops_at_uncoded_window(app):
    w = _window()
    box = QMessageBox(w)
    box.setWindowTitle("확인")
    ok = box.addButton(QMessageBox.StandardButton.Ok)
    assert ui_codes.owner_of(ok) is None and ui_codes.button_code(ok) is None
    assert box.windowTitle() == "확인"
    inner = QPushButton("안쪽", box)
    assert ui_codes.owner_of(inner) is None
    child = TstChild(w)
    cb = QPushButton("자식", child)
    assert ui_codes.button_code(cb) == "F2-b01"
    assert [b.text() for b in ui_codes.buttons_of(w)] == ["가", "나", "다"]  # 자식/메시지 창 버튼 제외
    # 디버그 중에도 코드 없는 창의 버튼은 그대로 동작
    fired = []
    inner.clicked.connect(lambda: fired.append(1))
    box.show(); QApplication.processEvents()
    _ctrl_d(w)
    QTest.mouseClick(inner, Qt.MouseButton.LeftButton)
    assert fired == [1] and inner.text() == "안쪽"
    _ctrl_d(w)
    box.done(0); w.close()


def test_combo_inner_lineedit_has_no_code(app):
    w = TstWin()
    lay = QVBoxLayout(w)
    combo = QComboBox(); combo.setEditable(True)
    spin = QSpinBox()
    lst = QListWidget()
    edit = QLineEdit()
    for x in (combo, spin, lst, edit):
        lay.addWidget(x)
    w.show(); QApplication.processEvents()
    assert ui_codes.field_kind(combo.lineEdit()) is None
    assert ui_codes.field_code(combo.lineEdit()) is None
    assert ui_codes.field_code(combo) == "F0-C01"
    assert ui_codes.field_code(spin) == "F0-E01"
    assert ui_codes.field_code(edit) == "F0-E02"
    assert ui_codes.field_code(lst) == "F0-L01"
    _ctrl_d(w)
    assert _badge(combo).text() == "F0-C01" and _badge(combo.lineEdit()) is None
    _ctrl_d(w)
    w.close()


def test_label_progress_tab_badges(app):
    from PySide6.QtWidgets import QProgressBar, QTabWidget
    w = TstWin()
    lay = QVBoxLayout(w)
    lbl = QLabel("제목")
    edit = QLineEdit()
    btn = QPushButton("버튼")
    bar = QProgressBar()
    tabs = QTabWidget(); tabs.addTab(QLabel("탭 안 라벨"), "탭1")
    for x in (lbl, edit, btn, bar, tabs):
        lay.addWidget(x)
    w.show(); QApplication.processEvents()
    assert ui_codes.field_code(edit) == "F0-E01"         # 라벨이 생겨도 입력칸 번호는 그대로
    assert ui_codes.field_code(lbl) == "F0-T01"
    assert ui_codes.field_code(tabs.widget(0)) == "F0-T02"
    assert ui_codes.field_code(bar) == "F0-P01"
    assert ui_codes.field_code(tabs.tabBar()) == "F0-B01"
    assert all(ui_codes.field_kind(c) is None for c in btn.findChildren(QLabel))
    _ctrl_d(w)
    assert _badge(lbl).text() == "F0-T01" and _badge(bar).text() == "F0-P01"
    assert ui_codes.field_kind(_badge(lbl)) is None       # 딱지에는 딱지가 붙지 않는다
    assert _badge(_badge(lbl)) is None
    QApplication.clipboard().setText("")
    QTest.mouseClick(_badge(lbl), Qt.MouseButton.LeftButton)
    assert QApplication.clipboard().text() == "F0-T01"
    late = QLabel("늦게 보이는 라벨")
    lay.addWidget(late); late.show()
    QTest.qWait(30)
    assert _badge(late) is not None and _badge(late).text() == "F0-T03"
    _ctrl_d(w)
    assert w.findChildren(QLabel, ui_codes.BADGE_NAME) == []
    w.close()


def test_about_to_quit_removes_filter(app):
    f = ui_codes._instance
    assert f is not None
    app.aboutToQuit.emit()
    assert ui_codes._instance is None
    w = TstWin(); w.setWindowTitle("종료 후")
    assert w.windowTitle() == "종료 후"           # 필터가 빠졌다
    w.show(); QApplication.processEvents()
    _ctrl_d(w)
    assert not f.enabled
    w.close()
    ui_codes.install(app)                          # 다른 테스트를 위해 다시 설치
    assert ui_codes._instance is not None


# ---------- 창별 번호 고정 ----------
# 실수로 번호가 바뀌면 여기서 걸린다. 의도한 변경이면 이 표와 DESIGN.md 를 같이 고친다.
PIN_TRANSLATE = [
    ('10-b01', '파일 찾기'), ('10-b02', '추가'), ('10-b03', '조회'), ('10-b04', '검사하기'),
    ('10-b05', '저장'), ('10-b06', '불러오기'), ('10-b07', '번역에 용어집 사용'), ('10-b08', '번역 중 새 용어 자동 추가'),
    ('10-b09', '설정 전체 저장'), ('10-b10', ''), ('10-b11', '로그 추적 ON'), ('10-b12', '지우기'),
    ('10-b13', '번역 시작'), ('10-E01', 'QLineEdit'), ('10-E02', 'QLineEdit'), ('10-E03', 'selectedModelDisplay'),
    ('10-E04', 'detail_description'), ('10-C01', 'QComboBox'), ('10-C02', 'QComboBox'), ('10-C03', 'QComboBox'),
    ('10-C04', 'QComboBox'), ('10-C05', 'QComboBox'), ('10-C06', 'QComboBox'), ('10-C07', 'QComboBox'),
    ('10-C08', 'QComboBox'), ('10-C09', 'QComboBox'), ('10-C10', 'QComboBox'), ('10-C11', 'QComboBox'),
    ('10-C12', 'QComboBox'), ('10-C13', 'QComboBox'),
]

PIN_DICTIONARY = [
    ('20-b01', '+ 용어 추가'), ('20-b02', 'AI 용어집 추가'), ('20-b03', '전체 삭제'),
    ('20-b04', '취소'), ('20-b05', '저장'), ('20-b06', '초기화'),
    ('20-b07', '위키 인물 추가'),
]

PIN_GLOSSARY_AI = [
    ('21-b01', '취소'), ('21-b02', 'AI 용어집 추출'),
    ('21-C01', 'QComboBox'), ('21-C02', 'QComboBox'), ('21-C03', 'QComboBox'),
]

PIN_MAIN = [
    ('01-b01', 'AI 작품 추천'), ('01-b02', '용어집 관리'), ('01-b03', 'EPUB 변환'), ('01-b04', 'AI 번역'),
    ('01-b05', '번역 목록'), ('01-b06', '환경 설정'), ('01-b07', '나로우 검색'), ('01-b08', '카쿠요무 검색'),
    ('01-b09', '하멜른 검색'), ('01-b10', '미드나이트 검색'), ('01-b11', '녹턴 검색'),
    ('01-b12', '하멜른18 검색'), ('01-b13', '추가'), ('01-b14', '새로고침'), ('01-b15', '남은 화수 있음'),
    ('01-E01', 'QLineEdit'), ('01-E02', 'QLineEdit'), ('01-C01', 'QComboBox'),
]


def test_pin_translate_dialog(app):
    from UI.trans_view.dialog import TranslateDialog
    d = TranslateDialog()
    try:
        assert d.windowTitle() == "[10] AI 번역"
        assert _describe(d) == PIN_TRANSLATE
        # 모델 행(선택/삭제)과 용어집 행(설정)은 LATE: 고정 번호 뒤에 온다
        late = [b for b in ui_codes.buttons_of(d) if ui_codes._rank(b, d)]
        n_fixed = sum(1 for c, _ in PIN_TRANSLATE if c[3:4] == "b")
        assert late and all(int(ui_codes.button_code(b)[4:]) > n_fixed for b in late)
        # 용어집 탭 '번역 시작 시 빈 용어집 자동 생성'은 LAST: 맨 끝 번호 (버튼에서 체크박스로 바뀌어도 그대로)
        assert ui_codes.buttons_of(d)[-1] is d.settings_panel.auto_glossary_check
        # 실제 창에서 켜고 끄기
        d.show(); QApplication.processEvents()
        btns = ui_codes.buttons_of(d)
        before = [(b.text(), b.minimumSize()) for b in btns]
        _f().toggle()
        assert [b.text() for b in btns] == [ui_codes.button_code(b) for b in btns]
        _f().toggle()
        assert [(b.text(), b.minimumSize()) for b in btns] == before
        assert d.findChildren(QLabel, ui_codes.BADGE_NAME) == []
    finally:
        d.hide(); d.deleteLater()


def test_pin_dictionary_dialog(app):
    from glossary.trans_glossary import DictionaryDialog
    d = DictionaryDialog(None, "t", {"a": "b", "c": "d"}, model="m", rpm=5, ai_target=None)
    assert _describe(d) == PIN_DICTIONARY
    rows = [b for b in ui_codes.buttons_of(d) if b.text() == "×"]
    assert [ui_codes.button_code(b) for b in rows] == ["20-b08", "20-b09"]
    d.add_row("x", "y")
    assert _describe(d) == PIN_DICTIONARY            # 행 추가해도 고정 버튼 번호 그대로
    d.deleteLater()


def test_pin_glossary_ai_dialog(app):
    from glossary.trans_glossary import GlossaryAiDialog
    d = GlossaryAiDialog(None, text_length=12000)
    assert d.windowTitle() == "[21] AI 용어집 추가"
    assert _describe(d) == PIN_GLOSSARY_AI
    d.deleteLater()


def test_pin_main_window(app):
    import UI.home as main_ui
    w = main_ui.MainWindow(app=app)
    try:
        assert w.windowTitle().startswith("[01] MINE DOWNLOADER")
        assert _describe(w) == PIN_MAIN
        # 나중에 넣은 '배치 번역'은 LAST: 기존 번호(작품 행 포함)를 밀지 않고 맨 뒤에 온다
        assert ui_codes.button_code(w.header_bar.batch_btn) == "01-b16"
        # 그 뒤에 넣은 그룹 콤보/삭제 버튼도 LAST: 배치 번역 번호를 밀지 않는다
        assert ui_codes.button_code(w.control_bar.group_del_btn) == "01-b17"
        # 다운로드 중지 버튼(하단 바)도 LAST: 맨 뒤 번호
        assert ui_codes.button_code(w.bottom_bar.stop_btn) == "01-b18"
        assert len(ui_codes.buttons_of(w)) == 18
        assert ui_codes.fields_of(w)["C"][-1] is w.control_bar.group_combo
    finally:
        w.click_watcher.stop()
        w.hide(); w.deleteLater()


def test_window_codes_unique_and_match_design_md():
    codes = [c for c, _ in ui_codes.WINDOW_CODES.values() if not c.startswith("F")]
    assert len(codes) == len(set(codes))
    md = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "DESIGN.md"), encoding="utf-8").read()
    for cls, (code, name) in ui_codes.WINDOW_CODES.items():
        if cls.startswith("Tst"):
            continue
        assert f"| {code} | {name} | {cls} |" in md, cls


# ---------- 옛 디버그 모드 테스트에서 옮겨 옴 ----------
class SlowFake(QThread):
    log_signal = Signal(str)
    chunk_signal = Signal(dict)
    finished_signal = Signal(dict, str)

    def __init__(self, *a, **k):
        super().__init__(a[5] if len(a) > 5 else None)
        self.parent_arg = a[5] if len(a) > 5 else None

    def run(self):
        time.sleep(0.8)
        self.finished_signal.emit({"a": "b"}, "")


def test_glossary_dialog_closed_while_running(app, tmp_path, monkeypatch):
    from glossary import trans_glossary as tg
    from main import thread_pyqt

    src = tmp_path / "src.txt"
    src.write_text("本文テキスト", encoding="utf-8")
    parent = QWidget()
    parent.file_path = str(src)
    monkeypatch.setattr(tg, "GlossaryExtractThread", SlowFake)
    monkeypatch.setattr(tg.GlossaryAiDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    # 추출 중 닫기 확인창: '예'(중단 후 닫기)로 응답
    monkeypatch.setattr(tg.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    dlg = tg.DictionaryDialog(parent, "t", {}, model="m", rpm=5, ai_target=None)
    dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dlg.show()
    dlg.open_ai_glossary_dialog()
    th = dlg.ai_glossary_thread
    assert th is not None and th.parent() is None
    assert th in thread_pyqt._running_glossary_threads
    dlg.close()                      # wait(3000) 후 삭제
    QApplication.processEvents()
    QTest.qWait(1200)                # 다이얼로그 삭제 후 스레드 완료
    QApplication.processEvents()
    assert th not in thread_pyqt._running_glossary_threads

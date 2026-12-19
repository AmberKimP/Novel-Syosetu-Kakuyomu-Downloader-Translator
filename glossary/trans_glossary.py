import os
import json
import uuid
import threading
from PySide6.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLineEdit, QPushButton, QLabel,
    QApplication, QDialog, QInputDialog, QMessageBox, QComboBox, QScrollArea, QWidget
)
from PySide6.QtCore import Qt, QThread, QTimer, Signal

from ai import AiTarget
from ai.models.playground import PlaygroundModel
import trans.trans_ai.config as trans_config
from main.thread_pyqt import GlossaryExtractThread, start_glossary_thread
from system.debug_log import get_logger
from UI import ui_codes

try:
    from shiboken6 import isValid as _is_valid
except Exception:  # pragma: no cover
    def _is_valid(_obj):
        return True

logger = get_logger("glossary")
DEFAULT_ANALYZE_CHUNKS = 3  # [21] AI 용어집 추가: 분석 청크 수 기본값
DEFAULT_CHUNK_SIZE = 5000    # [21] 청크 글자수 기본값
DEFAULT_CONCURRENCY = 3      # [21] 동시 작업 수 기본값


def default_ai_values(text_length):
    """[21] 창을 열자마자의 기본값: (분석 청크 수 또는 None=전체, 청크 글자수, 동시 작업 수).

    전체 청크가 DEFAULT_ANALYZE_CHUNKS 이하이면 전체를 분석한다.
    """
    total = max(1, -(-max(0, int(text_length or 0)) // DEFAULT_CHUNK_SIZE))
    max_chunks = None if total <= DEFAULT_ANALYZE_CHUNKS else DEFAULT_ANALYZE_CHUNKS
    return max_chunks, DEFAULT_CHUNK_SIZE, DEFAULT_CONCURRENCY


def extract_json_source_text(data):
    """번역용 JSON 에서 원문(일본어) 문자열만 모아 이어 붙인다."""
    texts = []
    source_keys = {'original', 'source', 'japanese', 'jp', 'raw', 'raw_text', 'source_text', 'original_text', 'text'}

    def walk(value):
        if isinstance(value, dict):
            for key, child in value.items():
                key_lower = str(key).lower()
                if (key_lower in source_keys or key_lower.endswith('-j')) and isinstance(child, str):
                    if child.strip():
                        texts.append(child)
                elif isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, (dict, list)):
                    walk(child)

    walk(data)
    return '\n'.join(texts)


def read_source_text(paths, log=None):
    """파일(들)의 원문을 이어 붙인다. 읽지 못한 파일은 log(문구)로 알리고 건너뛴다."""
    paths = [p for p in (paths or []) if p]
    texts = []
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            if path.lower().endswith('.txt'):
                with open(path, 'r', encoding='utf-8-sig') as f:
                    text = f.read()
            elif path.lower().endswith('.json'):
                with open(path, 'r', encoding='utf-8') as f:
                    text = extract_json_source_text(json.load(f))
            else:
                continue
        except Exception as e:
            if log is not None:
                log(f"AI 용어집 원문 읽기 실패: {os.path.basename(path)} ({e})")
            continue
        if text.strip():
            texts.append(text)
    logger.info("AI 용어집 원문: 파일 %d개 중 %d개 읽음 %s", len(paths), len(texts),
                [os.path.basename(p) for p in paths])
    return '\n'.join(texts)


class GlossaryAiDialog(QDialog):
    def __init__(self, parent=None, text_length=0):
        super().__init__(parent)
        self.setWindowTitle("AI 용어집 추가")
        self.resize(420, 340)
        self.setMinimumSize(380, 320)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        title = QLabel("AI 용어집 자동 추출")
        title.setObjectName("dictionaryTitle")
        layout.addWidget(title)

        info = QLabel("전체 원문을 분석하여 일본어 → 한국어 용어집을 자동으로 추출합니다.")
        info.setWordWrap(True)
        layout.addWidget(info)

        self.text_length = max(0, int(text_length or 0))

        count_layout = QHBoxLayout()
        count_label = QLabel("분석 청크 수")
        count_label.setFixedWidth(100)

        self.count_combo = QComboBox()
        self.count_combo.addItem("전체", None)
        for value in (1, 3, 5, 10, 20, 30, 50, 100):
            self.count_combo.addItem(f"{value}청크", value)

        count_layout.addWidget(count_label)
        count_layout.addWidget(self.count_combo, 1)
        layout.addLayout(count_layout)

        self.estimate_label = QLabel("")
        layout.addWidget(self.estimate_label)

        chunk_layout = QHBoxLayout()
        chunk_label = QLabel("청크 글자수")
        chunk_label.setFixedWidth(100)

        self.chunk_combo = QComboBox()
        for value in range(3000, 35001, 2000):
            self.chunk_combo.addItem(f"{value:,}자", value)

        if self.chunk_combo.itemData(self.chunk_combo.count() - 1) != 35000:
            self.chunk_combo.addItem("35,000자", 35000)

        self.chunk_combo.setCurrentIndex(max(0, self.chunk_combo.findData(DEFAULT_CHUNK_SIZE)))

        chunk_layout.addWidget(chunk_label)
        chunk_layout.addWidget(self.chunk_combo, 1)
        layout.addLayout(chunk_layout)

        concurrency_layout = QHBoxLayout()
        concurrency_label = QLabel("동시 작업 수")
        concurrency_label.setFixedWidth(100)

        self.concurrency_combo = QComboBox()
        for value in range(1, 6):
            self.concurrency_combo.addItem(f"{value}개", value)
        self.concurrency_combo.setCurrentIndex(max(0, self.concurrency_combo.findData(DEFAULT_CONCURRENCY)))
        self.concurrency_combo.setToolTip("한 번에 동시에 요청할 청크 수입니다. 요청 속도(RPM) 제한은 그대로 적용됩니다.")

        concurrency_layout.addWidget(concurrency_label)
        concurrency_layout.addWidget(self.concurrency_combo, 1)
        layout.addLayout(concurrency_layout)

        # 기본값: 3청크, 전체 청크가 그보다 적으면 전체
        if self._estimated_chunks() <= DEFAULT_ANALYZE_CHUNKS:
            self.count_combo.setCurrentIndex(0)
        else:
            self.count_combo.setCurrentIndex(self.count_combo.findData(DEFAULT_ANALYZE_CHUNKS))
        self.count_combo.currentIndexChanged.connect(self._update_estimate)
        self.chunk_combo.currentIndexChanged.connect(self._update_estimate)
        self._update_estimate()

        layout.addStretch()

        button_layout = QHBoxLayout()
        button_layout.setSpacing(8)

        cancel_btn = QPushButton("취소")
        cancel_btn.setObjectName("secondaryBtn")
        cancel_btn.setFixedHeight(40)
        cancel_btn.clicked.connect(self.reject)

        start_btn = QPushButton("AI 용어집 추출")
        start_btn.setObjectName("primaryBtn")
        start_btn.setFixedHeight(40)
        start_btn.clicked.connect(self.accept)

        button_layout.addWidget(cancel_btn)
        button_layout.addWidget(start_btn)
        layout.addLayout(button_layout)

    def _estimated_chunks(self):
        chunk = self.chunk_combo.currentData() or 1
        return max(1, -(-self.text_length // chunk))

    def _update_estimate(self):
        total = self._estimated_chunks()
        n = self.count_combo.currentData()
        if n is None or n >= total:
            self.estimate_label.setText(f"전체 약 {total}청크 (전체 분석)")
        else:
            self.estimate_label.setText(f"전체 약 {total}청크 중 {n}청크 분석")

    def get_values(self):
        """(분석 청크 수 또는 None=전체, 청크 글자수, 동시 작업 수)"""
        return (
            self.count_combo.currentData(),
            self.chunk_combo.currentData(),
            self.concurrency_combo.currentData(),
        )


class WikiNamesThread(QThread):
    """위키 문서를 읽어 등장인물 이름을 뽑는다 (창이 멈추지 않게 따로 돌린다)."""
    # 용어, 등록하지 않은 이름, 오류 문구. Signal(dict)는 키 순으로 바뀌어 문서 순서를 잃으므로 object 로 보낸다
    finished_signal = Signal(object, object, str)

    def __init__(self, url, parent=None):
        super().__init__(parent)
        self.url = url

    def run(self):
        from glossary.wiki_names import WikiNamesError, fetch_character_terms
        try:
            terms, skipped = fetch_character_terms(self.url)
            self.finished_signal.emit(terms, skipped, "")
        except WikiNamesError as e:
            self.finished_signal.emit({}, [], str(e))
        except Exception as e:
            logger.exception("위키 등장인물 가져오기 실패")
            self.finished_signal.emit({}, [], f"{type(e).__name__}: {e}")


def sort_terms(dictionary):
    """용어집을 일본어 원문 순으로 정렬한 새 dict."""
    return dict(sorted(dictionary.items(), key=lambda kv: str(kv[0])))


class DictionaryDialog(QDialog):
    def __init__(self, parent=None, title='', dictionary=None, model=None, rpm=5, ai_target=None,
                 source_paths=None):
        super().__init__(parent)
        self.title = title
        self.dictionary = dictionary if isinstance(dictionary, dict) else {}
        self._initial_dictionary = dict(self.dictionary)  # [초기화] 버튼이 되돌릴 상태
        # AI 용어집이 분석할 원문: 이 용어집(작품)에 속한 파일들. None 이면 예전처럼 부모의 첫 파일.
        self.source_paths = None if source_paths is None else [p for p in source_paths if p]
        self.rows = []
        self.model = model or trans_config.MODEL_NAME
        self.rpm = rpm
        self.ai_target = trans_config.AI_TARGET if ai_target is None else ai_target
        self.ai_glossary_thread = None
        self.current_glossary_session_id = None
        self._ai_glossary_cancelled = False
        self.wiki_thread = None
        self._asking_duplicate = False
        self._last_edited = None      # 마지막으로 글자를 고친 줄: 겹치면 이 줄이 '새로 입력'이다
        self._kept_duplicates = set()  # '다시 편집'을 고른 중복: 칸을 벗어날 때마다 또 묻지 않는다
        self.setWindowTitle('용어집 설정')
        self.resize(620, 560)
        self.setMinimumSize(500, 450)
        self.setObjectName('dictionaryDialog')
        self.init_ui()
        self.load_dictionary()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)

        header_layout = QHBoxLayout()
        header_layout.setSpacing(8)

        title_label = QLabel(f"용어집  |  {self.title}")
        title_label.setObjectName('dictionaryTitle')
        title_label.setWordWrap(True)
        header_layout.addWidget(title_label, 1)

        self.count_label = QLabel('0개')
        self.count_label.setObjectName('dictionaryCount')
        self.count_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(self.count_label)

        layout.addLayout(header_layout)

        self.scroll = QScrollArea()
        self.scroll.setObjectName('dictionaryScroll')
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.container = QWidget()
        self.container.setObjectName('dictionaryContainer')
        self.container_layout = QVBoxLayout(self.container)
        self.container_layout.setContentsMargins(2, 4, 2, 4)
        self.container_layout.setSpacing(7)
        self.container_layout.addStretch()

        self.scroll.setWidget(self.container)
        layout.addWidget(self.scroll, 1)

        action_layout = QHBoxLayout()
        action_layout.setSpacing(7)

        add_btn = QPushButton('+ 용어 추가')
        add_btn.setObjectName('dictionaryAdd')
        add_btn.setMinimumHeight(36)
        add_btn.clicked.connect(self.add_new_term)

        ai_add_btn = QPushButton('AI 용어집 추가')
        ai_add_btn.setObjectName('dictionaryAdd')
        ai_add_btn.setMinimumHeight(36)
        ai_add_btn.clicked.connect(self.open_ai_glossary_dialog)
        self.ai_add_btn = ai_add_btn

        clear_btn = QPushButton('전체 삭제')
        clear_btn.setObjectName('dictionaryAdd')
        clear_btn.setMinimumHeight(36)
        clear_btn.clicked.connect(self.clear_all_rows)

        action_layout.addWidget(add_btn, 1)
        action_layout.addWidget(ai_add_btn, 1)
        action_layout.addWidget(clear_btn, 1)
        layout.addLayout(action_layout)
        self.action_layout = action_layout

        bottom_layout = QHBoxLayout()
        bottom_layout.setSpacing(8)

        cancel_btn = QPushButton('취소')
        cancel_btn.setObjectName('secondaryBtn')
        cancel_btn.setFixedHeight(40)
        cancel_btn.clicked.connect(self.reject)

        save_btn = QPushButton('저장')
        save_btn.setObjectName('primaryBtn')
        save_btn.setFixedHeight(40)
        save_btn.clicked.connect(self.save_dictionary)

        bottom_layout.addWidget(cancel_btn)
        bottom_layout.addWidget(save_btn)
        layout.addLayout(bottom_layout)

        # 초기화 버튼은 작업 줄에 보이지만, 위젯 트리에는 맨 뒤에 붙여(이미 설치된 레이아웃에 추가하면 그때 부모가 정해진다)
        # 기존 버튼 번호(20-b01~20-b05)를 밀지 않고 20-b06 을 받는다.
        reset_btn = QPushButton('초기화')
        reset_btn.setObjectName('dictionaryAdd')
        reset_btn.setMinimumHeight(36)
        reset_btn.setToolTip('이 창을 열었을 때의 용어집으로 되돌립니다. 저장하기 전까지 실제로 저장되지 않습니다.')
        reset_btn.clicked.connect(self.reset_rows)
        action_layout.addWidget(reset_btn, 1)
        self.reset_btn = reset_btn

        # 초기화와 같은 이유로 맨 뒤에 붙인다: 20-b07
        wiki_btn = QPushButton('위키 인물 추가')
        wiki_btn.setObjectName('dictionaryAdd')
        wiki_btn.setMinimumHeight(36)
        wiki_btn.setToolTip('일본어 위키백과 작품 문서의 링크를 넣으면 등장인물 이름을 용어집에 추가합니다.\n'
                            '저장하기 전까지 실제로 저장되지 않습니다.')
        wiki_btn.clicked.connect(self.open_wiki_import)
        action_layout.addWidget(wiki_btn, 1)
        self.wiki_btn = wiki_btn

        self.update_count()

    def load_dictionary(self):
        for src, dst in sort_terms(self.dictionary).items():
            self.add_row(src, dst)

    def add_row(self, src='', dst=''):
        row_widget = QWidget()
        row_widget.setObjectName('dictionaryItem')
        row_widget.setProperty(ui_codes.LATE, True)

        row_layout = QHBoxLayout(row_widget)
        row_layout.setContentsMargins(10, 4, 6, 4)
        row_layout.setSpacing(4)

        source_edit = QLineEdit()
        source_edit.setObjectName('dictionarySource')
        source_edit.setPlaceholderText('일본어')
        source_edit.setText(str(src))

        arrow = QLabel('→')
        arrow.setObjectName('dictionaryArrow')
        arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)

        target_edit = QLineEdit()
        target_edit.setObjectName('dictionaryTarget')
        target_edit.setPlaceholderText('한국어')
        target_edit.setText(str(dst))

        remove_btn = QPushButton('×')
        remove_btn.setObjectName('dictionaryRemove')
        remove_btn.setFixedSize(30, 30)
        remove_btn.clicked.connect(lambda checked=False, widget=row_widget: self.remove_row(widget))

        row_layout.addWidget(source_edit, 1)
        row_layout.addWidget(arrow)
        row_layout.addWidget(target_edit, 1)
        row_layout.addWidget(remove_btn)

        self.container_layout.insertWidget(self.container_layout.count() - 1, row_widget)
        row = (row_widget, source_edit, target_edit)
        self.rows.append(row)
        for edit in (source_edit, target_edit):
            edit.textEdited.connect(lambda _text, r=row: setattr(self, '_last_edited', r))
            edit.editingFinished.connect(lambda r=row: self._on_row_edited(r))

        self.update_count()

        if not src and not dst:
            source_edit.setFocus()

    def add_new_term(self):
        """[+ 용어 추가] 빈 줄을 맨 뒤에 만든다. 앞서 입력한 용어가 겹치면 그것부터 고르게 한다."""
        if not self._resolve_all_duplicates():
            return
        self.add_row('', '')
        self._scroll_to_end()

    def _scroll_to_end(self):
        def _scroll():
            if _is_valid(self):
                self.container.adjustSize()    # 새 줄까지 높이를 먼저 반영해야 끝이 맞는다
                bar = self.scroll.verticalScrollBar()
                bar.setValue(bar.maximum())
        QTimer.singleShot(0, _scroll)    # 새 줄이 배치된 뒤에

    def _notice(self, title, text, icon=QMessageBox.Icon.Information):
        """알림 창. 위키 문서나 용어에서 온 글이 섞이므로 HTML 로 해석하지 않는다 (링크에 넣은 <img> 가 열리지 않게)."""
        box = QMessageBox(icon, title, text, QMessageBox.StandardButton.Ok, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.exec()

    # ---------- 같은 용어 ----------
    def _find_duplicate(self, row):
        """row 와 일본어가 같고 번역까지 입력된 다른 줄. 없으면 None."""
        source = row[1].text().strip()
        if not source or not row[2].text().strip():
            return None
        for other in self.rows:
            if other[0] is not row[0] and other[1].text().strip() == source and other[2].text().strip():
                return other
        return None

    def _on_row_edited(self, row):
        # 입력 칸의 포커스 처리가 끝난 뒤에 묻는다
        QTimer.singleShot(0, lambda: self._check_row(row))

    def _check_row(self, row):
        if not _is_valid(self) or not self.isVisible() or self._asking_duplicate:
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            # 누르는 중에 창을 띄우면 그 클릭이 사라진다: 뗀 뒤에 다시 본다
            QTimer.singleShot(50, lambda: self._check_row(row))
            return
        # 그 클릭으로 줄이 지워졌거나 다른 확인 창이 떴으면 묻지 않는다 (추가·저장 버튼은 스스로 검사한다)
        if QApplication.activeModalWidget() is not None or not any(r[0] is row[0] for r in self.rows):
            return
        other = self._find_duplicate(row)
        if other is not None and self._duplicate_key(row, other) not in self._kept_duplicates:
            self._resolve_duplicate(other, row)

    @staticmethod
    def _duplicate_key(row, other):
        return row[1].text().strip(), frozenset((row[2].text().strip(), other[2].text().strip()))

    def _ask_duplicate(self, source, old, new):
        """같은 용어의 두 번역 중 하나를 고르게 한다. 반환: 'old' | 'new' | None(다시 편집)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle('같은 용어가 있습니다')
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"'{source}'의 번역이 두 개입니다. 어느 쪽을 사용할까요?\n\n기존: {old}\n새로 입력: {new}")
        old_btn = box.addButton('기존 번역 사용', QMessageBox.ButtonRole.AcceptRole)
        new_btn = box.addButton('새 번역 사용', QMessageBox.ButtonRole.AcceptRole)
        edit_btn = box.addButton('다시 편집', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(old_btn)
        box.setEscapeButton(edit_btn)
        box.exec()
        return {old_btn: 'old', new_btn: 'new'}.get(box.clickedButton())

    def _resolve_duplicate(self, old_row, new_row):
        """겹친 두 줄 중 고르지 않은 줄을 지운다. '다시 편집'이면 둘 다 두고 False."""
        source = new_row[1].text().strip()
        old, new = old_row[2].text().strip(), new_row[2].text().strip()
        self._asking_duplicate = True
        try:
            if old == new:
                self._notice('같은 용어가 있습니다', f"'{source} → {old}'은(는) 이미 등록되어 있어 하나만 남깁니다.")
                choice = 'old'
            else:
                choice = self._ask_duplicate(source, old, new)
        finally:
            self._asking_duplicate = False
        if choice is None:
            self._kept_duplicates.add(self._duplicate_key(new_row, old_row))
            new_row[2].setFocus()
            return False
        self.remove_row((new_row if choice == 'old' else old_row)[0])
        logger.info("용어 중복 선택: %s", choice)
        return True

    def _resolve_all_duplicates(self):
        """남은 중복을 모두 고르게 한다. 하나라도 '다시 편집'이면 False."""
        for row in list(self.rows):
            while any(r[0] is row[0] for r in self.rows):
                other = self._find_duplicate(row)
                if other is None:
                    break
                old_row, new_row = sorted((row, other), key=lambda r: (r is self._last_edited, self.rows.index(r)))
                if not self._resolve_duplicate(old_row, new_row):
                    return False
        return True

    def remove_row(self, widget):
        for index, row in enumerate(self.rows):
            if row[0] is widget:
                self.rows.pop(index)
                widget.deleteLater()
                self.update_count()
                return

    def clear_all_rows(self):
        if not self.rows:
            return

        result = QMessageBox.question(
            self,
            '전체 삭제',
            f'현재 등록된 용어 {len(self.rows)}개를 모두 삭제하시겠습니까?\n\n이 작업은 저장하기 전까지 실제로 저장되지 않습니다.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )

        if result != QMessageBox.StandardButton.Yes:
            return

        self._clear_rows()
        self.update_count()

    def _clear_rows(self):
        for widget, source_edit, target_edit in self.rows:
            widget.deleteLater()
        self.rows.clear()

    def reset_rows(self):
        """[초기화] 창을 열었을 때의 용어집으로 되돌린다 (저장 전까지 실제 저장 안 됨)."""
        result = QMessageBox.question(
            self,
            '용어집 초기화',
            f'이 창을 열었을 때의 용어집({len(self._initial_dictionary)}개)으로 되돌리시겠습니까?\n'
            '지금까지 추가·수정·삭제한 내용은 사라집니다.\n\n'
            '이 작업은 저장하기 전까지 실제로 저장되지 않습니다.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if result != QMessageBox.StandardButton.Yes:
            return
        self._clear_rows()
        for src, dst in sort_terms(self._initial_dictionary).items():
            self.add_row(src, dst)
        self.update_count()

    def update_count(self):
        count = len(self.rows)
        self.count_label.setText(f'{count}개')

    def _source_paths(self):
        if self.source_paths is not None:
            return list(self.source_paths)
        parent = self.parent()
        path = getattr(parent, 'file_path', '') if parent is not None else ''
        return [path] if path else []

    def read_source_text(self):
        """이 용어집에 속한 파일(들)의 원문을 이어 붙인다.

        예전에는 부모 창의 file_path(번역 목록의 첫 파일)만 읽었다. [10-b02] 추가로 파일을 덧붙이면
        첫 파일은 예전에 넣은 다른 작품이라, 선택한 작품이 아닌 엉뚱한 원문으로 용어집이 만들어졌다.
        """
        parent = self.parent()
        log = parent.log_panel.add_log if hasattr(parent, 'log_panel') else None
        return read_source_text(self._source_paths(), log)

    def extract_json_source_text(self, data):
        return extract_json_source_text(data)

    def save_dictionary(self):
        if self._wiki_running():
            QMessageBox.information(self, '알림', '위키에서 등장인물을 가져오는 중입니다.\n끝난 뒤에 저장하세요.')
            return
        if not self._resolve_all_duplicates():
            return

        result = {}

        for widget, source_edit, target_edit in self.rows:
            source = source_edit.text().strip()
            target = target_edit.text().strip()

            if not source and not target:
                continue

            if source and not target:
                QMessageBox.warning(self, '알림', f"'{source}'의 한국어 번역을 입력하세요.")
                source_edit.setFocus()
                return

            if not source:
                QMessageBox.warning(self, '알림', '일본어 용어를 입력하세요.')
                source_edit.setFocus()
                return

            result[source] = target

        # 추출 중에 저장하면 창이 닫히면서(WA_DeleteOnClose) 추출 결과가 조용히 버려졌다. 먼저 확인한다.
        if self._glossary_thread_running():
            answer = QMessageBox.question(
                self,
                'AI 용어집 추출 중',
                "AI 용어집 추출이 아직 진행 중입니다.\n"
                "지금 저장하고 닫으면 추출 결과는 반영되지 않습니다.\n\n"
                "추출을 중단하고 지금까지의 용어만 저장할까요?\n"
                "(아니요를 누르면 창이 열린 채로 추출을 계속합니다)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            logger.info("AI 용어집 추출 중 저장: 사용자가 추출 중단 후 저장 선택")
            self._stop_ai_glossary_thread()

        self.dictionary = sort_terms(result)
        self.accept()

    # ---------- 위키 등장인물 ----------
    def _wiki_running(self):
        return self.wiki_thread is not None    # 결과를 받으면 on_wiki_finished 가 비운다

    def open_wiki_import(self):
        if self._wiki_running():
            return
        url, ok = QInputDialog.getText(
            self, '위키 인물 추가',
            '일본어 위키백과의 작품 문서 링크를 넣으세요.\n예: https://ja.wikipedia.org/wiki/작품명'
        )
        if not ok or not url.strip():
            return
        from glossary.wiki_names import WikiNamesError, title_from_url
        try:
            title_from_url(url)
        except WikiNamesError as e:
            self._notice('위키 인물 추가', str(e), QMessageBox.Icon.Warning)
            return
        self._set_wiki_running(True)
        self.wiki_thread = WikiNamesThread(url)
        self.wiki_thread.finished_signal.connect(self.on_wiki_finished)
        start_glossary_thread(self.wiki_thread)

    def _set_wiki_running(self, running):
        self.wiki_btn.setEnabled(not running)
        self.wiki_btn.setText('가져오는 중…' if running else '위키 인물 추가')

    def on_wiki_finished(self, terms, skipped, error):
        if not _is_valid(self):
            return
        self.wiki_thread = None
        self._set_wiki_running(False)
        logger.info("위키 등장인물: 용어 %d개, 건너뜀 %d개, 오류=%s", len(terms), len(skipped), error)
        if error:
            self._notice('위키 인물 추가', error, QMessageBox.Icon.Warning)
            return
        added, existed = self._add_terms(terms)
        if added:
            self._scroll_to_end()
        text = f"찾은 이름: {len(terms)}개\n새로 추가: {added}개\n기존 용어 유지: {existed}개"
        if skipped:
            shown = ', '.join(skipped[:10]) + (f' 외 {len(skipped) - 10}개' if len(skipped) > 10 else '')
            text += f"\n\n등록하지 않음 (읽는 법이 없거나 너무 짧음): {len(skipped)}개\n{shown}"
        if added:
            text += "\n\n목록 맨 뒤에 추가했습니다. 확인한 뒤 저장하세요."
        self._notice('위키 인물 추가', text)

    def _add_terms(self, terms):
        """terms 중 없는 용어만 맨 뒤에 추가한다. 반환: (추가한 수, 이미 있어 건너뛴 수)."""
        added = skipped = 0
        existing = {src.text().strip() for _w, src, _t in self.rows}
        for source, target in terms.items():
            source, target = str(source).strip(), str(target).strip()
            if not source or not target:
                continue
            if source in existing:
                skipped += 1
                continue
            existing.add(source)
            self.dictionary[source] = target
            self.add_row(source, target)
            added += 1
        return added, skipped

    def open_ai_glossary_dialog(self):
        try:
            parent = self.parent()
            if hasattr(parent, 'log_panel'):
                parent.log_panel.reset_time()

            all_text = self.read_source_text()

            if not all_text.strip():
                QMessageBox.warning(self, '알림', '분석할 원문을 찾을 수 없습니다.')
                return

            dialog = GlossaryAiDialog(self, text_length=len(all_text))

            if dialog.exec() != QDialog.DialogCode.Accepted:
                return

            if self._glossary_thread_running():
                return

            max_chunks, chunk, concurrency = dialog.get_values()
            percent = 100  # 전체(max_chunks=None)는 전체 원문 분석
            self._ai_glossary_cancelled = False
            self.current_glossary_session_id = f"glossary_{uuid.uuid4().hex[:8]}"

            self.ai_glossary_thread = GlossaryExtractThread(
                all_text,
                percent,
                chunk,
                self.model,
                self.rpm,
                None,
                ai_target=self.ai_target,
                session_id=self.current_glossary_session_id,
                check=self.is_ai_glossary_cancelled,
                max_chunks=max_chunks,
                concurrency=concurrency,
            )
            self.ai_glossary_thread.log_signal.connect(self.on_ai_glossary_log)
            if hasattr(parent, 'log_panel'):
                self.ai_glossary_thread.chunk_signal.connect(parent.log_panel.handle_chunk_event)
            self.ai_glossary_thread.finished_signal.connect(self.on_ai_glossary_finished)
            start_glossary_thread(self.ai_glossary_thread)
            logger.info("AI 용어집 추출 시작: 청크 수=%s 청크=%s 동시=%s 원문=%d자 target=%s",
                        max_chunks if max_chunks is not None else "전체", chunk, concurrency,
                        len(all_text), self.ai_target)
            self._set_extracting(True)
        except Exception as e:
            logger.exception("AI 용어집 추출 시작 실패")
            QMessageBox.critical(self, 'AI 용어집 오류', f"{type(e).__name__}: {e}")

    def is_ai_glossary_cancelled(self):
        return self._ai_glossary_cancelled

    def _stop_ai_glossary_thread(self):
        self._ai_glossary_cancelled = True
        sid = self.current_glossary_session_id
        if sid:
            threading.Thread(target=PlaygroundModel.force_stop_session, args=(sid,), daemon=True).start()
        if self._glossary_thread_running():
            try:
                self.ai_glossary_thread.wait(3000)
            except RuntimeError:
                pass

    def _glossary_thread_running(self):
        try:
            return self.ai_glossary_thread is not None and self.ai_glossary_thread.isRunning()
        except RuntimeError:
            return False

    def _set_extracting(self, running):
        """추출 중임을 창에서 바로 알 수 있게 버튼 문구와 창 제목을 바꾼다."""
        if not _is_valid(self):
            return
        btn = getattr(self, 'ai_add_btn', None)
        if btn is not None and _is_valid(btn):
            btn.setEnabled(not running)
            btn.setText('AI 용어집 추출 중…' if running else 'AI 용어집 추가')
        base = ui_codes.strip_code(self.windowTitle()).replace(' (AI 용어집 추출 중…)', '')
        self.setWindowTitle(f'{base} (AI 용어집 추출 중…)' if running else base)

    def reject(self):
        if self._glossary_thread_running():
            answer = QMessageBox.question(
                self,
                'AI 용어집 추출 중',
                "AI 용어집 추출이 아직 진행 중입니다.\n추출을 중단하고 창을 닫을까요?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            logger.info("AI 용어집 추출 중 창 닫기: 사용자가 추출 중단 선택")
        self._stop_ai_glossary_thread()
        super().reject()

    def closeEvent(self, event):
        if self._glossary_thread_running():
            # X 버튼도 취소와 같은 확인을 거친다. 확인되면 reject()가 추출을 멈추고 창을 닫는다.
            event.ignore()
            self.reject()
            return
        self._stop_ai_glossary_thread()
        super().closeEvent(event)

    def on_ai_glossary_log(self, text):
        if not _is_valid(self):
            return
        parent = self.parent()
        if hasattr(parent, 'log_panel'):
            parent.log_panel.add_log(f"[AI 용어집] {text}")

    def on_ai_glossary_finished(self, glossary, error):
        if not _is_valid(self):
            logger.warning("AI 용어집 결과 폐기: 용어집 창이 이미 닫힘 (용어 %d개, 오류=%s)",
                           len(glossary or {}), error)
            return
        self._set_extracting(False)
        logger.info("AI 용어집 추출 종료: 용어 %d개, 취소=%s, 오류=%s",
                    len(glossary or {}), self._ai_glossary_cancelled, error)
        parent = self.parent()
        sid = self.current_glossary_session_id
        self.current_glossary_session_id = None
        if sid:
            threading.Thread(target=PlaygroundModel.close_session, args=(sid,), daemon=True).start()

        if self._ai_glossary_cancelled:
            return

        if error:
            if hasattr(parent, 'log_panel'):
                parent.log_panel.add_log(f"[AI 용어집] 추출 실패: {error}")
            QMessageBox.critical(self, 'AI 용어집 오류', error)
            return

        if not glossary:
            if hasattr(parent, 'log_panel'):
                parent.log_panel.add_log('[AI 용어집] 추출된 용어가 없습니다.')
            QMessageBox.information(self, 'AI 용어집', '추출된 용어가 없습니다.')
            return

        added, skipped = self._add_terms(glossary)

        if hasattr(parent, 'log_panel'):
            parent.log_panel.add_log(f"[AI 용어집] 추출 완료: {len(glossary)}개 / 추가: {added}개 / 기존 용어: {skipped}개")

        QMessageBox.information(
            self,
            'AI 용어집 완료',
            f"AI 용어집 추출이 완료되었습니다.\n\n추출: {len(glossary)}개\n새로 추가: {added}개\n기존 용어: {skipped}개"
        )
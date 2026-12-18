"""창/버튼/입력칸 번호(UI 코드).

- 창 제목 앞에 항상 `[코드]` 를 붙인다. 예: `[10] AI 번역`
- Ctrl+D 디버그 모드: 버튼 글자가 `10-b08` 같은 번호로 바뀌고, 입력칸/콤보/목록/라벨/진행 막대/탭 왼쪽 위에
  `10-E01` 같은 노란 딱지가 붙는다. 이때 버튼/딱지를 누르면 번호만 클립보드에 복사되고
  원래 동작은 실행되지 않는다.

번호 규칙
- 창 코드는 WINDOW_CODES(클래스 이름 -> (코드, 이름))에서 찾는다. 창 클래스는 고치지 않는다.
- 버튼/입력칸 번호는 그 창의 위젯 트리 순서(findChildren)로 매긴다.
- 나타났다 사라지는 버튼은 LATE, 맨 뒤여야 하는 것은 LAST 속성을 준다.
  LAST 가 이미 있는 창에서 그보다 더 뒤에 둘 것은 LAST 에 2, 3… 을 준다(True = 1).
  (위젯 자신이나 창 아래의 조상 위젯 어디에 줘도 된다.) 다른 번호가 밀리지 않는다.
- 새 창을 만들면 WINDOW_CODES 와 DESIGN.md '창 번호' 표에 같이 추가한다.

이 파일은 PySide6 와 logging 만 쓴다(클릭 로그는 있으면 쓰고, 없으면 무시).
"""
import logging
import re

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox,
    QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QScrollBar, QTabBar,
    QTextEdit, QToolTip, QWidget,
)

try:
    from shiboken6 import isValid
except Exception:  # pragma: no cover
    def isValid(_obj):
        return True

LATE = "ui_code_late"
LAST = "ui_code_last"

_P_TEXT = "_ui_code_orig_text"
_P_MIN = "_ui_code_orig_min"
_P_CODE = "_ui_code_label"
BADGE_NAME = "ui_code_badge"
_BADGE_STYLE = (
    "QLabel{background:#FFE14D;color:#000;font-size:9px;font-weight:bold;"
    "padding:0 2px;border:1px solid #8A6D00;border-radius:2px;}"
)

# 클래스 이름 -> (코드, 창 이름). 바꾸면 DESIGN.md 의 '창 번호' 표도 같이 고친다.
WINDOW_CODES = {
    # 0x 메인
    "MainWindow": ("01", "MINE DOWNLOADER"),
    # 1x 번역
    "TranslateDialog": ("10", "AI 번역"),
    "ApiManagerDialog": ("11", "API 키 관리"),
    "OllamaManagerDialog": ("12", "로컬 AI (Ollama)"),
    "PlaygroundManagerDialog": ("13", "Playground 관리"),
    "ChunkCompareDialog": ("14", "청크 비교"),
    "PresetLoadDialog": ("15", "프리셋 불러오기"),
    "JapaneseCheckDialog": ("16", "일본어 검사"),
    "JapaneseGlossaryDialog": ("17", "단어집 및 일괄 치환"),
    "BatchTranslateDialog": ("18", "배치 번역"),
    # 2x 용어집
    "DictionaryDialog": ("20", "용어집 설정"),
    "GlossaryAiDialog": ("21", "AI 용어집 추가"),
    "GlossaryManagerDialog": ("22", "용어집 관리"),
    # 3x 작품 검색
    "MainWindow_Find": ("30", "작품 검색기"),
    "DetailDialog": ("31", "작품 상세 정보"),
    "TagSelectDialog": ("32", "태그 선택"),
    # 4x 설정
    "PathSettingsDialog": ("40", "환경 설정"),
    "EpubSettingsDialog": ("41", "EPUB 본문 설정"),
    "UpdateView": ("42", "업데이트"),
    # 5x QR
    "QRViewDialog": ("50", "번역 목록"),
    "EpisodeListDialog": ("51", "회차 목록"),
    "QRCodeDialog": ("52", "QR 코드 다운로드"),
    # 6x 추천
    "NovelRecommendDialog": ("60", "AI 추천"),
    # 7x 홈 대화상자
    "EditTitleDialog": ("70", "제목 수정"),
    "EditTitleRawDialog": ("71", "제목 수정 - 원본"),
    "EditActDialog": ("72", "작가의 말 트리거 수정"),
    "DownloadDetailDialog": ("73", "다운로드 설정"),
}

# 메인 창 안에서 바꿔 끼우는 페이지 클래스 이름. 보이는 페이지의 코드가 창 제목을 따른다.
# 이 앱의 MainWindow 는 페이지를 바꾸지 않으므로 비워 둔다.
PAGE_CLASSES = ()

_PREFIX_RE = re.compile(r"^\[[0-9A-F]{2}\] ?")
_FIELD_TYPES = (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox, QAbstractItemView)
# 딱지가 붙는 위젯 전체: 입력칸 + 라벨(T), 진행 막대(P), 탭 줄(B)
_BADGE_TYPES = (*_FIELD_TYPES, QLabel, QProgressBar, QTabBar)
# 딱지 종류. 종류마다 따로 번호를 매기므로 종류를 더해도 기존 번호는 밀리지 않는다(새 종류는 맨 뒤에 더한다).
FIELD_KINDS = ("E", "C", "L", "T", "P", "B")
# 라벨이 이 안에 있으면 부속품(버튼 글자, 표 칸 안 위젯 등)으로 보고 번호를 주지 않는다
_LABEL_SKIP_PARENTS = (QAbstractButton, QAbstractItemView, QTabBar)
_SUB_BUTTON_PARENTS = (QTabBar, QLineEdit, QAbstractSpinBox, QComboBox, QAbstractItemView, QScrollBar)
_ACTIVATE_KEYS = (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter)
_ENTER_KEYS = (Qt.Key.Key_Return, Qt.Key.Key_Enter)
_MOUSE = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick)
_WATCHED = frozenset((
    QEvent.Type.Show, QEvent.Type.WindowTitleChange, QEvent.Type.KeyPress, QEvent.Type.KeyRelease,
    QEvent.Type.ShortcutOverride, QEvent.Type.Shortcut, *_MOUSE,
))


# ---------- 번호 계산 ----------
def strip_code(title):
    """창 제목 앞의 `[코드] ` 를 떼어 낸다."""
    return _PREFIX_RE.sub("", title or "", count=1)


def _names(widget):
    return [c.__name__ for c in type(widget).__mro__]


def code_of(widget):
    """위젯 클래스(와 부모 클래스) 이름으로 WINDOW_CODES 에서 코드를 찾는다. 없으면 None."""
    for name in _names(widget):
        entry = WINDOW_CODES.get(name)
        if entry:
            return entry[0]
    return None


def owner_of(widget):
    """코드가 있는 첫 조상(자기 자신 포함). 코드 없는 창을 만나면 멈추고 None."""
    w = widget
    while w is not None:
        if code_of(w):
            return w
        if w.isWindow():
            return None
        w = w.parentWidget()
    return None


def title_code(window):
    """창 제목에 붙일 코드: 보이는 페이지가 있으면 그 페이지의 코드, 아니면 창 코드."""
    if PAGE_CLASSES:
        for page in window.findChildren(QWidget):
            if page.isVisible() and set(_names(page)) & set(PAGE_CLASSES):
                return code_of(page)
    return code_of(window)


def _is_internal(w):
    return w.objectName().startswith("qt_")


def field_kind(widget):
    """E(줄/글 입력, 숫자칸), C(콤보), L(목록/표/트리), T(라벨), P(진행 막대), B(탭 줄).

    콤보 안 입력칸, 버튼/표 안 라벨, 딱지 자신 같은 부속품은 None.
    """
    if isinstance(widget, QHeaderView) or _is_badge(widget):
        return None
    if _is_internal(widget) and not isinstance(widget, QTabBar):  # 탭 위젯의 탭 줄 이름은 qt_tabwidget_tabbar
        return None
    skip = (QComboBox, QAbstractSpinBox)
    if isinstance(widget, QComboBox):
        kind = "C"
    elif isinstance(widget, QAbstractItemView):
        kind = "L"
    elif isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
        kind = "E"
    elif isinstance(widget, QTabBar):
        kind = "B"
    elif isinstance(widget, QProgressBar):
        kind = "P"
    elif isinstance(widget, QLabel):
        if widget.isWindow():  # 풍선 도움말 등
            return None
        kind = "T"
        skip = (*skip, *_LABEL_SKIP_PARENTS)
    else:
        return None
    p = widget.parentWidget()
    while p is not None:
        if isinstance(p, skip):
            return None
        if p.isWindow():
            break
        p = p.parentWidget()
    return kind


def _is_sub_button(btn):
    return _is_internal(btn) or isinstance(btn.parentWidget(), _SUB_BUTTON_PARENTS)


def _rank(widget, owner):
    """0: 보통, 1: LATE, 2 이상: LAST(1 + LAST 값, True = 1). 위젯이나 owner 아래 조상에 붙은 속성을 본다."""
    rank = 0
    w = widget
    while w is not None and w is not owner:
        last = w.property(LAST)
        if last:
            try:
                return 1 + max(1, int(last))
            except (TypeError, ValueError):
                return 2
        if w.property(LATE):
            rank = 1
        w = w.parentWidget()
    return rank


def _ordered(owner, items):
    mine = [w for w in items if owner_of(w) is owner]
    return sorted(mine, key=lambda w: _rank(w, owner))  # 안정 정렬: 같은 순위는 트리 순서 유지


def buttons_of(owner):
    """owner 창의 버튼을 번호 순서대로."""
    return _ordered(owner, [b for b in owner.findChildren(QAbstractButton) if not _is_sub_button(b)])


def fields_of(owner):
    """owner 창의 딱지 위젯을 종류별(FIELD_KINDS)로 번호 순서대로."""
    out = {k: [] for k in FIELD_KINDS}
    for w in owner.findChildren(QWidget):
        if isinstance(w, _BADGE_TYPES):
            kind = field_kind(w)
            if kind:
                out[kind].append(w)
    return {k: _ordered(owner, v) for k, v in out.items()}


def button_code(btn):
    """`10-b08` 형식. 코드 없는 창의 버튼이면 None."""
    owner = owner_of(btn)
    if owner is None or _is_sub_button(btn):
        return None
    try:
        n = buttons_of(owner).index(btn) + 1
    except ValueError:
        return None
    return f"{code_of(owner)}-b{n:02d}"


def field_code(widget):
    """`10-E01` 형식. 부속품이거나 코드 없는 창이면 None."""
    kind = field_kind(widget)
    owner = owner_of(widget) if kind else None
    if owner is None:
        return None
    try:
        n = fields_of(owner)[kind].index(widget) + 1
    except ValueError:
        return None
    return f"{code_of(owner)}-{kind}{n:02d}"


def _orig_text(btn):
    orig = btn.property(_P_TEXT)
    return orig if orig is not None else btn.text()


def _has_default_button(window):
    for b in window.findChildren(QPushButton):
        try:
            if b.isDefault() or b.autoDefault():
                return True
        except RuntimeError:
            continue
    return False


# ---------- 표시 바꾸기 ----------
def _label_button(btn, code):
    label = btn.property(_P_CODE)
    if label is None:
        btn.setProperty(_P_MIN, btn.minimumSize())
        size = btn.size() if btn.isVisible() else btn.sizeHint()
        btn.setMinimumSize(size.expandedTo(btn.minimumSize()))  # 짧은 번호로 레이아웃이 줄지 않게
        btn.setProperty(_P_TEXT, btn.text())
    elif btn.text() != label:
        btn.setProperty(_P_TEXT, btn.text())  # 디버그 중에 앱이 글자를 바꿨다
    if btn.text() != code:
        btn.setText(code)
    btn.setProperty(_P_CODE, code)


def _restore_button(btn):
    label = btn.property(_P_CODE)
    if label is None:
        return
    orig = btn.property(_P_TEXT)
    if btn.text() == label and orig is not None:
        btn.setText(orig)
    size = btn.property(_P_MIN)
    if isinstance(size, QSize):
        btn.setMinimumSize(size)
    for p in (_P_TEXT, _P_MIN, _P_CODE):
        btn.setProperty(p, None)


def _attach_badge(field, code):
    badge = field.findChild(QLabel, BADGE_NAME, Qt.FindChildOption.FindDirectChildrenOnly)
    if badge is None:
        badge = QLabel(field)
        badge.setObjectName(BADGE_NAME)
        badge.setStyleSheet(_BADGE_STYLE)
        badge.setCursor(Qt.CursorShape.PointingHandCursor)
    if badge.text() != code:
        badge.setText(code)
        badge.adjustSize()
    badge.move(0, 0)
    badge.raise_()
    badge.show()


def _remove_badges(window):
    for badge in window.findChildren(QLabel, BADGE_NAME):
        badge.hide()
        badge.setParent(None)
        badge.deleteLater()


def _is_badge(obj):
    return isinstance(obj, QLabel) and obj.objectName() == BADGE_NAME


# ---------- 클릭 로그용 이름 ----------
_VERSION_RE = re.compile(r"\s+-\s+v\d+(?:\.\d+)*\S*\s*$")


def _clean_title(title):
    return _VERSION_RE.sub("", title or "").strip()


def click_window_title(btn):
    """클릭 로그의 창 이름. 코드 없는 대화상자(메시지 상자 등)는 부모 창을 앞에 붙인다: '[10] AI 번역 › 제목'."""
    owner = owner_of(btn)
    if owner is not None:
        return _clean_title(owner.window().windowTitle())
    win = btn.window()
    own = _clean_title(win.windowTitle())
    parent = win.parentWidget()
    if parent is not None:
        top = owner_of(parent) or parent.window()
        head = _clean_title(top.windowTitle())
        if head and top is not win:
            return f"{head} › {own}" if own else head
    return own


def _plain(text):
    """'&Yes' 같은 단축키 표시를 뗀다 ('&&' 는 '&' 하나로)."""
    return str(text or "").replace("&&", "\0").replace("&", "").replace("\0", "&")


def _nearby_label(btn):
    """아이콘·글자 없는 버튼(켜고 끄는 스위치 등) 옆에서 이름이 될 라벨을 찾는다: buddy, 아니면 같은 줄에서 가장 가까운 라벨."""
    parent = btn.parentWidget()
    if parent is None:
        return ""
    labels = [lb for lb in parent.findChildren(QLabel) if (lb.text() or "").strip() and lb.isVisible()]
    for lb in labels:
        if lb.buddy() is btn:
            return lb.text().strip()
    try:
        c = btn.mapTo(parent, btn.rect().center())
    except RuntimeError:
        return ""
    best, best_d = "", None
    for lb in labels:
        r = lb.geometry()
        if lb.parentWidget() is not parent or not (r.top() <= c.y() <= r.bottom()):
            continue
        d = min(abs(r.right() - c.x()), abs(r.left() - c.x()))
        if best_d is None or d < best_d:
            best, best_d = lb.text().strip(), d
    return best


def click_label(btn):
    text = _plain(_orig_text(btn)).strip()
    if not text:
        # 아이콘만 있는 버튼(×, ⚙, 스위치 등): 이름표, 툴팁, 옆 라벨, objectName 순으로 무엇을 눌렀는지 남긴다
        hint = (btn.accessibleName() or btn.toolTip() or "").strip() or _nearby_label(btn)
        hint = _plain(hint) or btn.objectName() or type(btn).__name__
        text = f"(아이콘: {hint})"
    if btn.isCheckable():
        # 앱 필터는 버튼보다 먼저 이벤트를 받으므로 아직 바뀌기 전 상태다
        new = (not btn.isChecked()) or btn.autoExclusive()
        text += " → 켬" if new else " → 끔"
    return text


# ---------- 앱 전체 이벤트 필터 ----------
class UiCodes(QObject):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.enabled = False
        self.log = logging.getLogger("app.ui_codes")
        self._titling = False
        self._pending = {}
        try:  # 클릭 로그(UiLog). 없어도 동작한다.
            from system.debug_log import log_click as clicks
            self.clicks = clicks
        except Exception:
            pass

    # ----- 창 제목 -----
    def _apply_title(self, window):
        code = title_code(window)
        if not code or self._titling:
            return
        title = window.windowTitle()
        new = f"[{code}] {strip_code(title)}".rstrip()
        if new != title:
            self._titling = True
            try:
                window.setWindowTitle(new)
            finally:
                self._titling = False

    # ----- 디버그 모드 -----
    def toggle(self):
        self.enabled = not self.enabled
        self.log.info("디버그 모드 %s", "ON" if self.enabled else "OFF")
        for w in self.app.topLevelWidgets():
            try:
                if not isValid(w):
                    continue
                if self.enabled:
                    if w.isVisible():
                        self._label_window(w)
                else:
                    self._restore_window(w)
            except RuntimeError:
                continue

    def _label_window(self, window):
        owners = [window] if code_of(window) else []
        if PAGE_CLASSES:
            owners += [p for p in window.findChildren(QWidget) if set(_names(p)) & set(PAGE_CLASSES)]
        for owner in owners:
            code = code_of(owner)
            for n, b in enumerate(buttons_of(owner), 1):
                _label_button(b, f"{code}-b{n:02d}")
            for kind, items in fields_of(owner).items():
                for n, f in enumerate(items, 1):
                    _attach_badge(f, f"{code}-{kind}{n:02d}")

    def _restore_window(self, window):
        for b in window.findChildren(QAbstractButton):
            try:
                _restore_button(b)
            except RuntimeError:
                continue
        _remove_badges(window)

    def _schedule(self, window):
        if not self._pending:
            QTimer.singleShot(0, self._flush)
        self._pending[id(window)] = window

    def _flush(self):
        pending, self._pending = list(self._pending.values()), {}
        for w in pending:
            try:
                if self.enabled and isValid(w) and w.isVisible():
                    self._label_window(w)
            except RuntimeError:
                continue

    # ----- 복사 / 로그 -----
    def _copy(self, code, widget):
        QApplication.clipboard().setText(code)
        QToolTip.showText(QCursor.pos(), f"복사됨: {code}", widget)
        self.log.info("[DEBUG-COPY] %s", code)

    def _log_click(self, btn):
        clicks = getattr(self, "clicks", None)
        if clicks is None:
            return
        title = click_window_title(btn)
        text = click_label(btn)
        clicks(title, text, button_code(btn) or "-")

    # ----- 필터 -----
    def eventFilter(self, obj, event):
        try:
            et = event.type()
            if et not in _WATCHED:
                return False
            return self._filter(obj, event, et)
        except RuntimeError:
            return False
        except Exception:
            self.log.exception("UI 코드 이벤트 필터 오류")
            return False

    def _filter(self, obj, event, et):
        if et in (QEvent.Type.Show, QEvent.Type.WindowTitleChange):
            if isinstance(obj, QWidget):
                if obj.isWindow():
                    self._apply_title(obj)
                elif PAGE_CLASSES and et == QEvent.Type.Show and set(_names(obj)) & set(PAGE_CLASSES):
                    self._apply_title(obj.window())
                if (
                    self.enabled and et == QEvent.Type.Show and not _is_badge(obj)
                    and (obj.isWindow() or isinstance(obj, (QAbstractButton, *_BADGE_TYPES)))
                ):
                    self._schedule(obj.window())
            return False

        if et == QEvent.Type.ShortcutOverride:
            if self._is_ctrl_d(event):
                event.accept()  # 다른 단축키보다 먼저 KeyPress 로 받는다
                return True
            return False

        if et == QEvent.Type.Shortcut:
            if not self.enabled:
                return False
            w = obj if isinstance(obj, QWidget) else obj.parent()
            if isinstance(w, QWidget) and owner_of(w) is None:
                return False  # 코드 없는 창(메시지 상자 등)은 건드리지 않는다
            if isinstance(obj, QAbstractButton):
                code = button_code(obj)
                if code:
                    self._copy(code, obj)
            return True

        if et in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            return self._key(obj, event, et)

        if et in _MOUSE:
            return self._mouse(obj, event, et)
        return False

    @staticmethod
    def _is_ctrl_d(event):
        return bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier) and event.key() == Qt.Key.Key_D

    def _key(self, obj, event, et):
        if self._is_ctrl_d(event):
            if et == QEvent.Type.KeyPress and not event.isAutoRepeat():
                self.toggle()
            return True
        key = event.key()
        if isinstance(obj, QAbstractButton) and key in _ACTIVATE_KEYS:
            if self.enabled:
                code = button_code(obj)
                if code:
                    if et == QEvent.Type.KeyPress and not event.isAutoRepeat():
                        self._copy(code, obj)
                    return True
            elif et == QEvent.Type.KeyPress and obj.isEnabled() and not event.isAutoRepeat():
                self._log_click(obj)
            return False
        if (
            self.enabled and et == QEvent.Type.KeyPress and key in _ENTER_KEYS
            and isinstance(obj, QWidget)
            and not isinstance(obj, (QAbstractButton, QTextEdit, QPlainTextEdit))
            and owner_of(obj) is not None
            and _has_default_button(obj.window())
        ):
            return True  # 대화상자 기본 버튼이 눌리지 않게
        return False

    def _mouse(self, obj, event, et):
        if self.enabled and _is_badge(obj):
            if et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._copy(obj.text(), obj)
            return True
        if not isinstance(obj, QAbstractButton):
            return False
        if self.enabled:
            code = button_code(obj)
            if code is None:
                return False
            if et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._copy(code, obj)
            return True
        if (
            et == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
            and obj.isEnabled() and obj.rect().contains(event.position().toPoint())
        ):
            self._log_click(obj)
        return False


_instance = None


def install(app):
    """앱 전체 필터를 설치한다. 종료 직전(aboutToQuit)에 먼저 떼어 낸다."""
    global _instance
    if _instance is None:
        _instance = UiCodes(app)
        app.installEventFilter(_instance)
        app.aboutToQuit.connect(uninstall)
    return _instance


def uninstall():
    """종료 중에 파이썬 필터가 불리면 Qt 가 죽을 수 있으므로 먼저 뗀다."""
    global _instance
    inst, _instance = _instance, None
    if inst is not None:
        try:
            inst.app.removeEventFilter(inst)
        except RuntimeError:
            pass

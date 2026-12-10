from system.BasicUi import ToggleSwitch
from PySide6.QtWidgets import (
    QWidget, QFrame, QHBoxLayout,
    QLineEdit, QPushButton, QLabel, QComboBox,
    QCheckBox, QProgressBar, QSizePolicy
)
from PySide6.QtCore import Qt, Signal
import find.site_list as sl
import find.findsyou as findsyou
from .custom_widgets import MarqueeLabel
from UI import ui_codes

class HomeHeaderBar(QWidget):
    reco_clicked = Signal()
    gloss_clicked = Signal()
    epub_clicked = Signal()
    trans_clicked = Signal()
    qr_clicked = Signal()
    setting_clicked = Signal()
    batch_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        app_title = QLabel("목록")
        app_title.setObjectName("app_title")
        layout.addWidget(app_title)
        layout.addStretch()

        def make_spacer():
            lbl = QLabel("‖")
            lbl.setObjectName("lbl_original_title")
            return lbl

        self.reco_bt = QPushButton("AI 작품 추천")
        self.reco_bt.setObjectName("secondaryBtn")
        self.reco_bt.clicked.connect(self.reco_clicked.emit)
        layout.addWidget(self.reco_bt)

        layout.addWidget(make_spacer())

        self.gloss_bt = QPushButton("용어집 관리")
        self.gloss_bt.setObjectName("secondaryBtn")
        self.gloss_bt.clicked.connect(self.gloss_clicked.emit)
        layout.addWidget(self.gloss_bt)

        layout.addWidget(make_spacer())

        self.epub_btn = QPushButton("EPUB 변환")
        self.epub_btn.setObjectName("secondaryBtn")
        self.epub_btn.clicked.connect(self.epub_clicked.emit)
        layout.addWidget(self.epub_btn)

        self.translate_btn = QPushButton("AI 번역")
        self.translate_btn.setObjectName("secondaryBtn")
        self.translate_btn.clicked.connect(self.trans_clicked.emit)
        layout.addWidget(self.translate_btn)

        self.qr_btn = QPushButton("번역 목록")
        self.qr_btn.setObjectName("secondaryBtn")
        self.qr_btn.clicked.connect(self.qr_clicked.emit)
        layout.addWidget(self.qr_btn)

        self.batch_btn = QPushButton("배치 번역")
        self.batch_btn.setObjectName("secondaryBtn")
        self.batch_btn.setProperty(ui_codes.LAST, True)  # 뒤에 추가한 버튼: 기존 UI 코드 번호를 밀지 않는다
        self.batch_btn.clicked.connect(self.batch_clicked.emit)
        layout.addWidget(self.batch_btn)

        layout.addWidget(make_spacer())

        self.manager_path_btn = QPushButton("환경 설정")
        self.manager_path_btn.setObjectName("secondaryBtn")
        self.manager_path_btn.clicked.connect(self.setting_clicked.emit)
        layout.addWidget(self.manager_path_btn)

class SiteSearchBar(QFrame):
    def __init__(self, main_window, parent=None):
        super().__init__(parent)
        self.setObjectName("CardFrame_ui")
        self.main_window = main_window

        layout = QHBoxLayout(self)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch()

        for site_key in sl.Sites:
            btn = QPushButton(f"{sl.SITES.get(site_key, {}).get('name')} 검색")
            btn.setObjectName("secondaryBtn")
            btn.clicked.connect(lambda _, k=site_key: self.open_search_window(k))
            layout.addWidget(btn)

        layout.addStretch()

    def open_search_window(self, site_key):
        dialog = findsyou.MainWindow_Find(site_key, self.main_window)
        dialog.show()

class UrlInputBar(QWidget):
    submitted = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.address_edit = QLineEdit(self)
        self.address_edit.setPlaceholderText("작품 URL을 입력하세요")
        self.address_edit.setFixedHeight(40)
        self.address_edit.returnPressed.connect(self.submitted.emit)

        self.add_btn = QPushButton("추가")
        self.add_btn.setObjectName("primaryBtn")
        self.add_btn.setFixedSize(90, 40)
        self.add_btn.clicked.connect(self.submitted.emit)

        layout.addWidget(self.address_edit, 1)
        layout.addWidget(self.add_btn)

class ListControlBar(QWidget):
    filter_changed = Signal()
    sort_changed = Signal()
    refresh_clicked = Signal()
    group_delete_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("목록에서 작품 검색")
        self.search_edit.setFixedHeight(36)
        self.search_edit.textChanged.connect(lambda *_: self.filter_changed.emit())

        self.sort_combo = QComboBox(self)
        self.sort_combo.setFixedHeight(36)
        self.sort_combo.addItems([
            "이름순", "역이름순", "남은 화수순", "역 남은 화수순",
            "최근 다운로드순", "역 최근 다운로드순", "최신화 날짜순", "역 최신화 날짜순"
        ])
        self.sort_combo.currentIndexChanged.connect(lambda *_: self.sort_changed.emit())

        self.refresh_btn = QPushButton("새로고침", self)
        self.refresh_btn.setObjectName("secondaryBtn")
        self.refresh_btn.setFixedHeight(36)
        self.refresh_btn.setEnabled(False)
        self.refresh_btn.clicked.connect(self.refresh_clicked.emit)

        self.filter_chk = ToggleSwitch("남은 화수 있음", self)
        self.filter_chk.stateChanged.connect(lambda *_: self.filter_changed.emit())

        # 나중에 넣은 그룹 콤보/버튼은 LAST: 기존 UI 코드 번호를 밀지 않는다
        self.group_combo = QComboBox(self)
        self.group_combo.setFixedHeight(36)
        self.group_combo.setMinimumWidth(110)
        self.group_combo.setToolTip("그룹으로 거르기 (작품을 오른쪽 클릭해 그룹을 바꿉니다)")
        self.group_combo.setProperty(ui_codes.LAST, True)
        self.group_combo.currentIndexChanged.connect(lambda *_: self._on_group_changed())

        self.group_del_btn = QPushButton("그룹 삭제", self)
        self.group_del_btn.setObjectName("secondaryBtn")
        self.group_del_btn.setFixedHeight(36)
        self.group_del_btn.setEnabled(False)
        self.group_del_btn.setProperty(ui_codes.LAST, True)
        self.group_del_btn.clicked.connect(self.group_delete_clicked.emit)

        layout.addWidget(self.search_edit, 1)
        layout.addWidget(self.group_combo)
        layout.addWidget(self.group_del_btn)
        layout.addWidget(self.sort_combo)
        layout.addWidget(self.refresh_btn)
        layout.addWidget(self.filter_chk)

    def selected_group(self):
        return self.group_combo.currentData() or ""

    def set_groups(self, names, all_label, none_label, done_name):
        """콤보 항목을 다시 채운다. 고르고 있던 그룹이 남아 있으면 그대로 둔다."""
        current = self.selected_group() or all_label
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        for name in [all_label, none_label, *names]:
            self.group_combo.addItem(name, name)
        idx = self.group_combo.findData(current)
        self.group_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.group_combo.blockSignals(False)
        self._done_name, self._fixed = done_name, (all_label, none_label, done_name)
        self._update_del_btn()

    def _update_del_btn(self):
        fixed = getattr(self, "_fixed", ())
        self.group_del_btn.setEnabled(bool(self.selected_group()) and self.selected_group() not in fixed)

    def _on_group_changed(self):
        self._update_del_btn()
        self.filter_changed.emit()

class DownloadBottomBar(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("CardFrame_ui")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(12)

        self.title_lbl = MarqueeLabel("작품...")
        self.title_lbl.setObjectName("title_lbl")
        self.title_lbl.setMinimumWidth(150)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedHeight(12)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        self.progress_lbl = QLabel("0.0%")
        self.progress_lbl.setObjectName("prograss")
        self.progress_lbl.setFixedWidth(65)
        self.progress_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.queue_lbl = QLabel("대기: 0건")
        self.queue_lbl.setObjectName("lbl_original_title")
        self.queue_lbl.setFixedWidth(75)
        self.queue_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        # 지금 받는 작품만 중지한다 (대기 중인 작품은 이어서 받는다)
        self.stop_btn = QPushButton("중지")
        self.stop_btn.setToolTip("지금 받는 작품의 다운로드를 중지합니다. 이미 받은 화는 백업에 남습니다.")
        self.stop_btn.setProperty(ui_codes.LAST, True)  # 뒤에 추가한 버튼: 기존 UI 코드 번호를 밀지 않는다

        layout.addWidget(self.title_lbl, 2)
        layout.addWidget(self.progress_bar, 3)
        layout.addWidget(self.progress_lbl)
        layout.addWidget(self.queue_lbl)
        layout.addWidget(self.stop_btn)

    def set_task_info(self, title_text, start, end):
        self.stop_btn.setEnabled(True)
        self.title_lbl.setText(f"{title_text} ({start}~{end}화)")
        self.progress_lbl.setText("0.0%")
        self.progress_bar.setValue(0)

    def set_stopping(self):
        self.stop_btn.setEnabled(False)
        self.progress_lbl.setText("중지 중…")

    def update_progress(self, text, val=None):
        self.progress_lbl.setText(text)
        if val is not None:
            self.progress_bar.setValue(val)

    def update_queue_count(self, count):
        self.queue_lbl.setText(f"대기: {count}건")
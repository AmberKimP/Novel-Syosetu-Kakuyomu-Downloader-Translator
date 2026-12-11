"""[18] 배치 번역: 작품 진행 기록(DATA/progress.json)을 보여 주고, 고른 작품의 다운로드 파일을 번역창(10)에 넣는다.

- 각 작품 옆에 몇 화까지 받았는지(다운로드), 몇 화까지 번역했는지(번역)를 보여 준다.
- 보기(기본: '추가 번역 가능'): 받은 화가 번역한 화보다 많거나 실패 청크가 남은 작품만 /
  '번역 완료': 받은 화까지 다 번역했고 실패 청크도 없는 작품만 /
  '전체': 모든 작품.
- '번역 오류': 번역할 때 실패로 남은 청크 수 (범위 폴더별 failed.json 합계). 같은 파일을 다시 번역하면 그 청크만 재번역한다.
- '체크 항목 번역' / '전체 번역'(보이는 작품 중 추가 번역 가능한 것): 번역창에 파일을 넣는다.
  번역 시작은 번역창에서 모델·설정을 확인하고 누른다(유료 API 비용이 나가므로).
"""
from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QRadioButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from system import progress
from UI import ui_codes

COL_CHECK, COL_TITLE, COL_DOWN, COL_TRANS, COL_STATE, COL_ERROR = range(6)
HEADERS = ["", "제목", "다운로드", "번역", "상태", "번역 오류"]
ERROR_COLOR = "#d9534f"


def error_text(row):
    """'번역 오류' 칸 글자와 툴팁: 실패 청크가 없으면 ('-', '')."""
    total = int(row.get("failed") or 0)
    if total <= 0:
        return "-", ""
    lines = [f"번역할 때 실패로 남은 청크 {total}개"]
    for folder, count, when in row.get("failed_detail") or []:
        lines.append(f"- {folder}: {count}개" + (f" ({when})" if when else ""))
    lines.append("같은 파일을 번역창에서 다시 번역하면 실패한 청크만 다시 번역합니다.")
    return f"실패 청크 {total}개", "\n".join(lines)

# 보기 종류: (키, 글자). 첫 번째가 기본 보기다.
VIEW_PENDING, VIEW_DONE, VIEW_ALL = 'pending', 'done', 'all'
VIEWS = ((VIEW_PENDING, '추가 번역 가능'), (VIEW_DONE, '번역 완료'), (VIEW_ALL, '전체'))


def needs_work(row):
    """더 번역할 것이 있는가: 받은 화가 번역한 화보다 많거나, 실패로 남은 청크가 있다."""
    return bool(row['pending']) or int(row.get('failed') or 0) > 0


def row_visible(row, view):
    """이 보기에서 작품을 보여 주는가."""
    if view == VIEW_PENDING:
        return needs_work(row)
    if view == VIEW_DONE:
        return bool(row['downloaded']) and not needs_work(row)
    return True


class BatchTranslateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("배치 번역")
        self.resize(820, 560)
        self.main_window = parent
        self._rows = []

        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.view_group = QButtonGroup(self)
        self.view_buttons = {}
        for key, text in VIEWS:
            btn = QRadioButton(text)
            self.view_group.addButton(btn)
            self.view_buttons[key] = btn
            top.addWidget(btn)
        self.view_buttons[VIEW_PENDING].setChecked(True)  # 기본: 추가 번역 가능한 작품만
        self.view_group.buttonToggled.connect(lambda _b, on: on and self._apply_filter())
        self.refresh_btn = QPushButton("새로고침")
        self.refresh_btn.clicked.connect(self.reload)
        self.summary_lbl = QLabel("")
        top.addStretch()
        top.addWidget(self.summary_lbl)
        top.addWidget(self.refresh_btn)
        layout.addLayout(top)

        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_TITLE, QHeaderView.ResizeMode.Stretch)
        for col in (COL_CHECK, COL_DOWN, COL_TRANS, COL_STATE, COL_ERROR):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        self.check_all_btn = QPushButton("보이는 항목 모두 체크")
        self.check_all_btn.clicked.connect(lambda: self._set_visible_checks(True))
        self.check_errors_btn = QPushButton("번역 오류 있는 항목 모두 체크")
        self.check_errors_btn.setToolTip("실패로 남은 청크가 있는 작품을 모두 체크합니다 (다른 체크는 그대로 둡니다)")
        self.check_errors_btn.setProperty(ui_codes.LAST, True)   # 기존 버튼 번호가 바뀌지 않게 번호는 맨 뒤
        self.check_errors_btn.clicked.connect(self.check_error_rows)
        self.uncheck_btn = QPushButton("체크 해제")
        self.uncheck_btn.clicked.connect(lambda: self._set_visible_checks(False))
        self.trans_checked_btn = QPushButton("체크 항목 번역")
        self.trans_checked_btn.clicked.connect(self.translate_checked)
        self.trans_all_btn = QPushButton("전체 번역")
        self.trans_all_btn.clicked.connect(self.translate_all)
        bottom.addWidget(self.check_all_btn)
        bottom.addWidget(self.check_errors_btn)
        bottom.addWidget(self.uncheck_btn)
        bottom.addStretch()
        bottom.addWidget(self.trans_checked_btn)
        bottom.addWidget(self.trans_all_btn)
        layout.addLayout(bottom)

        self.reload()

    # ---------- 목록 ----------
    def reload(self):
        try:
            works = progress.sync_all()
        except Exception:
            works = progress.load_works()
        self._rows = progress.rows(works)
        self.table.setRowCount(len(self._rows))
        for i, r in enumerate(self._rows):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check.setCheckState(Qt.CheckState.Unchecked)
            self.table.setItem(i, COL_CHECK, check)
            self.table.setItem(i, COL_TITLE, QTableWidgetItem(r["title"]))
            self.table.setItem(i, COL_DOWN, self._num_item(f'{r["downloaded"]}화' if r["downloaded"] else "-"))
            trans = f'{r["translated"]}화' if r["translated"] else "-"
            if r["translated_count"] > r["translated"]:
                trans += f' (총 {r["translated_count"]}개)'  # 뒤쪽에도 번역된 화가 있지만 사이에 빠진 화가 있다
            self.table.setItem(i, COL_TRANS, self._num_item(trans))
            if r["pending"]:
                state = f'추가 번역 가능 (+{r["downloaded"] - r["translated"]}화)'
            elif r.get("failed"):
                state = "번역 오류: 다시 번역 필요"
            elif r["downloaded"]:
                state = "번역 완료"
            else:
                state = "받은 화 없음"
            self.table.setItem(i, COL_STATE, QTableWidgetItem(state))
            text, tip = error_text(r)
            err = self._num_item(text)
            if tip:
                err.setToolTip(tip)
                err.setForeground(QBrush(QColor(ERROR_COLOR)))
            self.table.setItem(i, COL_ERROR, err)
        self._apply_filter()

    @staticmethod
    def _num_item(text):
        item = QTableWidgetItem(text)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        return item

    def current_view(self):
        for key, btn in self.view_buttons.items():
            if btn.isChecked():
                return key
        return VIEW_PENDING

    def set_view(self, view):
        self.view_buttons[view].setChecked(True)

    def _apply_filter(self):
        view = self.current_view()
        shown = 0
        for i, r in enumerate(self._rows):
            hide = not row_visible(r, view)
            self.table.setRowHidden(i, hide)
            shown += 0 if hide else 1
        pending = sum(1 for r in self._rows if row_visible(r, VIEW_PENDING))
        done = sum(1 for r in self._rows if row_visible(r, VIEW_DONE))
        errors = sum(1 for r in self._rows if r.get("failed"))
        self.check_errors_btn.setEnabled(errors > 0)
        self.summary_lbl.setText(
            f"작품 {len(self._rows)}개 · 추가 번역 가능 {pending}개 · 번역 완료 {done}개"
            + (f" · 번역 오류 {errors}개" if errors else "") + f" · 표시 {shown}개")

    def _set_visible_checks(self, on):
        state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        for i in range(len(self._rows)):
            if not self.table.isRowHidden(i):
                self.table.item(i, COL_CHECK).setCheckState(state)

    def check_error_rows(self):
        """번역 오류(실패 청크)가 남은 작품을 모두 체크한다. 숨은 행은 번역 대상이 아니므로, 오류 작품이 안 보이는 보기면 '추가 번역 가능'으로 바꾼다."""
        error_rows = [i for i, r in enumerate(self._rows) if int(r.get("failed") or 0) > 0]
        if any(self.table.isRowHidden(i) for i in error_rows):
            self.set_view(VIEW_PENDING)   # 번역 오류 작품은 모두 '추가 번역 가능'에 보인다
        for i in error_rows:
            self.table.item(i, COL_CHECK).setCheckState(Qt.CheckState.Checked)
        return len(error_rows)

    def checked_rows(self):
        return [r for i, r in enumerate(self._rows)  # 필터로 숨은 행은 넣지 않는다
                if not self.table.isRowHidden(i)
                and self.table.item(i, COL_CHECK).checkState() == Qt.CheckState.Checked]

    def visible_pending_rows(self):
        return [r for i, r in enumerate(self._rows) if needs_work(r) and not self.table.isRowHidden(i)]

    # ---------- 번역 ----------
    def translate_checked(self):
        rows = self.checked_rows()
        if not rows:
            QMessageBox.information(self, "알림", "체크한 작품이 없습니다.")
            return
        self._send(rows)

    def translate_all(self):
        rows = self.visible_pending_rows()
        if not rows:
            QMessageBox.information(self, "알림", "추가로 번역할 작품이 없습니다.")
            return
        self._send(rows)

    def files_for(self, row):
        """이 작품에서 번역창에 넣을 다운로드 파일들."""
        from UI.home.row_widget import find_downloaded_txts
        paths = find_downloaded_txts(row["title"], row.get("original_title", ""))
        files = progress.pick_files(paths, row["translated"], row["downloaded"]) if row["pending"] else []
        # 실패 청크가 남은 범위의 파일도 넣는다 (다시 번역하면 저장된 청크는 그대로 쓰고 실패한 청크만 다시 번역)
        for p in progress.pick_retry_files(paths, row.get("failed_detail")):
            if p not in files:
                files.append(p)
        return files

    def _send(self, rows):
        paths, missing, done = [], [], []
        for r in rows:
            if not needs_work(r):
                done.append(r["title"])  # 받은 화까지 이미 번역됨
                continue
            files = self.files_for(r)
            if not files:
                missing.append(r["title"])
                continue
            for p in files:
                try:  # 이 파일도 작품 ID의 용어집·화 캐시를 쓰게 한다
                    from glossary.glossary_key import record_download
                    record_download(p, r["src"], r["title"])
                except Exception:
                    pass
                if p not in paths:
                    paths.append(p)
        if missing:
            names = "\n".join(f"- {t}" for t in missing[:15]) + ("\n…" if len(missing) > 15 else "")
            QMessageBox.information(self, "알림", f"다운로드 파일을 찾지 못한 작품 {len(missing)}개는 건너뜁니다:\n{names}")
        if done and not paths:
            QMessageBox.information(self, "알림", f"체크한 작품 {len(done)}개는 받은 화까지 이미 번역되어 있습니다.")
        if not paths:
            return
        from UI import trans_view
        trans_view.open_translate_dialog(self.main_window, paths)
        self.close()  # 번역창(10)으로 넘겼으면 배치 번역 창은 닫는다 (다시 열면 진행 기록을 새로 읽는다)

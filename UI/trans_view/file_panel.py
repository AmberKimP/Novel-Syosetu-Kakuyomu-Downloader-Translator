from app_state import state

import os
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QWidget, QLineEdit, QFileDialog, QMessageBox
from .ui_factory import create_layout, create_label, create_button
from .file_utils import extract_title
from UI import ui_codes


class FilePanel(QWidget):
    file_selected = Signal(str, str, str)
    files_selected = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.file_path = ''
        self.file_title = ''
        self.file_entries = []
        self.init_ui()

    def init_ui(self):
        layout = create_layout('v', spacing=5, parent=self)

        self.drop_label = create_label('TXT 또는 JSON 파일을 여기에 드래그하세요 (다중 선택 가능)', 'dropArea')
        self.drop_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drop_label.setMinimumHeight(48)
        self.drop_label.setMaximumHeight(54)
        layout.addWidget(self.drop_label)

        file_row = create_layout('h')
        self.file_edit = QLineEdit()
        self.file_edit.setReadOnly(True)
        self.file_edit.setPlaceholderText('번역할 TXT 또는 JSON 파일 선택 (여러 파일 선택 가능)')
        self.file_edit.setMinimumHeight(35)
        file_row.addWidget(self.file_edit, 1)
        file_row.addWidget(create_button('파일 찾기', self.browse_file, w=90))
        clear_btn = create_button('목록 비우기', self.clear_files, w=90)
        clear_btn.setProperty(ui_codes.LAST, True)  # 뒤에 추가한 버튼: 기존 UI 코드 번호를 밀지 않는다
        file_row.addWidget(clear_btn)
        layout.addLayout(file_row)

    def browse_file(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            '번역할 파일 선택',
            state.get("minedown_setting_src", "./out/"),
            '지원 파일 (*.txt *.json)'
        )
        if paths:
            self.add_files(paths)

    def set_file(self, path):
        self.set_files([path])

    def add_files(self, paths):
        """목록 뒤에 파일을 더한다 (이미 있는 파일은 건너뜀). 번역 중에도 목록만 바뀌고
        진행 중인 번역은 시작할 때의 목록 그대로 간다."""
        have = {os.path.abspath(e['path']) for e in self.file_entries}
        new = [p for p in (paths or []) if p and os.path.abspath(p) not in have]
        if not new:
            if paths:
                QMessageBox.information(self, '알림', '이미 번역 목록에 있는 파일입니다.')
            return
        self.set_files([e['path'] for e in self.file_entries] + new)

    def remove_files(self, paths):
        """목록에서 파일을 뺀다. 다 빠지면 목록을 비운다."""
        drop = {os.path.abspath(p) for p in (paths or [])}
        remain = [e['path'] for e in self.file_entries if os.path.abspath(e['path']) not in drop]
        if len(remain) == len(self.file_entries):
            return
        if remain:
            self.set_files(remain)
        else:
            self.clear_files()

    def clear_files(self):
        self.file_entries = []
        self.file_path = ''
        self.file_title = ''
        self.file_edit.clear()
        self.drop_label.setText('TXT 또는 JSON 파일을 여기에 드래그하세요 (다중 선택 가능)')
        self.files_selected.emit([])

    def set_files(self, paths):
        valid_paths = []
        seen = set()
        for p in paths or []:
            if not p:
                continue
            norm = os.path.abspath(p)
            if p.lower().endswith(('.txt', '.json')) and norm not in seen:
                seen.add(norm)
                valid_paths.append(p)

        if not valid_paths:
            QMessageBox.warning(self, '알림', 'TXT 또는 JSON 파일만 선택할 수 있습니다.')
            return

        entries = []
        for p in valid_paths:
            title = extract_title(p)
            kind = 'JSON 복원/재번역' if p.lower().endswith('.json') else 'TXT 전체 번역'
            entries.append({'path': p, 'title': title, 'kind': kind})

        self.file_entries = entries
        self.file_path = entries[0]['path']
        self.file_title = entries[0]['title']

        if len(entries) == 1:
            e = entries[0]
            self.file_edit.setText(e['path'])
            self.drop_label.setText(f"선택됨: {os.path.basename(e['path'])}")
            self.file_selected.emit(e['path'], e['title'], e['kind'])
        else:
            names = ', '.join(os.path.basename(e['path']) for e in entries)
            self.file_edit.setText(f"[{len(entries)}개 파일] {names}")
            self.drop_label.setText(f"선택됨: {len(entries)}개 파일")

        self.files_selected.emit(entries)

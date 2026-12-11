from app_state import state

import os
from PySide6.QtWidgets import (
    QDialog, QSizePolicy, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QComboBox, QCheckBox,
    QTextEdit, QTabWidget, QGroupBox, QScrollArea, QFrame,
    QFileDialog
)
from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
import system.v as vsc
import main.epub_setting as ep
import main.update as im
import system.data as data_iteam
from system import trans_log
from UI import ui_codes


def export_env_settings(settings_dict):
    if not isinstance(settings_dict, dict):
        return
    for data_name, val in settings_dict.items():
        type_s = type(val)
        if type_s == bool:
            state[f"minedown_setting_{data_name}"] = str(val)
        elif type_s == str:
            if "\n" not in val and "\r" not in val:
                state[f"minedown_setting_{data_name}"] = val
        elif type_s == int or type_s == float:
            state[f"minedown_setting_{data_name}"] = str(val)


class BaseSettingItem:
    def __init__(self, key, default=None):
        self.key = key
        self.default = default
        self.widget = None

    def get_value(self):
        return self.default

    def set_value(self, value):
        pass


class SettingPathEdit(BaseSettingItem):
    def __init__(self, key, default="", placeholder="저장 폴더를 선택하세요", parent=None):
        super().__init__(key, default)
        self.parent = parent
        self.widget = QWidget(parent)
        self.widget.setObjectName("noback")
        layout = QHBoxLayout(self.widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.edit = QLineEdit(self.widget)
        self.edit.setPlaceholderText(placeholder)
        self.edit.setReadOnly(True)

        self.btn = QPushButton("찾기", self.widget)
        self.btn.setObjectName("secondaryBtn")
        self.btn.clicked.connect(self.browse)

        layout.addWidget(self.edit)
        layout.addWidget(self.btn)

    def browse(self):
        directory = QFileDialog.getExistingDirectory(self.parent, "저장 폴더 선택", self.edit.text().strip())
        if directory:
            self.edit.setText(directory)

    def get_value(self):
        return self.edit.text().strip()

    def set_value(self, value):
        self.edit.setText(str(value) if value is not None else self.default)


class SettingCheckBox(BaseSettingItem):
    def __init__(self, key, text="", default=False, clickable_label=False, parent=None):
        super().__init__(key, default)
        self.text = text
        self.clickable_label = clickable_label
        self.checkbox = QCheckBox(parent)
        self.checkbox.setChecked(default)

        if clickable_label:
            self.widget = QWidget(parent)
            self.widget.setObjectName("noback")
            
            layout = QHBoxLayout(self.widget)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(8)
            self.label = QLabel(text, self.widget)
            self.label.setCursor(Qt.PointingHandCursor)
            self.label.mousePressEvent = lambda *_: self.checkbox.setChecked(not self.checkbox.isChecked())
            layout.addWidget(self.label)
            layout.addWidget(self.checkbox)
            layout.addStretch()
        else:
            self.checkbox.setText(text)
            self.widget = self.checkbox

    def get_value(self):
        return self.checkbox.isChecked()

    def set_value(self, value):
        self.checkbox.setChecked(bool(value) if value is not None else self.default)


class SettingComboBox(BaseSettingItem):
    def __init__(self, key, label_text="", items=None, default=None, stretch=False, parent=None):
        super().__init__(key, default)
        self.widget = QWidget(parent)
        self.widget.setObjectName("noback")
        
        layout = QHBoxLayout(self.widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        if label_text:
            self.label = QLabel(label_text, self.widget)
            layout.addWidget(self.label)

        self.combo = QComboBox(self.widget)
        if stretch:
            layout.addWidget(self.combo, 1)
        else:
            layout.addWidget(self.combo)
            layout.addStretch()

        if items:
            self.set_items(items)
            if default is not None:
                self.set_value(default)

    def set_items(self, items):
        self.combo.clear()
        if isinstance(items, dict):
            for k, v in items.items():
                self.combo.addItem(str(k), v)
        elif isinstance(items, (list, tuple)):
            for item in items:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    self.combo.addItem(str(item[0]), item[1])
                else:
                    self.combo.addItem(str(item), item)

    def get_value(self):
        data = self.combo.currentData()
        if data is not None:
            return data
        return self.combo.currentText()

    def set_value(self, value):
        if value is None:
            value = self.default
        idx = self.combo.findData(value)
        if idx >= 0:
            self.combo.setCurrentIndex(idx)
            return
        idx = self.combo.findText(str(value))
        if idx >= 0:
            self.combo.setCurrentIndex(idx)


class SettingLogLinesCombo(SettingComboBox):
    """직접 입력도 받는 줄 수 콤보. 값은 trans_log 규칙(최솟값 포함)으로 정리해 int로 돌려준다."""

    def __init__(self, key, label_text="", parent=None):
        items = ['1000', '3000', '5000', '10000', '20000']
        super().__init__(key, label_text=label_text, items=items,
                         default=str(trans_log.DEFAULT_MAX_LINES), stretch=True, parent=parent)
        self.combo.setEditable(True)

    def get_value(self):
        return trans_log.parse_max_lines(self.combo.currentText())

    def set_value(self, value):
        self.combo.setCurrentText(str(trans_log.parse_max_lines(value if value is not None else self.default)))


class SettingTextCombo(SettingComboBox):
    """목록에서 고르거나 직접 입력하는 글자 콤보. 값은 보이는 글자 그대로다."""

    def __init__(self, key, label_text="", items=None, default="", parent=None):
        super().__init__(key, label_text=label_text, items=items, default=None, stretch=True, parent=parent)
        self.default = default
        self.combo.setEditable(True)
        self.set_value(default)

    def get_value(self):
        return self.combo.currentText().strip() or self.default

    def set_value(self, value):
        self.combo.setCurrentText(str(value or self.default))


def _ollama_models():
    """로컬에 받아 둔 Ollama 모델 (없거나 Ollama가 없으면 빈 목록)."""
    # 'ollama list'는 창 모드 exe에서 콘솔 창이 깜빡이므로 서버 API로 묻는다 (꺼져 있으면 1초 안에 포기)
    try:
        import requests
        from ai.models.ollama import OllamaModel
        resp = requests.get(f"{OllamaModel()._get_base_url()}/api/tags", timeout=1)
        return sorted(m["name"] for m in resp.json().get("models", []) if m.get("name"))
    except Exception:
        return []


class SettingTextEdit(BaseSettingItem):
    def __init__(self, key, default="", placeholder="", min_height=70, parent=None):
        super().__init__(key, default)
        self.text_edit = QTextEdit(parent)
        self.text_edit.setPlaceholderText(placeholder)
        self.text_edit.setMinimumHeight(min_height)
        self.text_edit.setObjectName("detail_description")
        self.text_edit.viewport().setStyleSheet("background: transparent;")
        self.widget = self.text_edit

    def get_value(self):
        return self.text_edit.toPlainText().strip()

    def set_value(self, value):
        self.text_edit.setPlainText(str(value) if value is not None else self.default)


def _tip(item, text):
    """설정 항목에 마우스를 올리면 나오는 설명. 라벨·입력칸 어디에 올려도 보이도록 항목 전체에 단다."""
    item.widget.setToolTip(text)
    return item


class BaseSettingsTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []

    def register_item(self, item):
        self._items.append(item)
        return item

    def set_data(self, data):
        if not isinstance(data, dict):
            return
        for item in self._items:
            if item.key in data:
                item.set_value(data[item.key])

    def get_data(self):
        result = {}
        for item in self._items:
            result[item.key] = item.get_value()
        return result


class GeneralTab(BaseSettingsTab):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.setContentsMargins(16, 16, 16, 16)

        path_group = QGroupBox("기본 저장 경로")
        path_group.setObjectName('group_box')
        path_layout = QVBoxLayout(path_group)
        self.path_item = _tip(self.register_item(
            SettingPathEdit("src", default="", placeholder="저장 폴더를 선택하세요", parent=self)
        ), "다운로드한 TXT·EPUB 파일을 저장할 기본 폴더입니다.")
        path_layout.addWidget(self.path_item.widget)
        layout.addWidget(path_group)

        theme_group = QGroupBox("테마")
        theme_group.setObjectName('group_box')
        theme_layout = QVBoxLayout(theme_group)
        self.theme_item = _tip(self.register_item(
            SettingComboBox("theme", label_text="테마 선택:", stretch=True, default="DARK", parent=self)
        ), "프로그램 화면의 색 테마입니다. 저장하면 바로 적용됩니다.")
        self._refresh_theme_items()
        theme_layout.addWidget(self.theme_item.widget)
        layout.addWidget(theme_group)

        log_group = QGroupBox("번역 로그 파일")
        log_group.setObjectName('group_box')
        log_layout = QVBoxLayout(log_group)
        self.log_lines_item = self.register_item(
            SettingLogLinesCombo("translate_log_max_lines", label_text="최대 줄 수:", parent=self)
        )
        self.log_lines_item.combo.setToolTip(
            f'번역 로그를 파일로 저장합니다: {trans_log.LOG_DIR}\\{trans_log.CURRENT_NAME}\n'
            '이 줄 수에 도달하면 시작·종료 날짜와 시간을 붙여 백업(translate_시작_종료.log)하고 새 파일에 이어 씁니다.\n'
            f'로그 창에는 최근 100줄만 표시됩니다. 최솟값 {trans_log.MIN_MAX_LINES}.')
        # 나중에 추가된 입력칸: 기존 UI 코드가 밀리지 않도록 맨 뒤 번호를 받는다
        self.log_lines_item.combo.setProperty(ui_codes.LAST, True)
        log_layout.addWidget(self.log_lines_item.widget)
        layout.addWidget(log_group)

        layout.addStretch()

    def _refresh_theme_items(self):
        data_iteam.rest()
        items = [(k, v) for k, v in data_iteam.THEME_DATA.items()]
        self.theme_item.set_items(items)
        inv_map = {v: k for k, v in data_iteam.THEME_DATA.items()}
        current_theme = inv_map.get(data_iteam.THEME_NAME, None)
        if current_theme:
            self.theme_item.combo.setCurrentText(current_theme)

    def set_data(self, data):
        self._refresh_theme_items()
        super().set_data(data)


class DownloadTab(BaseSettingsTab):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.epub_data = ep.merge_epub_data(None)

        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        layout.setContentsMargins(16, 16, 16, 16)

        down_group = QGroupBox("다운로드 파일 옵션")
        down_group.setObjectName('group_box')
        down_layout = QVBoxLayout(down_group)
        down_layout.setSpacing(8)

        self.origin_name_item = _tip(self.register_item(
            SettingCheckBox("origin_name", text="원문 제목으로 파일 저장", default=False, parent=self)
        ), "켜면 파일 이름에 번역된 제목 대신 원문(일본어) 제목을 씁니다.")
        down_layout.addWidget(self.origin_name_item.widget)
        
        self.no_change_text_item = _tip(self.register_item(
            SettingCheckBox("change_no_mark", text="따옴표 자동 변경 금지", default=False, parent=self)
        ), "끄면(기본) 본문의 「 」를 “ ”로 바꿔 저장합니다.\n켜면 원문의 따옴표를 그대로 둡니다.")
        down_layout.addWidget(self.no_change_text_item.widget)

        self.raw_text_item = _tip(self.register_item(
            SettingCheckBox("RAW_TEXT", text="원문(RAW) 다운로드", default=False, parent=self)
        ), "원문 줄바꿈을 그대로 유지한 TXT를 함께 저장합니다.\nAI 번역도 이 원문 줄바꿈 기준으로 진행합니다.")
        down_layout.addWidget(self.raw_text_item.widget)
        
        raw_desc = QLabel("• 줄바꿈 구조를 원문 그대로 유지하여 TXT로 함께 저장합니다.\n• AI 번역 시에도 원문 줄바꿈 기준을 유지합니다.")
        raw_desc.setObjectName("lbl_original_title")
        raw_desc.setWordWrap(True)
        down_layout.addWidget(raw_desc)

        self.use_ruby_item = _tip(self.register_item(
            SettingCheckBox("USE_RUBY", text="ruby 사용하기", default=False, parent=self)
        ), "켜면 원문의 루비(한자 위 읽는 법) 태그를 남깁니다.\n끄면 루비를 지우고 본문 글자만 남깁니다.")
        down_layout.addWidget(self.use_ruby_item.widget)

        layout.addWidget(down_group)

        epub_group = QGroupBox("EPUB 설정")
        epub_group.setObjectName('group_box')
        epub_layout = QHBoxLayout(epub_group)
        epub_label = QLabel("EPUB 서식 및 본문 레이아웃 설정")
        epub_btn = QPushButton("EPUB 상세 설정")
        epub_btn.setObjectName("secondaryBtn")
        epub_btn.clicked.connect(self.open_epub_settings)
        epub_layout.addWidget(epub_label)
        epub_layout.addStretch()
        epub_layout.addWidget(epub_btn)
        layout.addWidget(epub_group)

        layout.addStretch()

    def open_epub_settings(self):
        dlg = ep.EpubSettingsDialog(self.epub_data, self)
        if dlg.exec():
            self.epub_data = dlg.get_config()

    def set_data(self, data):
        super().set_data(data)
        if isinstance(data, dict) and "epub_data" in data:
            self.epub_data = ep.merge_epub_data(data["epub_data"])

    def get_data(self):
        data = super().get_data()
        try:
            val = self.epub_data.get("epub_data") if isinstance(self.epub_data, dict) else self.epub_data
            data["epub_data"] = val
        except Exception:
            data["epub_data"] = None
        return data


class TranslationTab(BaseSettingsTab):
    def __init__(self, parent=None):
        super().__init__(parent)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setSpacing(14)
        layout.setContentsMargins(16, 16, 16, 16)

        prompt_group = QGroupBox("사용자 지정 AI 프롬프트")
        prompt_group.setObjectName('group_box')
        prompt_layout = QVBoxLayout(prompt_group)
        self.ai_prompt_item = _tip(self.register_item(
            SettingTextEdit(
                "AI_PROMPT",
                placeholder="AI 번역 시 사용할 추가 프롬프트를 입력하세요.\n비워두면 기본 번역 프롬프트만 사용합니다.",
                parent=self
            )
        ), "AI 번역 요청에 덧붙일 지시문입니다 (말투, 호칭 규칙 등).\n비워 두면 기본 번역 프롬프트만 씁니다.")
        prompt_layout.addWidget(self.ai_prompt_item.widget)
        layout.addWidget(prompt_group)
        
        self.miniprom = _tip(self.register_item(
            SettingCheckBox("miniprom", text="미니 프롬프트 사용", default=False, parent=self)
        ), "기본 번역 프롬프트 대신 짧은 미니 프롬프트를 보내 토큰을 아낍니다.\n번역 품질이 조금 떨어질 수 있습니다.")
        layout.addWidget(self.miniprom.widget)
        
        desc = QLabel("• 적은 토큰을 위해 미니 프롬프트를 사용합니다.")
        desc.setObjectName("lbl_original_title")
        desc.setWordWrap(True)
        layout.addWidget(desc)
        
        self.auto_check = _tip(self.register_item(
            SettingCheckBox("auto_check", text="자동 일본어 치환 사용", default=False, parent=self)
        ), "번역이 끝나면 결과에 남은 일본어(1자 이상)를 찾아 자동으로 지우거나 바꿉니다.")
        layout.addWidget(self.auto_check.widget)
        
        descq = QLabel("• 번역 완료 후 자동으로 일본어를 삭제&치환 시킵니다.\n• 기준 : 일본어 글자수 1자 이상")
        descq.setObjectName("lbl_original_title")
        descq.setWordWrap(True)
        layout.addWidget(descq)

        censor_group = QGroupBox("AI 검열 우회 및 방지 옵션")
        censor_group.setObjectName('group_box')
        censor_layout = QVBoxLayout(censor_group)
        censor_layout.setSpacing(10)

        self.censor_item = _tip(self.register_item(
            SettingCheckBox("CENSOR_ADVANCED", text="세분화된 검열 옵션 활성화", default=False, clickable_label=True, parent=self)
        ), "AI 검열에 걸리는 단어·줄을 가려서 보내고, 번역 뒤 다시 채워 넣습니다.\n켜면 아래에 셔플·검열 모드·파파고 옵션이 나타납니다.")
        censor_layout.addWidget(self.censor_item.widget)

        self.censor_sub_widget = QWidget(self)
        self.censor_sub_widget.setMinimumHeight(0)
        self.censor_sub_widget.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.censor_sub_widget.setStyleSheet("#trans_back{background-color: transparent;}")
        self.censor_sub_widget.setObjectName("trans_back")
        censor_sub_layout = QVBoxLayout(self.censor_sub_widget)
        censor_sub_layout.setContentsMargins(16, 2, 0, 2)
        censor_sub_layout.setSpacing(4)

        self.shuffle_item = _tip(self.register_item(
            SettingCheckBox("CENSOR_SHUFFLE", text="문맥 검열 방지 - 셔플", default=True, clickable_label=True, parent=self)
        ), "보내는 줄의 순서를 섞어 문맥으로 걸리는 검열을 피합니다.\n번역 뒤 원래 순서로 되돌리지만, 문맥이 부자연스러울 수 있습니다.")
        censor_sub_layout.addWidget(self.shuffle_item.widget)

        mode_items = [("단어 검열", "word"), ("줄 검열", "sentence")]
        self.mode_item = _tip(self.register_item(
            SettingComboBox("CENSOR_MODE", label_text="검열 모드", items=mode_items, default="word", stretch=False, parent=self)
        ), "단어 검열: 걸리는 단어만 가리고 나머지 문장은 보냅니다.\n줄 검열: 걸리는 단어가 있는 줄을 통째로 빼고 보냅니다.")
        censor_sub_layout.addWidget(self.mode_item.widget)

        self.papago_item = _tip(self.register_item(
            SettingCheckBox("CENSOR_PAPAGO", text="검열 항목 파파고 사전 번역 적용", default=False, clickable_label=True, parent=self)
        ), "가린 단어·줄을 파파고로 먼저 번역해 두었다가 결과에 채워 넣습니다.\n끄면 가린 부분은 원문 그대로 채워집니다.")
        censor_sub_layout.addWidget(self.papago_item.widget)

        self.censor_sub_widget.setVisible(False)
        self.censor_item.checkbox.toggled.connect(self.censor_sub_widget.setVisible)
        censor_layout.addWidget(self.censor_sub_widget)

        censor_desc = QLabel("※ 단어 유지 및 재시도(최대 3회), 셔플을 통해 AI 검열 회피율을 높입니다.\n(단, 셔플 활성화 시 문맥 흐름이 부자연스러울 수 있습니다.)")
        censor_desc.setObjectName("lbl_original_title")
        censor_desc.setWordWrap(True)
        censor_layout.addWidget(censor_desc)

        self.censor_ollama_item = _tip(self.register_item(
            SettingCheckBox("CENSOR_OLLAMA", text="나눠도 검열 차단이 풀리지 않는 부분만 Ollama(로컬)로 번역",
                            default=False, clickable_label=True, parent=self)
        ), "검열로 막힌 청크를 분할 한계까지 나눠도 막히면, 그 가장 작은 조각만 로컬 Ollama로 번역합니다.\nOllama 서버가 켜져 있어야 하며, 실패하면 실패 청크로 남습니다.")
        censor_layout.addWidget(self.censor_ollama_item.widget)
        self.censor_ollama_model_item = _tip(self.register_item(
            SettingTextCombo("CENSOR_OLLAMA_MODEL", label_text="Ollama 모델:", items=_ollama_models(),
                             default="qwen3.5:9b", parent=self)
        ), "검열 대체 번역에 쓸 Ollama 모델입니다. 목록은 받아 둔 모델이며, 직접 입력해도 됩니다.")
        self.censor_ollama_model_item.widget.setContentsMargins(16, 0, 0, 0)
        self.censor_ollama_model_item.widget.setVisible(False)
        self.censor_ollama_item.checkbox.toggled.connect(self.censor_ollama_model_item.widget.setVisible)
        censor_layout.addWidget(self.censor_ollama_model_item.widget)
        censor_ollama_desc = QLabel("※ 차단 분할 한계까지 나눠도 막힌 가장 작은 조각만 로컬 Ollama로 보냅니다 (Ollama 서버가 켜져 있어야 함).\n"
                                    "실패하면 지금처럼 실패 청크로 남습니다.")
        censor_ollama_desc.setObjectName("lbl_original_title")
        censor_ollama_desc.setWordWrap(True)
        censor_layout.addWidget(censor_ollama_desc)

        layout.addWidget(censor_group)

        exec_group = QGroupBox("번역 실행 옵션")
        exec_group.setObjectName('group_box')
        exec_layout = QVBoxLayout(exec_group)
        exec_layout.setSpacing(10)

        retry_items = [(f"{i}회", i) for i in range(1, 21)]
        self.max_retries_item = _tip(self.register_item(
            SettingComboBox("MAX_RETRIES", label_text="시도 횟수:", items=retry_items, default=3, stretch=False, parent=self)
        ), "한 청크의 번역이 실패했을 때 다시 시도하는 최대 횟수입니다.")
        exec_layout.addWidget(self.max_retries_item.widget)

        split_items = [(f"{i}단계", i) for i in range(0, 9)]
        self.max_split_depth_item = _tip(self.register_item(
            SettingComboBox("MAX_SPLIT_DEPTH", label_text="청크 분할 한계:", items=split_items, default=4, stretch=False, parent=self)
        ), "번역이 잘리거나 막힐 때 청크를 반씩 나누는 최대 단계입니다 (1단계마다 절반).\n0단계면 나누지 않습니다. 검열 때문에 나눌 때는 최대 3단계까지만 나눕니다.")
        exec_layout.addWidget(self.max_split_depth_item.widget)

        self.one_max_item = _tip(self.register_item(
            SettingCheckBox("ONE_MAX", text="One-Max (첫 요청 시 동시 작업 수만큼 즉시 동시 요청)", default=False, clickable_label=True, parent=self)
        ), "켜면 시작하자마자 동시 작업 수만큼 한꺼번에 요청합니다.\n끄면 분당 요청 수(RPM) 간격에 맞춰 하나씩 보냅니다.")
        exec_layout.addWidget(self.one_max_item.widget)

        layout.addWidget(exec_group)
        layout.addStretch()

        scroll.setWidget(widget)
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(scroll)

    def set_data(self, data):
        super().set_data(data)
        self.censor_sub_widget.setVisible(self.censor_item.get_value())


class InfoTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        layout.setContentsMargins(20, 20, 20, 20)

        version_str = vsc.V
        version_label = QLabel(f"<b>MINE DOWNLOADER</b><br>{version_str}")
        version_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(version_label)

        layout.addSpacing(10)

        link_layout = QHBoxLayout()
        link_layout.setSpacing(12)

        def create_link_btn(text, url: str):
            btn = QPushButton(text)
            btn.setCursor(Qt.PointingHandCursor)
            if "UpdateView" == url:
                btn.clicked.connect(lambda: im.UpdateView(self).show())
            else:
                btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(url)))
            return btn

        btn_opinion = create_link_btn("의견 보내기", "https://github.com/AmberKimP/Novel-Syosetu-Kakuyomu-Downloader-Translator/issues")
        btn_release = create_link_btn("릴리즈", "https://github.com/AmberKimP/Novel-Syosetu-Kakuyomu-Downloader-Translator/releases")
        btn_github = create_link_btn("GitHub", "https://github.com/AmberKimP/Novel-Syosetu-Kakuyomu-Downloader-Translator")
        btn_update = create_link_btn("업데이트 내역", "UpdateView")

        link_layout.addStretch(1)
        link_layout.addWidget(btn_opinion)
        link_layout.addWidget(btn_release)
        link_layout.addWidget(btn_github)
        link_layout.addWidget(btn_update)
        link_layout.addStretch(1)

        layout.addLayout(link_layout)
        layout.addStretch()

    def set_data(self, data):
        pass

    def get_data(self):
        return {}


class PathSettingsDialog(QDialog):
    def __init__(self, initial_data=None, parent=None):
        if isinstance(initial_data, QWidget) and parent is None:
            parent = initial_data
            initial_data = None
        super().__init__(parent)
        self.setWindowTitle("환경 설정")
        self.resize(580, 520)
        self.setMinimumSize(500, 420)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(16, 16, 16, 16)
        main_layout.setSpacing(12)

        self.tab_widget = QTabWidget(self)
        self.tab_widget.setObjectName("settingsTab")
        main_layout.addWidget(self.tab_widget)

        self.general_tab = GeneralTab(self)
        self.download_tab = DownloadTab(self)
        self.translation_tab = TranslationTab(self)
        self.info_tab = InfoTab(self)

        self.tab_widget.addTab(self.general_tab, "일반")
        self.tab_widget.addTab(self.download_tab, "다운로드 / 출력")
        self.tab_widget.addTab(self.translation_tab, "번역 / 검열")
        self.tab_widget.addTab(self.info_tab, "정보")

        bottom_layout = QHBoxLayout()
        bottom_layout.addStretch()

        cancel_btn = QPushButton("취소", self)
        cancel_btn.clicked.connect(self.reject)
        bottom_layout.addWidget(cancel_btn)

        save_btn = QPushButton("저장", self)
        save_btn.setObjectName("primaryBtn")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self.accept)
        bottom_layout.addWidget(save_btn)

        main_layout.addLayout(bottom_layout)

        if initial_data:
            self.set_data(initial_data)

    def set_data(self, data):
        if not isinstance(data, dict):
            return
        self.general_tab.set_data(data)
        self.download_tab.set_data(data)
        self.translation_tab.set_data(data)
        self.info_tab.set_data(data)

    def get_data(self):
        result = {}
        result.update(self.general_tab.get_data())
        result.update(self.download_tab.get_data())
        result.update(self.translation_tab.get_data())
        result.update(self.info_tab.get_data())
        export_env_settings(result)
        return result

    @property
    def path_edit(self):
        return self.general_tab.path_item.edit

    @property
    def theme_combo(self):
        return self.general_tab.theme_item.combo

    @property
    def origin_name_toggle(self):
        return self.download_tab.origin_name_item.checkbox

    @property
    def raw_text_toggle(self):
        return self.download_tab.raw_text_item.checkbox

    @property
    def epub_data(self):
        return self.download_tab.epub_data

    @epub_data.setter
    def epub_data(self, value):
        self.download_tab.epub_data = value

    @property
    def ai_prompt_edit(self):
        return self.translation_tab.ai_prompt_item.text_edit

    @property
    def censor_toggle(self):
        return self.translation_tab.censor_item.checkbox

    @property
    def censor_sub_widget(self):
        return self.translation_tab.censor_sub_widget

    @property
    def shuffle_toggle(self):
        return self.translation_tab.shuffle_item.checkbox

    @property
    def mode_combo(self):
        return self.translation_tab.mode_item.combo

    @property
    def papago_toggle(self):
        return self.translation_tab.papago_item.checkbox

    def open_epub_settings(self):
        self.download_tab.open_epub_settings()

    def set_epub_data(self, data):
        self.download_tab.set_data({"epub_data": data})

    def get_epub_data(self):
        return self.download_tab.get_data().get("epub_data")

    def browse_folder(self):
        self.general_tab.path_item.browse()

    def get_theme_display_name(self):
        return self.theme_combo.currentText()

    def get_raw_text(self):
        return self.download_tab.raw_text_item.get_value()

    def get_origin_name(self):
        return self.download_tab.origin_name_item.get_value()

    def get_ai_prompt(self):
        return self.translation_tab.ai_prompt_item.get_value()

    def get_censor_advanced(self):
        return self.translation_tab.censor_item.get_value()

    def get_censor_shuffle(self):
        return self.translation_tab.shuffle_item.get_value()

    def get_censor_mode(self):
        return self.translation_tab.mode_item.get_value()

    def get_censor_papago(self):
        return self.translation_tab.papago_item.get_value()
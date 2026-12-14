from app_state import state

import os
from typing import Optional
from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QTabWidget, QWidget, QLineEdit, QComboBox, QSizePolicy, QFileDialog, QMessageBox, QScrollArea, QFrame, QCheckBox,
    QListWidget, QListWidgetItem, QAbstractItemView, QInputDialog
)
from ai import AiRoute, AiTarget
from UI import ui_codes
from system.load_save import load_data, save_data, update_data, SAVE_LOCK
import trans.trans_ai as trans_ai
from trans.trans_ai_utils import inspect_json_japanese
import trans.trans_check_jp as check_jp
import trans.preset as preset
from .ui_factory import (
    create_layout, create_label, create_button, create_combo, set_combo_value
)
from .api_dialog import ApiManagerDialog
from . import api_key_status
from .api_dialog_playground import PlaygroundLoginThread
from UI import ui_codes


class SettingsPanel(QTabWidget):
    params_changed = Signal(dict)
    log_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('settingsTab')
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self.glossary_enabled = True

        self.api_edits = {}
        self.api_status_lbls = {}
        self.api_key_lists = {}  # target -> 키 목록(앞 3글자·활성·사용량 소진)
        self.api_sub_tab_indices = {}
        self.pg_login_btn = None
        self.pg_relogin_btn = None
        self.pg_login_thread = None

        self.model_panel = None
        self._used_params = None   # None: 아직 모델 미선택(모두 보임)
        self._cost_target = None
        self._cost_model = ''

        self.init_tabs()

    def set_model_panel(self, model_panel):
        self.model_panel = model_panel

    def update_cost_options(self, target, model_name=''):
        """선택(●)한 모델이 쓸 수 있는 비용 옵션만 보인다.

        비용 상한: 유료 AI(Claude·Gemini·Vertex). Gemini·Vertex 포함 체크: Gemini·Vertex.
        Claude 배치: Claude. Gemini 배치: gemini-* 모델(Gemma·Vertex 제외).
        """
        t = int(target) if target is not None else -1
        paid = t in (int(AiTarget.CLAUDE), int(AiTarget.GEMINI), int(AiTarget.VERTEX))
        google = t in (int(AiTarget.GEMINI), int(AiTarget.VERTEX))
        gemini_batch = t == int(AiTarget.GEMINI) and str(model_name or '').strip().lower().startswith('gemini')
        self.budget_label.setVisible(paid)
        self.claude_budget_combo.setVisible(paid)
        self.budget_gemini_check.setVisible(google)
        self.claude_batch_check.setVisible(t == int(AiTarget.CLAUDE))
        self.gemini_batch_check.setVisible(gemini_batch)
        self._cost_target = None if target is None else t
        self._cost_model = str(model_name or '')
        self._apply_param_visibility()

    # 배치 모드에서는 요청이 배치로 묶여 나가 RPM·동시 작업 설정이 쓰이지 않는다 (model_worker.apply_batch_mode)
    _BATCH_UNUSED_PARAMS = ('rpm', 'concurrency')

    def batch_active_for_selected(self):
        """선택(●)한 모델이 배치 모드로 번역되는지."""
        t = self._cost_target
        if t == int(AiTarget.CLAUDE):
            return self.claude_batch_check.isChecked()
        if t == int(AiTarget.GEMINI):
            return (self.gemini_batch_check.isChecked()
                    and self._cost_model.strip().lower().startswith('gemini'))
        return False

    def _apply_param_visibility(self):
        batch = self.batch_active_for_selected()
        for key, (label, combo) in self.param_widgets.items():
            visible = self._used_params is None or key in self._used_params
            if batch and key in self._BATCH_UNUSED_PARAMS:
                visible = False
            label.setVisible(visible)
            combo.setVisible(visible)

    def set_used_params(self, used):
        self._used_params = set(used)
        self._apply_param_visibility()

    def _tab(self, title, obj):
        tab = QWidget()
        tab.setObjectName(obj)
        self.addTab(tab, title)
        return tab, create_layout('v', (6, 8, 6, 6), 7, tab)

    def init_tabs(self):
        tab, tl = self._tab('매개변수', 'no_back-tabParams')
        self.params_page = tab
        row = create_layout('h')
        row.addWidget(create_label('선택 모델', 'optionLabel'))
        self.selected_model_edit = QLineEdit()
        self.selected_model_edit.setObjectName('selectedModelDisplay')
        self.selected_model_edit.setReadOnly(True)
        self.selected_model_edit.setMinimumHeight(35)
        self.selected_model_edit.setPlaceholderText('위 사용 모델 목록에서 모델을 선택하세요')
        self.selected_model_edit.setToolTip('번역에 쓸 모델입니다 (목록에서 ● 표시).\n아래 매개변수는 이 모델 기준으로 편집·저장됩니다.')
        row.addWidget(self.selected_model_edit, 1)
        tl.addLayout(row)

        grid = create_layout('g', spacing=7)
        options = [
            ('RPM', 'rpm_combo', ['1', '2', '3', '5', '7', '10', '15', '20', '30', '60'], '15'),
            ('Temperature', 'temp_combo', ['0.0', '0.1', '0.2', '0.3', '0.5', '0.7', '1.0'], '0.1'),
            ('동시 작업', 'concurrency_combo', [str(i) for i in range(1, 61)], '4'),
            ('청크 글자수', 'chars_combo', ['100', '250', '500', '1000', '2000', '3000', '4000', '5000', '7000', '10000', '15000', '20000', '30000'], '5000'),
            ('분할 시작', 'br_start_combo', ['0', '1', '2', '3', '4'], '0'),
            ('검열하기', 'censor_combo', ['사용', '사용 안함'], '사용')
        ]

        # 매개변수에 마우스를 잠시 올리면 보이는 설명 (라벨·입력칸 모두)
        tips = {
            'rpm_combo': 'RPM (분당 요청 수)\n'
                         '이 모델로 1분에 보낼 수 있는 최대 요청 수입니다.\n'
                         'API 키 등급의 한도보다 높으면 429(요청 한도 초과) 오류가 납니다.\n'
                         '배치 모드에서는 쓰이지 않아 숨겨집니다.',
            'temp_combo': 'Temperature (창의성)\n'
                          '낮을수록 같은 원문에 일관된 번역, 높을수록 표현이 다양해집니다.\n'
                          '번역에는 0.0~0.3을 권장합니다. Claude는 이 값을 쓰지 않습니다.',
            'concurrency_combo': '동시 작업\n'
                                 '이 모델로 동시에 번역할 청크 수입니다.\n'
                                 '높이면 빨라지지만 RPM 한도에 더 빨리 닿습니다.\n'
                                 '배치 모드에서는 남은 청크를 한 번에 보내므로 쓰이지 않아 숨겨집니다.',
            'chars_combo': '청크 글자수\n'
                           '원문을 이 글자수 단위로 나눠 한 번에 하나씩 AI에 보냅니다.\n'
                           '크면 요청 수가 줄고 문맥이 잘 이어지지만, 응답이 잘리거나 검열에 걸릴 확률이 커집니다.\n'
                           '모든 모델에 공통으로 적용됩니다.',
            'br_start_combo': '분할 시작\n'
                              '청크를 처음부터 이 횟수만큼 반으로 나눈 뒤 보냅니다 (1 = 2조각, 2 = 4조각 ...).\n'
                              '0이면 나누지 않고 보내고, 검열·출력 한도로 실패했을 때만 나눕니다.\n'
                              '검열이 잦은 작품이나 출력이 짧은 모델에 유용합니다.',
            'censor_combo': '검열하기\n'
                            '사용: 안전 필터에 막히면 문제 표현을 가리는 검열 우회를 먼저 시도한 뒤, 그래도 실패하면 청크를 나눕니다.\n'
                            '사용 안 함: 검열 우회를 건너뛰고 바로 청크를 나눕니다.',
        }

        param_keys = {'rpm_combo': 'rpm', 'temp_combo': 'temperature', 'concurrency_combo': 'concurrency',
                      'br_start_combo': 'br_start', 'censor_combo': 'isno_x'}
        self.param_widgets = {}
        for i, (label, attr, items, current) in enumerate(options):
            r, c = divmod(i, 2)
            lbl = create_label(label, 'optionLabel')
            grid.addWidget(lbl, r, c * 2)
            setattr(self, attr, create_combo(items, current, self.notify_params_changed))
            grid.addWidget(getattr(self, attr), r, c * 2 + 1)
            if attr in tips:
                lbl.setToolTip(tips[attr])
                getattr(self, attr).setToolTip(tips[attr])
            if attr in param_keys:
                self.param_widgets[param_keys[attr]] = (lbl, getattr(self, attr))


        self.thinking_label = create_label('추론', 'optionLabel')
        grid.addWidget(self.thinking_label, 3, 0)
        self.thinking_combo = create_combo(['기본값', 'minimal', 'low', 'medium', 'high', 'xhigh'], '기본값', self.notify_params_changed)
        grid.addWidget(self.thinking_combo, 3, 1, 1, 3)
        self.param_widgets['thinking_budget'] = (self.thinking_label, self.thinking_combo)
        thinking_tip = ('추론\n'
                        '답하기 전에 모델이 얼마나 생각할지 정합니다. 높을수록 품질이 오를 수 있지만 느리고,\n'
                        '추론 토큰도 출력 요금으로 청구됩니다. 번역에는 낮은 값으로 충분한 경우가 많습니다.\n'
                        '기본값: Gemini는 모델 기본값, Claude는 low로 요청합니다.')
        self.thinking_label.setToolTip(thinking_tip)
        self.thinking_combo.setToolTip(thinking_tip)
        tl.addLayout(grid)

        row = create_layout('h', spacing=7)
        self.budget_label = create_label('유료 AI 비용 상한($)', 'optionLabel')
        row.addWidget(self.budget_label)
        self.claude_budget_combo = create_combo(
            ['0 (무제한)', '1', '3', '5', '10', '20', '30', '50', '100', '200'], '20', None)
        self.claude_budget_combo.setEditable(True)
        self.claude_budget_combo.setToolTip(
            '번역 실행 1회의 유료 AI(Claude, 아래를 켜면 Gemini·Vertex 포함) 추정 비용(정가 기준)이\n'
            '이 금액에 도달하면 해당 AI로는 남은 청크를 요청하지 않습니다.\n'
            '진행 중이던 요청 몇 건만큼 조금 넘을 수 있습니다. 0이면 무제한.')
        row.addWidget(self.claude_budget_combo, 1)
        self.budget_label.setToolTip(self.claude_budget_combo.toolTip())
        tl.addLayout(row)

        self.claude_batch_check = QCheckBox('Claude 배치 모드 (50% 할인 · 결과까지 수 분~수 시간)')
        self.claude_batch_check.setToolTip(
            'Claude 번역 요청을 Message Batches API로 묶어 보냅니다. 비용은 절반이지만 결과가 늦게 옵니다.\n'
            '배치 모드에서는 RPM·동시 작업 설정이 쓰이지 않아 숨겨지고, 남은 청크를 한 번에 제출합니다.')
        tl.addWidget(self.claude_batch_check)
        self.claude_batch_check.toggled.connect(lambda _=None: self._apply_param_visibility())

        self.gemini_batch_check = QCheckBox('Gemini 배치 모드 (50% 할인 · 결과까지 수 분~수 시간)')
        self.gemini_batch_check.setToolTip(
            'Gemini 번역 요청을 Batch API로 묶어 보냅니다. 비용은 절반이지만 결과가 늦게 옵니다.\n'
            'gemini-* 모델만 지원합니다 (Gemma 제외). 배치 모드에서는 RPM·동시 작업 설정이 쓰이지 않아 숨겨지고, 남은 청크를 한 번에 제출합니다.')
        tl.addWidget(self.gemini_batch_check)
        self.gemini_batch_check.toggled.connect(lambda _=None: self._apply_param_visibility())

        self.budget_gemini_check = QCheckBox('Gemini·Vertex 비용도 상한에 포함')
        self.budget_gemini_check.setChecked(True)
        self.budget_gemini_check.setToolTip(
            'Gemini·Vertex 요청도 유료 정가로 계산해 비용 상한에 더합니다.\n'
            '무료 등급 키만 쓴다면 끄세요 (무료 요청도 정가로 계산되어 상한에 걸릴 수 있습니다).')
        tl.addWidget(self.budget_gemini_check)

        # 나중에 추가된 위젯: 기존 UI 코드(10-xx)가 밀리지 않도록 맨 뒤 번호를 받는다
        self.claude_budget_combo.setProperty(ui_codes.LAST, True)
        self.claude_batch_check.setProperty(ui_codes.LAST, True)
        self.budget_gemini_check.setProperty(ui_codes.LAST, True)
        self.gemini_batch_check.setProperty(ui_codes.LAST, True)
        self.update_cost_options(None, '')
        tl.addStretch(1)

        tab, tl = self._tab('용어집', 'no_back-tabDict')
        self.dictionary_rows = {}
        self.dictionary_btn = create_button('설정', None, w=58)
        self.dictionary_btn.hide()
        self.dictionary_status = create_label('선택된 작품 없음')
        self.dictionary_status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.dictionary_status.setWordWrap(True)

        self.dict_scroll = QScrollArea()
        self.dict_scroll.setWidgetResizable(True)
        self.dict_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.dict_scroll.setAutoFillBackground(False)
        self.dict_scroll.viewport().setAutoFillBackground(False)
        self.dict_list_widget = QWidget()
        self.dict_list_widget.setObjectName('no_back-dictList')
        self.dict_list_layout = create_layout('v', (0, 0, 0, 0), 6, self.dict_list_widget)
        self.dict_list_layout.addStretch(1)
        self.dict_scroll.setWidget(self.dict_list_widget)
        tl.addWidget(self.dict_scroll, 1)

        self.glossary_check = QCheckBox('번역에 용어집 사용')
        self.glossary_check.setChecked(True)
        self.glossary_check.toggled.connect(self.toggle_glossary)
        tl.addWidget(self.glossary_check)

        self.auto_new_terms_check = QCheckBox('번역 중 새 용어 자동 추가')
        self.auto_new_terms_check.setChecked(True)
        self.auto_new_terms_check.setToolTip('번역하면서 AI가 찾은 새 고유명사(인물·지명·단체·스킬)를 해당 작품 용어집에 자동으로 추가합니다.\n용어집 사용이 활성일 때만 동작합니다.')
        tl.addWidget(self.auto_new_terms_check)

        self.auto_glossary_check = QCheckBox('번역 시작 시 빈 용어집 자동 생성')
        self.auto_glossary_check.setChecked(True)
        self.auto_glossary_check.setToolTip(
            '[번역 시작]을 누르면 번역 목록에서 용어가 하나도 없는 작품마다 AI 용어집 추출을 먼저 실행해 저장한 뒤 번역합니다.\n'
            '분석하는 곳은 번역을 시작하면 한꺼번에 번역되는 앞부분(청크 글자수(최소 1,000자) × (동시 작업 수 + 1))입니다:\n'
            '동시에 번역되는 청크들이 처음부터 같은 용어를 쓰게 합니다. 선택(●)한 모델을 쓰며 AI 요청 비용이 듭니다.\n'
            '용어집 사용이 체크되어 있을 때만 쓸 수 있습니다. 생성 중에 [번역 시작] 버튼을 누르면 중지합니다.')
        # 나중에 추가된 위젯: 이 창의 다른 LAST 위젯·LATE 행보다도 뒤 번호를 받도록 2 (기존 번호가 밀리지 않게)
        self.auto_glossary_check.setProperty(ui_codes.LAST, 2)
        tl.addWidget(self.auto_glossary_check)

        self.set_dictionary_titles([], lambda _t: self.dictionary_btn.click())

        tab, tl = self._tab('프리셋', 'no_back-tabPre')
        row = create_layout('h')
        self.preset_name_edit = QLineEdit()
        self.preset_name_edit.setPlaceholderText('프리셋 이름')
        self.preset_name_edit.setMinimumHeight(35)
        row.addWidget(self.preset_name_edit, 1)
        self.preset_save_btn = create_button('저장', None, w=58)
        self.preset_load_btn = create_button('불러오기', None, w=76)
        row.addWidget(self.preset_save_btn)
        row.addWidget(self.preset_load_btn)
        tl.addLayout(row)
        self.preset_status = create_label('현재 프리셋 없음', 'secondaryInfo')
        tl.addWidget(self.preset_status)
        tl.addStretch(1)

        tab, tl = self._tab('API 설정', 'no_back-tabApi')
        self.api_page = tab
        self.api_sub_tabs = QTabWidget()
        self.api_sub_tabs.setObjectName('apiSubTabs')

        for target_int, target_name in sorted(AiRoute.TARGET_NAMES.items()):
            sub_w = QWidget()
            sl = create_layout('v', (6, 6, 6, 6), spacing=6, parent=sub_w)
            srow = create_layout('h', spacing=6)

            is_vertex = False
            is_local = (target_int == int(AiTarget.OLLAMA))
            is_playground = (target_int == int(AiTarget.PLAYGROUND))

            api_edit = preset.PasteOnlyLineEdit()
            api_edit.setMinimumHeight(34)
            srow.addWidget(api_edit, 1)

            clear_btn = create_button('✕', api_edit.clear, w=36)
            srow.addWidget(clear_btn)

            if is_vertex:
                browse_btn = create_button('파일 찾기', lambda _, e=api_edit: self._browse_vertex_key(e), w=75)
                srow.addWidget(browse_btn)

            show_btn = create_button('숨기기' if is_vertex else '보기', None, w=65, checkable=True)
            if is_vertex:
                show_btn.setChecked(True)
            show_btn.toggled.connect(lambda c, e=api_edit, b=show_btn: self._toggle_vis(e, b, c))
            srow.addWidget(show_btn)

            if is_playground:
                self.pg_login_btn = create_button(
                    '로그인',
                    lambda _, t=target_int: self.run_playground_login(t, force=False),
                    'primaryBtn',
                    h=34
                )
                self.pg_relogin_btn = create_button(
                    '재로그인',
                    lambda _, t=target_int: self.run_playground_login(t, force=True),
                    'subtleBtn',
                    h=34
                )
                srow.addWidget(self.pg_login_btn, 1)
                srow.addWidget(self.pg_relogin_btn, 1)

            more_btn = create_button('더보기', lambda _, t=target_int: self.open_api_manager(t), w=64)
            srow.addWidget(more_btn)

            sl.addLayout(srow)
            # 타깃별 API 행은 설치된 AI 제공자 수에 따라 늘고 줄어든다.
            # 디버그 코드(ui_codes)에서 뒤로 보내 다른 버튼·입력칸 번호가 환경에 따라 밀리지 않게 한다.
            for i in range(srow.count()):
                row_widget = srow.itemAt(i).widget()
                if row_widget is not None:
                    row_widget.setProperty(ui_codes.LATE, True)

            status_lbl = create_label('', 'secondaryInfo')
            sl.addWidget(status_lbl)
            if AiRoute.requires_key(target_int) and not is_local and not is_playground:
                # 키 내용은 숨기고 목록만: 앞 3글자, 활성 여부, 사용량 소진(이번 실행에서 제외된 키) 여부
                key_list = QListWidget()
                key_list.setObjectName('apiKeyList')
                key_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
                key_list.setProperty(ui_codes.LATE, True)
                key_list.setToolTip(api_key_status.HELP_TEXT)
                key_list.itemDoubleClicked.connect(lambda _item, t=target_int: self.rename_key(t))
                sl.addWidget(key_list, 1)
                self.api_key_lists[target_int] = key_list
                # 키 순서 바꾸기·이름 붙이기 (키 내용은 여전히 보이지 않는다)
                krow = create_layout('h', spacing=4)
                for text, slot in (('▲', lambda _=False, t=target_int: self.move_key(t, -1)),
                                   ('▼', lambda _=False, t=target_int: self.move_key(t, 1)),
                                   ('이름', lambda _=False, t=target_int: self.rename_key(t))):
                    b = create_button(text, slot, h=28, w=48 if text == '이름' else 34)
                    b.setProperty(ui_codes.LATE, True)
                    krow.addWidget(b)
                krow.addStretch(1)
                sl.addLayout(krow)
            else:
                sl.addStretch(1)

            if is_vertex:
                api_edit.setPlaceholderText("JSON 키 파일 경로 (.json) 또는 Project ID")
                api_edit.setEchoMode(QLineEdit.EchoMode.Normal)
                show_btn.hide()
            elif is_local:
                api_edit.hide()
                clear_btn.hide()
                show_btn.hide()
                more_btn.setText("로컬 모델 설정")
                more_btn.setFixedWidth(400)
            elif is_playground:
                api_edit.hide()
                clear_btn.hide()
                show_btn.hide()
                more_btn.setText("세션 관리")
                more_btn.setFixedWidth(90)
            else:
                api_edit.setPlaceholderText(f"{target_name} API Key 또는 Endpoint")
                api_edit.setEchoMode(QLineEdit.EchoMode.Password)

            api_edit.textChanged.connect(lambda text, t=target_int: self.on_api_key_changed(t, text))

            self.api_edits[target_int] = api_edit
            self.api_status_lbls[target_int] = status_lbl
            tab_idx = self.api_sub_tabs.addTab(sub_w, target_name)
            self.api_sub_tab_indices[target_int] = tab_idx

        tl.addWidget(self.api_sub_tabs)
        # 번역 중 키가 소진·전환되면 목록에 반영한다 (탭이 보일 때만 다시 그린다)
        self._key_list_timer = QTimer(self)
        self._key_list_timer.setInterval(3000)
        self._key_list_timer.timeout.connect(self._refresh_visible_key_list)
        self._key_list_timer.start()

        tab, tl = self._tab('검사', 'no_back-tabInspect')
        tl.setContentsMargins(8, 10, 8, 8)
        tl.setSpacing(10)
        tl.addWidget(create_label('일본어 잔존 검사', 'subLabel'))

        row = create_layout('h')
        row.addWidget(create_label('모드', 'optionLabel', 50))
        self.inspect_mode_combo = create_combo(['비율 모드', '글자 수 모드'], '비율 모드', self.on_inspect_mode_changed)
        row.addWidget(self.inspect_mode_combo, 1)
        tl.addLayout(row)

        self.inspect_ratio_widget = QWidget()
        rlay = create_layout('h', parent=self.inspect_ratio_widget)
        self.inspect_ratio_combo = QComboBox()
        for v in [1, 2, 3, 5, 7, 10, 15, 20, 30, 40, 50]:
            self.inspect_ratio_combo.addItem(f'{v}% 이상', float(v))
        self.inspect_ratio_combo.setCurrentIndex(5)
        self.inspect_ratio_combo.setMinimumHeight(35)
        rlay.addWidget(self.inspect_ratio_combo, 1)
        tl.addWidget(self.inspect_ratio_widget)

        self.inspect_count_widget = QWidget()
        clay = create_layout('h', parent=self.inspect_count_widget)
        self.inspect_count_combo = QComboBox()
        for v in [1, 2, 3, 5, 7, 10, 15, 20, 30, 50, 100]:
            self.inspect_count_combo.addItem(f'{v}자 이상', int(v))
        self.inspect_count_combo.setCurrentIndex(3)
        self.inspect_count_combo.setMinimumHeight(35)
        clay.addWidget(self.inspect_count_combo, 1)
        tl.addWidget(self.inspect_count_widget)
        self.inspect_count_widget.setVisible(False)

        self.inspect_btn = create_button('검사하기', self.run_japanese_inspection, 'primaryBtn', 36)
        tl.addWidget(self.inspect_btn)
        self.inspect_status_lbl = create_label('선택된 검사 파일 없음', 'secondaryInfo')
        self.inspect_status_lbl.setVisible(False)
        tl.addWidget(self.inspect_status_lbl)
        self.inspect_info = create_label('trs 폴더 내의 번역 JSON 파일을 분석하여 남은 문장을 검사합니다.', 'secondaryInfo')
        self.inspect_info.setWordWrap(True)
        tl.addWidget(self.inspect_info)
        tl.addStretch(1)

        self.update_glossary_button()

    def run_playground_login(self, target: int = int(AiTarget.PLAYGROUND), force: bool = False):
        if self.pg_login_thread is not None and self.pg_login_thread.isRunning():
            return

        profile = self.get_api_key(target) or "default"
        if self.pg_login_btn:
            self.pg_login_btn.setEnabled(False)
        if self.pg_relogin_btn:
            self.pg_relogin_btn.setEnabled(False)

        lbl = self.api_status_lbls.get(int(target))
        if lbl:
            lbl.setText("로그인 진행 중... 브라우저에서 Google 로그인을 완료하세요.")
        self.log_requested.emit(f"Playground 로그인 시작 (프로필: {profile})")

        self.pg_login_thread = PlaygroundLoginThread(profile, force=force, parent=self)
        self.pg_login_thread.finished_signal.connect(
            lambda ok, msg, t=target, p=profile: self._on_playground_login_finished(ok, msg, t, p)
        )
        self.pg_login_thread.start()

    def _on_playground_login_finished(self, success: bool, msg: str, target: int, profile: str):
        if self.pg_login_btn:
            self.pg_login_btn.setEnabled(True)
        if self.pg_relogin_btn:
            self.pg_relogin_btn.setEnabled(True)

        self.pg_login_thread = None
        self.log_requested.emit(msg)

        single_k, list_k, idx_k = AiRoute.get_storage_keys(target)
        saved_ok = None
        with SAVE_LOCK:   # 번역 스레드의 용어 저장 등과 겹쳐 서로 덮어쓰지 않게
            data = load_data()
            profiles = data.get(list_k, [])
            if not isinstance(profiles, list) or not profiles:
                profiles = [profile]
            if profile not in profiles:
                profiles.append(profile)
            idx = profiles.index(profile)

            if success:
                data[single_k] = profile
                data[list_k] = profiles
                data[idx_k] = idx
                saved_ok = save_data(data)
        if saved_ok is False:   # 경고 창은 저장 락 밖에서 (창이 떠 있는 동안 다른 저장이 막히지 않게)
            QMessageBox.warning(self, "저장 실패", "로그인 프로필을 파일에 저장하지 못했습니다. 이번 실행에만 적용됩니다.")

        if success:
            self.set_api_key(target, profile)
            self.update_api_status_display(target, len(profiles), idx)
            if self.model_panel:
                self.model_panel.load_models(profile, target_idx=target, manual=False)
            QMessageBox.information(self, "로그인 완료", msg)
        else:
            self.update_api_status_display(target, len(profiles), idx)
            QMessageBox.critical(self, "로그인 실패", msg)

    def set_run_locked(self, locked: bool):
        """번역 중 잠금: 실행 중인 번역이 쓰는 전역값(모델 매개변수·API 키·비용 상한·배치)을 바꾸지 못하게 한다.

        탭 전환·용어집 편집·프리셋 저장·검사는 실행에 영향이 없어 그대로 둔다.
        """
        tip = '번역 중에는 바꿀 수 없습니다. 번역이 끝나거나 중지한 뒤 바꾸세요.' if locked else ''
        for w in (self.params_page, self.api_page, self.preset_load_btn):
            w.setEnabled(not locked)
            w.setToolTip(tip)

    def focus_api_sub_tab(self, target: int):
        idx = self.api_sub_tab_indices.get(int(target))
        if idx is not None:
            self.api_sub_tabs.setCurrentIndex(idx)

    def on_api_key_changed(self, target: int, text: str):
        if not AiRoute.requires_key(target):
            return
        clean_text = text.strip()
        single_k, list_k, idx_k = AiRoute.get_storage_keys(target)

        def _apply(data):
            keys_val = data.get(list_k, [])
            if not isinstance(keys_val, list):
                keys_val = []

            if clean_text:
                if clean_text not in keys_val:
                    keys_val.insert(0, clean_text)
                    idx = 0
                else:
                    idx = keys_val.index(clean_text)
            else:
                idx = 0

            data[single_k] = clean_text
            data[list_k] = keys_val
            data[idx_k] = idx
            return keys_val, idx

        try:
            keys_val, idx = update_data(_apply)
        except OSError as e:
            self.log_requested.emit(f'API 키 저장 실패: {e}')
            return

        trans_ai.set_target_keys(target, keys_val, idx)

        self.update_api_status_display(target, len(keys_val), idx)

    def _browse_vertex_key(self, edit_widget):
        path, _ = QFileDialog.getOpenFileName(
            self, 'Vertex AI 서비스 계정 JSON 파일 선택', '', 'JSON 키 파일 (*.json);;모든 파일 (*.*)'
        )
        if path:
            edit_widget.setText(path)

    def get_api_key(self, target: int) -> str:
        edit = self.api_edits.get(int(target))
        return edit.text().strip() if edit else ""

    def set_api_key(self, target: int, key: str):
        edit = self.api_edits.get(int(target))
        if edit:
            edit.blockSignals(True)
            edit.setText(str(key or "").strip())
            edit.blockSignals(False)

    def _toggle_vis(self, edit_widget, btn_widget, checked):
        if checked:
            edit_widget.setEchoMode(QLineEdit.EchoMode.Normal)
            btn_widget.setText('숨기기')
        else:
            edit_widget.setEchoMode(QLineEdit.EchoMode.Password)
            btn_widget.setText('보기')

    def open_api_manager(self, target: int):
        dialog = ApiManagerDialog(self, ai_target=target)
        if dialog.exec() == ApiManagerDialog.DialogCode.Accepted:
            active_key, keys, idx = dialog.get_current_api_data()
            if target in self.api_edits:
                self.api_edits[target].setText(active_key)
            self.update_api_status_display(target, len(keys), idx)
        else:
            if int(target) == int(AiTarget.PLAYGROUND):
                self.update_api_status_display(target, 1, 0)
        if int(target) == int(AiTarget.OLLAMA) and self.model_panel:
            self.model_panel.load_models(target_idx=target, manual=False)


    def refresh_key_list(self, target: int):
        """API 설정 탭의 키 목록을 다시 그린다 (키 내용 없이 앞 3글자·활성·사용량 소진).

        반환: 그린 행 목록. 키 목록이 없는 타깃(로컬·Playground)은 None.
        """
        key_list = self.api_key_lists.get(int(target))
        if key_list is None:
            return None
        try:
            rows = api_key_status.key_rows(int(target))
        except Exception:
            rows = []
        keep = key_list.currentRow()   # 주기적으로 다시 그려도 고른 키를 잃지 않게
        key_list.clear()
        key_list._rows = rows
        if not rows:
            key_list.addItem(QListWidgetItem('등록된 키가 없습니다.'))
            return rows
        for r in rows:
            item = QListWidgetItem(api_key_status.row_text(r))
            if r['exhausted']:
                item.setForeground(QBrush(QColor('#d9534f')))
            elif r['active']:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            key_list.addItem(item)
        if 0 <= keep < len(rows):
            key_list.setCurrentRow(keep)
        key_list.setToolTip(api_key_status.summary_text(rows) + '\n' + api_key_status.HELP_TEXT)
        return rows

    def _selected_key_row(self, target):
        key_list = self.api_key_lists.get(int(target))
        if key_list is None:
            return None
        row = key_list.currentRow()
        rows = getattr(key_list, '_rows', None) or []
        return row if 0 <= row < len(rows) else None

    def move_key(self, target, delta):
        """고른 키를 위(-1)·아래(+1)로 옮긴다. 지금 쓰는 키와 사용량 소진 기록은 그대로다."""
        idx = self._selected_key_row(target)
        if idx is None:
            QMessageBox.information(self, '알림', '순서를 바꿀 키를 목록에서 먼저 고르세요.')
            return
        try:
            new_idx = api_key_status.move_key(int(target), idx, delta)
        except OSError as e:
            QMessageBox.warning(self, '오류', f'키 순서를 저장하지 못했습니다: {e}')
            return
        if new_idx is None:
            return  # 맨 위·맨 아래
        self.api_key_lists[int(target)].setCurrentRow(new_idx)   # 다시 그릴 때 옮긴 키를 계속 고른 채로
        rows = api_key_status.key_rows(int(target))
        act = next((r['idx'] for r in rows if r['active']), 0)
        self.update_api_status_display(target, len(rows), act)   # 목록과 위 라벨(활성 번호)을 함께 갱신

    def rename_key(self, target):
        """고른 키에 이름을 붙인다 (빈칸이면 이름을 지운다). Gemini 키는 키만으로 AI Studio의 이름을 받아올 수 없다."""
        idx = self._selected_key_row(target)
        if idx is None:
            QMessageBox.information(self, '알림', '이름을 붙일 키를 목록에서 먼저 고르세요.')
            return
        row = self.api_key_lists[int(target)]._rows[idx]
        name, ok = QInputDialog.getText(
            self, '키 이름', f"[{idx}] {row['name']} 키의 이름 (빈칸이면 지움, 최대 {api_key_status.MAX_NAME_LEN}자):",
            text=row.get('label', ''))
        if not ok:
            return
        try:
            api_key_status.set_key_name(int(target), idx, name)
        except OSError as e:
            QMessageBox.warning(self, '오류', f'키 이름을 저장하지 못했습니다: {e}')
            return
        self.refresh_key_list(target)
        self.api_key_lists[int(target)].setCurrentRow(idx)

    def _refresh_visible_key_list(self):
        if not self.api_page.isVisible():
            return
        for target, idx in self.api_sub_tab_indices.items():
            if idx == self.api_sub_tabs.currentIndex():
                self.refresh_key_list(target)

    def update_api_status_display(self, target: int, total_count: int, active_idx: int):
        rows = self.refresh_key_list(target)
        lbl = self.api_status_lbls.get(int(target))
        if not lbl:
            return
        t_name = AiRoute.get_target_name(target)
        if int(target) == int(AiTarget.OLLAMA):
            lbl.setText(f"{t_name} 로컬 엔드포인트 설정 완료")
        elif int(target) == int(AiTarget.PLAYGROUND):
            profile = self.get_api_key(target) or "default"
            logged_in = False
            try:
                logged_in = AiRoute(ai_target=target, api=profile).check_login(api_key=profile, target=target)
            except Exception:
                logged_in = False
            if logged_in:
                lbl.setText(f"{t_name} 로그인됨 (프로필: {profile})")
            else:
                lbl.setText(f"{t_name} 로그인 필요 (로그인 버튼을 눌러주세요)")
        elif rows:
            # 아래 키 목록과 같은 행으로 센다 (개수·활성 번호가 목록과 어긋나지 않게)
            usable = sum(1 for r in rows if not r['exhausted'])
            act = next((r['idx'] for r in rows if r['active']), active_idx)
            lbl.setText(api_key_status.status_text(t_name, len(rows), usable, act))
        elif total_count > 0:
            lbl.setText(api_key_status.status_text(t_name, total_count, None, active_idx))
        else:
            lbl.setText("")

    def notify_params_changed(self, *args):
        try:
            self.params_changed.emit({
                'rpm': int(self.rpm_combo.currentText()),
                'temperature': float(self.temp_combo.currentText()),
                'concurrency': int(self.concurrency_combo.currentText()),
                'br_start': int(self.br_start_combo.currentText()),
                'isno_x': self.censor_combo.currentText() == '사용 안함',
                'thinking_budget': self.thinking_combo.currentText()
            })
        except (ValueError, TypeError):
            pass

    def toggle_glossary(self, checked):
        self.glossary_enabled = bool(checked)
        self.update_glossary_button()

    @property
    def claude_budget_usd(self):
        return trans_ai.config.parse_budget(self.claude_budget_combo.currentText())

    @property
    def claude_batch_enabled(self):
        return self.claude_batch_check.isChecked()

    @property
    def budget_include_gemini(self):
        return self.budget_gemini_check.isChecked()

    @property
    def gemini_batch_enabled(self):
        return self.gemini_batch_check.isChecked()

    @property
    def auto_new_terms_enabled(self):
        return self.auto_new_terms_check.isChecked()

    @property
    def auto_glossary_enabled(self):
        """번역 시작 시 빈 용어집 자동 생성: 용어집 사용이 꺼져 있으면 체크와 상관없이 하지 않는다."""
        return self.glossary_enabled and self.auto_glossary_check.isChecked()

    def update_glossary_button(self):
        self.glossary_check.blockSignals(True)
        self.glossary_check.setChecked(self.glossary_enabled)
        self.glossary_check.blockSignals(False)
        self.auto_glossary_check.setEnabled(self.glossary_enabled)

    def on_inspect_mode_changed(self, mode_text):
        is_ratio = mode_text == '비율 모드'
        self.inspect_ratio_widget.setVisible(is_ratio)
        self.inspect_count_widget.setVisible(not is_ratio)

    def run_japanese_inspection(self):
        trs_dir = os.path.abspath(os.path.join(state.get("minedown_setting_src", "./out/"), 'trs'))
        if not os.path.exists(trs_dir):
            os.makedirs(trs_dir, exist_ok=True)

        json_path, _ = QFileDialog.getOpenFileName(self, '일본어 검사할 JSON 파일 선택', trs_dir, 'JSON 파일 (*.json)')
        if not json_path:
            return

        self.inspect_status_lbl.setText(f"선택: {os.path.basename(json_path)}")
        self.log_requested.emit(f"일본어 검사 시작: {json_path}")

        mode = self.inspect_mode_combo.currentText()
        if mode == '비율 모드':
            ratio_val = float(self.inspect_ratio_combo.currentData() or 10.0)
            count_val = 0
            criteria_desc = f"비율 {ratio_val}% 이상"
        else:
            ratio_val = 0.0
            count_val = int(self.inspect_count_combo.currentData() or 5)
            criteria_desc = f"글자 수 {count_val}자 이상"

        try:
            result = inspect_json_japanese(json_path, ratio_threshold=ratio_val, char_count_threshold=count_val)
            items = result.get('items', [])
            title = result.get('title', '작품')

            if not items:
                self.log_requested.emit(f"일본어 검사 결과: [{criteria_desc}] 만족하는 남은 일본어가 검출되지 않았습니다 ({title})")
                QMessageBox.information(self, '일본어 검사 완료', f"'{title}'\n\n검출 기준({criteria_desc})에 해당하는 문장이 없습니다.\n번역이 양호합니다.")
                return

            self.log_requested.emit(f"일본어 검사: {len(items)}개 블록 검출 완료 ({criteria_desc}). 검사 창을 엽니다.")
            dialog = check_jp.JapaneseCheckDialog(result, self)
            dialog.exec()
        except Exception as e:
            self.log_requested.emit(f"일본어 검사 실패: {e}")
            QMessageBox.critical(self, '검사 실패', f"일본어 검사 중 오류가 발생했습니다: {e}")

    def set_dictionary_titles(self, titles_info, on_open_callback, on_remove_callback=None):
        """용어집 탭의 작품 목록. on_remove_callback(키)가 있으면 각 줄 '설정' 옆에
        그 작품의 파일을 번역 목록에서 빼는 '제거' 버튼을 둔다."""
        self.dictionary_rows = {}
        self.dictionary_names = {}
        while self.dict_list_layout.count() > 0:
            item = self.dict_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                sub = item.layout()
                while sub.count() > 0:
                    si = sub.takeAt(0)
                    if si.widget() is not None:
                        si.widget().deleteLater()

        if not titles_info:
            row_w = QWidget()
            row_w.setProperty(ui_codes.LATE, True)
            row_w.setObjectName('no_back-dictRow')
            rl = create_layout('h', (0, 0, 0, 0), 6, row_w)
            lbl = create_label('선택된 작품 없음')
            lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            lbl.setWordWrap(True)
            btn = create_button('설정', lambda: on_open_callback(''), w=58)
            rl.addWidget(lbl, 1)
            rl.addWidget(btn)
            self.dict_list_layout.addWidget(row_w)
            self.dictionary_status = lbl
        else:
            for idx, info in enumerate(titles_info):
                # (용어집 키, 용어 수[, 표시 이름]) — 키가 작품 ID일 수 있어 화면에는 표시 이름을 쓴다
                title, count = info[0], info[1]
                name = (info[2] if len(info) > 2 else '') or title
                self.dictionary_names[title] = name
                row_w = QWidget()
                row_w.setProperty(ui_codes.LATE, True)
                row_w.setObjectName('no_back-dictRow')
                rl = create_layout('h', (0, 0, 0, 0), 6, row_w)
                if title:
                    txt = f"{name} ({count}개)" if count > 0 else f"{name} (등록된 용어 없음)"
                else:
                    txt = '작품명을 찾을 수 없습니다.'
                lbl = create_label(txt)
                lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                lbl.setWordWrap(True)
                btn = create_button('설정', lambda _, t=title: on_open_callback(t), w=58)
                rl.addWidget(lbl, 1)
                rl.addWidget(btn)
                if on_remove_callback is not None:
                    rm = create_button('제거', lambda _, t=title: on_remove_callback(t), w=58)
                    rm.setToolTip(f"'{name}' 파일을 번역 목록에서 뺍니다 (진행 중인 번역에는 영향 없음)")
                    rl.addWidget(rm)
                self.dict_list_layout.addWidget(row_w)
                self.dictionary_rows[title] = lbl
                if idx == 0:
                    self.dictionary_status = lbl

        self.dict_list_layout.addStretch(1)

    def update_dictionary_title_count(self, title, count):
        lbl = self.dictionary_rows.get(title)
        if lbl is not None:
            name = getattr(self, 'dictionary_names', {}).get(title) or title
            txt = f"{name} ({count}개)" if count > 0 else f"{name} (등록된 용어 없음)"
            lbl.setText(txt)

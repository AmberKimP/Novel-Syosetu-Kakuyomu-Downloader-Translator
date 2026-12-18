import threading
import uuid
from PySide6.QtCore import Qt, QTimer
from ai.models.playground import PlaygroundModel
from PySide6.QtWidgets import (
    QDialog, QWidget, QSizePolicy, QProgressBar, QMessageBox
)

from system.data import open_folder, load_data
from system.load_save import update_data
from system import events
from main.thread_pyqt import TranslateThread, trans_ai
from trans.trans_ai import new_terms
from glossary.trans_glossary import DictionaryDialog
from glossary.glossary_auto import GlossaryAutoRunner, MIN_AUTO_CHUNK
import trans.trans_ai.config as trans_config
from glossary import glossary_key
from .model_utils import TARGET_NAMES

from .elided_label import ElidedLabel
from .ui_factory import create_layout, create_button, create_label
from .chunk_log_ui import get_retry_key_notifier
from .log_panel import LogPanel
from .file_panel import FilePanel
from .model_panel import ModelPanel
from .settings_panel import SettingsPanel
from .settings_service import (
    load_app_settings, save_app_settings, save_app_preset, load_app_preset
)


class TranslateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.is_trans = False
        self.is_stop = False
        self.is_stop_i = False
        self.file_path = ''
        self.file_title = ''
        self.file_entries = []
        self.current_dictionary = {}
        self.global_dictionary = {}
        self.dictionaries_by_title = {}  # 용어집 키(작품 단위) -> 용어집
        self.dictionary_names = {}  # 용어집 키 -> 화면 표시 이름
        self.file_key = ''
        self.dict_dialogs = {}
        self.translate_thread = None  # 이름이 thread 면 QObject.thread() 를 가린다
        self.auto_glossary_runner = None  # 용어집 탭 '번역 시작 시 빈 용어집 자동 생성'
        self._skip_auto_glossary_once = False  # 용어집 생성이 끝나 번역을 이어서 시작할 때: 다시 생성하지 않는다
        self._close_prompt = False      # '닫을까요?' 질문 중: 용어집 생성이 끝나도 번역을 이어서 시작하지 않는다
        self._continue_pending = False  # 질문 중에 생성이 끝났다: '아니요'면 그때 번역을 이어서 시작한다
        self.current_run_id = None

        self.setWindowTitle('AI 번역')
        self.resize(1000, 750)
        self.setMinimumSize(800, 670)
        self.setAcceptDrops(True)

        self.init_ui()
        self.connect_signals()
        self.load_settings()

    def init_ui(self):
        root = create_layout('v', (14, 14, 14, 14), 10, self)

        self.file_panel = FilePanel(self)
        root.addWidget(self.file_panel)

        main = create_layout('h', spacing=14)

        left = QWidget()
        left.setObjectName('no_back-leftWidget')
        ll = create_layout('v', spacing=8, parent=left)

        self.model_panel = ModelPanel(left)
        ll.addWidget(self.model_panel)

        self.settings_panel = SettingsPanel(left)
        self.settings_panel.set_model_panel(self.model_panel)
        ll.addWidget(self.settings_panel, 1)
        self.save_all_btn = create_button('설정 전체 저장', self.save_settings)
        ll.addWidget(self.save_all_btn)

        right = QWidget()
        right.setObjectName('no_back-rightWidget')
        rl = create_layout('v', spacing=6, parent=right)

        row = create_layout('h')
        self.status_label = ElidedLabel('파일을 선택하세요.')
        self.status_label.setMaximumWidth(int(self.width() * 0.4))
        self.status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row.addWidget(self.status_label, 1)

        self.percent_label = create_label('0%')
        self.percent_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.percent_label)
        rl.addLayout(row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        rl.addWidget(self.progress_bar)

        self.log_panel = LogPanel(right)
        rl.addWidget(self.log_panel, 1)

        main.addWidget(left, 5)
        main.addWidget(right, 6)
        root.addLayout(main, 1)

        self.start_btn = create_button('번역 시작', self.start_translate, 'primaryBtn', 42)
        self.start_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        root.addWidget(self.start_btn)

        self.apply_ui_style()

    def connect_signals(self):
        self.model_panel.set_settings_panel(self.settings_panel)
        self.file_panel.files_selected.connect(self.on_files_selected)
        self.settings_panel.params_changed.connect(self.model_panel.update_active_model)

        # API 키는 입력 중에 저장하지 않는다: 시작·닫기·'설정 전체 저장' 때 save_app_settings가 타깃별로 반영한다

        self.settings_panel.dictionary_btn.clicked.connect(self.open_dictionary_dialog)
        self.settings_panel.preset_save_btn.clicked.connect(self.save_preset)
        self.settings_panel.preset_load_btn.clicked.connect(self.load_preset)

        get_retry_key_notifier().keys_persisted.connect(self._sync_api_widgets)
        self.model_panel.log_requested.connect(self.log_panel.add_log)
        self.settings_panel.log_requested.connect(self.log_panel.add_log)
        self.model_panel.status_requested.connect(self._on_model_status)

    def _set_settings_locked(self, locked):
        """번역 중에는 모델·매개변수·API 키·프리셋 불러오기·설정 저장을 잠근다.

        저장하면 trans_ai 의 전역값(대상 AI, 비용 상한, 배치 등)이 실행 도중에 바뀌기 때문이다.
        """
        tip = '번역 중에는 바꿀 수 없습니다. 번역이 끝나거나 중지한 뒤 바꾸세요.' if locked else ''
        for w in (self.model_panel, self.save_all_btn):
            w.setEnabled(not locked)
            w.setToolTip(tip)
        self.settings_panel.set_run_locked(locked)

    def _on_model_status(self, text):
        # 번역 중에는 상태 줄이 진행 상황을 보여 주므로 모델 조회 상태는 로그로만 남긴다
        if self.is_trans:
            self.log_panel.add_log(text)
        else:
            self.status_label.setText(text)

    def apply_ui_style(self):
        self.setAutoFillBackground(False)
        self.settings_panel.setAutoFillBackground(False)
        for i in range(self.settings_panel.count()):
            page = self.settings_panel.widget(i)
            if page is not None:
                page.setAutoFillBackground(False)

        self.model_panel.model_list_container.setAutoFillBackground(False)
        self.model_panel.model_scroll.setAutoFillBackground(False)
        self.log_panel.log_edit.setAutoFillBackground(False)
        self.log_panel.log_edit.viewport().setAutoFillBackground(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.status_label.setMaximumWidth(int(self.width() * 0.4))

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile().lower() for u in event.mimeData().urls()]
            if any(p.endswith(('.txt', '.json')) for p in paths):
                event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if urls:
            paths = [u.toLocalFile() for u in urls if u.toLocalFile().lower().endswith(('.txt', '.json'))]
            if paths:
                self.file_panel.add_files(paths)  # [파일 찾기]와 같이 목록에 더한다 (비우기는 [목록 비우기])

    def set_file(self, path):
        self.file_panel.set_file(path)

    def preselect_files(self, paths):
        self.file_panel.set_files(list(paths or []))

    def on_files_selected(self, entries):
        self.file_entries = list(entries or [])
        if not self.file_entries:
            self.file_path = ''
            self.file_title = ''
            self.file_key = ''
            self.current_dictionary = {}
            self.dictionaries_by_title = {}
            self.dictionary_names = {}
            if not self.is_trans:
                self.status_label.setText('파일을 선택하세요.')
            self.log_panel.add_log('번역 목록이 비었습니다.')
            self.settings_panel.set_dictionary_titles([], self.open_dictionary_dialog)
            return

        if self.is_trans:
            self.log_panel.add_log('번역 목록 변경: 진행 중인 번역에는 영향 없음 (다음 번역 시작 때 적용)')

        first = self.file_entries[0]
        self.file_path = first['path']
        self.file_title = first['title']

        if len(self.file_entries) == 1:
            if self.is_trans:
                pass  # 번역 중에는 상태 줄이 진행 상황을 보여 준다
            elif self.file_title:
                self.status_label.setText(f"{first['kind']}  ·  {self.file_title}")
            else:
                self.status_label.setText(first['kind'])
            self.log_panel.add_log(f"파일 선택: {first['path']}")
            self.log_panel.add_log(f"작업 방식: {first['kind']}")
            if self.file_title:
                self.log_panel.add_log(f"작품명 감지: {self.file_title}")
            else:
                self.log_panel.add_log('작품명을 찾지 못했습니다.')
        else:
            if not self.is_trans:
                self.status_label.setText(f"다중 번역  ·  {len(self.file_entries)}개 파일")
            self.log_panel.add_log(f"다중 파일 선택 ({len(self.file_entries)}개):")
            for e in self.file_entries:
                t_disp = e['title'] or '작품명 미정'
                self.log_panel.add_log(f" - {e['path']} ({e['kind']} / {t_disp})")

        self.load_dictionary_for_title()

        if len(self.file_entries) == 1:
            if self.current_dictionary:
                self.log_panel.add_log(f"용어집 자동 선택: {len(self.current_dictionary)}개")
            else:
                self.log_panel.add_log('해당 작품에 등록된 용어집이 없습니다.')

    def load_dictionary_for_title(self):
        data = load_data()
        if not isinstance(data, dict):
            data = {}
        global_dict = data.get('global_dictionary', {})
        self.global_dictionary = dict(global_dict) if isinstance(global_dict, dict) else {}

        # 용어집은 파일이 아니라 작품 단위: 같은 작품의 회차별 파일은 같은 키를 쓴다
        self.dictionaries_by_title = {}
        self.dictionary_names = {}
        targets = []
        for e in (self.file_entries or [{'path': self.file_path, 'title': self.file_title}]):
            key, display, names = glossary_key.resolve(e.get('path', ''), e.get('title', ''), data)
            e['key'] = key
            if key not in self.dictionary_names:
                self.dictionary_names[key] = display
                targets.append((key, display, names))
        self.file_key = (self.file_entries[0].get('key', '') if self.file_entries else '')

        titles_info = []
        for key, display, names in targets:
            d = glossary_key.load_glossary(key, names, display, data) if key else {}
            self.dictionaries_by_title[key] = dict(d)
            titles_info.append((key, len(d), display))

        self.current_dictionary = dict(self.dictionaries_by_title.get(self.file_key, {}))
        self.settings_panel.set_dictionary_titles(
            titles_info, self.open_dictionary_dialog, self.remove_work_from_list)

    def remove_work_from_list(self, key):
        """용어집 탭 '제거': 그 작품(용어집 키)의 파일을 번역 목록에서 뺀다."""
        paths = [e['path'] for e in self.file_entries if e.get('key', '') == key]
        if not paths:
            return
        name = self.dictionary_names.get(key) or key or '작품명 미정'
        self.log_panel.add_log(f"번역 목록에서 제거: {name} ({len(paths)}개 파일)")
        self.file_panel.remove_files(paths)

    def _glossary_model(self):
        """AI 용어집에 쓸 (모델 이름, RPM, 대상 AI): 선택(●)한 모델. 없으면 ('', 15, 현재 대상 AI)."""
        model_name = ''
        rpm = 15
        ai_target = trans_ai.AI_TARGET
        if 0 <= self.model_panel.active_model_index < len(self.model_panel.selected_models):
            m = self.model_panel.selected_models[self.model_panel.active_model_index]
            model_name = m.get('model', '')
            rpm = int(m.get('rpm', 15))
            ai_target = m.get('ai_target', trans_ai.AI_TARGET)
        return model_name, rpm, ai_target

    # ----- 용어집 탭: 빈 용어집 자동 생성 -----
    def _auto_glossary_running(self):
        r = self.auto_glossary_runner
        return r is not None and r.running

    def _empty_glossary_jobs(self):
        """번역 목록에서 용어가 없는 작품: [(용어집 키, 표시 이름, 원문 파일들)]. 작품명을 못 찾은 파일은 뺀다."""
        jobs = []
        for key, name in self.dictionary_names.items():
            if not key or self.dictionaries_by_title.get(key):
                continue
            paths = [e['path'] for e in self.file_entries if e.get('key', '') == key]
            if paths:
                jobs.append((key, name or key, paths))
        return jobs

    def _start_auto_glossary(self):
        """[번역 시작] 전에 용어가 없는 작품의 용어집을 AI로 만든다. 시작했으면 True: 끝나면 번역을 이어서 시작한다.

        용어집 탭 '번역 시작 시 빈 용어집 자동 생성'이 체크되어 있고(용어집 사용도 체크) 빈 작품이 있을 때만.
        청크 글자수·동시 작업 수는 매개변수 탭 값을 쓴다."""
        if not self.settings_panel.auto_glossary_enabled or not self.file_entries:
            return False
        try:
            self.load_dictionary_for_title()  # 다른 곳에서 바뀐 용어집을 반영한 뒤 고른다
        except Exception as e:
            self.log_panel.add_log(f'용어집 다시 읽기 실패: {e}')
        jobs = self._empty_glossary_jobs()
        if not jobs:
            return False
        try:
            chunk_size = max(MIN_AUTO_CHUNK, int(self.settings_panel.chars_combo.currentText()))
            concurrency = int(self.settings_panel.concurrency_combo.currentText())
        except ValueError:
            chunk_size = concurrency = None   # 기본값([21] 창)으로
        model_name, rpm, ai_target = self._glossary_model()
        model_name = model_name or trans_config.MODEL_NAME

        runner = GlossaryAutoRunner(jobs, model_name, rpm, ai_target, parent=self,
                                    chunk_size=chunk_size, concurrency=concurrency)
        runner.log.connect(self.log_panel.add_log)
        runner.chunk.connect(self.log_panel.handle_chunk_event)
        runner.progress.connect(self._on_auto_glossary_progress)
        runner.saved.connect(self._on_auto_glossary_saved)
        runner.finished.connect(self._on_auto_glossary_finished)
        self.auto_glossary_runner = runner
        self._set_settings_locked(True)
        self.start_btn.setText('용어집 생성 중지')
        self.log_panel.reset_time()
        names = ', '.join(name for _k, name, _p in jobs[:10]) + (f' 외 {len(jobs) - 10}개' if len(jobs) > 10 else '')
        self.log_panel.add_log(
            f'[용어집 자동 생성] 번역 전에 용어가 없는 작품 {len(jobs)}개의 용어집을 만듭니다: {names} / 모델: {model_name} / '
            f'번역 시작 때 동시에 번역될 앞부분 청크 {(concurrency + 1) if concurrency else "기본값"}개 ({chunk_size or "기본값"}자씩)만 한 번에 분석. [용어집 생성 중지]를 누르면 번역도 시작하지 않습니다.')
        try:
            runner.start()
        except Exception as e:
            # 첫 작품 준비(원문 읽기·스레드 시작)에서 실패: 잠금·버튼을 되돌려 화면이 고착되지 않게 한다
            self.auto_glossary_runner = None
            runner.deleteLater()
            self._set_settings_locked(False)
            self.start_btn.setText('번역 시작')
            self.log_panel.add_log(f'[용어집 자동 생성] 시작 실패: {e}. 번역을 시작하지 않았습니다.')
            return True
        return True

    def _on_auto_glossary_progress(self, i, total, name):
        self.start_btn.setText(f'용어집 생성 중지 ({i}/{total})')
        self.log_panel.add_log(f'[용어집 자동 생성] ({i}/{total}) {name}')

    def _on_auto_glossary_saved(self, key, full):
        if key not in self.dictionary_names:  # 그사이 번역 목록에서 빠진 작품: 저장만 하고 화면은 그대로
            return
        self.dictionaries_by_title[key] = dict(full)
        if key == self.file_key:
            self.current_dictionary = dict(full)
        self.settings_panel.update_dictionary_title_count(key, len(full))

    def _on_auto_glossary_finished(self, result):
        runner, self.auto_glossary_runner = self.auto_glossary_runner, None
        if runner is not None:
            runner.deleteLater()
        self._set_settings_locked(False)
        self.start_btn.setText('번역 시작')
        parts = [f"완료 {len(result['ok'])}개"]
        for k, label in (('empty', '용어 없음'), ('failed', '실패'), ('skipped', '원문 없음')):
            if result[k]:
                parts.append(f"{label} {len(result[k])}개 ({', '.join(result[k])})")
        summary = ' / '.join(parts)
        head = '중지됨' if result['cancelled'] else '종료'
        self.log_panel.add_log(f'[용어집 자동 생성] {head}: {summary}')
        if result['cancelled'] or getattr(self, '_exiting', False):
            self.log_panel.add_log('[용어집 자동 생성] 중지했으므로 번역을 시작하지 않았습니다 (끝난 작품의 용어집은 저장됨).')
            return
        # 실패·용어 없음인 작품은 용어집 없이 번역한다
        if self._close_prompt:
            self._continue_pending = True   # '닫을까요?'에 답한 뒤 정한다
            return
        self.start_btn.setEnabled(False)   # 이어서 시작하기 전에 눌려 번역이 두 번 시작되지 않게
        QTimer.singleShot(0, self._continue_after_glossary)

    def _continue_after_glossary(self):
        """용어집 생성이 끝난 뒤 번역을 이어서 시작한다. 그사이 번역이 시작됐거나 창을 닫는 중이면 하지 않는다."""
        self.start_btn.setEnabled(True)
        if self.is_trans or self._auto_glossary_running() or getattr(self, '_exiting', False) or not self.isVisible():
            return
        self._skip_auto_glossary_once = True
        self.start_translate()

    def begin_close_prompt(self):
        """'닫을까요?' 질문을 띄우기 전: 질문 중에 용어집 생성이 끝나도 번역을 시작하지 않게 한다."""
        self._close_prompt = True
        self._continue_pending = False

    def end_close_prompt(self, closing):
        """질문이 끝난 뒤: 닫으면 남은 생성을 멈추고, 닫지 않으면 질문 중에 끝난 생성 뒤의 번역을 이어서 시작한다."""
        self._close_prompt = False
        pending, self._continue_pending = self._continue_pending, False
        if closing:
            runner = self.auto_glossary_runner
            if runner is not None:
                self._exiting = True  # 닫으면서 중지: 완료 알림 창은 띄우지 않는다
                try:
                    runner.cancel()
                finally:
                    self._exiting = False
        elif pending:
            QTimer.singleShot(0, self._continue_after_glossary)

    def open_dictionary_dialog(self, target_title=None):
        title = self.file_key if (target_title is None or target_title is False) else target_title
        if not title:
            QMessageBox.warning(self, '알림', '먼저 번역할 파일을 선택하세요.\nTXT 파일은 첫 줄을 작품명으로 사용합니다.')
            return

        model_name, rpm, ai_target = self._glossary_model()

        try:
            old_dlg = self.dict_dialogs.get(title)
            if old_dlg is not None:
                try:
                    if old_dlg.isVisible():
                        old_dlg.raise_()
                        old_dlg.activateWindow()
                        return
                except RuntimeError:
                    pass

            cur_dict = dict(self.dictionaries_by_title.get(title, {}))
            opened_snapshot = dict(cur_dict)  # 창이 cur_dict를 직접 고칠 수 있어 따로 보관
            name = self.dictionary_names.get(title) or title
            # AI 용어집은 이 작품(용어집 키)에 속한 파일들만 분석한다 (목록의 첫 파일이 아니라)
            source_paths = [e['path'] for e in self.file_entries if e.get('key', '') == title]
            dialog = DictionaryDialog(self, name, cur_dict, model_name, rpm, ai_target=ai_target,
                                      source_paths=source_paths)
            dialog.setModal(False)
            dialog.setWindowModality(Qt.WindowModality.NonModal)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            self.dict_dialogs[title] = dialog

            def _on_accepted(dlg=dialog, t=title, opened=opened_snapshot, name=name):
                new_dict = dict(dlg.dictionary)

                def _apply(data):
                    if not isinstance(data.get('dictionary'), dict):
                        data['dictionary'] = {}
                    saved = data['dictionary'].get(t)
                    if isinstance(saved, dict):
                        # 창을 연 뒤 번역 중 자동 추가된 용어는 유지한다 (창에서 지운 용어는 opened에 있으므로 되살리지 않음)
                        for k, v in saved.items():
                            if k not in opened and k not in new_dict:
                                new_dict[k] = v
                    data['dictionary'][t] = new_dict

                try:
                    update_data(_apply)
                except OSError as e:
                    self.log_panel.add_log(f"용어집 저장 실패: {name} ({e})")
                    return
                self.dictionaries_by_title[t] = new_dict
                if t == self.file_key:
                    self.current_dictionary = new_dict
                self.settings_panel.update_dictionary_title_count(t, len(new_dict))
                self.log_panel.add_log(f"용어집 저장 완료: {name} ({len(new_dict)}개)")

            def _on_destroyed(t=title, dlg=dialog):
                if self.dict_dialogs.get(t) is dlg:
                    self.dict_dialogs.pop(t, None)

            dialog.accepted.connect(_on_accepted)
            dialog.destroyed.connect(_on_destroyed)
            dialog.show()
        except NameError:
            pass

    def load_settings(self):
        load_app_settings(
            self.settings_panel, self.model_panel,
            self.status_label.setText, self.log_panel.add_log
        )

    def save_settings(self):
        if not save_app_settings(self.settings_panel, self.model_panel, self.log_panel.add_log):
            QMessageBox.warning(self, '알림', '모델 설정을 확인하세요.')
            return False
        return True

    def save_preset(self):
        if not save_app_preset(self.settings_panel, self.model_panel, self.log_panel.add_log):
            QMessageBox.warning(self, '알림', '프리셋 이름과 최소 하나의 모델을 확인하세요.')

    def load_preset(self):
        load_app_preset(self.settings_panel, self.model_panel, self, self.log_panel.add_log)

    def start_translate(self):
        if self.is_trans and not self.is_stop:
            self.stop_trans()
            return
        elif self.is_trans and not self.is_stop_i:
            self.stop_trans_i()
            return

        if self._auto_glossary_running():
            # 번역 전 용어집 생성 중: 이 버튼은 '용어집 생성 중지'
            runner = self.auto_glossary_runner
            if runner.cancelled:
                self.log_panel.add_log('[용어집 자동 생성] 중지 처리 중입니다: 진행 중이던 요청이 끝나면 멈춥니다.')
            runner.cancel()
            return
        skip_auto_glossary, self._skip_auto_glossary_once = self._skip_auto_glossary_once, False
        # 종료하려다 취소했거나(다른 창에서 아니요·Windows 종료 취소) 남은 표시: 새 실행의 결과 알림을 막지 않게 끈다
        self._exiting = False

        if not self.file_path:
            QMessageBox.warning(self, '알림', 'TXT 또는 JSON 파일을 선택하세요.')
            return

        active_config = self.model_panel.get_active_model_config()
        if active_config is None:
            QMessageBox.warning(self, '알림', '번역에 사용할 모델을 추가하고 [선택]을 누르세요.')
            return
        model_configs = [active_config]  # '선택'(●)한 모델만 사용한다

        try:
            max_chars = int(self.settings_panel.chars_combo.currentText())
        except ValueError:
            QMessageBox.warning(self, '알림', '설정 값이 올바르지 않습니다.')
            return

        if not self.save_settings():
            return

        missing = trans_ai.config.prepare_target_keys([x.get('ai_target', 0) for x in model_configs])
        if missing:
            target = model_configs[0].get('ai_target', 0)
            self.settings_panel.setCurrentWidget(self.settings_panel.api_sub_tabs.parentWidget())
            self.settings_panel.focus_api_sub_tab(target)
            QMessageBox.warning(self, '알림', f'{missing} API 키가 설정되지 않았습니다.\n[API 설정] 탭에서 키를 입력하세요.')
            return

        if not skip_auto_glossary and self._start_auto_glossary():
            return   # 용어집을 다 만들면 _on_auto_glossary_finished가 번역을 이어서 시작한다

        model_names = ','.join(x['model'] for x in model_configs)
        rpms = tuple(x['rpm'] for x in model_configs)
        temperatures = tuple(x['temperature'] for x in model_configs)
        concurrencies = tuple(x['concurrency'] for x in model_configs)
        br_starts = tuple(x['br_start'] for x in model_configs)
        isno_xs = tuple(x['isno_x'] for x in model_configs)
        thinking_budgets = tuple(x.get('thinking_budget', '기본값') for x in model_configs)
        ai_targets = tuple(x.get('ai_target', 0) for x in model_configs)
        is_multi = len(self.file_entries) > 1
        if is_multi:
            if self.settings_panel.glossary_enabled:
                dict_data = {}
                for t, d in self.dictionaries_by_title.items():
                    merged = dict(self.global_dictionary)
                    merged.update(d)
                    dict_data[t] = merged
            else:
                dict_data = {}
            # 번역기는 title을 용어집 키로만 쓴다 (dicts_by_title 조회, 새 용어 저장 위치)
            target_arg = [{'path': e['path'], 'title': e.get('key', '')} for e in self.file_entries]
        else:
            if self.settings_panel.glossary_enabled:
                dict_data = dict(self.global_dictionary)
                dict_data.update(self.current_dictionary)
            else:
                dict_data = {}
            target_arg = self.file_path

        self.is_trans = True
        self.is_stop = False
        self.is_stop_i = False
        self._set_settings_locked(True)
        self.start_btn.setText('번역 중지')
        self.progress_bar.setValue(0)
        self.percent_label.setText('0%')

        self.log_panel.reset_time()
        self.log_panel.add_log('')
        self.log_panel.add_log('=' * 55)
        self.log_panel.add_log('번역 시작')

        for i, config in enumerate(model_configs, 1):
            t_name = TARGET_NAMES.get(config.get('ai_target', 0), 'AI')
            censor_state = "건너뜀" if config['isno_x'] else "적용"
            self.log_panel.add_log(
                f"모델 {i}: [{t_name}] {config['model']} / RPM {config['rpm']} / Temp {config['temperature']} / "
                f"동시 {config['concurrency']} / 분할시작 {config['br_start']} / 검열: {censor_state} / "
                f"추론: {config.get('thinking_budget', '기본값')}"
            )

        if is_multi:
            self.log_panel.add_log(f"다중 번역 대상: {len(self.file_entries)}개 파일")
        else:
            self.log_panel.add_log(f"작품명: {self.file_title}")
        self.log_panel.add_log(f"청크 글자수: {max_chars}")
        self.log_panel.add_log('용어집: ' + ('활성' if self.settings_panel.glossary_enabled else '비활성'))
        auto_terms = self.settings_panel.glossary_enabled and self.settings_panel.auto_new_terms_enabled
        self.log_panel.add_log('새 용어 자동 추가: ' + ('활성' if auto_terms else '비활성'))
        self.log_panel.add_log('번역 중에는 모델·매개변수·API 키·프리셋 불러오기가 잠깁니다.')
        self.log_panel.add_log('=' * 55)

        self.current_run_id = uuid.uuid4().hex[:10]
        if auto_terms:
            # 다중 번역은 파일별 용어집 키를 쓰므로 비워 둔다
            new_terms.register_session(self.current_run_id, '' if is_multi else self.file_key)

        thread_kwargs = {
            'session_id': self.current_run_id,
            'dicts': dict_data,
            'check': self.get_out,
            'check_i': self.get_out_i,
            'br_start': br_starts,
            'isno_x': isno_xs,
            'thinking_budget': thinking_budgets,
            # 단일 파일도 용어집과 같은 작품 키로 화 캐시를 공유한다 (다중은 항목별 title 이 그 키)
            'work_key': None if is_multi else self.file_key,
        }

        try:
            self.translate_thread = TranslateThread(
                target_arg,
                model_names,
                rpms,
                temperatures,
                concurrencies,
                max_chars,
                ai_target=ai_targets,
                **thread_kwargs
            )
            self.translate_thread.progress_changed.connect(self.update_progress)
            self.translate_thread.log_changed.connect(self.log_panel.add_log)
            self.translate_thread.chunk_changed.connect(self.log_panel.handle_chunk_event)
            self.translate_thread.finished_signal.connect(self.on_finished)
            self.translate_thread.start()
        except Exception as e:
            # 상태를 먼저 '번역 중'으로 바꿨으므로, 스레드를 못 띄우면 되돌려야 화면이 고착되지 않는다
            self.log_panel.add_log(f'번역 스레드 실행 실패: {e}')
            new_terms.unregister_session(self.current_run_id)
            self.translate_thread = None
            self.current_run_id = None
            self.is_trans = False
            self.is_stop = False
            self.is_stop_i = False
            self._set_settings_locked(False)
            self.start_btn.setEnabled(True)
            self.start_btn.setText('번역 시작')
            self.status_label.setText('번역 시작 실패')
            QMessageBox.critical(self, '번역 오류', f'번역을 시작하지 못했습니다.\n{e}')

    def stop_trans(self):
        if not self.is_trans:
            return
        self.is_stop = True
        events.emit("stop.req", what="translate")
        events.snapshot("stop.req")
        from system.trans_log import waiting_note
        note = waiting_note()
        self.log_panel.add_log('중지: 번역 중지 요청 중... 작업 종료 후 중지'
                               + (f' —{note}' if note else ''))
        self.start_btn.setText('중지 중... (다시 누를 시 강제 번역 종료)')

    def stop_trans_i(self):
        if not self.is_trans:
            return
        self.is_stop_i = True
        self.log_panel.add_log('중지: 번역 강제 중지 요청 중...')
        self.start_btn.setEnabled(False)
        self.start_btn.setText('중지 중...')
        run_id = self.current_run_id
        if run_id:
            threading.Thread(target=PlaygroundModel.force_stop_session, args=(run_id,), daemon=True).start()

    def get_out(self):
        return self.is_stop

    def get_out_i(self):
        return self.is_stop_i

    def update_progress(self, done, total, message):
        total = max(int(total), 1)
        done = min(int(done), total)
        percent = int(done * 100 / total)

        self.progress_bar.setValue(percent)
        self.percent_label.setText(f"{percent}%")
        self.status_label.setText(str(message))

    def _sync_api_widgets(self):
        """로테이션으로 바뀐 활성 키를 설정 화면에 반영한다.

        반영하지 않으면 다음 시작/닫기 때 save_app_settings가 화면의 옛 키로 인덱스를 되돌린다.
        """
        try:
            from ai import AiRoute
            trans_ai.persist_key_state()
            for target in self.settings_panel.api_edits:
                if not AiRoute.requires_key(target):
                    continue
                keys = trans_ai.get_keys(target)
                if not keys:
                    continue
                self.settings_panel.set_api_key(target, trans_ai.get_active_key(target))
                self.settings_panel.update_api_status_display(target, len(keys), trans_ai.get_active_index(target))
        except Exception as e:
            self.log_panel.add_log(f'API 키 표시 갱신 실패: {e}')

    def _refresh_dictionaries(self):
        """번역 중 자동 추가된 새 용어를 화면의 용어집 사본에 반영한다.

        반영하지 않으면 다음 번역/저장이 옛 사본으로 새 용어를 덮어쓴다.
        """
        try:
            self.load_dictionary_for_title()
        except Exception as e:
            self.log_panel.add_log(f'용어집 표시 갱신 실패: {e}')

    def on_finished(self, success, message, output_dir, status=None):
        if status is None:
            status = 'done' if success else 'error'
        self._sync_api_widgets()
        self.start_btn.setEnabled(True)
        self.start_btn.setText('번역 시작')
        self.is_trans = False
        self.is_stop = False
        self.is_stop_i = False
        self._set_settings_locked(False)
        run_id = self.current_run_id
        self.current_run_id = None
        if run_id:
            new_terms.unregister_session(run_id)
            threading.Thread(target=PlaygroundModel.close_session, args=(run_id,), daemon=True).start()
        self._refresh_dictionaries()

        if getattr(self, '_exiting', False):
            # 프로그램·Windows 종료 중: 알림 창이 뜨면 종료가 막힌다. 결과는 로그에만 남긴다
            self.log_panel.add_log(message)
            return

        if success:
            if status == 'partial':
                self.status_label.setText('번역 일부 미완료')
                self.log_panel.add_log('번역이 끝났지만 일부가 완료되지 않았습니다.')
                QMessageBox.warning(self, '번역 일부 미완료', message)
            else:
                self.progress_bar.setValue(100)
                self.percent_label.setText('100%')
                self.status_label.setText(message)
                self.log_panel.add_log('번역이 정상적으로 완료되었습니다.')
                QMessageBox.information(self, '번역 완료', message)

            if output_dir:
                try:
                    open_folder(output_dir)
                except Exception:
                    pass
        elif status == 'stopped':
            self.status_label.setText('번역 중지됨')
            self.log_panel.add_log(message)
            QMessageBox.information(self, '번역 중지', message)
        else:
            self.status_label.setText('번역 실패')
            self.log_panel.add_log(f"번역 실패: {message}")
            QMessageBox.critical(self, '번역 오류', message)

    def _refuse_close(self):
        QMessageBox.critical(
            self,
            '종료 거부',
            '현재 번역 작업 중 입니다.\n종료를 거부 합니다. 번역 중지 혹은 번역 완료 후 종료 해 주세요.'
        )

    def closeEvent(self, event):
        # X 버튼: QDialog.closeEvent가 reject()를 부르므로 정리는 reject()에서 한 번만 한다
        if self.is_trans:
            self._refuse_close()
            event.ignore()
            return
        if self._auto_glossary_running() and not self._confirm_stop_auto_glossary():
            event.ignore()
            return
        super().closeEvent(event)

    def _confirm_stop_auto_glossary(self):
        """용어집 자동 생성 중 창 닫기: '예'면 중지하고 닫는다. 창이 숨으면 진행·결과가 안 보이므로 묻는다.

        질문 창이 떠 있는 동안 생성이 끝날 수 있다: 그때 번역을 이어서 시작하지 않고 답을 기다린다."""
        self.begin_close_prompt()
        closing = False
        try:
            ans = QMessageBox.question(
                self, '용어집 자동 생성 중',
                '용어집 자동 생성이 진행 중입니다.\n중지하고 창을 닫을까요?\n'
                '(이미 끝난 작품의 용어집은 저장되어 있습니다. 아니요를 누르면 창이 열린 채로 계속합니다)',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            closing = ans == QMessageBox.StandardButton.Yes
        finally:
            self.end_close_prompt(closing)
        return closing

    def reject(self):
        # Esc 키는 closeEvent를 거치지 않고 reject()로 바로 온다 (Qt 6.3+)
        if self.is_trans:
            self._refuse_close()
            return
        if self._auto_glossary_running() and not self._confirm_stop_auto_glossary():
            return
        run_id = self.current_run_id
        self.current_run_id = None
        if run_id:
            threading.Thread(target=PlaygroundModel.close_session, args=(run_id,), daemon=True).start()
        threading.Thread(target=PlaygroundModel.close_session, args=('shared',), daemon=True).start()
        # 닫을 때는 경고 창 없이 저장한다 (모델이 없어도 API 키 등 나머지는 저장되고, 결과는 로그에 남는다)
        save_app_settings(self.settings_panel, self.model_panel, self.log_panel.add_log)
        super().reject()

    def stop_for_exit(self, timeout_ms=20000):
        """프로그램 종료 전: 진행 중인 번역을 강제 중지하고 스레드가 끝나기를 기다린다.

        스레드가 끝나야 새 용어 저장(term_collector.finish)과 청크 캐시 쓰기가 마무리된다.
        반환값: 제한 시간 안에 끝났으면 True.
        """
        if self._auto_glossary_running():
            runner = self.auto_glossary_runner
            self._exiting = True  # 종료 중에는 완료 알림 창을 띄우지 않는다
            runner.cancel()
            th = runner.extract_thread
            if th is not None:
                try:
                    th.wait(min(timeout_ms, 5000))
                except RuntimeError:
                    pass
        if not self.is_trans:
            return True
        self._exiting = True  # 종료 중에는 중지 알림 창을 띄우지 않는다 (on_finished)
        self.is_stop = True
        if not self.is_stop_i:
            self.stop_trans_i()
        thread = self.translate_thread
        if thread is None:
            return True
        return bool(thread.wait(timeout_ms))


def open_translate_dialog(parent, paths=None):
    """번역창은 메인창마다 하나만 띄운다. 이미 있으면 그 창을 앞으로 가져온다.

    창이 여러 개면 같은 파일을 동시에 번역해 캐시·용어집을 함께 쓰고 비용이 두 배로 나갈 수 있다.
    """
    dlg = getattr(parent, '_translate_dialog', None) if parent is not None else None
    if dlg is not None:
        try:
            dlg.isVisible()
        except RuntimeError:  # C++ 객체가 이미 삭제됨
            dlg = None

    if dlg is None:
        dlg = TranslateDialog(parent)
        if parent is not None:
            parent._translate_dialog = dlg
    elif dlg.is_trans:
        if paths:
            QMessageBox.information(
                dlg, '알림', '번역이 진행 중입니다.\n현재 번역이 끝나거나 중지한 뒤 다시 시도하세요.')
            paths = None
    elif not dlg.isVisible():
        dlg._sync_api_widgets()  # 창을 닫아 둔 사이 바뀐 키를 반영

    if paths:
        dlg.preselect_files(list(paths))
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    return dlg
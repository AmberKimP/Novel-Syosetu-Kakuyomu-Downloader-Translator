from app_state import state

import os

from PySide6.QtWidgets import QFileDialog, QMessageBox
import down.down as down
import UI.trans_view as trans_view
import system.data as data_iteam
from system.data import load_data, save_data, open_folder
from system.load_save import update_data
import main.setting as setting_ui
import main.update as update_ui
import main.thread_pyqt as thread_pyqt
from system.v import V
from system import trans_log

def _apply_censor_ollama(data):
    """검열 차단이 풀리지 않는 조각을 Ollama로 번역하는 설정."""
    trans_view.trans_ai.CENSOR_OLLAMA = bool(data.get("CENSOR_OLLAMA", False))
    trans_view.trans_ai.CENSOR_OLLAMA_MODEL = str(data.get("CENSOR_OLLAMA_MODEL", "") or "").strip() or "qwen3.5:9b"


def init_system_config():
    data = load_data()
    setting_ui.export_env_settings(data)

    trans_view.trans_ai.CUSTOM_AI_PROMPT = data.get("AI_PROMPT", "")
    down.downin.base_data.EXPORT_TEXT = data.get("RAW_TEXT", False)
    down.downin.base_data.USE_RUBY = data.get("USE_RUBY", False)
    down.downin.base_data.ORIGIN_NAME = data.get("origin_name", False)

    trans_view.trans_ai.USE_ADVANCED_CENSOR = data.get("CENSOR_ADVANCED", False)
    trans_view.trans_ai.CENSOR_SHUFFLE = data.get("CENSOR_SHUFFLE", True)
    trans_view.trans_ai.CENSOR_EXTRACT_MODE = data.get("CENSOR_MODE", "word")
    trans_view.trans_ai.CENSOR_PAPAGO = data.get("CENSOR_PAPAGO", False)
    _apply_censor_ollama(data)
    trans_view.trans_ai.MAX_RETRIES = int(data.get("MAX_RETRIES", 3))
    trans_view.trans_ai.MAX_SPLIT_DEPTH = int(data.get("MAX_SPLIT_DEPTH", 4))
    trans_view.trans_ai.ONE_MAX = bool(data.get("ONE_MAX", False))
    trans_log.set_max_lines(data.get("translate_log_max_lines", trans_log.DEFAULT_MAX_LINES))

    if data.get("src"):
        down.downin.base_data.OUTFOLDER = data["src"]
        state["minedown_setting_src"] = data["src"]
        trans_view.OUT = data["src"]

def check_app_version(parent_window):
    def mutate(data):
        if data.get("V", "") == V:
            return False
        data["V"] = V
        return True
    try:
        changed = update_data(mutate)
    except OSError as e:
        # 시작 중에는 저장 실패로 멈추지 않는다: 다음 실행 때 다시 저장한다
        print(f"버전 기록 저장 실패: {e}")
        changed = True
    if changed:
        update = update_ui.UpdateView(parent_window)
        update.show()

def handle_settings_dialog(parent_window):
    data = load_data()
    if data.get("theme"):
        data_iteam.THEME_NAME = data["theme"]
    if not data.get("src") and down.downin.base_data.OUTFOLDER:
        data["src"] = down.downin.base_data.OUTFOLDER

    dialog = setting_ui.PathSettingsDialog(data, parent_window)

    if dialog.exec():
        new_settings = dialog.get_data()
        data.update(new_settings)  # 아래 테마 비교용 (저장은 바뀐 키만 최신 데이터에 반영한다)
        setting_ui.export_env_settings(new_settings)

        selected_path = new_settings.get("src", "").strip()
        if selected_path:
            down.downin.base_data.OUTFOLDER = selected_path
            state["minedown_setting_src"] = selected_path
            trans_view.OUT = selected_path

        down.downin.base_data.EXPORT_TEXT = new_settings.get("RAW_TEXT", False)
        down.downin.base_data.USE_RUBY = new_settings.get("USE_RUBY", False)
        down.downin.base_data.ORIGIN_NAME = new_settings.get("origin_name", False)

        # 대화상자를 연 동안 다운로드 기록·자동 추가 용어 등이 저장됐을 수 있다:
        # 열 때 읽은 사본 전체가 아니라 설정 키만 최신 데이터에 반영한다 (리뷰 H4)
        try:
            update_data(lambda d: d.update(new_settings))
        except OSError as e:
            QMessageBox.warning(parent_window, "저장 실패",
                                f"설정을 파일에 저장하지 못했습니다. 이번 실행에만 적용됩니다.\n{e}")

        trans_view.trans_ai.CUSTOM_AI_PROMPT = new_settings.get("AI_PROMPT", "")
        trans_view.trans_ai.USE_ADVANCED_CENSOR = new_settings.get("CENSOR_ADVANCED", False)
        trans_view.trans_ai.CENSOR_SHUFFLE = new_settings.get("CENSOR_SHUFFLE", True)
        trans_view.trans_ai.CENSOR_EXTRACT_MODE = new_settings.get("CENSOR_MODE", "word")
        trans_view.trans_ai.CENSOR_PAPAGO = new_settings.get("CENSOR_PAPAGO", False)
        _apply_censor_ollama(new_settings)
        trans_view.trans_ai.MAX_RETRIES = int(new_settings.get("MAX_RETRIES", 3))
        trans_view.trans_ai.MAX_SPLIT_DEPTH = int(new_settings.get("MAX_SPLIT_DEPTH", 4))
        trans_view.trans_ai.ONE_MAX = bool(new_settings.get("ONE_MAX", False))
        trans_log.set_max_lines(new_settings.get("translate_log_max_lines", trans_log.DEFAULT_MAX_LINES))

        if data.get("theme") and data["theme"] != data_iteam.THEME_NAME:
            data_iteam.THEME_NAME = data["theme"]
            data_iteam.rest()

            parent_window.setUpdatesEnabled(False)
            parent_window.app.setStyleSheet(data_iteam.MINIMAL_DARK_THEME)
            parent_window.setUpdatesEnabled(True)

def convert_txt_to_epub_flow(parent_window, epub_btn):
    file_paths, _ = QFileDialog.getOpenFileNames(
        parent_window,
        "EPUB으로 변환할 TXT 파일 선택",
        down.downin.base_data.OUTFOLDER,
        "Text Files (*.txt)"
    )

    if not file_paths:
        return

    epub_btn.setEnabled(False)
    epub_btn.setText("변환 중...")

    def on_finished(success, message, output_dir):
        epub_btn.setEnabled(True)
        epub_btn.setText("EPUB 변환")
        if success:
            if output_dir:
                open_folder(output_dir)
        else:
            QMessageBox.critical(parent_window, "오류", f"EPUB 변환 도중 오류가 발생했습니다:\n{message}")

    thread = thread_pyqt.EpubConvertThread(file_paths)
    thread.finished_signal.connect(on_finished)
    thread.start()
    parent_window._active_epub_thread = thread
import os
import re
import webbrowser
from PySide6.QtWidgets import (
    QWidget, QFrame, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QSizePolicy, QMenu,
    QMessageBox, QApplication, QInputDialog
)
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction

import down.down as down
from app_state import state
from system.data import load_data, save_data, open_folder
from system.load_save import update_data
import main.thread_pyqt as thread_pyqt
from .dialogs import EditTitleDialog, EditTitleRawDialog, EditActDialog, DownloadDetailDialog
from .list_service import DONE_GROUP, group_names, add_group, set_group, auto_mark_done, remember_total
from UI import ui_codes
from site_web.down.down import PARTIAL_MARK

def find_downloaded_txt(title_text, raw_title, site_url=None, outfolder=None):
    """다운로드로 생성된 병합 txt 중 해당 작품의 가장 최근 파일 경로를 반환 (없으면 None)."""
    paths = find_downloaded_txts(title_text, raw_title, outfolder)
    return max(paths, key=os.path.getmtime) if paths else None


def find_downloaded_txts(title_text, raw_title, outfolder=None):
    """다운로드로 생성된 병합 txt 중 해당 작품의 파일 경로 전부 ('제목 _ 범위.txt')."""
    from site_web.down.utils import clean_raw_title
    outfolder = outfolder or state.get("minedown_setting_src", "./out/")
    if not os.path.isdir(outfolder):
        return []

    def sanitize(s):
        return re.sub(r'[\\/:*?"<>|]', '_', s).strip()

    prefixes = set()
    for t in (title_text, raw_title, clean_raw_title(raw_title or "")):
        t = (t or "").strip()
        if t:
            names = {sanitize(t)}
            try:
                names.add(sanitize(down.downin.base_data.sanitize_file_name(t)))
            except Exception:
                pass
            for n in names:
                prefixes.add(f"{n} _ ")
                prefixes.add(f"{n} {PARTIAL_MARK} _ ")   # 중간에 빠진 화가 있는 파일

    found = []
    for name in os.listdir(outfolder):
        full = os.path.join(outfolder, name)
        if not name.lower().endswith(".txt") or not os.path.isfile(full):
            continue
        if any(name.startswith(p) for p in prefixes):
            found.append(full)
    return found


def fallback_title(site_url):
    """제목을 못 가져왔을 때 쓸 임시 제목: 작품 코드, 모르면 주소."""
    try:
        from site_web.down.down import parse_site_info
        code, _site = parse_site_info(site_url)
        if code:
            return str(code)
    except Exception:
        pass
    return str(site_url).strip()


class AddressRowWidget(QWidget):
    status_updated = Signal()
    fetch_finished = Signal()
    group_changed = Signal()

    def __init__(self, site_url, title_text=None, parent=None, last="0", down_time="0", act_massage="", title_raw_text="", main_window=None,
                 group="", total="", total_time=""):
        super().__init__(parent)
        self.site_url = site_url
        self.group = group or ""
        self.total = str(total or "")
        self.total_time = str(total_time or "")
        self.completed = None            # 마지막 조회에서 본 완결 여부 (True/False/None)
        self.worker = None
        self._old_workers = []           # 아직 끝나지 않은 이전 조회 스레드 (참조를 놓으면 Qt가 앱을 종료시킨다)
        self._pending_check = False      # 조회 중에 다운로드가 끝나면: 지금 조회가 끝난 뒤 완결 확인 조회를 한 번 더
        self.main_window = main_window
        self.last = "0" if last == "" else last
        self.down_time = "0" if not down_time else down_time
        self.now = "-"
        self.time = ""
        self.act_massage = act_massage
        self.is_loading = False

        self.title_raw_text = title_raw_text
        self.is_empty = not site_url

        if self.is_empty:
            self.title_text = ""
        elif title_text:
            self.title_text = title_text
        else:
            try:
                self.title_text = (down.downin.CheckTitle(self.site_url) or "").strip()
            except Exception as e:
                print(f"제목 확인 실패 ({self.site_url}): {e}")
                self.title_text = ""
            if not self.title_text or self.title_text == "error":
                # 고정 문구를 쓰면 실패한 작품끼리 목록 키가 겹친다: 작품 코드(또는 주소)를 임시 제목으로
                self.title_text = fallback_title(self.site_url)

        self.init_ui()

    def init_ui(self):
        self.setProperty(ui_codes.LATE, True)
        self.main_frame = QFrame()
        self.main_frame.setObjectName("CardFrame")

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 2, 0, 2)
        main_layout.addWidget(self.main_frame)

        if self.is_empty:
            card_layout = QVBoxLayout(self.main_frame)
            card_layout.setContentsMargins(20, 24, 20, 24)
            card_layout.setSpacing(6)
            card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

            welcome_lbl = QLabel("처음 오셨나요?")
            welcome_lbl.setObjectName("title_lbl")
            welcome_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

            guide_lbl = QLabel("URL을 입력하여 직접 추가하시거나\n작품을 검색해서 추가하여 당신만의 목록을 만드세요!")
            guide_lbl.setObjectName("url_lbl")
            guide_lbl.setWordWrap(True)
            guide_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            guide_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            guide_lbl.setMinimumWidth(0)
            guide_lbl.setStyleSheet("""
                                    font-size: 13px;
                                    font-weight: 570;
                                    """)

            card_layout.addWidget(welcome_lbl)
            card_layout.addWidget(guide_lbl)
            return

        card_layout = QHBoxLayout(self.main_frame)
        card_layout.setContentsMargins(16, 12, 16, 12)
        card_layout.setSpacing(16)

        info_layout = QVBoxLayout()
        info_layout.setSpacing(4)
        info_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.title_lbl = QLabel(self.title_text)
        self.title_lbl.setObjectName("title_lbl")
        self.title_lbl.setMinimumWidth(50)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.MinimumExpanding, QSizePolicy.Policy.Preferred)

        sub_layout = QHBoxLayout()
        sub_layout.setSpacing(12)
        sub_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)

        self.new_and_now = QLabel("조회 중...")
        self.new_and_now.setObjectName("new_and_now")

        url_lbl = QLabel(self.site_url)
        url_lbl.setObjectName("url_lbl")
        url_lbl.setMinimumWidth(50)
        url_lbl.setSizePolicy(QSizePolicy.Policy.MinimumExpanding, QSizePolicy.Policy.Preferred)

        sub_layout.addWidget(self.new_and_now)
        sub_layout.addWidget(url_lbl)
        sub_layout.addStretch()

        info_layout.addWidget(self.title_lbl)
        info_layout.addLayout(sub_layout)

        button_layout = QHBoxLayout()
        button_layout.setSpacing(8)
        button_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.select_btn = QPushButton("다운로드")
        self.select_btn.setObjectName("secondaryBtn")
        self.select_btn.setFixedSize(95, 32)
        self.select_btn.clicked.connect(self.open_detail_dialog)

        self.trans_btn = QPushButton("번역")
        self.trans_btn.setObjectName("secondaryBtn")
        self.trans_btn.setFixedSize(65, 32)
        self.trans_btn.clicked.connect(self.open_translate_dialog)

        self.del_btn = QPushButton("삭제")
        self.del_btn.setFixedSize(65, 32)
        self.del_btn.setObjectName("del")
        self.del_btn.setToolTip("목록에서만 지웁니다 (받은 파일은 그대로 둡니다)")

        button_layout.addWidget(self.select_btn)
        button_layout.addWidget(self.trans_btn)
        button_layout.addWidget(self.del_btn)

        card_layout.addLayout(info_layout, stretch=1)
        card_layout.addLayout(button_layout)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.show_context_menu)
        self.start_async_fetch()

    @property
    def is_done_group(self):
        return self.group == DONE_GROUP

    def _refresh_label(self):
        time_display = f" - {self.time}" if self.time else ""
        done = " · 완료" if self.is_done_group else ""
        self.new_and_now.setText(f"{self.last} / {self.now} 화{time_display}{done}")

    def start_async_fetch(self):
        if self.is_empty:
            return
        if self.is_done_group:
            # 완료 그룹은 최신화를 확인하지 않고, 넣을 때 기록한 전체 화수를 보여 준다
            if self.total:
                self.is_loading = False
                self.now = self.total
                self.time = self.time or self.total_time
                self._refresh_label()
                return
            # 화수를 모르고 완료에 들어온 작품은 한 번만 조회해서 기록한다
        if self.is_loading:
            return  # 이미 조회 중: 결과가 곧 온다 (돌고 있는 스레드를 바꾸지 않는다)
        self._start_worker(False)

    def _start_worker(self, check_completed):
        self.is_loading = True
        self.new_and_now.setText("조회 중...")
        self._old_workers = [w for w in self._old_workers if w.isRunning()]
        if self.worker is not None:
            self._old_workers.append(self.worker)
        worker = thread_pyqt.FetchNewNumberWorker(self.site_url, True, check_completed)
        worker.finished.connect(lambda result, w=worker, c=check_completed: self._on_fetched(w, result, c))
        self.worker = worker
        worker.start()

    def _on_fetched(self, worker, result_text, check_completed):
        try:
            from shiboken6 import isValid
            if not isValid(self):
                return  # 조회 중에 삭제된 행
        except ImportError:
            pass
        if worker is not self.worker:
            return  # 이전 조회의 늦은 결과
        self.update_new_label(result_text, check_completed)
        if self._pending_check and not self.is_done_group:
            self._pending_check = False
            self._start_worker(True)

    def update_new_label(self, result_text, check_done=False):
        self.is_loading = False
        self.now = str(result_text[0])
        self.time = str(result_text[1]) if len(result_text) > 1 and result_text[1] else ""
        self.completed = result_text[2] if len(result_text) > 2 else None
        if self.now.isdigit() and not self.is_empty:
            try:
                if self.is_done_group and not self.total:
                    if remember_total(self.title_text, self.now, self.time):
                        self.total, self.total_time = self.now, self.time
                elif check_done and self.is_fully_downloaded_and_completed():
                    if auto_mark_done(self.title_text, self.now, self.time):
                        self.group = DONE_GROUP
                        self.total, self.total_time = self.now, self.time
                        self.group_changed.emit()
            except Exception as e:
                print(f"완료 그룹 기록 실패 ({self.title_text}): {e}")
        self._refresh_label()
        self.status_updated.emit()
        self.fetch_finished.emit()

    def is_fully_downloaded_and_completed(self):
        """사이트가 완결이라고 하고, 최신 화까지 다 받았다."""
        return (self.completed is True and self.last.isdigit() and self.now.isdigit()
                and int(self.now) > 0 and int(self.last) >= int(self.now))

    def check_done_after_download(self, start=None, prev_last=None):
        """다운로드가 끝나면 최신화/완결 여부를 새로 확인한다. 완결이고 끝까지 받았으면 완료 그룹으로 옮긴다.
        받은 범위가 앞서 받은 화와 이어지지 않으면(예: 처음인데 90~100화만) 끝까지 받은 것으로 보지 않는다."""
        if self.is_empty or self.is_done_group:
            return
        if start is not None:
            s, p = str(start), str(prev_last if prev_last is not None else "0")
            if s.isdigit() and p.isdigit() and int(s) > int(p) + 1:
                return
        if self.is_loading:
            self._pending_check = True
            return
        self._start_worker(True)

    def update_download_info(self, last, down_time):
        self.last = str(last)
        self.down_time = str(down_time)
        self._refresh_label()
        self.status_updated.emit()

    def set_download_state(self, state_text, enabled=True):
        self.select_btn.setText(state_text)
        self.select_btn.setEnabled(enabled)

    def get_remaining_episodes(self):
        if self.now.isdigit() and self.last.isdigit():
            return max(0, int(self.now) - int(self.last))
        return 0

    def show_context_menu(self, pos):
        menu = QMenu(self)

        edit_title_action = QAction("제목 수정", self)
        edit_title_original_action = QAction("제목 수정 (원본)", self)
        act_massege_action = QAction("작가의 말 트리거 수정", self)
        copy_action = QAction("URL 복사", self)
        visit_action = QAction("브라우저 열기", self)
        backup_action = QAction("백업 바로가기", self)
        delete_action = QAction("삭제", self)

        edit_title_action.triggered.connect(self.open_edit_title_dialog)
        edit_title_original_action.triggered.connect(self.open_edit_title_original_dialog)
        act_massege_action.triggered.connect(self.open_edit_act_massege_dialog)
        copy_action.triggered.connect(lambda: QApplication.clipboard().setText(self.site_url))
        visit_action.triggered.connect(self.open_browser)
        backup_action.triggered.connect(self.open_backup_folder)
        delete_action.triggered.connect(self.del_btn.click)

        menu.addAction(edit_title_action)
        menu.addAction(edit_title_original_action)
        if "https://kakuyomu.jp/" in self.site_url:
            menu.addAction(act_massege_action)
        menu.addSeparator()
        menu.addAction(copy_action)
        menu.addAction(visit_action)
        menu.addAction(backup_action)
        menu.addSeparator()
        self._add_group_menu(menu)
        menu.addSeparator()
        menu.addAction(delete_action)

        menu.exec(self.mapToGlobal(pos))

    def _add_group_menu(self, menu):
        group_menu = menu.addMenu(f"그룹: {self.group or '없음'}")
        none_action = group_menu.addAction("그룹 없음")
        none_action.setCheckable(True)
        none_action.setChecked(not self.group)
        none_action.triggered.connect(lambda: self.move_to_group(""))
        group_menu.addSeparator()
        for name in group_names(load_data()):
            act = group_menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(name == self.group)
            act.triggered.connect(lambda _=False, g=name: self.move_to_group(g))
        group_menu.addSeparator()
        new_action = group_menu.addAction("새 그룹 만들기...")
        new_action.triggered.connect(self.move_to_new_group)

    def move_to_new_group(self):
        name, ok = QInputDialog.getText(self, "새 그룹", "그룹 이름:")
        name = (name or "").strip()
        if not ok or not name:
            return
        if not add_group(name) and name not in group_names(load_data()):
            QMessageBox.warning(self, "알림", f"'{name}' 은(는) 그룹 이름으로 쓸 수 없습니다.")
            return
        self.move_to_group(name)

    def move_to_group(self, group):
        if group == self.group:
            return
        total = self.now if group == DONE_GROUP and self.now.isdigit() else None
        when = self.time if total else None
        if not set_group(self.title_text, group, total, when):
            return
        was_done = self.is_done_group
        self.group = group
        if total:
            self.total, self.total_time = total, when or ""
        if was_done and not self.is_done_group:
            self.start_async_fetch()  # 완료에서 빼면 다시 최신화를 확인한다
        else:
            self._refresh_label()
        self.group_changed.emit()

    def open_edit_title_dialog(self):
        dialog = EditTitleDialog(self.title_text, self)

        if dialog.exec():
            new_title = dialog.get_new_title()
            if not new_title or new_title == self.title_text:
                return

            old_title = self.title_text
            from glossary.glossary_key import work_key_from_url
            work_key = work_key_from_url(self.site_url)

            def mutate(data):
                if new_title in data.get("list", {}):
                    return "title_exists"   # 다른 작품의 기록을 덮지 않는다 (리뷰 H5)
                dictionary = data.get("dictionary", {})
                if isinstance(dictionary, dict) and old_title in dictionary and new_title in dictionary:
                    return "glossary_exists"

                if "list" in data and old_title in data["list"]:
                    data["list"][new_title] = data["list"].pop(old_title)

                if isinstance(dictionary, dict) and old_title in dictionary:
                    dictionary[new_title] = dictionary.pop(old_title)
                data["dictionary"] = dictionary

                # 작품 ID 용어집은 키가 그대로라 표시 이름만 바꾼다
                titles = data.get("dictionary_titles")
                if work_key and isinstance(titles, dict) and work_key in titles:
                    titles[work_key] = new_title
                return True

            # 충돌이면 저장하지 않고(False), 경고 창은 저장 잠금 밖에서 띄운다
            outcome = {}
            def run(data):
                outcome["r"] = mutate(data)
                return outcome["r"] is True
            try:
                update_data(run)
            except OSError as e:
                QMessageBox.warning(self, "저장 실패", f"제목을 바꾸지 못했습니다.\n{e}")
                return
            if outcome.get("r") == "title_exists":
                QMessageBox.warning(
                    self,
                    "알림",
                    f"'{new_title}' 작품이 이미 목록에 있습니다. 다른 제목을 입력해 주세요."
                )
                return
            if outcome.get("r") == "glossary_exists":
                QMessageBox.warning(
                    self,
                    "알림",
                    f"'{new_title}'의 용어집이 이미 존재합니다."
                )
                return

            self.title_text = new_title
            self.title_lbl.setText(new_title)

    def open_edit_title_original_dialog(self):
        data = load_data()
        if self.title_raw_text == "":
            base = down.downin.CheckTitle_Raw(self.site_url)
        else:
            base = data["list"][self.title_text].get("original_title", "")

        dialog = EditTitleRawDialog(base, self)

        if dialog.exec():
            new_title = dialog.get_new_title()
            if not new_title or new_title == base:
                return

            title = self.title_text

            def mutate(data):
                item = data.get("list", {}).get(title)
                if item is None:
                    return False
                item["original_title"] = new_title
            try:
                update_data(mutate)
            except OSError as e:
                QMessageBox.warning(self, "저장 실패", f"원제를 저장하지 못했습니다.\n{e}")
                return
            self.title_raw_text = new_title

    def open_edit_act_massege_dialog(self):
        dialog = EditActDialog(self.act_massage, self)

        if dialog.exec():
            new_massage = dialog.get_new_massage()
            title = self.title_text

            def mutate(data):
                item = data.get("list", {}).get(title)
                if item is None:
                    return False
                item["act_masseage"] = new_massage
            try:
                update_data(mutate)
            except OSError as e:
                QMessageBox.warning(self, "저장 실패", f"후기 문구를 저장하지 못했습니다.\n{e}")
                return
            self.act_massage = new_massage

    def open_browser(self):
        webbrowser.open(self.site_url)

    def open_detail_dialog(self):
        main_win = self.main_window if self.main_window else self.window()
        dialog = DownloadDetailDialog(
            self.site_url, self.title_text, self.last, self, self.now,
            self.act_massage, self, self.title_raw_text, main_win
        )
        dialog.show()

    def _raw_title_for_search(self):
        raw = (self.title_raw_text or "").strip()
        if not raw:
            raw = (load_data().get("list", {}).get(self.title_text, {}).get("original_title", "") or "").strip()
        return raw

    def open_translate_dialog(self):
        if self.is_empty:
            return
        path = find_downloaded_txt(self.title_text, self._raw_title_for_search(), self.site_url)
        if not path:
            folder = state.get("minedown_setting_src", "./out/")
            QMessageBox.information(
                self,
                "알림",
                f"다운로드된 번역 대상 파일을 찾지 못했습니다.\n먼저 '다운로드'를 진행해 주세요.\n검색 폴더: {folder}"
            )
            return
        # 예전에 받은 파일도 이 작품의 용어집을 쓰도록 작품 ID를 기록해 둔다
        try:
            from glossary.glossary_key import record_download
            record_download(path, self.site_url, self.title_text)
        except Exception:
            pass
        from UI import trans_view
        main_win = self.main_window if self.main_window else self.window()
        trans_view.open_translate_dialog(main_win, [path])

    def open_backup_folder(self):
        from site_web.down.utils import clean_raw_title
        raw_title = (self.title_raw_text or "").strip()
        if not raw_title:
            data = load_data()
            raw_title = (data.get("list", {}).get(self.title_text, {}).get("original_title", "") or "").strip()
        if not raw_title:
            try:
                raw_title = (down.downin.CheckTitle_Raw(self.site_url) or "").strip()
            except Exception:
                raw_title = ""
        if not raw_title:
            raw_title = self.title_text or ""

        r_book_title = clean_raw_title(raw_title)
        r_book_title = re.sub(r'[\\/:*?"<>|]', "_", r_book_title).strip()
        r_book_title = down.downin.base_data.sanitize_file_name(r_book_title)

        outfolder = state.get("minedown_setting_src", "./out/")
        backup_dir = os.path.join(outfolder, "list", r_book_title)
        if os.path.exists(backup_dir):
            open_folder(backup_dir)
        else:
            QMessageBox.information(
                self,
                "알림",
                f"백업 폴더가 아직 생성되지 않았습니다.\n경로: {backup_dir}"
            )

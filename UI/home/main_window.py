from collections import deque
from PySide6.QtWidgets import QMainWindow, QWidget, QVBoxLayout, QMessageBox, QApplication
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QIcon

from system.data import load_data
import main.thread_pyqt as thread_pyqt
import UI.trans_view as trans_view
import glossary.glossary_manager as glossary_manager
import qr.qr_view as qr_view
import recommend.recommend as recommend
from system.src import resource_path
import system.v as vsc

from .custom_widgets import SmoothScrollArea
from .row_widget import AddressRowWidget
from .ui_components import (
    HomeHeaderBar, SiteSearchBar, UrlInputBar,
    ListControlBar, DownloadBottomBar
)
from .download_manager import DownloadManager
from .list_service import (
    normalize_site_url, filter_and_sort_rows,
    save_novel_entry, delete_novel_entry,
    group_names, delete_group, DONE_GROUP, ALL_GROUPS, NO_GROUP
)
from .handlers import (
    init_system_config, check_app_version,
    handle_settings_dialog, convert_txt_to_epub_flow
)

class MainWindow(QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.row_widgets = []
        self.newly_added_widget = None

        self.setWindowTitle(f"MINE DOWNLOADER - {vsc.V}")
        self.resize(1000, 750)
        self.setMinimumSize(820, 600)
        self.setWindowIcon(QIcon(resource_path("main.ico")))

        self._setup_ui()
        self._setup_services()
        self._load_initial_data()

    def _setup_ui(self):
        main_widget = QWidget()
        self.setCentralWidget(main_widget)

        self.main_layout = QVBoxLayout(main_widget)
        self.main_layout.setContentsMargins(24, 22, 24, 24)
        self.main_layout.setSpacing(12)

        self.header_bar = HomeHeaderBar(self)
        self.header_bar.reco_clicked.connect(lambda: recommend.NovelRecommendDialog(self).show())
        self.header_bar.gloss_clicked.connect(lambda: glossary_manager.GlossaryManagerDialog(self).show())
        self.header_bar.epub_clicked.connect(lambda: convert_txt_to_epub_flow(self, self.header_bar.epub_btn))
        self.header_bar.trans_clicked.connect(lambda: trans_view.open_translate_dialog(self))
        self.header_bar.qr_clicked.connect(lambda: qr_view.QRViewDialog(self).show())
        self.header_bar.batch_clicked.connect(self.open_batch_dialog)
        self.header_bar.setting_clicked.connect(lambda: handle_settings_dialog(self))
        self.main_layout.addWidget(self.header_bar)

        self.site_search_bar = SiteSearchBar(self, self)
        self.main_layout.addWidget(self.site_search_bar)

        self.url_bar = UrlInputBar(self)
        self.url_bar.submitted.connect(self.add_address_row)
        self.main_layout.addWidget(self.url_bar)

        self.control_bar = ListControlBar(self)
        self.control_bar.filter_changed.connect(self.apply_filter_and_sort)
        self.control_bar.sort_changed.connect(self.on_sort_changed)
        self.control_bar.refresh_clicked.connect(self.refresh_all_rows)
        self.control_bar.group_delete_clicked.connect(self.delete_selected_group)
        self.main_layout.addWidget(self.control_bar)

        self.scroll_area = SmoothScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.scroll_widget = QWidget()
        self.scroll_widget.setObjectName("tag_container")

        self.rows_layout = QVBoxLayout(self.scroll_widget)
        self.rows_layout.setContentsMargins(0, 4, 8, 8)
        self.rows_layout.setSpacing(8)
        self.rows_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.scroll_area.setWidget(self.scroll_widget)
        self.main_layout.addWidget(self.scroll_area, 1)

        self.bottom_bar = DownloadBottomBar(self)
        self.main_layout.addWidget(self.bottom_bar)
        self.bottom_bar.hide()

        self.main_address_edit = self.url_bar.address_edit
        self.add_btn = self.url_bar.add_btn
        self.search_edit = self.control_bar.search_edit
        self.sort_combo = self.control_bar.sort_combo
        self.refresh_btn = self.control_bar.refresh_btn
        self.filter_chk = self.control_bar.filter_chk
        self.epub_btn = self.header_bar.epub_btn

        self.is_first_massage = AddressRowWidget("")
        self.is_first_massage.hide()
        self.rows_layout.addWidget(self.is_first_massage)

    def _setup_services(self):
        self.download_manager = DownloadManager(self, self.bottom_bar)
        self.bottom_bar.stop_btn.clicked.connect(self.download_manager.cancel_current)
        self._title_worker = None   # 작품 추가 시 제목 조회 스레드
        self._pending_add_urls = deque()   # 제목 조회 중에 들어온 추가 주소 (차례대로 처리)
        self._closing = False

        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(lambda: self.refresh_btn.setEnabled(True))

        self.click_watcher = thread_pyqt.ClickWatcher()
        self.click_watcher.update_address.connect(self.main_address_edit.setText)
        self.click_watcher.add_address.connect(self.add_address_row)
        self.click_watcher.start()

    def _load_initial_data(self):
        init_system_config()
        self.load_widgets_from_json()
        check_app_version(self)

    def open_batch_dialog(self):
        from UI.trans_view.batch_dialog import BatchTranslateDialog
        dlg = getattr(self, '_batch_dialog', None)
        try:
            if dlg is not None and dlg.isVisible():
                dlg.reload()
                dlg.raise_()
                dlg.activateWindow()
                return
        except RuntimeError:  # 이미 삭제된 창
            pass
        self._batch_dialog = BatchTranslateDialog(self)
        self._batch_dialog.show()

    def add_download_task(self, task):
        self.download_manager.add_task(task)

    def check_all_fetched(self):
        if not self.row_widgets:
            return
        if not any(r.is_loading for r in self.row_widgets):
            self.refresh_timer.start(1000)

    def refresh_all_rows(self):
        if not self.row_widgets:
            return
        self.refresh_btn.setEnabled(False)
        self.refresh_timer.stop()
        for row in self.row_widgets:
            row.start_async_fetch()
        self.check_all_fetched()  # 완료 그룹만 있으면 조회할 것이 없다

    def on_sort_changed(self):
        self.newly_added_widget = None
        self.apply_filter_and_sort()

    def apply_filter_and_sort(self):
        query = self.search_edit.text().strip().lower()
        mode = self.sort_combo.currentIndex()
        only_rem = self.filter_chk.isChecked()

        visible_widgets = filter_and_sort_rows(
            self.row_widgets, query, mode, only_rem, self.newly_added_widget,
            group=self.control_bar.selected_group()
        )
        for row in visible_widgets:
            self.rows_layout.addWidget(row)

    def load_widgets_from_json(self):
        data = load_data()
        items = data.get("list", {})

        for title, item in items.items():
            row = AddressRowWidget(
                item.get("src", ""),
                title_text=title,
                parent=self,
                last=item.get("down", "0"),
                down_time=item.get("down_time", "0"),
                act_massage=item.get("act_masseage", ""),
                title_raw_text=item.get("original_title", ""),
                main_window=self,
                group=item.get("group", ""),
                total=item.get("total", ""),
                total_time=item.get("total_time", "")
            )
            row.del_btn.clicked.connect(lambda _, r=row: self.delete_row(r))
            row.status_updated.connect(self.apply_filter_and_sort)
            row.fetch_finished.connect(self.check_all_fetched)
            row.group_changed.connect(self.on_group_changed)

            self.rows_layout.addWidget(row)
            self.row_widgets.append(row)

        if not self.row_widgets:
            self.is_first_massage.show()
        else:
            self.is_first_massage.hide()

        self.reload_groups()
        self.apply_filter_and_sort()
        self.check_all_fetched()

    def reload_groups(self):
        self.control_bar.set_groups(group_names(load_data()), ALL_GROUPS, NO_GROUP, DONE_GROUP)

    def on_group_changed(self):
        # 새로고침 때 여러 작품이 한꺼번에 완료로 옮겨져도 목록 갱신은 한 번만 한다
        timer = getattr(self, "_group_timer", None)
        if timer is None:
            timer = self._group_timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(200)
            timer.timeout.connect(self._apply_group_change)
        timer.start()

    def _apply_group_change(self):
        self.reload_groups()
        self.apply_filter_and_sort()
        self.check_all_fetched()

    def delete_selected_group(self):
        name = self.control_bar.selected_group()
        if not name or name in (ALL_GROUPS, NO_GROUP, DONE_GROUP):
            return
        ans = QMessageBox.question(
            self, "그룹 삭제",
            f"'{name}' 그룹을 삭제할까요?\n그룹 안의 작품은 삭제되지 않고 '그룹 없음'으로 옮겨집니다.")
        if ans != QMessageBox.StandardButton.Yes:
            return
        if not delete_group(name):
            QMessageBox.warning(self, "저장 실패", f"'{name}' 그룹을 삭제하지 못했습니다.")
            return
        for row in self.row_widgets:
            if row.group == name:
                row.group = ""
        self.reload_groups()
        self.apply_filter_and_sort()

    def add_address_row(self):
        url = normalize_site_url(self.main_address_edit.text())
        if not url:
            return

        data = load_data()
        if any(item.get("src") == url for item in data.get("list", {}).values()):
            QMessageBox.warning(self, "알림", "이미 등록된 주소입니다.")
            self.main_address_edit.clear()
            return
        if self._title_worker is not None:
            # 앞 작품의 제목을 확인하는 중: 검색 창에서 추가한 주소는 끝난 뒤 차례대로 추가한다
            if url != self._title_worker.site_url and url not in self._pending_add_urls:
                self._pending_add_urls.append(url)
            return

        self.main_address_edit.setEnabled(False)
        self.add_btn.setEnabled(False)
        self.add_btn.setText("제목 확인 중…")

        # 제목 조회는 네트워크(하멜른은 브라우저 우회까지)라 워커에서 한다 (리뷰 H6)
        worker = thread_pyqt.TitleFetchThread(url)
        worker.title_ready.connect(self._on_title_fetched)
        self._title_worker = worker
        worker.start()

    def _on_title_fetched(self, url, title):
        worker, self._title_worker = self._title_worker, None
        if worker is not None:
            worker.wait()
        if self._closing:
            return  # 종료 중: 추가하지 않는다
        next_url = self._pending_add_urls.popleft() if self._pending_add_urls else None
        if normalize_site_url(self.main_address_edit.text()) == url:
            self.main_address_edit.clear()
        self.main_address_edit.setEnabled(True)
        self.add_btn.setEnabled(True)
        self.add_btn.setText("추가")

        from .row_widget import fallback_title
        title = title or fallback_title(url)
        # 같은 제목의 작품이 이미 있으면 '제목 (2)'로 저장된다
        try:
            title_text = save_novel_entry(title, url)
        except OSError as e:
            QMessageBox.warning(self, "저장 실패", f"작품을 목록에 저장하지 못했습니다.\n{e}")
            self._continue_pending_add(next_url)
            return

        row = AddressRowWidget(url, title_text=title_text, main_window=self)
        row.setParent(self)
        row.del_btn.clicked.connect(lambda _, r=row: self.delete_row(r))
        row.status_updated.connect(self.apply_filter_and_sort)
        row.fetch_finished.connect(self.check_all_fetched)
        row.group_changed.connect(self.on_group_changed)

        self.refresh_btn.setEnabled(False)
        self.refresh_timer.stop()

        self.row_widgets.insert(0, row)
        self.newly_added_widget = row
        self.is_first_massage.hide()

        if self.search_edit.text():
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
        # 새 작품은 그룹이 없으니 그룹 거르기를 풀어서 보이게 한다
        if self.control_bar.group_combo.currentIndex() > 0:
            self.control_bar.group_combo.blockSignals(True)
            self.control_bar.group_combo.setCurrentIndex(0)
            self.control_bar.group_combo.blockSignals(False)
            self.control_bar._update_del_btn()

        self.apply_filter_and_sort()
        self.scroll_area.target_scroll_value = 0
        self.scroll_area.verticalScrollBar().setValue(0)

        self._continue_pending_add(next_url)
        QMessageBox.information(self, "완료", "주소가 성공적으로 추가되었습니다.")

    def _continue_pending_add(self, next_url):
        if next_url:
            self.main_address_edit.setText(next_url)
            QTimer.singleShot(0, self.add_address_row)

    def delete_row(self, row_widget):
        answer = QMessageBox.question(
            self, "목록에서 삭제",
            f"'{row_widget.title_text}' 을(를) 목록에서 지울까요?\n\n이미 받은 파일은 지우지 않습니다.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not delete_novel_entry(row_widget.title_text):
            QMessageBox.warning(self, "저장 실패", "작품을 목록에서 삭제하지 못했습니다.")
            return
        if self.newly_added_widget == row_widget:
            self.newly_added_widget = None
        self.download_manager.remove_tasks_by_widget(row_widget)

        if row_widget in self.row_widgets:
            self.row_widgets.remove(row_widget)

        if not self.row_widgets:
            self.is_first_massage.show()

        row_widget.deleteLater()
        self.check_all_fetched()

    def closeEvent(self, event):
        if not self._confirm_stop_translation():
            event.ignore()
            return
        if not self._confirm_stop_download():
            event.ignore()
            return
        self._closing = True
        self._pending_add_urls.clear()
        # 아직 끝나지 않은 스레드가 있을 때 지금 끝내면 Qt 가 비정상 종료한다
        # ("QThread: Destroyed while thread is still running"): 창만 숨기고, 다 끝나면 종료한다
        running = self._running_threads()
        if running:
            event.ignore()
            self.hide()
            self._exit_waiting = set(running)
            names = [self._thread_name(t) for t in running]
            from system import debug_log, events
            debug_log.get_logger().warning("창 숨김: 스레드 %d개(%s) 끝나기를 기다림", len(names), ", ".join(names))
            events.emit("exit.wait", threads=names)
            events.snapshot("exit.wait")
            for t in running:
                t.finished.connect(lambda t=t: self._on_exit_thread_finished(t), Qt.ConnectionType.QueuedConnection)
            # isRunning() 확인과 connect 사이에 끝난 스레드는 finished 를 놓친다: 주기적으로도 확인한다
            self._exit_poll = QTimer(self)
            self._exit_poll.setInterval(200)
            self._exit_poll.timeout.connect(self._poll_exit_threads)
            self._exit_poll.start()
            return
        super().closeEvent(event)
        self._shutdown_app()

    def on_os_session_end(self, manager=None):
        """Windows 종료·로그오프 요청(QGuiApplication.commitDataRequest). 종료를 막지는 않는다.

        로그를 남겨 다음에 '앱 충돌'과 'PC 종료로 끊김'을 가릴 수 있게 하고, 번역 중이면 강제 중지해
        새 용어 저장과 청크 캐시 쓰기를 마무리한다. Windows가 오래 기다려 주지 않으므로 짧게만 기다린다."""
        from system import debug_log
        log = debug_log.get_logger()
        dlg = getattr(self, '_translate_dialog', None)
        try:
            busy = dlg is not None and (dlg.is_trans or dlg._auto_glossary_running())
        except RuntimeError:   # 번역창 C++ 객체가 이미 없다
            dlg, busy = None, False
        log.warning("=== Windows 종료/로그오프 요청 받음 (번역 중=%s) ===", busy)
        if busy:
            try:
                done = dlg.stop_for_exit(timeout_ms=3000)
                log.warning("Windows 종료로 번역 중지: %s", "정리 완료" if done else "3초 안에 끝나지 않음 (진행 중이던 청크는 저장되지 않을 수 있음)")
            except Exception:
                log.exception("Windows 종료 중 번역 중지 실패")
        debug_log.flush_all()

    def _poll_exit_threads(self):
        for t in list(getattr(self, "_exit_waiting", set())):
            try:
                done = not t.isRunning()
            except RuntimeError:   # C++ 객체가 이미 없다
                done = True
            if done:
                self._on_exit_thread_finished(t)

    def _on_exit_thread_finished(self, thread):
        waiting = getattr(self, "_exit_waiting", set())
        if thread not in waiting:
            return   # 신호와 주기 확인이 둘 다 알려 온 경우
        waiting.discard(thread)
        try:
            thread.wait()   # finished 직후: 곧 끝난다
        except RuntimeError:
            pass
        from system import debug_log
        debug_log.get_logger().info("종료 대기 스레드 끝남: %s (남은 %d개)", self._thread_name(thread), len(waiting))
        if not waiting and not getattr(self, "_shut_down", False):
            self._shutdown_app()

    def _shutdown_app(self):
        self._shut_down = True
        poll = getattr(self, "_exit_poll", None)
        if poll is not None:
            poll.stop()
        thread_pyqt.STOP_CLICK = True
        self.click_watcher.stop()
        try:
            from ai.models.playground import PlaygroundModel
            PlaygroundModel.force_stop_all()
        except Exception:
            pass
        QApplication.quit()

    @staticmethod
    def _thread_name(thread):
        try:
            return thread.objectName() or type(thread).__name__
        except RuntimeError:
            return "?"

    def _running_threads(self):
        """종료 전에 끝나야 하는 스레드 중 아직 도는 것 (다운로드, 제목 조회, 번역, AI 용어집 추출)."""
        threads = [self._title_worker, getattr(self.download_manager, "current_thread", None)]
        threads += list(thread_pyqt._running_glossary_threads)
        dlg = getattr(self, "_translate_dialog", None)
        try:
            threads.append(getattr(dlg, "translate_thread", None) if dlg is not None else None)
        except RuntimeError:
            pass
        out = []
        for t in threads:
            try:
                if t is not None and t.isRunning():
                    out.append(t)
            except (RuntimeError, AttributeError):
                pass
        return out

    def _confirm_stop_download(self):
        """다운로드 중이면 종료 여부를 묻고, 종료하면 다운로드를 중지하고 스레드가 끝나기를 기다린다 (리뷰 H7)."""
        if not self.download_manager.is_busy():
            return True
        ans = QMessageBox.question(
            self, '종료 확인',
            '다운로드가 진행 중입니다.\n다운로드를 중지하고 프로그램을 종료할까요?\n'
            '(이미 받은 화는 백업에 남아, 다시 받을 때 빠르게 이어집니다)',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return False
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.download_manager.shutdown()
        finally:
            QApplication.restoreOverrideCursor()
        return True

    def _confirm_stop_translation(self):
        """번역 중이면 종료 여부를 묻고, 종료하면 번역 스레드가 정리될 때까지 기다린다."""
        dlg = getattr(self, '_translate_dialog', None)
        try:
            translating = dlg is not None and dlg.is_trans
            auto_glossary = dlg is not None and not translating and dlg._auto_glossary_running()
        except RuntimeError:
            translating = auto_glossary = False
        if auto_glossary:
            # 질문 중에 생성이 끝나도 번역창이 번역을 이어서 시작하지 않게 한다 (답에 따라 정한다)
            dlg.begin_close_prompt()
            closing = False
            try:
                ans = QMessageBox.question(
                    self, '종료 확인',
                    '용어집 자동 생성이 진행 중입니다.\n중지하고 프로그램을 종료할까요?\n'
                    '(이미 끝난 작품의 용어집은 저장되어 있습니다)',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                closing = ans == QMessageBox.StandardButton.Yes
            finally:
                try:
                    dlg.end_close_prompt(closing)
                except RuntimeError:   # 번역창 C++ 객체가 이미 없다
                    pass
            if not closing:
                return False
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                dlg.stop_for_exit()
            finally:
                QApplication.restoreOverrideCursor()
            return True
        if not translating:
            return True

        ans = QMessageBox.question(
            self, '종료 확인',
            '번역이 진행 중입니다.\n번역을 중지하고 프로그램을 종료할까요?\n'
            '(완료된 청크는 저장되어, 다시 실행하면 이어서 번역합니다)',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return False

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            # 제한 시간 안에 끝나지 않으면 closeEvent 가 창을 숨기고 스레드가 끝날 때까지 기다린다
            # (_running_threads 에 번역 스레드가 들어 있다)
            if not dlg.stop_for_exit():
                print("번역 스레드가 아직 끝나지 않아 끝날 때까지 기다린 뒤 종료합니다")
        finally:
            QApplication.restoreOverrideCursor()
        return True

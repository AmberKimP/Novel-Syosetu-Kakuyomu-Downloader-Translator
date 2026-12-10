import re
from collections import deque
from datetime import datetime
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox
from system.load_save import update_data
import main.thread_pyqt as thread_pyqt
from .custom_widgets import ThreadProgressBridge

def _to_int(value, default):
    s = str(value if value is not None else "").strip()
    return int(s) if s.isdigit() else default


def _is_alive(widget):
    """Qt 위젯의 C++ 객체가 아직 살아 있는지. Qt 객체가 아니면 True."""
    try:
        from shiboken6 import isValid
    except ImportError:
        return True
    try:
        return isValid(widget)
    except Exception:
        return True


class DownloadManager:
    def __init__(self, window, bottom_bar):
        self.window = window
        self.bottom_bar = bottom_bar
        self.queue = deque()
        self.current_task = None
        self.current_thread = None
        self.progress_bridge = None

    def add_task(self, task):
        row_widget = task.get("row_widget")
        if row_widget:
            row_widget.set_download_state("대기", False)
        self.queue.append(task)
        self.update_ui()
        if self.current_task is None:
            self.process_next()

    def process_next(self):
        if not self.queue:
            self.current_task = None
            self.bottom_bar.hide()
            return

        self.current_task = self.queue.popleft()
        task = self.current_task

        site_url = task["site_url"]
        start = task["start"]
        end = task["end"]
        title_text = task["title_text"]
        act_massage = task["act_massage"]
        row_widget = task["row_widget"]
        raw_title = task["raw_title"]

        if row_widget is not None and not _is_alive(row_widget):
            task["row_widget"] = row_widget = None
        if row_widget:
            row_widget.set_download_state("다운 중...", False)

        self.bottom_bar.set_task_info(title_text, start, end)
        self.bottom_bar.show()
        self.update_ui()

        self.progress_bridge = ThreadProgressBridge()
        self.progress_bridge.progress_updated.connect(self.on_progress)
        task["_bridge"] = self.progress_bridge

        self.current_thread = thread_pyqt.DownloadThread(
            site_url, start, end, self.progress_bridge, title_text, act_massage, raw_title
        )
        self.current_thread.finished_signal.connect(
            lambda success, err_msg, result=None: self.on_finished(success, err_msg, task, result)
        )
        self.current_thread.start()

    def on_progress(self, text):
        match = re.search(r"(\d+(\.\d+)?)%", text)
        val = int(float(match.group(1))) if match else None
        self.bottom_bar.update_progress(text, val)

    def on_finished(self, success, err_msg, task, result=None):
        start = task["start"]
        end = task["end"]
        title_text = task["title_text"]
        row_widget = task["row_widget"]

        try:
            # 다운로드 중에 행이 삭제됐으면 C++ 객체가 없다: 건드리지 않는다 (리뷰 H3)
            if row_widget is not None and not _is_alive(row_widget):
                row_widget = None
            if row_widget:
                row_widget.set_download_state("다운로드", True)

            if success:
                result = result or {}
                failed = list(result.get("failed") or [])
                # 'down' 은 start 부터 끊김 없이 받은 마지막 화만 기록한다 (빠진 화 뒤는 다시 받아야 한다)
                last = result.get("last")
                if last is None:
                    nums = [int(v) for v in [start, end] if str(v).isdigit()]
                    last = max(nums) if nums else None
                s = _to_int(start, None)
                if last is not None and s is not None and last < s:
                    last = None  # 첫 화부터 빠짐: 기록할 것이 없다
                now_time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                saved = last is None
                if last is not None:
                    # 받는 동안 제목을 바꿨을 수 있다: 지금 제목으로 찾고, 없으면 주소로 찾는다
                    if row_widget:
                        title_text = getattr(row_widget, "title_text", title_text) or title_text
                    site_url = task.get("site_url", "")
                    found = {}

                    def mutate(data):
                        lst = data.get("list", {})
                        key = title_text if title_text in lst else None
                        if key is None and site_url:
                            key = next((k for k, v in lst.items()
                                        if isinstance(v, dict) and v.get("src") == site_url), None)
                        if key is None:
                            return False
                        item = lst[key]
                        found["key"] = key
                        # 앞서 더 많이 받아 둔 기록은 줄이지 않는다 (다시 받다가 한 화가 빠져도 그대로)
                        if last > _to_int(item.get("down"), 0):
                            item["down"] = str(last)
                        item["down_time"] = now_time_str
                    try:
                        saved = update_data(mutate) is not False
                        title_text = found.get("key", title_text)
                        if not saved:
                            print(f"[{title_text}] 목록에 작품이 없어 받은 화 기록을 남기지 않았습니다")
                    except OSError as e:
                        self.show_message("기록 저장 실패",
                                          f"[{title_text}] 다운로드는 끝났지만 받은 화 기록을 저장하지 못했습니다.\n{e}")

                if saved and row_widget and last is not None:
                    prev_last = getattr(row_widget, "last", None)
                    row_widget.update_download_info(max(last, _to_int(prev_last, 0)), now_time_str)
                    # 완결 작품을 끝까지 받았으면 완료 그룹으로 옮긴다 (완결 여부는 새로 조회)
                    # 받다가 빠진 화가 있으면 끝까지 받은 것이 아니므로 옮기지 않는다.
                    # (목차에 없는 화 — 삭제된 화 등 — 는 막지 않는다)
                    if not failed:
                        try:
                            row_widget.check_done_after_download(start, prev_last)
                        except Exception as e:
                            print(f"완료 확인 실패 ({title_text}): {e}")

                if saved and last is not None:
                    # 작품 고유 ID로 몇 화까지 받았는지 남긴다 (배치 번역 창이 읽는다)
                    try:
                        from system import progress
                        progress.record_download(task.get("site_url", ""), title_text, last, now_time_str)
                    except Exception:
                        pass

                if failed:
                    self.notify_partial_failure(title_text, result)
                elif result.get("missing"):
                    print(f"[{title_text}] 목차에 없는 화: {result['missing']}")
            elif (result or {}).get("cancelled"):
                print(f"[{title_text}] 다운로드 중지")
            else:
                QMessageBox.critical(self.window, "오류", f"[{title_text}] 다운로드 실패:\n{err_msg}")
        finally:
            # 이 작업의 진행률 연결을 끊는다: 중지 뒤 늦게 끝난 화가 다음 작품의 진행 바를 건드리지 않게
            bridge = task.get("_bridge")
            if bridge is not None:
                try:
                    bridge.progress_updated.disconnect(self.on_progress)
                except Exception:
                    pass
            # 기록 저장이 실패해도 대기열이 멈추지 않게 한다.
            self.current_task = None
            self.process_next()

    @staticmethod
    def partial_failure_text(title_text, result):
        from site_web.down.down import _failure_message
        failed = result.get("failed") or []
        ok = result.get("ok") or []
        last, start = result.get("last"), result.get("start")
        if last is not None and (start is None or last >= start):
            note = f"받은 화 기록은 {last}화까지로 남겼습니다."
        else:
            note = "첫 화부터 빠져서 받은 화 기록은 바꾸지 않았습니다."
        head = (f"[{title_text}] {len(ok)}화를 받았고 {len(failed)}화를 받지 못했습니다.\n"
                f"{note} 빠진 화는 다시 받아 주세요.")
        text = _failure_message(head, failed, result.get("errors"))
        missing = result.get("missing") or []
        if missing:
            from site_web.down.base import format_episode_ranges
            text += f"\n\n목차에 없는 화(삭제 등): {format_episode_ranges(missing)}"
        return text

    def notify_partial_failure(self, title_text, result):
        """일부 화가 빠졌음을 알린다."""
        self.show_message("일부 화 다운로드 실패", self.partial_failure_text(title_text, result))

    def show_message(self, title, text):
        """경고를 띄운다. 대기열을 막지 않도록 모달이 아닌 창으로."""
        box = QMessageBox(QMessageBox.Warning, title, text, QMessageBox.Ok, self.window)
        box.setModal(False)
        box.setAttribute(Qt.WA_DeleteOnClose)
        box.show()

    def is_busy(self):
        return self.current_task is not None

    def cancel_current(self):
        """지금 받는 작품을 중지한다. 대기 중인 작품은 이어서 받는다."""
        thread = self.current_thread
        if self.current_task is not None and thread is not None and hasattr(thread, "cancel"):
            thread.cancel()
            self.bottom_bar.set_stopping()
            return True
        return False

    def shutdown(self, timeout_ms=5000):
        """앱 종료: 대기열을 비우고 지금 받는 작품을 중지한 뒤 스레드가 끝나기를 기다린다.
        끝났으면 True."""
        self.queue.clear()
        self.cancel_current()
        thread = self.current_thread
        if thread is not None and hasattr(thread, "wait"):
            return bool(thread.wait(timeout_ms))
        return True

    def remove_tasks_by_widget(self, row_widget):
        self.queue = deque([t for t in self.queue if t.get("row_widget") != row_widget])
        self.update_ui()

    def update_ui(self):
        queue_count = len(self.queue)
        self.bottom_bar.update_queue_count(queue_count)
        if queue_count > 0 or self.current_task is not None:
            self.bottom_bar.show()
        else:
            self.bottom_bar.hide()
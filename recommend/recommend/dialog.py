import inspect
import threading
import uuid
from ai.models.playground import PlaygroundModel
from typing import Dict, Any, List

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QVBoxLayout, QSplitter, QMessageBox
from ai import AiRoute
from main.thread_pyqt import RecommendWorker
from system.data import load_data
from .control_panel import RecommendControlPanel
from .exclude_panel import RecommendExcludedPanel
from . import workspace_panel


class NovelRecommendDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("AI 추천")
        self.resize(1180, 720)
        self.setMinimumSize(1150, 720)
        self.setWindowFlags(self.windowFlags() | Qt.WindowMaximizeButtonHint)

        self.recommend_worker = None
        self.current_session_id = None
        self.cancel_requested = False
        self.current_condition = ""
        self.conversation_history: List[Dict[str, str]] = []
        self.run_settings: Dict[str, Any] = {}   # 이번 추천의 AI 설정: 결과 탭의 '더 보기'에 같이 넘긴다
        self.more_target_tab = None              # '더 보기' 를 실행 중인 결과 탭
        self.init_ui()

    def set_value_detail_ui(ui):
        workspace_panel.cd.detail_ui = ui

    def init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(0)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setHandleWidth(8)

        self.control_panel = RecommendControlPanel(self)
        self.workspace_panel = workspace_panel.RecommendWorkspacePanel(self)
        self.exclude_panel = RecommendExcludedPanel(self)
        self.exclude_panel.hide()

        self.control_panel.start_requested.connect(self.on_start_recommendation)
        self.control_panel.stop_requested.connect(self.on_stop_recommendation)
        self.control_panel.log_requested.connect(self.workspace_panel.append_info_card)

        self.workspace_panel.toggle_exclude_requested.connect(self.toggle_exclude_panel)
        self.workspace_panel.more_requested.connect(self.on_more_requested)
        self.exclude_panel.excluded_changed.connect(self.workspace_panel.set_exclude_count)

        self.splitter.addWidget(self.control_panel)
        self.splitter.addWidget(self.workspace_panel)
        self.splitter.addWidget(self.exclude_panel)

        self.splitter.setSizes([380, 800, 0])
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)

        root.addWidget(self.splitter)

        data = load_data()
        excluded = data.get("recommend_excluded", {})
        if isinstance(excluded, dict):
            self.workspace_panel.set_exclude_count(len(excluded))

    def is_cancel_requested(self) -> bool:
        return self.cancel_requested

    def toggle_exclude_panel(self):
        if self.exclude_panel.isVisible():
            self.exclude_panel.hide()
            self.splitter.setSizes([380, 800, 0])
        else:
            self.exclude_panel.refresh_list()
            self.exclude_panel.show()
            self.splitter.setSizes([320, 560, 300])

    def on_work_excluded(self, url: str, title_ja: str, title_ko: str = ""):
        self.exclude_panel.add_excluded(url, title_ja, title_ko)
        self.workspace_panel.update_result_tab_count()

    def on_start_recommendation(
        self,
        api_key: str,
        model: str,
        condition: str,
        top_k: int,
        user_data: dict,
        ai_target: int
    ):
        if self.recommend_worker and self.recommend_worker.isRunning():
            QMessageBox.warning(self, "알림", "추천 작업이 진행 중입니다.")
            return

        target_name = AiRoute.get_target_name(ai_target)
        next_session_num = self.workspace_panel.get_next_session_number()

        self.cancel_requested = False
        self.current_condition = condition
        self.more_target_tab = None
        self.run_settings = {"api_key": api_key, "model": model, "top_k": top_k, "ai_target": ai_target}
        self.control_panel.set_running(True)
        self.workspace_panel.set_status(f"[{target_name}] AI 분석 중...")
        self.workspace_panel.focus_log_tab()

        self.workspace_panel.append_ai_speech_card(f"<center><b>추천 세션 #{next_session_num} 시작</b></center>")
        self.workspace_panel.append_info_card(
            f"추천 세션 #{next_session_num} 가동: [{target_name}] 모델 {model}, 상위 {top_k}작품 선별, 기존 목록 {len(user_data['list'])}개 참조"
        )

        self.current_session_id = f"rec_{uuid.uuid4().hex[:8]}"
        worker_kwargs = {
            "session_id": self.current_session_id,
            "api_key": api_key,
            "model": model,
            "condition": condition,
            "top_k": top_k,
            "user_data": user_data,
            "ai_target": ai_target,
        }
        try:
            sig = inspect.signature(RecommendWorker.__init__)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "check" in params or has_var_kw:
                worker_kwargs["check"] = self.is_cancel_requested
            if "conversation_history" in params or has_var_kw:
                worker_kwargs["conversation_history"] = list(self.conversation_history)
            if "session_id" not in params and not has_var_kw:
                worker_kwargs.pop("session_id", None)
        except Exception:
            pass

        self.recommend_worker = RecommendWorker(**worker_kwargs)

        self.recommend_worker.log_signal.connect(self.on_worker_log)
        self.recommend_worker.finished_signal.connect(self.on_recommendation_finished)
        self.recommend_worker.error_signal.connect(self.on_recommendation_failed)
        self.recommend_worker.finished.connect(self.on_worker_thread_finished)
        self.recommend_worker.start()

    def on_more_requested(self, session_tab):
        """결과 탭의 '더 보기': 그 추천에서 남은 후보 중 다음 순위 작품을 고른다."""
        if self.recommend_worker and self.recommend_worker.isRunning():
            QMessageBox.warning(self, "알림", "추천 작업이 진행 중입니다.")
            return
        settings = session_tab.run_settings
        top_k = session_tab.more_count()
        target_name = AiRoute.get_target_name(settings.get("ai_target"))

        self.cancel_requested = False
        self.more_target_tab = session_tab
        session_tab.set_more_busy(True)
        self.control_panel.set_running(True)
        self.workspace_panel.set_status(f"[{target_name}] 다음 순위 선별 중...")
        self.workspace_panel.append_info_card(
            f"세션 #{session_tab.session_number} 추가 추천: {session_tab.shown_count + 1}위부터 {top_k}작품 "
            f"(남은 후보 {session_tab.remaining_candidates()}작품)"
        )

        self.current_session_id = f"rec_{uuid.uuid4().hex[:8]}"
        self.recommend_worker = RecommendWorker(
            api_key=settings.get("api_key", ""),
            model=settings.get("model", ""),
            condition="",
            top_k=top_k,
            user_data={"list": {}},
            ai_target=settings.get("ai_target"),
            session_id=self.current_session_id,
            check=self.is_cancel_requested,
            more_context=session_tab.more_context,
        )
        self.recommend_worker.log_signal.connect(self.on_worker_log)
        self.recommend_worker.finished_signal.connect(self.on_recommendation_finished)
        self.recommend_worker.error_signal.connect(self.on_recommendation_failed)
        self.recommend_worker.finished.connect(self.on_worker_thread_finished)
        self.recommend_worker.start()

    def _more_tab_alive(self):
        tab = self.more_target_tab
        return tab if tab is not None and tab in self.workspace_panel.session_tabs else None

    def _on_more_finished(self, result: Dict[str, Any]):
        tab = self._more_tab_alive()
        works = result.get("recommended_works", []) if isinstance(result, dict) else []
        if tab is None:   # 기다리는 동안 탭을 닫았다
            self.workspace_panel.set_status("대기 중")
            return
        tab.append_works(works, result.get("curator_note", "") if works else "", result.get("more_context"))
        if works:
            degraded = " (일부 단계 AI 없이 처리)" if result.get("degraded_steps") else ""
            self.workspace_panel.set_status(f"{len(works)}작품 추가 완료{degraded}")
            idx = self.workspace_panel.tab_widget.indexOf(tab)
            if idx >= 0:
                self.workspace_panel.tab_widget.setCurrentIndex(idx)
        else:
            self.workspace_panel.set_status("남은 후보 없음")
            self.workspace_panel.append_info_card("더 보여 드릴 후보가 없습니다. 새로 추천을 시작해 보세요.")

    def on_stop_recommendation(self):
        if not (self.recommend_worker and self.recommend_worker.isRunning()):
            self.cancel_requested = False
            self.control_panel.set_running(False)
            return

        self.cancel_requested = True
        if self.current_session_id:
            threading.Thread(target=PlaygroundModel.force_stop_session, args=(self.current_session_id,), daemon=True).start()
        self.workspace_panel.set_status("중단 중...")
        self.workspace_panel.append_info_card("추천 중단을 요청했습니다. 현재 단계를 정리한 뒤 종료합니다...")

        if hasattr(self.recommend_worker, "requestInterruption"):
            self.recommend_worker.requestInterruption()

        recommender = getattr(self.recommend_worker, "recommender", None)
        if recommender is not None:
            recommender.check = self.is_cancel_requested
            if getattr(recommender, "ai", None) is not None:
                recommender.ai.check = self.is_cancel_requested
            if getattr(recommender, "executor", None) is not None:
                recommender.executor.check = self.is_cancel_requested
            if getattr(recommender, "agent", None) is not None:
                recommender.agent.check = self.is_cancel_requested
            if getattr(recommender, "ranker", None) is not None:
                recommender.ranker.check = self.is_cancel_requested

        for method_name in ("stop", "cancel"):
            fn = getattr(self.recommend_worker, method_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def on_worker_log(self, log_type: str, text: str):
        if self.cancel_requested and "중단" not in str(text):
            return
        if log_type == "ai":
            self.workspace_panel.append_ai_speech_card(text)
        else:
            self.workspace_panel.append_info_card(text)

    def on_worker_thread_finished(self):
        tab = self._more_tab_alive()
        if tab is not None:
            tab.set_more_busy(False)   # 중단·실패로 끝나도 '더 보기' 버튼을 되살린다
        self.more_target_tab = None
        if self.control_panel.is_running:
            self.control_panel.set_running(False)
            if self.cancel_requested:
                self.cancel_requested = False
                self.workspace_panel.set_status("중단됨")
                self.workspace_panel.append_info_card("추천 작업이 중단되었습니다.")

    def on_recommendation_finished(self, result: Dict[str, Any]):
        self.control_panel.set_running(False)

        if self.cancel_requested or (isinstance(result, dict) and result.get("cancelled")):
            self.cancel_requested = False
            self.workspace_panel.set_status("중단됨")
            self.workspace_panel.focus_log_tab()
            return

        if isinstance(result, dict) and result.get("error"):
            # 감상 목록 없음·AI 호출 실패 등: '후보작 없음' 으로 보이지 않게 실패로 알린다
            self.on_recommendation_failed(str(result["error"]))
            return

        if self.more_target_tab is not None:
            self._on_more_finished(result)
            return

        if isinstance(result, dict) and isinstance(result.get("conversation_history"), list):
            self.conversation_history = list(result.get("conversation_history", []))

        works = result.get("recommended_works", [])
        curator_note = result.get("curator_note", "")

        if curator_note:
            self.workspace_panel.append_ai_speech_card(f"<b>[최종 선별 총평]</b>\n{curator_note}")

        if not works:
            self.workspace_panel.set_status("후보작 없음")
            self.workspace_panel.add_session_results([], curator_note, self, condition=self.current_condition)
            return

        degraded = " (일부 단계 AI 없이 처리)" if result.get("degraded_steps") else ""
        self.workspace_panel.set_status(f"{len(works)}작품 추천 완료{degraded}")
        self.workspace_panel.add_session_results(
            works, curator_note, self, condition=self.current_condition,
            more_context=result.get("more_context"), run_settings=dict(self.run_settings),
        )

    def on_recommendation_failed(self, error_msg: str):
        self.control_panel.set_running(False)
        if self.cancel_requested:
            self.cancel_requested = False
            self.workspace_panel.set_status("중단됨")
            self.workspace_panel.focus_log_tab()
            return

        self.workspace_panel.set_status("추천 실패")
        self.workspace_panel.append_info_card(f"오류 발생: {error_msg}")
        self.workspace_panel.focus_log_tab()
        QMessageBox.critical(self, "추천 오류", f"추천 파이프라인 수행 중 오류가 발생했습니다:\n{error_msg}")

    def closeEvent(self, event):
        if self.recommend_worker and self.recommend_worker.isRunning():
            self.on_stop_recommendation()
            self.recommend_worker.wait(2000)
        if self.current_session_id:
            threading.Thread(target=PlaygroundModel.close_session, args=(self.current_session_id,), daemon=True).start()
        threading.Thread(target=PlaygroundModel.close_session, args=("shared",), daemon=True).start()
        super().closeEvent(event)
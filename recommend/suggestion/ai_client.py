import logging
import re
import threading
import time
import uuid
from typing import Optional
from collections.abc import Callable
from ai import AiRoute, AiTarget
from system import events
from .utils import PrintIo, RecommendationCancelled, check_cancelled, sleep_with_cancel

_rlog = logging.getLogger("app.recommend")


class SuggestionAIClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        ai_target: Optional[int] = None,
        ai_route: Optional[AiRoute] = None,
        log_callback: Optional[Callable] = None,
        check_callback: Optional[Callable[[], bool]] = None,
        session_id: Optional[str] = None
    ):
        self.model = model or AiRoute.DEFAULT_MODEL
        self.ai_target = int(ai_target) if ai_target is not None else AiRoute.detect_target(self.model)
        self.target_name = AiRoute.get_target_name(self.ai_target)
        self.log = log_callback or (lambda *args, **kwargs: None)
        self.check = check_callback or (lambda: False)
        self.last_error = ""
        self.degraded_steps = []   # AI 응답을 못 받아 기본값으로 대신 처리한 단계 (결과에 알린다)
        self.session_id = session_id or f"rec_{uuid.uuid4().hex[:8]}"
        self._rate_lock = threading.Lock()
        self._next_request_time = 0.0
        default_cfg = AiRoute.get_default_config(self.ai_target)
        try:
            self._rpm = max(1, int(default_cfg.get("rpm", 10)))
        except (ValueError, TypeError):
            self._rpm = 10
        self._min_interval = 60.0 / self._rpm

        self.api_key = (api_key or "").strip()
        if not self.api_key:
            from system.load_save import load_data
            data = load_data()
            single_k, list_k, _ = AiRoute.get_storage_keys(self.ai_target)
            self.api_key = str(data.get(single_k) or "").strip()
            if not self.api_key:
                keys = data.get(list_k, [])
                if isinstance(keys, list) and keys:
                    self.api_key = str(keys[0]).strip()
            if self.ai_target == int(AiTarget.PLAYGROUND) and not self.api_key:
                self.api_key = "default"

        PrintIo(f"[{self.target_name}] 추천 클라이언트 가동 (모델: {self.model})")
        self.route = ai_route if ai_route is not None else AiRoute(ai_target=self.ai_target, api=self.api_key)

    def _check_cancelled(self):
        check_cancelled(self.check)

    def mark_degraded(self, step: str):
        """AI 응답 없이 기본값으로 넘어간 단계를 기록한다. 결과는 나오지만 덜 정확하므로 사용자에게 알린다."""
        if step in self.degraded_steps:
            return
        self.degraded_steps.append(step)
        reason = f' ("{self.last_error}")' if self.last_error else ""
        _rlog.warning("[%s] %s 단계를 AI 응답 없이 기본값으로 처리%s", self.target_name, step, reason)
        self.log("info", f"{step}: AI 응답을 받지 못해{reason} 기본값으로 대신 처리합니다.")

    def _wait_rate_limit(self):
        if self.ai_target != int(AiTarget.PLAYGROUND):
            return
        with self._rate_lock:
            now = time.time()
            scheduled = max(now, self._next_request_time)
            self._next_request_time = scheduled + self._min_interval
            wait_sec = scheduled - now
        if wait_sec > 0:
            sleep_with_cancel(wait_sec, self.check)

    def _extract_error_code(self, e: Exception) -> str:
        for attr in ("code", "status_code", "status"):
            val = getattr(e, attr, None)
            if val is not None and str(val).strip():
                return str(val).strip()
        msg = str(e)
        m = re.search(
            r'\b([45]\d{2}|RESOURCE_EXHAUSTED|UNAVAILABLE|INVALID_ARGUMENT|PERMISSION_DENIED|UNAUTHENTICATED|DEADLINE_EXCEEDED|NOT_FOUND)\b',
            msg
        )
        if m:
            return m.group(1)
        return type(e).__name__

    def generate(self, prompt: str, system_instruction: str = "", max_retries: int = 5) -> str:
        self._check_cancelled()
        PrintIo(f"[{self.target_name}] 프롬프트 요청: {len(prompt)}자 (모델: {self.model})")
        self.last_error = ""

        setting = {
            "model_name": self.model,
            "ai_target": self.ai_target,
            "api_key": self.api_key,
            "system_instruction": system_instruction if system_instruction else None,
            "temperature": 1.0,
            "thinking_budget": "HIGH",
            "concurrency": 1,
            "session_id": self.session_id,
        }

        for attempt in range(1, max_retries + 1):
            self._check_cancelled()
            with events.waiting("rpm", task="recommend", sid=self.session_id):
                self._wait_rate_limit()
            self._check_cancelled()
            try:
                with events.bind(task="recommend", sid=self.session_id, attempt=attempt):
                    response = self.route.send_text_sync(prompt, setting=setting)
                self._check_cancelled()
                res_text = response.text if response else ""
                if res_text:
                    return res_text
                _rlog.warning("[%s] 빈 응답 (%d/%d)", self.target_name, attempt, max_retries)
                if attempt == max_retries:
                    self.last_error = "EMPTY_RESPONSE"
                    self.log("info", 'AI 호출 에러 "EMPTY_RESPONSE"')
                    return ""
            except RecommendationCancelled:
                raise
            except Exception as e:
                self._check_cancelled()
                is_rate = self.route.is_rate_limit_error(e)
                is_conn = self.route.is_connection_error(e)
                is_transient = is_rate or is_conn or any(
                    k in str(e).upper() for k in ["503", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "429", "OVERLOADED", "TIMEOUT"]
                )

                if is_conn and self.ai_target != int(AiTarget.PLAYGROUND):
                    self.route.refresh_client(self.api_key)

                if is_transient and attempt < max_retries:
                    if is_rate:
                        delay = self.route.extract_retry_delay(e)
                    else:
                        # 서버 혼잡(503)은 몇 분씩 이어진다: 3초 간격 5번이면 15초 만에 포기하므로 5·10·20·40초로 늘린다
                        delay = 5.0 * (2 ** (attempt - 1))
                    delay = min(max(delay, 2.0), 45.0)
                    events.emit("wait", task="recommend", reason="rate" if is_rate else "transient", s=delay,
                                hit=attempt, max=max_retries)
                    _rlog.warning(
                        "[%s] 일시 오류 (%s) -> %d초 후 재시도 (%d/%d)",
                        self.target_name, self._extract_error_code(e), int(delay), attempt, max_retries,
                    )
                    with events.waiting("retry", task="recommend", sid=self.session_id):
                        sleep_with_cancel(delay, self.check)
                    continue

                err_code = self._extract_error_code(e)
                self.last_error = err_code
                self.log("info", f'AI 호출 에러 "{err_code}"')
                # 재시도를 다 쓴 혼잡·한도·연결·인증 오류는 원인이 이미 분류됐다: 트레이스백 없이 한 줄과 지문만 남긴다
                # (전체 트레이스백은 이벤트 로그 err.def에 지문마다 한 번 남는다)
                known = is_transient or bool(getattr(self.route, "is_auth_error", lambda _e: False)(e))
                _rlog.error("[%s] AI 호출 실패 (%s, 모델 %s, fp=%s)", self.target_name, err_code, self.model,
                            events.fingerprint(e), exc_info=not known)
                return ""

        return ""

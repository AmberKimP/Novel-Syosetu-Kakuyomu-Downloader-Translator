import asyncio
import logging
import weakref
from typing import Any, Dict, List, Optional

import anthropic

from ai import usage
from system import events
from ai.registry import register_ai
from ai.targets import AiTarget
from .base import BaseAiModel, AiResponse, ProviderError

_log = logging.getLogger("app.usage")

# anthropic SDK 2.x는 API 버전 2026-10-21을 사용하며, 이 버전은 temperature/top_p를 400으로 거부한다.
# 따라서 UI의 temperature 값은 Claude 요청에 포함하지 않는다.
MAX_OUTPUT_TOKENS = 64000

# 추론 콤보가 '기본값'일 때 쓰는 effort. 모델 기본값(Opus 5.5는 medium)을 쓰면
# 번역처럼 깊은 추론이 필요 없는 작업에서도 thinking 토큰이 출력 단가로 청구된다.
DEFAULT_EFFORT = "low"

# 거절(refusal) 시 서버 측에서 다른 모델로 이어서 처리하는 기능을 지원하는 모델
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FALLBACK_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
}

_EFFORT_MAP = {
    "MINIMAL": "low",
    "LOW": "low",
    "MEDIUM": "medium",
    "XHIGH": "xhigh",
    "HIGH": "high",
    "MAX": "max",
}


def build_effort(thinking_val) -> Optional[str]:
    """추론 콤보 값을 output_config.effort 값으로 변환한다. 기본값이면 None(모델 기본값 사용)."""
    if thinking_val is None:
        return None
    val = str(thinking_val).strip().upper()
    if val in ("기본값", "NONE", "", "DEFAULT"):
        return None
    for key in ("MINIMAL", "XHIGH", "MEDIUM", "HIGH", "LOW", "MAX"):
        if key in val:
            return _EFFORT_MAP[key]
    return None


class ClaudeBatchRequestError(RuntimeError):
    """배치 안의 개별 요청이 errored/canceled/expired로 끝났을 때."""

    def __init__(self, error_type: str, message: str):
        super().__init__(f"Claude 배치 요청 오류 ({error_type}): {message}")
        self.error_type = error_type


class ClaudeMissingKeyError(ProviderError, ValueError):
    """Claude 키가 없음: 어떤 재시도로도 풀리지 않는다(fatal). 기존 ValueError 처리와도 호환된다."""

    def __init__(self):
        super().__init__("Claude API 키가 설정되지 않았습니다. [API 설정 -> Claude]에서 키를 입력하세요.", fatal=True)


def _is_content_filtered(err: Exception) -> bool:
    """출력 필터 차단. 스트리밍 중에는 SSE error 이벤트라 status 200의 APIStatusError로 온다."""
    return "content filtering policy" in str(err).lower()


# 크레딧·결제·지출 한도. 429 하위 클래스(spend limit)도 있어 rate limit보다 먼저 본다.
_BILLING_TYPES = tuple(getattr(anthropic, n) for n in (
    "PaymentRequiredError", "ContractSpendLimitReachedError", "EnforcedSpendLimitReachedError",
) if hasattr(anthropic, n))


BATCH_RETRY_BASE = 5.0  # 배치 조회 일시 오류 재시도 대기(초): 5·10·20·…·120


async def _with_retries(make_call, what: str, attempts: int = 8):
    """배치 상태·결과 조회의 일시 오류(연결·5xx·429)는 그 자리에서 다시 시도한다.
    한 번 실패로 배치를 버리면 서버 쪽 배치는 끝까지 청구되고 청크는 새 배치로 다시 나가 이중 청구된다."""
    for i in range(attempts):
        try:
            return await make_call()
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError) as e:
            if i == attempts - 1:
                raise
            delay = min(120.0, BATCH_RETRY_BASE * (2 ** i))
            _log.warning("%s 일시 오류 (%d/%d), %d초 뒤 다시 시도: %s", what, i + 1, attempts, int(delay), e)
            await asyncio.sleep(delay)


def _log_client(client):
    """ai.client: 실제 적용된 시간 제한·SDK 재시도 (SDK 기본값 포함)."""
    try:
        t = getattr(client, "timeout", None)
        total = getattr(t, "read", None) if hasattr(t, "read") else t
        events.client_once(AiTarget.CLAUDE, sdk=getattr(anthropic, "__version__", None),
                           http_timeout=total or "none", sdk_retry=getattr(client, "max_retries", None))
    except Exception:
        pass


class _BatchCollector:
    """같은 이벤트 루프·같은 키의 요청을 잠깐 모아 Message Batches API(50% 할인)로 보낸다.

    send_text 호출자는 평소처럼 응답을 기다리므로 검증·재시도·분할 로직은 그대로 동작한다.
    재시도·분할로 생긴 요청은 다음 배치로 묶인다.
    """

    FLUSH_DELAY = 5.0       # 첫 요청 뒤 이 시간 동안 들어온 요청을 한 배치로 묶는다
    POLL_INTERVAL = 15.0    # 배치 상태 확인 주기(초)
    CHECK_INTERVAL = 1.0    # 기다리는 쪽이 모두 중지됐는지 확인하는 주기(초)
    PROGRESS_EVERY = 60.0   # 진행 상황 안내 주기(초)
    MAX_REQUESTS = 5000     # 배치 하나의 최대 요청 수(API 한도 100,000보다 넉넉히 작게)

    def __init__(self, client: anthropic.AsyncAnthropic):
        self.client = client
        self.pending = []
        self._timer = None
        self._seq = 0
        self._tasks = set()

    async def submit(self, params: Dict[str, Any]):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._seq += 1
        self.pending.append((f"r{self._seq}", params, fut))
        if len(self.pending) >= self.MAX_REQUESTS:
            self._flush()
        elif self._timer is None:
            self._timer = loop.call_later(self.FLUSH_DELAY, self._flush)
        return await fut

    def _flush(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        items, self.pending = self.pending, []
        items = [it for it in items if not it[2].done()]
        if not items:
            return
        task = asyncio.ensure_future(self._run(items))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _notify(msg: str):
        run = usage.current_run()
        if run is not None:
            run.notify(msg)
        else:
            _log.info(msg)

    async def _cancel_batch(self, batch_id: str):
        events.emit("batch.cancel", target=int(AiTarget.CLAUDE), job_name=batch_id)
        try:
            await asyncio.wait_for(self.client.messages.batches.cancel(batch_id), timeout=15)
            self._notify(f"Claude 배치 {batch_id} 취소 요청 완료 (처리되지 않은 요청은 청구되지 않습니다)")
        except Exception as e:
            _log.warning("Claude 배치 %s 취소 실패: %s", batch_id, e)

    async def _run(self, items):
        events.clean_context()   # 첫 요청자의 컨텍스트(청크·시도 필드)를 복사해 받았으니 비운다
        futs = {cid: fut for cid, _, fut in items}
        batch_id = None
        try:
            batch = await self.client.messages.batches.create(
                requests=[{"custom_id": cid, "params": params} for cid, params, _ in items]
            )
            batch_id = batch.id
            events.emit("batch.submit", target=int(AiTarget.CLAUDE), job_name=batch_id, n=len(items))
            self._notify(f"Claude 배치 제출: 요청 {len(items)}건 (id {batch_id}) - 결과까지 수 분~최대 24시간 걸릴 수 있습니다")
            loop = asyncio.get_running_loop()
            started = last_progress = loop.time()
            last_state = None
            next_poll = loop.time() + self.POLL_INTERVAL
            while True:
                if all(f.done() for f in futs.values()):
                    # 기다리는 쪽이 모두 사라짐(사용자 중지 등): 남은 처리를 취소해 비용을 막는다
                    await self._cancel_batch(batch_id)
                    return
                if loop.time() < next_poll:
                    await asyncio.sleep(self.CHECK_INTERVAL)
                    continue
                next_poll = loop.time() + self.POLL_INTERVAL
                info = await _with_retries(lambda: self.client.messages.batches.retrieve(batch_id), "Claude 배치 상태 조회")
                if info.processing_status != last_state:
                    last_state = info.processing_status
                    events.emit("batch.state", target=int(AiTarget.CLAUDE), job_name=batch_id, n=len(items), state=last_state)
                if info.processing_status == "ended":
                    events.emit("batch.done", target=int(AiTarget.CLAUDE), job_name=batch_id, n=len(items),
                                state="ended", dur_s=int(loop.time() - started))
                    break
                if loop.time() - last_progress >= self.PROGRESS_EVERY:
                    last_progress = loop.time()
                    c = info.request_counts
                    done = c.succeeded + c.errored + c.canceled + c.expired
                    self._notify(f"Claude 배치 진행 중 (id {batch_id}): {done}/{len(items)}건 처리됨")

            results = await _with_retries(lambda: self.client.messages.batches.results(batch_id), "Claude 배치 결과 조회")
            async for entry in results:
                fut = futs.get(entry.custom_id)
                if fut is None or fut.done():
                    continue
                res = entry.result
                if res.type == "succeeded":
                    fut.set_result(res.message)
                elif res.type == "errored":
                    err = getattr(res.error, "error", None)
                    fut.set_exception(ClaudeBatchRequestError(
                        str(getattr(err, "type", "error")), str(getattr(err, "message", res.error))
                    ))
                else:
                    fut.set_exception(ClaudeBatchRequestError(res.type, "배치 요청이 처리되지 않았습니다."))
            for fut in futs.values():
                if not fut.done():
                    fut.set_exception(ClaudeBatchRequestError("missing", "배치 결과에 응답이 없습니다."))
        except asyncio.CancelledError:
            # 이벤트 루프 종료·작업 강제 중지: 서버에 남은 배치를 취소해 계속 청구되지 않게 한다
            if batch_id:
                await self._cancel_batch(batch_id)
            for fut in futs.values():
                if not fut.done():
                    fut.cancel()
            raise
        except Exception as e:
            # 포기할 때는 서버 쪽 배치도 취소한다: 남겨 두면 끝까지 처리·청구되고 청크는 다시 제출된다
            if batch_id:
                await self._cancel_batch(batch_id)
            for fut in futs.values():
                if not fut.done():
                    fut.set_exception(e)


@register_ai(
    target=AiTarget.CLAUDE,
    name="Claude",
    default_model="claude-opus-5-5",
    popular_models=[
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ],
    patterns=["claude-"],
    default_config={
        "rpm": 50,
        "temperature": 0.1,
        "concurrency": 4,
        "br_start": 0,
        "isno_x": False,
        "thinking_budget": "기본값"
    },
    # temperature는 요청에 포함하지 않으므로 UI에서 숨긴다 (send_text 참고)
    used_params={"rpm", "concurrency", "br_start", "isno_x", "thinking_budget"},
)
class ClaudeModel(BaseAiModel):
    def __init__(self, api_key: str = ""):
        super().__init__(api_key)
        self._loop_client_pools = weakref.WeakKeyDictionary()
        self._loop_batch_collectors = weakref.WeakKeyDictionary()

    def _get_batch_collector(self, client: anthropic.AsyncAnthropic, key: str) -> _BatchCollector:
        loop = asyncio.get_running_loop()
        pool = self._loop_batch_collectors.setdefault(loop, {})
        collector = pool.get(key)
        if collector is None or collector.client is not client:
            collector = _BatchCollector(client)
            pool[key] = collector
        return collector

    @staticmethod
    def _get_target_key(api_key: Optional[str] = None) -> str:
        # AiRoute.set_api()가 기본 타깃(Gemini) 키를 모든 모델에 복사하므로
        # self.api_key로 대체하지 않는다. 요청에 명시된 Claude 키만 사용한다.
        key = (api_key or "").strip()
        if not key:
            raise ClaudeMissingKeyError()
        return key

    def get_client(self, api_key: Optional[str] = None) -> anthropic.AsyncAnthropic:
        key = self._get_target_key(api_key)
        loop = asyncio.get_running_loop()
        pool = self._loop_client_pools.setdefault(loop, {})
        if key not in pool:
            pool[key] = anthropic.AsyncAnthropic(api_key=key)
            _log_client(pool[key])
        return pool[key]

    def refresh_client(self, api_key: Optional[str] = None):
        key = (api_key or "").strip()
        if not key:  # 재연결은 최선 시도: 키가 없으면 다음 send_text가 명확한 오류를 낸다
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        pool = self._loop_client_pools.setdefault(loop, {})
        pool[key] = anthropic.AsyncAnthropic(api_key=key)
        return pool[key]

    def get_raw_client(self, api_key: Optional[str] = None) -> Any:
        key = self._get_target_key(api_key)
        return anthropic.Anthropic(api_key=key)

    def check_login(self, api_key: Optional[str] = None, verify: bool = False) -> bool:
        # self.api_key에는 기본 타깃(Gemini) 키가 복사되므로 명시된 키만 검사한다.
        key = (api_key or "").strip()
        if not key:
            return False
        if not verify:
            return True
        try:
            self.get_raw_client(key).models.list(limit=1)
            return True
        except Exception:
            return False

    def list_models(self, api_key: Optional[str] = None) -> List[str]:
        client = self.get_raw_client(api_key)
        names = [m.id for m in client.models.list() if str(m.id).startswith("claude")]
        return sorted(set(names))

    async def _stream_final(self, client: anthropic.AsyncAnthropic, params: Dict[str, Any], use_fallback: bool):
        if use_fallback:
            async with client.beta.messages.stream(
                **params, betas=[_FALLBACK_BETA], fallbacks="default"
            ) as stream:
                return await stream.get_final_message()
        async with client.messages.stream(**params) as stream:
            return await stream.get_final_message()

    async def send_text(self, message: str, setting: Optional[Dict[str, Any]] = None) -> AiResponse:
        setting = setting or {}
        client = self.get_client(setting.get("api_key"))

        model_name = str(setting.get("model_name") or "claude-opus-5-5").strip()
        system_instruction = setting.get("system_instruction")
        effort = build_effort(setting.get("thinking_budget")) or DEFAULT_EFFORT

        params: Dict[str, Any] = {
            "model": model_name,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "messages": [{"role": "user", "content": message}],
        }
        if system_instruction:
            params["system"] = system_instruction
        if effort:
            params["output_config"] = {"effort": effort}

        run = usage.current_run()
        use_batch = bool(run is not None and run.is_batch(AiTarget.CLAUDE) and not setting.get("no_batch"))
        # 배치는 server-side fallback 파라미터를 받지 않는다
        use_fallback = model_name in _FALLBACK_MODELS and not use_batch

        async def _send():
            if use_batch:
                key = self._get_target_key(setting.get("api_key"))
                return await self._get_batch_collector(client, key).submit(params)
            return await self._stream_final(client, params, use_fallback)

        # 진행 중 요청의 추정 비용을 잡아 두어 동시 요청이 비용 상한을 크게 넘지 않게 한다
        reserved = usage.estimate_cost(model_name, len(system_instruction or ""), len(message), use_batch)
        if run is not None:
            run.reserve(reserved)
        try:
            try:
                response = await _send()
            except (anthropic.BadRequestError, ClaudeBatchRequestError) as e:
                # effort를 지원하지 않는 모델(예: Haiku 4.5)은 effort 없이 다시 시도
                if effort and "effort" in str(e).lower():
                    params.pop("output_config", None)
                    response = await _send()
                else:
                    raise
        except (anthropic.APIStatusError, ClaudeBatchRequestError) as e:
            # 출력 필터 차단은 이 청크의 내용 문제다: 빈 결과로 돌려 검열 경로를 타게 한다(Claude 전체를 멈추지 않는다)
            if _is_content_filtered(e):
                return AiResponse(text="", reason="Claude 출력 필터 차단 (content filtering policy)")
            raise
        finally:
            if run is not None:
                run.release(reserved)

        usage.record(str(getattr(response, "model", None) or model_name), getattr(response, "usage", None), use_batch)

        # 거절: 빈 결과로 돌려 기존의 검열 우회 경로(Gemini 안전 차단과 동일)를 타게 한다.
        if response.stop_reason == "refusal":
            return AiResponse(text="", raw_response=response, reason="Claude 거절 (refusal)")
        # 출력 한도 초과로 잘림: 검열이 아니라 재시도 후 청크 분할로 가도록 예외를 낸다.
        if response.stop_reason == "max_tokens":
            raise RuntimeError(f"Claude 응답이 출력 한도({MAX_OUTPUT_TOKENS} 토큰)에 도달해 잘렸습니다.")
        if response.stop_reason == "model_context_window_exceeded":
            raise RuntimeError("Claude 응답이 모델 컨텍스트 창 한도에 도달해 잘렸습니다 (출력 한도).")

        res_text = "".join(b.text for b in response.content if b.type == "text")
        return AiResponse(text=res_text, raw_response=response)

    def is_rate_limit_error(self, err: Exception) -> bool:
        if isinstance(err, anthropic.RateLimitError):
            return True
        if isinstance(err, anthropic.APIStatusError):
            return False  # 529(과부하) 등은 키와 무관하므로 키 로테이션 대상이 아니다
        return super().is_rate_limit_error(err)

    def is_auth_error(self, err: Exception) -> bool:
        if isinstance(err, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            return True
        if isinstance(err, anthropic.APIStatusError):
            return False
        return super().is_auth_error(err)

    def is_permanent_auth_error(self, err: Exception) -> bool:
        if isinstance(err, anthropic.AuthenticationError):
            return True
        if isinstance(err, anthropic.APIStatusError):
            return False
        return super().is_permanent_auth_error(err)

    def is_daily_quota_error(self, err: Exception) -> bool:
        return False  # Anthropic API에는 일일 요청 할당량 개념이 없다

    def is_fatal_error(self, err: Exception) -> bool:
        # 잘못된 요청(파라미터 등)은 다시 보내도 같다. 단 '너무 김'은 나누면 풀리고, 크레딧 부족·출력 필터는 따로 처리한다.
        # 배치의 invalid_request_error도 같다(배치에서는 재시도 한 번이 배치 한 바퀴라 더 비싸다).
        bad_request = isinstance(err, anthropic.BadRequestError) or (
            isinstance(err, ClaudeBatchRequestError) and err.error_type == "invalid_request_error")
        if bad_request:
            return not (self.is_too_long_error(err) or self.is_billing_error(err) or _is_content_filtered(err))
        return super().is_fatal_error(err)

    def is_billing_error(self, err: Exception) -> bool:
        # 402 결제 필요, 429 지출 한도(spend limit), 400 "credit balance is too low" / "reached your specified API usage limits"
        if _BILLING_TYPES and isinstance(err, _BILLING_TYPES):
            return True
        if not isinstance(err, (anthropic.APIStatusError, ClaudeBatchRequestError)):
            return False
        if isinstance(err, anthropic.RateLimitError):
            return False  # 일반 rate limit 메시지에 결제 관련 단어가 섞여도 키 교체·대기로 보낸다
        msg = f"{err} {getattr(err, 'body', '')}".lower()
        return any(k in msg for k in ("credit balance", "billing", "api usage limits", "spend limit"))

    def extract_retry_delay(self, err: Exception) -> float:
        if isinstance(err, anthropic.APIStatusError):
            retry_after = err.response.headers.get("retry-after") if err.response is not None else None
            try:
                return float(retry_after) + 1.0
            except (TypeError, ValueError):
                return 20.0
        return super().extract_retry_delay(err)

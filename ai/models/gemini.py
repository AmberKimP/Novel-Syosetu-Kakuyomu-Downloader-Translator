import asyncio
import logging
import re
import weakref
from typing import Any, Dict, Optional, List
from google import genai
from google.genai import types

from ai.registry import register_ai
from ai.targets import AiTarget
from ai import usage
from .base import BaseAiModel, AiResponse
from system import events

_log = logging.getLogger("app.usage")


def supports_batch(model_name: str) -> bool:
    """Gemini Batch API(50% 할인)를 쓸 수 있는 모델. Gemma는 배치 요금이 없다."""
    return str(model_name or "").strip().lower().startswith("gemini")


_GRPC_TO_HTTP = {"3": 400, "4": 504, "5": 404, "7": 403, "8": 429, "9": 400, "13": 500, "14": 503, "16": 401}
_GRPC_NAMES = {"3": "INVALID_ARGUMENT", "4": "DEADLINE_EXCEEDED", "5": "NOT_FOUND", "7": "PERMISSION_DENIED",
               "8": "RESOURCE_EXHAUSTED", "9": "FAILED_PRECONDITION", "13": "INTERNAL", "14": "UNAVAILABLE",
               "16": "UNAUTHENTICATED"}


BATCH_RETRY_BASE = 5.0  # 배치 조회 일시 오류 재시도 대기(초): 5·10·20·…·120


async def _with_retries(make_call, what: str, attempts: int = 8):
    """배치 상태 조회의 일시 오류는 그 자리에서 다시 시도한다(genai는 기본적으로 재시도하지 않는다).
    한 번 실패로 배치를 버리면 서버 쪽 배치는 끝까지 청구되고 청크는 새 배치로 다시 나가 이중 청구된다."""
    from google.genai import errors as genai_errors
    for i in range(attempts):
        try:
            return await make_call()
        except Exception as e:
            code = getattr(e, "code", None)
            transient = (isinstance(e, (genai_errors.ServerError, TimeoutError, OSError)) or code == 429
                         or (type(e).__module__ or "").split(".")[0] in ("aiohttp", "httpx", "httpx2"))
            if not transient or i == attempts - 1:
                raise
            delay = min(120.0, BATCH_RETRY_BASE * (2 ** i))
            _log.warning("%s 일시 오류 (%d/%d), %d초 뒤 다시 시도: %s", what, i + 1, attempts, int(delay), e)
            await asyncio.sleep(delay)



_client_cfg_logged = False


def _new_client(api_key):
    """genai 클라이언트를 만든다. 처음 한 번 실제 HTTP 설정(시간 제한·SDK 재시도)을 이벤트 로그에 남긴다."""
    global _client_cfg_logged
    client = genai.Client(api_key=api_key)
    if not _client_cfg_logged:
        _client_cfg_logged = True
        try:
            opts = getattr(getattr(client, "_api_client", None), "_http_options", None)
            retry = getattr(opts, "retry_options", None)
            events.emit("ai.client", target=int(AiTarget.GEMINI), sdk=getattr(genai, "__version__", None),
                        http_timeout=getattr(opts, "timeout", None) or "none",   # none = 응답이 올 때까지 무한정 기다림
                        sdk_retry=(getattr(retry, "attempts", None) or "default") if retry is not None else "off")
        except Exception:
            pass
    return client

class GeminiBatchRequestError(RuntimeError):
    """배치 작업이 실패했거나 배치 안의 개별 요청이 오류로 끝났을 때."""

    def __init__(self, error_type: str, message: str):
        # 배치 항목 오류는 gRPC 숫자 코드(14=UNAVAILABLE 등)로 온다: HTTP 상태 코드로 바꿔 기존 판정이 그대로 맞게 한다
        code = _GRPC_TO_HTTP.get(str(error_type))
        label = f"{error_type} {_GRPC_NAMES[str(error_type)]}" if str(error_type) in _GRPC_NAMES else error_type
        super().__init__(f"Gemini 배치 요청 오류 ({label}): {message}")
        self.error_type = error_type
        if code is not None:
            self.status_code = code


class GeminiBatchUnavailableError(GeminiBatchRequestError):
    """배치 작업 생성 자체가 거절됨(400 FAILED_PRECONDITION). 결제가 연결되지 않은 무료 등급 키에서 난다."""

    def __init__(self, cause: Exception):
        super().__init__("unavailable", str(cause))
        self.cause = cause


def _is_failed_precondition(err: Exception) -> bool:
    status = str(getattr(err, "status", "") or "")
    return status == "FAILED_PRECONDITION" or "FAILED_PRECONDITION" in str(err)


_JOB_DONE_OK = {"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"}
_JOB_DONE_FAIL = {"JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"}


def _state_name(state) -> str:
    return str(getattr(state, "name", state) or "")


class _GeminiBatchCollector:
    """같은 이벤트 루프·같은 키·같은 모델의 요청을 잠깐 모아 Gemini Batch API(50% 할인)로 보낸다.

    Claude의 _BatchCollector와 같은 방식: send_text 호출자는 평소처럼 응답을 기다리므로
    검증·재시도·분할 로직은 그대로 동작하고, 재시도·분할로 생긴 요청은 다음 배치로 묶인다.
    인라인 요청은 배치 하나에 20MB까지라 요청 크기를 어림해 넘기 전에 나눠 보낸다.
    """

    FLUSH_DELAY = 5.0       # 첫 요청 뒤 이 시간 동안 들어온 요청을 한 배치로 묶는다
    POLL_INTERVAL = 15.0    # 배치 상태 확인 주기(초)
    CHECK_INTERVAL = 1.0    # 기다리는 쪽이 모두 중지됐는지 확인하는 주기(초)
    PROGRESS_EVERY = 60.0   # 진행 상황 안내 주기(초)
    MAX_REQUESTS = 2000
    MAX_BYTES = 15 * 1024 * 1024  # 인라인 한도 20MB보다 넉넉히 작게

    def __init__(self, client: genai.Client, model_name: str):
        self.client = client
        self.model_name = model_name
        self.pending = []
        self._bytes = 0
        self._timer = None
        self._seq = 0
        self._tasks = set()

    @staticmethod
    def _size(message: str, config_obj) -> int:
        sys_text = getattr(config_obj, "system_instruction", None)
        # 일본어·한국어는 UTF-8로 글자당 3바이트. JSON 래핑 여유분을 더한다.
        return (len(message or "") + len(str(sys_text or ""))) * 3 + 2048

    async def submit(self, message: str, config_obj):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        size = self._size(message, config_obj)
        if self.pending and self._bytes + size > self.MAX_BYTES:
            self._flush()
        self._seq += 1
        self.pending.append((f"r{self._seq}", message, config_obj, fut))
        self._bytes += size
        if len(self.pending) >= self.MAX_REQUESTS:
            self._flush()
        elif self._timer is None:
            self._timer = loop.call_later(self.FLUSH_DELAY, self._flush)
        return await fut

    def _flush(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        items, self.pending, self._bytes = self.pending, [], 0
        items = [it for it in items if not it[3].done()]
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

    async def _cancel_job(self, name: str):
        events.emit("batch.cancel", target=int(AiTarget.GEMINI), job_name=name)
        try:
            await asyncio.wait_for(self.client.aio.batches.cancel(name=name), timeout=15)
            self._notify(f"Gemini 배치 {name} 취소 요청 완료 (처리되지 않은 요청은 청구되지 않습니다)")
        except Exception as e:
            _log.warning("Gemini 배치 %s 취소 실패: %s", name, e)

    async def _run(self, items):
        events.clean_context()   # 첫 요청자의 컨텍스트(청크·시도 필드)를 복사해 받았으니 비운다
        futs = {cid: fut for cid, _, _, fut in items}
        order = [cid for cid, _, _, _ in items]
        name = None
        try:
            src = [
                types.InlinedRequest(contents=msg, config=cfg, metadata={"key": cid})
                for cid, msg, cfg, _ in items
            ]
            try:
                job = await self.client.aio.batches.create(
                    model=self.model_name, src=src,
                    config=types.CreateBatchJobConfig(display_name=f"novel-trans-{len(items)}"),
                )
            except Exception as e:
                # 무료 등급 키 등: 다시 보내도 같은 결과라 재시도·분할 대상이 아닌 오류로 바꾼다
                if _is_failed_precondition(e):
                    raise GeminiBatchUnavailableError(e) from e
                raise
            name = job.name
            events.emit("batch.submit", target=int(AiTarget.GEMINI), model=self.model_name, job_name=name, n=len(items))
            self._notify(f"Gemini 배치 제출: 요청 {len(items)}건 ({self.model_name}, id {name}) - 결과까지 수 분~최대 24시간 걸릴 수 있습니다")
            loop = asyncio.get_running_loop()
            started = last_progress = loop.time()
            last_state = None
            next_poll = loop.time() + self.POLL_INTERVAL
            while True:
                if all(f.done() for f in futs.values()):
                    # 기다리는 쪽이 모두 사라짐(사용자 중지 등): 남은 처리를 취소해 비용을 막는다
                    await self._cancel_job(name)
                    return
                if loop.time() < next_poll:
                    await asyncio.sleep(self.CHECK_INTERVAL)
                    continue
                next_poll = loop.time() + self.POLL_INTERVAL
                job = await _with_retries(lambda: self.client.aio.batches.get(name=name), "Gemini 배치 상태 조회")
                state = _state_name(job.state)
                if state != last_state:
                    last_state = state
                    events.emit("batch.state", target=int(AiTarget.GEMINI), job_name=name, n=len(items), state=state)
                if state in _JOB_DONE_OK or state in _JOB_DONE_FAIL:
                    break
                if loop.time() - last_progress >= self.PROGRESS_EVERY:
                    last_progress = loop.time()
                    mins = int((loop.time() - started) // 60)
                    self._notify(f"Gemini 배치 진행 중 (id {name}, {state.replace('JOB_STATE_', '').lower()}): {len(items)}건 · {mins}분 경과")

            events.emit("batch.done", target=int(AiTarget.GEMINI), job_name=name, n=len(items), state=state,
                        dur_s=int(loop.time() - started))
            if state in _JOB_DONE_FAIL:
                err = getattr(job, "error", None)
                msg = str(getattr(err, "message", None) or err or "배치 작업이 끝나지 못했습니다.")
                raise GeminiBatchRequestError(state.replace("JOB_STATE_", "").lower(), msg)

            responses = list(getattr(getattr(job, "dest", None), "inlined_responses", None) or [])
            for i, entry in enumerate(responses):
                meta = getattr(entry, "metadata", None) or {}
                cid = meta.get("key") if isinstance(meta, dict) else None
                if cid is None and i < len(order):
                    cid = order[i]  # 응답은 요청 순서와 같다
                fut = futs.get(cid)
                if fut is None or fut.done():
                    continue
                if getattr(entry, "error", None) is not None:
                    err = entry.error
                    fut.set_exception(GeminiBatchRequestError(
                        str(getattr(err, "code", "error")), str(getattr(err, "message", None) or err)
                    ))
                else:
                    fut.set_result(entry.response)
            for fut in futs.values():
                if not fut.done():
                    fut.set_exception(GeminiBatchRequestError("missing", "배치 결과에 응답이 없습니다."))
        except asyncio.CancelledError:
            # 이벤트 루프 종료·작업 강제 중지: 서버에 남은 배치를 취소해 계속 청구되지 않게 한다
            if name:
                await self._cancel_job(name)
            for fut in futs.values():
                if not fut.done():
                    fut.cancel()
            raise
        except Exception as e:
            # 포기할 때는 서버 쪽 배치도 취소한다: 남겨 두면 끝까지 처리·청구되고 청크는 다시 제출된다
            if name:
                await self._cancel_job(name)
            for fut in futs.values():
                if not fut.done():
                    fut.set_exception(e)


class GeminiMaxTokensError(RuntimeError):
    """출력 한도에 걸려 글자 없이 끝난 응답. 검열로는 풀리지 않으므로 재시도·분할 경로로 보낸다."""


def _enum_name(value) -> str:
    if value is None:
        return ""
    return str(getattr(value, "name", None) or value).split(".")[-1]


def empty_response_reason(response) -> str:
    """Gemini 응답이 비었을 때 이유를 사람이 읽을 문구로 돌려준다.

    - 입력 자체가 막히면 prompt_feedback.block_reason 이 있고 후보(candidates)가 없다.
    - 답을 만들다 멈추면 candidates[0].finish_reason 에 이유가 있다 (SAFETY, MAX_TOKENS, RECITATION 등).
    """
    if response is None:
        return "응답 없음"
    feedback = getattr(response, "prompt_feedback", None)
    block = _enum_name(getattr(feedback, "block_reason", None))
    if block and block != "BLOCKED_REASON_UNSPECIFIED":
        msg = getattr(feedback, "block_reason_message", None)
        return f"입력 차단: {block}" + (f" ({msg})" if msg else "")
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return "후보 없음 (이유 표시 없음)"
    finish = _enum_name(getattr(candidates[0], "finish_reason", None))
    if not finish or finish == "FINISH_REASON_UNSPECIFIED":
        return "이유 표시 없음"
    msg = getattr(candidates[0], "finish_message", None)
    return f"출력 중단: {finish}" + (f" ({msg})" if msg else "")


# 생성 도중 차단된 경우: 검열 경로로 보낸다
_BLOCKED_FINISH = {"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}


def to_ai_response(response) -> AiResponse:
    """Gemini/Vertex 응답을 AiResponse로 바꾼다. 빈 응답이면 이유를 붙이고,
    출력 한도(MAX_TOKENS) 때문에 비었으면 예외를 낸다 (Claude의 max_tokens 처리와 같다)."""
    res_text = response.text if response and response.text else ""
    if res_text:
        reason = empty_response_reason(response)
        # 글자가 있어도 도중에 끊긴 응답은 성공으로 돌려주지 않는다(뒷부분이 빠진 번역이 된다)
        if reason.startswith("출력 중단: MAX_TOKENS"):
            raise GeminiMaxTokensError(f"Gemini 응답이 출력 한도에 도달해 잘렸습니다 ({reason}).")
        if reason.startswith("출력 중단: ") and reason.split(": ", 1)[1].split(" ")[0] in _BLOCKED_FINISH:
            return AiResponse(text="", raw_response=response, reason=reason + " (일부만 생성됨)")
        return AiResponse(text=res_text, raw_response=response)
    reason = empty_response_reason(response)
    if reason.startswith("출력 중단: MAX_TOKENS"):
        raise GeminiMaxTokensError(f"Gemini 응답이 출력 한도에 도달해 내용 없이 끝났습니다 ({reason}).")
    return AiResponse(text="", raw_response=response, reason=reason)


def build_thinking_config(thinking_val, model_name=""):
    if thinking_val is None:
        return None

    val = str(thinking_val).strip().upper()
    if val in ('기본값', 'NONE', '', 'DEFAULT'):
        return None

    level = None
    for candidate in ('MINIMAL', 'LOW', 'MEDIUM', 'HIGH', 'XHIGH'):
        if candidate in val:
            level = candidate
            break

    digits = re.findall(r'-?\d+', val)
    raw_number = int(digits[0]) if digits else None

    m = str(model_name).lower()
    
    if not 'hydrogen' in m:
        target_level = 'HIGH' if level == 'XHIGH' else level
        level = 'HIGH' if level == 'XHIGH' else level

    if 'gemma-4' in m:
        target_level = 'HIGH' if level == 'HIGH' or (raw_number is not None and raw_number > 0) else 'MINIMAL'
        return types.ThinkingConfig(thinking_level=target_level)

    if 'gemini-3' in m or 'gemini-4' in m:
        def _get_level_enum(name):
            try:
                return getattr(types.ThinkingLevel, name)
            except AttributeError:
                return name

        is_pro = 'pro' in m
        if level == 'MINIMAL':
            target_level = 'LOW' if is_pro else 'MINIMAL'
        elif level in ('LOW', 'MEDIUM', 'HIGH'):
            target_level = level
        elif raw_number == 0:
            target_level = 'LOW' if is_pro else 'MINIMAL'
        else:
            target_level = 'LOW'

        return types.ThinkingConfig(thinking_level=_get_level_enum(target_level))

    if 'gemini-2.5' in m:
        budget_map = {'MINIMAL': 0, 'LOW': 1024, 'MEDIUM': 2048, 'HIGH': 4096}
        if level in budget_map:
            return types.ThinkingConfig(thinking_budget=budget_map[level])
        if raw_number is not None:
            return types.ThinkingConfig(thinking_budget=raw_number)
        return types.ThinkingConfig(thinking_budget=1024)

    return None


@register_ai(
    target=AiTarget.GEMINI,
    name="Gemini",
    default_model="gemini-3.5-flash-lite",
    popular_models=[
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.5-pro",
    ],
    patterns=["gemini-", "gemma-"],
    default_config={
        "rpm": 15,
        "temperature": 0.1,
        "concurrency": 4,
        "br_start": 0,
        "isno_x": False,
        "thinking_budget": "기본값"
    },
    is_default=True
)
class GeminiModel(BaseAiModel):
    def __init__(self, api_key: str = ""):
        super().__init__(api_key)
        self._loop_client_pools = weakref.WeakKeyDictionary()
        self._sync_client_pool = {}
        self._loop_batch_collectors = weakref.WeakKeyDictionary()

    def _get_batch_collector(self, client: genai.Client, key: str, model_name: str) -> _GeminiBatchCollector:
        loop = asyncio.get_running_loop()
        pool = self._loop_batch_collectors.setdefault(loop, {})
        collector = pool.get((key, model_name))
        if collector is None or collector.client is not client:
            collector = _GeminiBatchCollector(client, model_name)
            pool[(key, model_name)] = collector
        return collector

    def _get_target_key(self, api_key: Optional[str] = None) -> str:
        key = (api_key if api_key is not None else self.api_key).strip()
        return key or "None"

    def get_client(self, api_key: Optional[str] = None) -> genai.Client:
        target_key = self._get_target_key(api_key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None:
            if loop not in self._loop_client_pools:
                self._loop_client_pools[loop] = {}
            pool = self._loop_client_pools[loop]
            if target_key not in pool:
                pool[target_key] = _new_client(target_key)
            return pool[target_key]
        else:
            if target_key not in self._sync_client_pool:
                self._sync_client_pool[target_key] = _new_client(target_key)
            return self._sync_client_pool[target_key]

    def refresh_client(self, api_key: Optional[str] = None) -> genai.Client:
        target_key = self._get_target_key(api_key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        new_client = _new_client(target_key)
        if loop is not None:
            if loop not in self._loop_client_pools:
                self._loop_client_pools[loop] = {}
            self._loop_client_pools[loop][target_key] = new_client
        else:
            self._sync_client_pool[target_key] = new_client
        return new_client

    def get_raw_client(self, api_key: Optional[str] = None) -> Any:
        return self.get_client(api_key)

    def list_models(self, api_key: Optional[str] = None) -> List[str]:
        client = self.get_client(api_key)
        models = client.models.list()
        model_names = []
        for model in models:
            name = model.name
            if not name:
                continue
            if name.startswith("models/"):
                name = name.replace("models/", "", 1)
            m = name.lower()
            if not (m.startswith("gemini") or m.startswith("gemma")):
                continue
            exclude_keywords = [
                "embedding", "robotics", "tts", "audio", "image",
                "omni", "computer-use", "customtools", "live", "transcribe", "nano",
                "3.1-flash-lite-preview", "3-pro-preview", "3.7-flash", "2.5", "decision"
            ]
            if any(keyword in m for keyword in exclude_keywords):
                continue
            supported_methods = getattr(model, "supported_generation_methods", None)
            if supported_methods and "generateContent" not in supported_methods:
                continue
            model_names.append(name)
        try:
            model_names.remove("gemini-3.5-flash")
        except Exception:
            pass
        return sorted(set(model_names))

    async def send_text(self, message: str, setting: Optional[Dict[str, Any]] = None) -> AiResponse:
        setting = setting or {}
        cur_used_key = setting.get("api_key", self.api_key)
        client = self.get_client(cur_used_key)

        model_name = setting.get("model_name", "gemini-3.5-flash-lite")
        system_instruction = setting.get("system_instruction")
        temperature = setting.get("temperature", 0.2)
        top_p = setting.get("top_p", 0.8)
        safety_settings = setting.get("safety_settings")
        thinking_budget = setting.get("thinking_budget")

        config_params = {
            "temperature": temperature,
            "top_p": top_p
        }
        if system_instruction:
            config_params["system_instruction"] = system_instruction
        if safety_settings:
            config_params["safety_settings"] = safety_settings

        if thinking_budget is not None:
            thinking_cfg = build_thinking_config(thinking_budget, model_name=model_name)
            if thinking_cfg is not None:
                config_params["thinking_config"] = thinking_cfg

        config_obj = types.GenerateContentConfig(**config_params)

        run = usage.current_run()
        use_batch = bool(run is not None and run.is_batch(AiTarget.GEMINI) and supports_batch(model_name)
                         and not setting.get("no_batch"))

        # 진행 중 요청의 추정 비용을 잡아 두어 동시 요청이 비용 상한을 크게 넘지 않게 한다
        reserved = usage.estimate_cost(model_name, len(system_instruction or ""), len(message or ""), use_batch)
        if run is not None:
            run.reserve(reserved, AiTarget.GEMINI)
        try:
            if use_batch:
                key = self._get_target_key(cur_used_key)
                response = await self._get_batch_collector(client, key, model_name).submit(message, config_obj)
            else:
                response = await client.aio.models.generate_content(
                    model=model_name,
                    contents=message,
                    config=config_obj
                )
        finally:
            if run is not None:
                run.release(reserved, AiTarget.GEMINI)
        usage.record(model_name, getattr(response, "usage_metadata", None), use_batch, target=AiTarget.GEMINI)

        return to_ai_response(response)

    def is_batch_unavailable_error(self, err: Exception) -> bool:
        return isinstance(err, GeminiBatchUnavailableError)

    # 선불 크레딧 소진·월 지출 한도. 일반 429 문구에도 'billing details'가 들어가므로 'billing' 단어로는 판정하지 않는다.
    _BILLING_WORDS = ("prepayment credits", "credits are depleted", "spending cap")

    def is_billing_error(self, err: Exception) -> bool:
        msg = str(err).lower()
        return any(k in msg for k in self._BILLING_WORDS)

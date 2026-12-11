import re
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


class AiResponse:
    def __init__(self, text: str, raw_response: Any = None, reason: str = ""):
        self.text = text or ""
        self.raw_response = raw_response
        # 빈 응답일 때 그 이유 (예: "입력 차단: PROHIBITED_CONTENT"). 로그에 남긴다.
        self.reason = reason or ""

    def __str__(self) -> str:
        return self.text

    def __bool__(self) -> bool:
        return bool(self.text)


class ProviderError(RuntimeError):
    """상태 코드를 담은 공급자 오류 (Ollama 처럼 SDK 예외가 없는 경우).

    fatal=True: 재시도로 풀리지 않음. too_long=True: 같은 크기로 다시 보내지 말고 바로 나눈다.
    timeout=True: 응답 시간 초과(too_long과 함께 쓰며, 나눠도 계속 시간 초과면 분할을 멈춘다).
    """

    def __init__(self, message: str, status_code: Optional[int] = None, fatal: bool = False,
                 too_long: bool = False, timeout: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.fatal = fatal
        self.too_long = too_long
        self.timeout = timeout


class BaseAiModel(ABC):
    def __init__(self, api_key: str = ""):
        self.api_key = api_key.strip() if api_key else ""

    def set_api(self, api_key: str):
        self.api_key = api_key.strip() if api_key else ""

    def refresh_client(self, api_key: Optional[str] = None):
        pass

    def get_raw_client(self, api_key: Optional[str] = None) -> Any:
        return None

    def list_models(self, api_key: Optional[str] = None) -> List[str]:
        return []

    def SetLogin(self, api_key: Optional[str] = None, **kwargs) -> bool:
        return False

    def check_login(self, api_key: Optional[str] = None, verify: bool = False) -> bool:
        return bool((api_key if api_key is not None else self.api_key).strip())

    @abstractmethod
    async def send_text(self, message: str, setting: Optional[Dict[str, Any]] = None) -> AiResponse:
        pass

    def is_rate_limit_error(self, err: Exception) -> bool:
        code = self._status_code(err)
        if code is not None and code != 429 and code >= 400:
            return False  # 상태 코드가 있으면 그걸 믿는다: 메시지 속 숫자 '429'(요청 ID 등)에 속지 않게
        msg = str(err).lower()
        return any(k in msg for k in ("429", "resource_exhausted", "quota", "rate limit", "rate_limit", "exhausted"))

    def extract_retry_delay(self, err: Exception) -> float:
        import re
        err_str = str(err)
        m = re.search(r"retryDelay':\s*'(\d+)s'", err_str)
        if m:
            return float(m.group(1)) + 2.0
        m2 = re.search(r"retry in (\d+(\.\d+)?)s", err_str)
        if m2:
            return float(m2.group(1)) + 2.0
        return 45.0

    def _status_code(self, err: Exception) -> Optional[int]:
        for attr in ("status_code", "code"):
            val = getattr(err, attr, None)
            if isinstance(val, int):
                return val
        return None

    def is_auth_error(self, err: Exception) -> bool:
        """키 자체가 무효/권한 없음(키를 바꿔야 해결되는 오류)."""
        if self._status_code(err) in (401, 403):
            return True
        if any(c.__name__ == "RefreshError" for c in type(err).__mro__):  # Vertex 서비스 계정 인증 갱신 실패
            return True
        msg = str(err).lower()
        return any(k in msg for k in ("invalid_grant", "api_key_invalid", "api key not valid", "permission_denied", "unauthenticated", "invalid x-api-key"))

    def is_permanent_auth_error(self, err: Exception) -> bool:
        """키가 확실히 무효(401/API_KEY_INVALID). 403(권한 없음)은 키 외 원인도 있어 False."""
        if self._status_code(err) == 401:
            return True
        msg = str(err).lower()
        return any(k in msg for k in ("api_key_invalid", "api key not valid", "unauthenticated", "invalid x-api-key",
                                      "reported as leaked"))

    def is_billing_error(self, err: Exception) -> bool:
        """크레딧/잔액 소진(충전 전에는 어떤 재시도로도 풀리지 않는 오류)."""
        return False

    def is_batch_unavailable_error(self, err: Exception) -> bool:
        """이 키로는 배치 API를 쓸 수 없음(결제 미연결 등). 재시도·분할로 풀리지 않는다."""
        return False

    def is_daily_quota_error(self, err: Exception) -> bool:
        """일일 할당량 소진(쿨다운으로는 풀리지 않는 rate limit)."""
        msg = str(err).lower()
        if "perday" in msg or "per day" in msg:
            return True
        # 'limit: 0': 이 키(프로젝트)에는 이 모델 할당량이 아예 없다(무료 등급 미지원 모델 등). 기다려도 풀리지 않는다.
        return re.search(r"\blimit:\s*0\b", msg) is not None

    OVERLOAD_STATUS = (500, 502, 503, 504, 529)
    _OVERLOAD_WORDS = ("503 unavailable", "'unavailable'", "high demand", "overloaded", "504 deadline",
                       "502 bad gateway", "500 internal", "'internal'", "internal error",
                       "internal server error")

    # 500이지만 서버 혼잡이 아닌 오류: 같은 입력이면 기다려도 같은 결과다 (Ollama가 같은 토큰을 반복 생성해 중단)
    _NOT_OVERLOAD_WORDS = ("token repeat limit",)

    def is_overload_error(self, err: Exception) -> bool:
        """서버 쪽 일시 장애·혼잡(5xx, Claude 529). 키·원문과 무관해 기다리면 풀린다: 청크를 나눠도 소용없다."""
        msg = str(err).lower()
        if any(k in msg for k in self._NOT_OVERLOAD_WORDS):
            return False
        code = self._status_code(err)
        if code is None:
            code = getattr(err, "status", None) if isinstance(getattr(err, "status", None), int) else None
        if code in self.OVERLOAD_STATUS:
            return True
        return any(k in msg for k in self._OVERLOAD_WORDS)

    _BUSY_WORDS = ("high demand", "overloaded", "unavailable")

    def is_busy_error(self, err: Exception) -> bool:
        """확실한 혼잡(503·529). 500·504는 원문이 너무 길어서일 수도 있어 여기에 넣지 않는다."""
        if self._status_code(err) in (503, 529):
            return True
        msg = str(err).lower()
        return any(k in msg for k in self._BUSY_WORDS)

    _FATAL_WORDS = ("failed_precondition", "location is not supported", "user location",
                    "not available in your country", "requires more system memory",
                    "model not found", "is not found for api version", "publisher model",
                    "model does not exist", "no such model", "has been deprecated")

    def is_fatal_error(self, err: Exception) -> bool:
        """재시도·분할로 풀리지 않는 오류(모델 없음 404, 지역 미지원, 로컬 서버 메모리 부족 등)."""
        if getattr(err, "fatal", False):
            return True
        if self._status_code(err) == 404:
            return True
        msg = str(err).lower()
        if "not_found" in msg and "model" in msg:
            return True
        return any(k in msg for k in self._FATAL_WORDS)

    _TOO_LONG_WORDS = ("prompt is too long", "input token count", "exceeds the maximum number of tokens",
                       "context length", "context_length", "maximum context", "request too large",
                       "request_too_large", "too many tokens", "exceed context limit",
                       "decrease input length", "출력 한도")

    def is_too_long_error(self, err: Exception) -> bool:
        """요청이 너무 크거나 응답이 출력 한도에서 잘림: 같은 크기로 다시 보내도 소용없고 바로 나눠야 한다."""
        if self._status_code(err) == 413 or getattr(err, "too_long", False):
            return True
        if any(c.__name__ == "GeminiMaxTokensError" for c in type(err).__mro__):
            return True
        msg = str(err).lower()
        return any(k in msg for k in self._TOO_LONG_WORDS)

    _CONN_TYPES = {"ClientConnectorError", "ClientOSError", "ServerDisconnectedError", "ConnectError",
                   "ConnectTimeout", "ReadTimeout", "RemoteProtocolError", "APIConnectionError",
                   "SSLError", "ConnectionError", "TimeoutError"}
    _CONN_WORDS = ("connector is closed", "clientconnectorerror", "connection reset", "cannot connect to host",
                   "getaddrinfo", "name or service not known", "forcibly closed", "connection refused",
                   "connection aborted", "server disconnected", "certificate_verify_failed", "ssl:")

    # 이름이 흔해서(selenium에도 TimeoutException이 있다) HTTP 라이브러리 예외일 때만 연결 오류로 본다
    _HTTP_LIB_CONN_TYPES = {"TimeoutException", "NetworkError", "ClientConnectionError", "ClientPayloadError"}
    _HTTP_LIBS = {"httpx", "httpx2", "aiohttp", "httpcore", "httpcore2"}

    def is_connection_error(self, err: Exception) -> bool:
        """네트워크·SSL·타임아웃 (예외 종류로 먼저 본다: 메시지는 SDK마다 다르다)."""
        mro = type(err).__mro__
        if {c.__name__ for c in mro} & self._CONN_TYPES:
            return True
        if any(c.__name__ in self._HTTP_LIB_CONN_TYPES and (c.__module__ or "").split(".")[0] in self._HTTP_LIBS
               for c in mro):
            return True
        msg = str(err).lower()
        return any(k in msg for k in self._CONN_WORDS)
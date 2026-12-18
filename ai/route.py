import asyncio
import hashlib
import inspect
from typing import Any, Dict, List, Optional, Tuple

from .registry import ALL_PARAMS, AiRegistry, register_ai
from .targets import AiTarget
from .models.base import BaseAiModel, AiResponse
from . import models
from system import events


def _enum_name(val):
    if val is None:
        return None
    name = getattr(val, "name", None)
    return str(name if name is not None else val)


def _is_batch(target, model_name, setting) -> bool:
    """이 요청이 배치 API로 나가는지 (각 모델의 use_batch 판단과 같은 조건)."""
    try:
        from . import usage
        run = usage.current_run()
        if run is None or setting.get("no_batch") or not run.is_batch(target):
            return False
        if int(target) == int(AiTarget.GEMINI):
            return str(model_name or "").strip().lower().startswith("gemini")
        return int(target) == int(AiTarget.CLAUDE)
    except Exception:
        return False


def _key_tag(key):
    """어떤 API 키로 보냈는지 구분하는 6자리 해시 (키 자체는 남기지 않는다)."""
    key = (key or "").strip() if isinstance(key, str) else ""
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:6] if key else None


def _finish_info(response):
    """응답이 왜 끝났는지 (이벤트 로그용): 정상 종료·출력 한도·검열·빈 응답을 구분한다. 실패해도 비워 둔다."""
    info = {}
    try:
        if not getattr(response, "text", ""):
            info["empty"] = True
        why = getattr(response, "reason", "")
        if why:
            info["why"] = str(why)[:200]
        raw = getattr(response, "raw_response", None)
        if raw is None:
            return info
        if isinstance(raw, dict):   # Ollama 등
            info["finish"] = raw.get("done_reason") or raw.get("stop_reason")
            return {k: v for k, v in info.items() if v is not None}
        stop = getattr(raw, "stop_reason", None)          # Claude
        if stop is not None:
            info["finish"] = _enum_name(stop)
        cands = getattr(raw, "candidates", None)          # Gemini·Vertex
        if cands:
            info["finish"] = _enum_name(getattr(cands[0], "finish_reason", None))
        block = _enum_name(getattr(getattr(raw, "prompt_feedback", None), "block_reason", None))
        if block:
            info["blocked"] = block
    except Exception:
        pass
    return {k: v for k, v in info.items() if v is not None}


class _AiRouteMeta(type):
    @property
    def DEFAULT_TARGET(cls) -> int:
        return AiRegistry.get_default_target()

    @property
    def DEFAULT_MODEL(cls) -> str:
        info = AiRegistry.get(cls.DEFAULT_TARGET)
        return info.default_model if info else "gemini-3.5-flash-lite"

    @property
    def TARGET_NAMES(cls) -> Dict[int, str]:
        return {t: info.name for t, info in AiRegistry.get_all().items()}

    @property
    def POPULAR_MODELS_BY_TARGET(cls) -> Dict[int, List[str]]:
        return {t: info.popular_models for t, info in AiRegistry.get_all().items()}

    @property
    def DEFAULT_CONFIGS_BY_TARGET(cls) -> Dict[int, Dict[str, Any]]:
        return {t: info.default_config for t, info in AiRegistry.get_all().items()}


class AiRoute(metaclass=_AiRouteMeta):

    @classmethod
    def fetch_models(cls, api_key: str = "", target: Optional[int] = None) -> List[str]:
        t = cls.DEFAULT_TARGET if target is None else int(target)
        route = cls(ai_target=t, api=api_key)
        adapter = route.get_model(t)
        try:
            models_list = adapter.list_models(api_key)
            if models_list:
                return models_list
        except Exception:
            pass
        return cls.get_popular_models(t)

    @classmethod
    def get_storage_keys(cls, target: int) -> Tuple[str, str, str]:
        t = int(target)
        if t == cls.DEFAULT_TARGET:
            return "api", "api_keys", "api_index"
        name = cls.get_target_name(t).lower().replace(" ", "_")
        return f"api_{name}", f"api_keys_{name}", f"api_index_{name}"

    @classmethod
    def detect_target(cls, model_name: str) -> int:
        return AiRegistry.detect_target(model_name)

    @classmethod
    def requires_key(cls, target: int) -> bool:
        """API 키가 필요한 타깃인지 (Ollama/Playground는 False)."""
        info = AiRegistry.get(target)
        return info.requires_key if info else True

    @classmethod
    def get_target_name(cls, target: int) -> str:
        info = AiRegistry.get(target)
        return info.name if info else "AI"

    @classmethod
    def get_default_model(cls, target: Optional[int] = None) -> str:
        t = cls.DEFAULT_TARGET if target is None else int(target)
        info = AiRegistry.get(t)
        return info.default_model if info else cls.DEFAULT_MODEL

    @classmethod
    def get_default_config(cls, target: Optional[int] = None) -> dict:
        t = cls.DEFAULT_TARGET if target is None else int(target)
        info = AiRegistry.get(t)
        if info and info.default_config:
            return dict(info.default_config)
        return {
            "rpm": 15,
            "temperature": 0.1,
            "concurrency": 4,
            "br_start": 0,
            "isno_x": False,
            "thinking_budget": "기본값"
        }

    @classmethod
    def get_used_params(cls, target: Optional[int] = None) -> frozenset:
        """해당 타깃이 실제로 사용하는 매개변수 키 집합 (기본: 전체)."""
        t = cls.DEFAULT_TARGET if target is None else int(target)
        info = AiRegistry.get(t)
        return info.used_params if info else ALL_PARAMS

    @classmethod
    def get_popular_models(cls, target: Optional[int] = None) -> List[str]:
        if target is not None:
            info = AiRegistry.get(int(target))
            return list(info.popular_models) if info else []

        merged = []
        for info in AiRegistry.get_all().values():
            for m in info.popular_models:
                if m not in merged:
                    merged.append(m)
        return merged

    def __init__(self, ai_target: Optional[int] = None, api: str = ""):
        self.ai_target = AiRoute.DEFAULT_TARGET if ai_target is None else int(ai_target)
        self.api = api.strip() if api else ""
        self._models: Dict[int, BaseAiModel] = {}
        self._init_target(self.ai_target)

    def _init_target(self, target: int):
        target = int(target)
        if target not in self._models:
            info = AiRegistry.get(target)
            if info:
                self._models[target] = info.model_class(api_key=self.api)
            else:
                def_target = AiRoute.DEFAULT_TARGET
                def_info = AiRegistry.get(def_target)
                if def_info:
                    self._models[def_target] = def_info.model_class(api_key=self.api)

    def set_target(self, ai_target: int):
        self.ai_target = int(ai_target)
        self._init_target(self.ai_target)
        if self.api and self.ai_target in self._models:
            self._models[self.ai_target].set_api(self.api)

    def set_api(self, api: str):
        self.api = api.strip() if api else ""
        for model in self._models.values():
            model.set_api(self.api)

    def get_model(self, target: Optional[int] = None) -> BaseAiModel:
        t = self.ai_target if target is None else int(target)
        self._init_target(t)
        if t in self._models:
            return self._models[t]
        return self._models[AiRoute.DEFAULT_TARGET]

    def refresh_client(self, api_key: Optional[str] = None, session_id: Optional[str] = None, target: Optional[int] = None):
        model = self.get_model(target)
        try:
            params = inspect.signature(model.refresh_client).parameters
            if "session_id" in params:
                return model.refresh_client(api_key, session_id=session_id)
        except Exception:
            pass
        return model.refresh_client(api_key)

    def get_raw_client(self, api_key: Optional[str] = None, target: Optional[int] = None) -> Any:
        return self.get_model(target).get_raw_client(api_key)

    async def send_text(self, message: str, setting: Optional[Dict[str, Any]] = None) -> AiResponse:
        setting = setting or {}
        model_name = setting.get("model_name", self.get_default_model(self.ai_target))
        target = setting.get("ai_target")
        if target is None:
            target = self.detect_target(model_name)

        model = self.get_model(target)
        # 모든 AI 요청의 시작·끝을 짝으로 남긴다: end가 없는 요청 = 아직 응답을 기다리는 중
        with events.span("ai.req", target=int(target), model=model_name, in_chars=len(message or ""),
                         batch=_is_batch(target, model_name, setting) or None,
                         key=_key_tag(setting.get("api_key", getattr(model, "api_key", None)))) as sp:
            response = await model.send_text(message, setting)
            text = getattr(response, "text", None)
            sp["out_chars"] = len(text) if isinstance(text, str) else 0
            sp.update(_finish_info(response))
            return response

    def send_text_sync(self, message: str, setting: Optional[Dict[str, Any]] = None) -> AiResponse:
        return asyncio.run(self.send_text(message, setting))

    def is_rate_limit_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_rate_limit_error(err)

    def extract_retry_delay(self, err: Exception, target: Optional[int] = None) -> float:
        return self.get_model(target).extract_retry_delay(err)

    def is_busy_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_busy_error(err)

    def is_fatal_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_fatal_error(err)

    def is_too_long_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_too_long_error(err)

    def is_overload_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_overload_error(err)

    def is_connection_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_connection_error(err)

    def is_auth_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_auth_error(err)

    def is_permanent_auth_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_permanent_auth_error(err)

    def is_daily_quota_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_daily_quota_error(err)

    def is_billing_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_billing_error(err)

    def is_batch_unavailable_error(self, err: Exception, target: Optional[int] = None) -> bool:
        return self.get_model(target).is_batch_unavailable_error(err)
    
    def SetLogin(self, api_key: Optional[str] = None, target: Optional[int] = None, **kwargs) -> bool:
        model = self.get_model(target)
        if api_key is not None:
            model.set_api(api_key)
        return model.SetLogin(api_key=api_key, **kwargs)

    def check_login(self, api_key: Optional[str] = None, target: Optional[int] = None, verify: bool = False) -> bool:
        return self.get_model(target).check_login(api_key=api_key, verify=verify)
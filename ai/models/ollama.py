
import asyncio
import json
import requests
from typing import Any, Dict, List, Optional
import subprocess

from ai.registry import register_ai
from ai.targets import AiTarget
from system import events
from .base import BaseAiModel, AiResponse, ProviderError


OLLAMA_TIMEOUT = 600
OLLAMA_MIN_PREDICT = 8192
REPEAT_RETRY_TEMP_BUMP = 0.3   # 반복 생성으로 중단됐을 때 한 번 더 보낼 때 올리는 온도
REPEAT_RETRY_PENALTY = 1.2     # 그때 켜는 반복 억제 (Ollama 기본 1.1)


def _is_refused(err: Exception) -> bool:
    """서버가 아예 떠 있지 않음(연결 거부·연결 시간 초과). 생성 도중 끊긴 것과 구분한다."""
    if isinstance(err, requests.exceptions.ConnectTimeout):
        return True
    msg = str(err).lower()
    return any(k in msg for k in ("newconnectionerror", "failed to establish", "connection refused",
                                  "actively refused"))


@register_ai(
    target=AiTarget.OLLAMA,
    name="Ollama",
    requires_key=False,
    default_model="translategemma:12b",
    popular_models=[
        "translategemma:12b",
        "translategemma:27b",
        
        "gemma4:12b",
        "gemma4:26b",
        "gemma4:31b",
        "gemma4:e4b",
        "gemma4:e2b",
        
        "MedAIBase/Tencent-HY-MT1.5:7b",

        "deepseek-v2:16b",
        "deepseek-r1:14b",
        "deepseek-r1:32b",
        
        "gpt-oss:20b",
        
    ],
    patterns=[
        "translategemma",
        "hy-mt",
        "deepseek",
        "qwen",
        "gemma",
        "exaone",
        "translate",
        ":"
    ],
    matcher=lambda m: ":" in m or any(k in m.lower() for k in (
        "translategemma", "hy-mt", "deepseek", "qwen",
        "gemma", "exaone", "translate", "ollama"
    )),
    default_config={
        "rpm": 60,
        "temperature": 0.1,
        "concurrency": 1,
        "br_start": 0,
        "isno_x": False,
        "thinking_budget": "기본값"
    },
    # 번역에는 추론이 필요 없어 payload에서 think=False로 끄므로 추론 설정은 숨긴다
    used_params={"rpm", "temperature", "concurrency", "br_start", "isno_x"},
)
class OllamaModel(BaseAiModel):
    def __init__(self, api_key: str = "", base_url: Optional[str] = None):
        super().__init__(api_key)
        self.base_url = (base_url or "http://localhost:11434").rstrip("/")

    def _get_base_url(self) -> str:
        try:
            from system.load_save import load_data
            data = load_data()
            url = str(data.get("ollama_url", "")).strip()
            if url:
                return url.rstrip("/")
        except Exception:
            pass
        return self.base_url
    
    def list_models(self, _) -> List[str]:
        try:
            result = subprocess.run(
                ['ollama', 'list'], capture_output=True, text=True, check=True
            )

            lines = result.stdout.strip().split('\n')
            models = []
            for line in lines[1:]:
                parts = line.split()
                if len(parts) >= 4:
                    models.append(parts[0])

            return models
        except:
            return []

    async def send_text(self, message: str, setting: Optional[Dict[str, Any]] = None) -> AiResponse:
        setting = setting or {}
        model_name = setting.get("model_name", "qwen3.5:9b")
        system_instruction = setting.get("system_instruction", "")
        temperature = setting.get("temperature", 0.1)
        top_p = setting.get("top_p", 0.8)

        url = f"{self._get_base_url()}/api/generate"
        payload = {
            "model": model_name,
            "prompt": message,
            "stream": False,
            "options": {
                "temperature": temperature,
                "top_p": top_p,
                # 무한(-1)이면 반복 루프에 빠졌을 때 600초 타임아웃까지 생성한다. 넉넉한 상한을 두어 'length'로 끝나게 한다.
                "num_predict": max(OLLAMA_MIN_PREDICT, len(message or "") * 4)
            }
        }
        if system_instruction:
            payload["system"] = system_instruction
        # qwen3.5 같은 추론(thinking) 모델은 기본으로 추론을 켜서 num_predict를 추론 토큰으로 다 쓰고
        # 번역문 없이 'length'로 끝난다(한 문장도 1500토큰 추론). 번역에는 추론이 필요 없으니 끈다.
        payload["think"] = False

        events.client_once(AiTarget.OLLAMA, http_timeout=OLLAMA_TIMEOUT, sdk_retry="none")   # requests 직접 호출: SDK 재시도 없음

        def _post():
            resp = requests.post(url, json=payload, timeout=OLLAMA_TIMEOUT)
            if resp.status_code == 400 and "think" in (resp.text or "").lower() and "think" in payload:
                # 'think'를 모르는 오래된 Ollama나 끌 수 없는 모델: 옵션 없이 한 번 더 보낸다
                payload.pop("think", None)
                resp = requests.post(url, json=payload, timeout=OLLAMA_TIMEOUT)
            return resp

        def _send():
            try:
                return _post()
            except requests.exceptions.ReadTimeout:
                # 로컬 모델이 이 크기를 제한 시간 안에 못 끝냄: 같은 크기로 다시 보내지 않고 나눈다
                raise ProviderError(f"Ollama 응답 시간 초과 ({OLLAMA_TIMEOUT}초)", too_long=True, timeout=True)
            except requests.exceptions.ConnectionError as e:
                if _is_refused(e):
                    raise ProviderError("로컬 Ollama 서버에 연결할 수 없습니다. Ollama 서버를 실행하세요.", fatal=True)
                raise  # 생성 도중 끊김(서버 재시작 등): 연결 재시도 경로로

        def _call():
            resp = _send()
            if resp.status_code == 500 and "token repeat" in (resp.text or "").lower():
                # 모델이 같은 토큰을 반복하다 중단됐다: 같은 설정으로 다시 보내면 또 반복한다.
                # 온도를 올리고 반복 억제를 켜서 한 번만 다시 보낸다 (실패하면 아래에서 오류로 넘긴다)
                opts = payload["options"]
                opts["temperature"] = max(float(opts.get("temperature") or 0), 0.0) + REPEAT_RETRY_TEMP_BUMP
                opts["repeat_penalty"] = REPEAT_RETRY_PENALTY
                resp = _send()
            if resp.status_code != 200:
                # 404: 모델을 받지 않음(ollama pull 필요) → fatal 판별, 503: 서버 바쁨 → 혼잡
                raise ProviderError(f"Ollama 오류 ({resp.status_code}): {resp.text}", status_code=resp.status_code)
            data = resp.json()
            if data.get("done_reason") == "length":
                raise ProviderError("Ollama 응답이 생성 한도(num_predict/컨텍스트)에 도달해 잘렸습니다 (출력 한도)", too_long=True)
            return data.get("response", "")

        text = await asyncio.to_thread(_call)
        return AiResponse(text=text)

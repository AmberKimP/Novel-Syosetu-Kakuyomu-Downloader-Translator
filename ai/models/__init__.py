from .base import BaseAiModel, AiResponse
from .ollama import OllamaModel
from .gemini import GeminiModel
from .playground import PlaygroundModel
#from .vertex import VertexModel #아직 테스트 안 함.

__all__ = ["BaseAiModel", "AiResponse", "OllamaModel", "GeminiModel", "PlaygroundModel"]

try:
    from .claude import ClaudeModel
    __all__.append("ClaudeModel")
except ImportError as _e:  # anthropic 패키지가 없으면 Claude 타깃만 비활성화
    print(f"[AI] Claude 비활성화 (anthropic 패키지 필요): {_e}")

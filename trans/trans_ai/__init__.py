import sys
from . import config
from .config import (
    API,
    API_KEYS,
    API_INDEX,
    AI_TARGET,
    MODEL_NAME,
    CUSTOM_AI_PROMPT,
    MAX_RETRIES,
    MAX_SPLIT_DEPTH,
    ONE_MAX,
    AUTO_NEW_TERMS,
    CLAUDE_BUDGET_USD,
    CLAUDE_BATCH,
    GEMINI_BATCH,
    BUDGET_INCLUDE_GEMINI,
    USE_ADVANCED_CENSOR,
    CENSOR_SHUFFLE,
    CENSOR_EXTRACT_MODE,
    CENSOR_PAPAGO,
    CENSOR_OLLAMA,
    CENSOR_OLLAMA_MODEL,
    IMG_TAG_PATTERN,
    ai_route,
    set_ai_target,
    set_api_key,
    set_api_keys,
    set_api_index,
    set_target_keys,
    get_keys,
    get_active_key,
    get_usable_keys,
    persist_key_state,
    get_active_index,
    switch_to_next_api_key,
    switch_api_key_safe,
    set_cooldown,
    get_cooldown_remaining,
    wait_cooldown,
    get_client,
    refresh_client,
    rest,
    client,
    extract_glossary
)

from .novel_translator import TransAi_All, TransAi_Multi
from .json_translator import TransAi_From_Json
from .change_translator import Change_file

_CONFIG_VARS = {
    'API',
    'API_KEYS',
    'API_INDEX',
    'AI_TARGET',
    'MODEL_NAME',
    'CUSTOM_AI_PROMPT',
    'MAX_RETRIES',
    'MAX_SPLIT_DEPTH',
    'ONE_MAX',
    'AUTO_NEW_TERMS',
    'CLAUDE_BUDGET_USD',
    'CLAUDE_BATCH',
    'GEMINI_BATCH',
    'BUDGET_INCLUDE_GEMINI',
    'USE_ADVANCED_CENSOR',
    'CENSOR_SHUFFLE',
    'CENSOR_EXTRACT_MODE',
    'CENSOR_PAPAGO',
    'CENSOR_OLLAMA',
    'CENSOR_OLLAMA_MODEL',
    'ai_route',
    'set_ai_target',
    'set_api_key',
    'set_api_keys',
    'set_api_index',
    'set_target_keys',
    'get_keys',
    'get_active_key',
    'get_usable_keys',
    'persist_key_state',
    'get_active_index',
    'switch_to_next_api_key',
    'switch_api_key_safe',
    'set_cooldown',
    'get_cooldown_remaining',
    'wait_cooldown',
    'get_client',
    'refresh_client',
    'rest',
    'client',
}


class _TransAiModule(sys.modules[__name__].__class__):
    def __getattr__(self, name):
        if name in _CONFIG_VARS:
            return getattr(config, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        if name in _CONFIG_VARS:
            setattr(config, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _TransAiModule
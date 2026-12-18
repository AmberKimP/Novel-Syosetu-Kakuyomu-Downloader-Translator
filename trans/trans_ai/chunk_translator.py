from app_state import state

import os
import asyncio
import time
import weakref
import contextvars
import re

from ai import AiRoute, AiTarget
from ai import usage as ai_usage
from system import events
from system.trans_log import summarize_api_error
from trans.prom import (
    SPLIT_PROMPT_RULE,
    SPLIT_PROMPT_RULE_MINI,
    SYSTEM_PROMPT_NO_SPLIT,
    SYSTEM_PROMPT_RAW,
    SYSTEM_PROMPT_NO_SPLIT_MINI,
    SYSTEM_PROMPT_RAW_MINI,
    GLOSSARY_CONTEXT_MINI,
    IMG_PROMPT_RULE,
    RUBY_PROMPT_RULE,
    CENSOR_PROMPT_RULE,
    GLOSSARY_CONTEXT,
    NEW_TERMS_PROMPT_RULE
)
from trans.prompt_sanitizer import (
    assemble_final_text,
    prepare_for_ratio_check,
    x_making,
    make_statrt_stain,
    check_statrt_stain
)
from trans.trans_ai_utils import (
    JP_PATTERN,
    get_japanese_ratio,
    build_dynamic_glossary,
    restore_img_placeholders,
    ruby_to_trans_format,
    trans_format_to_ruby,
    IMG_PLACEHOLDER
)
from . import config
from .config import ForceStopException
from .chunk_utils import (
    _is_stopped, adjust_split_mid, peel_edge_delimiters, delimiter_split_index,
    load_piece, save_piece, load_split, save_split, too_much_japanese,
)

# 서버 혼잡(503 등): 시도 횟수에 넣지 않고 점점 길게 기다린다. 청크를 나눠도 풀리지 않으므로 나누지 않는다.
OVERLOAD_BASE_WAIT = 10.0      # 첫 대기(초), 이후 2배씩
OVERLOAD_MAX_WAIT = 300.0      # 한 번 대기 최대(초)
OVERLOAD_MAX_RETRIES = 6       # 이만큼 기다려도 계속 혼잡이면 이 청크는 번역 실패로 남긴다 (약 10분)
SOFT_OVERLOAD_WAITS = 2        # 500·504(원문이 너무 길어서일 수도 있음)는 이만큼만 기다리고 일반 재시도·분할로 넘긴다
# 같은 청크가 503(혼잡)을 이만큼 연달아 맞으면, 키가 여럿일 때 다음 대기 뒤에는 다른 키로 보낸다.
# 503은 대개 모델 전체 혼잡이라 키를 바꿔도 같지만, 한 프로젝트(키)에만 503이 몰리거나 무료·유료 키가 섞인 경우에는 도움이 된다.
# 대기 시간은 그대로 두므로(바꿔도 바로 보내지 않음) 전체 혼잡일 때 요청이 늘지 않는다. 키를 막아 두지는 않는다.
OVERLOAD_SWITCH_KEY_AFTER = 2
CONN_MAX_RETRIES = 5           # 연결 오류 재연결 최대 횟수: 넘으면 이 AI를 멈춘다(인터넷·방화벽·로컬 서버 확인)
RATE_LIMIT_MAX_WAITS = 10      # 요청 한도(429) 대기 최대 횟수: 시도 횟수·분할에는 넣지 않는다


class ChunkFailedError(RuntimeError):
    """이 청크를 번역하지 못함. 원문(일본어)으로 채우지 않고 번역 실패로 남긴다(다시 실행하면 재번역)."""


class ServerOverloadError(ChunkFailedError):
    """서버 혼잡이 계속돼 포기한 청크."""


class CensorBlockedError(ChunkFailedError):
    """나눠도 검열 차단(빈 응답)이 계속돼 포기한 청크. 같은 원문은 다시 보내도 막힐 가능성이 크다."""


def _err_text(e):
    """로그용 오류 문구: 메시지가 비면(asyncio.TimeoutError 등) 예외 이름이라도 남긴다."""
    text = str(e).strip()
    brief = summarize_api_error(text)
    if brief:
        return brief
    return f'{type(e).__name__}: {text}' if text else type(e).__name__


_ERR_CODE_FIELD_RE = re.compile(r"""['"]code['"]\s*:\s*(\d{3})""")
_ERR_CODE_LEAD_RE = re.compile(r"""^\s*(\d{3})\b""")
_ERR_MSG_RE = re.compile(r"""['"]message['"]\s*:\s*(?:'([^']*)'|"([^"]*)")""")


def _short_err(e, limit=160):
    """서버 혼잡처럼 자주 찍히는 오류는 상태 코드와 메시지만 남긴다 (오류 JSON 전체가 줄마다 들어가 로그가 커지지 않게)."""
    text = ' '.join(str(e).split())
    brief = summarize_api_error(text)
    if brief:
        return brief
    m = _ERR_MSG_RE.search(text)
    if m:
        code = _ERR_CODE_FIELD_RE.search(text) or _ERR_CODE_LEAD_RE.search(text)
        text = f'{code.group(1) + " " if code else ""}{m.group(1) if m.group(1) is not None else m.group(2)}'
    text = text or type(e).__name__
    return text[:limit] + ('…' if len(text) > limit else '')


_KANA_RUN = re.compile(r'[\u3040-\u30ff]{2,}')


def _reply_preview(text, limit=80):
    """실패한 응답을 로그에 남길 짧은 문구: 길이와 앞부분, 앞부분 뒤에 일본어가 남았으면 그 부분도
    (앞부분만 한국어라 '한글 4%'가 왜 나왔는지 로그로 알 수 없던 문제)."""
    t = ' '.join(str(text or '').split())
    out = f'[응답 {len(str(text or ""))}자: "{t[:limit]}{"…" if len(t) > limit else ""}"'
    m = _KANA_RUN.search(t, limit)
    if m and not _KANA_RUN.search(t[:limit]):
        start = max(limit, m.start() - 10)
        out += f' / {start}자째부터 일본어: "{t[start:start + 50]}…"'
    return out + ']'


def _depth_tag(depth, piece_path=''):
    """로그의 분할 단계 표시: 나눈 조각이면 어느 쪽인지(a=앞, b=뒤)를 붙인다. 예: 2-ab = 앞 조각의 뒤 조각."""
    return f'{depth}-{piece_path}' if piece_path else f'{depth}'


_CENSOR_FINISH = ('SAFETY', 'RECITATION', 'PROHIBITED', 'BLOCKLIST', 'SPII')
INPUT_BLOCKED_PREFIX = '입력 차단'   # ai/models/gemini.py 가 입력 자체가 막힌 빈 응답에 붙이는 이유


def _looks_censored(reason):
    """빈 응답의 이유가 검열·차단 계열인가. 이유가 없거나 입력 차단·거절·필터면 그렇다고 본다.
    생성이 다른 이유(OTHER 등)로 멈춘 것은 아니다 (MAX_TOKENS는 모델 쪽에서 예외로 바뀐다)."""
    r = str(reason or '')
    if r.startswith('출력 중단: '):
        return any(k in r for k in _CENSOR_FINISH)
    return True


def _keeps_sibling(err):
    """분할한 한쪽 조각이 이 오류로 실패해도 다른 쪽은 끝까지 번역해 저장해 둘 것인가.

    검열 차단·분할 한계처럼 그 조각만의 문제면 그렇다. 서버 혼잡은 다른 쪽도 같이 막히므로 바로 멈춘다."""
    return isinstance(err, ChunkFailedError) and not isinstance(err, ServerOverloadError)


def _halt(ai_target, reason):
    """이 AI의 남은 요청을 모두 멈춘다(다른 AI가 있으면 그쪽이 이어 받는다). 처음 멈춘 호출이면 True.
    검열 차단 조각의 Ollama 대체 번역 중이면 Ollama 워커는 두고 이번 실행의 대체 번역만 끈다."""
    run = ai_usage.current_run()
    if _IN_OLLAMA_FALLBACK.get():
        if run is None or run in _OLLAMA_FALLBACK_OFF:
            return False
        _OLLAMA_FALLBACK_OFF.add(run)
        return True
    return run.halt(ai_target, reason) if run is not None else True


# 분할 한계에서도 번역하지 못한 조각은 번역 실패로 남긴다. 다만 일본어가 이만큼 이하인 짧은 조각(노래 가사·이름 몇 줄 등)은
# 원문 그대로 두고 넘어간다: 실패로 남기면 그 조각 하나 때문에 청크 전체가 실행할 때마다 실패한다.
# 검증의 남은 일본어 글자 수 허용치(validator.LENIENT_MAX_JP_CHARS)와 같은 크기다.
KEEP_ORIGINAL_MAX_JP_CHARS = 80
FALLBACK_KEEP_MIN_KO = 85.0   # Ollama 대체 번역이 끝내 조건 미달이면, 한글이 이만큼 이상인 가장 나은 응답을 쓴다
UNTRANSLATED_MAX_KO = 5.0     # 한글이 이보다 적은 응답(원문을 그대로 돌려줌·빈 내용)은 같은 크기로 다시 보내지 않고 바로 나눈다

BLOCK_SPLIT_MAX_DEPTH = 3     # 검열(빈 응답) 때문에 나누는 최대 깊이: 더 잘게(1/16) 나누면 조각마다 붙는 고정 프롬프트가 원문보다 커진다
TIMEOUT_SPLIT_MAX_DEPTH = 2   # 응답 시간 초과로 나누는 최대 깊이: 그 뒤에도 시간 초과면 서버가 멈춘 것으로 보고 이 AI를 멈춘다
CONN_BASE_WAIT = 2.0          # 연결 오류 대기: 2·4·8·16·32초(합계 약 1분)로 늘려 짧은 Wi-Fi 끊김 정도는 버틴다
CONN_MAX_WAIT = 60.0


def conn_delay(hit):
    return min(CONN_MAX_WAIT, CONN_BASE_WAIT * (2 ** max(0, hit - 1)))


def _thinking_set(val):
    """추론 설정을 실제로 바꿨는가('기본값'이면 요청에 아무것도 넣지 않으므로 뺄 것도 없다)."""
    return val is not None and str(val).strip().upper() not in ('', '기본값', 'NONE', 'DEFAULT')


def overload_delay(hit):
    return min(OVERLOAD_MAX_WAIT, OVERLOAD_BASE_WAIT * (2 ** max(0, hit - 1)))


async def _sleep_unless_stopped(seconds, check, check_i):
    """seconds 동안 기다린다. 그사이 중지되면 False."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while True:
        if _is_stopped(check, check_i):
            return False
        left = end - loop.time()
        if left <= 0:
            return True
        await asyncio.sleep(min(1.0, left))
from .validator import get_ratio_thresholds, validate_translation_ratios, reset_or_retry_censor, LENIENT_MIN_KO, LENIENT_MAX_JP, lenient_max_jp_chars
from .new_terms import split_new_terms

_QUOTA_ID_RE = re.compile(r"""['"]quotaId['"]\s*:\s*['"]([^'"]+)['"]""")
_QUOTA_VALUE_RE = re.compile(r"""['"]quotaValue['"]\s*:\s*['"]?(\d+)""")


def rate_limit_detail(err, ai_target=None, key=None) -> str:
    """한도 오류의 원인을 로그용 짧은 문구로 만든다: 어느 키가 어떤 한도에 걸렸는지.

    Gemini/Vertex 429는 quotaId(예: GenerateRequestsPerDayPerProjectPerModel-FreeTier)와
    quotaValue를 알려 준다. PerDay/PerMinute, PerProject(키가 아니라 프로젝트 단위)인지 여기서 보인다.
    """
    parts = []
    try:
        keys = config.get_keys(ai_target)
        if key in keys:
            parts.append(f'[{keys.index(key)}]번 키')
    except Exception:
        pass
    text = str(err)
    ids = list(dict.fromkeys(_QUOTA_ID_RE.findall(text)))
    if ids:
        values = _QUOTA_VALUE_RE.findall(text)
        quota = ', '.join(ids)
        if len(ids) == 1 and values:
            quota += f' = {values[0]}'
        parts.append(f'한도: {quota}')
    else:
        msg = ' '.join(text.split())
        parts.append(f'오류: {msg[:200]}{"…" if len(msg) > 200 else ""}')
    return ' (' + ' / '.join(parts) + ')'


class _NullAsyncContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


async def _wait_budget(ai_target, prefix_log, log_callback, check, check_i):
    """이 AI로 요청해도 되는지 확인한다. 진행 중 요청 때문에 판단이 보류되면 끝날 때까지 기다린다.

    크레딧 소진으로 멈춘 AI이거나, 비용 상한이 걸린 AI가 상한에 도달하면 False:
    호출자는 이 청크를 보내지 않고 중단 처리한다(파이프라인이 다른 AI 워커로 넘길 수 있다).
    상한이 걸리지 않은 AI(무료·로컬 등)는 항상 True.
    """
    run = ai_usage.current_run()
    if run is None:
        return True
    if run.is_halted(ai_target):
        return False  # 사유는 halt를 처음 건 쪽이 이미 기록했다
    if not run.is_capped(ai_target):
        return True
    while True:
        state_ = run.budget_state()
        if state_ == 'ok':
            return True
        if state_ == 'exceeded':
            if run.claim_budget_notice() and log_callback and not (check_i and check_i()):
                log_callback(
                    f'{prefix_log} 중지: AI 비용 상한 ${run.budget_usd:g} 도달 (상한 대상 누적 약 ${run.capped_cost:.2f}) '
                    f'-> 이 AI로는 남은 청크를 요청하지 않습니다(다른 AI가 있으면 그쪽이 이어서 처리). '
                    f'[설정 -> 유료 AI 비용 상한]에서 바꿀 수 있습니다.'
                )
            return False
        if _is_stopped(check, check_i):
            return False
        await asyncio.sleep(1.0)


def _build_chunk_system_prompt(current_chunk, masked_chunk, raw, expected_img_count, is_censored, dicts, log_callback, prefix_log, check_i, term_collector=None, log_glossary=True, ask_new_terms=True):
    """청크 번역용 시스템 프롬프트.

    순서: 고정 지침 -> 사용자 지정 지침 -> 조건부 규칙 -> 용어집(청크마다 바뀜).
    요청마다 같은 앞부분이 길수록 Gemini 암시적 캐시가 잘 맞으므로, 바뀌는 부분은 뒤로 보낸다.
    ask_new_terms=False: 새 용어 보고 규칙을 빼고 번역만 요청한다 (새 용어 블록만 돌려준 청크를 다시 보낼 때).
    """
    data = state.get("minedown_setting_miniprom", "False") == "True"
    if term_collector is not None:
        dicts = term_collector.snapshot()  # 다른 청크가 추가한 새 용어까지 반영한 복사본
    if raw:
        system_prompt = SYSTEM_PROMPT_RAW_MINI if data else SYSTEM_PROMPT_RAW
    else:
        system_prompt = SYSTEM_PROMPT_NO_SPLIT_MINI if data else SYSTEM_PROMPT_NO_SPLIT

    if config.CUSTOM_AI_PROMPT != '':
        system_prompt += f"""\n\n[사용자 지정 추가 지침]
{config.CUSTOM_AI_PROMPT}
[end]"""

    if not raw and '+---+' in current_chunk:
        system_prompt += '\n\n' + (SPLIT_PROMPT_RULE_MINI if data else SPLIT_PROMPT_RULE)

    if term_collector is not None and config.AUTO_NEW_TERMS and not is_censored and ask_new_terms:
        system_prompt += '\n\n' + NEW_TERMS_PROMPT_RULE

    if expected_img_count > 0:
        system_prompt += f"\n{IMG_PROMPT_RULE}\n"

    if '<rp>' in masked_chunk and '<rt>' in masked_chunk and '</ruby>' in masked_chunk:
        system_prompt += f"\n{RUBY_PROMPT_RULE}\n"

    if is_censored and config.USE_ADVANCED_CENSOR:
        system_prompt += f"\n{CENSOR_PROMPT_RULE}\n"

    if dicts:
        glossary_value = build_dynamic_glossary(masked_chunk, dicts)
        if glossary_value:
            system_prompt += '\n\n' + (GLOSSARY_CONTEXT_MINI if data else GLOSSARY_CONTEXT).format(glossary=glossary_value)
            glossary_log = ', '.join(glossary_value.splitlines())
            if len(glossary_log) > 40:
                glossary_log = glossary_log[:40] + '...'
            if log_glossary and log_callback and not (check_i and check_i()):
                log_callback(f'{prefix_log} 용어집 사용: {glossary_log}')

    return system_prompt


_OLLAMA_FALLBACK_LIMITER = None
_IN_OLLAMA_FALLBACK = contextvars.ContextVar('in_ollama_fallback', default=False)
_OLLAMA_FALLBACK_OFF = weakref.WeakSet()  # 대체 번역이 서버 꺼짐·모델 없음·시간 초과로 멈춘 번역 실행
_OLLAMA_FALLBACK_SEMS = weakref.WeakKeyDictionary()  # 이벤트 루프 -> Semaphore(1): 로컬 모델은 한 번에 하나씩


def _ollama_fallback_model(ai_target):
    """검열 차단 조각을 넘길 Ollama 모델. 설정이 꺼져 있거나 이미 Ollama로 번역 중이면 ''."""
    if not config.CENSOR_OLLAMA or int(ai_target) == int(AiTarget.OLLAMA):
        return ''
    run = ai_usage.current_run()
    if run is not None and (run in _OLLAMA_FALLBACK_OFF or run.is_halted(AiTarget.OLLAMA)):
        return ''
    return str(config.CENSOR_OLLAMA_MODEL or '').strip()


def _ollama_fallback_slots():
    global _OLLAMA_FALLBACK_LIMITER
    if _OLLAMA_FALLBACK_LIMITER is None:
        from .rate_limiter import AsyncRateLimiter
        _OLLAMA_FALLBACK_LIMITER = AsyncRateLimiter(60, target=AiTarget.OLLAMA)
    loop = asyncio.get_running_loop()
    sem = _OLLAMA_FALLBACK_SEMS.get(loop)
    if sem is None:
        sem = _OLLAMA_FALLBACK_SEMS[loop] = asyncio.Semaphore(1)
    return _OLLAMA_FALLBACK_LIMITER, sem


async def translate_chunk_safe_async(chunk, *args, raw=False, **kwargs):
    """청크 하나를 번역한다. 앞뒤 '+---+' 줄은 떼고 보낸 뒤 다시 붙인다(모델이 빠뜨려 버려지는 응답을 막는다)."""
    piece_dir = kwargs.get('piece_dir')
    if piece_dir and kwargs.get('depth', 0) >= 1:
        # 지난 실행에서 청크가 실패할 때 남겨 둔 성공 조각 (분할 단계에서 저장한 것과 같은 원문으로 찾는다)
        cached = load_piece(piece_dir, chunk, raw)
        if cached is not None:
            log_callback, check_i = kwargs.get('log_callback'), kwargs.get('check_i')
            if log_callback and not (check_i and check_i()):
                log_callback(f"[{kwargs.get('chunk_idx', 0)} - {kwargs.get('model_name', '')}] "
                             f"[{_depth_tag(kwargs.get('depth'), kwargs.get('piece_path', ''))}] "
                             f'지난 실행에서 번역해 둔 조각 사용 ({len(chunk.splitlines())}줄, 다시 요청하지 않음)')
            return cached, len(chunk.splitlines()), False
    if raw:
        return await _translate_chunk_core(chunk, *args, raw=raw, **kwargs)
    head, core, tail = peel_edge_delimiters(chunk)
    if not head and not tail:
        return await _translate_chunk_core(chunk, *args, raw=raw, **kwargs)
    n_lines = len(chunk.splitlines())
    if not core.strip():
        return chunk, n_lines, False
    text, _, ignore = await _translate_chunk_core(core, *args, raw=raw, **kwargs)
    if text is None or ignore:
        return text, 0, ignore
    # 원문 유지로 돌아온 core는 끝에 줄바꿈이 있다: 빈 줄이 늘지 않게 떼고 붙인다
    return (head + text.rstrip('\n') + ('\n' + tail if tail else '')).strip(), n_lines, False


async def _translate_chunk_core(
    chunk,
    model_name,
    safety_settings,
    rate_limiter,
    temperature=0.2,
    max_retries=None,
    depth=0,
    log_callback=None,
    chunk_idx=0,
    raw=False,
    dicts=None,
    check=None,
    check_i=None,
    br_start=0,
    isno_x=False,
    thinking_budget=None,
    ai_target=AiTarget.GEMINI,
    semaphore=None,
    concurrency=4,
    session_id=None,
    term_collector=None,
    piece_dir=None,
    piece_path=''
):
    """piece_path: 나눈 조각의 위치(a=앞, b=뒤를 단계마다 이어 붙인 것). 로그에서 형제 조각을 구분한다.
    piece_dir: 조각 저장소 폴더(chunk_utils.PIECES_DIR). 주면 지난 실행에서 성공한 조각과 나눈 위치를 다시 쓰고,
    이번에 청크가 실패하면 성공한 조각을 남긴다."""
    if dicts is None:
        dicts = {}
    dtag = _depth_tag(depth, piece_path)
    if max_retries is None:
        try:
            max_retries = max(1, min(20, int(config.MAX_RETRIES)))
        except (ValueError, TypeError):
            max_retries = 3

    lines = chunk.splitlines(keepends=True)
    if not lines:
        return '', 0, False

    if _is_stopped(check, check_i):
        if log_callback and not (check_i and check_i()):
            log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 중지: 번역 시작 전 작업 중지')
        return None, 0, True

    force_split = br_start > 0

    # 지난 실행에서 이 청크가 실패했을 때 남긴 것: 성공한 조각은 그대로 쓰고, 나눴던 원문은 통째로 보내지 않고 같은 자리에서 나눈다
    # (성공한 조각은 translate_chunk_safe_async가 앞뒤 구분자를 떼기 전 원문으로 찾는다)
    resume_mid = None
    if piece_dir and not force_split and len(lines) > 2:
        resume_mid = load_split(piece_dir, chunk, raw, len(lines))

    if not force_split and resume_mid is None and get_japanese_ratio(chunk) < 0.03:
        if log_callback and not (check_i and check_i()):
            log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] [시도 0] 원문의 일본어 비율이 너무 낮아 번역 생략')
        return chunk, len(lines), False

    img_tags = config.IMG_TAG_PATTERN.findall(chunk)
    expected_img_count = len(img_tags)
    masked_chunk = config.IMG_TAG_PATTERN.sub(IMG_PLACEHOLDER, chunk)
    has_ruby = '<ruby' in masked_chunk
    if has_ruby:
        masked_chunk = ruby_to_trans_format(masked_chunk)

    current_chunk = masked_chunk
    is_censored = False
    censor_data = None

    if raw:
        expected_delimiter_count = len(re.findall(r'^={4,}$', masked_chunk, re.MULTILINE))
    else:
        expected_delimiter_count = masked_chunk.count('+---+')

    try:
        max_split_depth = max(0, min(8, int(config.MAX_SPLIT_DEPTH)))
    except (ValueError, TypeError):
        max_split_depth = 4

    attempt = 1
    censor_attempt = 0
    max_censor_attempts = 3
    rate_limit_hits = 0
    overload_hits = 0
    overload_wait = 0.0
    conn_hits = 0
    rl_waits = 0
    last_exc = None        # 마지막 실패가 예외(응답 없음)였는가: 분할 한계에서 원문 대신 번역 실패로 남긴다
    split_for_length = False
    split_for_block = False   # 검열(빈 응답)로 나누는가: 깊이를 BLOCK_SPLIT_MAX_DEPTH로 제한한다
    split_for_untranslated = False  # 번역되지 않은 응답(한글 거의 없음)이라 바로 나누는가
    delim_split_at = None     # '+---+' 개수가 틀리면 같은 크기로 다시 보내지 않고 이 줄에서 나눈다
    got_response = True    # 직전 회차에 실제 응답을 받았는가(세분화 검열 시도 횟수는 응답이 있을 때만 센다)
    last_reply_empty = False  # 마지막 응답이 빈 응답(검열 차단)이었는가: 시도를 다 써서 실패해도 검열 차단으로 분류한다
    seen_block = False  # 이 조각이 한 번이라도 검열 차단(빈 응답)을 받았는가: 뒤에 글 있는 응답이 와도 지우지 않는다
    # (2026-12-14 로그: 입력 차단 뒤 세분화 검열이 '태그 누락'으로 끝나면 Ollama 대체 번역을 건너뛰고 실패로 남았다)
    cur_thinking_budget = thinking_budget
    glossary_logged = False
    ratio_fails = 0   # 번역 조건 미달 횟수: 다시 받은 응답은 남은 일본어 글자 수를 더 너그럽게 본다
    terms_only_retries = 0   # 새 용어 블록만 온 응답으로 다시 보낸 횟수
    best_reply = None   # Ollama 대체 번역에서 조건 미달로 탈락한 응답 중 한글이 가장 많은 것 (ko_ratio, 글)

    def _can_split():
        return not (depth >= BLOCK_SPLIT_MAX_DEPTH or len(lines) <= 2 or depth >= max_split_depth)

    def _block_next():
        """검열로 비어 온 응답 다음 동작 문구: 더 나눌 수 없으면 분할한다고 쓰지 않는다."""
        return '청크 분할' if _can_split() else '더 나눌 수 없음 (분할 한계)'

    def _verdict(v, **fields):
        """응답을 받은 뒤의 판정 (HTTP는 성공했어도 결과가 쓸모없는 경우를 구분한다)."""
        events.emit("verdict", task="translate", chunk=chunk_idx, attempt=attempt, depth=depth or None,
                    censored=is_censored or None, v=v, **fields)

    while not force_split and resume_mid is None:
        if _is_stopped(check, check_i):
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 중지: 다음 API 요청을 실행하지 않습니다.')
            return None, 0, True

        # 다른 청크가 서버 혼잡으로 걸어 둔 이 AI 공용 대기도 따른다
        overload_wait = max(overload_wait, config.get_overload_pause_remaining(ai_target))
        pause_seen = config.get_overload_pause_until(ai_target)  # 이 시각까지의 공용 대기는 이번에 따랐다
        if overload_wait:
            # 동시 작업 슬롯(semaphore)을 잡지 않은 채, 중지를 확인하며 기다린다
            # 재시도 대기(혼잡·연결·한도)와 다른 청크가 건 혼잡 공용 대기를 모두 여기서 기다린다
            with events.waiting("retry", task="translate", chunk=chunk_idx):
                resumed = await _sleep_unless_stopped(overload_wait, check, check_i)
            if not resumed:
                return None, 0, True
            overload_wait = 0.0

        if is_censored and config.USE_ADVANCED_CENSOR and censor_attempt and not got_response:
            censor_attempt -= 1  # 직전 회차는 응답 없이(혼잡·연결·키·한도 오류) 넘어갔다: 검열 시도로 세지 않는다
        got_response = False
        if is_censored and config.USE_ADVANCED_CENSOR:
            if censor_attempt >= max_censor_attempts:
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 세분화 검열 {max_censor_attempts}회 재시도 모두 실패 -> 분할 처리로 전환')
                break
            censor_attempt += 1
            prefix_log = f'[{chunk_idx} - {model_name} - 세분화검열] [{dtag}] [검열 시도 {censor_attempt}/{max_censor_attempts}]'
        else:
            if attempt > max_retries:
                break
            censored_label = '검열' if is_censored else ''
            prefix_log = f'[{chunk_idx} - {model_name}{(" - " + censored_label) if censored_label else ""}] [{dtag}] [시도 {attempt}/{max_retries}]'

        cur_used_key = config.get_active_key(ai_target)
        response = None

        try:
            sem_ctx = semaphore if semaphore is not None else _NullAsyncContext()
            t_slot = time.monotonic()
            async with sem_ctx:
                events.queued("slot", t_slot, task="translate", chunk=chunk_idx)
                with events.waiting("rpm", task="translate", chunk=chunk_idx):
                    await rate_limiter.wait()

                # 슬롯·속도 제한을 기다리는 사이 다른 청크가 새 혼잡 대기를 걸었으면 보내지 않는다:
                # 슬롯을 놓고 루프 맨 앞에서 기다린다(시도 횟수는 늘지 않고, 검열 시도는 got_response=False로 되돌린다)
                if config.get_overload_pause_until(ai_target) > pause_seen:
                    pause_left = config.get_overload_pause_remaining(ai_target)
                    if pause_left > 0:
                        overload_wait = pause_left
                        continue

                if _is_stopped(check, check_i):
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'{prefix_log} 중지: API 호출 직전 작업 중지')
                    return None, 0, True

                cur_used_key = config.get_active_key(ai_target)

                with events.waiting("budget", task="translate", chunk=chunk_idx):
                    budget_ok = await _wait_budget(ai_target, prefix_log, log_callback, check, check_i)
                if not budget_ok:
                    return None, 0, True

                system_prompt = _build_chunk_system_prompt(
                    current_chunk, masked_chunk, raw, expected_img_count,
                    is_censored, dicts, log_callback, prefix_log, check_i, term_collector,
                    log_glossary=not glossary_logged,   # 재시도마다 같은 줄을 다시 찍지 않는다
                    # 새 용어 블록만 돌려준 뒤에는 그 규칙을 빼고 번역만 요청한다.
                    # 같은 요청을 다시 보내면 대부분 또 블록만 온다 (2026-12-17 로그: 17개 청크 중 12개가 두 번째도 블록만 와서 분할)
                    ask_new_terms=terms_only_retries == 0,
                )
                glossary_logged = True

                setting = {
                    "ai_target": ai_target,
                    "api_key": None if int(ai_target) == int(AiTarget.PLAYGROUND) else cur_used_key,
                    "model_name": model_name,
                    "system_instruction": system_prompt,
                    "temperature": temperature,
                    "top_p": 0.8,
                    "safety_settings": safety_settings,
                    "thinking_budget": cur_thinking_budget,
                    "concurrency": concurrency,
                    "session_id": session_id
                }

                if log_callback and not (check_i and check_i()):
                    log_callback(f'{prefix_log} 번역 시작: (라인 수: {len(lines)})')

                try:
                    with events.bind(task="translate", chunk=chunk_idx, attempt=attempt):
                        response = await config.ai_route.send_text(
                            message=f'번역:\n{current_chunk}',
                            setting=setting
                        )
                    got_response = True
                    last_exc = None
                except asyncio.CancelledError:
                    raise ForceStopException()
                except Exception as api_err:
                    _is_stopped(check, check_i)
                    if config.ai_route.is_batch_unavailable_error(api_err, target=ai_target):
                        # 배치 생성 거절은 재시도·분할로 풀리지 않는다: 이 AI의 요청을 모두 멈춘다
                        run = ai_usage.current_run()
                        first = run.halt(ai_target, '배치 사용 불가') if run is not None else True
                        if first and log_callback and not (check_i and check_i()):
                            name = AiRoute.get_target_name(ai_target)
                            log_callback(
                                f'{prefix_log} 중지: 이 API 키로는 {name} 배치를 쓸 수 없습니다 '
                                f'(결제가 연결되지 않은 무료 등급 키일 수 있습니다) -> 이 AI로는 남은 청크를 요청하지 않습니다'
                                f'(다른 AI가 있으면 그쪽이 이어서 처리). '
                                f'배치 모드를 끄고 다시 실행하면 완료된 청크는 건너뜁니다. ({api_err})'
                            )
                        return None, 0, True
                    needs_key = AiRoute.requires_key(ai_target)
                    if config.ai_route.is_billing_error(api_err, target=ai_target):
                        # 크레딧·지출 한도는 재시도·분할로 풀리지 않는다. 결제는 키(프로젝트·조직)마다 따로라
                        # 이 키만 이번 세션에서 빼고, 남은 키가 없을 때 이 AI의 요청을 모두 멈춘다.
                        has_key, new_idx = False, None
                        if needs_key:
                            config.block_key(ai_target, cur_used_key, None, '크레딧·지출 한도 소진')
                            has_key, new_idx = await config.switch_away_from_key(cur_used_key, target=ai_target)
                        if has_key:
                            if log_callback and not (check_i and check_i()):
                                log_callback(f'{prefix_log} 경고: 이 API 키의 크레딧(잔액)·지출 한도 소진 -> 이번 세션에서 제외하고 [{new_idx}]번 키로 재시도 ({_err_text(api_err)})')
                            continue
                        if _halt(ai_target, '크레딧 소진') and log_callback and not (check_i and check_i()):
                            log_callback(
                                f'{prefix_log} 중지: API 크레딧(잔액)·지출 한도가 소진되었습니다 -> 이 AI로는 남은 청크를 요청하지 않습니다'
                                f'(다른 AI가 있으면 그쪽이 이어서 처리). '
                                f'충전·한도 조정 후 같은 설정으로 다시 실행하면 완료된 청크는 건너뜁니다. ({api_err})'
                            )
                        return None, 0, True
                    if needs_key and config.ai_route.is_auth_error(api_err, target=ai_target):
                        permanent = config.ai_route.is_permanent_auth_error(api_err, target=ai_target)
                        config.block_key(ai_target, cur_used_key, None if permanent else config.PERMISSION_BLOCK_SEC, '인증 실패')
                        has_key, new_idx = await config.switch_away_from_key(cur_used_key, target=ai_target)
                        if not has_key:
                            if _halt(ai_target, '유효한 API 키 없음') and log_callback and not (check_i and check_i()):
                                log_callback(f'{prefix_log} 에러: 유효한 API 키 없음 (인증 실패: {api_err}) -> 이 AI로는 남은 청크를 요청하지 않습니다(다른 AI가 있으면 그쪽이 이어서 처리)')
                            return None, 0, True
                        if log_callback and not (check_i and check_i()):
                            scope = '이번 세션에서' if permanent else f'{int(config.PERMISSION_BLOCK_SEC // 60)}분간'
                            log_callback(f'{prefix_log} 경고: API 키 인증 실패 -> {scope} 제외하고 [{new_idx}]번 키로 재시도')
                        continue
                    if needs_key and config.ai_route.is_rate_limit_error(api_err, target=ai_target) and config.ai_route.is_daily_quota_error(api_err, target=ai_target):
                        rl = rate_limit_detail(api_err, ai_target, cur_used_key)
                        block_sec = config.daily_quota_block_sec()
                        config.block_key(ai_target, cur_used_key, block_sec, '일일 할당량 소진')
                        has_key, new_idx = await config.switch_away_from_key(cur_used_key, target=ai_target)
                        if not has_key:
                            if _halt(ai_target, '일일 할당량 소진') and log_callback and not (check_i and check_i()):
                                log_callback(f'{prefix_log} 에러: 유효한 API 키 없음 (모든 키 일일 할당량 소진){rl} -> 이 AI로는 남은 청크를 요청하지 않습니다(다른 AI가 있으면 그쪽이 이어서 처리)')
                            return None, 0, True
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'{prefix_log} 경고: 일일 할당량 소진(또는 이 모델의 할당량 0){rl} -> 해당 키를 다음 리셋(태평양 시간 자정)까지 약 {block_sec / 3600:.1f}시간 제외하고 [{new_idx}]번 키로 재시도')
                        continue
                    if config.ai_route.is_fatal_error(api_err, target=ai_target):
                        if _halt(ai_target, '복구 불가 오류') and log_callback and not (check_i and check_i()):
                            log_callback(
                                f'{prefix_log} 중지: 재시도로 해결되지 않는 오류입니다 ({_err_text(api_err)}) '
                                f'-> 이 AI로는 남은 청크를 요청하지 않습니다(다른 AI가 있으면 그쪽이 이어서 처리). '
                                f'모델 이름·지역·로그인·로컬 서버 상태를 확인한 뒤 다시 실행하면 완료된 청크는 건너뜁니다.')
                        return None, 0, True
                    if config.ai_route.is_too_long_error(api_err, target=ai_target):
                        if getattr(api_err, 'timeout', False) and depth >= TIMEOUT_SPLIT_MAX_DEPTH:
                            # 나눈 뒤에도 시간 초과: 크기 문제가 아니라 서버가 멈춘 것으로 본다(계속 나누면 청크마다 몇 시간씩 걸린다)
                            if _halt(ai_target, '응답 시간 초과') and log_callback and not (check_i and check_i()):
                                log_callback(
                                    f'{prefix_log} 중지: 청크를 나눠도 응답 시간 초과가 계속됩니다 ({_err_text(api_err)}) '
                                    f'-> 이 AI로는 남은 청크를 요청하지 않습니다. 서버·모델 상태를 확인한 뒤 다시 실행하면 이어서 번역합니다.')
                            return None, 0, True
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'{prefix_log} 경고: 요청 또는 응답이 너무 김 ({_err_text(api_err)}) -> 같은 크기로 다시 보내지 않고 바로 청크 분할')
                        last_exc = api_err
                        split_for_length = True
                        break
                    if config.ai_route.is_connection_error(api_err, target=ai_target):
                        conn_hits += 1
                        if conn_hits > CONN_MAX_RETRIES:
                            if _halt(ai_target, '연결 불가') and log_callback and not (check_i and check_i()):
                                log_callback(
                                    f'{prefix_log} 중지: 서버에 연결할 수 없습니다 ({_err_text(api_err)}) -> 이 AI로는 남은 청크를 요청하지 않습니다. '
                                    f'인터넷·방화벽·로컬 서버를 확인한 뒤 다시 실행하면 이어서 번역합니다.')
                            return None, 0, True
                        if int(ai_target) != int(AiTarget.PLAYGROUND):
                            config.ai_route.refresh_client(cur_used_key, target=ai_target)
                        overload_wait = conn_delay(conn_hits)
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'{prefix_log} 알림: 연결 오류 ({_err_text(api_err)}) -> 재연결 후 {int(overload_wait)}초 뒤 재시도 ({conn_hits}/{CONN_MAX_RETRIES})')
                        continue
                    elif config.ai_route.is_rate_limit_error(api_err, target=ai_target):
                        delay = config.ai_route.extract_retry_delay(api_err, target=ai_target)
                        rl = rate_limit_detail(api_err, ai_target, cur_used_key)
                        if not needs_key:
                            rl_waits += 1
                            if rl_waits > RATE_LIMIT_MAX_WAITS:
                                raise ChunkFailedError(f'요청 한도 초과가 계속됨 ({_err_text(api_err)})')
                            if log_callback and not (check_i and check_i()):
                                log_callback(f'{prefix_log} 경고: Rate Limit 감지{rl} (대기 시간: {int(delay)}초) -> {int(delay)}초 대기 후 재시도 (한도 대기 {rl_waits}/{RATE_LIMIT_MAX_WAITS}, 분할 안 함)')
                            overload_wait = delay
                            continue
                        can_retry, new_idx, is_leader, wrapped = await config.switch_api_key_safe(cur_used_key, delay, log_callback, target=ai_target)
                        if can_retry:
                            rate_limit_hits += 1
                            unique_key_count = max(1, len(config.get_usable_keys(ai_target)))
                            if wrapped or rate_limit_hits >= unique_key_count:
                                rate_limit_hits = 0
                                rl_waits += 1  # 모든 키가 한 바퀴 막힘: 시도 횟수 대신 한도 대기로 센다(분할하지 않는다)
                                if rl_waits > RATE_LIMIT_MAX_WAITS:
                                    raise ChunkFailedError(f'모든 키의 요청 한도 초과가 계속됨 ({_err_text(api_err)})')
                            if log_callback and not (check_i and check_i()):
                                if is_leader and wrapped:
                                    wait_sec = int(delay) if delay and float(delay) > 0 else 5
                                    log_callback(f'{prefix_log} 경고: 모든 API 키 Rate Limit 감지{rl} -> [{new_idx}]번 키로 순환 및 {wait_sec}초 쿨다운 적용')
                                elif is_leader:
                                    log_callback(f'{prefix_log} 경고: Rate Limit 감지{rl} -> 전체 API 키를 [{new_idx}]번으로 전환했습니다.')
                                elif wrapped:
                                    rem_sec = int(config.get_cooldown_remaining(ai_target))
                                    if rem_sec > 0:
                                        log_callback(f'{prefix_log} 경고: Rate Limit 감지{rl} -> 쿨다운 대기({rem_sec}초) 적용 ([{new_idx}]번 키)')
                                    else:
                                        log_callback(f'{prefix_log} 경고: Rate Limit 감지{rl} -> [{new_idx}]번 키로 재시도합니다.')
                                else:
                                    log_callback(f'{prefix_log} 경고: Rate Limit 감지{rl} -> 이미 [{new_idx}]번 키로 전환되어 재시도합니다.')
                            continue
                        else:
                            rl_waits += 1
                            if rl_waits > RATE_LIMIT_MAX_WAITS:
                                raise ChunkFailedError(f'요청 한도 초과가 계속됨 ({_err_text(api_err)})')
                            if log_callback and not (check_i and check_i()):
                                log_callback(f'{prefix_log} 경고: Rate Limit 발생{rl} (대기 시간: {int(delay)}초) -> {int(delay)}초 대기 후 재시도 (한도 대기 {rl_waits}/{RATE_LIMIT_MAX_WAITS}, 분할 안 함)')
                            overload_wait = delay
                            continue
                    elif config.ai_route.is_overload_error(api_err, target=ai_target):
                        overload_hits += 1
                        if overload_hits > SOFT_OVERLOAD_WAITS and not config.ai_route.is_busy_error(api_err, target=ai_target):
                            raise api_err  # 500·504가 계속되면 원문 크기 문제일 수 있다: 일반 재시도·분할로
                        if overload_hits > OVERLOAD_MAX_RETRIES:
                            raise ServerOverloadError(
                                f'서버 혼잡이 계속되어 {OVERLOAD_MAX_RETRIES}번 기다린 뒤 포기 ({_short_err(api_err)})')
                        overload_wait = overload_delay(overload_hits)
                        events.emit("wait", task="translate", chunk=chunk_idx, reason="overload", s=overload_wait,
                                    hit=overload_hits, max=OVERLOAD_MAX_RETRIES)
                        # 이 AI 공용 대기: 다른 청크도 그동안 요청하지 않는다 (혼잡한 서버에 계속 보내 503만 늘리지 않게)
                        config.set_overload_pause(overload_wait, ai_target)
                        key_note = ''
                        if (needs_key and overload_hits >= OVERLOAD_SWITCH_KEY_AFTER
                                and config.ai_route.is_busy_error(api_err, target=ai_target)
                                and len(set(config.get_usable_keys(ai_target)) - {cur_used_key}) > 0):
                            moved, new_idx = await config.switch_away_from_key(cur_used_key, target=ai_target)
                            if moved and config.get_active_key(ai_target) != cur_used_key:
                                key_note = f', [{new_idx}]번 키로 바꿔서'
                        if log_callback and not (check_i and check_i()):
                            log_callback(
                                f'{prefix_log} 경고: 서버 혼잡/일시 장애 ({_short_err(api_err)}) -> {int(overload_wait)}초 후{key_note} 재시도 '
                                f'(혼잡 대기 {overload_hits}/{OVERLOAD_MAX_RETRIES}, 시도 횟수·청크 분할에 포함 안 함)')
                        continue
                    elif _thinking_set(cur_thinking_budget) and any(kw in str(api_err).lower() for kw in ("thinking", "budget")):
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'{prefix_log} 알림: 모델이 해당 추론 설정을 미지원하여 제외 후 일반 모드로 재시도합니다.')
                        cur_thinking_budget = None
                        continue
                    else:
                        raise api_err

            _is_stopped(check, check_i)

            if response and response.text:
                last_reply_empty = False
                res_text = response.text.strip()
                res_text = res_text.replace('「', '“').replace('」', '”').replace('｢', '“').replace('｣', '”')
                # 새 용어 블록은 검증·캐시 전에 항상 잘라낸다 (옵션이 꺼져 있어도 방어적으로)
                reply_len = len(res_text)
                res_text, new_term_pairs = split_new_terms(res_text)
                # 번역문 없이 새 용어 블록만 온 응답: 잘라낸 뒤라 로그에 '응답 0자'로만 보이던 경우를 따로 알린다
                terms_only = bool(reply_len and not res_text.strip())

                if is_censored and config.USE_ADVANCED_CENSOR and censor_data:
                    valid, err_msg = check_statrt_stain(censor_data, res_text)
                    if not valid:
                        if log_callback and not (check_i and check_i()):
                            log_callback(f"{prefix_log} 경고: 세분화 검열 무결성 검증 실패: {err_msg} ->{' 순서 재셔플 후' if config.CENSOR_SHUFFLE else ''} 재시도")
                        censor_data, current_chunk = make_statrt_stain(
                            masked_chunk,
                            shuffle=config.CENSOR_SHUFFLE,
                            extract_mode=config.CENSOR_EXTRACT_MODE,
                            papago=config.CENSOR_PAPAGO
                        )
                        continue

                    check_text = prepare_for_ratio_check(res_text, censor_data)
                else:
                    check_text = res_text

                if expected_img_count > 0:
                    actual_img_count = res_text.count(IMG_PLACEHOLDER)
                    if actual_img_count != expected_img_count:
                        _verdict("img_mismatch", exp=expected_img_count, got=actual_img_count)
                        if log_callback and not (check_i and check_i()):
                            log_callback(
                                f"{prefix_log} 경고: '-+++-' 이미지 태그 개수 불일치 "
                                f'(기대: {expected_img_count}, 결과: {actual_img_count}) -> 재시도'
                            )
                        current_chunk, is_censored, censor_data, attempt = reset_or_retry_censor(masked_chunk, is_censored, attempt)
                        continue

                # 기대 0개(앞뒤 구분자를 뗀 한 화)인데 응답에 생긴 경우도 잡는다: 장면 전환 줄을 구분자로 바꾸면 화가 늘어난다
                if not raw and (expected_delimiter_count or '+---+' in res_text):
                    actual_delimiter_count = res_text.count('+---+')
                    if actual_delimiter_count != expected_delimiter_count:
                        split_at = delimiter_split_index(lines) if depth < max_split_depth and len(lines) > 2 else None
                        _verdict("delim_mismatch", exp=expected_delimiter_count, got=actual_delimiter_count,
                                 act="split" if split_at is not None else "retry")
                        if split_at is not None:
                            # 같은 크기로 다시 보내도 회복률이 낮다(출력 토큰만 다시 청구됨): 회차 경계에서 바로 나눈다
                            if log_callback and not (check_i and check_i()):
                                log_callback(
                                    f"{prefix_log} 경고: '+---+' 개수 불일치 "
                                    f'(기대: {expected_delimiter_count}, 결과: {actual_delimiter_count}) -> 회차 경계에서 분할'
                                )
                            delim_split_at = split_at
                            break
                        if log_callback and not (check_i and check_i()):
                            log_callback(
                                f"{prefix_log} 경고: '+---+' 개수 불일치 "
                                f'(기대: {expected_delimiter_count}, 결과: {actual_delimiter_count}) -> 재시도'
                            )
                        current_chunk, is_censored, censor_data, attempt = reset_or_retry_censor(masked_chunk, is_censored, attempt)
                        continue

                if raw and '====' in masked_chunk:
                    actual_delimiter_count = len(re.findall(r'^={4,}$', res_text, re.MULTILINE))
                    if actual_delimiter_count != expected_delimiter_count:
                        _verdict("line_mismatch", exp=expected_delimiter_count, got=actual_delimiter_count)
                        if log_callback and not (check_i and check_i()):
                            log_callback(
                                f"{prefix_log} 경고: '====...' 라인 개수 불일치 "
                                f'(기대: {expected_delimiter_count}, 결과: {actual_delimiter_count}) -> 재시도'
                            )
                        current_chunk, is_censored, censor_data, attempt = reset_or_retry_censor(masked_chunk, is_censored, attempt)
                        continue

                success, jp_ratio, ko_ratio, min_ko_ratio, max_jp_ratio, line_ratio = validate_translation_ratios(
                    masked_chunk, check_text, raw, retry=ratio_fails > 0
                )

                if success:
                    _verdict("ok", ko=round(ko_ratio, 2), jp=round(jp_ratio, 2),
                             lines=round(line_ratio, 2) if raw else None, terms=len(new_term_pairs) if new_term_pairs else None)
                    _is_stopped(check, check_i)
                    if jp_ratio >= max_jp_ratio and log_callback and not (check_i and check_i()):
                        log_callback(
                            f'{prefix_log} 알림: 일본어가 조금 남았지만 허용 (한글: {ko_ratio:.2f}%, 일어: {jp_ratio:.2f}%) '
                            f'-> 다시 요청하지 않음. 남은 일본어는 일본어 검사로 고칠 수 있습니다')
                    if is_censored and config.USE_ADVANCED_CENSOR and censor_data:
                        res_text = assemble_final_text(res_text, censor_data, use_translated=config.CENSOR_PAPAGO)

                    if expected_img_count > 0:
                        res_text = restore_img_placeholders(res_text, img_tags)

                    if has_ruby or ('<rp>' in res_text and '<rt>' in res_text and '</ruby>' in res_text):
                        res_text = trans_format_to_ruby(res_text)

                    _is_stopped(check, check_i)
                    if term_collector is not None and new_term_pairs:
                        term_collector.offer(new_term_pairs, chunk, chunk_label=f'청크 {chunk_idx}', chunk_key=chunk_idx)
                    if log_callback and not (check_i and check_i()):
                        if raw:
                            log_callback(f'{prefix_log} -> 성공: (줄바꿈 보존율: {line_ratio:.2f}%)')
                        else:
                            log_callback(f'{prefix_log} -> 성공: 완료')
                    return res_text, len(lines), False

                # 한글이 거의 없는 응답(원문을 그대로 돌려줌·빈 내용)은 같은 입력으로 다시 보내도 같은 결과가 나온다:
                # 나눌 수 있으면 바로 나눈다 (세분화 검열 중에는 검열 재시도 규칙을 따른다)
                if (_IN_OLLAMA_FALLBACK.get() and not is_censored and ko_ratio >= FALLBACK_KEEP_MIN_KO
                        and (not raw or line_ratio >= get_ratio_thresholds(len(masked_chunk.strip()))[2])
                        and (best_reply is None or ko_ratio > best_reply[0])):
                    best_reply = (ko_ratio, res_text)
                # 새 용어 블록만 온 응답은 출력 형식 실수라 새 용어 규칙을 빼고 같은 크기로 한 번 더 보낸다 (두 번째도 그러면 나눈다)
                untranslated = (ko_ratio < UNTRANSLATED_MAX_KO and len(lines) > 2 and depth < max_split_depth
                                and not (terms_only and terms_only_retries == 0)
                                and not (is_censored and config.USE_ADVANCED_CENSOR))
                if log_callback and not (check_i and check_i()):
                    # 완화 기준은 남은 일본어 글자 수 상한도 본다: 비율만 적으면 통과처럼 보이는 거부가 생긴다
                    jp_chars = len(JP_PATTERN.findall(check_text or ''))
                    jp_cap = lenient_max_jp_chars(len(masked_chunk.strip()), retry=ratio_fails > 0)
                    reply_note = (f'[번역문 없이 새 용어 블록만 옴: 원래 응답 {reply_len}자, 새 용어 {len(new_term_pairs)}개는 받지 않음]'
                                  if terms_only else _reply_preview(res_text))
                    log_callback(
                        f'{prefix_log} 경고: 번역 조건 미달 '
                        f'(한글: {ko_ratio:.2f}% [기준 {min_ko_ratio}%], 일어: {jp_ratio:.2f}% [기준 <{max_jp_ratio}%, '
                        f'한글 {LENIENT_MIN_KO:g}% 이상이면 <{LENIENT_MAX_JP:g}% 그리고 일어 {jp_cap}자 이하], 일어 {jp_chars}자) '
                        f'{reply_note} -> {"번역되지 않은 응답이라 바로 청크 분할" if untranslated else ("새 용어 요청을 빼고 재시도" if terms_only else "재시도")}'
                    )
                _verdict("ratio_fail", ko=round(ko_ratio, 2), jp=round(jp_ratio, 2), min_ko=min_ko_ratio,
                         max_jp=max_jp_ratio, terms_only=terms_only or None,
                         act="split" if untranslated else "retry")
                if untranslated:
                    split_for_untranslated = True
                    break
                ratio_fails += 1
                if terms_only:
                    terms_only_retries += 1

                current_chunk, is_censored, censor_data, attempt = reset_or_retry_censor(masked_chunk, is_censored, attempt)

            else:
                # 빈 응답의 이유 (모델이 알려 준 경우): 검열 때문인지 다른 이유인지 로그에서 구분한다
                why = getattr(response, 'reason', '') if response is not None else ''
                last_reply_empty = _looks_censored(why)
                seen_block = seen_block or last_reply_empty
                input_blocked = str(why or '').startswith(INPUT_BLOCKED_PREFIX)
                _verdict("empty", why=why or None, input_blocked=input_blocked or None)
                why = f' (사유: {why})' if why else ''

                if isno_x:
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'{prefix_log} 경고: API 응답이 비어있음{why} -> 검열 우회 설정: {_block_next()}')
                    split_for_block = True
                    break

                if is_censored:
                    if config.USE_ADVANCED_CENSOR:
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'{prefix_log} 경고: 세분화 검열 중에도 응답 비어있음{why} -> {_block_next()}')
                        split_for_block = True
                        break
                    else:
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'{prefix_log} 경고: 검열 후에도 응답 비어있음{why} -> {_block_next()}')
                        attempt += 1
                        split_for_block = True
                        break

                if input_blocked and _can_split():
                    # 입력 차단은 기본 검열(글자 가리기)로 거의 풀리지 않는다 (2026-12-11 로그: 81회 중 2회).
                    # 세분화 검열로도 첫 시도에 84%가 다시 입력 차단됐다 (248회 중 209회): 세분화 검열보다 먼저 본다.
                    # 요청 한도(RPM)만 쓰므로 바로 나눈다. 더 나눌 수 없는 조각은 마지막으로 세분화 검열(꺼져 있으면 기본 검열)을 시도한다
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'{prefix_log} 경고: API 응답 비어있음{why} -> 입력 차단은 검열 우회로 거의 풀리지 않아 바로 청크 분할')
                    split_for_block = True
                    break
                elif config.USE_ADVANCED_CENSOR:
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'{prefix_log} 경고: API 응답 비어있음{why} -> 세분화 검열 모드 진입 (최대 {max_censor_attempts}회 시도)')
                    is_censored = True
                    censor_attempt = 0
                    ratio_fails = 0   # 세분화 검열 응답은 처음부터 다시 센다
                    censor_data, current_chunk = make_statrt_stain(
                        masked_chunk,
                        shuffle=config.CENSOR_SHUFFLE,
                        extract_mode=config.CENSOR_EXTRACT_MODE,
                        papago=config.CENSOR_PAPAGO
                    )
                    continue
                else:
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'{prefix_log} 경고: API 응답 비어있음{why} -> 기본 검열 실행')
                    current_chunk = x_making(masked_chunk)
                    is_censored = True
                    attempt += 1

        except (ForceStopException, asyncio.CancelledError):
            raise ForceStopException()
        except ChunkFailedError as e:
            # 원문 유지(일본어)로 넘기지 않는다: 호출부가 '번역 실패'로 남겨 다시 실행할 때 이 청크만 재번역한다
            if log_callback and not (check_i and check_i()):
                log_callback(f'{prefix_log} 오류: {e} -> 이 청크는 번역 실패로 남깁니다 (다시 실행하면 이어서 번역)')
            raise
        except Exception as e:
            if check_i and check_i():
                raise ForceStopException()
            if _is_stopped(check, check_i):
                if log_callback and not (check_i and check_i()):
                    log_callback(f'{prefix_log} 중지: 현재 API 요청 종료 후 중지')
                return None, 0, True

            if config.ai_route.is_connection_error(e, target=ai_target):
                conn_hits += 1
                if conn_hits > CONN_MAX_RETRIES:
                    if _halt(ai_target, '연결 불가') and log_callback and not (check_i and check_i()):
                        log_callback(f'{prefix_log} 중지: 서버에 연결할 수 없습니다 ({_err_text(e)}) -> 이 AI로는 남은 청크를 요청하지 않습니다.')
                    return None, 0, True
                if int(ai_target) != int(AiTarget.PLAYGROUND):
                    config.ai_route.refresh_client(cur_used_key, target=ai_target)
                overload_wait = conn_delay(conn_hits)
                if log_callback and not (check_i and check_i()):
                    log_callback(f'{prefix_log} 세션 재연결 -> {int(overload_wait)}초 뒤 재시도 ({conn_hits}/{CONN_MAX_RETRIES})')
                continue

            got_response = True  # 세분화 검열 중 일반 예외는 검열 시도로 센다(끝없이 돌지 않게)
            last_exc = e
            if log_callback and not (check_i and check_i()):
                log_callback(f'{prefix_log} 오류: API 호출 중 예외 발생: {_err_text(e)} -> 재시도 (3배 대기)')

            await rate_limiter.wait()
            await rate_limiter.wait()

            if is_censored and config.USE_ADVANCED_CENSOR:
                censor_data, current_chunk = make_statrt_stain(
                    masked_chunk,
                    shuffle=config.CENSOR_SHUFFLE,
                    extract_mode=config.CENSOR_EXTRACT_MODE,
                    papago=config.CENSOR_PAPAGO
                )
            else:
                is_censored = False
                attempt += 1

    if _is_stopped(check, check_i):
        if log_callback and not (check_i and check_i()):
            log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 중지: 분할 작업을 실행하지 않습니다.')
        return None, 0, True

    if last_exc is not None and (len(lines) <= 2 or depth >= max_split_depth or (depth >= 1 and not split_for_length)):
        # 응답 없이 예외로만 실패: 일본어 원문을 성공처럼 돌려주지 않는다. (원인 모를 예외는 한 번만 나눠 본다)
        if log_callback and not (check_i and check_i()):
            log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 오류: 재시도·분할로도 실패 ({_err_text(last_exc)}) -> 번역 실패로 남깁니다')
        raise ChunkFailedError(f'청크 번역 실패: {_err_text(last_exc)}')

    at_limit = resume_mid is None and (len(lines) <= 2 or depth >= max_split_depth)
    block_limit = split_for_block and depth >= BLOCK_SPLIT_MAX_DEPTH
    if at_limit or block_limit:
        # 일본어 원문을 성공처럼 돌려주지 않는다: 청크 파일에 '완료'로 저장되면 다시 실행해도 재번역되지 않는다
        why = (f'나눠도 검열 차단이 계속됨 (차단 분할 한계 {BLOCK_SPLIT_MAX_DEPTH}단계)' if block_limit and not at_limit
               else f'분할 한계 도달 ({len(lines)}줄, {depth}단계)')
        if best_reply is not None and _IN_OLLAMA_FALLBACK.get():
            # 마지막 수단(Ollama 대체 번역)에서는 거의 다 번역된 응답을 실패로 버리지 않는다:
            # Ollama는 일본어를 몇 % 남기는 일이 잦아 같은 기준으로 다시 보내도 대개 통과하지 못한다
            keep = best_reply[1]
            if expected_img_count > 0:
                keep = restore_img_placeholders(keep, img_tags)
            if has_ruby or ('<rp>' in keep and '<rt>' in keep and '</ruby>' in keep):
                keep = trans_format_to_ruby(keep)
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 경고: {why} -> 한글 {best_reply[0]:.1f}%인 응답을 씁니다. '
                             f'일본어가 남아 있으니 일본어 검사로 고치세요')
            return keep, len(lines), False
        blocked = split_for_block or last_reply_empty or seen_block
        fb_model = _ollama_fallback_model(ai_target) if blocked else ''
        if fb_model:
            # 더 나눌 수 없는 가장 작은 조각만 로컬 Ollama로 번역한다. 실패하면 아래 원래 실패 처리로 간다
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 경고: {why} -> 이 조각({len(lines)}줄)만 Ollama({fb_model})로 번역 시도')
            fb_limiter, fb_sem = _ollama_fallback_slots()
            fb_text = None
            fb_token = _IN_OLLAMA_FALLBACK.set(True)  # 안에서 나는 중지급 오류가 Ollama 워커를 멈추지 않게 (_halt)
            try:
                fb_text, fb_lines, fb_ignore = await _translate_chunk_core(
                    chunk, fb_model, None, fb_limiter, temperature=temperature, max_retries=max_retries,
                    depth=depth, log_callback=log_callback, chunk_idx=chunk_idx, raw=raw, dicts=dicts,
                    check=check, check_i=check_i, br_start=0, isno_x=False, thinking_budget=None,
                    ai_target=AiTarget.OLLAMA, semaphore=fb_sem, concurrency=1, session_id=session_id,
                    term_collector=term_collector, piece_dir=None, piece_path=piece_path,
                )
            except ForceStopException:
                raise
            except Exception as fb_err:
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{chunk_idx} - {fb_model}] [{dtag}] Ollama 대체 번역 실패: {_err_text(fb_err)}')
            else:
                if fb_text is not None and not fb_ignore:
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{chunk_idx} - {fb_model}] [{dtag}] -> 성공: 검열 차단 조각을 Ollama로 번역')
                    return fb_text, fb_lines, False
            finally:
                _IN_OLLAMA_FALLBACK.reset(fb_token)
            if _is_stopped(check, check_i):
                return None, 0, True
        jp_chars = len(JP_PATTERN.findall(chunk))
        if jp_chars <= KEEP_ORIGINAL_MAX_JP_CHARS:
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 경고: {why} -> 짧은 조각(일본어 {jp_chars}자)이라 원문 유지. 남은 일본어는 일본어 검사로 고칠 수 있습니다')
            return chunk, len(lines), False
        if log_callback and not (check_i and check_i()):
            log_callback(f'[{chunk_idx} - {model_name}] [{dtag}] 오류: {why} -> 번역 실패로 남깁니다 (원문 유지 안 함, 다시 실행하면 {"성공한 조각은 두고 이 부분만 다시 요청" if depth and (piece_dir or _IN_OLLAMA_FALLBACK.get()) else "이 청크를 다시 번역"})')
        err_cls = CensorBlockedError if blocked else ChunkFailedError
        raise err_cls(f'청크 번역 실패: {why}')

    if resume_mid is not None:
        mid = resume_mid
    elif delim_split_at is not None:
        mid = delim_split_at
    else:
        mid = len(lines) // 2
        mid = adjust_split_mid(lines, mid, raw)

    if log_callback and not (check_i and check_i()):
        if resume_mid is not None:
            split_type = "[지난 실행에서 실패한 청크: 같은 자리 분할]"
        elif force_split:
            split_type = f"[강제분할: 남은단계 {br_start}]"
        elif delim_split_at is not None:
            split_type = "[구분자 불일치: 회차 경계 분할]"
        elif split_for_length:
            split_type = "[길이 초과: 분할]"
        elif split_for_block:
            split_type = "[검열 차단: 분할]"
        elif split_for_untranslated:
            split_type = "[번역되지 않은 응답: 분할]"
        else:
            split_type = "[검증 실패: 분할]"
        log_callback(
            f'[{chunk_idx} - {model_name}] [{dtag}] {split_type} '
            f'청크 분할 처리 (전반부 {mid}줄, 후반부 {len(lines)-mid}줄)'
        )

    task1 = asyncio.create_task(
        translate_chunk_safe_async(
            chunk=''.join(lines[:mid]),
            model_name=model_name,
            safety_settings=safety_settings,
            rate_limiter=rate_limiter,
            temperature=temperature,
            max_retries=max_retries,
            depth=depth + 1,
            log_callback=log_callback,
            chunk_idx=chunk_idx,
            raw=raw,
            dicts=dicts,
            check=check,
            check_i=check_i,
            br_start=max(0, br_start - 1),
            isno_x=isno_x,
            thinking_budget=cur_thinking_budget,
            ai_target=ai_target,
            semaphore=semaphore,
            concurrency=concurrency,
            session_id=session_id,
            term_collector=term_collector,
            piece_dir=piece_dir,
            piece_path=piece_path + 'a'
        )
    )

    task2 = asyncio.create_task(
        translate_chunk_safe_async(
            chunk=''.join(lines[mid:]),
            model_name=model_name,
            safety_settings=safety_settings,
            rate_limiter=rate_limiter,
            temperature=temperature,
            max_retries=max_retries,
            depth=depth + 1,
            log_callback=log_callback,
            chunk_idx=chunk_idx,
            raw=raw,
            dicts=dicts,
            check=check,
            check_i=check_i,
            br_start=max(0, br_start - 1),
            isno_x=isno_x,
            thinking_budget=cur_thinking_budget,
            ai_target=ai_target,
            semaphore=semaphore,
            concurrency=concurrency,
            session_id=session_id,
            term_collector=term_collector,
            piece_dir=piece_dir,
            piece_path=piece_path + 'b'
        )
    )

    parts = ((task1, ''.join(lines[:mid])), (task2, ''.join(lines[mid:])))

    async def _cancel_both():
        task1.cancel()
        task2.cancel()
        await asyncio.gather(task1, task2, return_exceptions=True)

    def _save_done_piece(task, piece_text):
        """조각 하나가 끝나는 즉시 번역과 나눈 위치를 저장한다 (다음 실행은 나머지만 요청).

        한쪽 실패·중지 때만 저장하면 서버 혼잡으로 둘 다 멈추거나 PC 종료로 프로세스가 끊길 때 이미 비용을 낸
        조각을 잃는다. 청크 전체가 성공하면 update_failed가 그 청크의 조각 폴더를 지운다."""
        if not piece_dir or task.cancelled() or task.exception() is not None:
            return
        text, _, ignore = task.result()
        # 원문 그대로 돌아온 조각('짧은 조각 원문 유지')은 성공 조각으로 굳히지 않는다: 다음에 다시 번역할 기회를 남긴다
        if text is None or ignore or text.strip() == piece_text.strip() or too_much_japanese(text):
            return
        save_piece(piece_dir, piece_text, raw, text)
        save_split(piece_dir, chunk, raw, mid)

    for _task, _piece_text in parts:
        _task.add_done_callback(lambda t, pt=_piece_text: _save_done_piece(t, pt))

    def _keep_done_pieces():
        """성공한 조각은 끝나는 즉시 저장된다(_save_done_piece). 콜백은 다음 이벤트 루프 차례에 돌므로 여기서 한 번 더 확인한다."""
        for task, piece_text in parts:
            if task.done():
                _save_done_piece(task, piece_text)

    first_err = None
    try:
        await asyncio.wait((task1, task2), return_when=asyncio.FIRST_EXCEPTION)
        first_err = next((t.exception() for t in (task1, task2) if t.done() and not t.cancelled() and t.exception()), None)
        if first_err is not None and not (piece_dir and _keeps_sibling(first_err)):
            # 한쪽이 서버 혼잡 등으로 포기하면 다른 쪽도 멈추고 같은 오류로 올린다 (남은 쪽이 혼자 계속 돌지 않게)
            await _cancel_both()
            if isinstance(first_err, (ForceStopException, asyncio.CancelledError)):
                raise ForceStopException()
            raise first_err
        # 검열 차단처럼 이 조각만의 실패면 다른 조각은 끝까지 번역해 저장해 둔다 (다음 실행은 실패한 조각만 다시 요청)
        results = await asyncio.gather(task1, task2, return_exceptions=True)
    except (ForceStopException, asyncio.CancelledError):
        await _cancel_both()
        if piece_dir and first_err is not None and _keeps_sibling(first_err):
            _keep_done_pieces()   # 한쪽이 실패해 남은 쪽을 기다리다 중지됨: 이미 끝난 조각은 남긴다
        raise ForceStopException()

    errors = [r for r in results if isinstance(r, BaseException)]
    if any(isinstance(r, (ForceStopException, asyncio.CancelledError)) for r in errors):
        if errors and any(isinstance(r, ChunkFailedError) for r in errors):
            _keep_done_pieces()
        raise ForceStopException()
    if errors:
        _keep_done_pieces()
        # 두 쪽 다 실패했어도 나눈 위치는 남긴다: 통째로 보내면 또 막힐 원문을 다시 보내지 않게
        # (서버 혼잡만으로 실패했으면 남기지 않는다: 원문 문제가 아니므로 다음엔 통째로 다시 시도)
        if not all(isinstance(r, ServerOverloadError) for r in errors):
            save_split(piece_dir, chunk, raw, mid)
        # 서버 혼잡이 섞였으면 그것을 올린다 (검열 연속 횟수에 혼잡 실패가 섞이지 않게), 아니면 먼저 실패한 쪽
        overload = next((r for r in errors if isinstance(r, ServerOverloadError)), None)
        raise overload or (first_err if first_err in errors else errors[0])

    (part1_text, part1_len, part1_ignore), (part2_text, part2_len, part2_ignore) = results

    if part1_ignore or part2_ignore:
        return None, 0, True

    if part1_text is None or part2_text is None:
        return None, 0, True

    if part1_text and part2_text:
        combined_text = f"{part1_text}\n{part2_text}"
    else:
        combined_text = part1_text or part2_text

    return combined_text, part1_len + part2_len, False
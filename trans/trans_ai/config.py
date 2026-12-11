import asyncio
import re
import time
import weakref

from ai import AiRoute, AiTarget
from system.load_save import load_data, save_data, SAVE_LOCK
from trans.trans_ai_utils import glossary_text, extract_glossary

API = ''
API_KEYS = []
API_INDEX = 0

AI_TARGET = AiRoute.DEFAULT_TARGET
MODEL_NAME = AiRoute.DEFAULT_MODEL
CUSTOM_AI_PROMPT = ''
MAX_RETRIES = 3
MAX_SPLIT_DEPTH = 4
ONE_MAX = False
AUTO_NEW_TERMS = True  # 번역 중 AI가 보고한 새 고유명사를 용어집에 자동 추가
CLAUDE_BUDGET_USD = 20.0  # 번역 실행 1회의 유료 AI 추정 비용 상한(USD). 0이면 무제한
CLAUDE_BATCH = False  # Claude 번역을 Message Batches API(50% 할인, 결과 지연)로 보낸다
GEMINI_BATCH = False  # Gemini 번역을 Batch API(50% 할인, 결과 지연)로 보낸다 (gemini-* 모델만)
BUDGET_INCLUDE_GEMINI = True  # Gemini·Vertex 비용도 상한에 포함 (무료 키만 쓰면 끈다)

USE_ADVANCED_CENSOR = False
CENSOR_SHUFFLE = True
CENSOR_EXTRACT_MODE = "word"
CENSOR_PAPAGO = False
# 나눠도 검열 차단이 풀리지 않는 가장 작은 조각만 로컬 Ollama로 번역한다 (Ollama가 아닌 AI로 번역할 때)
CENSOR_OLLAMA = False
CENSOR_OLLAMA_MODEL = 'qwen3.5:9b'

IMG_TAG_PATTERN = re.compile(r'-img-:[^\s\r\n]+')

_LOOP_LOCKS = weakref.WeakKeyDictionary()
_SAVE_LOCK = SAVE_LOCK  # 스레드마다 이벤트 루프가 달라 asyncio 락만으로는 저장 경쟁을 막지 못한다

# 타깃별 상태. 기본 타깃(Gemini)의 키는 기존 호환을 위해 API/API_KEYS/API_INDEX 전역에 둔다.
# 그 외 타깃의 키는 _TARGET_POOLS[target] = {'keys': [...], 'index': int}
_TARGET_POOLS = {}
_cooldown_until = {}
_overload_until = {}  # target -> 서버 혼잡 공용 대기 끝 시각
_switch_state = {}  # target -> [switches_in_cycle, last_switch_time]
_key_blocks = {}  # target -> {key: blocked_until}. inf = 세션 동안 제외(무효 키)
_key_block_reasons = {}  # target -> {key: 제외 사유} (API 설정 탭의 키 목록이 보여 준다)
_dirty_targets = set()  # 로테이션으로 인덱스가 바뀌었지만 아직 저장하지 않은 타깃

DAILY_QUOTA_BLOCK_SEC = 3600.0  # 일일 할당량 소진 키를 빼 두는 최소 시간 (실제로는 다음 리셋 시각까지, daily_quota_block_sec)
PERMISSION_BLOCK_SEC = 600.0  # 403: 키 외 원인(지역/프로젝트 설정)일 수 있어 세션 전체가 아니라 잠시만 제외

ai_route = AiRoute(ai_target=AI_TARGET, api=API)


def parse_budget(value, default=20.0) -> float:
    """'20', 20, '0 (무제한)' 같은 값을 USD 실수로 바꾼다. 음수·오류는 default."""
    m = re.match(r'\s*(\d+(?:\.\d+)?)', str(value if value is not None else ''))
    if not m:
        return float(default)
    return float(m.group(1))


class ForceStopException(Exception):
    pass


def _tkey(target=None) -> int:
    return int(AiRoute.DEFAULT_TARGET if target is None else target)


def _is_default(target=None) -> bool:
    return _tkey(target) == int(AiRoute.DEFAULT_TARGET)


def _reset_switch_state(target=None):
    """사용자가 키/인덱스를 직접 바꿨을 때: 쿨다운·전환 횟수·제외 목록을 초기화한다."""
    t = _tkey(target)
    _cooldown_until.pop(t, None)
    _overload_until.pop(t, None)
    _switch_state.pop(t, None)
    _key_blocks.pop(t, None)
    _key_block_reasons.pop(t, None)
    _dirty_targets.discard(t)


def _keys_changed_state(target, keys):
    """키 목록이 바뀌었을 때: 쿨다운·전환 횟수는 초기화하되, 목록에 남은 키의 시간제 제외(할당량 소진 등)는 유지한다.

    키 하나를 추가·삭제했다고 이미 소진된 다른 키를 다시 쓰면 같은 오류로 또 막히고 요청만 낭비한다.
    세션 동안 제외(무효 키·크레딧 소진)는 예전처럼 푼다: 목록을 고친 것은 키를 바로잡았거나 충전했다는 뜻일 수 있다."""
    t = _tkey(target)
    blocks = dict(_key_blocks.get(t, {}))
    reasons = dict(_key_block_reasons.get(t, {}))
    _reset_switch_state(target)
    kept = set(keys or [])
    blocks = {k: v for k, v in blocks.items() if k in kept and v < float('inf')}
    if blocks:
        _key_blocks[t] = blocks
        _key_block_reasons[t] = {k: v for k, v in reasons.items() if k in blocks}
    _save_key_blocks()


def _unblock_key(target, key):
    had = key in _key_blocks.get(_tkey(target), {})
    _key_blocks.get(_tkey(target), {}).pop(key, None)
    _key_block_reasons.get(_tkey(target), {}).pop(key, None)
    if had:
        _save_key_blocks()


# ---------- 키 제외 저장 ----------
# 시간이 정해진 제외(일일 할당량 소진 등)는 앱을 다시 켜도 유지한다: 저장 데이터 'translate_key_blocks'
# = {타깃 번호: {키 지문: [풀리는 시각 epoch, 사유]}}. 키 자체 대신 지문(SHA-256 앞 16자)만 남긴다.
# 세션 동안 제외(inf: 무효 키·크레딧 소진)는 저장하지 않는다(키를 고치거나 충전하면 다시 켜서 바로 쓸 수 있게).
KEY_BLOCKS_DATA_KEY = 'translate_key_blocks'


def _key_fp(key):
    import hashlib
    return hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:16]


def _save_key_blocks():
    """지금 걸린 시간제 제외를 저장 데이터에 반영한다. 저장 실패는 무시한다(이번 실행에는 메모리 값이 적용된다)."""
    now = time.time()
    out = {}
    for t, blocks in _key_blocks.items():
        reasons = _key_block_reasons.get(t, {})
        rows = {_key_fp(k): [float(u), reasons.get(k, '')] for k, u in blocks.items() if now < u < float('inf')}
        if rows:
            out[str(t)] = rows
    try:
        with _SAVE_LOCK:
            data = load_data()
            if (data.get(KEY_BLOCKS_DATA_KEY) or {}) == out:
                return
            if out:
                data[KEY_BLOCKS_DATA_KEY] = out
            else:
                data.pop(KEY_BLOCKS_DATA_KEY, None)
            save_data(data)
    except Exception:
        pass


def _restore_key_blocks(data):
    """저장된 시간제 제외를 지금 키 목록에 다시 건다 (앱 시작 시). 이미 풀린 것은 버린다."""
    saved = data.get(KEY_BLOCKS_DATA_KEY) if isinstance(data, dict) else None
    if not isinstance(saved, dict):
        return
    now = time.time()
    for t_str, rows in saved.items():
        if not isinstance(rows, dict):
            continue
        try:
            t = int(t_str)
        except (TypeError, ValueError):
            continue
        by_fp = {_key_fp(k): k for k in get_keys(t)}
        for fp, val in rows.items():
            try:
                until, reason = float(val[0]), str(val[1] or '')
            except (TypeError, ValueError, IndexError):
                continue
            key = by_fp.get(fp)
            if key and now < until < float('inf'):
                _key_blocks.setdefault(t, {})[key] = until
                if reason:
                    _key_block_reasons.setdefault(t, {})[key] = reason


def _us_pacific_offset_hours(utc_dt):
    """미국 태평양 시간의 UTC 오프셋(-7 서머타임 / -8). zoneinfo는 Windows에 시간대 DB가 없을 수 있어 직접 계산한다.

    서머타임: 3월 둘째 일요일 02:00(PST) ~ 11월 첫째 일요일 02:00(PDT)."""
    import datetime as _dt
    y = utc_dt.year

    def nth_sunday(month, n):
        d = _dt.datetime(y, month, 1)
        d += _dt.timedelta(days=(6 - d.weekday()) % 7)
        return d + _dt.timedelta(weeks=n - 1)

    start = nth_sunday(3, 2) + _dt.timedelta(hours=2 + 8)   # 02:00 PST = 10:00 UTC
    end = nth_sunday(11, 1) + _dt.timedelta(hours=2 + 7)    # 02:00 PDT = 09:00 UTC
    naive = utc_dt.replace(tzinfo=None)
    return -7 if start <= naive < end else -8


def daily_quota_block_sec(now=None) -> float:
    """일일 할당량 소진 키를 빼 둘 시간(초): 다음 리셋(Gemini: 태평양 시간 자정)까지, 최소 DAILY_QUOTA_BLOCK_SEC.

    1시간만 빼 두면 하루 한도가 그대로인 키를 한 시간마다 다시 시도해 요청을 낭비한다."""
    import datetime as _dt
    now = time.time() if now is None else float(now)
    utc = _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
    off = _dt.timedelta(hours=_us_pacific_offset_hours(utc))
    local = utc + off
    next_midnight = (local + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    reset_utc = next_midnight - off
    # 자정 직전에 서머타임이 바뀌는 날은 없다 (전환은 02:00): 오프셋은 그대로 써도 된다
    left = (reset_utc - utc).total_seconds() + 60  # 리셋 직후 바로 다시 막히지 않게 1분 여유
    return max(DAILY_QUOTA_BLOCK_SEC, left)


def block_key(target, key, seconds=None, reason=''):
    """키를 제외한다. seconds=None이면 세션 동안(무효 키), 아니면 그 시간 동안(일일 할당량 소진).

    reason: 제외 사유 (API 설정 탭 키 목록에 보인다). 더 늦게 풀리는 차단의 사유를 남긴다."""
    if not key:
        return
    until = float('inf') if seconds is None else time.time() + float(seconds)
    t = _tkey(target)
    blocks = _key_blocks.setdefault(t, {})
    if until >= blocks.get(key, 0.0):
        blocks[key] = until
        if reason:
            _key_block_reasons.setdefault(t, {})[key] = reason
        if until < float('inf'):
            _save_key_blocks()   # 할당량 소진 등은 앱을 다시 켜도 유지


def key_block_info(target, key):
    """지금 제외된 키면 (사유, 풀리는 시각 epoch 또는 inf), 아니면 None."""
    until = _key_blocks.get(_tkey(target), {}).get(key, 0.0)
    if not key or until <= time.time():
        return None
    return _key_block_reasons.get(_tkey(target), {}).get(key, '') or '사용 불가', until


def is_key_usable(target, key) -> bool:
    if not key:
        return False
    return _key_blocks.get(_tkey(target), {}).get(key, 0.0) <= time.time()


def get_usable_keys(target=None):
    """제외되지 않은 고유 키 목록(순서 유지)."""
    seen, out = set(), []
    for k in get_keys(target):
        if k not in seen and is_key_usable(target, k):
            seen.add(k)
            out.append(k)
    return out


def set_cooldown(seconds: float, target=None):
    t = _tkey(target)
    _cooldown_until[t] = max(_cooldown_until.get(t, 0.0), time.time() + float(seconds))


def set_overload_pause(seconds: float, target=None):
    """서버 혼잡(503 등)으로 이 AI의 요청을 잠시 멈춘다. 청크 번역기가 요청 전에 중지를 확인하며 기다린다
    (rate limit 쿨다운과 따로 둔다: 그쪽은 중지를 확인하지 않고 기다려서 긴 혼잡 대기에 쓰면 중지가 늦어진다)."""
    t = _tkey(target)
    _overload_until[t] = max(_overload_until.get(t, 0.0), time.time() + float(seconds))


def get_overload_pause_remaining(target=None) -> float:
    return max(0.0, _overload_until.get(_tkey(target), 0.0) - time.time())


def get_overload_pause_until(target=None) -> float:
    """공용 혼잡 대기가 끝나는 시각(time.time 기준). 걸린 적 없으면 0."""
    return _overload_until.get(_tkey(target), 0.0)


def get_cooldown_remaining(target=None) -> float:
    return max(0.0, _cooldown_until.get(_tkey(target), 0.0) - time.time())


async def wait_cooldown(target=None):
    while True:
        rem = get_cooldown_remaining(target)
        if rem <= 0:
            break
        await asyncio.sleep(min(rem, 0.5))


def _clean_keys(keys):
    if not isinstance(keys, (list, tuple)):
        return []
    return [str(k).strip() for k in keys if str(k).strip()]


def _dedupe_keys(keys, active_index=0):
    """공백 제거·빈 값 제거·중복 제거(첫 등장 순서 유지). 활성 인덱스는 같은 키를 가리키도록 보정한다."""
    items = [str(k).strip() for k in keys] if isinstance(keys, (list, tuple)) else []
    try:
        idx = int(active_index)
    except (ValueError, TypeError):
        idx = 0
    active = items[idx] if 0 <= idx < len(items) else ''
    clean = []
    for k in items:
        if k and k not in clean:
            clean.append(k)
    if not clean:
        return [], 0
    if active in clean:
        return clean, clean.index(active)
    return clean, max(0, min(idx, len(clean) - 1))


def get_keys(target=None):
    """타깃의 API 키 목록."""
    if _is_default(target):
        return API_KEYS
    return _TARGET_POOLS.get(_tkey(target), {}).get('keys', [])


def get_active_key(target=None) -> str:
    """타깃의 현재 활성 API 키."""
    if _is_default(target):
        return API
    pool = _TARGET_POOLS.get(_tkey(target))
    if not pool or not pool['keys']:
        return ''
    return pool['keys'][pool['index']]


def set_target_keys(target, keys, active_index=0):
    """타깃의 키 풀을 메모리에 반영한다. 기본 타깃은 기존 set_api_keys(저장 포함)를 사용한다."""
    if _is_default(target):
        set_api_keys(keys, active_index)
        return
    clean, idx = _dedupe_keys(keys, active_index)
    old_keys, old_idx = get_keys(target), _get_index(target)
    _TARGET_POOLS[_tkey(target)] = {'keys': clean, 'index': idx}
    if set(clean) != set(old_keys):   # 순서만 바꾼 것은 키를 고친 게 아니다: 제외 기록을 그대로 둔다
        _keys_changed_state(target, clean)
    else:
        # 같은 키 목록을 다시 저장(시작/닫기 때의 설정 저장)한 것뿐이면 제외 목록·쿨다운은 유지한다.
        # 사용자가 다른 키를 직접 골랐다면 그 키는 다시 사용 가능하게 한다(수동 재활성화).
        _dirty_targets.discard(_tkey(target))
        old_active = old_keys[old_idx] if 0 <= old_idx < len(old_keys) else None
        if clean and clean[idx] != old_active:   # 다른 키를 직접 골랐을 때만 (순서를 바꿔 번호만 달라진 것은 아니다)
            _unblock_key(target, clean[idx])


def _load_target_pools(data):
    for t in AiRoute.TARGET_NAMES:
        if _is_default(t):
            continue
        single_k, list_k, idx_k = AiRoute.get_storage_keys(t)
        keys = _clean_keys(data.get(list_k, []))
        single = str(data.get(single_k, '') or '').strip()
        if not keys and single:
            keys = [single]
        try:
            idx = int(data.get(idx_k, 0))
        except (ValueError, TypeError):
            idx = 0
        idx = idx if 0 <= idx < len(keys) else 0
        _TARGET_POOLS[int(t)] = {'keys': keys, 'index': idx}
        _reset_switch_state(t)


def _get_switch_lock():
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.Lock()

    if loop not in _LOOP_LOCKS:
        _LOOP_LOCKS[loop] = asyncio.Lock()
    return _LOOP_LOCKS[loop]


def get_client(api_key: str = None):
    return ai_route.get_raw_client(api_key)


def refresh_client(api_key: str = None):
    return ai_route.refresh_client(api_key)


class _ClientProxy:
    def __getattr__(self, name):
        return getattr(get_client(), name)


client = _ClientProxy()
glossary_text.client = client


def set_ai_target(target: int):
    global AI_TARGET
    AI_TARGET = target
    ai_route.set_target(target)


def _save_default_keys():
    """기본 키 목록을 저장한다. 번역 스레드의 용어 저장과 겹치지 않게 저장 락 안에서 최신 데이터에 반영한다."""
    with _SAVE_LOCK:
        data = load_data()
        data['api'] = API
        data['api_keys'] = API_KEYS
        data['api_index'] = API_INDEX
        save_data(data)


def set_api_key(api_key):
    global API, API_KEYS, API_INDEX
    API = api_key.strip() or ''
    ai_route.set_api(API)
    if API:
        if not API_KEYS:
            API_KEYS = [API]
            API_INDEX = 0
        elif 0 <= API_INDEX < len(API_KEYS):
            API_KEYS[API_INDEX] = API
        else:
            API_KEYS.append(API)
            API_INDEX = len(API_KEYS) - 1
    _keys_changed_state(None, API_KEYS)
    _save_default_keys()


def set_api_keys(keys, active_index=0):
    global API, API_KEYS, API_INDEX
    old_keys, old_idx = list(API_KEYS), API_INDEX
    API_KEYS, API_INDEX = _dedupe_keys(keys, active_index)
    API = API_KEYS[API_INDEX] if API_KEYS else ''
    ai_route.set_api(API)
    if set(API_KEYS) != set(old_keys):   # 순서만 바꾼 것은 키를 고친 게 아니다: 제외 기록을 그대로 둔다
        _keys_changed_state(None, API_KEYS)
    else:
        _dirty_targets.discard(_tkey())
        old_active = old_keys[old_idx] if 0 <= old_idx < len(old_keys) else None
        if API_KEYS and API != old_active:
            _unblock_key(None, API)
    _save_default_keys()


def set_api_index(index):
    global API, API_KEYS, API_INDEX
    if not API_KEYS:
        return False
    API_INDEX = max(0, min(int(index), len(API_KEYS) - 1))
    API = API_KEYS[API_INDEX]
    ai_route.set_api(API)
    # 키 목록은 그대로: 쿨다운·전환 상태만 초기화하고, 사용자가 직접 고른 키만 다시 사용 가능하게 한다 (다른 키의 제외는 유지)
    t = _tkey()
    _cooldown_until.pop(t, None)
    _overload_until.pop(t, None)
    _switch_state.pop(t, None)
    _dirty_targets.discard(t)
    _unblock_key(None, API)
    _save_default_keys()
    return True


def _get_index(target=None) -> int:
    if _is_default(target):
        return API_INDEX
    return _TARGET_POOLS.get(_tkey(target), {}).get('index', 0)


def _set_index(target, index):
    """로테이션 중 인덱스 변경은 메모리에만 반영한다. 저장은 persist_key_state()에서 한 번."""
    global API, API_INDEX
    if _is_default(target):
        API_INDEX = index
        API = API_KEYS[API_INDEX]
        ai_route.set_api(API)
    else:
        _TARGET_POOLS[_tkey(target)]['index'] = index
    _dirty_targets.add(_tkey(target))


def persist_key_state():
    """로테이션으로 바뀐 활성 키 인덱스를 한 번에 저장한다(번역 종료/중지 시 호출)."""
    with _SAVE_LOCK:
        if not _dirty_targets:
            return False
        targets = list(_dirty_targets)
        _dirty_targets.clear()
        data = load_data()
        for t in targets:
            single_k, list_k, idx_k = AiRoute.get_storage_keys(t)
            keys = get_keys(t)
            if not keys:
                continue
            idx = _get_index(t)
            data[single_k] = keys[idx]
            data[list_k] = keys
            data[idx_k] = idx
        save_data(data)
        return True


def get_active_index(target=None) -> int:
    return _get_index(target)


def prepare_target_keys(target_list):
    """번역 시작 전 검사. 키가 필요한 타깃마다 활성 키가 제외된 키면 사용 가능한 키로 옮긴다.

    반환: 쓸 수 있는 키가 없는 첫 타깃의 이름. 모두 있으면 None.
    """
    for x in target_list:
        if not AiRoute.requires_key(x):
            continue
        usable = get_usable_keys(x)
        if not usable:
            return AiRoute.get_target_name(x)
        if not is_key_usable(x, get_active_key(x)):
            _set_index(x, get_keys(x).index(usable[0]))
    return None


def _next_usable_index(target, keys, cur_index, failed_key):
    for step in range(1, len(keys) + 1):
        i = (cur_index + step) % len(keys)
        if keys[i] != failed_key and is_key_usable(target, keys[i]):
            return i
    return None


async def switch_away_from_key(failed_key: str, target=None):
    """제외된(무효/할당량 소진) 키에서 다른 사용 가능한 키로 옮긴다.

    반환: (사용 가능한 키가 있는지, 현재 인덱스)
    """
    lock = _get_switch_lock()
    async with lock:
        keys = get_keys(target)
        cur_index = _get_index(target)
        active = get_active_key(target)
        if active != failed_key and is_key_usable(target, active):
            return True, cur_index  # 다른 작업이 이미 옮겼다
        if not keys:
            return False, cur_index
        next_index = _next_usable_index(target, keys, cur_index, failed_key)
        if next_index is None:
            return False, cur_index
        _set_index(target, next_index)
        return True, next_index


async def switch_api_key_safe(failed_key: str, wait_seconds: float = 0, log_callback=None, target=None):
    lock = _get_switch_lock()
    async with lock:
        keys = get_keys(target)
        cur_index = _get_index(target)
        unique_keys = set(get_usable_keys(target)) | {failed_key}
        if len(unique_keys) <= 1:
            return False, cur_index, False, False

        if get_cooldown_remaining(target) > 0:
            return True, cur_index, False, True

        if get_active_key(target) == failed_key:
            t = _tkey(target)
            state = _switch_state.setdefault(t, [0, 0.0])
            now = time.time()
            cooldown_sec = float(wait_seconds) if wait_seconds and float(wait_seconds) > 0 else 5.0
            if state[1] > 0 and (now - state[1]) > max(cooldown_sec, 60.0):
                state[0] = 0
            state[1] = now

            next_index = _next_usable_index(target, keys, cur_index, failed_key)
            if next_index is None:
                return False, cur_index, False, False

            state[0] += 1
            wrapped = state[0] >= len(unique_keys)
            if wrapped:
                state[0] = 0
                set_cooldown(cooldown_sec, target)

            _set_index(target, next_index)
            return True, next_index, True, wrapped
        else:
            return True, cur_index, False, False


def switch_to_next_api_key():
    global API, API_KEYS, API_INDEX
    if len(API_KEYS) <= 1:
        return False
    API_INDEX = (API_INDEX + 1) % len(API_KEYS)
    API = API_KEYS[API_INDEX]
    ai_route.set_api(API)
    _reset_switch_state()
    _save_default_keys()
    return True


def rest():
    global API, API_KEYS, API_INDEX, MAX_RETRIES, MAX_SPLIT_DEPTH, ONE_MAX, AUTO_NEW_TERMS, CLAUDE_BUDGET_USD, CLAUDE_BATCH, GEMINI_BATCH, BUDGET_INCLUDE_GEMINI
    data = load_data()
    try:
        MAX_RETRIES = max(1, min(20, int(data.get('MAX_RETRIES', 3))))
    except (ValueError, TypeError):
        MAX_RETRIES = 3
    try:
        MAX_SPLIT_DEPTH = max(0, min(8, int(data.get('MAX_SPLIT_DEPTH', 4))))
    except (ValueError, TypeError):
        MAX_SPLIT_DEPTH = 4
    ONE_MAX = bool(data.get('ONE_MAX', False))
    AUTO_NEW_TERMS = bool(data.get('translate_auto_new_terms', True))
    CLAUDE_BUDGET_USD = parse_budget(data.get('translate_claude_budget', 20))
    CLAUDE_BATCH = bool(data.get('translate_claude_batch', False))
    GEMINI_BATCH = bool(data.get('translate_gemini_batch', False))
    BUDGET_INCLUDE_GEMINI = bool(data.get('translate_budget_include_gemini', True))
    raw_keys = data.get('api_keys', [])
    if isinstance(raw_keys, list):
        API_KEYS = [str(k).strip() for k in raw_keys if str(k).strip()]
    else:
        API_KEYS = []

    single_api = str(data.get('api', '')).strip()
    if not API_KEYS and single_api:
        API_KEYS = [single_api]

    idx = data.get('api_index', 0)
    try:
        API_INDEX = int(idx)
    except (ValueError, TypeError):
        API_INDEX = 0

    if API_KEYS:
        if API_INDEX < 0 or API_INDEX >= len(API_KEYS):
            API_INDEX = 0
        API = API_KEYS[API_INDEX]
    else:
        API_INDEX = 0
        API = single_api

    ai_route.set_api(API)
    _reset_switch_state()
    _load_target_pools(data)
    _restore_key_blocks(data)


rest()
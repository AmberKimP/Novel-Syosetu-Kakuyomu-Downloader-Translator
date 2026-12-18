import ast
import asyncio
from collections import Counter
import re
import time
from typing import Optional

from ai import AiRoute, AiTarget
from system import events
from system.trans_log import summarize_api_error
from trans.prompt_sanitizer import get_safety_settings
from glossary.glossary import extract_glossary_sample as _extract_glossary_sample
from trans.prom import SYSTEM_PROMPT_EXTRACTION

get_japanese_ratio = None  # 참조용

_COMMON_GLOSSARY_STOPWORDS = {
    "私", "僕", "俺", "彼", "彼女", "君", "お前", "あなた", "貴方", "貴女",
    "貴様", "自分", "みんな", "誰", "何", "どれ", "これ", "それ", "あれ",
    "ここ", "そこ", "あそこ", "どこ", "いつ", "なぜ", "どう", "そう",
    "人", "男", "女", "子", "子供", "大人", "少年", "少女", "青年",
    "父", "母", "兄", "姉", "弟", "妹", "両親", "家族", "友達", "仲間",
    "部屋", "家", "学校", "場所", "空間", "風景", "景色", "手", "目", "口",
    "耳", "顔", "頭", "体", "心", "声", "音", "言葉", "名前", "意味", "理由",
    "方法", "時間", "今日", "明日", "昨日", "今", "昔", "未来", "過去", "現在",
    "最初", "最後", "気持ち", "記憶", "笑顔", "視線", "表情", "空気", "問題",
    "結果", "状況", "関係", "約束", "食事", "飯", "水", "酒", "服", "靴",
    "道", "空", "海", "山", "森", "さん", "ちゃん", "くん", "さま", "様",
    "殿", "たち", "達", "こと", "もの", "ため", "よう", "わけ", "はず",
    "とき", "ところ",
    # 호칭·작위·관직·직업: 고유명사가 아니므로 AI가 고유명사로 분류해도 넣지 않는다.
    "王", "女王", "国王", "王様", "女王様", "王子", "王女", "姫", "姫様", "皇帝", "皇女", "皇子",
    "陛下", "殿下", "閣下", "王妃", "王配", "公爵", "侯爵", "伯爵", "子爵", "男爵", "辺境伯",
    "貴族", "騎士", "大臣", "宰相", "将軍", "領主", "侍女", "メイド", "執事",
    "先生", "兵士", "冒険者",
}

_RE_COUNTER_ONLY = re.compile(r"^\d+[人つ個回階分秒時間年月日本枚匹頭冊本円歳番目度]+$")
_RE_SOURCE_FORBIDDEN_CHARS = re.compile(r"[\r\n。、「」『』！？!?]")
# 단어 첫 글자로 올 수 없는 글자: 작은 가나, 장음, 탁점·반탁점
_FRAGMENT_START_CHARS = set("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶㇰㇱㇲㇳㇴㇵㇶㇷㇸㇹㇺㇻㇼㇽㇾㇿーｰ゛゜ｧｨｩｪｫｬｭｮｯ")

_CATEGORY_PRIORITY = {
    "일반": 0,
    "명칭": 1,
    "제도": 2,
    "고유명사": 3,
    "이름": 4,
}


class AsyncRateLimiter:
    def __init__(self, rpm: float):
        self.interval = 60.0 / max(float(rpm), 0.1)
        self.lock = asyncio.Lock()
        self.last_called = 0.0

    async def wait(self):
        async with self.lock:
            now = asyncio.get_running_loop().time()
            elapsed = now - self.last_called
            if elapsed < self.interval:
                await asyncio.sleep(self.interval - elapsed)
            self.last_called = asyncio.get_running_loop().time()


def _get_route(model: Optional[str] = None, ai_target: Optional[int] = None):
    if model:
        target = int(ai_target) if ai_target is not None else AiRoute.detect_target(model)
        resolved_model = model
    else:
        target = int(ai_target) if ai_target is not None else AiRoute.DEFAULT_TARGET
        resolved_model = AiRoute.get_default_model(target)

    try:
        from trans.trans_ai import config as trans_config
        route = trans_config.ai_route
    except Exception:
        route = AiRoute(ai_target=target)

    return route, target, resolved_model


def _target_api_key(target):
    """타깃별 활성 API 키. 키가 필요 없는 타깃(Playground/Ollama)은 None."""
    if not AiRoute.requires_key(target):
        return None
    try:
        from trans.trans_ai import config as trans_config
    except ImportError:
        return None
    return trans_config.get_active_key(target) or None


class _NoUsableKey(Exception):
    """사용 가능한 API 키가 모두 제외되어 추출을 계속할 수 없다."""


async def _rotate_on_key_error(err, target, failed_key, route, session_id, log_callback, prefix):
    """인증/일일 할당량 오류면 키를 제외하고 다음 키로 옮긴다(번역과 같은 정책).

    반환: None(키 오류 아님), True(전환됨/이미 전환됨 -> 현재 키로 재시도).
    사용 가능한 키가 없으면 _NoUsableKey를 던진다.
    """
    from trans.trans_ai import config as trans_config
    if not AiRoute.requires_key(target) or not failed_key:
        return None

    if route.is_auth_error(err, target=target):
        permanent = route.is_permanent_auth_error(err, target=target)
        trans_config.block_key(target, failed_key, None if permanent else trans_config.PERMISSION_BLOCK_SEC, '인증 실패')
        reason = f"인증 실패: {err}"
    elif route.is_rate_limit_error(err, target=target) and route.is_daily_quota_error(err, target=target):
        trans_config.block_key(target, failed_key, trans_config.daily_quota_block_sec(), '일일 할당량 소진')
        reason = "일일 할당량 소진"
    else:
        return None

    # 같은 죽은 키로 동시에 실패한 다른 청크는 이미 옮겨진 키로 그냥 재시도한다(전환은 락 안에서 한 번만).
    was_active = trans_config.get_active_key(target) == failed_key
    has_key, new_idx = await trans_config.switch_away_from_key(failed_key, target=target)
    if not has_key:
        if log_callback:
            log_callback(f"{prefix} 에러: 유효한 API 키 없음 ({reason}) -> 용어집 추출 중단")
        raise _NoUsableKey()
    if was_active:
        try:
            route.refresh_client(trans_config.get_active_key(target), session_id=session_id, target=target)
        except Exception:
            pass
        if log_callback:
            log_callback(f"{prefix} 경고: {reason} -> 해당 키를 제외하고 [{new_idx}]번 키로 재시도")
    return True


def _split_glossary_text(text, chunk):
    if not text:
        return []

    try:
        chunk = int(chunk)
    except (TypeError, ValueError):
        chunk = 5000

    chunk = max(100, chunk)
    lines = text.splitlines(keepends=True)
    chunks = []
    current = []
    current_length = 0

    for line in lines:
        line_length = len(line)
        if current and current_length + line_length > chunk:
            chunks.append("".join(current))
            current = []
            current_length = 0

        current.append(line)
        current_length += line_length

        if current_length >= chunk:
            chunks.append("".join(current))
            current = []
            current_length = 0

    if current:
        chunks.append("".join(current))

    return chunks


def _is_kanji_char(code):
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
    )


def _is_japanese_text(text):
    if not text:
        return False
    for char in text:
        code = ord(char)
        if (
            0x3040 <= code <= 0x309F
            or 0x30A0 <= code <= 0x30FF
            or 0x31F0 <= code <= 0x31FF
            or 0xFF65 <= code <= 0xFF9F
            or _is_kanji_char(code)
        ):
            return True
    return False


def _is_korean_text(text):
    if not text:
        return False
    return any(0xAC00 <= ord(char) <= 0xD7A3 for char in text)


def _has_any_hangul(text):
    if not text:
        return False
    for char in text:
        code = ord(char)
        if (
            0x1100 <= code <= 0x11FF
            or 0x3130 <= code <= 0x318F
            or 0xAC00 <= code <= 0xD7A3
        ):
            return True
    return False


def _has_cjk_or_japanese(text):
    if not text:
        return False
    for char in text:
        code = ord(char)
        if (
            0x2E80 <= code <= 0x2FDF
            or 0x3005 <= code <= 0x3007
            or 0x303B <= code <= 0x30FF
            or 0x3100 <= code <= 0x312F
            or 0x31A0 <= code <= 0x31BF
            or 0x31F0 <= code <= 0x31FF
            or 0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0xFF65 <= code <= 0xFF9F
            or 0x20000 <= code <= 0x2CEAF
            or 0x2F800 <= code <= 0x2FA1F
        ):
            return True
    return False


def _is_valid_source_term(source, normalized_chunk=None):
    if not source:
        return False
    if source in _COMMON_GLOSSARY_STOPWORDS:
        return False
    # 한 글자 원어는 받지 않는다: '雪(유키)'·'春(하루)'처럼 일반 단어로도 쓰여, 그 글자가 나오는 거의 모든 청크에
    # 이름으로 번역하라는 지시가 붙는다 (2026-12-11 로그: 市→오이치, 雪→유키 등 41개)
    if len(source) == 1:
        return False
    # 작은 가나·장음으로 시작하는 원어는 단어의 조각이다 (예: 'レッド'에서 잘린 'ッド')
    if source[0] in _FRAGMENT_START_CHARS:
        return False
    if _RE_SOURCE_FORBIDDEN_CHARS.search(source):
        return False
    if _RE_COUNTER_ONLY.match(source):
        return False
    if _has_any_hangul(source):
        return False
    if not _is_japanese_text(source):
        return False
    if normalized_chunk is not None:
        normalized_source = re.sub(r"\s+", "", source)
        if not normalized_source or normalized_source not in normalized_chunk:
            return False
    return True


def _is_valid_target_term(source, target):
    if not target:
        return False
    if target == source:
        return False
    if not _is_korean_text(target):
        return False
    if _has_cjk_or_japanese(target):
        return False
    return True


VALID_CATEGORIES = {"이름", "고유명사", "일반", "제도", "명칭"}


def _parse_glossary_response(response_text, log_callback=None, chunk_text=None):
    result = {}
    if not response_text:
        return result

    normalized_chunk = re.sub(r"\s+", "", chunk_text) if chunk_text else None

    text = response_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:python|text)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)

    lines = text.splitlines()

    for line in lines:
        line = line.strip()
        if not line:
            continue

        try:
            value = ast.literal_eval(line)
            if not isinstance(value, tuple) or len(value) != 3:
                continue

            source, target, category = value
            if not isinstance(source, str) or not isinstance(target, str) or not isinstance(category, str):
                continue

            source = source.strip()
            target = target.strip()
            category = category.strip()

            if not source or not target:
                continue

            if category not in VALID_CATEGORIES:
                if "이름" in category or "인명" in category:
                    category = "이름"
                elif "고유" in category:
                    category = "고유명사"
                elif "제도" in category:
                    category = "제도"
                elif "명칭" in category or "호칭" in category:
                    category = "명칭"
                else:
                    category = "일반"

            if not _is_valid_source_term(source, normalized_chunk):
                continue
            if not _is_valid_target_term(source, target):
                continue

            result[source] = (target, category)

        except Exception:
            continue

    return result


def _is_blocked_by_safety(response=None, exception=None) -> bool:
    if exception is not None:
        err_msg = str(exception).lower()
        return "safety" in err_msg or "blocked" in err_msg

    # 입력 자체가 막힌 경우(prompt_feedback.block_reason, 후보 없음)나 생성 중 검열로 멈춘 경우:
    # 같은 본문을 다시 보내도 또 막히므로 재시도하지 않는다
    reason = str(getattr(response, "reason", "") or "")
    if reason.startswith(("입력 차단:", "Claude 출력 필터 차단", "Claude 거절")):
        return True
    if reason.startswith("출력 중단: "):
        finish = reason.split(": ", 1)[1].split(" ")[0]
        if finish in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"):  # RECITATION은 다시 보내면 통과할 때가 많다
            return True

    raw = getattr(response, "raw_response", response)
    if raw is not None:
        try:
            if hasattr(raw, "candidates") and raw.candidates:
                finish_reason = getattr(raw.candidates[0], "finish_reason", None)
                if finish_reason and "SAFETY" in str(finish_reason).upper():
                    return True
        except Exception:
            pass

        try:
            _ = getattr(raw, "text", None)
        except Exception as e:
            if "safety" in str(e).lower() or "blocked" in str(e).lower():
                return True

    return False


GLOSSARY_HALF_MIN_CHARS = 1000   # 이보다 짧은 청크는 검열돼도 나누지 않는다


def _split_in_half(text):
    """줄 경계에서 반으로 나눈다. 너무 짧거나 줄이 하나뿐이면 None."""
    if not text or len(text) < GLOSSARY_HALF_MIN_CHARS:
        return None
    mid = len(text) // 2
    cut = text.rfind("\n", 0, mid)
    if cut <= 0:
        cut = text.find("\n", mid)
    if cut <= 0 or cut >= len(text) - 1:
        return None
    return text[:cut + 1], text[cut + 1:]


# 서버 혼잡(503 등) 대기: 번역(chunk_translator)처럼 10·20·40·80초 기다리며 같은 청크를 다시 보낸다.
# 대기 없이 라운드만 돌면 혼잡이 1분 안에 풀리지 않을 때 청크를 버린다 (2026-12-14 로그: 40초 만에 5개 중 1개 포기).
# 용어집은 번역 전에 돌므로 번역(최대 6회, 약 10분)보다 짧게 잡는다.
GLOSSARY_OVERLOAD_WAITS = 4
GLOSSARY_OVERLOAD_BASE_WAIT = 10.0
GLOSSARY_SOFT_OVERLOAD_WAITS = 2   # 500·504는 요청 자체 문제일 수 있어 이만큼만 기다린다 (번역과 같은 규칙)


async def _sleep_unless_checked(seconds, check):
    """seconds 동안 기다린다. 그사이 중지되면 False."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while True:
        if check and check():
            return False
        left = end - loop.time()
        if left <= 0:
            return True
        await asyncio.sleep(min(0.5, left))


async def _call_chunk_api_once(
    chunk_text,
    chunk_idx,
    total_chunks,
    rate_limiter: AsyncRateLimiter,
    log_callback=None,
    model=None,
    ai_target=None,
    session_id=None,
    check=None,
    chunk_callback=None,
    concurrency=1,
):
    if check and check():
        return False, None, False
    with events.waiting("rpm"):
        await rate_limiter.wait()
    if check and check():
        return False, None, False
    route, target, model_name = _get_route(model, ai_target)
    prefix = f"[용어집 {chunk_idx}/{total_chunks}]"
    overload_hits = 0

    while True:
        api_key = _target_api_key(target)
        setting = {
            "ai_target": target,
            "model_name": model_name,
            "system_instruction": SYSTEM_PROMPT_EXTRACTION,
            "temperature": 0.1,
            "top_p": 0.8,
            "safety_settings": get_safety_settings(),
            "session_id": session_id,
            "api_key": api_key,
            # Playground는 동일 session_id 안에서 풀(pool)로 동시 요청을 처리한다. 다른 타깃은 무시한다.
            "concurrency": concurrency,
        }

        try:
            response = await route.send_text(
                message=f"다음 일본어 본문에서 용어집을 추출하십시오.\n\n{chunk_text}",
                setting=setting
            )

            if _is_blocked_by_safety(response=response):
                events.emit("verdict", v="blocked")
                if log_callback:
                    log_callback(f"{prefix} 안전 검열에 의해 차단됨")
                return False, None, True

            if not response or not response.text:
                events.emit("verdict", v="empty", why=getattr(response, "reason", None) or None)
                return False, None, False

            parsed = _parse_glossary_response(response.text, log_callback, chunk_text=chunk_text)
            events.emit("verdict", v="ok" if parsed else "no_terms", terms=len(parsed) if parsed else 0,
                        out_chars=len(response.text))
            return True, parsed, False

        except Exception as e:
            if _is_blocked_by_safety(exception=e):
                if log_callback:
                    log_callback(f"{prefix} 검열 예외 감지 ({e})")
                return False, None, True

            if await _rotate_on_key_error(e, target, api_key, route, session_id, log_callback, prefix):
                continue

            if route.is_connection_error(e, target=target):
                route.refresh_client(_target_api_key(target), session_id=session_id, target=target)
                if log_callback:
                    log_callback(f"{prefix} 세션 연결 끊김 -> 재연결 완료")

            if _should_wait_overload(route, e, target, overload_hits):
                overload_hits += 1
                wait = GLOSSARY_OVERLOAD_BASE_WAIT * (2 ** (overload_hits - 1))
                events.emit("wait", reason="overload", s=wait, hit=overload_hits, max=GLOSSARY_OVERLOAD_WAITS)
                if log_callback:
                    log_callback(f"{prefix} 서버 혼잡: {_short_err(e)} -> {int(wait)}초 후 다시 요청 "
                                 f"(혼잡 대기 {overload_hits}/{GLOSSARY_OVERLOAD_WAITS})")
                with events.waiting("overload"):
                    resumed = await _sleep_unless_checked(wait, check)
                if not resumed:
                    return False, None, False
                with events.waiting("rpm"):
                    await rate_limiter.wait()
                continue

            if log_callback:
                log_callback(f"{prefix} 일시 오류: {e} (다른 청크로 순서 양보)")
            return False, None, False


def _should_wait_overload(route, err, target, hits):
    """서버 혼잡이라 기다렸다 같은 청크를 다시 보낼까."""
    if hits >= GLOSSARY_OVERLOAD_WAITS:
        return False
    try:
        if not route.is_overload_error(err, target=target):
            return False
        # 500·504가 계속되면 기다려도 소용없을 수 있다: 503(혼잡)만 끝까지 기다린다
        return hits < GLOSSARY_SOFT_OVERLOAD_WAITS or route.is_busy_error(err, target=target)
    except Exception:
        return False


def _short_err(err):
    brief = summarize_api_error(err)
    if brief:
        return brief
    text = str(err).replace("\n", " ")
    return text if len(text) <= 120 else text[:117] + "..."


class GlossaryResult(dict):
    """추출 결과 용어집. complete: 모든 청크를 읽었는가 (검열로 건너뛴 청크도 읽은 것으로 친다).

    중지했을 때 끝까지 받은 결과만 저장하려고 쓴다: 일부만 받은 용어집을 저장하면
    그 작품은 '용어집 있음'이 되어 다음 자동 생성에서 빠진다.
    """
    complete = False


def _select_best_category(categories):
    counts = Counter(categories)
    return max(
        counts.keys(),
        key=lambda cat: (counts[cat], -_CATEGORY_PRIORITY.get(cat, 99)),
    )


async def _extract_glossary_body(
    all_text,
    paserent,
    chunk,
    log_callback=None,
    model=None,
    RPM=5,
    max_retries=2,
    ai_target=None,
    session_id=None,
    check=None,
    chunk_callback=None,
    max_chunks=None,
    concurrency=1,
):
    if not all_text:
        if log_callback:
            log_callback("용어집 추출 실패: 입력 텍스트가 비어있음")
        return {}

    try:
        paserent_value = float(paserent)
    except (TypeError, ValueError):
        paserent_value = 10.0

    try:
        chunk_value = int(chunk)
    except (TypeError, ValueError):
        chunk_value = 5000

    try:
        concurrency_value = max(1, min(5, int(concurrency)))
    except (TypeError, ValueError):
        concurrency_value = 1

    max_chunks_value = None
    if max_chunks is not None:
        try:
            max_chunks_value = max(1, int(max_chunks))
        except (TypeError, ValueError):
            max_chunks_value = None

    if max_chunks_value is not None:
        # 청크 수 -> 글자 예산(%)으로 환산. 문장 단위 샘플링은 그대로 유지한다.
        paserent_value = min(100.0, max_chunks_value * max(1, chunk_value) / len(all_text) * 100.0)

    sample_text = _extract_glossary_sample(all_text, paserent_value)
    if not sample_text:
        return {}

    chunks = _split_glossary_text(sample_text, chunk_value)
    if max_chunks_value is not None:
        chunks = chunks[:max_chunks_value]   # 분석 청크 수만큼 앞에서부터 보낸다
    if not chunks:
        return {}

    route, target, resolved_model = _get_route(model, ai_target)
    total_chunks = len(chunks)
    if chunk_callback:
        chunk_callback({
            "type": "init",
            "session_id": session_id or f"glossary_{id(chunks)}",
            "kind": "AI 용어집",
            "title": "AI 용어집 추출",
            "retry_config": {
                "model_name": resolved_model,
                "rpm": RPM,
                "ai_target": target,
            },
            "chunks": [
                {"idx": i, "source": c, "status": "대기중", "result": ""}
                for i, c in enumerate(chunks, 1)
            ],
        })
    if log_callback:
        log_callback(f"용어집 분석 시작: 총 {total_chunks}개 청크 (타깃: {target}, 모델: {resolved_model}, RPM: {RPM})")

    rate_limiter = AsyncRateLimiter(rpm=RPM)
    pending_queue = list(enumerate(chunks, 1))

    glossary_raw_data = {}
    finished_idx = set()   # 다 읽은 청크 번호 (성공 + 검열로 건너뜀)
    no_key = False
    censored_chunks = []   # 안전 검열로 버린 청크 번호 (끝 요약에 알린다)

    for round_num in range(1, max_retries + 2):
        if not pending_queue or no_key or (check and check()):
            break

        failed_queue = []
        if round_num > 1 and log_callback:
            log_callback(f"[재시도 {round_num - 1}] 남은 실패 청크 {len(pending_queue)}개 후순위 재시도 시작")

        semaphore = asyncio.Semaphore(concurrency_value)

        async def _retry_censored_halves(idx, chunk_text):
            """검열된 청크를 줄 경계에서 반으로 나눠 다시 추출한다.

            반환: 합친 결과 dict / None(나눌 수 없거나 두 조각 모두 검열) / 'retry'(일시 오류·키 없음: 다음 라운드에 다시)."""
            nonlocal no_key
            halves = _split_in_half(chunk_text)
            if halves is None:
                return None
            if log_callback:
                log_callback(f"[용어집 {idx}/{total_chunks}] 반으로 나눠 다시 시도합니다")
            merged, any_ok = {}, False
            for tag, half in zip("ab", halves):
                if no_key or (check and check()):
                    return 'retry'
                try:
                    ok, parsed, censored = await _call_chunk_api_once(
                        chunk_text=half, chunk_idx=f"{idx}{tag}", total_chunks=total_chunks,
                        rate_limiter=rate_limiter, log_callback=log_callback, model=resolved_model,
                        ai_target=target, session_id=session_id, check=check, concurrency=concurrency_value,
                    )
                except _NoUsableKey:
                    no_key = True
                    return 'retry'
                if ok and parsed is not None:
                    any_ok = True
                    for src, val in parsed.items():
                        merged.setdefault(src, val)
                elif not censored:
                    return 'retry'   # 검열이 아닌 일시 오류: 이 청크를 통째로 다음 라운드에 다시 보낸다
            return merged if any_ok else None

        async def _run_one(idx, chunk_text):
            # 반환: None(미실행/검열 포기), (True, parsed), (False, None)
            nonlocal no_key
            events.annotate(chunk=idx)   # gather가 청크마다 태스크를 따로 만든다: 이 청크의 요청에만 붙는다
            t_slot = time.monotonic()
            async with semaphore:
                events.queued("slot", t_slot)
                if no_key or (check and check()):
                    return None
                if chunk_callback:
                    chunk_callback({"type": "status", "session_id": session_id or f"glossary_{id(chunks)}", "idx": idx, "status": "진행중"})
                if log_callback:
                    log_callback(f"[용어집 {idx}/{total_chunks}] 추출 요청 중...")

                try:
                    success, parsed_dict, is_censored = await _call_chunk_api_once(
                        chunk_text=chunk_text,
                        chunk_idx=idx,
                        total_chunks=total_chunks,
                        rate_limiter=rate_limiter,
                        log_callback=log_callback,
                        model=resolved_model,
                        ai_target=target,
                        session_id=session_id,
                        check=check,
                        concurrency=concurrency_value,
                    )
                except _NoUsableKey:
                    no_key = True
                    if chunk_callback:
                        chunk_callback({"type": "status", "session_id": session_id or f"glossary_{id(chunks)}", "idx": idx, "status": "오류", "result": ""})
                    return None

                if is_censored:
                    # 검열은 청크 일부 때문인 경우가 많다: 반으로 나눠 한 번 더 보낸다 (나눈 조각이 또 막히면 그 조각만 버린다)
                    parsed_dict = await _retry_censored_halves(idx, chunk_text)
                    if parsed_dict == 'retry':
                        if chunk_callback:
                            chunk_callback({"type": "status", "session_id": session_id or f"glossary_{id(chunks)}", "idx": idx, "status": "오류", "result": ""})
                        return None if no_key else (False, None)
                    if parsed_dict is None:
                        if log_callback:
                            log_callback(f"[용어집 {idx}/{total_chunks}] 검열로 차단되어 이 청크는 건너뜁니다")
                        censored_chunks.append(idx)
                        finished_idx.add(idx)
                        return None
                    success = True

                if success and parsed_dict is not None:
                    if chunk_callback:
                        formatted_terms = "\n".join(f"{src} -> {tgt} ({cat})" for src, (tgt, cat) in parsed_dict.items())
                        chunk_callback({"type": "status", "session_id": session_id or f"glossary_{id(chunks)}", "idx": idx, "status": "완료", "result": formatted_terms})
                    if log_callback:
                        log_callback(f"[용어집 {idx}/{total_chunks}] {len(parsed_dict)}개 단어 추출 완료")
                    return True, parsed_dict

                if chunk_callback:
                    chunk_callback({"type": "status", "session_id": session_id or f"glossary_{id(chunks)}", "idx": idx, "status": "오류", "result": ""})
                return False, None

        results = await asyncio.gather(*(_run_one(idx, text) for idx, text in pending_queue))

        # 완료 순서와 무관하게 청크 번호 순으로 병합해 Counter 동률 결과를 결정적으로 유지한다.
        for (idx, chunk_text), res in zip(pending_queue, results):
            if res is None:
                continue
            ok, parsed_dict = res
            if not ok:
                failed_queue.append((idx, chunk_text))
                continue
            finished_idx.add(idx)
            for src, (tgt, cat) in parsed_dict.items():
                if src not in glossary_raw_data:
                    glossary_raw_data[src] = {"targets": [], "categories": []}
                glossary_raw_data[src]["targets"].append(tgt)
                glossary_raw_data[src]["categories"].append(cat)

        pending_queue = failed_queue

    if pending_queue and log_callback:
        log_callback(f"[경고] 최종적으로 {len(pending_queue)}개 청크가 처리되지 못했습니다.")

    # 용어집에는 고유명사(이름·고유명사)만 넣는다. 호칭·관직·제도(명칭·제도)와 일반 단어는 버린다.
    final_glossary = GlossaryResult()
    final_glossary.complete = len(finished_idx) == total_chunks
    ignored_general = 0
    ignored_invalid = 0

    for source, data in glossary_raw_data.items():
        targets = data["targets"]
        categories = data["categories"]

        if not targets:
            continue

        best_target, _ = Counter(targets).most_common(1)[0]
        best_category = _select_best_category(categories)

        if not _is_valid_source_term(source) or not _is_valid_target_term(source, best_target):
            ignored_invalid += 1
            continue

        if get_japanese_ratio and get_japanese_ratio(best_target) != 0:
            ignored_invalid += 1
            continue

        if best_category in ("이름", "고유명사"):
            final_glossary[source] = best_target
        else:
            ignored_general += 1

    if log_callback:
        log_callback(
            f"최종 용어집 확정: 총 {len(final_glossary)}개 "
            f"(제외: 일반·호칭·제도 {ignored_general}개, 형식 오류 {ignored_invalid}개)"
            + (f" / 검열 차단으로 읽지 못한 청크 {len(censored_chunks)}개 ({', '.join(map(str, sorted(censored_chunks)))}번)"
               f": 그 부분의 용어는 빠졌습니다" if censored_chunks else "")
        )

    return final_glossary


async def _extract_glossary_async(*args, **kwargs):
    """키가 필요한 타깃이면 시작 전 사용 가능한 키를 확인하고, 끝나면 로테이션된 키 상태를 저장한다."""
    from trans.trans_ai import config as trans_config
    _, target, _ = _get_route(kwargs.get("model"), kwargs.get("ai_target"))
    missing = trans_config.prepare_target_keys([target])
    if missing:
        raise RuntimeError(f"{missing} API 키가 설정되지 않았거나 사용 가능한 키가 없습니다.")
    try:
        with events.bind(task="glossary", sid=kwargs.get("session_id")), \
                events.job("glossary", model=kwargs.get("model"), chars=len(args[0]) if args and args[0] else 0) as sp:
            result = await _extract_glossary_body(*args, **kwargs)
            sp["terms"] = len(result) if result else 0
            sp["complete"] = getattr(result, "complete", None)
            return result
    finally:
        trans_config.persist_key_state()


def extract_glossary(
    all_text,
    paserent=10,
    chunk=5000,
    log_callback=None,
    model=None,
    RPM=5,
    ai_target=None,
    session_id=None,
    check=None,
    chunk_callback=None,
    max_chunks=None,
    concurrency=1,
):
    return asyncio.run(
        _extract_glossary_async(
            max_chunks=max_chunks,
            concurrency=concurrency,
            all_text=all_text,
            paserent=paserent,
            chunk=chunk,
            log_callback=log_callback,
            model=model,
            RPM=RPM,
            ai_target=ai_target,
            session_id=session_id,
            check=check,
            chunk_callback=chunk_callback,
        )
    )
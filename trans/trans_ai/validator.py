from trans.prompt_sanitizer import make_statrt_stain
from trans.trans_ai_utils import (
    get_japanese_ratio,
    get_korean_ratio,
    get_linebreak_preservation_ratio,
    JP_PATTERN
)
from . import config
import re

_HANGUL_RE = re.compile(r'[가-힣]')


def get_ratio_thresholds(text_len):
    if text_len < 100:
        return 60.0, 5.0, 30.0
    elif text_len < 600:
        return 70.0, 3.0, 70.0
    elif text_len < 1500:
        return 75.0, 1.5, 75.0
    elif text_len < 9000:
        return 80.0, 1.2, 90.0
    else:
        return 80.0, 1.1, 90.0


# 거의 다 번역된 응답(한글 95% 이상, 일본어 3% 미만)은 일본어 기준을 살짝 넘어도 받는다.
# 다시 요청하면 출력 토큰 전체가 다시 청구되는데, 남은 일본어는 대개 고유명사·짧은 구절이라 일본어 검사로 고칠 수 있다.
LENIENT_MIN_KO = 95.0
LENIENT_MAX_JP = 3.0
LENIENT_MAX_JP_CHARS = 80   # 긴 청크에서 문단째 빠진 번역까지 받지 않도록 남은 일본어 글자 수도 제한한다
LENIENT_JP_CHARS_PER_LEN = 0.015  # 긴 청크는 원문 길이의 1.5%까지 허용한다 (10000자 청크 = 150자): 고정 80자면 1% 남짓만 남아도 다시 요청했다


# 몇 글자만 남은 응답: 짧은 조각이나 영문이 섞인 청크는 비율(한글 95%·일본어 3%)이 쉽게 기준을 넘는다
# (2026-12-11 로그: 청크 1058이 같은 일본어 24자 때문에 약 14번 요청). 남은 일본어가 이만큼 이하이고
# 한글이 일본어보다 압도적으로 많으면(한글/(한글+일본어) 90% 이상) 받는다. 남은 일본어는 일본어 검사로 고친다.
NEAR_DONE_MAX_JP_CHARS = 30
NEAR_DONE_MIN_KO_SHARE = 0.90

RETRY_JP_CHARS_FACTOR = 2   # 다시 받은 응답은 남은 일본어 글자 수 상한을 이만큼 늘린다


def lenient_max_jp_chars(text_len, retry=False):
    """거의 다 번역된 응답에 남아도 되는 일본어 글자 수: 80자 또는 원문 길이의 1.5% 중 큰 쪽.

    retry: 이미 한 번 조건 미달로 다시 받은 응답이면 상한을 2배로 둔다. 한글 95% 이상인데 일본어 글자가
    조금 넘친 응답은 같은 크기로 다시 보내도 대개 비슷하게 남는다 (2026-12-11 로그: 218·121·169자로 3번 실패 후 분할).
    남은 일본어는 일본어 검사로 고친다."""
    cap = max(LENIENT_MAX_JP_CHARS, int(text_len * LENIENT_JP_CHARS_PER_LEN))
    return cap * RETRY_JP_CHARS_FACTOR if retry else cap


def validate_translation_ratios(masked_chunk, check_text, raw, retry=False):
    jp_ratio = get_japanese_ratio(check_text)
    ko_ratio = get_korean_ratio(check_text)
    text_len = len(masked_chunk.strip())
    min_ko_ratio, max_jp_ratio, min_line_ratio = get_ratio_thresholds(text_len)

    if raw:
        line_ratio = get_linebreak_preservation_ratio(masked_chunk, check_text)
        line_ok = line_ratio >= min_line_ratio
    else:
        line_ratio = 100.0
        line_ok = True

    strict = jp_ratio < max_jp_ratio and ko_ratio >= min_ko_ratio
    lenient = (jp_ratio < max(max_jp_ratio, LENIENT_MAX_JP) and ko_ratio >= max(min_ko_ratio, LENIENT_MIN_KO)
               and len(JP_PATTERN.findall(check_text or '')) <= lenient_max_jp_chars(text_len, retry))
    jp_chars = len(JP_PATTERN.findall(check_text or ''))
    ko_chars = len(_HANGUL_RE.findall(check_text or ''))
    near_done = (jp_chars <= NEAR_DONE_MAX_JP_CHARS and ko_chars > 0 and ko_ratio >= min_ko_ratio
                 and ko_chars / (ko_chars + jp_chars) >= NEAR_DONE_MIN_KO_SHARE)
    success = line_ok and (strict or lenient or near_done)

    return success, jp_ratio, ko_ratio, min_ko_ratio, max_jp_ratio, line_ratio


def reset_or_retry_censor(masked_chunk, is_censored, attempt):
    if is_censored and config.USE_ADVANCED_CENSOR:
        censor_data, current_chunk = make_statrt_stain(
            masked_chunk,
            shuffle=config.CENSOR_SHUFFLE,
            extract_mode=config.CENSOR_EXTRACT_MODE,
            papago=config.CENSOR_PAPAGO
        )
        return current_chunk, True, censor_data, attempt
    else:
        return masked_chunk, False, None, attempt + 1
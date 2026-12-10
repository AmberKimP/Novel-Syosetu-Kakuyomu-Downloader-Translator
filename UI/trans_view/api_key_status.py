"""[10] API 설정 탭의 키 목록: 키 내용은 숨기고 앞 3글자만 보이며, 활성 여부와 사용량 소진(제외) 여부를 보인다.

제외 상태는 번역기(trans_ai.config)가 이번 실행 중에 기록한 것이다: 일일 할당량·크레딧 소진·인증 실패.
프로그램을 다시 켜면 비워진다(기록이 메모리에만 있다).
"""
from datetime import datetime

from ai import AiRoute
from system.load_save import load_data
from trans.trans_ai import config as trans_config

NAME_CHARS = 3
HELP_TEXT = ('키 내용은 보이지 않습니다. 사용량 소진은 이번 실행 중 할당량·크레딧 소진이나 인증 실패로 '
             '제외된 키입니다 (프로그램을 다시 켜면 초기화).')


def mask_key(key):
    """키 이름: 앞 3글자만 보인다 (나머지는 '…')."""
    s = str(key or '').strip()
    return s[:NAME_CHARS] + ('…' if len(s) > NAME_CHARS else '')


def saved_keys(target, data=None):
    """저장된 키 목록과 저장된 활성 번호 (API 키 관리 창 [11]과 같은 규칙: 단일 키가 목록에 없으면 맨 앞)."""
    data = load_data() if data is None else data
    single_k, list_k, idx_k = AiRoute.get_storage_keys(target)
    raw = data.get(list_k, [])
    keys = []
    for k in raw if isinstance(raw, list) else []:
        k = str(k).strip()
        if k and k not in keys:
            keys.append(k)
    single = str(data.get(single_k, '') or '').strip()
    if single and single not in keys:
        keys.insert(0, single)
    try:
        idx = int(data.get(idx_k, 0))
    except (TypeError, ValueError):
        idx = 0
    return keys, (max(0, min(idx, len(keys) - 1)) if keys else 0)


def active_index(target, keys, saved_idx):
    """지금 쓰는 키 번호: 번역 중 키를 돌리면 번역기 쪽이 최신이라 그쪽을 따른다."""
    try:
        cur = trans_config.get_active_key(target)
    except Exception:
        cur = ''
    if cur and cur in keys:
        return keys.index(cur)
    return saved_idx


def _until_text(until):
    if until == float('inf'):
        return '이번 실행 동안'
    return datetime.fromtimestamp(until).strftime('%m-%d %H:%M') + '까지'


def key_rows(target, data=None):
    """키 목록 행: [{'idx', 'name', 'active', 'exhausted', 'reason', 'until'}]."""
    keys, saved_idx = saved_keys(target, data)
    act = active_index(target, keys, saved_idx)
    rows = []
    for i, k in enumerate(keys):
        info = trans_config.key_block_info(target, k)
        rows.append({
            'idx': i, 'name': mask_key(k), 'active': i == act,
            'exhausted': info is not None,
            'reason': info[0] if info else '', 'until': info[1] if info else 0.0,
        })
    return rows


def row_text(row):
    """'[0] abc…   ● 활성 · 사용 가능' / '[1] def…   ○ 대기 · 사용량 소진 (일일 할당량 소진, 12-11 17:01까지)'."""
    state = '● 활성' if row['active'] else '○ 대기'
    if row['exhausted']:
        usage = f"사용량 소진 ({row['reason']}, {_until_text(row['until'])})"
    else:
        usage = '사용 가능'
    return f"[{row['idx']}] {row['name']}   {state} · {usage}"


def status_text(target_name, total, usable, active_idx):
    """키 목록 위 라벨: '등록된 Gemini API: 총 5개 · 사용 가능 3개 / 활성 [2]번 키'.

    [n]은 개수가 아니라 지금 쓰는 키의 번호(0부터)다. usable이 None이면 사용 가능 개수는 뺀다.
    """
    usable_part = f' · 사용 가능 {usable}개' if usable is not None else ''
    return f'등록된 {target_name} API: 총 {total}개{usable_part} / 활성 [{active_idx}]번 키'


def summary_text(rows):
    if not rows:
        return '등록된 키 없음'
    left = sum(1 for r in rows if not r['exhausted'])
    return f'키 {len(rows)}개 · 사용 가능 {left}개' + (f' · 소진 {len(rows) - left}개' if left < len(rows) else '')

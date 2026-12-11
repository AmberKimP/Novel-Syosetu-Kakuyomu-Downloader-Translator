import hashlib
import os
import re
import down.down as down
from .config import ForceStopException


def _src_hash_path(file_path):
    base = file_path[:-4] if file_path.endswith('.txt') else file_path
    return base + '.src.sha1'


def _sha1(text):
    return hashlib.sha1((text or '').encode('utf-8')).hexdigest()


def write_chunk_cache(file_path, text, source_text):
    """청크 번역 결과와 원문 해시 사이드카를 함께 저장한다."""
    with open(file_path, 'w', encoding='utf-8') as f:
        f.write(text)
    with open(_src_hash_path(file_path), 'w', encoding='utf-8') as f:
        f.write(_sha1(source_text))


def read_chunk_cache(file_path, source_text, strict=False):
    """사이드카 해시가 원문과 다르면 None. 사이드카가 없는 이전 버전 캐시는 그대로 재사용하고 사이드카를 만들어 둔다.

    strict: 사이드카가 없으면 믿지 않는다 (작품 화 캐시를 쓰는 실행: 청크 번호가 예전과 달라 엉뚱한 청크일 수 있고,
    그 결과가 화 캐시에 들어가면 다른 범위에도 퍼진다)."""
    hash_path = _src_hash_path(file_path)
    if not os.path.exists(file_path):
        return None
    if strict and not os.path.exists(hash_path):
        return None
    try:
        if os.path.exists(hash_path):
            with open(hash_path, 'r', encoding='utf-8') as f:
                if f.read().strip() != _sha1(source_text):
                    return None
            with open(file_path, 'r', encoding='utf-8') as f:
                return f.read()
        with open(file_path, 'r', encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return None
    try:  # 이후 원문이 바뀌면 감지되도록 사이드카를 남긴다(실패해도 캐시 재사용에는 지장 없음)
        with open(hash_path, 'w', encoding='utf-8') as f:
            f.write(_sha1(source_text))
    except OSError:
        pass
    return text


# ---------- 실패 청크 기록 ----------
# 청크 폴더의 failed.json: {"failed": {"청크 번호": 원문 해시}}. 번역에 실패한 청크 번호를 기억한다.
# 해시가 지금 원문과 같을 때만 그 번호를 믿는다(같은 폴더라도 화 캐시 때문에 청크 나눔이 바뀔 수 있다).
# 저장 JSON(save_*.json)에는 'failed_chunks': [청크 번호…](1부터, 로그·청크 탭의 번호와 같다)로 남긴다.
FAILED_FILE = 'failed.json'
FAILED_KEY = 'failed_chunks'


# 번역본으로 인정하는 남은 일본어 비율 상한(%, get_japanese_ratio와 같은 0~100 단위).
# 번역 검증이 통과시키는 상한(validator.LENIENT_MAX_JP)과 같게 둔다: 검증을 통과한 번역은 화 캐시·JSON 복원·
# 청크 파일 재사용에서도 번역본으로 보고, 원문이 그대로 남은 결과(일본어 90% 이상)는 다시 번역한다.
MAX_KEEP_JP_RATIO = 3.0


def too_much_japanese(text):
    """일본어가 MAX_KEEP_JP_RATIO% 이상 남아 번역본으로 볼 수 없는가. 계산에 실패하면 False."""
    try:
        from trans.trans_ai_utils import get_japanese_ratio
        return get_japanese_ratio(text or '') >= MAX_KEEP_JP_RATIO
    except Exception:
        return False


def is_failure_text(text):
    """번역 실패 표시가 든 결과인가 (실패 청크 자리에 넣는 '[번역 실패: N번째 청크]' 묶음)."""
    t = str(text or '')
    return '[번역 실패' in t or 'error 청크 next' in t


# 실패 사유: failed.json 의 "reasons": {"청크 번호": [사유, 같은 사유로 연속 실패한 횟수]}
REASON_CENSOR = '검열 차단'
REASON_OVERLOAD = '서버 혼잡'
REASON_OTHER = '번역 실패'
REASON_BOUNDARY = '화 경계 불일치'   # 번역문의 화 구분선이 원문과 다르다: 다시 번역해야 화 캐시·권 나누기가 맞는다
CENSOR_MANUAL_STREAK = 3   # 검열 차단이 이만큼 연속되면 자동 번역으로는 풀리지 않는 것으로 보고 수동 확인을 권한다
BOUNDARY_MANUAL_STREAK = 3   # 화 경계가 이만큼 연속으로 틀리면 다시 번역해도 맞추기 어려운 것으로 보고 수동 확인을 권한다


def _read_failed_file(ai_dir):
    import json
    try:
        with open(os.path.join(ai_dir, FAILED_FILE), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_failed(ai_dir):
    """{청크 번호: 원문 해시}. 파일이 없거나 깨졌으면 빈 dict."""
    try:
        failed = _read_failed_file(ai_dir).get('failed')
        return {int(k): str(v) for k, v in (failed or {}).items() if str(k).isdigit()}
    except (AttributeError, TypeError):
        return {}


def load_failed_reasons(ai_dir):
    """{청크 번호: (사유, 연속 실패 횟수)}. 사유 기록이 없는 예전 파일이면 빈 dict."""
    out = {}
    try:
        for k, v in (_read_failed_file(ai_dir).get('reasons') or {}).items():
            if str(k).isdigit() and isinstance(v, (list, tuple)) and len(v) >= 2:
                out[int(k)] = (str(v[0]), max(1, int(v[1])))
    except (AttributeError, TypeError, ValueError):
        return {}
    return out


def _write_failed(ai_dir, failed, reasons=None):
    import json
    path = os.path.join(ai_dir, FAILED_FILE)
    if not failed:
        try:
            os.remove(path)
        except OSError:
            pass
        clear_pieces(ai_dir)   # 남은 실패가 없으면 조각 저장소도 필요 없다
    else:
        reasons = {k: v for k, v in (reasons or {}).items() if k in failed}
        body = {'failed': {str(k): v for k, v in sorted(failed.items())}}
        if reasons:
            body['reasons'] = {str(k): [r, n] for k, (r, n) in sorted(reasons.items())}
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(body, f, ensure_ascii=False)
        os.replace(tmp, path)
    _record_work_failures(ai_dir, len(failed))


def _record_work_failures(ai_dir, count):
    """이 청크 폴더의 남은 실패 청크 수를 작품 진행 기록에 남긴다 (배치 번역 창 '번역 오류' 열이 읽는다).

    작품 화 캐시로 번역한 폴더만: 계획(work.json)의 화 캐시 폴더에서 작품 ID를 찾는다. 기록 실패는 무시한다."""
    try:
        from .episode_cache import load_plan
        from system import progress
        plan = load_plan(ai_dir)
        if not plan or not plan.get('work_dir'):
            return
        key = progress.work_key_of_dir(plan['work_dir'])
        if key:
            progress.record_translation_failures(key, os.path.basename(os.path.normpath(ai_dir)), count)
    except Exception:
        pass


def update_failed(ai_dir, failed_now, ok_now, reasons_now=None):
    """이번 실행 결과를 failed.json 에 합친다: 성공한 청크는 지우고 실패한 청크는 더한다.

    failed_now: {청크 번호: 원문}, ok_now: 성공한(또는 저장된 번역을 쓴) 청크 번호들,
    reasons_now: {청크 번호: 사유}. 같은 원문이 같은 사유로 또 실패하면 연속 횟수를 늘린다.
    이번에 처리하지 않은 청크(중지 등)의 예전 기록은 그대로 둔다. {실패 청크 번호: (사유, 연속 횟수)}를 돌려준다.
    """
    reasons_now = reasons_now or {}
    if not ai_dir:
        return {int(i): (reasons_now.get(i, REASON_OTHER), 1) for i in failed_now}
    failed = load_failed(ai_dir)
    reasons = load_failed_reasons(ai_dir)
    for idx in ok_now:
        failed.pop(int(idx), None)
        reasons.pop(int(idx), None)
        clear_pieces(ai_dir, idx)
    for idx, src in failed_now.items():
        idx, sha = int(idx), _sha1(src)
        reason = reasons_now.get(idx, REASON_OTHER)
        prev = reasons.get(idx)
        if (reason == REASON_OVERLOAD and prev is not None and prev[0] == REASON_CENSOR
                and failed.get(idx) == sha):
            # 검열로 막히던 청크가 이번엔 서버 혼잡으로 끝났다: 원문 문제는 그대로이니 검열 연속 횟수를 지운 채 1로 되돌리지 않는다
            failed[idx] = sha
            continue
        same = prev is not None and prev[0] == reason and failed.get(idx) == sha
        reasons[idx] = (reason, prev[1] + 1 if same else 1)
        failed[idx] = sha
    try:
        _write_failed(ai_dir, failed, reasons)
    except OSError:
        pass
    return {i: reasons.get(i, (REASON_OTHER, 1)) for i in sorted(failed)}


def clear_failed_chunk(ai_dir, idx):
    """청크 하나를 성공으로 바꿨을 때(청크 탭 다시하기·수정 저장) 실패 기록에서 지운다."""
    if not ai_dir or not os.path.isdir(ai_dir):
        return
    clear_pieces(ai_dir, idx)
    failed = load_failed(ai_dir)
    if failed.pop(int(idx), None) is not None:
        try:
            _write_failed(ai_dir, failed, load_failed_reasons(ai_dir))
        except OSError:
            pass


# ---------- 조각 저장소 (분할 중 성공한 조각) ----------
# 청크를 나눴는데 한 조각이 검열 차단 등으로 끝내 실패하면 청크 전체가 실패로 남는다. 그때 성공한 다른 조각과
# 나눈 위치를 청크 폴더 pieces/ 에 남겨 두면, 다음 실행은 같은 원문을 통째로 다시 보내지 않고 바로 같은 자리에서
# 나눠 실패했던 조각만 다시 요청한다. 청크마다 pieces/<청크 번호>/ 에 두고, 키는 조각 원문의 해시라
# 원문이 바뀐 조각은 쓰지 않는다. 그 청크가 성공하면(update_failed·clear_failed_chunk) 그 청크 폴더를 지우고,
# 실패 청크가 하나도 남지 않으면(_write_failed) 전체를 지운다: 성공한 청크를 나중에 다시 번역할 때
# (모델·용어집을 바꿔서) 옛 조각이 섞이지 않게.
PIECES_DIR = 'pieces'


def pieces_dir_of(ai_dir, idx=None):
    if not ai_dir:
        return None
    base = os.path.join(ai_dir, PIECES_DIR)
    return base if idx is None else os.path.join(base, str(int(idx)))


def _piece_path(piece_dir, text, raw, ext):
    return os.path.join(piece_dir, _sha1(('R\n' if raw else 'N\n') + (text or '')) + ext)


def load_piece(piece_dir, text, raw):
    """저장해 둔 조각 번역. 없으면 None."""
    if not piece_dir:
        return None
    try:
        with open(_piece_path(piece_dir, text, raw, '.txt'), 'r', encoding='utf-8') as f:
            out = f.read()
    except OSError:
        return None
    return out if out.strip() and not is_failure_text(out) else None


def save_piece(piece_dir, text, raw, result):
    if not piece_dir or not result or not str(result).strip() or is_failure_text(result):
        return
    _write_atomic(_piece_path(piece_dir, text, raw, '.txt'), result)


def _write_atomic(path, body):
    """잘린 파일이 성공 조각으로 읽히지 않게 임시 파일에 쓴 뒤 바꿔 넣는다. 실패는 무시한다(저장소는 보조 수단)."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(body)
        os.replace(tmp, path)
    except OSError:
        pass


def load_split(piece_dir, text, raw, n_lines):
    """지난 실행에서 이 원문을 나눈 줄 위치 (1 ~ n_lines-1). 없거나 맞지 않으면 None."""
    if not piece_dir:
        return None
    try:
        with open(_piece_path(piece_dir, text, raw, '.split'), 'r', encoding='utf-8') as f:
            mid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return mid if 0 < mid < n_lines else None


def save_split(piece_dir, text, raw, mid):
    if not piece_dir:
        return
    _write_atomic(_piece_path(piece_dir, text, raw, '.split'), str(int(mid)))


def clear_pieces(ai_dir, idx=None):
    """조각 저장소를 지운다. idx를 주면 그 청크 것만."""
    import shutil
    d = pieces_dir_of(ai_dir, idx)
    if d and os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def previous_failed(ai_dir, items):
    """예전 실행에서 실패했고 원문이 그대로인 청크 번호들 (이번 실행의 items 기준)."""
    failed = load_failed(ai_dir)
    if not failed:
        return []
    out = []
    for it in items:
        sha = failed.get(int(it.idx))
        if sha and sha == _sha1(it.source_text or it.orig_text or ''):
            out.append(int(it.idx))
    return sorted(out)


def load_last_success(json_path):
    """예전 저장 JSON에서 성공한 번역들: {청크 번호(1부터): (원문, 번역)}. 실패 표시·실패 목록에 든 청크는 뺀다."""
    import json
    try:
        with open(json_path, 'r', encoding='utf-8-sig') as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    bad = {int(x) for x in (data.get(FAILED_KEY) or []) if str(x).isdigit()}
    out = {}
    for k, v in data.items():
        if not str(k).isdigit() or not isinstance(v, str) or not v.strip():
            continue
        idx = int(k) + 1
        if idx in bad or is_failure_text(v) or too_much_japanese(v):  # 원문 그대로 남은 것은 성공본이 아니다
            continue
        orig = data.get(f'{k}-j')
        if isinstance(orig, str):
            out[idx] = (orig, v)
    return out


def attach_last_success(items, json_path):
    """번역할 청크에 예전 저장 JSON의 성공 번역(원문이 같은 것)을 '마지막 성공본'으로 붙인다.
    이번에 실패하면 실패 표시 대신 이것을 결과·저장 JSON에 쓴다."""
    prev = load_last_success(json_path) if json_path else {}
    if not prev:
        return
    for it in items:
        if it.pre_translated is not None or getattr(it, 'prev_translation', None):
            continue
        hit = prev.get(int(it.idx))
        if hit and hit[0] == (it.orig_text or ''):
            it.prev_translation = hit[1]


def classify_json_chunk(trans_text, chunk_no, failed):
    """JSON 복원: (다시 번역할지, 마지막 성공본 또는 None).

    다시 번역: 실패 목록(failed_chunks)에 있음 / 번역 없음 / 실패 표시 / 일본어 MAX_KEEP_JP_RATIO(3)% 이상.
    마지막 성공본: 실패 표시가 아닌 기존 번역 (다시 번역하다 또 실패하면 이것을 그대로 둔다).
    """
    text = str(trans_text) if trans_text else ''
    if not text.strip() or is_failure_text(text):
        return True, None
    if chunk_no in failed or too_much_japanese(text):
        return True, text
    return False, None


def save_merged_txt(epub_text, log_callback=None):
    """EPUB에 쓰는 병합 txt를 {OUTFOLDER}/epub/txt/{제목 _ 범위}.txt로 저장한다. 저장 경로(실패 시 '')를 돌려준다.

    같은 이름이면 EPUB처럼 덮어쓴다. 나중에 TXT→EPUB 변환에 그대로 쓸 수 있는 형식이다.
    """
    lines = (epub_text or '').strip().splitlines()
    # EPUB 경로처럼 첫 두 줄(제목 + 범위/작가)로 이름을 짓는다. 같은 작품의 다른 범위가 겹치지 않게.
    if len(lines) > 1 and lines[1].strip():
        name = f'{lines[0].strip()} _ {lines[1].strip()}'
    else:
        name = lines[0] if lines else ''
    title = re.sub(r'[\\/:*?"<>|]', '_', name).strip()
    title = title[:120].rstrip(' .') or 'translated'
    if title.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        title = f'_{title}'  # Windows 예약 이름
    folder = os.path.join(down.downin.base_data.OUTFOLDER, 'epub', 'txt')
    try:
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f'{title}.txt')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(epub_text)
    except OSError as e:
        if log_callback:
            log_callback(f'오류: 병합 TXT 저장 실패 ({e})')
        return ''
    if log_callback:
        log_callback(f'병합 TXT 저장 완료: {path}')
    return path


def emit_translation_output(epub_text, raw, log_callback=None):
    """번역 결과로 EPUB을 만들고, 같은 내용의 병합 txt도 항상 함께 저장한다. EPUB 성공 여부를 돌려준다."""
    save_merged_txt(epub_text, log_callback)  # txt 저장 실패가 EPUB 생성을 막지 않는다
    try:
        ok = down.create_epub_from_merged_txt(txt_value=epub_text, RAW=raw, translated=True)
    except Exception:
        # 호출부(번역 창 로그, EPUB 재생성)는 메시지만 보여 주거나 삼키므로 원인을 앱 로그에 남긴다.
        from system import debug_log
        debug_log.get_logger("epub").exception("EPUB 생성 중 예외")
        raise
    if not ok:
        from system import debug_log
        debug_log.get_logger("epub").warning("EPUB 생성 실패: 본문이 없거나 원본을 읽지 못함")
    return ok


def _is_stopped(check, check_i=None):
    if check_i:
        try:
            if check_i():
                raise ForceStopException()
        except ForceStopException:
            raise
        except Exception:
            pass

    try:
        return bool(check and check())
    except Exception:
        return False


def repair_chunk_boundaries(chunks, raw=False):
    if not chunks:
        return chunks

    chunks = list(chunks)
    i = 0

    while i < len(chunks) - 1:
        current = chunks[i].splitlines(keepends=True)
        following = chunks[i + 1].splitlines(keepends=True)

        if not current or not following:
            i += 1
            continue

        last_line = current[-1].strip()
        first_line = following[0].strip()

        if not raw and last_line == '+---+':
            take = min(2, len(following))
            chunks[i] += ''.join(following[:take])
            chunks[i + 1] = ''.join(following[take:])
            if not chunks[i + 1]:
                chunks.pop(i + 1)
            continue

        if raw and re.fullmatch(r'={4,}', last_line):
            if re.fullmatch(r'={4,}', first_line):
                chunks[i] += ''.join(following[:1])
                chunks[i + 1] = ''.join(following[1:])
                if not chunks[i + 1]:
                    chunks.pop(i + 1)
                continue

            if len(following) >= 2 and re.fullmatch(r'={4,}', following[1].strip()):
                take = 2
                while take < len(following) and not following[take].strip():
                    take += 1
                if take < len(following):
                    take += 1
                chunks[i] += ''.join(following[:take])
                chunks[i + 1] = ''.join(following[take:])
                if not chunks[i + 1]:
                    chunks.pop(i + 1)
                continue

        i += 1

    return chunks


def peel_edge_delimiters(chunk):
    """청크 맨 앞·맨 뒤의 '+---+' 줄(사이의 빈 줄 포함)을 떼어 (head, core, tail)로 돌려준다.

    화 단위 청크는 '+---+'로 시작하는데, 모델이 이 줄을 빠뜨려 응답 전체를 버리는 일이 많다.
    앞뒤 구분자는 번역할 내용이 아니므로 보내지 않고, 번역 뒤 그대로 다시 붙인다.
    구분자가 없는 쪽은 아무것도 떼지 않는다(빈 줄만 있으면 그대로 둔다).
    """
    lines = chunk.splitlines(keepends=True)
    i = 0
    while i < len(lines) and lines[i].strip() in ('', '+---+'):
        i += 1
    if not any(l.strip() == '+---+' for l in lines[:i]):
        i = 0
    j = len(lines)
    while j > i and lines[j - 1].strip() in ('', '+---+'):
        j -= 1
    if not any(l.strip() == '+---+' for l in lines[j:]):
        j = len(lines)
    return ''.join(lines[:i]), ''.join(lines[i:j]), ''.join(lines[j:])


def delimiter_split_index(lines):
    """가운데에 가장 가까운 '+---+' 줄 번호(1 이상). 없으면 None.

    그 줄 앞에서 나누면 뒷조각은 '+---+'로 시작하므로, 다음 단계에서 떼어져 구분자 없이 번역된다."""
    marks = [i for i, l in enumerate(lines) if i > 0 and l.strip() == '+---+']
    if not marks:
        return None
    half = len(lines) / 2
    return min(marks, key=lambda i: abs(i - half))


def adjust_split_mid(lines, mid, raw):
    n = len(lines)
    if n < 2:
        return mid

    mid = max(1, min(mid, n - 1))

    for _ in range(n):
        changed = False

        if not raw and lines[mid - 1].strip() == '+---+':
            mid = min(n - 1, mid + 2)
            changed = True

        if raw:
            left = lines[mid - 1].strip()
            right = lines[mid].strip()

            if re.fullmatch(r'={4,}', left):
                mid = min(n - 1, mid + 2)
                changed = True
            elif re.fullmatch(r'={4,}', right):
                if mid >= 2 and lines[mid - 2].strip():
                    mid = max(1, mid - 1)
                    changed = True

        if not changed:
            break

    return max(1, min(mid, n - 1))


def prepare_output_paths(title, max_chars):
    out = down.downin.base_data.OUTFOLDER + '/'
    os.makedirs(os.path.join(out, "trs"), exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|]', '_', title).strip()
    ai_dir = os.path.join(out, "trs", f'ai_down_{safe}_{max_chars}')
    os.makedirs(ai_dir, exist_ok=True)
    return out, safe, ai_dir
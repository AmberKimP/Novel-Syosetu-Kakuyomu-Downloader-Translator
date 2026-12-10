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
        ok = down.create_epub_from_merged_txt(txt_value=epub_text, RAW=raw)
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
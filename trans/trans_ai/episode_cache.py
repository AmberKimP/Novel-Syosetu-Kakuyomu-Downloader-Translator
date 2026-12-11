"""작품 단위 화(에피소드) 번역 캐시와 100화 단위 EPUB.

- 같은 작품(용어집과 같은 작품 키)은 회차 범위·청크 크기가 달라도 캐시 폴더 하나를 같이 쓴다:
  {OUTFOLDER}/trs/works/{작품 키}/ep/{화 원문 해시}.txt
  화는 원문 내용의 해시로 찾으므로 범위가 겹치면 이미 번역한 화는 건너뛴다.
- 번역 실행마다의 청크 폴더(trs/ai_down_*)는 그대로 둔다 (청크 뷰어의 재시도·저장, EPUB 재생성이 쓴다).
  그 폴더에 work.json(청크 → 화 대응표)을 남겨, 청크 파일이 바뀌면(재시도·자동 검사) 화 캐시에 다시 반영한다.
- 머리 줄의 회차 범위('51 ~ 55')와 화 개수가 맞으면 화 번호를 알 수 있다.
  그때 EPUB은 실행별 한 권이 아니라 100화 단위 권(1 ~ 100, 101 ~ 200 …)으로 만든다:
  그 권에 속한, 지금까지 번역된 모든 화를 모아 같은 이름으로 다시 만든다.
"""
import hashlib
import json
import os
import re
import threading
import uuid

import down.down as down
from trans.trans_ai_utils import _episode_starts, split_episodes, split_text_by_lines

VOLUME_SIZE = 100
PLAN_FILE = 'work.json'
INDEX_FILE = 'index.json'
MARKER = '+---+'

_lock = threading.RLock()  # 같은 작품의 index.json 을 여러 작업이 동시에 고칠 수 있다
_RANGE_RE = re.compile(r'^\s*(\d+)\s*[~〜～\-]\s*(\d+)\s*$')
_SINGLE_RE = re.compile(r'^\s*(\d+)\s*$')


def _sha1(text):
    return hashlib.sha1((text or '').encode('utf-8')).hexdigest()


def parse_range(line):
    """'51 ~ 55' → (51, 55), '5' → (5, 5), 그 밖은 None."""
    s = str(line or '')
    m = _RANGE_RE.match(s)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        return (lo, hi) if 0 < lo <= hi else None
    m = _SINGLE_RE.match(s)
    if m and int(m.group(1)) > 0:
        return (int(m.group(1)), int(m.group(1)))
    return None


def _normalize(text, raw):
    """화 하나(원문/번역)를 비교·저장용으로 정리한다: 앞의 '+---+' 줄을 떼고 앞뒤 공백 정리."""
    lines = (text or '').strip('\r\n').splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not raw and lines and lines[0].strip() == MARKER:
        lines = lines[1:]
    return '\n'.join(l.rstrip() for l in lines).strip()


def episode_key(source, raw):
    return _sha1(('raw:' if raw else 'n:') + _normalize(source, raw))[:24]


def _has_marker(text, raw):
    if raw:
        return False
    for line in (text or '').splitlines():
        if line.strip():
            return line.strip() == MARKER
    return False


def _segments(text, raw):
    """번역문/원문을 화 경계로 자른다. 첫 경계 앞에 본문이 있으면 그것도 한 조각."""
    lines = (text or '').splitlines(keepends=True)
    starts = sorted(_episode_starts(lines, raw))
    if not starts:
        return [text] if (text or '').strip() else []
    segs = []
    lead = ''.join(lines[:starts[0]])
    if lead.strip():
        segs.append(lead)
    for a, b in zip(starts, starts[1:] + [len(lines)]):
        segs.append(''.join(lines[a:b]))
    return segs


def _safe_dirname(key):
    safe = re.sub(r'[\\/:*?"<>|\s]+', '_', str(key)).strip('._') or 'work'
    return f'{safe[:60]}_{_sha1(key)[:8]}'


def _write_atomic(path, text):
    # 임시 파일 이름을 매번 다르게: 같은 화를 이벤트 루프와 EPUB 스레드가 동시에 쓸 수 있다
    tmp = f'{path}.{uuid.uuid4().hex[:8]}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            import time
            time.sleep(0.05)


def _unusable_reason(text):
    """화 캐시에 넣으면 안 되는 이유('' = 넣어도 됨): 실패 표시·일본어가 남은 결과는 넣지 않는다
    (넣으면 다른 범위를 번역할 때 그 화가 다시 번역되지 않는다). 일본어 기준은 번역 검증 상한과 같은 3%."""
    from .chunk_utils import is_failure_text, MAX_KEEP_JP_RATIO
    if not (text or '').strip():
        return '번역 없음'
    if is_failure_text(text):
        return '번역 실패 표시'
    try:
        from trans.trans_ai_utils import get_japanese_ratio
        ratio = get_japanese_ratio(text)
    except Exception:
        return ''
    if ratio >= MAX_KEEP_JP_RATIO:
        return f'일본어 {ratio:.1f}% 남음, 기준 {MAX_KEEP_JP_RATIO:g}% 미만'
    return ''


def _usable_translation(text):
    return not _unusable_reason(text)


def _read(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()
    except OSError:
        return None


class WorkCache:
    """한 작품의 화 캐시 (raw/일반 형식별로 화 번호 표를 따로 둔다)."""

    def __init__(self, work_dir, raw, book_title=''):
        self.dir = work_dir
        self.ep_dir = os.path.join(work_dir, 'ep')
        self.raw = bool(raw)
        self.book_title = book_title or ''
        self.range = None
        self.numbered = False

    @classmethod
    def for_work(cls, work_key, raw, book_title='', range_line=''):
        """작품 키가 없으면 None (화 캐시 없이 예전처럼 번역)."""
        work_key = (work_key or '').strip()
        if not work_key:
            try:
                from glossary import glossary_key
                work_key = glossary_key.glossary_key_for('', book_title)
            except Exception:
                work_key = ''
        if not work_key:
            return None
        base = os.path.join(down.downin.base_data.OUTFOLDER, 'trs', 'works', _safe_dirname(work_key))
        os.makedirs(os.path.join(base, 'ep'), exist_ok=True)
        cache = cls(base, raw, book_title)
        cache.work_key = work_key
        cache.range = parse_range(range_line)
        return cache

    # ---------- 화 캐시 ----------
    def _ep_path(self, key):
        return os.path.join(self.ep_dir, f'{key}.txt')

    def get(self, key):
        text = _read(self._ep_path(key))
        return text if text and text.strip() else None

    def put(self, key, text):
        text = _normalize(text, self.raw)
        if not _usable_translation(text):
            return False
        os.makedirs(self.ep_dir, exist_ok=True)
        _write_atomic(self._ep_path(key), text)
        return True

    def _put_part(self, part, text):
        """긴 화를 나눈 조각 하나. 조각이 다 모이면 화 전체를 저장한다."""
        if not _usable_translation(text):
            return False
        shas = part['shas']
        os.makedirs(self.ep_dir, exist_ok=True)
        _write_atomic(os.path.join(self.ep_dir, f'part_{shas[part["i"]]}.txt'), text)
        pieces = [_read(os.path.join(self.ep_dir, f'part_{s}.txt')) for s in shas]
        if all(p is not None for p in pieces):
            return self.put(part['k'], '\n'.join(p.strip('\n') for p in pieces))
        return False

    def harvest(self, meta, text):
        """번역된 청크 하나를 화 캐시에 나눠 저장한다. 모두 저장했으면 True (이유는 harvest_check)."""
        return self.harvest_check(meta, text) == ''

    def harvest_check(self, meta, text):
        """harvest와 같지만 저장하지 못한 이유를 돌려준다 ('' = 모두 저장).

        긴 화의 조각('part')은 조각이 다 모일 때까지 '조각 대기'를 돌려준다 (오류가 아니다)."""
        if not meta or not (text or '').strip():
            return '번역 없음'
        if 'part' in meta:
            if self._put_part(meta['part'], text):
                return ''
            return _unusable_reason(text) or '조각 대기'
        eps = meta.get('eps') or []
        if not eps:
            return '화 정보 없음'
        if len(eps) == 1:
            return '' if self.put(eps[0]['k'], text) else (_unusable_reason(_normalize(text, self.raw)) or '저장 실패')
        why = self.boundary_error(meta, text)
        if why:
            return why
        segs = _segments(text, self.raw)
        bad = []
        for e, seg in zip(eps, segs):
            if not self.put(e['k'], seg):
                bad.append(_unusable_reason(_normalize(seg, self.raw)) or '저장 실패')
        if bad:
            return f'{len(eps)}화 중 {len(bad)}화 제외 ({bad[0]})'
        return ''

    def boundary_error(self, meta, text):
        """번역문의 화 구분선이 원문과 다른 이유 ('' = 맞음·검사할 것 없음). 화 캐시에 쓰지 않는다 (번역 계획 집계용)."""
        eps = (meta or {}).get('eps') or []
        if len(eps) < 2 or not (text or '').strip():
            return ''
        segs = _segments(text, self.raw)
        if len(segs) != len(eps):
            return f'화 경계가 원문과 다름 (원문 {len(eps)}화, 번역 {len(segs)}화)'
        if _has_marker(segs[0], self.raw) != bool(eps[0].get('m')):
            return '화 경계가 원문과 다름 (첫 화 구분선 위치)'
        return ''

    def has_all(self, meta):
        """이 청크의 화가 모두 화 캐시에 있는가 (이미 저장된 청크를 다시 저장하지 않으려고)."""
        if not meta:
            return False
        if 'part' in meta:
            return self.get(meta['part']['k']) is not None
        eps = meta.get('eps') or []
        return bool(eps) and all(self.get(e['k']) is not None for e in eps)

    # ---------- 화 번호 표 ----------
    def _index_path(self):
        return os.path.join(self.dir, INDEX_FILE)

    def _load_index(self):
        try:
            data = json.loads(_read(self._index_path()) or '{}')
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _mode(self):
        return 'raw' if self.raw else 'normal'

    def record_numbers(self, numbered_keys):
        """{화 번호: 화 키}를 작품 번호 표에 기록한다."""
        if not numbered_keys:
            return
        with _lock:
            data = self._load_index()
            mode = data.setdefault(self._mode(), {})
            for n, key in numbered_keys.items():
                mode[str(n)] = key
            if self.book_title:
                data.setdefault('book', {})[self._mode()] = self.book_title
            if getattr(self, 'work_key', ''):
                data['work_key'] = self.work_key
            os.makedirs(self.dir, exist_ok=True)
            _write_atomic(self._index_path(), json.dumps(data, ensure_ascii=False, indent=1))

    def volume_episodes(self, vol):
        """권 vol(0부터)에 들어갈 (화 번호, 번역문) 목록과 빠진 화 번호 목록."""
        data = self._load_index()
        mode = data.get(self._mode(), {})
        lo, hi = vol * VOLUME_SIZE + 1, (vol + 1) * VOLUME_SIZE
        have, missing = [], []
        for n in range(lo, hi + 1):
            key = mode.get(str(n))
            if not key:
                continue
            text = self.get(key)
            if text is None:
                missing.append(n)
            else:
                have.append((n, text))
        return have, missing

    def volume_title(self):
        return self._load_index().get('book', {}).get(self._mode()) or self.book_title

    # ---------- 청크 계획 ----------
    def plan(self, text, max_chars):
        """원문을 화로 나눠 이미 번역된 화는 묶어서 '기존 번역'으로, 나머지는 청크로 묶는다.

        반환: [(원문, 기존 번역 또는 None, 메타)] — 메타는 work.json 과 harvest 가 쓴다.
        """
        raw = self.raw
        episodes = split_episodes(text, raw)
        numbers = None
        if self.range and self.range[1] - self.range[0] + 1 == len(episodes):
            numbers = list(range(self.range[0], self.range[1] + 1))
        self.numbered = numbers is not None and len(episodes) > 0

        entries = []
        for i, ep in enumerate(episodes):
            key = episode_key(ep, raw)
            entries.append({
                'src': ep, 'k': key, 'm': _has_marker(ep, raw),
                'n': numbers[i] if numbers else None, 'tr': self.get(key),
            })
        if numbers:
            self.record_numbers({e['n']: e['k'] for e in entries})

        planned = []
        buf = []

        def flush():
            if not buf:
                return
            src = ''.join(e['src'] for e in buf)
            meta = {'eps': [{'k': e['k'], 'm': e['m'], 'n': e['n']} for e in buf]}
            pre = None
            if buf[0]['tr'] is not None:
                if raw:
                    pre = '\n\n'.join(e['tr'] for e in buf)
                else:
                    pre = '\n'.join((MARKER + '\n' if e['m'] else '') + e['tr'] for e in buf)
            planned.append((src, pre, meta))
            buf.clear()

        size = 0
        for e in entries:
            cached = e['tr'] is not None
            if not cached and len(e['src']) > max_chars:
                flush()
                size = 0
                from .chunk_utils import repair_chunk_boundaries
                parts = repair_chunk_boundaries(split_text_by_lines(e['src'], max_chars=max_chars), raw=raw)
                shas = [_sha1(p) for p in parts]
                for i, p in enumerate(parts):
                    planned.append((p, None, {'part': {'k': e['k'], 'n': e['n'], 'i': i, 'shas': shas}}))
                continue
            if buf and ((buf[0]['tr'] is not None) != cached or size + len(e['src']) > max_chars):
                flush()
                size = 0
            buf.append(e)
            size += len(e['src'])
        flush()
        return planned

    def write_plan(self, ai_dir, items, extra=None):
        """청크 폴더에 청크 → 화 대응표를 남긴다 (EPUB 재생성·자동 검사 뒤 화 캐시 갱신용)."""
        plan = {
            'version': 1,
            'work_dir': os.path.abspath(self.dir),
            'raw': self.raw,
            'book_title': self.book_title,
            'numbered': self.numbered,
            'chunks': {
                str(it.idx): dict(getattr(it, 'ep_meta', None) or {}, sha=_sha1(it.source_text or it.orig_text or ''))
                for it in items if getattr(it, 'ep_meta', None)
            },
        }
        if extra:
            plan.update(extra)
        _write_atomic(os.path.join(ai_dir, PLAN_FILE), json.dumps(plan, ensure_ascii=False))


def load_plan(ai_dir):
    if not ai_dir:
        return None
    try:
        plan = json.loads(_read(os.path.join(ai_dir, PLAN_FILE)) or 'null')
    except ValueError:
        return None
    return plan if isinstance(plan, dict) and plan.get('chunks') is not None else None


def cache_from_plan(plan):
    cache = WorkCache(plan['work_dir'], plan.get('raw', False), plan.get('book_title', ''))
    cache.numbered = bool(plan.get('numbered'))
    return cache


def harvest_ai_dir(ai_dir, plan=None, cache=None):
    """청크 폴더의 청크 파일(재시도·자동 검사로 바뀐 것 포함)을 화 캐시에 반영한다. 반영한 청크 수."""
    plan = plan or load_plan(ai_dir)
    if not plan:
        return 0
    cache = cache or cache_from_plan(plan)
    done = 0
    for idx, meta in plan['chunks'].items():
        path = os.path.join(ai_dir, f'{idx}.txt')
        text = _read(path)
        if text is None:
            continue
        if not chunk_matches_plan(path, meta):
            continue  # 다른 원문으로 만든 옛 청크 파일 (해시 없는 이전 버전 파일 포함)
        if cache.harvest(meta, text):
            done += 1
    return done


def chunk_matches_plan(path, meta):
    """청크 파일이 계획의 원문으로 만든 것인가 (원문 해시 사이드카로 확인, 사이드카가 없으면 믿지 않는다)."""
    side = _read(path[:-4] + '.src.sha1')
    return side is not None and bool(meta.get('sha')) and side.strip() == meta['sha']


def clear_plan(ai_dir):
    """화 캐시 없이 번역할 때 예전 실행의 계획을 지운다 (남아 있으면 EPUB 재생성이 옛 청크 번호를 쓴다)."""
    try:
        os.remove(os.path.join(ai_dir, PLAN_FILE))
    except OSError:
        pass


def plan_chunk_files(ai_dir):
    """현재 계획의 {청크 번호: 메타} (계획이 없으면 None)."""
    plan = load_plan(ai_dir)
    if not plan:
        return None
    return {int(k): v for k, v in plan['chunks'].items() if str(k).isdigit()}


def plan_chunk_indices(ai_dir):
    """이 청크 폴더의 현재 계획에 속한 청크 번호들 (없으면 None)."""
    plan = load_plan(ai_dir)
    if not plan:
        return None
    return {int(k) for k in plan['chunks'] if str(k).isdigit()}


def build_volume_text(cache, vol, episodes):
    lo, hi = vol * VOLUME_SIZE + 1, (vol + 1) * VOLUME_SIZE
    title = cache.volume_title() or '제목 미정'
    texts = [t for _, t in episodes]
    if cache.raw:
        return f'{title}\n{lo} ~ {hi}\n(raw)\n{MARKER}\n{MARKER}\n' + '\n\n'.join(texts)
    return f'{title}_번역\n{lo} ~ {hi}\n{MARKER}\n' + f'\n{MARKER}\n'.join(texts)


def emit_volumes(ai_dir, log_callback=None):
    """청크 폴더의 계획에 든 화들이 속한 100화 단위 권 EPUB을 (다시) 만든다.

    반환: 모든 권을 만들었으면 True. 계획이 없거나 화 번호를 모르면 None (호출부가 예전 방식으로 만든다).
    """
    from .chunk_utils import emit_translation_output

    plan = load_plan(ai_dir)
    if not plan or not plan.get('numbered'):
        return None
    cache = cache_from_plan(plan)
    harvest_ai_dir(ai_dir, plan, cache)
    try:  # 작품 고유 ID로 몇 화까지 번역됐는지 남긴다 (배치 번역 창이 읽는다)
        from system import progress
        progress.record_translation_from_cache(cache.dir)
    except Exception:
        pass

    numbers = {}
    for meta in plan['chunks'].values():
        if 'part' in meta and meta['part'].get('n'):
            numbers[int(meta['part']['n'])] = meta['part']['k']
        for e in meta.get('eps') or []:
            if e.get('n'):
                numbers[int(e['n'])] = e['k']
    if not numbers:
        return None
    # 이번 파일의 화 중 화 캐시에 없는 것(번역 실패·화 경계 불일치)이 있으면 권으로 만들지 않는다:
    # 권은 캐시된 화만 모으므로 그 화가 조용히 빠진다. 예전처럼 이 파일 한 권(실패 표시 포함)으로 만들게 한다.
    absent = sorted(n for n, k in numbers.items() if cache.get(k) is None)
    if absent:
        if log_callback:
            log_callback(f'{len(absent)}화가 화 캐시에 없어(번역 실패 또는 화 경계 불일치, 예: '
                         f'{", ".join(map(str, absent[:5]))}화) 100화 단위 권 대신 이 파일 한 권으로 EPUB을 만듭니다.')
        return None

    ok = True
    for vol in sorted({(n - 1) // VOLUME_SIZE for n in numbers}):
        episodes, missing = cache.volume_episodes(vol)
        lo, hi = vol * VOLUME_SIZE + 1, (vol + 1) * VOLUME_SIZE
        if not episodes:
            ok = False
            if log_callback:
                log_callback(f'{lo}~{hi}화 권: 번역된 화가 없어 EPUB을 만들지 않았습니다.')
            continue
        built = emit_translation_output(build_volume_text(cache, vol, episodes), cache.raw, log_callback)
        ok = ok and bool(built)
        if log_callback:
            first, last = episodes[0][0], episodes[-1][0]
            msg = f'{lo}~{hi}화 권 EPUB {"생성" if built else "실패"}: {len(episodes)}화 포함 ({first}~{last}화)'
            gaps = sorted(set(range(first, last + 1)) - {n for n, _ in episodes})
            if gaps:
                msg += f', 사이에 아직 번역 안 된 화 {len(gaps)}개 (예: {", ".join(map(str, gaps[:5]))})'
            if missing:
                msg += f', 번역문이 없는 화 {len(missing)}개 (예: {", ".join(map(str, missing[:5]))})'
            log_callback(msg)
    return ok

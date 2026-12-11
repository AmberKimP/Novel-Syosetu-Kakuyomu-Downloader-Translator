"""번역 중 AI가 보고한 새 고유명사를 용어집에 자동으로 추가한다.

모델은 번역문 끝에 NEW_TERMS_START ~ NEW_TERMS_END 블록으로 새 용어를 덧붙인다.
블록은 캐시·출력 전에 반드시 잘라내고, 검증을 통과한 용어만 작업 용어집과 저장 용어집에 합친다.
블록 안이라도 용어 줄 모양이 아닌 줄(번역문)은 지우지 않고 제자리에 남긴다.
"""
import asyncio
import re
import threading
import time

from glossary.glossary_text import (
    _is_valid_source_term,
    _is_valid_target_term,
    _is_japanese_text,
    _has_any_hangul,
)
from glossary import glossary_key
from . import config

MAX_TERMS_PER_CHUNK = 20
PERSIST_INTERVAL_SEC = 30.0
_MAX_SOURCE_LEN = 30
_MAX_TARGET_LEN = 40
_MAX_TERM_LINE_LEN = 80

# 마커 키워드: NEW_TERMS / END_TERMS / NEW_TERMS_END / /NEW_TERMS / TERMS (대소문자, 공백·_·- 허용)
_KW = r'(?:/\s*)?(?:END[\s_-]*)?(?:NEW[\s_-]*)?TERMS(?:[\s_-]*(?:END|START|BEGIN))?'
_OPEN = r'(?:<+|\[+|【|〔|《)'
_CLOSE = r'(?:>+|\]+|】|〕|》)'
_DECO = r'[\s*#_`~]*'
# 한 줄 전체가 마커인 경우 (**, #, ` 장식 허용). 괄호 없는 형태는 NEW/END가 붙은 경우만 인정한다.
_LINE_MARKER_RE = re.compile(
    rf'{_DECO}(?:{_OPEN}\s*(?P<b>{_KW})\s*{_CLOSE}|(?P<u>{_KW})){_DECO}',
    re.IGNORECASE
)
# 본문 줄 안에 붙은 마커 (괄호가 있는 형태만): 마커를 독립된 줄로 떼어 낸다
_INLINE_MARKER_RE = re.compile(
    rf'[ \t]*(?:\*\*)?(?:<{{2,}}|\[+|【)\s*{_KW}\s*(?:>{{2,}}|\]+|】)(?:\*\*)?[ \t]*',
    re.IGNORECASE
)
# 블록 앞뒤에 남는 장식 줄: 코드 펜스, **, #, ___
_DECO_LINE_RE = re.compile(r'^\s*(?:(?:```|~~~)[\w-]*|[*#_]+)\s*$')
# 블록 안의 '없음' 같은 빈 보고와 장식만 있는 줄
_FILLER_RE = re.compile(
    r'^[\s*#_`~\-•()（）\[\]【】.。:：]*'
    r'(?:(?:새로운|새|신규)?\s*(?:고유명사|용어)?\s*(?:없음|없습니다|없어요|해당\s*없음)|none|n/?a|nothing)?'
    r'[\s*#_`~\-•()（）\[\]【】.。!:：]*$',
    re.IGNORECASE
)
_TERM_SEP_RE = re.compile(r'\s*(?:=>|⇒|→|->)\s*')
# 닫힌 블록에서 지울 느슨한 용어 줄의 구분자와, 지우지 않을 한국어 문장 끝
_LOOSE_SEP_RE = re.compile(r'=>|->|→|⇒|=|:|：')
_HANGUL_RE = re.compile(r'[가-힣]')
_KO_SENTENCE_END_RE = re.compile(r'(?:[다요까][.!?…~]*|["”’\'」』])\s*$')
# 블록 안의 제목 줄: '새 용어:', 'New terms:', '용어 목록'
_HEADING_RE = re.compile(
    r'^[\s*#_\-•\[【(]*'
    r'(?:(?:새로운|새|신규|추가)?\s*(?:고유명사|용어)\s*(?:목록|리스트|추가)?|(?:new|proper)\s*(?:terms?|nouns?)(?:\s*list)?)'
    r'[\s*#_\]】)]*[:：]?[\s*#_]*$',
    re.IGNORECASE
)
_BULLET_RE = re.compile(r'^(?:[-*•]\s+|\d+[.)]\s+)')
_TRAILING_NOTE_RE = re.compile(r'\s*[(（][^()（）]*[)）]\s*$')
_SENTENCE_PUNCT_RE = re.compile(r'[。、，,.!?！？;；:：「」『』“”"]')
_QUOTES = '"\'`「」『』“”‘’*'

# 용어 줄 끝의 분류: '| 인물' 또는 '(인물)'·'[인물]'
_CATEGORY_PIPE_RE = re.compile(r'\s*[|｜]\s*([^|｜]+?)\s*$')
_CATEGORY_PAREN_RE = re.compile(r'\s*[(（\[【]\s*([^()（）\[\]【】]+?)\s*[)）\]】]\s*$')
# 용어집에 넣는 분류(고유명사). 이 밖의 분류(일반·직업·호칭·종족 등)나 분류가 없는 줄은 넣지 않는다.
_PROPER_CATEGORIES = (
    '인물', '이름', '인명', '캐릭터', '지명', '장소', '지역', '국가', '나라', '도시', '마을', '던전',
    '단체', '조직', '길드', '스킬', '마법', '기술', '아이템', '무기', '장비', '고유명사',
)
_GENERAL_CATEGORIES = (
    '일반', '보통', '명칭', '직업', '호칭', '종족', '몬스터', '제도', '기타', '칭호', '용어', '개념',
)

# 세션(번역 실행) id -> 용어집 작품명. 등록된 세션에서만 새 용어를 수집한다.
_SESSIONS = {}


def _isolate_marker(m):
    s, a, b = m.string, m.start(), m.end()
    pre = '' if a == 0 or s[a - 1] == '\n' else '\n'
    post = '' if b == len(s) or s[b] in '\r\n' else '\n'
    return pre + m.group(0).strip() + post


def _marker(line):
    """줄이 마커면 'start'/'end', 아니면 None."""
    m = _LINE_MARKER_RE.fullmatch(line.strip())
    if not m:
        return None
    kw = (m.group('b') or m.group('u') or '').upper()
    if m.group('u') is not None and 'NEW' not in kw and 'END' not in kw:
        return None  # 괄호 없는 'TERMS' 한 단어는 본문일 수 있다
    return 'end' if ('END' in kw or '/' in kw) else 'start'


def _category_kind(cat):
    """'proper'(용어집에 넣음) / 'general'(넣지 않음) / None(분류 단어가 아님)."""
    c = re.sub(r'\s+', '', str(cat or ''))
    if not c:
        return None
    if any(k in c for k in _GENERAL_CATEGORIES) or c.startswith('비고유'):
        return 'general'
    if any(k in c for k in _PROPER_CATEGORIES):
        return 'proper'
    return None


def is_proper_category(cat) -> bool:
    return _category_kind(cat) == 'proper'


def _split_category(tgt):
    """번역어 끝의 분류를 떼어 낸다. 반환: (번역어, 분류 또는 None)."""
    m = _CATEGORY_PIPE_RE.search(tgt)
    if m:
        return tgt[:m.start()], m.group(1).strip()
    m = _CATEGORY_PAREN_RE.search(tgt)
    if m and _category_kind(m.group(1)) is not None:
        return tgt[:m.start()], m.group(1).strip()
    return tgt, None


def _parse_term_line(line):
    """엄격한 용어 줄 '원문 => 번역어'만 인정한다. 반환: (원문, 번역어) 또는 None."""
    parsed = _parse_term_line_full(line)
    return parsed[:2] if parsed else None


def _parse_term_line_full(line):
    """엄격한 용어 줄 '원문 => 번역어 | 분류'를 읽는다. 반환: (원문, 번역어, 분류 또는 None) 또는 None.

    짧고, 화살표가 하나이고, 원문 쪽에 일본어(한자·가나)가 있고, 문장 부호가 없어야 한다.
    """
    s = _BULLET_RE.sub('', line.strip()).strip()
    if not s or len(s) > _MAX_TERM_LINE_LEN or len(_TERM_SEP_RE.findall(s)) != 1:
        return None
    src, tgt = _TERM_SEP_RE.split(s, maxsplit=1)
    src = src.strip().strip(_QUOTES).strip()
    tgt, category = _split_category(tgt.strip())
    tgt = _TRAILING_NOTE_RE.sub('', tgt.strip().strip(_QUOTES).strip()).strip().strip(_QUOTES).strip()
    if not src or not tgt or len(src) > _MAX_SOURCE_LEN or len(tgt) > _MAX_TARGET_LEN:
        return None
    if not _is_japanese_text(src) or _has_any_hangul(src):
        return None
    if _SENTENCE_PUNCT_RE.search(src) or _SENTENCE_PUNCT_RE.search(tgt):
        return None
    return src, tgt, category


def _drop_trailing_deco(out):
    """블록 바로 앞(빈 줄 제외)의 여는 코드 펜스·** 같은 장식 줄을 지운다."""
    k = len(out)
    while k > 0 and not out[k - 1].strip():
        k -= 1
    if k > 0 and _DECO_LINE_RE.match(out[k - 1]):
        del out[k - 1:]


def _is_loose_term_line(s):
    """닫힌 블록 안에서 지울 줄: 구분자가 있는 짧은 줄. 단, 구분자 양쪽에 한글이 있고 문장으로 끝나면 번역문으로 본다."""
    if len(s) > _MAX_TERM_LINE_LEN:
        return False
    m = _LOOSE_SEP_RE.search(s)
    if not m:
        return False
    left, right = s[:m.start()], s[m.end():]
    is_ko_sentence = bool(_HANGUL_RE.search(left) and _HANGUL_RE.search(right) and _KO_SENTENCE_END_RE.search(s))
    return not is_ko_sentence


def _process_block(body, closed=False):
    """블록 본문에서 용어 줄과 빈 보고만 지운다. 반환: (남길 줄, [(원문, 번역어), ...]).

    끝 마커가 있는 닫힌 블록은 형식이 어긋난 용어 줄과 제목 줄도 지운다(용어 추가는 엄격한 줄만).
    용어 줄은 모두 번역문에서 지우되, 고유명사 분류(인물·지명·단체·스킬·아이템)가 붙은 것만 돌려준다.
    분류가 없거나 일반 명사로 분류된 용어는 용어집에 넣지 않는다.
    """
    kept, pairs = [], []
    removed = False
    for line in body:
        parsed = _parse_term_line_full(line)
        if parsed:
            src, tgt, category = parsed
            if is_proper_category(category):
                pairs.append((src, tgt))
            removed = True
            continue
        s = line.strip()
        if s and (_FILLER_RE.match(s) or (closed and (_HEADING_RE.match(s) or _is_loose_term_line(s)))):
            removed = True
            continue
        if not s and removed and kept and not kept[-1].strip():
            continue  # 지운 줄 때문에 빈 줄이 겹치지 않게
        kept.append(line)
        if s:
            removed = False
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    return kept, pairs


def split_new_terms(text):
    """번역 응답에서 새 용어 블록을 잘라낸다. 반환: (블록을 뺀 번역문, [(원문, 번역어), ...]).

    블록 범위는 시작 마커부터 끝 마커(없으면 다음 시작 마커나 글 끝)까지다.
    그 안에서도 용어 줄과 빈 보고만 지우고, 번역문 줄은 제자리에 남긴다. 블록 밖의 줄은 건드리지 않는다.
    블록이 없으면 원문을 그대로 돌려준다.
    """
    if not text or not (_INLINE_MARKER_RE.search(text) or 'TERMS' in text.upper()):
        return text, []

    lines = _INLINE_MARKER_RE.sub(_isolate_marker, text).split('\n')
    if not any(_marker(line) for line in lines):
        return text, []

    n = len(lines)
    out, pairs = [], []
    i = 0
    while i < n:
        kind = _marker(lines[i])
        if kind is None:
            out.append(lines[i])
            i += 1
            continue
        i += 1
        _drop_trailing_deco(out)

        kept = []
        if kind == 'start':
            j = i
            terminated = False
            while j < n:
                k = _marker(lines[j])
                if k == 'end':
                    terminated = True
                    break
                if k == 'start':
                    break
                j += 1
            kept, block_pairs = _process_block(lines[i:j], closed=terminated)
            pairs.extend(block_pairs)
            i = j + 1 if terminated else j

        # 블록 뒤에 붙은 닫는 펜스·** 장식 줄
        k = i
        while k < n and not lines[k].strip():
            k += 1
        if k < n and _DECO_LINE_RE.match(lines[k]):
            while k < n and (not lines[k].strip() or _DECO_LINE_RE.match(lines[k])):
                k += 1
            i = k

        if kept:
            out.extend(kept)
        elif not out or not out[-1].strip():
            # 블록이 통째로 사라진 자리: 앞이 빈 줄이면 뒤 빈 줄은 건너뛴다
            while i < n and not lines[i].strip():
                i += 1

    cleaned = '\n'.join(out).rstrip().lstrip('\r\n')
    return cleaned, pairs


def strip_new_terms_block(text):
    """출력 직전 안전장치: 새 용어 블록과 남은 마커를 모두 지운 번역문만 돌려준다."""
    if not isinstance(text, str):
        return text
    return split_new_terms(text)[0]


def _part_mismatch(src, tgt, known, source_text=''):
    """src 가 다른 용어의 일부이거나(大志 ⊂ 川崎大志) 다른 용어를 품는데 번역은 그렇지 않은가 (다이시 ⊄ 카와사키 타이시).
    반환: 어긋나는 (원어, 번역) 또는 None. 한 글자 원어는 보지 않는다 (市 같은 키가 모든 단어를 막지 않게)."""
    t = tgt.replace(' ', '')
    for o_src, o_tgt in known.items():
        # 이 청크 원문에 함께 나온 용어만 본다 (リン과 무관한 リンゴ 같은 일반 단어가 새 이름을 막지 않게)
        if o_src == src or len(o_src) < 2 or o_src not in source_text:
            continue
        o_t = str(o_tgt).replace(' ', '')
        if (src in o_src and t not in o_t) or (o_src in src and o_t not in t):
            return o_src, o_tgt
    return None


def filter_new_terms(pairs, source_text, glossary, limit=MAX_TERMS_PER_CHUNK, rejected=None):
    """원문에 실제로 있고, 용어집에 없고, 기존 검증기를 통과한 용어만 최대 limit개 고른다.

    rejected: 리스트를 주면 다른 용어와 이름 일부가 어긋나 받지 않은 [(원어, 번역, 어긋난 원어, 그 번역)]을 담는다."""
    source_text = source_text or ''
    glossary = glossary or {}
    normalized = re.sub(r'\s+', '', source_text)
    accepted = {}
    for src, tgt in pairs or []:
        if len(accepted) >= limit:
            break
        src, tgt = str(src).strip(), str(tgt).strip()
        if not src or src in glossary or src in accepted:
            continue
        if len(src) > _MAX_SOURCE_LEN or len(tgt) > _MAX_TARGET_LEN:
            continue
        if src not in source_text:
            continue
        if not _is_valid_source_term(src, normalized) or not _is_valid_target_term(src, tgt):
            continue
        clash = _part_mismatch(src, tgt, {**glossary, **accepted}, source_text)
        if clash:
            if rejected is not None:
                rejected.append((src, tgt) + clash)
            continue
        accepted[src] = tgt
    return accepted


def merge_terms_into_saved_glossary(title, terms):
    """data['dictionary'][title]에 새 용어를 합친다. title은 작품 단위 용어집 키다.
    이미 있는 용어(사용자 수정 포함)는 덮어쓰지 않는다.

    반환: 실제로 추가된 용어 dict.
    """
    if not title or not terms:
        return {}
    with config._SAVE_LOCK:
        data = config.load_data()
        dictionary = data.get('dictionary')
        if not isinstance(dictionary, dict):
            dictionary = {}
        current = dictionary.get(title)
        current = dict(current) if isinstance(current, dict) else {}
        added = {k: v for k, v in terms.items() if k not in current}
        if not added:
            return {}
        current.update(added)
        dictionary[title] = current
        data['dictionary'] = dictionary
        if config.save_data(data) is False:
            raise OSError('용어집 파일 저장 실패')
        return added


def replace_term_in_saved_glossary(title, src, old, new):
    """저장 용어집의 src 번역을 old -> new 로 바꾼다. 지금 값이 old 일 때만(사용자가 고친 값은 건드리지 않는다)."""
    if not title:
        return False
    with config._SAVE_LOCK:
        data = config.load_data()
        dictionary = data.get('dictionary')
        current = dictionary.get(title) if isinstance(dictionary, dict) else None
        if not isinstance(current, dict) or current.get(src) != old:
            return False
        current = dict(current)
        current[src] = new
        dictionary[title] = current
        data['dictionary'] = dictionary
        if config.save_data(data) is False:
            raise OSError('용어집 파일 저장 실패')
        return True


class NewTermCollector:
    """한 번역 작업(작품)의 새 용어 수집기.

    청크는 작업 풀에서 동시에 돌기 때문에 작업 용어집은 락으로 보호하고, 프롬프트는 snapshot() 복사본으로 만든다.
    """

    def __init__(self, title, dicts=None, log_callback=None, label='', check_i=None):
        self.title = title or ''
        self.log_callback = log_callback
        self.label = label
        self.check_i = check_i
        self.added = {}
        self._lock = threading.Lock()
        self._dicts = dict(dicts or {})
        self._unsaved = {}
        self._last_persist = time.monotonic()
        self._pending_save = None
        self._warned_no_title = False
        self._finished = False
        # 같은 원어가 다른 번역으로 보고된 경우(동시에 돌던 청크가 서로의 새 용어를 몰랐을 때): term_conflicts가 고른다
        self._base = set(self._dicts)   # 번역 전부터 있던 용어(사용자 용어집): 바꾸지 않는다
        self._conflicts = {}            # 청크 번호 -> [(원어, 지금 용어집 번역, 그 청크가 보고한 번역)]
        self._replaced = []             # 이번 실행에서 바꾼 [(원어, 틀린 번역, 맞는 번역)]: 아직 번역 중이던 청크가 스스로 검사한다
        self._unsaved_replace = {}      # 저장 용어집에서 바꿀 원어 -> (틀린 번역, 맞는 번역): persist가 쓴다
        self._settled = set()           # 이번 실행에서 AI 비교로 이미 정한 원어: 다시 묻지 않는다 (판정이 뒤집혀 재번역이 반복되지 않게)

    def _log(self, msg, force=False):
        if not self.log_callback:
            return
        if not force and self.check_i and self.check_i():
            return
        try:
            self.log_callback(f'{self.label}{msg}')
        except Exception:
            pass

    def snapshot(self):
        with self._lock:
            return dict(self._dicts)

    def offer(self, pairs, source_text, chunk_label='', chunk_key=None):
        """모델이 보고한 용어를 검증해 작업 용어집에 합친다. 반환: 받아들인 용어 dict.

        chunk_key 를 주면, 용어집에 이미 있는 원어를 다른 번역으로 보고한 것을 그 청크의 충돌로 기록한다."""
        if not pairs:
            return {}
        with self._lock:
            if chunk_key is not None:
                self._record_conflicts(pairs, source_text, chunk_key)
            rejected = []
            accepted = filter_new_terms(pairs, source_text, self._dicts, rejected=rejected)
            same = {src: [o for o, v in self._dicts.items() if v == tgt and o != src] for src, tgt in accepted.items()}
            self._dicts.update(accepted)
            self.added.update(accepted)
            self._unsaved.update(accepted)
        suffix = f' ({chunk_label})' if chunk_label else ''
        for src, tgt in accepted.items():
            dup = f' (경고: {", ".join(same[src])}도 같은 번역)' if same.get(src) else ''
            self._log(f'[새 용어] {src} → {tgt}{suffix}{dup}')
        for src, tgt, o_src, o_tgt in rejected:
            self._log(f'[새 용어] {src} → {tgt} 받지 않음: {o_src} → {o_tgt}와 이름 일부가 맞지 않습니다{suffix}')
        if accepted and time.monotonic() - self._last_persist >= PERSIST_INTERVAL_SEC:
            self._schedule_persist()
        return accepted

    def _record_conflicts(self, pairs, source_text, chunk_key):
        found = self._conflicts.setdefault(chunk_key, [])
        for src, tgt in pairs:
            src, tgt = str(src).strip(), str(tgt).strip()
            cur = self._dicts.get(src)
            if (cur is None or not tgt or tgt == cur or src not in (source_text or '')
                    or len(tgt) > _MAX_TARGET_LEN or not _is_valid_target_term(src, tgt)):
                continue
            if all(f[0] != src for f in found):
                found.append((src, cur, tgt))
        if not found:
            self._conflicts.pop(chunk_key, None)

    def pop_conflicts(self, chunk_key):
        """그 청크가 보고한 충돌 [(원어, 지금 용어집 번역, 보고한 번역)]을 꺼낸다."""
        with self._lock:
            return self._conflicts.pop(chunk_key, [])

    def is_base(self, src):
        """번역 전부터 용어집에 있던 용어인가 (사용자 용어집: 자동으로 바꾸지 않는다)."""
        return src in self._base

    def is_settled(self, src):
        """이번 실행에서 이미 AI 비교로 정한 원어인가 (정한 이름을 유지한다)."""
        with self._lock:
            return src in self._settled

    def settle(self, src):
        with self._lock:
            self._settled.add(src)

    def current(self, src):
        with self._lock:
            return self._dicts.get(src)

    def replace(self, src, old, new):
        """이번 실행에 추가된 용어의 번역을 바꾼다 (지금 값이 old 일 때만). 저장 용어집은 persist가 같은 조건으로 바꾼다."""
        with self._lock:
            if src in self._base or src in self._settled or self._dicts.get(src) != old:
                return False
            self._dicts[src] = new
            self.added[src] = new
            self._unsaved[src] = new   # 아직 저장 전이면 새 이름으로 추가된다
            prev = self._unsaved_replace.get(src)
            self._unsaved_replace[src] = (prev[0] if prev else old, new)
            self._replaced.append((src, old, new))
        self._schedule_persist()
        return True

    def replaced_history(self):
        """이번 실행에서 바꾼 [(원어, 틀린 번역, 맞는 번역)]."""
        with self._lock:
            return list(self._replaced)

    def known_targets(self):
        with self._lock:
            return set(self._dicts.values())

    def _schedule_persist(self):
        """주기 저장. 이벤트 루프 안이면 파일 I/O를 스레드로 넘겨 번역 작업을 막지 않는다."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.persist()
            return
        if self._pending_save is not None and not self._pending_save.done():
            return
        self._last_persist = time.monotonic()
        self._pending_save = loop.run_in_executor(None, self.persist)

    def persist(self):
        """아직 저장하지 않은 새 용어를 저장 용어집에 합친다. 반환: 저장된 개수."""
        with self._lock:
            pending = dict(self._unsaved)
            self._unsaved.clear()
            fixes = dict(self._unsaved_replace)
            self._unsaved_replace.clear()
            self._last_persist = time.monotonic()
        if not pending and not fixes:
            return 0
        if not self.title:
            if not self._warned_no_title:
                self._warned_no_title = True
                self._log('[새 용어] 작품명이 없어 새 용어를 용어집에 저장하지 않습니다. (이번 번역에만 사용)', force=True)
            return 0
        done = []
        try:
            count = len(merge_terms_into_saved_glossary(self.title, pending))
            # 먼저 저장된 틀린 이름을 고친다 (사용자가 그사이 고친 값은 그대로 둔다)
            for src, (old, new) in fixes.items():
                replace_term_in_saved_glossary(self.title, src, old, new)
                done.append(src)
            return count
        except Exception as e:
            with self._lock:
                for k, v in pending.items():
                    self._unsaved.setdefault(k, v)
                for src, fix in fixes.items():
                    if src not in done:
                        self._unsaved_replace.setdefault(src, fix)
            self._log(f'[새 용어] 용어집 저장 실패: {e}', force=True)
            return 0

    def finish(self):
        """작업 종료/중지 시: 남은 용어를 저장하고 요약을 한 번 남긴다."""
        self.persist()
        with self._lock:
            unsaved = dict(self._unsaved) if self.title else {}
        if unsaved:
            names = ', '.join(list(unsaved)[:10])
            self._log(f'[새 용어] 경고: 용어집에 저장하지 못한 용어 {len(unsaved)}개 ({names})', force=True)
        if self._finished:
            return
        self._finished = True
        if self.added:
            where = f" → 용어집 '{_display_name(self.title)}'" if self.title else ''
            self._log(f'[새 용어] 이번 번역에서 {len(self.added)}개 추가{where}', force=True)


def _display_name(key):
    """용어집 키(작품 ID일 수 있음)를 로그용 작품명으로 바꾼다."""
    if not glossary_key.is_work_key(key):
        return key
    try:
        return glossary_key.display_title(key, config.load_data())
    except Exception:
        return key


def register_session(session_id, title=''):
    """이 번역 실행에서 새 용어를 수집하도록 등록한다.

    title은 용어집 키(glossary_key.glossary_key_for)다. 다중 번역은 비우고 작업별 키를 쓴다.
    """
    if session_id:
        _SESSIONS[str(session_id)] = title or ''


def unregister_session(session_id):
    if session_id:
        _SESSIONS.pop(str(session_id), None)


def session_title(session_id):
    """등록된 세션이면 작품명(빈 문자열 가능), 아니면 None."""
    if not session_id:
        return None
    return _SESSIONS.get(str(session_id))


def make_collector(session_id, title=None, dicts=None, log_callback=None, label='', check_i=None):
    """옵션이 켜져 있고 세션이 등록돼 있을 때만 수집기를 만든다. 아니면 None."""
    if not config.AUTO_NEW_TERMS:
        return None
    registered = session_title(session_id)
    if registered is None:
        return None
    key = registered if title is None else title
    if key and label == f'[{key}] ' and glossary_key.is_work_key(key):
        label = f'[{_display_name(key)}] '
    return NewTermCollector(
        key, dicts,
        log_callback=log_callback, label=label, check_i=check_i
    )

"""용어집 키: 파일이 아니라 작품 단위로 용어집을 고른다.

- 작품 ID를 알면 'work:<사이트>:<ID>' (예: work:syosetu:n1234ab, work:kakuyomu:1177354054...)
- 모르면 회차 범위를 뗀 작품명 ('작품 _ 1~15', '작품 _ 16~18' → '작품')

작품 ID는 txt 내용을 바꾸지 않고 data['download_work_ids'][파일 이름]에 기록한다.
(EPUB 변환기와 번역기가 txt 머리 줄을 그대로 읽기 때문)
화면에는 키 대신 data['dictionary_titles'][키]의 작품명을 보여 준다.
"""
import os
import re

from system import load_save

WORK_PREFIX = 'work:'

# '작품 _ 1~15', '작품_1 ~ 15', '작품 | 16 ~ 18'
_RANGE_RE = re.compile(r'\s*[_|｜]\s*\d+\s*[~〜～\-]\s*\d+\s*$')
# 한 화만 받은 경우: '작품 _ 5', '작품 | 5' (밑줄은 앞뒤 공백이 있을 때만 — '작품_2' 같은 제목 보호)
_SINGLE_RE = re.compile(r'(?:\s+_\s+|\s*[|｜]\s*)\d+\s*$')
_SUFFIX_RE = re.compile(r'(?:\s*_(?:번역|복원))+\s*$')
# 중간에 빠진 화가 있는 다운로드 파일 표시: '작품 (일부 누락) _ 1 ~ 100'
_PARTIAL_RE = re.compile(r'\s*\(일부 누락\)\s*$')


def strip_range(title):
    """작품명 끝의 회차 범위와 _번역/_복원 꼬리를 뗀다."""
    original = (title or '').strip()
    t = original
    if t.lower().endswith(('.txt', '.json')):
        t = os.path.splitext(t)[0]
    prev = None
    while prev != t:
        prev = t
        t = _SUFFIX_RE.sub('', t)
        t = _RANGE_RE.sub('', t)
        t = _SINGLE_RE.sub('', t).strip()
        t = _PARTIAL_RE.sub('', t)
    return t or original


def _norm(title):
    return re.sub(r'\s+', ' ', strip_range(title)).casefold()


def is_work_key(key):
    return isinstance(key, str) and key.startswith(WORK_PREFIX)


def work_key_from_url(url):
    """사이트 주소(또는 작품 코드)에서 'work:<사이트>:<ID>'를 만든다. 알 수 없으면 ''."""
    s = str(url or '').strip()
    if not s:
        return ''
    m = re.search(r'kakuyomu\.jp/works/(\d+)', s)
    if m:
        return f'{WORK_PREFIX}kakuyomu:{m.group(1)}'
    if 'syosetu.org' in s or s.startswith(('h.', 'h_')):
        m = re.search(r'/novel/(\d+)', s) or re.match(r'h[._](\d+)$', s)
        if not m:
            return ''
        r18 = 'h.syosetu.org' in s or s.startswith(('h.', 'h_'))
        return f'{WORK_PREFIX}hameln:{"h." if r18 else ""}{m.group(1)}'
    m = re.search(r'(n\d{4}[a-z]+)', s, re.I)
    if m:
        return f'{WORK_PREFIX}syosetu:{m.group(1).lower()}'
    if s.isdigit():
        return f'{WORK_PREFIX}kakuyomu:{s}'
    return ''


def _file_id(path):
    return os.path.normcase(os.path.basename(str(path or ''))).strip()


def _dict_of(data, name):
    v = data.get(name) if isinstance(data, dict) else None
    return v if isinstance(v, dict) else {}


def _list_entries_for(data, title):
    """작품 목록(data['list'])에서 제목/원제가 title과 같은 항목들의 (목록 제목, 항목)."""
    want = _norm(title)
    if not want:
        return []
    found = []
    for name, item in _dict_of(data, 'list').items():
        if not isinstance(item, dict):
            continue
        names = (name, item.get('original_title', ''))
        if any(n and _norm(n) == want for n in names):
            found.append((name, item))
    return found


def resolve(path, title, data=None):
    """(키, 표시 이름, 같은 작품으로 볼 이름들)을 돌려준다. 키를 정할 수 없으면 ('', '', set())."""
    if data is None:
        data = load_save.load_data()
    title = (title or '').strip()
    stripped = strip_range(title) if title else ''
    names = {n for n in (title, stripped) if n}

    key = _dict_of(data, 'download_work_ids').get(_file_id(path), '') if path else ''
    for list_title, item in _list_entries_for(data, stripped):
        names.add(list_title)
        if item.get('original_title'):
            names.add(item['original_title'])
        if not key:
            key = work_key_from_url(item.get('src', ''))

    if not key and stripped:
        # 기록 없는 파일: 같은 작품명으로 기록된 다른 회차 파일/작품 ID 용어집이 하나뿐이면 그 키를 쓴다
        want = _norm(stripped)
        for source in (
            {v for f, v in _dict_of(data, 'download_work_ids').items() if _norm(f) == want},
            {k for k, v in _dict_of(data, 'dictionary_titles').items() if isinstance(v, str) and _norm(v) == want},
        ):
            if len(source) == 1:
                key = next(iter(source))
                break
    if not key:
        key = stripped
    if not key:
        return '', '', set()

    display = _dict_of(data, 'dictionary_titles').get(key) or stripped or key
    names.add(display)
    if not is_work_key(key):
        names.add(key)
    return key, display, names


def glossary_key_for(path, title, data=None):
    """이 파일이 쓸 용어집 키. 같은 작품의 파일들은 회차 범위가 달라도 같은 키가 된다."""
    return resolve(path, title, data)[0]


def display_title(key, data=None):
    """화면에 보여 줄 용어집 이름."""
    if not key:
        return ''
    if data is None:
        data = load_save.load_data()
    name = _dict_of(data, 'dictionary_titles').get(key)
    if name:
        return name
    if is_work_key(key):
        return key[len(WORK_PREFIX):]
    return key


def migrate_into(data, key, names, display=''):
    """같은 작품의 옛 파일별 용어집을 key 용어집에 합친다 (data를 직접 고친다).

    - 이미 key에 있는 용어가 이긴다. 옛 키는 지우지 않는다.
    - 합친 옛 키는 data['dictionary_aliases'][옛 키] = key로 남겨 다시 합치지 않는다
      (그래야 사용자가 새 용어집에서 지운 용어가 되살아나지 않는다).
    반환: data를 바꿨으면 True.
    """
    if not key:
        return False
    changed = False
    dictionary = data.get('dictionary')
    if not isinstance(dictionary, dict):
        dictionary = {}
        data['dictionary'] = dictionary
    aliases = data.get('dictionary_aliases')
    if not isinstance(aliases, dict):
        aliases = {}
    titles = data.get('dictionary_titles')
    if not isinstance(titles, dict):
        titles = {}

    wanted = {_norm(n) for n in names if n}
    target = dictionary.get(key)
    target = dict(target) if isinstance(target, dict) else None
    merged_from = []
    for old_key, old in list(dictionary.items()):
        if old_key == key or is_work_key(old_key) or aliases.get(old_key) == key:
            continue
        if not isinstance(old, dict) or _norm(old_key) not in wanted:
            continue
        if target is None:
            target = {}
        for src, dst in old.items():
            target.setdefault(src, dst)
        merged_from.append(old_key)

    if merged_from:
        dictionary[key] = target
        for old_key in merged_from:
            aliases[old_key] = key
        data['dictionary_aliases'] = aliases
        changed = True

    if is_work_key(key) and display and not titles.get(key):
        titles[key] = display
        data['dictionary_titles'] = titles
        changed = True
    return changed


def load_glossary(key, names, display='', data=None):
    """key 용어집을 돌려준다. 합칠 옛 용어집이 있으면 합쳐서 저장한다 (data 사본도 함께 고친다).

    합칠 것이 없으면 파일을 다시 읽거나 쓰지 않는다.
    """
    if not key:
        return {}
    if data is None:
        data = load_save.load_data()
    if migrate_into(data, key, names, display):
        # 최신 저장값에 같은 병합을 다시 적용한다 (그사이 다른 곳에서 저장한 값을 덮지 않도록)
        try:
            load_save.update_data(lambda fresh: None if migrate_into(fresh, key, names, display) else False)
        except OSError as e:
            # 합친 결과는 data 사본에 있어 이번 번역에는 쓰인다: 저장은 다음에 다시 시도한다
            print(f"용어집 병합 저장 실패 ({key}): {e}")
    d = _dict_of(data, 'dictionary').get(key)
    return dict(d) if isinstance(d, dict) else {}


def record_download(txt_path, url, title='', fallback_key=''):
    """다운로드한 병합 txt가 어느 작품인지 기록한다. 반환: 기록한 키 ('' = 기록 안 함)."""
    key = work_key_from_url(url) or fallback_key
    file_id = _file_id(txt_path)
    if not key or not file_id:
        return ''
    display = strip_range(title) if title else ''

    def _apply(data):
        ids = data.get('download_work_ids')
        ids = ids if isinstance(ids, dict) else {}
        titles = data.get('dictionary_titles')
        titles = titles if isinstance(titles, dict) else {}
        if ids.get(file_id) == key and (not display or titles.get(key)):
            return False
        ids[file_id] = key
        data['download_work_ids'] = ids
        if display and not titles.get(key):
            titles[key] = display
            data['dictionary_titles'] = titles
        return None

    load_save.update_data(_apply)
    return key

"""작품 진행 기록: 작품 고유 ID마다 몇 화까지 받았고 몇 화까지 번역했는지 DATA/progress.json 에 남긴다.

- 키는 용어집·화 캐시와 같은 작품 ID 'work:<사이트>:<ID>' (glossary_key.work_key_from_url).
- 다운로드(01 창)가 끝나면 record_download, 번역(10 창)이 끝나면 record_translation 으로 기록한다.
- 이 기능 전에 받은/번역한 작품은 sync_all 이 작품 목록(user_list)과 화 캐시(trs/works)에서 채운다.
"""
import json
import os
import re
import threading
from datetime import datetime

from system.config import DATA_FOLDER

PROGRESS_FILE = DATA_FOLDER + "progress.json"
_lock = threading.RLock()


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _int(v, default=0):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def work_id(url):
    """사이트 주소에서 작품 고유 ID. 알 수 없으면 ''."""
    try:
        from glossary.glossary_key import work_key_from_url
        return work_key_from_url(url)
    except Exception:
        return ""


class _Unreadable(Exception):
    """기록 파일을 읽지 못함(잠김·손상): 빈 기록으로 덮어쓰지 않는다."""


def _load():
    try:
        with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as e:
        raise _Unreadable(str(e))
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("works"), dict):
        data["works"] = {}
    data["version"] = 1
    return data


def _save(data):
    from system.load_save import _write_json_atomic
    os.makedirs(os.path.dirname(os.path.abspath(PROGRESS_FILE)), exist_ok=True)
    return _write_json_atomic(PROGRESS_FILE, data)


def _update(mutator):
    """락 안에서 읽고 고친 뒤 저장한다. mutator 가 False 를 돌려주면 저장하지 않는다."""
    with _lock:
        try:
            data = _load()
        except _Unreadable:
            return  # 다른 프로그램이 잡고 있거나 손상됨: 기존 기록을 지키려고 이번 기록은 건너뛴다
        if mutator(data["works"]) is not False:
            _save(data)


def load_works():
    """{작품 ID: 기록} 사본."""
    with _lock:
        try:
            works = _load()["works"]
        except _Unreadable:
            return {}
        return {k: dict(v) for k, v in works.items() if isinstance(v, dict)}


def record_download(url, title, last_episode, when=None):
    """다운로드한 마지막 화를 기록한다(이전 기록보다 작으면 그대로 둔다). 기록한 작품 ID를 돌려준다."""
    key = work_id(url)
    last = _int(last_episode)
    if not key or last <= 0:
        return ""

    def _apply(works):
        w = works.setdefault(key, {})
        w["src"] = url
        if title:
            w["title"] = title
        if last >= _int(w.get("downloaded")):
            w["downloaded"] = last
            w["download_time"] = when or _now()

    _update(_apply)
    return key


def record_translation(key, last_episode, count, title="", when=None):
    """번역된 마지막 화와 번역된 화 개수를 기록한다 (화 캐시에서 계산한 값이라 그대로 덮는다)."""
    last = _int(last_episode)
    if not key or last <= 0:
        return False

    def _apply(works):
        w = works.setdefault(key, {})
        if title and not w.get("title"):
            w["title"] = title
        changed = (_int(w.get("translated")) != last or _int(w.get("translated_count")) != _int(count))
        w["translated"] = last
        w["translated_count"] = _int(count)
        if changed or not w.get("translate_time"):
            w["translate_time"] = when or _now()

    _update(_apply)
    return True


def record_translation_failures(key, folder, count, when=None):
    """작품의 청크 폴더(번역 범위) 하나에 남은 실패 청크 수를 기록한다. 0이면 그 폴더 기록을 지운다.

    번역이 끝날 때와 청크 탭에서 실패 청크를 고쳤을 때 청크 폴더의 failed.json 과 함께 갱신된다."""
    if not key or not folder:
        return False
    count = max(0, _int(count))

    def _apply(works):
        w = works.get(key)
        if w is None:
            if not count:
                return False
            w = works.setdefault(key, {})
        failed = w.get("failed_chunks") if isinstance(w.get("failed_chunks"), dict) else {}
        old = failed.get(folder)
        if not count:
            if old is None:
                return False
            failed.pop(folder, None)
        else:
            if isinstance(old, dict) and _int(old.get("count")) == count:
                return False
            failed[folder] = {"count": count, "time": when or _now()}
        if failed:
            w["failed_chunks"] = failed
        else:
            w.pop("failed_chunks", None)

    _update(_apply)
    return True


def failures_of(w):
    """작품 기록의 실패 청크: (합계, [(청크 폴더, 개수, 시각), ...] 최근 순)."""
    failed = w.get("failed_chunks") if isinstance(w, dict) else None
    if not isinstance(failed, dict):
        return 0, []
    detail = [(folder, _int(v.get("count")), str(v.get("time") or ""))
              for folder, v in failed.items() if isinstance(v, dict) and _int(v.get("count")) > 0]
    detail.sort(key=lambda d: d[2], reverse=True)
    return sum(d[1] for d in detail), detail


def work_key_of_dir(work_dir):
    """화 캐시 폴더(trs/works/<작품>)의 작품 ID. 모르면 ''."""
    try:
        with open(os.path.join(work_dir, "index.json"), "r", encoding="utf-8") as f:
            index = json.load(f)
    except (OSError, ValueError):
        return ""
    key = str(index.get("work_key") or "") if isinstance(index, dict) else ""
    return key if key.startswith("work:") else ""


# ---------- 번역할 파일 고르기 ----------
_FILE_RANGE_RE = re.compile(r'_\s*(\d+)\s*[~〜～\-]\s*(\d+)\s*$')
_FILE_SINGLE_RE = re.compile(r'\s_\s+(\d+)\s*$')


def file_range(path):
    """'제목 _ 51 ~ 78.txt' → (51, 78), '제목 _ 5.txt' → (5, 5), 모르면 None."""
    stem = os.path.splitext(os.path.basename(str(path or '')))[0]
    m = _FILE_RANGE_RE.search(stem)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        return (lo, hi) if 0 < lo <= hi else None
    m = _FILE_SINGLE_RE.search(stem)
    if m and int(m.group(1)) > 0:
        return (int(m.group(1)), int(m.group(1)))
    return None


def pick_files(paths, translated, downloaded=0):
    """번역할 다운로드 파일: (번역된 화, 받은 화] 구간을 덮는 가장 적은 파일들 (앞 화부터 순서대로).

    파일 이름에서 범위를 알 수 없으면 가장 최근 파일 하나. 이미 번역된 화는 화 캐시가 건너뛴다.
    """
    ranged = [(file_range(p), p) for p in paths]
    ranged = [(r, p) for r, p in ranged if r]
    if not ranged:
        return [max(paths, key=os.path.getmtime)] if paths else []
    target = max(_int(downloaded), max(r[1] for r, _ in ranged))
    need = _int(translated) + 1
    picked = []
    while need <= target:
        covering = [(r, p) for r, p in ranged if r[0] <= need <= r[1]]
        if covering:
            r, p = max(covering, key=lambda x: (x[0][1], os.path.getmtime(x[1])))
        else:
            later = [(r, p) for r, p in ranged if r[0] > need]
            if not later:
                break
            r, p = min(later, key=lambda x: (x[0][0], -x[0][1]))  # 받지 않은 화는 건너뛴다
        picked.append(p)
        need = r[1] + 1
    return picked


_FOLDER_RANGE_RE = re.compile(r'_(\d+)(?:\s*[~〜～\-]\s*(\d+))?_\d+$')


def folder_range(folder):
    """청크 폴더 이름 'ai_down_제목_51 ~ 78_10000' → (51, 78), 'ai_down_제목_50_10000' → (50, 50), 모르면 None."""
    m = _FOLDER_RANGE_RE.search(str(folder or '').strip())
    if not m:
        return None
    lo = int(m.group(1))
    hi = int(m.group(2) or lo)
    return (lo, hi) if 0 < lo <= hi else None


def pick_retry_files(paths, failed_detail):
    """실패 청크가 남은 청크 폴더를 만든 다운로드 파일들 (같은 범위의 파일). 다시 번역하면 실패한 청크만 다시 번역한다."""
    wanted = [r for r in (folder_range(f) for f, _, _ in failed_detail or []) if r]
    picked = []
    for r in wanted:
        same = [p for p in paths if file_range(p) == r]
        if same:
            p = max(same, key=os.path.getmtime)
            if p not in picked:
                picked.append(p)
    return picked


# ---------- 화 캐시에서 번역 진행 계산 ----------
def cache_stats(work_dir):
    """화 캐시 폴더(trs/works/<작품>)에서 (작품 ID, 번역된 마지막 화, 번역된 화 개수, 책 제목)."""
    try:
        with open(os.path.join(work_dir, "index.json"), "r", encoding="utf-8") as f:
            index = json.load(f)
    except (OSError, ValueError):
        return "", 0, 0, ""
    if not isinstance(index, dict):
        return "", 0, 0, ""
    ep_dir = os.path.join(work_dir, "ep")
    done = set()
    for mode in ("normal", "raw"):
        table = index.get(mode)
        if not isinstance(table, dict):
            continue
        for n, ep_key in table.items():
            if _int(n) > 0 and ep_key and os.path.isfile(os.path.join(ep_dir, f"{ep_key}.txt")):
                done.add(_int(n))
    book = index.get("book") if isinstance(index.get("book"), dict) else {}
    title = book.get("normal") or book.get("raw") or ""
    return str(index.get("work_key") or ""), _contiguous(done), len(done), title


def _contiguous(numbers):
    """1화부터 빠짐없이 이어진 마지막 화. 중간에 빠진 화가 있으면 그 앞 화 (1화가 없으면 0)."""
    n = 0
    while n + 1 in numbers:
        n += 1
    return n


def record_translation_from_cache(work_dir):
    """번역이 끝난 뒤 그 작품의 화 캐시를 보고 기록한다. 작품 ID나 화 번호를 모르면 아무것도 하지 않는다."""
    key, last, count, title = cache_stats(work_dir)
    if key.startswith("work:") and last > 0:
        return record_translation(key, last, count, title)
    return False


# ---------- 예전 기록 보충 ----------
def _old_translations(list_data, outfolder):
    """화 캐시가 생기기 전의 번역: 번역이 끝나면 남는 병합 txt({OUTFOLDER}/epub/txt/'제목_번역 _ 1 ~ 78.txt')에서
    {작품 ID: 번역된 마지막 화}. 작품 목록의 제목(또는 원제)과 같은 파일만 센다."""
    folder = os.path.join(outfolder, "epub", "txt") if outfolder else ""
    if not folder or not os.path.isdir(folder):
        return {}
    try:
        from glossary.glossary_key import strip_range, _norm
    except Exception:
        return {}
    by_name = {}
    for title, item in (list_data or {}).items():
        if not isinstance(item, dict):
            continue
        key = work_id(item.get("src", ""))
        if key:
            for name in (title, item.get("original_title", "")):
                if name:
                    by_name.setdefault(_norm(name), key)
    ranges = {}
    for name in os.listdir(folder):
        if not name.lower().endswith(".txt"):
            continue
        r = file_range(name)
        key = by_name.get(_norm(strip_range(name))) if r else None
        if key:
            ranges.setdefault(key, []).append(r)
    found = {}
    for key, rs in ranges.items():
        last = 0  # 1화부터 이어지는 범위만 센다: 중간에 빠진 화가 있으면 그 앞 화
        for lo, hi in sorted(rs):
            if lo > last + 1:
                break
            last = max(last, hi)
        if last:
            found[key] = last
    return found


def sync_all(list_data=None, outfolder=None):
    """작품 목록(user_list)의 받은 화와 화 캐시의 번역 진행을 기록에 채운다. 기록을 돌려준다."""
    if list_data is None:
        from system.load_save import load_data
        list_data = load_data().get("list", {})
    if outfolder is None:
        try:
            import down.down as down
            outfolder = down.downin.base_data.OUTFOLDER
        except Exception:
            outfolder = ""

    caches = []
    works_root = os.path.join(outfolder, "trs", "works") if outfolder else ""
    if works_root and os.path.isdir(works_root):
        for name in os.listdir(works_root):
            d = os.path.join(works_root, name)
            if os.path.isdir(d):
                caches.append(cache_stats(d))

    old = _old_translations(list_data, outfolder)
    cached_keys = {c[0] for c in caches if c[0].startswith("work:") and c[1] > 0}

    def _apply(works):
        for title, item in (list_data or {}).items():
            if not isinstance(item, dict):
                continue
            key = work_id(item.get("src", ""))
            if not key:
                continue
            w = works.setdefault(key, {})
            w["title"] = title  # 목록에서 고친 제목을 따른다
            w["src"] = item.get("src", "")
            down_n = _int(item.get("down"))
            if down_n > _int(w.get("downloaded")):
                w["downloaded"] = down_n
                if item.get("down_time"):
                    w["download_time"] = item.get("down_time")
        for key, last, count, book in caches:
            if not key.startswith("work:") or last <= 0:
                continue
            w = works.setdefault(key, {})
            if book and not w.get("title"):
                w["title"] = book
            w["translated"] = last
            w["translated_count"] = count
        # 화 캐시가 없는 작품만: 100화 단위 권 파일(범위가 권 끝까지라 실제보다 크다)과 섞이지 않게
        for key, last in old.items():
            if key in cached_keys:
                continue
            w = works.setdefault(key, {})
            if last > _int(w.get("translated")):
                w["translated"] = last
                w["translated_count"] = last

    _update(_apply)
    return load_works()


def rows(works=None, list_data=None):
    """배치 창에 보여 줄 목록: 작품 목록에 있는 작품만, 제목 순.

    각 항목: key, title, src, original_title, downloaded, translated, translated_count, pending(추가 번역 가능),
    failed(남은 실패 청크 합계), failed_detail([(청크 폴더, 개수, 시각)])
    """
    works = load_works() if works is None else works
    if list_data is None:
        from system.load_save import load_data
        list_data = load_data().get("list", {})
    out = []
    seen = set()
    for title, item in (list_data or {}).items():
        if not isinstance(item, dict):
            continue
        key = work_id(item.get("src", ""))
        if not key:
            continue
        seen.add(key)
        w = works.get(key, {})
        downloaded = _int(w.get("downloaded"))
        translated = _int(w.get("translated"))
        failed, detail = failures_of(w)
        out.append({
            "key": key, "title": title, "src": item.get("src", ""),
            "original_title": item.get("original_title", ""),
            "downloaded": downloaded, "translated": translated,
            "translated_count": _int(w.get("translated_count")),
            "pending": downloaded > translated,
            "failed": failed, "failed_detail": detail,
        })
    # 목록에서 지운 작품도 기록이 있으면 보여 준다
    for key, w in works.items():
        if key in seen or not key.startswith("work:"):
            continue
        downloaded = _int(w.get("downloaded"))
        translated = _int(w.get("translated"))
        failed, detail = failures_of(w)
        out.append({
            "key": key, "title": w.get("title") or key, "src": w.get("src", ""),
            "original_title": "", "downloaded": downloaded, "translated": translated,
            "translated_count": _int(w.get("translated_count")),
            "pending": downloaded > translated,
            "failed": failed, "failed_detail": detail,
        })
    out.sort(key=lambda r: r["title"])
    return out

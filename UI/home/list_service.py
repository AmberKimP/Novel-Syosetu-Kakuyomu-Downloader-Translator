from system.load_save import update_data as _update_data


def update_data(mutator):
    """화면 쪽 목록 저장: 파일 저장에 실패하면 예외 대신 False 를 돌려준다 (앱이 멈추지 않게)."""
    try:
        return _update_data(mutator)
    except OSError as e:
        print(f"목록 저장 실패: {e}")
        return False

def normalize_site_url(url):
    url = url.strip()
    if "syosetu.com" in url:
        if not url.endswith("/"):
            url += "/"
    elif "kakuyomu.jp" in url:
        if url.endswith("/"):
            url = url.rstrip("/")
    return url

def filter_and_sort_rows(rows, search_query, sort_mode, only_remaining, pinned_row, group=""):
    visible = []
    rem_cache = {}
    need_rem = only_remaining or sort_mode in (2, 3)

    for row in rows:
        if search_query and search_query not in row.title_text.lower():
            row.hide()
            continue

        if not row_in_group(getattr(row, "group", ""), group):
            row.hide()
            continue

        if need_rem:
            remaining = row.get_remaining_episodes()
            rem_cache[id(row)] = remaining
            if only_remaining and remaining <= 0:
                row.hide()
                continue

        row.show()
        visible.append(row)

    is_pinned = pinned_row in visible
    if is_pinned:
        visible.remove(pinned_row)

    if sort_mode == 0:
        visible.sort(key=lambda x: x.title_text)
    elif sort_mode == 1:
        visible.sort(key=lambda x: x.title_text, reverse=True)
    elif sort_mode == 2:
        visible.sort(key=lambda x: rem_cache[id(x)], reverse=True)
    elif sort_mode == 3:
        visible.sort(key=lambda x: rem_cache[id(x)])
    elif sort_mode == 4:
        visible.sort(key=lambda x: x.down_time, reverse=True)
    elif sort_mode == 5:
        visible.sort(key=lambda x: x.down_time)
    elif sort_mode == 6:
        visible.sort(key=lambda x: (x.time != "", x.time), reverse=True)
    elif sort_mode == 7:
        visible.sort(key=lambda x: (x.time == "", x.time))

    if is_pinned:
        visible.insert(0, pinned_row)

    return visible

def unique_title(existing, title):
    """목록에 이미 있는 제목이면 '제목 (2)', '제목 (3)' … 처럼 겹치지 않는 이름을 돌려준다."""
    if title not in existing:
        return title
    n = 2
    while f"{title} ({n})" in existing:
        n += 1
    return f"{title} ({n})"

def save_novel_entry(title, url):
    """작품을 목록에 넣는다. 같은 제목이 이미 있으면 덮지 않고 접미사를 붙인다 (리뷰 H5).
    실제로 저장한 제목을 돌려준다."""
    saved = {}

    def mutate(data):
        lst = data.setdefault("list", {})
        key = unique_title(lst, title)
        lst[key] = {
            "src": url,
            "down": "",
            "down_time": "0"
        }
        saved["title"] = key
    _update_data(mutate)   # 저장 실패는 OSError 로 알린다 (호출부가 경고를 띄운다)
    return saved["title"]

def delete_novel_entry(title):
    def mutate(data):
        if title not in data.get("list", {}):
            gone["already"] = True
            return False
        del data["list"][title]
        return True
    gone = {}
    return bool(update_data(mutate)) or gone.get("already", False)

# ---------- 그룹 ----------
DONE_GROUP = "완료"        # 완결이 확인되면 자동으로 들어가는 그룹. 이 그룹은 최신화 확인을 하지 않는다
ALL_GROUPS = "전체"        # 그룹 콤보: 그룹 상관없이 전부
NO_GROUP = "그룹 없음"     # 그룹 콤보: 그룹이 없는 작품만


def group_names(data):
    """완료 그룹 + 사용자가 만든 그룹 + 작품에 붙어 있는 그룹 (중복 없이, 만든 순서)."""
    names = [DONE_GROUP]
    for g in data.get("groups", []) or []:
        if g and g not in names:
            names.append(g)
    for item in (data.get("list", {}) or {}).values():
        g = item.get("group", "")
        if g and g not in names:
            names.append(g)
    return names


def add_group(name):
    name = (name or "").strip()
    if not name or name in (ALL_GROUPS, NO_GROUP):
        return False

    def mutate(data):
        if name in group_names(data):
            return False
        data.setdefault("groups", []).append(name)
        return True
    return update_data(mutate)


def delete_group(name):
    """사용자 그룹을 지우고, 그 그룹의 작품은 그룹 없음으로 돌린다. 완료 그룹은 지우지 않는다."""
    if not name or name == DONE_GROUP:
        return False

    def mutate(data):
        data["groups"] = [g for g in data.get("groups", []) or [] if g != name]
        for item in (data.get("list", {}) or {}).values():
            if item.get("group") == name:
                item.pop("group", None)
        return True
    return update_data(mutate)


def set_group(title, group, total=None, when=None):
    """사용자가 작품의 그룹을 바꾼다. 완료에서 손으로 빼면 다시 자동으로 넣지 않는다."""
    def mutate(data):
        item = data.get("list", {}).get(title)
        if item is None:
            return False
        prev = item.get("group", "")
        if group:
            item["group"] = group
        else:
            item.pop("group", None)
        if group == DONE_GROUP:
            item.pop("done_manual_out", None)
            _remember_total(item, total, when)
        elif prev == DONE_GROUP:
            item["done_manual_out"] = True
        return True
    return update_data(mutate)


def auto_mark_done(title, total, when=None):
    """다운로드를 끝까지 마친 완결 작품을 완료 그룹으로 옮긴다 (다른 그룹에 있어도 옮긴다).
    사용자가 완료에서 손으로 뺀 작품은 두고, 옮겼으면 True."""
    def mutate(data):
        item = data.get("list", {}).get(title)
        if item is None or item.get("done_manual_out") or item.get("group") == DONE_GROUP:
            return False
        item["group"] = DONE_GROUP
        _remember_total(item, total, when)
        return True
    return update_data(mutate)


def remember_total(title, total, when=None):
    """완료 그룹 작품의 전체 화수(와 최신화 날짜)를 기록한다 (완료에 넣을 때 화수를 몰랐던 경우)."""
    def mutate(data):
        item = data.get("list", {}).get(title)
        if item is None or not total:
            return False
        _remember_total(item, total, when)
        return True
    return update_data(mutate)


def _remember_total(item, total, when):
    if total:
        item["total"] = str(total)
    if when:
        item["total_time"] = str(when)


def row_in_group(row_group, selected):
    if selected in ("", ALL_GROUPS):
        return True
    if selected == NO_GROUP:
        return not row_group
    return row_group == selected

from app_state import state

import os
import re
import shutil
import tempfile
import time
from system.data import load_data
from trans.trans import Translator
from .base import SiteRegistry, DownloadError, DownloadCancelled, contiguous_last, format_episode_ranges
from .utils import clean_raw_title

base_data = None  # 외부 주입용
# 중간에 빠진 화가 있는 병합 파일 이름에 붙는 표시: '제목 (일부 누락) _ 1 ~ 100.txt'
PARTIAL_MARK = "(일부 누락)"
create_merged_txt = None  # 외부 주입용

def Fs(f):
    return f

def set_base_data(data, void):
    global base_data
    base_data = data
    global create_merged_txt
    create_merged_txt = void
    SiteRegistry.set_base_data(data)

def parse_site_info(site):
    handler, clean_site = SiteRegistry.resolve(site)
    return clean_site, handler.site_name

def CheckTitle(site):
    handler, clean_site = SiteRegistry.resolve(site)
    title = Fs(handler.get_title(clean_site))
    title_ko = Translator(title, True)
    if not title_ko or title_ko == "error":
        # 번역(Papago)이 실패하면 고정 문구 "error" 대신 원제를 쓴다 (목록 키가 겹치지 않게)
        return clean_raw_title(title) if title else ""
    return title_ko

def CheckTitle_Raw(site):
    handler, clean_site = SiteRegistry.resolve(site)
    title = Fs(handler.get_title(clean_site))
    return clean_raw_title(title)

def Download(
    site,
    start,
    end,
    label,
    title,
    raw_title,
    act_massage="",
    cancel_event=None
):
    """cancel_event(threading.Event)가 켜지면 DownloadCancelled. 병합·기록은 하지 않는다
    (받은 화는 백업 폴더에 남아 다음에 다시 받을 때 웹 요청 없이 쓰인다)."""
    start = int(start)
    end = int(end)

    handler, clean_site = SiteRegistry.resolve(site)

    # 작업마다 새 임시 폴더를 쓴다: 지난번에 중단된 다운로드의 화 파일이 병합에 섞이지 않게 (리뷰 H1)
    safe_folder_name = re.sub(r'[\\/:*?"<>|.]', '_', clean_site)
    trs_path = tempfile.mkdtemp(prefix=f"temp_trs_{handler.site_name}_{safe_folder_name}_{start}_{end}_", dir=".")
    try:
        return _download_into(trs_path, handler, clean_site, site, start, end, label, title, raw_title, act_massage,
                              cancel_event)
    finally:
        _remove_temp_dir(trs_path)


def _remove_temp_dir(path, tries=3):
    """임시 폴더를 지운다. 중지 직후 늦게 끝난 화가 파일을 쓰는 중이면 지우기가 실패하므로 잠시 뒤 다시 시도한다."""
    for i in range(tries):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        time.sleep(0.3 * (i + 1))

def _download_into(trs_path, handler, clean_site, site, start, end, label, title, raw_title, act_massage,
                   cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled()
    result = handler.download(
        clean_site,
        start,
        end,
        trs_path,
        label,
        raw_title,
        act_massage,
        cancel_event=cancel_event
    )
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled()
    ok = result["ok"]
    failed = result["failed"]
    missing = result.get("missing", [])
    if not ok:
        raise DownloadError(_failure_message("받은 화가 하나도 없습니다.", failed + missing, result.get("errors")))
    book_title = Fs(result["title"])

    # 파일 이름에는 실제로 받은 범위를 쓴다. 중간에 빠진 화가 있으면 '(일부 누락)'을 붙인다.
    # (범위는 이름 끝에 있어야 번역·용어집 쪽이 읽을 수 있어서, 표시는 범위 앞 제목 쪽에 넣는다)
    lo, hi = ok[0], ok[-1]
    data = lo if lo == hi else f"{lo} ~ {hi}"
    holes = [n for n in failed if lo < n < hi]

    if load_data().get("origin_name", False):
        name_part = book_title
    else:
        name_part = title
    book_title = f"{name_part} | {data}"
    file_title = f"{name_part} {PARTIAL_MARK} | {data}" if holes else book_title

    clean_title = re.sub(r'[\\/:*?"<>|]', '_', file_title)

    outfolder = state.get("minedown_setting_src", "./out/")
    if not os.path.exists(outfolder):
        os.makedirs(outfolder, exist_ok=True)

    out_txt = f"{outfolder}/{clean_title}.txt"
    if not create_merged_txt(
        trs_path,
        out_txt,
        book_title
    ):
        raise DownloadError("병합할 화 파일이 없습니다.")

    # 회차 범위가 다른 파일도 같은 용어집을 쓰도록 작품 ID를 기록한다 (txt 내용은 그대로)
    try:
        from glossary.glossary_key import record_download
        record_download(
            out_txt, site, title or book_title.split("|")[0].strip(),
            fallback_key=f"work:{handler.site_name}:{clean_site}"
        )
    except Exception as e:
        print(f"작품 ID 기록 실패: {e}")

    return {
        "start": start,
        "end": end,
        "ok": ok,
        "failed": failed,
        "missing": missing,
        "errors": result.get("errors", {}),
        "last": contiguous_last(start, ok),   # start 부터 끊김 없이 받은 마지막 화
        "out_txt": out_txt,
    }

def _failure_message(head, failed, errors=None, limit=5):
    """실패한 화와 사유 몇 개를 사람이 읽을 문장으로."""
    lines = [head]
    if failed:
        lines.append(f"빠진 화: {format_episode_ranges(failed)}")
    for n, reason in sorted((errors or {}).items())[:limit]:
        lines.append(f"  {n}화: {reason}")
    if errors and len(errors) > limit:
        lines.append(f"  … 외 {len(errors) - limit}개")
    return "\n".join(lines)

def new_number(site, have=False):
    handler, clean_site = SiteRegistry.resolve(site)
    return Fs(handler.get_new_number(clean_site, have))

def new_status(site, check_completed=False):
    """(최신 화, 최신화 날짜, 완결 여부). 완결 여부는 True/False/None(모름).
    check_completed 가 False 면 완결 여부를 따로 조회하지 않는다 (None, 요청을 아낀다)."""
    handler, clean_site = SiteRegistry.resolve(site)
    res = Fs(handler.get_new_number(clean_site, True))
    num, when = res  # 실패(None)면 예외: 호출하는 쪽이 '오류'로 표시한다
    completed = None
    if check_completed:
        try:
            completed = handler.fetch_completed(clean_site)
        except Exception as e:
            print(f"완결 여부 확인 실패 ({site}): {e}")
    return num, when, completed

def number_average(site):
    handler, clean_site = SiteRegistry.resolve(site)
    new = Fs(handler.get_number_average(clean_site))
    if new is not None:
        return new
    else:
        return (None, None, None, None)
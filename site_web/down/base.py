from app_state import state

import contextvars
import os
import re
import threading
import time
import requests
from system.net_events import TracedSession

from system import events
from .storage import EpisodeStorage
from .media import MediaHandler
from .utils import prepare_title_path


class DownloadError(Exception):
    """다운로드 전체가 실패했다 (목차 실패, 받을 화 없음, 병합할 파일 없음 등)."""


class DownloadCancelled(DownloadError):
    """사용자가 다운로드를 중지했다."""

    def __init__(self, msg="다운로드를 중지했습니다."):
        super().__init__(msg)


def _cancelled(cancel_event):
    return cancel_event is not None and cancel_event.is_set()


class EpisodeHTTPError(Exception):
    def __init__(self, status, retry_after=None):
        super().__init__(f"HTTP status {status}")
        self.status = status
        self.retry_after = retry_after


def _retry_after_seconds(res, cap=120.0):
    """응답의 Retry-After(초 또는 HTTP 날짜)를 초로. 없거나 못 읽으면 None."""
    try:
        value = (getattr(res, "headers", None) or {}).get("Retry-After")
    except Exception:
        return None
    if not value:
        return None
    value = str(value).strip()
    try:
        return max(0.0, min(float(value), cap))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, min((when - datetime.now(timezone.utc)).total_seconds(), cap))
    except Exception:
        return None


def _record_error(progress_state, idx, reason):
    lock = progress_state.get("lock")
    errors = progress_state.setdefault("errors", {})
    if lock:
        with lock:
            errors[idx] = reason
    else:
        errors[idx] = reason


def contiguous_last(start, ok):
    """start 부터 끊김 없이 성공한 마지막 화. start 부터 실패면 start - 1."""
    done = set(ok)
    last = start - 1
    while last + 1 in done:
        last += 1
    return last


def format_episode_ranges(nums, limit=20):
    """[1,2,3,7,9,10] → '1~3, 7, 9~10'. 묶음이 limit 개를 넘으면 '외 N개'로 줄인다."""
    nums = sorted(set(int(n) for n in nums))
    groups = []
    for n in nums:
        if groups and n == groups[-1][1] + 1:
            groups[-1][1] = n
        else:
            groups.append([n, n])
    parts = [f"{a}" if a == b else f"{a}~{b}" for a, b in groups]
    if len(parts) > limit:
        return ", ".join(parts[:limit]) + f" 외 {len(parts) - limit}개 구간"
    return ", ".join(parts)


def strip_ruby_tags(text: str) -> str:
    if not text or "<ruby" not in text:
        return text
    def _repl(m):
        inner = m.group(1)
        inner = re.sub(r"<rp>.*?</rp>", "", inner, flags=re.DOTALL)
        inner = re.sub(r"<rt>.*?</rt>", "", inner, flags=re.DOTALL)
        inner = re.sub(r"</?rb>", "", inner)
        return inner
    return re.sub(r"<ruby>(.*?)</ruby>", _repl, text, flags=re.DOTALL)


def _format_ruby_tag(ruby_tag) -> str:
    rt_tags = ruby_tag.find_all("rt")
    if not rt_tags:
        return ruby_tag.get_text(strip=True)

    parts = []
    base_buf = []
    for child in list(ruby_tag.children):
        name = getattr(child, "name", None)
        if name == "rp":
            continue
        elif name == "rt":
            rt_text = child.get_text(strip=True)
            base_text = "".join(base_buf).strip()
            base_buf = []
            if base_text or rt_text:
                parts.append(f"<ruby>{base_text}<rp>(</rp><rt>{rt_text}</rt><rp>)</rp></ruby>")
        elif name is not None:
            # e.g. <rb>, <span>, etc.
            if child.find("rt"):
                # nested rt inside child
                parts.append(_format_ruby_tag(child))
            else:
                base_buf.append(child.get_text())
        else:
            base_buf.append(str(child))

    if base_buf:
        trailing = "".join(base_buf).strip()
        if trailing:
            parts.append(trailing)

    return "".join(parts) if parts else ruby_tag.get_text(strip=True)


class ContentParser:
    @staticmethod
    def parse(content_element, export_text=False, use_ruby=False):
        from bs4 import NavigableString
        ruby_map = {}
        ruby_idx = 0
        for ruby in content_element.find_all("ruby"):
            if ruby.find_parent("ruby"):
                continue
            formatted = _format_ruby_tag(ruby)
            token = f"__RUBY_TOKEN_{ruby_idx}__"
            ruby_idx += 1
            ruby_map[token] = formatted
            ruby.replace_with(NavigableString(token))

        p_tags = content_element.find_all("p")
        if not p_tags:
            p_tags = [content_element]

        body_paragraphs = []
        body_paragraphs_raw = []

        for p in p_tags:
            if export_text:
                for br in p.find_all(["br", "br/"]):
                    br.replace_with("\n")

            p_text = p.decode_contents()
            p_text = p_text.replace("<span>", "").replace("</span>", "")
            p_text = re.sub(r'<em class="emphasisDots">(.*?)</em>', r"**\1**", p_text)
            p_text = re.sub(r"<[^>]+>", "", p_text)
            p_text = p_text.lstrip(" \t").rstrip()

            p_clean = re.sub(r"《《(.+?)》》", r"\1", p_text)

            p_raw = p_clean
            p_body = p_clean
            if ruby_map:
                for token, formatted in ruby_map.items():
                    if token in p_clean:
                        p_raw = p_raw.replace(token, formatted)
                        p_body = p_body.replace(token, formatted if use_ruby else strip_ruby_tags(formatted))

            if p_text or (export_text and not p_text):
                body_paragraphs.append(p_body)

            if p_text or not p_text:
                body_paragraphs_raw.append(p_raw)

        body = "\n".join(body_paragraphs)
        body_raw = "\n".join(body_paragraphs_raw)
        return body, body_raw


class BaseSite:
    site_name = ""
    base_data = None  # 외부 주입용
    # get_new_number(have_make=True) 중에 알게 된 완결 여부: True(완결) / False(연재 중) / None(모름)
    completed = None

    def fetch_completed(self, novel_code: str, session=None):
        """완결 여부. 기본은 get_new_number 가 페이지에서 읽어 둔 값 (카쿠요무). 사이트별로 덮어쓴다."""
        return self.completed

    @classmethod
    def match(cls, site_str: str) -> bool:
        raise NotImplementedError

    @classmethod
    def parse_clean_code(cls, site_str: str) -> str:
        raise NotImplementedError

    def get_concurrency_limit(self) -> int:
        return self.base_data.CONCURRENCY_LIMIT if self.base_data else 2

    def get_delay(self) -> float:
        return self.base_data.DELAY if self.base_data else 0.3

    def create_session(self):
        session = TracedSession()
        headers = self.base_data.HEADERS if self.base_data else {}
        session.headers.update(headers)
        return session

    def get_title(self, novel_code: str) -> str:
        raise NotImplementedError

    def get_novel_info(self, novel_code: str, session):
        raise NotImplementedError

    def request_episode(self, ep: dict, session):
        return session.get(ep["url"], timeout=30)

    def parse_episode_content(self, html: str, ep: dict, current_idx: int):
        raise NotImplementedError

    # 재시도 정책 (테스트에서 바꿀 수 있게 클래스 속성으로 둔다)
    RETRY_BACKOFF_CAP = 60.0       # 한 번 기다리는 최대 시간(초)
    CANCEL_JOIN_SECONDS = 2.0      # 중지했을 때 화 스레드를 기다리는 최대 시간(초)
    RETRY_TOTAL_LIMIT = 180.0      # 한 화에 재시도로 쓰는 최대 시간(초)
    SERVER_BUSY_RETRIES = 6        # 429/503 은 일반 재시도와 따로 센다

    @staticmethod
    def _wait(seconds, cancel_event=None) -> bool:
        """seconds 동안 기다린다. 중간에 중지되면 바로 돌아와 True."""
        if cancel_event is None:
            time.sleep(seconds)
            return False
        remaining = seconds
        while remaining > 0:
            if cancel_event.is_set():
                return True
            step = min(0.2, remaining)
            time.sleep(step)
            remaining -= step
        return cancel_event.is_set()

    def _backoff(self, n: int) -> float:
        """n 번째 재시도 전 대기 시간: delay*10 에서 시작해 두 배씩, 상한 RETRY_BACKOFF_CAP."""
        base = max(self.get_delay() * 10, 1.0)
        return min(base * (2 ** max(0, n - 1)), self.RETRY_BACKOFF_CAP)

    def fetch_episode_common(
        self,
        title_path,
        sem,
        ep,
        current_idx,
        trs_path,
        label_callback,
        total_count,
        progress_state,
        act_massage="",
        max_retries=3,
        cancel_event=None
    ) -> bool:
        """한 화를 받는다. 성공하면 True, 재시도를 다 써도 실패하거나 중지되면 False.
        실패 사유는 progress_state["errors"][current_idx] 에 남긴다."""
        with sem:
            if _cancelled(cancel_event):
                _record_error(progress_state, current_idx, "중지됨")
                return False
            use_ruby = self.base_data.USE_RUBY if self.base_data else (state.get("minedown_setting_USE_RUBY", "False") == "True")
            if EpisodeStorage.read_backup(
                title_path, current_idx, trs_path, act_massage, total_count, progress_state, label_callback, print, use_ruby=use_ruby
            ):
                return True

            delay = self.get_delay()
            ep_name = ep.get("id", current_idx)
            deadline = time.monotonic() + self.RETRY_TOTAL_LIMIT
            attempt = 0        # 일반 오류 횟수
            busy = 0           # 429/503 횟수

            while True:
                session = self.create_session()
                try:
                    res = self.request_episode(ep, session)
                    if res.status_code != 200:
                        raise EpisodeHTTPError(res.status_code, _retry_after_seconds(res))

                    subtitle, content_element, page_url = self.parse_episode_content(res.text, ep, current_idx)
                    if not content_element:
                        raise Exception("본문 태그 없음")

                    outfolder = state.get("minedown_setting_src", "./out/")
                    has_downloaded_img = MediaHandler.process_images(
                        content_element,
                        page_url,
                        session,
                        outfolder,
                        is_r18=getattr(self, "is_r18", False),
                        req_func=getattr(self, "http_get", None),
                        printcall=print
                    )

                    export_text = self.base_data.EXPORT_TEXT if self.base_data else False
                    body, body_raw = ContentParser.parse(content_element, export_text, use_ruby=use_ruby)

                    if _cancelled(cancel_event):
                        # 중지 뒤에는 지워지는 임시 폴더에 쓰지 않는다
                        _record_error(progress_state, current_idx, "중지됨")
                        return False
                    EpisodeStorage.save_episode(title_path, trs_path, current_idx, subtitle, body, body_raw, act_massage)
                    EpisodeStorage.update_progress(progress_state, total_count, label_callback)

                    wait_time = delay * 5 if has_downloaded_img else delay
                    self._wait(wait_time, cancel_event)
                    return True

                except Exception as e:
                    if isinstance(e, EpisodeHTTPError) and e.status in (429, 503):
                        busy += 1
                        tries, limit = busy, self.SERVER_BUSY_RETRIES
                        wait = e.retry_after if e.retry_after is not None else self._backoff(busy)
                        wait = min(wait, self.RETRY_BACKOFF_CAP)
                    else:
                        attempt += 1
                        tries, limit = attempt, max_retries
                        wait = self._backoff(attempt)
                    print(f"{self.site_name} 에피소드 다운로드 오류 ({ep_name}) [시도 {tries}/{limit}]: {e}")

                    reason = None
                    if tries >= limit:
                        reason = f"{e} (재시도 {limit}회 초과)"
                    elif time.monotonic() + wait > deadline:
                        reason = f"{e} (재시도 시간 {int(self.RETRY_TOTAL_LIMIT)}초 초과)"
                    if reason:
                        print(f"{self.site_name} 에피소드 ({ep_name}) 다운로드 실패: {reason}")
                        _record_error(progress_state, current_idx, reason)
                        return False
                    if self._wait(wait, cancel_event):
                        _record_error(progress_state, current_idx, "중지됨")
                        return False
                finally:
                    session.close()

    def download(self, novel_code, start, end, trs_path, label, raw_title, act_massage="", cancel_event=None) -> dict:
        """작품 하나를 받는다 (이벤트 로그의 download.job 로 감싼다). 자세한 동작은 _download."""
        with events.job("download.job", work=events.ref("work", raw_title), site=self.site_name,
                        start=start, end=end, episodes=end - start + 1) as sp:
            result = self._download(novel_code, start, end, trs_path, label, raw_title, act_massage, cancel_event)
            try:
                sp.update(n_ok=len(result["ok"]), n_failed=len(result["failed"]), n_missing=len(result["missing"]))
            except Exception:
                pass
            return result

    def _download(
        self,
        novel_code: str,
        start: int,
        end: int,
        trs_path: str,
        label,
        raw_title: str,
        act_massage: str = "",
        cancel_event=None
    ) -> dict:
        """start~end 화를 받는다.

        목차를 못 가져오거나 받을 화가 하나도 없으면 DownloadError.
        그 밖에는 {"title", "ok": [화...], "failed": [화...], "missing": [화...], "errors": {화: 사유}} 를 돌려준다.
        missing 은 목차에 없는 화 (end 가 실제 화 수보다 큰 경우 — 화 삭제 등). 받다가 실패한 화(failed)와 따로 센다.
        cancel_event 가 켜지면 남은 화를 받지 않고 DownloadCancelled.
        """
        total_count = end - start + 1
        session = self.create_session()

        try:
            book_title, episodes = self.get_novel_info(novel_code, session)
        except Exception as e:
            print(f"{self.site_name} 목차 가져오기 오류: {e}")
            raise DownloadError(f"목차를 가져오지 못했습니다: {e}") from e
        finally:
            session.close()

        if _cancelled(cancel_event):
            raise DownloadCancelled()
        if not episodes:
            print(f"{self.site_name} 에피소드를 찾지 못했습니다.")
            raise DownloadError("목차에서 에피소드를 찾지 못했습니다. (사이트 차단 또는 주소 오류일 수 있습니다)")

        start_idx = max(0, start - 1)
        end_idx = min(len(episodes), end)
        target_episodes = episodes[start_idx:end_idx]
        if not target_episodes:
            raise DownloadError(f"받을 화가 없습니다. (요청 {start}~{end}화, 목차 {len(episodes)}화)")

        book_title, title_path = prepare_title_path(book_title, raw_title, self.base_data)

        sem = threading.Semaphore(self.get_concurrency_limit())
        progress_state = {"done": 0, "lock": threading.Lock(), "errors": {}}
        results = {}

        def label_callback(text):
            # 중지된 뒤 늦게 끝난 화가 다음 작품의 진행률을 덮어쓰지 않게 한다
            if not _cancelled(cancel_event):
                label.setText(text)

        def _run(ep, current_idx):
            ok = False
            try:
                ok = bool(self.fetch_episode_common(
                    title_path, sem, ep, current_idx, trs_path,
                    label_callback, total_count, progress_state, act_massage,
                    cancel_event=cancel_event
                ))
            except Exception as e:  # 예상 못 한 오류도 그 화의 실패로 남긴다
                _record_error(progress_state, current_idx, str(e))
            results[current_idx] = ok

        threads = []
        for idx, ep in enumerate(target_episodes):
            current_idx = idx + start
            # 화 스레드의 이벤트(net.req)에도 download.job id가 붙도록 컨텍스트를 복사해서 실행한다
            thread = threading.Thread(
                target=contextvars.copy_context().run, args=(_run, ep, current_idx), daemon=True)
            threads.append(thread)
            thread.start()

        for thread in threads:
            # 중지되면 요청 중인 화(최대 요청 타임아웃)를 기다리지 않고 바로 돌아간다 (daemon 스레드)
            while thread.is_alive() and not _cancelled(cancel_event):
                thread.join(0.2)
        if _cancelled(cancel_event):
            # 요청 중인 화는 기다리지 않지만, 막 저장하던 화는 잠깐 기다린다:
            # 임시 폴더를 지우는 동안 파일을 쓰면 폴더가 남는다
            deadline = time.monotonic() + self.CANCEL_JOIN_SECONDS
            for thread in threads:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                thread.join(left)
            raise DownloadCancelled()

        errors = dict(progress_state["errors"])
        missing = list(range(start + len(target_episodes), end + 1))  # 목차에 없는 화
        ok = sorted(n for n, v in results.items() if v)
        failed = sorted(n for n, v in results.items() if not v)
        return {"title": book_title or novel_code, "ok": ok, "failed": failed, "missing": missing, "errors": errors}

    def get_new_number(self, novel_code: str, have_make: bool = False):
        raise NotImplementedError

    def get_number_average(self, novel_code: str):
        raise NotImplementedError


class SiteRegistry:
    _sites = []
    base_data = None  # 외부 주입용

    @classmethod
    def register(cls, site_class):
        if site_class not in cls._sites:
            cls._sites.append(site_class)
        if cls.base_data is not None:
            site_class.base_data = cls.base_data
        return site_class

    @classmethod
    def set_base_data(cls, data):
        cls.base_data = data
        for site_class in cls._sites:
            site_class.base_data = data

    @classmethod
    def resolve(cls, site_str: str):
        clean_str = str(site_str).strip()
        for site_class in cls._sites:
            if site_class.match(clean_str):
                clean_code = site_class.parse_clean_code(clean_str)
                return site_class(), clean_code

        for site_class in cls._sites:
            if site_class.site_name == "syosetu":
                clean_code = site_class.parse_clean_code(clean_str)
                return site_class(), clean_code

        clean_code = clean_str.strip("/").split("/")[-1]
        instance = cls._sites[-1]() if cls._sites else BaseSite()
        return instance, clean_code

    @classmethod
    def get_sites(cls):
        return list(cls._sites)


def register_site(cls):
    return SiteRegistry.register(cls)
"""사이트 HTTP 요청마다 net.req span을 남기는 requests.Session.

다운로드·검색·추천이 쓰는 세션(requests.Session() 자리)을 TracedSession으로 바꿔 두면 모든 요청이 한 곳에서 기록된다.
이벤트 로그가 꺼져 있으면(테스트, 도구) 그냥 requests.Session 이다. 로깅 실패가 요청을 깨뜨리지 않는다.

net.req.end 필드: site, kind, status, bytes, retries(어댑터 재시도 횟수), blocked(차단 의심 사유).
URL은 쿼리(토큰 등)가 섞일 수 있어 남기지 않는다.
"""
import re
from urllib.parse import urlsplit

import requests

from system import events

_IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
_NARO_EP = re.compile(r"^/n[0-9a-z]+/\d+/?$", re.I)
_HAMELN_EP = re.compile(r"^/novel/\d+/\d+\.html$", re.I)
_BLOCK_WORDS = (b"captcha", b"just a moment", b"cf-chl", b"cf_chl", b"attention required")


def classify_site(host: str) -> str:
    host = (host or "").lower()
    if "kakuyomu" in host:
        return "kakuyomu"
    if "syosetu.org" in host:
        return "hameln"
    if "syosetu.com" in host:
        return "narou"
    return host or "unknown"


def classify_kind(url: str) -> str:
    try:
        parts = urlsplit(url)
    except Exception:
        return "index"
    path = parts.path.lower()
    if path.endswith(_IMAGE_EXT):
        return "image"
    if "novelapi" in path or "search" in path:
        return "search"
    if "/episodes/" in path or _NARO_EP.match(path) or _HAMELN_EP.match(path):
        return "episode"
    if "/novelview/" in path or "/api/" in path:
        return "detail"
    return "index"


def _blocked_reason(res):
    status = res.status_code
    if status == 429:
        return "429"
    if status == 403:
        return "403"
    try:
        if res.headers.get("cf-mitigated"):
            return "cf-mitigated"
        if status in (503, 200):
            head = (res.content or b"")[:4000].lower()
            for word in _BLOCK_WORDS:
                if word in head:
                    return word.decode()
    except Exception:
        pass
    return None


def _end_fields(res) -> dict:
    out = {"status": res.status_code}
    try:
        out["bytes"] = len(res.content)
    except Exception:
        pass
    try:
        hist = getattr(getattr(res.raw, "retries", None), "history", None)
        if hist:
            out["retries"] = len(hist)
    except Exception:
        pass
    out["blocked"] = _blocked_reason(res)
    return out


class TracedSession(requests.Session):
    def request(self, method, url, *args, **kwargs):
        if not events.enabled():
            return super().request(method, url, *args, **kwargs)
        try:
            site = classify_site(urlsplit(str(url)).hostname)
            kind = classify_kind(str(url))
        except Exception:
            site, kind = "unknown", "index"
        with events.span("net.req", site=site, kind=kind, method=str(method).upper()) as sp:
            sp.update(site=site, kind=kind)   # end 줄만 봐도 어느 사이트인지 알도록
            res = super().request(method, url, *args, **kwargs)
            try:
                sp.update(_end_fields(res))
            except Exception:
                pass
            return res

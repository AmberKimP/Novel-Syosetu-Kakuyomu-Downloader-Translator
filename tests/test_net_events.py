"""사이트 HTTP 요청·다운로드 작업·검색 결과 이벤트 (실제 네트워크 없음)."""
import glob
import json
import os
import threading

import pytest
import requests

from system import events
from system.net_events import TracedSession, classify_kind, classify_site


@pytest.fixture
def ev(tmp_path):
    events.close_log()
    events.open_log(str(tmp_path), app="test")
    path = glob.glob(os.path.join(str(tmp_path), "events_*.jsonl"))[0]

    def read():
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    yield read
    events.close_log()


class _Resp:
    def __init__(self, status=200, body=b"hello", headers=None):
        self.status_code = status
        self.content = body
        self.headers = headers or {}
        self.raw = None


def _patch_send(monkeypatch, resp=None, exc=None):
    def fake(self, method, url, *a, **kw):
        if exc:
            raise exc
        return resp
    monkeypatch.setattr(requests.Session, "request", fake)


def test_classify():
    assert classify_site("ncode.syosetu.com") == "narou"
    assert classify_site("h.syosetu.org") == "hameln"
    assert classify_site("kakuyomu.jp") == "kakuyomu"
    assert classify_kind("https://api.syosetu.com/novelapi/api/?word=x") == "search"
    assert classify_kind("https://kakuyomu.jp/works/1/episodes/2") == "episode"
    assert classify_kind("https://ncode.syosetu.com/n1234a/5/") == "episode"
    assert classify_kind("https://ncode.syosetu.com/n1234a/") == "index"
    assert classify_kind("https://x.com/a/b.png") == "image"


def test_net_req_span_ok(ev, monkeypatch):
    _patch_send(monkeypatch, _Resp(200, b"abcd"))
    TracedSession().get("https://ncode.syosetu.com/n1234a/3/?token=SECRET")
    recs = ev()
    end = [r for r in recs if r["evt"] == "net.req.end"][0]
    assert end["site"] == "narou" and end["kind"] == "episode"
    assert end["status"] == 200 and end["bytes"] == 4 and end["ok"] is True
    assert "blocked" not in end
    assert "SECRET" not in json.dumps(recs)


@pytest.mark.parametrize("status,body,reason", [
    (403, b"x", "403"), (429, b"x", "429"), (503, b"Just a moment...", "just a moment"),
    (200, b"<div class='g-recaptcha'>captcha</div>", "captcha"),
])
def test_net_req_blocked(ev, monkeypatch, status, body, reason):
    _patch_send(monkeypatch, _Resp(status, body))
    TracedSession().get("https://kakuyomu.jp/works/1")
    end = [r for r in ev() if r["evt"] == "net.req.end"][0]
    assert end["status"] == status and end["blocked"] == reason


def test_net_req_exception_propagates_and_logs(ev, monkeypatch):
    _patch_send(monkeypatch, exc=requests.ConnectionError("boom"))
    with pytest.raises(requests.ConnectionError):
        TracedSession().get("https://syosetu.org/novel/1/")
    end = [r for r in ev() if r["evt"] == "net.req.end"][0]
    assert end["ok"] is False and end["site"] == "hameln" and end["err"] == "ConnectionError"


def test_disabled_is_plain(tmp_path, monkeypatch):
    events.close_log()
    _patch_send(monkeypatch, _Resp())
    assert TracedSession().get("https://kakuyomu.jp/").status_code == 200


def test_search_result_event(ev):
    from recommend.suggestion.executor import SearchExecutor

    class Site:
        @staticmethod
        def fetch_search_results(params):
            return {"items": [{"url": "a"}, {"url": "b"}]}

    SearchExecutor().run_search_with_retry("hameln", Site, {"query": "abcde", "page": 2})
    r = [x for x in ev() if x["evt"] == "search.result"][0]
    assert r["site"] == "hameln" and r["n"] == 2 and r["qlen"] == 5 and r["page"] == 2


def test_download_job_and_thread_context(ev, monkeypatch):
    from site_web.down.base import BaseSite
    import site_web.down.base as base

    class FakeSite(BaseSite):
        site_name = "fake"

        def create_session(self):
            return TracedSession()

        def get_novel_info(self, code, session):
            return "T", [{"url": f"https://kakuyomu.jp/works/1/episodes/{i}"} for i in range(2)]

    def fake_fetch(self, title_path, sem, ep, idx, *a, **kw):
        TracedSession().get(ep["url"])
        return idx == 1

    monkeypatch.setattr(base, "prepare_title_path", lambda t, r, d: ("T", "/tmp/x"))
    monkeypatch.setattr(FakeSite, "fetch_episode_common", fake_fetch)
    _patch_send(monkeypatch, _Resp())
    res = FakeSite().download("1", 1, 2, "trs", None, "작품")
    assert res["ok"] == [1] and res["failed"] == [2]
    recs = ev()
    job_end = [r for r in recs if r["evt"] == "download.job.end"][0]
    assert job_end["n_ok"] == 1 and job_end["n_failed"] == 1
    job_start = [r for r in recs if r["evt"] == "download.job.start"][0]
    assert job_start["work"].startswith("w") and job_start["site"] == "fake" and job_start["episodes"] == 2
    reqs = [r for r in recs if r["evt"].startswith("net.req") and r["evt"].endswith(".end")]
    assert len(reqs) == 2  # 화 2
    # 화 스레드의 요청에도 job id가 붙는다
    assert all(r.get("job") for r in reqs)

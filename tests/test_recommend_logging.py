"""60 창(AI 추천): 진행 기록이 앱 로그에 남는지, AI 실패가 '후보작 없음'이 아니라 실패로 끝나는지."""
import logging

import recommend.suggestion.ai_client as ai_client_mod
from recommend.suggestion.ai_client import SuggestionAIClient
from recommend.suggestion.recommender import NovelRecommender


class _Busy503Route:
    def __init__(self):
        self.calls = 0

    def send_text_sync(self, prompt, setting=None):
        self.calls += 1
        raise RuntimeError("503 UNAVAILABLE This model is currently experiencing high demand.")

    def is_rate_limit_error(self, e):
        return False

    def is_connection_error(self, e):
        return False

    def refresh_client(self, key):
        pass

    def extract_retry_delay(self, e):
        return 1.0


def _client(route):
    return SuggestionAIClient(api_key="k", model="gemini-3.5-flash-lite", ai_target=0, ai_route=route)


def test_503_backs_off_longer_and_is_logged(monkeypatch, caplog):
    waits = []
    monkeypatch.setattr(ai_client_mod, "sleep_with_cancel", lambda sec, check=None: waits.append(sec))
    route = _Busy503Route()
    with caplog.at_level(logging.INFO, logger="app.recommend"):
        assert _client(route).generate("p") == ""
    assert route.calls == 5
    assert waits == [5.0, 10.0, 20.0, 40.0]
    msgs = [r.getMessage() for r in caplog.records if r.name == "app.recommend"]
    assert any("일시 오류" in m and "503" in m for m in msgs)
    assert any("AI 호출 실패" in m for m in msgs)
    # 재시도를 다 쓴 503은 이미 분류된 오류: 트레이스백 없이 지문(fp)만 한 줄로 남긴다
    fail = [r for r in caplog.records if "AI 호출 실패" in r.getMessage()][0]
    assert not fail.exc_info and "fp=" in fail.getMessage()


def _recommender(monkeypatch, screen_log):
    rec = NovelRecommender(
        api_key="k", model="gemini-3.5-flash-lite", ai_target=0, ai_route=_Busy503Route(),
        user_data={"list": {"작품": {"src": "https://kakuyomu.jp/works/1"}}}, log=screen_log,
    )
    monkeypatch.setattr(rec.executor, "get_description", lambda *a, **k: ("줄거리", []))
    return rec


def test_ai_failure_returns_error_not_empty_result(monkeypatch, caplog):
    screen = []
    rec = _recommender(monkeypatch, lambda t, x: screen.append((t, x)))

    def failed_search(**kwargs):
        rec.ai.last_error = "503"
        return [], [], {}, {}, []

    monkeypatch.setattr(rec.agent, "run_search_loop", failed_search)
    with caplog.at_level(logging.INFO, logger="app.recommend"):
        result = rec.run_recommendation(top_k=3)
    assert "503" in result.get("error", "")
    assert result["recommended_works"] == []
    msgs = [r.getMessage() for r in caplog.records if r.name == "app.recommend"]
    assert any(m.startswith("추천 시작") for m in msgs)
    assert any("추천 실패" in m for m in msgs)
    # 화면 로그 콜백도 그대로 불린다
    assert screen


def test_screen_log_is_also_written_to_file_without_html(monkeypatch, caplog):
    screen = []
    rec = _recommender(monkeypatch, lambda t, x: screen.append((t, x)))
    with caplog.at_level(logging.INFO, logger="app.recommend"):
        rec.log("ai", "<b>[생각]</b>\n둘째 줄")
    assert screen == [("ai", "<b>[생각]</b>\n둘째 줄")]
    assert "[ai] [생각] 둘째 줄" in [r.getMessage() for r in caplog.records]

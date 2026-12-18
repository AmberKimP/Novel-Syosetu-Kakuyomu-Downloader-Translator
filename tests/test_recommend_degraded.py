"""60 창(AI 추천): AI 응답 없이 기본값으로 넘어간 단계를 알리고, 검색 전략 실패 한 번으로 검색이 끝나지 않게 한다."""
import recommend.suggestion.agent as agent_mod
from recommend.suggestion.recommender import NovelRecommender, _note_degraded


def _recommender():
    return NovelRecommender(api_key="k", model="gemini-3.5-flash-lite", ai_target=0, ai_route=object())


def _items(page, n=3):
    return [{"title": f"p{page}-{i}", "url": f"https://kakuyomu.jp/works/{page}{i:02d}", "story": f"줄거리 {page}-{i}"}
            for i in range(n)]


def _run_loop(monkeypatch, plans, top_k=5, per_page=3):
    rec = _recommender()
    agent = rec.agent
    pages = []
    plans = list(plans)

    monkeypatch.setattr(agent_mod, "site_delay_all", lambda *a, **k: None)
    monkeypatch.setattr(agent, "analyze_user_context", lambda h, p: ([], {}, {"ai": {}, "user_list": {}}))

    def decide(**kw):
        plan = plans.pop(0)
        if plan.get("_failed"):
            agent.ai.mark_degraded("검색 전략")
        return plan

    monkeypatch.setattr(agent, "decide_searches", decide)

    def search(site, site_cls, params, max_attempts=5):
        pages.append(params.get("page"))
        return {"items": _items(params.get("page") or 1, per_page)}

    monkeypatch.setattr(agent.executor, "run_search_with_retry", search)
    monkeypatch.setattr(agent, "triage_candidates", lambda items, *a: {i: {"status": "통과", "score": 70} for i in range(len(items))})
    monkeypatch.setattr(agent.executor, "enrich_description", lambda site, cls, it: it.get("story", ""))

    cands, *_ = agent.run_search_loop(history_items=[], read_urls=set(), user_custom_prompt="", top_k=top_k)
    return rec, cands, pages


FAILED = {"ai_thought": "x", "decision": "FINISH", "actions": [], "_failed": True}
FIRST = {"ai_thought": "찾기", "decision": "CONTINUE", "actions": [{"site": "kakuyomu", "query": "q", "page": 1}]}


def test_strategy_failure_continues_with_next_page_when_few_candidates(monkeypatch):
    rec, cands, pages = _run_loop(monkeypatch, [FIRST, FAILED, FAILED, FAILED])
    # 1쪽 결과 뒤 전략 실패 → 같은 검색 2쪽, 3쪽까지 (최대 2번) 이어서 찾고 끝낸다
    assert pages == [1, 2, 3]
    assert len(cands) == 9
    assert rec.ai.degraded_steps == ["검색 전략"]


def test_strategy_failure_finishes_when_enough_candidates(monkeypatch):
    rec, cands, pages = _run_loop(monkeypatch, [FIRST, FAILED], top_k=5, per_page=12)
    assert pages == [1]   # 후보 12작품 >= max(상위 수 x 2, 10): 더 찾지 않고 정리
    assert len(cands) == 12


def test_note_degraded_prefixes_curator_note():
    r = _note_degraded({"curator_note": "총평", "recommended_works": [{}]}, ["취향 분석", "최종 순위"])
    assert r["degraded_steps"] == ["취향 분석", "최종 순위"]
    assert r["curator_note"].startswith("※") and "취향 분석, 최종 순위" in r["curator_note"]
    assert r["curator_note"].endswith("총평")
    clean = _note_degraded({"curator_note": "총평", "recommended_works": [{}]}, [])
    assert clean["curator_note"] == "총평" and clean["degraded_steps"] == []


def test_mark_degraded_logs_once_to_screen():
    screen = []
    rec = NovelRecommender(api_key="k", model="gemini-3.5-flash-lite", ai_target=0, ai_route=object(),
                           log=lambda t, x: screen.append(x))
    rec.ai.last_error = "503"
    rec.ai.mark_degraded("1차 거르기")
    rec.ai.mark_degraded("1차 거르기")
    assert rec.ai.degraded_steps == ["1차 거르기"]
    assert len([s for s in screen if "1차 거르기" in s]) == 1 and '"503"' in screen[0]

"""60 창(AI 추천) '더 보기': 앞선 추천에서 남은 후보 중 다음 순위 작품을 고르고 같은 탭에 이어 붙인다."""
from PySide6.QtWidgets import QWidget
from PySide6.QtWidgets import QApplication

import recommend.suggestion.recommender as rec_mod
from recommend.suggestion.recommender import NovelRecommender, _without_shown
from recommend.suggestion.utils import normalize_url
from recommend.recommend.workspace_panel import RecommendSessionTab
from recommend.recommend import card as cd

_app = QApplication.instance() or QApplication([])


def _cand(n, score):
    return {"title": f"작품{n}", "url": f"https://kakuyomu.jp/works/{n}", "triage_score": score, "site_type": "kakuyomu"}


def _recommender():
    return NovelRecommender(api_key="k", model="gemini-3.5-flash-lite", ai_target=0, ai_route=object())


def test_without_shown_drops_shown_and_sorts_by_score():
    cands = [_cand(1, 50), _cand(2, 90), _cand(3, 70)]
    rest = _without_shown(cands, [{"url": "https://kakuyomu.jp/works/2"}])
    assert [c["title"] for c in rest] == ["작품3", "작품1"]


def test_run_more_ranks_only_remaining_and_updates_pool(monkeypatch):
    rec = _recommender()
    seen = {}

    def fake_rank(**kw):
        seen["candidates"] = [c["title"] for c in kw["candidates"]]
        seen["top_k"] = kw["top_k"]
        picked = kw["candidates"][0]
        return {"curator_note": "총평", "recommended_works": [{"url": picked["url"], "title_ja": picked["title"]}]}

    monkeypatch.setattr(rec.ranker, "rerank_and_synthesize", fake_rank)
    # 기다리는 동안 제외한 작품(작품4)은 후보에서 빠진다
    monkeypatch.setattr(rec_mod, "_load_excluded", lambda: ({normalize_url("https://kakuyomu.jp/works/4")}, set(), []))
    ctx = {"remaining": [_cand(3, 80), _cand(4, 75), _cand(5, 60)], "user_profile": {}}

    result = rec.run_more(ctx, top_k=2)

    assert seen == {"candidates": ["작품3", "작품5"], "top_k": 2}
    assert [w["title_ja"] for w in result["recommended_works"]] == ["작품3"]
    assert [c["title"] for c in result["more_context"]["remaining"]] == ["작품5"]
    assert ctx["remaining"][0]["title"] == "작품3"   # 원래 문맥은 건드리지 않는다


def test_run_more_with_no_candidates_skips_ai(monkeypatch):
    rec = _recommender()
    monkeypatch.setattr(rec.ranker, "rerank_and_synthesize", lambda **kw: (_ for _ in ()).throw(AssertionError("AI 호출 안 함")))
    monkeypatch.setattr(rec_mod, "_load_excluded", lambda: (set(), set(), []))
    result = rec.run_more({"remaining": []}, top_k=3)
    assert result["recommended_works"] == [] and result["more_context"]["remaining"] == []


class _Dialog(QWidget):
    def on_work_excluded(self, *a):
        pass


def _work(n):
    return {"title_ja": "", "url": f"https://kakuyomu.jp/works/{n}", "match_score": 80}


def test_session_tab_more_button_and_append_continues_order():
    dlg = _Dialog()
    tab = RecommendSessionTab(
        session_number=1, works=[_work(1), _work(2)], curator_note="", parent_dialog=dlg,
        more_context={"remaining": [_cand(3, 1), _cand(4, 1), _cand(5, 1)]}, run_settings={"top_k": 2},
    )
    assert tab.more_btn.isEnabled()
    assert "다음 2작품" in tab.more_btn.text() and "3위~" in tab.more_btn.text()

    counts = []
    tab.count_changed.connect(lambda _t, c: counts.append(c))
    tab.append_works([_work(3), _work(4)], "추가 총평", {"remaining": [_cand(5, 1)]})

    cards = tab.findChildren(cd.RecommendedWorkCard)
    assert sorted(c.order_number for c in cards) == [1, 2, 3, 4]
    assert counts[-1] == 4
    assert "다음 1작품" in tab.more_btn.text() and "5위~" in tab.more_btn.text()
    # 더 보기 버튼은 늘 카드들 아래에 있다
    layout = tab.cards_layout
    last_card_idx = max(layout.indexOf(c) for c in cards)
    assert layout.indexOf(tab.more_btn) > last_card_idx

    tab.append_works([], "", {"remaining": []})
    assert not tab.more_btn.isEnabled()


def test_session_tab_without_context_hides_more_button():
    tab = RecommendSessionTab(session_number=1, works=[_work(1)], curator_note="", parent_dialog=_Dialog())
    assert tab.more_btn.isHidden()

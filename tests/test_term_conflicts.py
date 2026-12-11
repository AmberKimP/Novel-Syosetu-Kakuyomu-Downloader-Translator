"""번역 중 새 용어 충돌: 같은 원어를 다른 이름으로 보고하면 옳은 쪽을 골라 틀린 청크를 다시 번역한다."""
import asyncio
import types

import pytest

from trans.trans_ai import config, new_terms, term_conflicts, pipeline

SRC1 = "勇者アルベルトは剣を抜いた。\n"
SRC2 = "アルベルトは笑った。\n"


@pytest.fixture
def col(monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "load_data", lambda: {"dictionary": dict(saved)})
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d.get("dictionary", {})))
    monkeypatch.setattr(config, "AUTO_NEW_TERMS", True)
    c = new_terms.NewTermCollector("작품", dicts={"魔王": "마왕"})
    return c


def _judge(answer, calls=None):
    async def j(src, existing, proposed, ctx):
        if calls is not None:
            calls.append((src, existing, proposed, ctx))
        return answer
    return j


def test_collector_records_conflict_only_for_known_term(col):
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트"), ("魔王", "마오")], SRC1 + "魔王\n", chunk_key=2)
    assert col.current("アルベルト") == "알베르트"           # 먼저 들어온 이름이 용어집에
    assert col.pop_conflicts(2) == [("アルベルト", "알베르트", "알버트"), ("魔王", "마왕", "마오")]
    assert col.pop_conflicts(2) == [] and col.pop_conflicts(1) == []
    assert col.is_base("魔王") and not col.is_base("アルベルト")


def test_later_wrong_name_retranslates_that_chunk(col):
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)
    redo, replaced = asyncio.run(term_conflicts.resolve(col, 2, "알버트는 웃었다.", SRC2, _judge("existing")))
    assert redo and replaced == [] and col.current("アルベルト") == "알베르트"


def test_later_right_name_fixes_glossary_and_earlier_chunks(col):
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)
    calls = []
    redo, replaced = asyncio.run(term_conflicts.resolve(col, 2, "알버트는 웃었다.", SRC2, _judge("proposed", calls)))
    assert not redo and replaced == [("アルベルト", "알베르트", "알버트")]
    assert col.current("アルベルト") == "알버트" and calls[0][3] == ["アルベルトは笑った。"]
    assert term_conflicts.needs_fix(SRC1, "용사 알베르트는 검을 뽑았다.", replaced)
    assert not term_conflicts.needs_fix(SRC1, "용사 알버트는 검을 뽑았다.", replaced)


def test_user_glossary_always_wins_without_asking(col):
    col.offer([("魔王", "마오")], "魔王が来た。\n", chunk_key=3)
    calls = []
    redo, replaced = asyncio.run(term_conflicts.resolve(col, 3, "마오가 왔다.", "魔王が来た。\n", _judge("proposed", calls)))
    assert redo and replaced == [] and calls == [] and col.current("魔王") == "마왕"


def test_judge_failure_keeps_first(col):
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)
    redo, _ = asyncio.run(term_conflicts.resolve(col, 2, "알버트는 웃었다.", SRC2, _judge(None)))
    assert redo and col.current("アルベルト") == "알베르트"


def test_parse_choice():
    assert term_conflicts.parse_choice(" b ") == "B"
    assert term_conflicts.parse_choice("정답: A") == "A"
    assert term_conflicts.parse_choice("B입니다") == "B"
    assert term_conflicts.parse_choice("모르겠음") is None


def test_settle_retranslates_this_and_earlier_chunks(col, monkeypatch):
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)

    async def judge(*a, **k):
        return "proposed"
    monkeypatch.setattr(term_conflicts, "ai_judge", judge)
    it1 = types.SimpleNamespace(idx=1, source_text=SRC1, orig_text=SRC1)
    it2 = types.SimpleNamespace(idx=2, source_text=SRC2, orig_text=SRC2)
    redone, saved = [], {}

    async def again(it):
        redone.append(it.idx)
        return f"{col.current('アルベルト')} 다시 번역"

    async def save(p, it, text):
        saved[p] = text
    worker = types.SimpleNamespace(model_name="m", ai_target=0)
    out = asyncio.run(pipeline._settle_term_conflicts(
        col, 2, it2, "알버트는 웃었다.", worker, "s", again,
        lambda: [(0, it1, 1, "용사 알베르트는 검을 뽑았다.")], save, None, None, None))
    assert out == "알버트는 웃었다."          # 이 청크는 맞는 이름: 그대로
    assert redone == [1] and saved == {0: "알버트 다시 번역"}


def test_contains_name_ignores_longer_names_and_prefixed_words():
    assert term_conflicts.contains_name("레온은 웃었다.", "레온")
    assert not term_conflicts.contains_name("레온하르트는 웃었다.", "레온", {"레온하르트"})
    assert not term_conflicts.contains_name("카레온이 왔다.", "레온")
    assert term_conflicts.contains_name("레온하르트와 레온이 왔다.", "레온", {"레온하르트"})


def test_replace_during_persist_keeps_new_name_in_saved_glossary(col, monkeypatch):
    saved = {}
    monkeypatch.setattr(config, "load_data", lambda: {"dictionary": {k: dict(v) for k, v in saved.items()}})
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d.get("dictionary", {})))
    monkeypatch.setattr(col, "_schedule_persist", lambda: None)
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    real_merge = new_terms.merge_terms_into_saved_glossary

    def merge_while_replaced(title, terms):
        # persist가 _unsaved를 비운 뒤, 파일에 쓰기 전에 다른 청크가 이름을 바꾼다
        assert col.replace("アルベルト", "알베르트", "알버트")
        return real_merge(title, terms)
    monkeypatch.setattr(new_terms, "merge_terms_into_saved_glossary", merge_while_replaced)
    col.persist()
    monkeypatch.setattr(new_terms, "merge_terms_into_saved_glossary", real_merge)
    col.persist()
    assert saved["작품"]["アルベルト"] == "알버트"


def test_replace_does_not_touch_user_edit_in_saved_glossary(col, monkeypatch):
    saved = {"작품": {"アルベルト": "사용자이름"}}
    monkeypatch.setattr(config, "load_data", lambda: {"dictionary": {k: dict(v) for k, v in saved.items()}})
    monkeypatch.setattr(config, "save_data", lambda d: saved.update(d.get("dictionary", {})))
    monkeypatch.setattr(col, "_schedule_persist", lambda: None)
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.replace("アルベルト", "알베르트", "알버트")
    col.persist()
    assert saved["작품"]["アルベルト"] == "사용자이름"


def _settle(col, key, item, text, again, done, save, check=None):
    worker = types.SimpleNamespace(model_name="m", ai_target=0)
    return pipeline._settle_term_conflicts(col, key, item, text, worker, "s", again, done, save, None, check, None)


def test_chunk_still_translating_during_replace_fixes_itself(col, monkeypatch):
    """옛 이름으로 번역하던 청크(용어집이 바뀔 때 아직 번역 중)는 끝날 때 스스로 다시 번역한다."""
    monkeypatch.setattr(col, "_schedule_persist", lambda: None)
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.replace("アルベルト", "알베르트", "알버트")   # 청크 3이 번역 중일 때 다른 청크가 고쳤다
    it3 = types.SimpleNamespace(idx=3, source_text=SRC2, orig_text=SRC2)
    redone = []

    async def again(it):
        redone.append(it.idx)
        return "알버트는 웃었다."

    async def save(*a):
        raise AssertionError
    out = asyncio.run(_settle(col, 3, it3, "알베르트는 웃었다.", again, lambda: [], save))
    assert redone == [3] and out == "알버트는 웃었다."


def test_same_chunk_not_retranslated_twice_at_once(col, monkeypatch):
    monkeypatch.setattr(col, "_schedule_persist", lambda: None)
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)
    async def judge(*a, **k):
        return "proposed"
    monkeypatch.setattr(term_conflicts, "ai_judge", judge)
    it1 = types.SimpleNamespace(idx=1, source_text=SRC1, orig_text=SRC1)
    it2 = types.SimpleNamespace(idx=2, source_text=SRC2, orig_text=SRC2)
    assert col.claim_retranslate(1)   # 다른 청크가 이미 청크 1을 다시 번역하고 있다
    redone = []

    async def again(it):
        redone.append(it.idx)
        return "x"

    async def save(*a):
        pass
    asyncio.run(_settle(col, 2, it2, "알버트는 웃었다.", again,
                        lambda: [(0, it1, 1, "용사 알베르트는 검을 뽑았다.")], save))
    assert redone == []
    col.release_retranslate(1)
    assert col.claim_retranslate(1)


def test_stop_skips_judge_and_retranslation(col):
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)
    calls = []
    redo, replaced = asyncio.run(term_conflicts.resolve(
        col, 2, "알버트는 웃었다.", SRC2, _judge("proposed", calls), stopped=lambda: True))
    assert calls == [] and not redo and replaced == []


def test_ai_judge_uses_rate_limiter_and_slot(monkeypatch):
    import glossary.glossary_text as gt
    events = []

    class Route:
        async def send_text(self, message, setting):
            assert setting["no_batch"] is True
            events.append("send")
            return types.SimpleNamespace(text="B입니다")

    class Limiter:
        async def wait(self):
            events.append("wait")

    class Slot:
        async def __aenter__(self):
            events.append("slot")

        async def __aexit__(self, *a):
            events.append("free")
    monkeypatch.setattr(gt, "_get_route", lambda m, t: (Route(), t, m))
    monkeypatch.setattr(gt, "_target_api_key", lambda t: "k")
    out = asyncio.run(term_conflicts.ai_judge("ア", "a", "b", [], "m", 0, rate_limiter=Limiter(), semaphore=Slot()))
    assert out == "proposed" and events == ["slot", "wait", "send", "free"]
    events.clear()
    assert asyncio.run(term_conflicts.ai_judge("ア", "a", "b", [], "m", 0, stopped=lambda: True)) is None
    assert events == []


def test_parse_choice_both_letters_is_undecided():
    assert term_conflicts.parse_choice("A보다 B가 맞습니다") is None


def test_replace_during_retranslation_translates_once_more(col, monkeypatch):
    monkeypatch.setattr(col, "_schedule_persist", lambda: None)
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.offer([("アルベルト", "알버트")], SRC2, chunk_key=2)

    async def judge(*a, **k):
        return "existing"
    monkeypatch.setattr(term_conflicts, "ai_judge", judge)
    it2 = types.SimpleNamespace(idx=2, source_text=SRC2, orig_text=SRC2)
    outs = []

    async def again(it):
        name = col.current("アルベルト")
        if not outs:   # 첫 다시 번역 도중 다른 청크가 이름을 고쳤다
            col.replace("アルベルト", "알베르트", "앨버트")
        outs.append(name)
        return f"{name}는 웃었다."

    async def save(*a):
        pass
    out = asyncio.run(_settle(col, 2, it2, "알버트는 웃었다.", again, lambda: [], save))
    assert outs == ["알베르트", "앨버트"] and out == "앨버트는 웃었다."


def test_name_changed_back_does_not_retranslate_correct_chunks(col, monkeypatch):
    monkeypatch.setattr(col, "_schedule_persist", lambda: None)
    col.offer([("アルベルト", "알베르트")], SRC1, chunk_key=1)
    col.replace("アルベルト", "알베르트", "알버트")
    col.replace("アルベルト", "알버트", "알베르트")   # 다시 원래 이름으로
    it3 = types.SimpleNamespace(idx=3, source_text=SRC2, orig_text=SRC2)

    async def again(it):
        raise AssertionError("다시 번역하면 안 됨")
    out = asyncio.run(_settle(col, 3, it3, "알베르트는 웃었다.", again, lambda: [], None))
    assert out == "알베르트는 웃었다."

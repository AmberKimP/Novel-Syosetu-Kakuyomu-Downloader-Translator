"""겹치는 용어(풀네임·성·이름)를 전달하는 순서와 번역이 어긋난 용어 알림."""
import itertools

from trans.prom import GLOSSARY_CONTEXT, GLOSSARY_CONTEXT_MINI
from trans.trans_ai import pipeline
from trans.trans_ai_utils import build_dynamic_glossary

NAMES = {"佐藤": "사토", "和真": "카즈마", "佐藤和真": "사토 카즈마"}
TEXT = "佐藤和真は歩いた。佐藤は笑った。和真は泣いた。"


def test_full_name_comes_first_in_any_registration_order():
    for items in itertools.permutations(NAMES.items()):
        lines = build_dynamic_glossary(TEXT, dict(items)).splitlines()
        assert lines[0] == "佐藤和真 → 사토 카즈마"
        assert len(lines) == 3


def test_limit_drops_parts_before_full_name():
    full = "佐藤和真 → 사토 카즈마"
    assert build_dynamic_glossary(TEXT, NAMES, max_chars=len(full)) == full


def test_unrelated_terms_stay_in_count_order():
    got = build_dynamic_glossary("魔王と聖剣と聖剣", {"魔王": "마왕", "聖剣": "성검"})
    assert got.splitlines() == ["聖剣 → 성검", "魔王 → 마왕"]


def test_warns_only_about_mismatched_names():
    logs = []
    pipeline._warn_mismatched_glossary_terms(NAMES, logs.append)
    assert logs == []
    pipeline._warn_mismatched_glossary_terms({**NAMES, "和真": "가즈마"}, logs.append)
    assert len(logs) == 1 and "1쌍" in logs[0] and "和真→가즈마" in logs[0]


def test_mismatch_ignores_alternatives_and_word_fragments():
    find = pipeline._find_mismatched_glossary_terms
    assert find({"聖剣": "성검(엑스칼리버)", "聖剣使い": "성검사"}) == []
    assert find({"レッド": "레드", "フレッド": "프레드릭"}) == []
    assert len(find({"アリス": "앨리스", "アリス・ベル": "아리스 벨"})) == 1


def test_prompts_have_overlap_rule():
    for prompt in (GLOSSARY_CONTEXT, GLOSSARY_CONTEXT_MINI):
        assert "가장 긴 용어" in prompt.format(glossary="x")

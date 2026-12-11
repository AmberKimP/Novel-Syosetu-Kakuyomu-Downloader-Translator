import sys, os
import asyncio
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import glossary.glossary_text as gt  # noqa: E402

LINE = "あ" * 99 + "\n"          # 100자
TEXT = LINE * 40                  # 4000자
CHUNK = 400                       # -> 약 10청크


@pytest.fixture(autouse=True)
def _no_key_check(monkeypatch):
    # 키 확인·저장은 이 테스트의 대상이 아니다. 앞선 테스트가 키를 넣어 뒀는지에 따라 결과가 바뀌지 않게 막는다.
    from trans.trans_ai import config as trans_config
    monkeypatch.setattr(trans_config, "prepare_target_keys", lambda targets: [])
    monkeypatch.setattr(trans_config, "persist_key_state", lambda: None)


def _route():
    return (mock.MagicMock(), 0, "m")


def _run(fake, **kw):
    args = dict(all_text=TEXT, paserent=100, chunk=CHUNK, RPM=100000, max_retries=0)
    args.update(kw)
    with mock.patch.object(gt, "_get_route", return_value=_route()), \
         mock.patch.object(gt, "_call_chunk_api_once", side_effect=fake):
        return asyncio.run(gt._extract_glossary_async(**args))


def _make_fake(delay=0.0, tracker=None, calls=None):
    async def fake(chunk_text, chunk_idx, **kw):
        if calls is not None:
            calls.append(chunk_idx)
        if tracker is not None:
            tracker["cur"] += 1
            tracker["max"] = max(tracker["max"], tracker["cur"])
        await asyncio.sleep(delay)
        if tracker is not None:
            tracker["cur"] -= 1
        # 청크마다 같은 원어에 다른 번역을 줘서 병합 순서(Counter 동률)가 결과에 드러나게 한다.
        return True, {"勇者": (f"용사{chunk_idx % 2}", "이름"), f"人物{chunk_idx}": (f"인물{chunk_idx}", "이름")}, False
    return fake


def test_max_chunks_limits_calls():
    calls = []
    _run(_make_fake(calls=calls), max_chunks=3)
    assert sorted(calls) == [1, 2, 3]


def test_without_max_chunks_all_chunks_sent():
    calls = []
    _run(_make_fake(calls=calls))
    assert len(calls) >= 10


def test_concurrency_overlaps_but_capped():
    tracker = {"cur": 0, "max": 0}
    _run(_make_fake(delay=0.05, tracker=tracker), concurrency=3)
    assert 1 < tracker["max"] <= 3


def test_concurrency_one_is_sequential():
    tracker = {"cur": 0, "max": 0}
    _run(_make_fake(delay=0.01, tracker=tracker), concurrency=1)
    assert tracker["max"] == 1


def test_cancel_stops_new_calls():
    calls = []
    state = {"cancel": False}

    async def fake(chunk_text, chunk_idx, **kw):
        calls.append(chunk_idx)
        await asyncio.sleep(0.02)
        state["cancel"] = True
        return True, {"勇者": ("용사", "이름")}, False

    async def run():
        with mock.patch.object(gt, "_get_route", return_value=_route()), \
             mock.patch.object(gt, "_call_chunk_api_once", side_effect=fake):
            return await gt._extract_glossary_async(
                TEXT, 100, CHUNK, RPM=100000, concurrency=2, check=lambda: state["cancel"])
    asyncio.run(run())
    # 첫 두 청크가 동시에 시작된 뒤 취소되어 나머지는 호출되지 않는다.
    assert len(calls) == 2


def test_merged_result_equals_sequential():
    seq = _run(_make_fake(delay=0.0), concurrency=1)

    # 뒤쪽 청크가 먼저 끝나도록 지연을 역전시킨다.
    async def reversed_delay(chunk_text, chunk_idx, **kw):
        await asyncio.sleep(max(0.0, (12 - chunk_idx)) * 0.005)
        return True, {"勇者": (f"용사{chunk_idx % 2}", "이름"), f"人物{chunk_idx}": (f"인물{chunk_idx}", "이름")}, False

    par = _run(reversed_delay, concurrency=5)
    assert par == seq and "勇者" in seq


def test_dialog_estimate_and_defaults():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from glossary.trans_glossary import GlossaryAiDialog
    small = GlossaryAiDialog(None, text_length=12000)       # 5000자 기준 3청크
    assert small.get_values() == (None, 5000, 3)
    assert "3청크" in small.estimate_label.text()
    big = GlossaryAiDialog(None, text_length=1_000_000)
    assert big.get_values()[0] == 3
    big.chunk_combo.setCurrentIndex(0)                       # 3000자
    assert "334청크" in big.estimate_label.text()


def test_only_proper_nouns_kept():
    """용어집에는 이름·고유명사만 넣는다. 호칭·제도·일반 단어와 고유명사로 잘못 분류된 단독 호칭은 버린다."""
    async def fake(chunk_text, chunk_idx, **kw):
        return True, {
            "勇者": ("용사", "이름"),
            "カープァ王国": ("카르파 왕국", "고유명사"),
            "女王": ("여왕", "명칭"),
            "伯爵": ("백작", "제도"),
            "王": ("왕", "고유명사"),
            "宝石": ("보석", "일반"),
        }, False
    result = _run(fake, max_chunks=1)
    assert result == {"勇者": "용사", "カープァ王国": "카르파 왕국"}


def test_split_into_parts_balanced_and_complete():
    text = "".join(f"{i:02d}" + "あ" * 97 + "\n" for i in range(10))   # 100자 x 10줄
    parts = gt._split_into_parts(text, 3)
    assert len(parts) == 3 and "".join(parts) == text
    assert max(map(len, parts)) - min(map(len, parts)) <= 100
    assert gt._split_into_parts(text, 1) == [text]


def test_max_chunks_keeps_end_of_text():
    """줄 단위로 자르면 청크가 정해진 수보다 많아진다: 뒤를 버리지 않고 끝까지 고르게 다시 나눈다 (후반부 용어도 추출)."""
    text = "".join(("終盤" if i == 6 else f"{i:02d}") + "あ" * 97 + "\n" for i in range(7))   # 700자
    sent = []

    async def fake(chunk_text, chunk_idx, **kw):
        sent.append(chunk_text)
        return True, {}, False
    _run(fake, all_text=text, chunk=250, max_chunks=3)   # 분석량 750자 >= 700자: 전체, 줄 단위로는 4청크
    assert len(sent) == 3
    assert "".join(sorted(sent, key=text.index)) == text and any("終盤" in s for s in sent)

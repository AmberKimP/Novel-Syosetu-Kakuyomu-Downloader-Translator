import sys, os, asyncio, json

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from trans.trans_ai import config, new_terms, pipeline, chunk_translator
from trans.trans_ai.new_terms import (
    split_new_terms, strip_new_terms_block, filter_new_terms,
    merge_terms_into_saved_glossary, NewTermCollector,
)
from trans.prom import NEW_TERMS_START, NEW_TERMS_END
from ai import AiTarget

SRC = "アリスは王都ルミナスに着いた。黒翼騎士団が待っていた。\n"
TR = "앨리스는 왕도 루미나스에 도착했다. 흑익기사단이 기다리고 있었다."


@pytest.fixture
def store(monkeypatch):
    saved = {"dictionary": {"작품": {"アリス": "앨리스"}}}
    monkeypatch.setattr(config, "load_data", lambda: json.loads(json.dumps(saved)))
    monkeypatch.setattr(config, "save_data", lambda d: (saved.clear(), saved.update(json.loads(json.dumps(d)))))
    return saved


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    monkeypatch.setattr(config, "AUTO_NEW_TERMS", True)
    monkeypatch.setattr(new_terms, "_SESSIONS", {})


# ---- 파싱/제거 ----
def test_normal_block():
    text = f"{TR}\n\n{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n黒翼騎士団 => 흑익기사단 | 단체\n{NEW_TERMS_END}"
    clean, pairs = split_new_terms(text)
    assert clean == TR
    assert pairs == [("ルミナス", "루미나스"), ("黒翼騎士団", "흑익기사단")]


def test_missing_end_marker_keeps_following_text():
    text = f"{TR}\n{NEW_TERMS_START}\n- ルミナス → 루미나스 (지명)\n\n이어지는 번역문입니다."
    clean, pairs = split_new_terms(text)
    assert pairs == [("ルミナス", "루미나스")]
    assert "NEW_TERMS" not in clean and "<<<" not in clean
    assert clean.startswith(TR) and clean.endswith("이어지는 번역문입니다.")


def test_fenced_block_and_variants():
    text = f"{TR}\n```\n<<< new_terms >>>\n1. ルミナス -> 루미나스 | 지명\n<<</NEW_TERMS>>>\n```\n"
    clean, pairs = split_new_terms(text)
    assert clean == TR
    assert pairs == [("ルミナス", "루미나스")]


def test_block_mid_text_and_inline_marker():
    text = f"첫 문단.{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}\n둘째 문단."
    clean, pairs = split_new_terms(text)
    assert pairs == [("ルミナス", "루미나스")]
    assert clean.split("\n")[0] == "첫 문단." and clean.endswith("둘째 문단.")
    assert "<<<" not in clean and "ルミナス" not in clean


def test_no_block_unchanged():
    text = "  그대로 둔다 -> 화살표도 있음\n\n+---+\n본문  "
    assert split_new_terms(text) == (text, [])
    assert strip_new_terms_block(text) == text
    assert strip_new_terms_block(None) is None


@pytest.mark.parametrize("bad", [
    f"{TR}\n{NEW_TERMS_START}",
    f"{TR}\n{NEW_TERMS_END}",
    f"{TR}\n{NEW_TERMS_START}\n{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}\n{NEW_TERMS_END}",
    f"{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}\n{TR}",
    f"{TR}\n<<<NEW_TERMS>>> ルミナス => 루미나스 | 지명 <<<END_TERMS>>>",
    f"{TR}\n```\n{NEW_TERMS_START}\n쓰레기 줄\n",
])
def test_malformed_block_never_leaks(bad):
    clean = strip_new_terms_block(bad)
    assert "<<" not in clean and ">>" not in clean and "TERMS" not in clean.upper()
    assert TR in clean
    assert strip_new_terms_block(clean) == clean


# ---- 검증 ----
def test_filter_rejects_absent_existing_and_invalid():
    pairs = [
        ("ルミナス", "루미나스"),
        ("アリス", "엘리스"),          # 이미 용어집에 있음
        ("ガルド", "가르드"),          # 원문에 없음
        ("黒翼騎士団", "Black Wing"),  # 번역어 검증 실패(한글 아님)
        ("私", "나"),                  # 불용어
        ("ルミナス", "루미나스2"),     # 중복
    ]
    assert filter_new_terms(pairs, SRC, {"アリス": "앨리스"}) == {"ルミナス": "루미나스"}


def test_filter_cap():
    names = [f"カタカナ{chr(0x30A2 + i)}" for i in range(30)]
    src = "".join(names)
    pairs = [(n, f"이름{i}") for i, n in enumerate(names)]
    assert len(filter_new_terms(pairs, src, {})) == new_terms.MAX_TERMS_PER_CHUNK
    assert len(filter_new_terms(pairs, src, {}, limit=3)) == 3


# ---- 병합/저장 ----
def test_merge_does_not_overwrite_user_terms(store):
    added = merge_terms_into_saved_glossary("작품", {"アリス": "엘리스", "ルミナス": "루미나스"})
    assert added == {"ルミナス": "루미나스"}
    assert store["dictionary"]["작품"] == {"アリス": "앨리스", "ルミナス": "루미나스"}


def test_collector_merges_in_memory_and_persists(store):
    logs = []
    c = NewTermCollector("작품", {"アリス": "앨리스"}, log_callback=logs.append)
    got = c.offer([("ルミナス", "루미나스"), ("アリス", "x")], SRC, chunk_label="청크 1")
    assert got == {"ルミナス": "루미나스"}
    assert c.snapshot()["ルミナス"] == "루미나스"
    assert "ルミナス" not in store["dictionary"]["작품"]  # 주기 저장 전
    # 사용자가 실행 중에 용어집을 고친 경우: 그 값은 유지된다
    store["dictionary"]["작품"]["ルミナス"] = "루미나스(사용자)"
    c.finish()
    assert store["dictionary"]["작품"]["ルミナス"] == "루미나스(사용자)"
    assert any("[새 용어] ルミナス → 루미나스" in l for l in logs)
    assert any("1개 추가" in l for l in logs)


def test_collector_periodic_persist(store, monkeypatch):
    monkeypatch.setattr(new_terms, "PERSIST_INTERVAL_SEC", 0.0)
    c = NewTermCollector("새작품", {})
    c.offer([("ルミナス", "루미나스")], SRC)
    assert store["dictionary"]["새작품"] == {"ルミナス": "루미나스"}


def test_collector_without_title_does_not_save(store):
    logs = []
    c = NewTermCollector("", {}, log_callback=logs.append)
    c.offer([("ルミナス", "루미나스")], SRC)
    c.finish()
    assert set(store["dictionary"]) == {"작품"}
    assert any("작품명이 없어" in l for l in logs)


# ---- 옵션 / 프롬프트 ----
def _prompt(collector):
    return chunk_translator._build_chunk_system_prompt(
        SRC, SRC, False, 0, False, {"アリス": "앨리스"}, None, "", None, collector)


def test_prompt_instruction_follows_option(monkeypatch):
    new_terms.register_session("s1", "작품")
    c = new_terms.make_collector("s1", None, {"アリス": "앨리스"})
    assert c is not None and c.title == "작품"
    assert NEW_TERMS_START in _prompt(c)
    assert NEW_TERMS_START not in _prompt(None)  # 수집기 없음(단일 재번역 등)
    monkeypatch.setattr(config, "AUTO_NEW_TERMS", False)
    assert new_terms.make_collector("s1", None, {}) is None
    assert NEW_TERMS_START not in _prompt(c)
    assert new_terms.make_collector("unregistered", "작품", {}) is None


def test_data_clean_keeps_option_key():
    import system.data_clean as dc
    from system.config import DATA_FILE_TRANS
    assert dc.data_clean({"translate_auto_new_terms": False})[DATA_FILE_TRANS]["translate_auto_new_terms"] is False
    assert dc.data_clean({})[DATA_FILE_TRANS]["translate_auto_new_terms"] is True


# ---- 파이프라인 종단 ----
class _RL:
    async def wait(self):
        pass


class _Worker:
    model_name = "fake-model"
    rpm = 60
    temperature = 0.1
    br_start = 0
    isno_x = True
    thinking_budget = None
    ai_target = int(AiTarget.OLLAMA)
    max_concurrent = 1
    semaphore = None
    rate_limiter = _RL()


def test_pipeline_end_to_end(store, monkeypatch, tmp_path):
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "safe", str(ai_dir)))
    prompts = []

    class _Resp:
        def __init__(self, text):
            self.text = text

    async def fake_send(message, setting=None):
        prompts.append(setting["system_instruction"])
        if "ルミナスの" in message:
            return _Resp("루미나스의 밤은 길었다.\n" + f"```\n{NEW_TERMS_START}\nルミナス => 루미나르 | 지명\n```")
        return _Resp(f"{TR}\n\n{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n黒翼騎士団 => 흑익기사단 | 단체\nガルド => 가르드 | 인물\n{NEW_TERMS_END}")

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    new_terms.register_session("run1", "작품")
    logs = []
    items = [
        pipeline.TranslationItem(1, SRC),
        pipeline.TranslationItem(2, "ルミナスの夜は長かった。\n"),
    ]
    result, _ = asyncio.run(pipeline.run_translation_batch(
        items, [_Worker()], "작품", 5000, str(tmp_path / "out.json"), "작품",
        dicts={"アリス": "앨리스"}, log_callback=logs.append, session_id="run1"))

    c1 = (ai_dir / "1.txt").read_text(encoding="utf-8")
    c2 = (ai_dir / "2.txt").read_text(encoding="utf-8")
    assert c1 == TR
    assert c2 == "루미나스의 밤은 길었다."
    for t in (c1, c2, result, (tmp_path / "out.json").read_text(encoding="utf-8")):
        assert "TERMS" not in t and "<<<" not in t
    assert store["dictionary"]["작품"] == {"アリス": "앨리스", "ルミナス": "루미나스", "黒翼騎士団": "흑익기사단"}
    # 두 번째 청크 프롬프트에는 첫 청크가 찾은 용어가 들어가고, 이미 있는 용어라 덮어쓰지 않는다
    assert "ルミナス → 루미나스" in prompts[1]
    assert any("[새 용어] 黒翼騎士団 → 흑익기사단" in l for l in logs)
    assert any("이번 번역에서 2개 추가" in l for l in logs)


def test_pipeline_unregistered_session_no_instruction(store, monkeypatch, tmp_path):
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "safe", str(ai_dir)))
    prompts = []

    class _Resp:
        text = f"{TR}\n{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}"

    async def fake_send(message, setting=None):
        prompts.append(setting["system_instruction"])
        return _Resp()

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    asyncio.run(pipeline.run_translation_batch(
        [pipeline.TranslationItem(1, SRC)], [_Worker()], "작품", 5000, str(tmp_path / "o.json"), "작품",
        dicts={}, session_id="not-registered"))
    assert NEW_TERMS_START not in prompts[0]
    assert (ai_dir / "1.txt").read_text(encoding="utf-8") == TR
    assert store["dictionary"]["작품"] == {"アリス": "앨리스"}


# ---- 번역 창: 종료 후 용어집 사본 갱신 ----
def test_dialog_refreshes_dictionary_after_run(monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    import UI.trans_view.dialog as dlg_mod
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    d = dlg_mod.TranslateDialog()
    d.file_entries = [{"path": "x.txt", "title": "작품", "kind": "TXT"}]
    d.file_title = "작품"
    d.current_dictionary = {"アリス": "앨리스"}
    d.dictionaries_by_title = {"작품": dict(d.current_dictionary)}
    d.current_run_id = "runX"
    new_terms.register_session("runX", "작품")
    disk = {"dictionary": {"작품": {"アリス": "앨리스", "ルミナス": "루미나스"}}, "global_dictionary": {}}
    monkeypatch.setattr(dlg_mod, "load_data", lambda: json.loads(json.dumps(disk)))
    d.on_finished(True, "ok", "")
    assert d.current_dictionary == disk["dictionary"]["작품"]
    assert d.dictionaries_by_title["작품"]["ルミナス"] == "루미나스"
    assert new_terms.session_title("runX") is None


# ---- 리뷰 #1: 블록 안의 번역문은 지우지 않는다 ----
def test_early_marker_keeps_prose_and_drops_only_terms():
    text = (f"첫 문단이다.\n{NEW_TERMS_START}\n둘째 문단은 마커 뒤에 이어졌다.\n\n셋째 문단.\n"
            f"ルミナス => 루미나스 | 지명\n{NEW_TERMS_END}")
    clean, pairs = split_new_terms(text)
    assert pairs == [("ルミナス", "루미나스")]
    assert clean == "첫 문단이다.\n둘째 문단은 마커 뒤에 이어졌다.\n\n셋째 문단."


def test_prose_with_arrow_is_kept():
    arrow_lines = "그는 집 -> 학교로 갔다.\n점수는 3 → 5로 올랐다\nA => B"
    text = f"{arrow_lines}\n{NEW_TERMS_START}\n그녀는 왼쪽 -> 오른쪽으로 걸었다.\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}"
    clean, pairs = split_new_terms(text)
    assert pairs == [("ルミナス", "루미나스")]
    assert clean == arrow_lines + "\n그녀는 왼쪽 -> 오른쪽으로 걸었다."
    assert split_new_terms(arrow_lines) == (arrow_lines, [])


def test_unterminated_block_followed_by_prose():
    text = f"{TR}\n{NEW_TERMS_START}\nルミナス → 루미나스 | 지명\n\n그 뒤의 번역문. 집 -> 학교\n마지막 줄"
    clean, pairs = split_new_terms(text)
    assert pairs == [("ルミナス", "루미나스")]
    assert clean == f"{TR}\n그 뒤의 번역문. 집 -> 학교\n마지막 줄"


def test_strict_term_line_shape():
    p = new_terms._parse_term_line
    assert p("ルミナス => 루미나스 | 지명") == ("ルミナス", "루미나스")
    assert p("**黒翼騎士団** → 흑익기사단 (단체)") == ("黒翼騎士団", "흑익기사단")
    assert p("루미나스 => 루미나스") is None          # 원문에 일본어 없음
    assert p("A => B => C") is None                   # 화살표 둘
    assert p("彼は家 -> 学校へ行った。") is None       # 문장 부호
    assert p("ルミナス => 루미나스로 갔다.") is None


# ---- 리뷰 #4: 마커 변형과 빈 보고 ----
@pytest.mark.parametrize("text", [
    f"{TR}\n<<<NEW_TERMS>>>\nルミナス => 루미나스 | 지명\n<<<NEW_TERMS_END>>>",
    f"{TR}\n[NEW_TERMS]\nルミナス => 루미나스 | 지명\n[END_TERMS]",
    f"{TR}\n**<<<NEW_TERMS>>>**\nルミナス => 루미나스 | 지명\n**<<<END_TERMS>>>**",
    f"{TR}\n**\n<<<new terms>>>\nルミナス => 루미나스 | 지명\n<<<end terms>>>\n**",
    f"{TR}\n## NEW_TERMS\nルミナス => 루미나스 | 지명\n## END_TERMS",
    f"{TR}\n【NEW_TERMS】\nルミナス => 루미나스 | 지명\n【/NEW_TERMS】\n\n",
])
def test_marker_variants(text):
    clean, pairs = split_new_terms(text)
    assert clean == TR
    assert pairs == [("ルミナス", "루미나스")]


@pytest.mark.parametrize("body", ["없음", "없습니다.", "- 없음", "(새 용어 없음)", "None", "**없음**"])
def test_empty_report_body_removed(body):
    for text in (f"{TR}\n\n{NEW_TERMS_START}\n{body}\n{NEW_TERMS_END}\n", f"{TR}\n{NEW_TERMS_START}\n{body}"):
        assert split_new_terms(text) == (TR, [])


def test_block_between_paragraphs_leaves_no_extra_blank_lines():
    text = f"A\n\n{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}\n\nB"
    assert split_new_terms(text)[0] == "A\n\nB"


def test_bare_terms_word_is_not_a_marker():
    text = "TERMS\n그대로"
    assert split_new_terms(text) == (text, [])


# ---- 리뷰 #2: 용어집 관리 창은 스냅샷으로 덮어쓰지 않는다 ----
@pytest.fixture
def disk(monkeypatch):
    import system.load_save as ls
    data = {"dictionary": {"작품": {"アリス": "앨리스", "魔王": "마왕"}}, "global_dictionary": {"王都": "왕도"}, "other": 1}
    load = lambda *a, **k: json.loads(json.dumps(data))
    save = lambda d, *a, **k: (data.clear(), data.update(json.loads(json.dumps(d))))
    monkeypatch.setattr(ls, "load_data", load)
    monkeypatch.setattr(ls, "save_data", save)
    return data


def _manager(monkeypatch, disk):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    import glossary.glossary_manager as gm
    monkeypatch.setattr(gm, "load_data", lambda: json.loads(json.dumps(disk)))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    m = gm.GlossaryManagerDialog()
    m.glossary_combo.setCurrentIndex(m.glossary_combo.findText("작품"))
    assert m.current_glossary == "작품"
    return m


def test_manager_save_applies_only_own_changes(monkeypatch, disk):
    m = _manager(monkeypatch, disk)
    # 창이 열린 뒤 번역이 새 용어를 추가하고 다른 설정도 바뀜
    disk["dictionary"]["작품"]["ルミナス"] = "루미나스"
    disk["dictionary"]["다른"] = {"剣": "검"}
    disk["other"] = 2
    m.add_row("勇者", "용사")
    for row in list(m.rows):
        if row[1].text() == "魔王":
            m.remove_row(row[0])
    m.save_all()
    assert disk["dictionary"]["작품"] == {"アリス": "앨리스", "ルミナス": "루미나스", "勇者": "용사"}
    assert disk["dictionary"]["다른"] == {"剣": "검"}
    assert disk["other"] == 2 and disk["global_dictionary"] == {"王都": "왕도"}
    assert m.dictionaries["작품"]["ルミナス"] == "루미나스"  # 화면도 최신 상태


def test_manager_delete_keeps_other_data(monkeypatch, disk):
    m = _manager(monkeypatch, disk)
    disk["dictionary"]["다른"] = {"剣": "검"}
    disk["other"] = 3
    m.delete_glossary()
    assert "작품" not in disk["dictionary"]
    assert disk["dictionary"]["다른"] == {"剣": "검"} and disk["other"] == 3


# ---- 리뷰 #3: update_data 는 락 안에서 최신 데이터에 적용한다 ----
def test_update_data_serializes_concurrent_writers(monkeypatch):
    import threading, time as _t
    import system.load_save as ls
    data = {"a": 0, "b": 0}

    def load(*a, **k):
        snap = dict(data)
        _t.sleep(0.001)
        return snap

    monkeypatch.setattr(ls, "load_data", load)
    monkeypatch.setattr(ls, "save_data", lambda d, *a, **k: data.update(d))

    def worker(key):
        for _ in range(30):
            ls.update_data(lambda d: d.__setitem__(key, d[key] + 1))

    ts = [threading.Thread(target=worker, args=(k,)) for k in ("a", "b")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert data == {"a": 30, "b": 30}
    assert config._SAVE_LOCK is ls.SAVE_LOCK
    assert ls.update_data(lambda d: False) is False


# ---- 리뷰 #5: 다중 번역에서 같은 작품은 수집기를 공유한다 ----
def test_multi_same_title_shares_collector(store, monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "prepare_output_paths",
                        lambda t, m: (str(tmp_path), "safe", str(tmp_path / f"ai_{t}")))
    (tmp_path / "ai_A").mkdir()
    (tmp_path / "ai_B").mkdir()
    prompts = []

    class _Resp:
        def __init__(self, text):
            self.text = text

    async def fake_send(message, setting=None):
        prompts.append(setting["system_instruction"])
        if "ルミナスの" in message:
            return _Resp("루미나스의 밤은 길었다.")
        return _Resp(f"{TR}\n{NEW_TERMS_START}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}")

    monkeypatch.setattr(config.ai_route, "send_text", fake_send)
    new_terms.register_session("batch1", "")
    logs = []
    jobs = [
        pipeline.MultiTranslationJob(0, "batch1_0", t, 5000, str(tmp_path / f"{t}.json"), t,
                                     [pipeline.TranslationItem(1, src)], dicts={"アリス": "앨리스"},
                                     glossary_title="작품")
        for t, src in (("A", SRC), ("B", "ルミナスの夜は長かった。\n"))
    ]
    asyncio.run(pipeline.run_multi_translation_batch(jobs, [_Worker()], "batch1", log_callback=logs.append))
    assert jobs[0].term_collector is jobs[1].term_collector
    assert "ルミナス → 루미나스" in prompts[1]
    assert store["dictionary"]["작품"]["ルミナス"] == "루미나스"
    assert sum("이번 번역에서" in l for l in logs) == 1


# ---- 재리뷰 #1: 닫힌 블록의 형식 어긋난 용어 줄은 새지 않는다 ----
@pytest.mark.parametrize("bad", [
    "魔王軍 => 마왕군, 마족군",
    "聖剣 => 성검.",
    "Aria => 아리아",
    "勇者 = 용사",
    "勇者: 용사",
    "勇者 => 용사 -> 영웅",
    "새 용어:",
    "New terms:",
    "용어 목록",
])
def test_closed_block_malformed_lines_do_not_leak(bad):
    text = f"{TR}\n{NEW_TERMS_START}\n{bad}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}"
    clean, pairs = split_new_terms(text)
    assert clean == TR
    assert pairs == [("ルミナス", "루미나스")]  # 용어 추가는 엄격한 줄만


@pytest.mark.parametrize("prose", [
    "그는 집 -> 학교로 갔다.",
    '그가 말했다: "가자."',
    "점수는 3 → 5로 올랐다",
    "정말 그래요: 어쩔 수 없어요!",
])
def test_closed_block_keeps_korean_prose_with_separator(prose):
    text = f"{TR}\n{NEW_TERMS_START}\n{prose}\nルミナス => 루미나스 | 지명\n{NEW_TERMS_END}"
    assert split_new_terms(text) == (f"{TR}\n{prose}", [("ルミナス", "루미나스")])
    assert split_new_terms(prose) == (prose, [])  # 블록 밖은 그대로


def test_unclosed_block_stays_strict():
    text = f"{TR}\n{NEW_TERMS_START}\n勇者: 용사\n집 = 학교\nルミナス => 루미나스 | 지명"
    clean, pairs = split_new_terms(text)
    assert clean == f"{TR}\n勇者: 용사\n집 = 학교"
    assert pairs == [("ルミナス", "루미나스")]


# ---- 재리뷰 #2: 저장 실패는 보고되고, 용어는 남아서 다시 저장된다 ----
def test_save_failure_is_reported(tmp_path, monkeypatch):
    import system.load_save as ls
    assert ls.save_data({"v": 1}, str(tmp_path / "ok.json")) is True
    assert ls.save_data({"bad": object()}, str(tmp_path / "bad.json")) is False
    monkeypatch.setattr(ls, "load_data", lambda *a, **k: {})
    monkeypatch.setattr(ls, "save_data", lambda d, *a, **k: False)
    with pytest.raises(OSError):
        ls.update_data(lambda d: d.update(x=1))


def test_collector_retries_after_failed_save(store, monkeypatch):
    logs = []
    real_save = config.save_data
    monkeypatch.setattr(config, "save_data", lambda d: False)
    c = NewTermCollector("작품", {}, log_callback=logs.append)
    c.offer([("ルミナス", "루미나스")], SRC)
    assert c.persist() == 0
    assert "ルミナス" not in store["dictionary"]["작품"]
    assert any("저장 실패" in l for l in logs)
    c.finish()  # 마지막 저장도 실패 -> 경고
    assert any("저장하지 못한 용어 1개" in l for l in logs)
    monkeypatch.setattr(config, "save_data", real_save)
    c.finish()  # 다음 저장에서 다시 시도
    assert store["dictionary"]["작품"]["ルミナス"] == "루미나스"


# ---- 리뷰 #6: 주기 저장은 이벤트 루프 밖에서 ----
def test_periodic_persist_runs_off_event_loop(store, monkeypatch):
    import threading
    monkeypatch.setattr(new_terms, "PERSIST_INTERVAL_SEC", 0.0)
    threads = []
    orig_save = config.save_data
    monkeypatch.setattr(config, "save_data", lambda d: (threads.append(threading.current_thread()), orig_save(d)))
    c = NewTermCollector("작품", {})

    async def run():
        c.offer([("ルミナス", "루미나스")], SRC)
        assert c._pending_save is not None
        await c._pending_save

    asyncio.run(run())
    assert threads and threads[0] is not threading.main_thread()
    assert store["dictionary"]["작품"]["ルミナス"] == "루미나스"


# ---------- 고유명사만 용어집에 ----------
@pytest.mark.parametrize("line,added", [
    ("ルミナス => 루미나스 | 지명", True),
    ("ガルド => 가르드 | 인물", True),
    ("黒翼騎士団 → 흑익기사단 (단체)", True),
    ("根源魔法 => 근원마법 | 스킬", True),
    ("エクスカリバー => 엑스칼리버 [아이템]", True),
    ("怪我治療 => 부상 치료 | 일반", False),
    ("冒険者 => 모험가 | 직업", False),
    ("ゴブリン => 고블린 | 종족", False),
    ("商人ギルド => 상인 길드", False),            # 분류 없음
    ("ルミナス => 루미나스 (루미나스 왕국)", False),  # 괄호가 분류가 아닌 설명
])
def test_only_proper_noun_categories_are_added(line, added):
    clean, pairs = split_new_terms(f"{TR}\n{NEW_TERMS_START}\n{line}\n{NEW_TERMS_END}")
    assert clean == TR  # 넣지 않는 용어 줄도 번역문에는 남기지 않는다
    assert bool(pairs) is added
    if added:
        src, tgt = pairs[0]
        assert "|" not in tgt and "(" not in tgt and "[" not in tgt


def test_rejected_term_line_does_not_leak_from_unclosed_block():
    clean, pairs = split_new_terms(f"{TR}\n{NEW_TERMS_START}\n怪我治療 => 부상 치료 | 일반\n")
    assert clean == TR and pairs == []


def test_prompt_asks_for_category_and_excludes_common_nouns():
    from trans.prom import NEW_TERMS_PROMPT_RULE as rule
    assert "원문 => 번역어 | 분류" in rule
    for word in ("인물", "지명", "단체", "스킬", "아이템", "일반 명사"):
        assert word in rule

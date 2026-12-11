"""실패 청크 기록: 저장은 마지막 성공본을 들고 있고 실패한 청크 번호를 기억해, 다음 번역 때 그 청크들만 다시 번역한다."""
import asyncio
import json

import pytest

from ai import AiTarget
import trans.trans_ai.pipeline as pipeline
from trans.trans_ai import chunk_translator as ct
from trans.trans_ai import chunk_utils as cu

@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


SRC = ["一つ目の文章です。\n", "二つ目の文章です。\n", "三つ目の文章です。\n"]


class _RL:
    async def wait(self):
        pass


class _W:
    model_name = "fake"; rpm = 60; temperature = 0.1; br_start = 0; isno_x = True
    thinking_budget = None; ai_target = int(AiTarget.OLLAMA); max_concurrent = 1
    semaphore = None; rate_limiter = _RL()


@pytest.fixture
def run_env(monkeypatch, tmp_path):
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    monkeypatch.setattr(pipeline, "prepare_output_paths", lambda t, m: (str(tmp_path), "s", str(ai_dir)))
    calls = []
    fail = set()

    async def fake_translate(chunk, **kw):
        calls.append(chunk)
        if chunk in fail:
            raise ct.ServerOverloadError("서버 혼잡")
        return f"번역:{SRC.index(chunk) + 1}", [], False

    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", fake_translate)
    return tmp_path, ai_dir, calls, fail


def _items(on_error="novel", **extra):
    return [pipeline.TranslationItem(i, s, check_disk_cache=(on_error == "novel"), on_error=on_error, **extra)
            for i, s in enumerate(SRC, 1)]


def _run(tmp_path, items, logs=None):
    return asyncio.run(pipeline.run_translation_batch(
        items, [_W()], "t", 5000, str(tmp_path / "save.json"), "t",
        log_callback=(logs.append if logs is not None else None)))


def _json(tmp_path):
    return json.loads((tmp_path / "save.json").read_text(encoding="utf-8"))


def test_failed_chunk_numbers_are_remembered_and_only_they_retry(run_env):
    tmp_path, ai_dir, calls, fail = run_env
    fail.add(SRC[1])
    logs = []
    result, _ = _run(tmp_path, _items(), logs)
    assert "[번역 실패: 2번째 청크]" in result
    assert set(cu.load_failed(str(ai_dir))) == {2}
    assert _json(tmp_path)["failed_chunks"] == [2]
    assert not (ai_dir / "2.txt").exists() and (ai_dir / "2_error.txt").exists()
    assert any("실패한 청크 1개 (2)" in l for l in logs)

    # 다음 번역: 성공한 청크(1, 3)는 저장된 파일을 쓰고 실패한 2번만 다시 번역한다
    calls.clear()
    fail.clear()
    logs = []
    result, _ = _run(tmp_path, _items(), logs)
    assert calls == [SRC[1]]
    assert any("지난 번역에서 실패한 청크 1개 (2)" in l for l in logs)
    assert result == "번역:1\n\n번역:2\n\n번역:3"
    assert cu.load_failed(str(ai_dir)) == {}
    assert not (ai_dir / "failed.json").exists()
    assert "failed_chunks" not in _json(tmp_path)
    assert not (ai_dir / "2_error.txt").exists()


def test_failure_keeps_last_successful_translation(run_env):
    tmp_path, ai_dir, calls, fail = run_env
    # 예전 저장 JSON에 2번 청크의 성공 번역이 있다 (청크 파일은 없음)
    (tmp_path / "save.json").write_text(json.dumps({
        "0": "옛1", "0-j": SRC[0], "1": "옛 성공 2", "1-j": SRC[1], "chunk": 5000, "name": "t"},
        ensure_ascii=False), encoding="utf-8")
    fail.add(SRC[1])
    result, _ = _run(tmp_path, _items())
    assert "옛 성공 2" in result and "[번역 실패" not in result
    data = _json(tmp_path)
    assert data["1"] == "옛 성공 2" and data["failed_chunks"] == [2]
    assert not (ai_dir / "2.txt").exists()   # 청크 파일로 쓰면 다음 번역이 '완료'로 보고 건너뛴다


def test_old_success_with_different_source_is_not_used(run_env):
    tmp_path, ai_dir, calls, fail = run_env
    (tmp_path / "save.json").write_text(json.dumps({
        "1": "다른 원문의 번역", "1-j": "別の原文。\n", "chunk": 5000, "name": "t"}, ensure_ascii=False),
        encoding="utf-8")
    fail.add(SRC[1])
    result, _ = _run(tmp_path, _items())
    assert "다른 원문의 번역" not in result and "[번역 실패: 2번째 청크]" in result


def test_json_mode_failure_does_not_overwrite_chunk_file(run_env):
    tmp_path, ai_dir, calls, fail = run_env
    (ai_dir / "2.txt").write_text("예전 성공", encoding="utf-8")
    fail.add(SRC[1])
    items = _items(on_error="json")
    items[1].prev_translation = "예전 성공"
    result, _ = _run(tmp_path, items)
    assert "예전 성공" in result and SRC[1].strip() not in result
    assert (ai_dir / "2.txt").read_text(encoding="utf-8") == "예전 성공"
    assert _json(tmp_path)["failed_chunks"] == [2]


def test_failed_record_ignores_changed_source(tmp_path):
    cu.update_failed(str(tmp_path), {2: SRC[1]}, set())
    same = [pipeline.TranslationItem(2, SRC[1])]
    other = [pipeline.TranslationItem(2, "違う原文\n")]
    assert cu.previous_failed(str(tmp_path), same) == [2]
    assert cu.previous_failed(str(tmp_path), other) == []
    cu.clear_failed_chunk(str(tmp_path), 2)
    assert cu.load_failed(str(tmp_path)) == {}


NOVEL_FAIL = "\n+---+\n\n[번역 실패: 2번째 청크]\n\nerror+---+\n\nerror 청크 next\n\n"


def test_classify_json_chunk():
    # 소설 형식 실패 표시는 '+---+' 로 시작해도 실패로 본다 (예전엔 startswith 검사로 놓쳤다)
    assert cu.classify_json_chunk(NOVEL_FAIL, 2, set()) == (True, None)
    assert cu.classify_json_chunk("", 1, set()) == (True, None)
    assert cu.classify_json_chunk("좋은 번역", 3, {3}) == (True, "좋은 번역")
    assert cu.classify_json_chunk("좋은 번역", 3, set()) == (False, None)
    assert cu.classify_json_chunk("これは日本語のままです", 1, set())[0] is True


def test_json_restore_retranslates_only_failed(monkeypatch, tmp_path):
    from trans.trans_ai import json_translator as jt
    import down.down as down

    src = tmp_path / "save_t _ 5000.json"
    src.write_text(json.dumps({
        "0": "번역1", "0-j": SRC[0], "1": "마지막 성공 2", "1-j": SRC[1], "2": NOVEL_FAIL, "2-j": SRC[2],
        "chunk": 5000, "name": "t", "failed_chunks": [2]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(down.downin.base_data, "OUTFOLDER", str(tmp_path))
    (tmp_path / "trs").mkdir()
    monkeypatch.setattr(jt.config, "prepare_target_keys", lambda t: None)
    monkeypatch.setattr(jt, "_create_model_workers", lambda *a, **k: [_W()])
    captured = {}

    async def fake_batch(items, workers, **kw):
        captured["items"] = items
        return "ok", "x.json"
    monkeypatch.setattr(jt, "run_translation_batch", fake_batch)
    jt.TransAi_From_Json(str(src))
    items = captured["items"]
    todo = [it.idx for it in items if it.pre_translated is None]
    assert todo == [2, 3]
    assert items[1].prev_translation == "마지막 성공 2"
    assert items[2].prev_translation is None


def test_multi_batch_records_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "prepare_output_paths",
                        lambda t, m: (str(tmp_path), "safe", str(tmp_path / f"ai_{t}")))
    (tmp_path / "ai_A").mkdir()

    async def fake_translate(chunk, **kw):
        if chunk == SRC[0]:
            raise ct.ServerOverloadError("서버 혼잡")
        return "번역", [], False
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", fake_translate)
    job = pipeline.MultiTranslationJob(0, "b_0", "A", 5000, str(tmp_path / "A.json"), "A",
                                       [pipeline.TranslationItem(1, SRC[0]), pipeline.TranslationItem(2, SRC[1])])
    asyncio.run(pipeline.run_multi_translation_batch([job], [_W()], "b"))
    assert set(cu.load_failed(str(tmp_path / "ai_A"))) == {1}
    assert json.loads((tmp_path / "A.json").read_text(encoding="utf-8"))["failed_chunks"] == [1]


def test_change_file_keeps_originals_and_failed(tmp_path):
    from trans.trans_ai.change_translator import _update_saved_json
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    cu.update_failed(str(ai_dir), {2: SRC[1]}, set())
    jp = tmp_path / "save.json"
    jp.write_text(json.dumps({"0": "a", "0-j": SRC[0], "1": "옛 성공", "1-j": SRC[1], "2": "c", "2-j": SRC[2],
                              "failed_chunks": [2, 3], "chunk": 5000, "name": "t"}, ensure_ascii=False),
                  encoding="utf-8")
    assert _update_saved_json(str(jp), [(1, "고친 a"), (3, "c")], str(ai_dir))
    data = json.loads(jp.read_text(encoding="utf-8"))
    assert data["0"] == "고친 a" and data["0-j"] == SRC[0]
    assert data["1"] == "옛 성공"               # 청크 파일이 없는 실패 청크는 그대로
    assert data["failed_chunks"] == [2]          # 3번은 failed.json 에서 이미 빠짐


def test_persist_chunk_result_clears_failed(app, tmp_path):
    from UI.trans_view.chunk_log_ui import persist_chunk_result
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    cu.update_failed(str(ai_dir), {2: SRC[1]}, set())
    jp = tmp_path / "save.json"
    jp.write_text(json.dumps({"1": NOVEL_FAIL, "1-j": SRC[1], "failed_chunks": [2]}, ensure_ascii=False),
                  encoding="utf-8")
    persist_chunk_result({"ai_dir": str(ai_dir), "json_path": str(jp)}, 2, "다시 번역", SRC[1])
    assert cu.load_failed(str(ai_dir)) == {}
    data = json.loads(jp.read_text(encoding="utf-8"))
    assert data["1"] == "다시 번역" and "failed_chunks" not in data
    # 원문 해시도 남겨 다음 번역이 이 파일을 믿는다
    assert cu.read_chunk_cache(str(ai_dir / "2.txt"), SRC[1], strict=True) == "다시 번역"


def test_persist_chunk_result_removes_shelved_boundary_file(app, tmp_path):
    """청크 탭에서 다시 번역하면 화 경계가 틀려 따로 둔 예전 번역('{번호}_boundary.txt')도 지운다."""
    from UI.trans_view.chunk_log_ui import persist_chunk_result
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    (ai_dir / "2_boundary.txt").write_text("화 경계가 틀린 예전 번역", encoding="utf-8")
    (ai_dir / "3_boundary.txt").write_text("다른 청크", encoding="utf-8")
    persist_chunk_result({"ai_dir": str(ai_dir)}, 2, "다시 번역", SRC[1])
    assert not (ai_dir / "2_boundary.txt").exists()
    assert (ai_dir / "3_boundary.txt").exists()


def test_session_retry_failed_runs_one_at_a_time(app, monkeypatch):
    from UI.trans_view import chunk_log_ui as cl
    w = cl.ChunkSessionWidget("s", "번역", "t", {})
    try:
        w.set_chunks([{"idx": i, "source": s, "status": st}
                      for i, (s, st) in enumerate(zip(SRC, ["오류", "완료", "오류"]), 1)])
        started = []
        monkeypatch.setattr(w, "retry_chunk_direct", lambda idx: started.append(idx) or True)
        monkeypatch.setattr(w, "_persist_chunk_result", lambda idx, txt: None)
        w.retry_failed_chunks()
        assert started == [1] and not w.retry_failed_btn.isEnabled()
        w._on_direct_retry_finished(1, True, "ok", "")
        assert started == [1, 3]
        w._on_direct_retry_finished(3, False, "", "또 실패")
        assert w.retry_failed_btn.isEnabled() and "남은 실패 1" in w.retry_failed_btn.text()
    finally:
        w.deleteLater()


def test_epub_rebuild_keeps_failed_slots_from_json(tmp_path):
    """청크 파일이 없는 실패 청크(마지막 성공본)는 EPUB 재생성 때 저장 JSON에서 가져온다."""
    from trans.trans_ai.change_translator import _merge_with_saved_json
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    cu.update_failed(str(ai_dir), {2: SRC[1], 3: SRC[2]}, set())
    jp = tmp_path / "save.json"
    jp.write_text(json.dumps({"0": "a", "0-j": SRC[0], "1": "옛 성공 2", "1-j": SRC[1], "2": "옛 성공 3",
                              "2-j": SRC[2], "failed_chunks": [2, 3]}, ensure_ascii=False), encoding="utf-8")
    # 1: 정상 파일, 3: 원문이 바뀌기 전의 옛 파일(아직 실패 기록에 있음 → 믿지 않는다)
    parts, pairs = _merge_with_saved_json(str(jp), [(1, "a2"), (3, "옛 파일")], str(ai_dir))
    assert parts == ["a2", "옛 성공 2", "옛 성공 3"]
    assert pairs == [(1, "a2")]


def test_retry_during_run_is_not_reverted(run_env):
    """실행 중 청크 탭 다시하기로 성공한 청크는 실행이 끝날 때 실패로 되돌리지 않는다."""
    tmp_path, ai_dir, calls, fail = run_env
    fail.add(SRC[1])
    real_reconcile = pipeline._reconcile_retried

    def reconcile(ai, items, parts, failed_now, fail_times, ok_now):
        if 2 in failed_now:
            fail_times[2] = 0  # 실패 뒤에 사용자가 다시하기로 파일을 썼다
            cu.write_chunk_cache(f"{ai}/2.txt", "다시하기 성공", SRC[1])
        return real_reconcile(ai, items, parts, failed_now, fail_times, ok_now)

    pipeline._reconcile_retried = reconcile
    try:
        result, _ = _run(tmp_path, _items())
    finally:
        pipeline._reconcile_retried = real_reconcile
    assert "다시하기 성공" in result
    assert cu.load_failed(str(ai_dir)) == {}
    data = _json(tmp_path)
    assert data["1"] == "다시하기 성공" and "failed_chunks" not in data


def test_old_chunk_file_does_not_count_as_retry(run_env):
    tmp_path, ai_dir, calls, fail = run_env
    cu.write_chunk_cache(str(ai_dir / "2.txt"), "예전 성공", SRC[1])   # 실패 전부터 있던 파일
    fail.add(SRC[1])
    items = _items(on_error="json")
    _run(tmp_path, items)
    assert set(cu.load_failed(str(ai_dir))) == {2}


def test_single_retry_does_not_advance_queue(app, monkeypatch):
    from UI.trans_view import chunk_log_ui as cl
    w = cl.ChunkSessionWidget("s", "번역", "t", {})
    try:
        w.set_chunks([{"idx": i, "source": s, "status": "오류"} for i, s in enumerate(SRC, 1)])
        started = []
        monkeypatch.setattr(w, "retry_chunk_direct", lambda idx: started.append(idx) or True)
        monkeypatch.setattr(w, "_persist_chunk_result", lambda idx, txt: None)
        w.retry_failed_chunks()
        assert started == [1]
        w._on_direct_retry_finished(3, False, "", "따로 누른 다시하기")   # 차례 재번역이 기다리는 청크가 아님
        assert started == [1]
        w._on_direct_retry_finished(1, True, "ok", "")
        assert started == [1, 2]
    finally:
        w.deleteLater()

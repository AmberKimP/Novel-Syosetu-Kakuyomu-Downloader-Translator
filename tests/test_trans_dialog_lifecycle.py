"""번역창 생명주기·결과 보고: Esc 닫기 거부, 단일 창, 일부 실패 보고, 다중 번역 파일 건너뛰기."""
import os

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

import UI.trans_view.dialog as dlg_mod
import trans.trans_ai.novel_translator as nt

_app = QApplication.instance() or QApplication([])


@pytest.fixture
def no_popups(monkeypatch):
    calls = []
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, _n=name, **k: calls.append((_n, a)))
    monkeypatch.setattr(dlg_mod.TranslateDialog, "save_settings", lambda self: True)
    monkeypatch.setattr(dlg_mod, "open_folder", lambda *a: None)
    return calls


def test_esc_reject_refused_while_translating(no_popups):
    d = dlg_mod.TranslateDialog()
    d.show()
    d.is_trans = True
    d.reject()  # Esc 키 경로
    assert d.isVisible()
    assert no_popups and no_popups[-1][0] == "critical"
    d.is_trans = False
    d.reject()
    assert not d.isVisible()


def test_single_dialog_per_parent(no_popups):
    parent = QWidget()
    a = dlg_mod.open_translate_dialog(parent)
    b = dlg_mod.open_translate_dialog(parent)
    assert a is b
    a.is_trans = True
    a.file_path = "keep.txt"
    dlg_mod.open_translate_dialog(parent, ["other.txt"])  # 번역 중에는 목록을 바꾸지 않는다
    assert a.file_path == "keep.txt"
    a.is_trans = False
    a.hide()


def test_partial_result_is_warning_not_success(no_popups):
    d = dlg_mod.TranslateDialog()
    d.on_finished(True, "일부 미완료", "", "partial")
    assert no_popups[-1][0] == "warning"
    assert d.progress_bar.value() != 100


def test_stopped_is_information(no_popups):
    d = dlg_mod.TranslateDialog()
    d.on_finished(False, "번역이 중지 되었습니다.", "", "stopped")
    assert no_popups[-1][0] == "information"


def test_multi_skips_unreadable_file(tmp_path, monkeypatch):
    good = tmp_path / "good.txt"
    good.write_text("작품\n작가\n+---+\n본문", encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_bytes("作品".encode("shift_jis"))
    missing = tmp_path / "missing.json"

    monkeypatch.setattr(nt.config, "prepare_target_keys", lambda t: [])
    monkeypatch.setattr(nt, "_create_model_workers", lambda *a, **k: [])
    monkeypatch.setattr(nt.down.downin.base_data, "OUTFOLDER", str(tmp_path / "out"), raising=False)
    monkeypatch.setattr(nt, "_open_work", lambda *a, **k: None)
    monkeypatch.setattr(nt, "_plan_items", lambda *a, **k: ["item"])
    seen = {}

    async def fake_batch(jobs, **k):
        seen["titles"] = [j.title for j in jobs]
        return []

    monkeypatch.setattr(nt, "run_multi_translation_batch", fake_batch)
    logs = []
    nt.TransAi_Multi(
        [{"path": str(bad), "title": ""}, {"path": str(missing), "title": ""}, {"path": str(good), "title": ""}],
        log_callback=logs.append)
    assert len(seen["titles"]) == 1
    assert sum("건너뜀" in m for m in logs) == 2


def _run_thread(tmp_path, monkeypatch, fail_idx):
    import types
    import main.thread_pyqt as tp
    src = tmp_path / "a.txt"
    src.write_text("작품\n작가\n+---+\n본문", encoding="utf-8")
    monkeypatch.setattr(tp, "DOWN", types.SimpleNamespace(
        downin=types.SimpleNamespace(base_data=types.SimpleNamespace(OUTFOLDER=str(tmp_path))),
        epub_out_dir=lambda base, translated: os.path.join(base, "epub", "번역" if translated else "")))

    def fake_all(text, chunk_callback=None, **k):
        for i in (1, 2):
            st = "오류" if i in fail_idx else "완료"
            chunk_callback({"type": "status", "session_id": "s", "idx": i, "status": st})
        return str(tmp_path / "out.json")

    monkeypatch.setattr(tp.trans_ai, "TransAi_All", fake_all)
    t = tp.TranslateThread(str(src), "m", (15,), (0.1,), (1,), 5000, dicts={},
                           check=lambda: False, check_i=lambda: False, br_start=(0,), isno_x=(False,))
    got = []
    t.finished_signal.connect(lambda *a: got.append(a))
    t.run()  # 같은 스레드에서 직접 실행
    return got[-1]


def test_thread_reports_partial_on_failed_chunks(tmp_path, monkeypatch):
    success, msg, _, status = _run_thread(tmp_path, monkeypatch, fail_idx={2})
    assert success and status == "partial" and "실패한 청크 1개" in msg


def test_thread_reports_done_without_failures(tmp_path, monkeypatch):
    success, _, _, status = _run_thread(tmp_path, monkeypatch, fail_idx=set())
    assert success and status == "done"


def test_model_status_goes_to_log_while_translating(no_popups):
    d = dlg_mod.TranslateDialog()
    d.status_label.setText("3/10 청크 완료")
    d.is_trans = True
    d.model_panel.status_requested.emit("모델 조회 실패")
    assert d.status_label.text() == "3/10 청크 완료"
    d.is_trans = False


def test_start_failure_restores_state(no_popups, monkeypatch, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("작품\n작가\n+---+\n본문", encoding="utf-8")
    d = dlg_mod.TranslateDialog()
    # 빈 용어집 자동 생성(기본 켜짐)은 번역 시작 전에 따로 돈다: 이 테스트는 번역 시작 흐름만 본다
    d.settings_panel.auto_glossary_check.setChecked(False)
    d.preselect_files([str(src)])
    monkeypatch.setattr(d.model_panel, "get_active_model_config", lambda: {
        "model": "m", "rpm": 15, "temperature": 0.1, "concurrency": 1, "br_start": 0,
        "isno_x": False, "ai_target": 0})
    monkeypatch.setattr(dlg_mod.trans_ai.config, "prepare_target_keys", lambda t: None)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(dlg_mod, "TranslateThread", boom)
    d.start_translate()
    assert not d.is_trans and d.start_btn.isEnabled() and d.start_btn.text() == "번역 시작"


def test_start_blocked_without_api_key(no_popups, monkeypatch, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("작품\n작가\n+---+\n본문", encoding="utf-8")
    d = dlg_mod.TranslateDialog()
    # 빈 용어집 자동 생성(기본 켜짐)은 번역 시작 전에 따로 돈다: 이 테스트는 번역 시작 흐름만 본다
    d.settings_panel.auto_glossary_check.setChecked(False)
    d.preselect_files([str(src)])
    monkeypatch.setattr(d.model_panel, "get_active_model_config", lambda: {
        "model": "m", "rpm": 15, "temperature": 0.1, "concurrency": 1, "br_start": 0,
        "isno_x": False, "ai_target": 0})
    monkeypatch.setattr(dlg_mod.trans_ai.config, "prepare_target_keys", lambda t: "Gemini")
    started = []
    monkeypatch.setattr(dlg_mod, "TranslateThread", lambda *a, **k: started.append(1))
    d.start_translate()
    assert not started and not d.is_trans
    assert no_popups[-1][0] == "warning" and "API 키" in no_popups[-1][1][2]


def test_japanese_check_no_detection_is_no_change():
    from trans.trans_check_jp.check_code import JapaneseCheckCode
    assert JapaneseCheckCode({"json_path": "x", "items": [{"original_text": "한국어만"}]}, lambda m: None) is False


def test_drop_adds_to_list(no_popups, tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    for p in (a, b):
        p.write_text("작품\n", encoding="utf-8")
    d = dlg_mod.TranslateDialog()
    d.preselect_files([str(a)])
    d.file_panel.add_files([str(b)])
    assert len(d.file_entries) == 2


def test_settings_locked_during_translation(no_popups, monkeypatch, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("작품\n작가\n+---+\n본문", encoding="utf-8")
    d = dlg_mod.TranslateDialog()
    # 빈 용어집 자동 생성(기본 켜짐)은 번역 시작 전에 따로 돈다: 이 테스트는 번역 시작 흐름만 본다
    d.settings_panel.auto_glossary_check.setChecked(False)
    d.preselect_files([str(src)])
    monkeypatch.setattr(d.model_panel, "get_active_model_config", lambda: {
        "model": "m", "rpm": 15, "temperature": 0.1, "concurrency": 1, "br_start": 0,
        "isno_x": False, "ai_target": 0})
    monkeypatch.setattr(dlg_mod.trans_ai.config, "prepare_target_keys", lambda t: None)

    class FakeThread:
        def __init__(self, *a, **k):
            class S:
                def connect(self, *a, **k): pass
            self.progress_changed = self.log_changed = self.chunk_changed = self.finished_signal = S()
        def start(self): pass

    monkeypatch.setattr(dlg_mod, "TranslateThread", FakeThread)
    d.start_translate()
    sp = d.settings_panel
    assert d.is_trans
    assert not d.model_panel.isEnabled() and not d.save_all_btn.isEnabled()
    assert not sp.params_page.isEnabled() and not sp.api_page.isEnabled() and not sp.preset_load_btn.isEnabled()
    assert sp.dictionary_btn.isEnabled() and sp.preset_save_btn.isEnabled()  # 용어집 편집·프리셋 저장은 그대로

    d.on_finished(False, "번역이 중지 되었습니다.", "", "stopped")
    assert d.model_panel.isEnabled() and d.save_all_btn.isEnabled()
    assert sp.params_page.isEnabled() and sp.api_page.isEnabled() and sp.preset_load_btn.isEnabled()

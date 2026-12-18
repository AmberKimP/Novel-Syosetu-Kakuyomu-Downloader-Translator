from app_state import state

import os
import re
import threading
from typing import Optional

from PySide6.QtCore import QObject, QThread, Signal
from ai import AiRoute, AiTarget
import find.findsyou as findsyou
from recommend.suggestion import NovelRecommender
from trans.trans import Translator
import trans.trans_ai as trans_ai
from trans.trans_check_jp import JapaneseCheckCode
from trans.trans_ai_utils import inspect_json_japanese

DOWN = None
STOP_CLICK = False


class ClickWatcher(QObject):
    update_address = Signal(str)
    add_address = Signal()

    def __init__(self):
        super().__init__()
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop_event.is_set():
            if STOP_CLICK:
                break
            if findsyou.detail_ui.click:
                url = findsyou.detail_ui.click_plus_url
                findsyou.detail_ui.click = False
                self.update_address.emit(url)
                self.add_address.emit()
            self.stop_event.wait(0.05)

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=1)
        self.thread = None


class DownloadThread(QThread):
    # (성공 여부, 오류 메시지, 결과 dict: ok/failed/errors/last/out_txt — 실패면 None)
    finished_signal = Signal(bool, str, object)

    def __init__(self, site_url, start, end, label, title, act_massage, raw_title):
        super().__init__()
        self.cancel_event = threading.Event()
        self.site_url = site_url
        self.start_num = start
        self.end_num = end
        self.label = label
        self.title = title
        self.act_massage = act_massage
        self.raw_title = raw_title

    def run(self):
        try:
            result = DOWN.downin.Download(self.site_url, self.start_num, self.end_num, self.label, self.title,
                                          self.raw_title, self.act_massage, cancel_event=self.cancel_event)
            self.finished_signal.emit(True, "", result)
        except Exception as e:
            # 중지면 결과에 cancelled 를 담아 오류 창을 띄우지 않게 한다
            self.finished_signal.emit(False, str(e), {"cancelled": True} if self.cancel_event.is_set() else None)

    def cancel(self):
        """다운로드를 중지한다. 요청 중인 화가 끝나기를 기다리지 않고 곧 finished_signal 이 온다."""
        self.cancel_event.set()


class TitleFetchThread(QThread):
    """작품 추가 시 제목 조회(사이트 요청 + Papago 번역)를 GUI 스레드 밖에서 한다 (리뷰 H6).
    하멜른은 403 이면 브라우저 우회까지 하므로 GUI 스레드에서 하면 창이 멈춘다."""
    # (주소, 제목 — 실패면 빈 문자열)
    title_ready = Signal(str, str)

    def __init__(self, site_url):
        super().__init__()
        self.site_url = site_url

    def run(self):
        try:
            title = (DOWN.downin.CheckTitle(self.site_url) or "").strip()
        except Exception as e:
            print(f"제목 확인 실패 ({self.site_url}): {e}")
            title = ""
        if title == "error":
            title = ""
        self.title_ready.emit(self.site_url, title)


class EpubConvertThread(QThread):
    finished_signal = Signal(bool, str, str)

    def __init__(self, txt_paths):
        super().__init__()
        self.txt_paths = txt_paths

    def run(self):
        try:
            for path in self.txt_paths:
                DOWN.create_epub_from_merged_txt(path)

            translated = bool(self.txt_paths) and all(DOWN.is_translated_txt(p) for p in self.txt_paths)
            output_dir = DOWN.epub_out_dir(DOWN.downin.base_data.OUTFOLDER, translated)
            self.finished_signal.emit(True, "EPUB 변환이 완료되었습니다.", output_dir)
        except Exception as e:
            self.finished_signal.emit(False, str(e), "")


class FetchNewNumberWorker(QThread):
    finished = Signal(tuple)
    _semaphore = threading.Semaphore(10)

    def __init__(self, site_url, use_have=False, check_completed=False):
        super().__init__()
        self.site_url = site_url
        self.use_have = use_have
        self.check_completed = check_completed

    def run(self):
        try:
            with FetchNewNumberWorker._semaphore:
                if self.use_have:
                    num, time, completed = DOWN.downin.new_status(self.site_url, self.check_completed)
                    self.finished.emit((str(num), time, completed))
                else:
                    num = DOWN.downin.new_number(self.site_url)
                    self.finished.emit((str(num), ""))
        except Exception:
            self.finished.emit(("오류", ""))


class TranslateThread(QThread):
    progress_changed = Signal(int, int, str)
    log_changed = Signal(str)
    chunk_changed = Signal(dict)
    # success, message, output_dir, status ('done' | 'partial' | 'incomplete' | 'stopped' | 'error')
    finished_signal = Signal(bool, str, str, str)

    def __init__(
        self,
        file_path,
        model_name,
        rpm,
        temperature,
        max_concurrent,
        max_chars,
        dicts,
        check,
        check_i,
        br_start,
        isno_x,
        thinking_budget=None,
        ai_target=None,
        session_id=None,
        work_key=None
    ):
        super().__init__()
        self.work_key = work_key  # 단일 파일 번역: 용어집과 같은 작품 키 (화 캐시 공유)
        self.file_path = file_path
        self.model_name = model_name
        self.rpm = rpm
        self.temperature = temperature
        self.max_concurrent = max_concurrent
        self.max_chars = max_chars
        self.dict = dicts
        self.check = check
        self.check_i = check_i
        self.br_start = br_start
        self.isno_x = isno_x
        self.thinking_budget = thinking_budget
        self.ai_target = ai_target
        self.session_id = session_id

    def _run_auto_check_for_json(self, json_path):
        F = bool(json_path) and str(state.get("minedown_setting_auto_check", False)).lower() in ("true", "1")
        if not F:
            return False
        self.log_changed.emit(f"일본어 잔존 자동 검사 및 수정 시작: {os.path.basename(json_path)}")
        result = inspect_json_japanese(json_path, ratio_threshold=0.0, char_count_threshold=1)
        is_change = JapaneseCheckCode(result, self.log_changed.emit,
                                      check=lambda: bool(self.check() or self.check_i()))
        if is_change:
            try:
                import json as _json
                from trans.trans_ai.change_translator import _find_backup_dir
                bdir = _find_backup_dir(json_path, self.max_chars)
                if bdir and os.path.isdir(bdir) and os.path.isfile(json_path):
                    with open(json_path, "r", encoding="utf-8") as jf:
                        jdata = _json.load(jf)
                    from trans.trans_ai.chunk_utils import is_failure_text, FAILED_KEY
                    failed = {int(x) for x in (jdata.get(FAILED_KEY) or []) if str(x).isdigit()}
                    for k, v in jdata.items():
                        # 실패 청크(실패 표시·마지막 성공본)는 청크 파일로 쓰지 않는다: 쓰면 다음 번역 때 '완료'로 보고 건너뛴다
                        if (str(k).isdigit() and isinstance(v, str)
                                and int(k) + 1 not in failed and not is_failure_text(v)):
                            cpath = os.path.join(bdir, f"{int(k) + 1}.txt")
                            with open(cpath, "w", encoding="utf-8") as cf:
                                cf.write(v)
            except Exception as sync_err:
                self.log_changed.emit(f"백업 폴더 동기화 경고: {sync_err}")
        return is_change

    def run(self):
        try:
            def progress(done, total, message):
                self.progress_changed.emit(done, total, message)  # 로그에는 청크별 완료 줄이 따로 남는다

            # 최종 실패한 청크 (번역기는 실패 청크를 '[번역 실패]' 표시나 원문으로 채우고 결과를 만든다)
            failed_chunks = set()

            def on_chunk(event):
                if isinstance(event, dict) and event.get("type") == "status":
                    key = (event.get("session_id"), event.get("idx"))
                    if event.get("status") == "오류":
                        failed_chunks.add(key)
                    elif event.get("status") == "완료":
                        failed_chunks.discard(key)
                self.chunk_changed.emit(event)

            is_multi = isinstance(self.file_path, (list, tuple))
            self.log_changed.emit("=" * 60)
            if is_multi:
                self.log_changed.emit(f"다중 파일 ({len(self.file_path)}개)")
                for entry in self.file_path:
                    ep = entry["path"] if isinstance(entry, dict) else entry
                    self.log_changed.emit(f" - {ep}")
            else:
                self.log_changed.emit(f"파일: {self.file_path}")
            def _v(value):
                # 모델별 값은 튜플로 들어온다: '(15,)'처럼 찍히지 않게 풀어서 쓴다
                if isinstance(value, (list, tuple)):
                    return ', '.join(str(v) for v in value)
                return value
            self.log_changed.emit(f"모델: {_v(self.model_name)}")
            self.log_changed.emit(f"RPM: {_v(self.rpm)}")
            self.log_changed.emit(f"Temperature: {_v(self.temperature)}")
            self.log_changed.emit(f"동시 작업수: {_v(self.max_concurrent)}")
            self.log_changed.emit(f"청크 글자수: {_v(self.max_chars)}")
            self.log_changed.emit(f"추론: {_v(self.thinking_budget)}")
            self.log_changed.emit("번역 작업 시작")
            self.log_changed.emit("=" * 60)
            
            json = ""
            multi_saved = []

            if is_multi:
                file_entries = [
                    e if isinstance(e, dict) else {"path": e, "title": ""}
                    for e in self.file_path
                ]
                dicts_by_title = self.dict if isinstance(self.dict, dict) else {}

                def _on_multi_file_done(json_path):
                    if not self.check():
                        self._run_auto_check_for_json(json_path)

                multi_saved = trans_ai.TransAi_Multi(
                    file_entries,
                    max_chars=self.max_chars,
                    model_name=self.model_name,
                    rpm=self.rpm,
                    temperature=self.temperature,
                    max_concurrent=self.max_concurrent,
                    progress_callback=progress,
                    log_callback=self.log_changed.emit,
                    dicts_by_title=dicts_by_title,
                    check=self.check,
                    check_i=self.check_i,
                    br_start=self.br_start,
                    isno_x=self.isno_x,
                    thinking_budget=self.thinking_budget,
                    ai_target=self.ai_target,
                    session_id=self.session_id,
                    chunk_callback=on_chunk,
                    on_file_completed=_on_multi_file_done
                )
            elif self.file_path.lower().endswith(".json"):
                self.log_changed.emit("JSON 파일 감지 → 복원/재번역 모드")

                json = trans_ai.TransAi_From_Json(
                    self.file_path,
                    model_name=self.model_name,
                    rpm=self.rpm,
                    temperature=self.temperature,
                    max_concurrent=self.max_concurrent,
                    progress_callback=progress,
                    log_callback=self.log_changed.emit,
                    dicts=self.dict,
                    check=self.check,
                    check_i=self.check_i,
                    br_start=self.br_start,
                    isno_x=self.isno_x,
                    thinking_budget=self.thinking_budget,
                    ai_target=self.ai_target,
                    session_id=self.session_id,
                    chunk_callback=on_chunk
                )

            else:
                self.log_changed.emit("TXT 파일 감지 → 전체 번역 모드")

                with open(self.file_path, "r", encoding="utf-8-sig") as f:  # BOM 제거 (작품명·머리줄 감지)
                    text = f.read()

                first_line = text.splitlines()[0].strip() if text.splitlines() else ""
                if first_line and set(first_line) == {"="}:
                    filepath = self.file_path
                    ff = os.path.basename(os.path.dirname(filepath))
                    filename = os.path.splitext(os.path.basename(filepath))[0]
                    if filename.startswith("["):
                        s = re.sub(r"^\[.*?[\]\"'\)]\s*", "", filename)
                    else:
                        s = filename
                    result = f"{ff}\n{s}\n(raw)\n+---+\n"
                    text = result + text

                json = trans_ai.TransAi_All(
                    text,
                    max_chars=self.max_chars,
                    model_name=self.model_name,
                    rpm=self.rpm,
                    temperature=self.temperature,
                    max_concurrent=self.max_concurrent,
                    progress_callback=progress,
                    log_callback=self.log_changed.emit,
                    dicts=self.dict,
                    check=self.check,
                    check_i=self.check_i,
                    br_start=self.br_start,
                    isno_x=self.isno_x,
                    thinking_budget=self.thinking_budget,
                    ai_target=self.ai_target,
                    session_id=self.session_id,
                    chunk_callback=on_chunk,
                    work_key=self.work_key
                )

            # 번역기가 결과를 못 만들었는데(크레딧 소진·비용 상한·오류로 남은 청크) 사용자가 멈춘 것도 아니면
            # '완료'가 아니라 '미완료'로 알린다
            incomplete = (not multi_saved) if is_multi else (json == "")
            if not self.check() and incomplete:
                self.log_changed.emit("=" * 60)
                self.log_changed.emit("번역 미완료: 처리되지 않은 청크가 있습니다 (위 로그의 중지·오류 원인 확인)")
                self.log_changed.emit("같은 설정으로 다시 실행하면 완료된 청크는 건너뛰고 이어서 번역합니다.")
                self.log_changed.emit("=" * 60)
                self.finished_signal.emit(
                    False, "번역이 끝나지 않았습니다. 로그에서 원인(API 키·파일 읽기 오류·크레딧 소진·비용 상한 등)을 확인한 뒤 다시 실행하세요.",
                    "", "incomplete")
            elif not self.check():
                if not is_multi and json != "":
                    if self._run_auto_check_for_json(json):
                        trans_ai.Change_file(json, self.max_chars, self.check, self.check_i)
                        self.log_changed.emit("일본어 자동 수정 후 EPUB 재생성 완료")

                output_dir = DOWN.epub_out_dir(DOWN.downin.base_data.OUTFOLDER, True)
                problems = []
                if failed_chunks:
                    problems.append(f"실패한 청크 {len(failed_chunks)}개")
                if is_multi:
                    unfinished = len(file_entries) - len(set(multi_saved))
                    if unfinished > 0:
                        problems.append(f"끝나지 않은 파일 {unfinished}개 / 전체 {len(file_entries)}개")
                self.log_changed.emit("=" * 60)
                if problems:
                    summary = ", ".join(problems)
                    self.log_changed.emit(f"번역 일부 미완료: {summary}")
                    self.log_changed.emit(f"출력 폴더: {output_dir}")
                    self.log_changed.emit("=" * 60)
                    self.finished_signal.emit(
                        True,
                        f"번역이 끝났지만 일부가 완료되지 않았습니다 ({summary}).\n"
                        "결과물에 '[번역 실패]' 표시나 원문이 남아 있을 수 있습니다.\n"
                        "로그에서 원인을 확인한 뒤 같은 설정으로 다시 실행하면 남은 부분을 다시 번역합니다.",
                        output_dir, "partial")
                else:
                    self.log_changed.emit("번역 완료")
                    self.log_changed.emit(f"출력 폴더: {output_dir}")
                    self.log_changed.emit("=" * 60)
                    self.finished_signal.emit(True, "번역이 완료되었습니다.", output_dir, "done")

            else:
                self.log_changed.emit("=" * 60)
                self.log_changed.emit("번역 중지")
                self.log_changed.emit("=" * 60)
                self.finished_signal.emit(False, "번역이 중지 되었습니다.", "", "stopped")

        except Exception as e:
            import traceback
            error_text = traceback.format_exc()
            self.log_changed.emit("=" * 60)
            self.log_changed.emit("번역 중 오류 발생")
            self.log_changed.emit(error_text)
            self.log_changed.emit("=" * 60)
            self.finished_signal.emit(False, str(e), "", "error")


class ModelLoadThread(QThread):
    # QThread.finished 를 가리지 않도록 다른 이름을 쓴다 (스레드 종료 감지는 기본 finished 로)
    models_loaded = Signal(list, str)

    def __init__(self, api_key: str, ai_target: Optional[int] = None):
        super().__init__()
        self.api_key = api_key
        self.ai_target = ai_target

    def run(self):
        try:
            model_names = AiRoute.fetch_models(api_key=self.api_key, target=self.ai_target)
            self.models_loaded.emit(model_names, "")
        except Exception as e:
            self.models_loaded.emit([], str(e))


class GlossaryExtractThread(QThread):
    log_signal = Signal(str)
    chunk_signal = Signal(dict)
    finished_signal = Signal(dict, str)

    def __init__(self, all_text, paserent, chunk, model, rpm, parent=None, ai_target=None, session_id=None, check=None, max_chunks=None, concurrency=1, scope_note=None):
        super().__init__(parent)
        self.all_text = all_text
        self.paserent = paserent
        self.scope_note = scope_note   # 실제 분석 범위 문구 (앞부분만 잘라 넘긴 경우: '분석 비율 100%'가 원문 전체로 읽히지 않게)
        self.max_chunks = max_chunks
        self.concurrency = concurrency
        self.chunk = chunk
        self.model = model
        self.rpm = rpm
        self.ai_target = ai_target
        self.session_id = session_id
        self.check = check
        self.complete = False   # 모든 청크를 읽었는가 (중지됐을 때 결과를 저장해도 되는지 판단)

    def run(self):
        try:
            def log_callback(text):
                self.log_signal.emit(str(text))

            if self.scope_note:
                scope_text = self.scope_note
            elif self.max_chunks is None:
                scope_text = f"분석 비율: {self.paserent}%"
            else:
                scope_text = f"분석 청크 수: {self.max_chunks}"
            self.log_signal.emit(
                f"AI 용어집 분석 시작 / {scope_text} / 청크: {self.chunk} / 동시 작업 수: {self.concurrency}"
            )

            result = trans_ai.extract_glossary(
                self.all_text,
                max_chunks=self.max_chunks,
                concurrency=self.concurrency,
                paserent=self.paserent,
                chunk=self.chunk,
                log_callback=log_callback,
                model=self.model,
                RPM=self.rpm,
                ai_target=self.ai_target,
                session_id=self.session_id,
                check=self.check,
                chunk_callback=self.chunk_signal.emit
            )

            if not isinstance(result, dict):
                result = {}
            self.complete = bool(getattr(result, "complete", False))

            self.finished_signal.emit(result, "")

        except Exception as e:
            self.finished_signal.emit({}, str(e))


# 실행 중인 용어집 스레드 강한 참조 (다이얼로그가 닫혀도 완료 전 파괴 방지)
_running_glossary_threads = set()


def start_glossary_thread(thread):
    """부모 없는 GlossaryExtractThread를 finished 시점까지 유지하며 시작한다."""
    _running_glossary_threads.add(thread)

    def _cleanup():
        _running_glossary_threads.discard(thread)
        thread.deleteLater()

    thread.finished.connect(_cleanup)
    thread.start()


class TitleTranslateWorker(QThread):
    finished = Signal(str)

    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def run(self):
        try:
            res = Translator(self.text, True)
            self.finished.emit(res)
        except Exception:
            self.finished.emit(self.text)


class RecommendWorker(QThread):
    log_signal = Signal(str, str)
    finished_signal = Signal(dict)
    error_signal = Signal(str)

    def __init__(
        self,
        api_key: str,
        model: str,
        condition: str,
        top_k: int,
        user_data: dict,
        ai_target: Optional[int] = None,
        session_id: Optional[str] = None,
        check=None,
        conversation_history=None,
        more_context=None
    ):
        super().__init__()
        self.more_context = more_context   # 있으면 새 추천 대신 앞선 추천의 다음 순위 작품을 고른다
        self.api_key = api_key
        self.model = model
        self.condition = condition
        self.top_k = top_k
        self.user_data = user_data
        self.ai_target = ai_target
        self.session_id = session_id
        self.check = check
        self.conversation_history = list(conversation_history) if conversation_history else []
        self.recommender = None

    def run(self):
        try:
            if NovelRecommender is None:
                raise RuntimeError("NovelRecommender 모듈을 찾을 수 없습니다.")

            def log_callback(l_type: str, text: str):
                self.log_signal.emit(l_type, str(text))

            recommender = NovelRecommender(
                api_key=self.api_key,
                model=self.model,
                user_data=self.user_data,
                log=log_callback,
                ai_target=self.ai_target,
                conversation_history=self.conversation_history,
                check=self.check,
                session_id=self.session_id
            )
            self.recommender = recommender

            if self.more_context is not None:
                result = recommender.run_more(self.more_context, top_k=self.top_k)
            else:
                result = recommender.run_recommendation(
                    top_k=self.top_k,
                    user_custom_prompt=self.condition
                )
            self.finished_signal.emit(result)

        except Exception as e:
            self.error_signal.emit(str(e))
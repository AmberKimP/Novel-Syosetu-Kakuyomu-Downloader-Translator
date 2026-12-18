"""[10] 용어집 탭 '번역 시작 시 빈 용어집 자동 생성': 용어가 없는 작품마다 AI 용어집 추출을 차례로 돌려 저장한다.

청크 글자수·동시 작업 수를 주지 않으면 [21] AI 용어집 추가 창의 기본값(default_ai_values)을 쓴다.
주면(번역창의 청크 글자수·동시 작업) 번역 시작 때 한꺼번에 번역될 앞부분(청크 글자수 x (동시 작업 수 + 1))만 분석한다.
창 없이 바로 저장한다.
한 번에 한 작품씩 돌린다(동시에 여러 작품을 돌리면 요청 속도 제한에 걸리기 쉽다).
"""
import threading
import uuid

from PySide6.QtCore import QObject, QTimer, Signal

from ai.models.playground import PlaygroundModel
from main.thread_pyqt import GlossaryExtractThread, start_glossary_thread
from system.debug_log import get_logger
from system import events
from system.load_save import update_data
from glossary.trans_glossary import default_ai_values, read_source_text

try:
    from shiboken6 import isValid as _is_valid
except Exception:  # pragma: no cover
    def _is_valid(_obj):
        return True

logger = get_logger("glossary")


MIN_AUTO_CHUNK = 1000  # 번역 청크 글자수가 이보다 작아도 추출은 이 크기로 나눈다 (작으면 요청 수만 늘고 프롬프트 비용이 커진다)


def first_batch_text(text, chunk_size, concurrency):
    """번역을 시작하면 한꺼번에 번역되는 앞부분: 처음 (동시 작업 수 + 1)개 청크의 원문과 청크 글자수.

    이 청크들은 동시에 번역되어 서로의 새 용어(번역 중 자동 추가)를 기다리지 않는다. 같은 이름이 청크마다
    다르게 번역되지 않도록, 번역 전에 바로 이 부분에서 용어를 뽑는다(작품 전체에서 골라 뽑지 않는다).
    + 1: 첫 청크들이 끝나기 전에 시작되는 다음 청크까지 포함한다."""
    from glossary.glossary_text import _split_glossary_text
    chunk = max(MIN_AUTO_CHUNK, int(chunk_size))
    chunks = _split_glossary_text(text, chunk)[:max(1, int(concurrency or 1)) + 1]
    return ''.join(chunks), chunk


def save_new_terms(key, terms):
    """key 용어집에 terms 를 더해 저장한다. 이미 있는 용어는 건드리지 않는다.

    반환: (저장된 전체 용어집 또는 None=더할 것이 없어 저장 안 함, 새로 더한 수).
    파일 저장에 실패하면 OSError.
    """
    out = {}

    def _apply(data):
        if not isinstance(data.get('dictionary'), dict):
            data['dictionary'] = {}
        cur = data['dictionary'].get(key)
        cur = dict(cur) if isinstance(cur, dict) else {}
        added = 0
        for src, dst in (terms or {}).items():
            src, dst = str(src).strip(), str(dst).strip()
            if src and dst and src not in cur:
                cur[src] = dst
                added += 1
        if not added:
            return False  # 저장하지 않는다
        data['dictionary'][key] = cur
        out['full'] = dict(cur)
        return added

    added = update_data(_apply)
    return out.get('full'), (added or 0)


class GlossaryAutoRunner(QObject):
    """jobs: [(용어집 키, 표시 이름, 원문 파일 경로들)]. start() 후 하나씩 처리한다."""
    log = Signal(str)
    progress = Signal(int, int, str)     # 지금 번호(1부터), 전체 수, 작품 이름
    saved = Signal(str, dict)            # 용어집 키, 저장된 전체 용어집
    chunk = Signal(dict)                 # 청크 진행(로그 패널의 청크 창용)
    finished = Signal(dict)              # 결과 요약

    def __init__(self, jobs, model, rpm, ai_target, parent=None, chunk_size=None, concurrency=None):
        super().__init__(parent)
        self.chunk_size = chunk_size
        self.concurrency = concurrency
        self.jobs = list(jobs)
        self.model = model
        self.rpm = rpm
        self.ai_target = ai_target
        self.index = 0
        self.cancelled = False
        self.running = False
        self.extract_thread = None
        self.session_id = None
        self.current = None
        self.result = {'ok': [], 'empty': [], 'failed': [], 'skipped': [], 'cancelled': False}

    # ----- 제어 -----
    def start(self):
        self.running = True
        logger.info("빈 용어집 자동 생성 시작: %d개 작품, model=%s target=%s",
                    len(self.jobs), self.model, self.ai_target)
        self._next()

    def cancel(self):
        if not self.running or self.cancelled:
            return
        self.cancelled = True
        events.emit("stop.req", what="glossary_auto", sid=self.session_id)
        events.snapshot("stop.req")
        from system.trans_log import waiting_note
        note = waiting_note()
        self.log.emit('[용어집 자동 생성] 중지: 진행 중이던 작품은 결과를 끝까지 받았을 때만 저장하고 멈춥니다 (끝난 작품은 저장됨).'
                      + (f' —{note}' if note else ''))
        sid = self.session_id
        if sid:
            threading.Thread(target=PlaygroundModel.force_stop_session, args=(sid,), daemon=True).start()
        if self.extract_thread is None:
            self._finish()

    def is_cancelled(self):
        return self.cancelled

    # ----- 진행 -----
    def _next(self):
        if self.cancelled or self.index >= len(self.jobs):
            self._finish()
            return
        key, name, paths = self.jobs[self.index]
        self.index += 1
        self.current = (key, name)
        self.progress.emit(self.index, len(self.jobs), name)

        text = read_source_text(paths, self.log.emit)
        if not text.strip():
            self.log.emit(f'[용어집 자동 생성] {name}: 분석할 원문이 없어 건너뜁니다.')
            self.result['skipped'].append(name)
            events.emit("glossary_auto.done", sid=None, work=events.ref("work", name), result='skipped', terms=0)
            QTimer.singleShot(0, self._next)
            return

        scope_note = None
        if self.chunk_size:
            # 번역창 청크 글자수 x (동시 작업 수 + 1): 번역 시작 때 한꺼번에 번역될 앞부분만 통째로 분석한다
            full_len = len(text)
            text, chunk = first_batch_text(text, self.chunk_size, self.concurrency)
            if len(text) < full_len:
                scope_note = (f"분석 범위: 앞부분 {len(text):,}자 (전체 {full_len:,}자 중 {len(text) * 100 // max(1, full_len)}%, "
                              f"번역 시작 때 함께 번역되는 청크). 뒷부분 용어는 번역 중 새 용어로 추가됩니다")
            # 앞부분 청크(동시 작업 수 + 1개)를 한 차례에 모두 보낸다
            max_chunks, concurrency = None, max(1, int(self.concurrency or 1)) + 1
        else:
            max_chunks, chunk, concurrency = default_ai_values(len(text))
        self.session_id = f"glossary_auto_{uuid.uuid4().hex[:8]}"
        th = GlossaryExtractThread(
            text, 100, chunk, self.model, self.rpm, None,
            ai_target=self.ai_target, session_id=self.session_id, check=self.is_cancelled,
            max_chunks=max_chunks, concurrency=concurrency, scope_note=scope_note,
        )
        th.log_signal.connect(lambda t, n=name: self.log.emit(f'[AI 용어집] {n}: {t}'))
        th.chunk_signal.connect(self.chunk.emit)
        th.finished_signal.connect(self._on_done)
        self.extract_thread = th
        logger.info("빈 용어집 자동 생성: %s (%d/%d) 청크 수=%s 청크=%s 동시=%s 원문=%d자",
                    name, self.index, len(self.jobs), max_chunks if max_chunks is not None else "전체",
                    chunk, concurrency, len(text))
        events.emit("glossary_auto.job", sid=self.session_id, work=events.ref("work", name),
                    n=self.index, of=len(self.jobs), model=self.model, chars=len(text),
                    max_chunks=max_chunks, chunk=chunk, conc=concurrency)
        start_glossary_thread(th)

    def _on_done(self, glossary, error):
        if not _is_valid(self):
            return
        th, self.extract_thread = self.extract_thread, None
        complete = bool(th is not None and getattr(th, 'complete', False))
        sid, self.session_id = self.session_id, None
        if sid:
            threading.Thread(target=PlaygroundModel.close_session, args=(sid,), daemon=True).start()
        key, name = self.current
        n_ok, n_failed = len(self.result['ok']), len(self.result['failed'])
        if self.cancelled:
            # 중지 직후에 모든 청크 응답이 도착했으면 버리지 않는다 (2026-12-14 로그: 중지 3초 뒤 45개 완성분을 버림).
            # 일부만 받은 결과는 저장하지 않는다: 저장하면 그 작품은 다음 자동 생성에서 빠진다
            if complete and not error and glossary:
                self._save(key, name, glossary)
            self._emit_done(sid, name, 'ok' if len(self.result['ok']) > n_ok else 'cancelled', glossary)
            self._finish()
            return
        if error:
            self.log.emit(f'[용어집 자동 생성] {name}: 추출 실패 ({error})')
            self.result['failed'].append(name)
            outcome = 'failed'
        elif not glossary:
            self.log.emit(f'[용어집 자동 생성] {name}: 추출된 용어가 없습니다.')
            self.result['empty'].append(name)
            outcome = 'empty'
        else:
            self._save(key, name, glossary)
            outcome = 'failed' if len(self.result['failed']) > n_failed else 'ok'
        self._emit_done(sid, name, outcome, glossary, error)
        QTimer.singleShot(0, self._next)

    def _emit_done(self, sid, name, result, glossary, error=None):
        """작품 하나가 끝났음을 이벤트 로그에 남긴다: glossary_auto.job 의 시작 줄과 같은 sid 로 짝을 이룬다."""
        events.emit("glossary_auto.done", sid=sid, work=events.ref("work", name), result=result,
                    terms=len(glossary or {}), error=str(error)[:200] if error else None)

    def _save(self, key, name, glossary):
        try:
            full, added = save_new_terms(key, glossary)
        except OSError as e:
            self.log.emit(f'[용어집 자동 생성] {name}: 저장 실패 ({e})')
            self.result['failed'].append(name)
        else:
            self.log.emit(f'[용어집 자동 생성] {name}: 추출 {len(glossary)}개 / 새로 추가 {added}개')
            self.result['ok'].append(name)
            if full is not None:
                self.saved.emit(key, full)

    def _finish(self):
        if not self.running:
            return
        self.running = False
        self.result['cancelled'] = self.cancelled
        logger.info("빈 용어집 자동 생성 종료: %s", self.result)
        events.emit("glossary_auto.end", ok=len(self.result['ok']), empty=len(self.result['empty']),
                    failed=len(self.result['failed']), skipped=len(self.result['skipped']),
                    cancelled=self.cancelled, jobs=len(self.jobs))
        self.finished.emit(dict(self.result))

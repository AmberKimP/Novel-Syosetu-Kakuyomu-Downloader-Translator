"""[10] 용어집 탭 '번역 시작 시 빈 용어집 자동 생성': 용어가 없는 작품마다 AI 용어집 추출을 차례로 돌려 저장한다.

청크 글자수·동시 작업 수를 주지 않으면 [21] AI 용어집 추가 창의 기본값(default_ai_values)을 쓴다.
주면(번역창의 청크 글자수·동시 작업) 그 값으로 나누되, 분석량은 기본값과 같은 글자 수로 맞춘다. 창 없이 바로 저장한다.
한 번에 한 작품씩 돌린다(동시에 여러 작품을 돌리면 요청 속도 제한에 걸리기 쉽다).
"""
import threading
import uuid

from PySide6.QtCore import QObject, QTimer, Signal

from ai.models.playground import PlaygroundModel
from main.thread_pyqt import GlossaryExtractThread, start_glossary_thread
from system.debug_log import get_logger
from system.load_save import update_data
from glossary.trans_glossary import (
    DEFAULT_ANALYZE_CHUNKS, DEFAULT_CHUNK_SIZE, default_ai_values, read_source_text,
)

try:
    from shiboken6 import isValid as _is_valid
except Exception:  # pragma: no cover
    def _is_valid(_obj):
        return True

logger = get_logger("glossary")


MIN_AUTO_CHUNK = 1000  # 번역 청크 글자수가 이보다 작아도 추출은 이 크기로 나눈다 (작으면 요청 수만 늘고 프롬프트 비용이 커진다)


def extract_values(text_length, chunk_size=None, concurrency=None):
    """(분석 청크 수 또는 None=전체, 청크 글자수, 동시 작업 수).

    chunk_size 를 주면 그 크기로 나누고, 분석량은 기본값(DEFAULT_ANALYZE_CHUNKS x DEFAULT_CHUNK_SIZE 글자)에 맞춘다:
    청크 수만 고정하면 청크가 작을 때 분석량이 너무 적고 클 때 비용이 커진다."""
    max_chunks, chunk, conc = default_ai_values(text_length)
    if chunk_size:
        chunk = max(MIN_AUTO_CHUNK, int(chunk_size))
        total = max(1, -(-max(0, int(text_length or 0)) // chunk))
        budget = max(1, -(-(DEFAULT_ANALYZE_CHUNKS * DEFAULT_CHUNK_SIZE) // chunk))
        max_chunks = None if total <= budget else budget
    if concurrency:
        conc = max(1, int(concurrency))
    return max_chunks, chunk, conc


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
        self.log.emit('[용어집 자동 생성] 중지: 진행 중이던 작품의 결과는 버리고 멈춥니다 (끝난 작품은 저장됨).')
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
            QTimer.singleShot(0, self._next)
            return

        max_chunks, chunk, concurrency = extract_values(len(text), self.chunk_size, self.concurrency)
        self.session_id = f"glossary_auto_{uuid.uuid4().hex[:8]}"
        th = GlossaryExtractThread(
            text, 100, chunk, self.model, self.rpm, None,
            ai_target=self.ai_target, session_id=self.session_id, check=self.is_cancelled,
            max_chunks=max_chunks, concurrency=concurrency,
        )
        th.log_signal.connect(lambda t, n=name: self.log.emit(f'[AI 용어집] {n}: {t}'))
        th.chunk_signal.connect(self.chunk.emit)
        th.finished_signal.connect(self._on_done)
        self.extract_thread = th
        logger.info("빈 용어집 자동 생성: %s (%d/%d) 청크 수=%s 청크=%s 동시=%s 원문=%d자",
                    name, self.index, len(self.jobs), max_chunks if max_chunks is not None else "전체",
                    chunk, concurrency, len(text))
        start_glossary_thread(th)

    def _on_done(self, glossary, error):
        if not _is_valid(self):
            return
        self.extract_thread = None
        sid, self.session_id = self.session_id, None
        if sid:
            threading.Thread(target=PlaygroundModel.close_session, args=(sid,), daemon=True).start()
        key, name = self.current
        if self.cancelled:
            self._finish()
            return
        if error:
            self.log.emit(f'[용어집 자동 생성] {name}: 추출 실패 ({error})')
            self.result['failed'].append(name)
        elif not glossary:
            self.log.emit(f'[용어집 자동 생성] {name}: 추출된 용어가 없습니다.')
            self.result['empty'].append(name)
        else:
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
        QTimer.singleShot(0, self._next)

    def _finish(self):
        if not self.running:
            return
        self.running = False
        self.result['cancelled'] = self.cancelled
        logger.info("빈 용어집 자동 생성 종료: %s", self.result)
        self.finished.emit(dict(self.result))

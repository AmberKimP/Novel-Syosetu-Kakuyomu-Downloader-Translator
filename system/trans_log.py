"""번역 로그 파일: 줄 수 상한에 도달하면 시작·종료 시각을 붙여 백업하고 새 파일에 이어 쓴다.

현재 파일: DATA/logs/translate/translate.log
백업 파일: DATA/logs/translate/translate_<시작>_<종료>.log (예: translate_20261209-005500_20261209-012313.log)
"""
import datetime
import logging
import os
import re
import threading
from typing import Callable, Optional

from system.config import DATA_FOLDER

LOG_DIR = os.path.join(DATA_FOLDER, "logs", "translate")
CURRENT_NAME = "translate.log"
DEFAULT_MAX_LINES = 5000
KEEP_BACKUP_DAYS = 30
MAX_BACKUP_BYTES = 50 * 1024 * 1024
MIN_MAX_LINES = 100

_TS_FMT = "%Y-%m-%d %H:%M:%S"
_NAME_FMT = "%Y%m%d-%H%M%S"
# 줄 머리 시각: [YYYY-MM-DD HH:MM:SS.mmm] (앱 로그와 같은 형식). 예전 파일의 ms 없는 줄도 읽는다
_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\.\d{3})?\]")
_log = logging.getLogger("app.trans_log")


def parse_max_lines(value, default: int = DEFAULT_MAX_LINES) -> int:
    """설정값에서 줄 수를 꺼낸다. 숫자가 없으면 기본값, 너무 작으면 최솟값으로 맞춘다."""
    m = re.search(r"\d+", str(value if value is not None else ""))
    if not m:
        return default
    return max(MIN_MAX_LINES, int(m.group(0)))


_ERR_CODE_RES = (
    re.compile(r"""^\s*(?:[A-Za-z_.]*Error[^:]*:\s*)?(?:Error code:\s*)?(\d{3})\b"""),
    re.compile(r"""['"]code['"]\s*:\s*(\d{3})"""),
    re.compile(r"""['"]status['"]\s*:\s*['"]?(\d{3})\b"""),
)
_ERR_LABELS = {
    429: "한도 초과", 503: "서버 혼잡", 500: "서버 오류", 502: "서버 오류", 504: "서버 응답 시간 초과",
    401: "인증 오류", 403: "권한 오류",
}
_ERR_WORDS = (("RESOURCE_EXHAUSTED", 429), ("UNAVAILABLE", 503), ("DEADLINE_EXCEEDED", 504))


def summarize_api_error(err) -> Optional[str]:
    """API 오류 원문('503 UNAVAILABLE. {...}' 같은 JSON 덩어리)을 '서버 혼잡(503)' 한 마디로 줄인다.

    상태 코드를 알아볼 수 없거나 따로 이름 붙이지 않은 코드면 None(호출한 쪽이 기존 방식으로 줄인다)."""
    text = " ".join(str(err).split())
    code = None
    for rx in _ERR_CODE_RES:
        m = rx.search(text)
        if m:
            code = int(m.group(1))
            break
    if code is None or code not in _ERR_LABELS:
        for word, c in _ERR_WORDS:
            if word in text[:200]:
                code = c
                break
        else:
            return None
    label = _ERR_LABELS.get(code)
    return f"{label}({code})" if label else None


def waiting_note() -> str:
    """중지 안내에 붙일 문구: 아직 응답을 기다리는 AI 요청 수와 가장 오래 기다린 시간.

    이벤트 로그가 열려 있을 때만 알 수 있다. 모르거나 없으면 ''."""
    try:
        from system import events
        if not events.enabled():
            return ""
        reqs = [r for r in events.inflight() if str(r.get("name", "")) == "ai.req"]
    except Exception:
        return ""
    if not reqs:
        return ""
    longest = max(float(r.get("age_s") or 0) for r in reqs)
    return f" 응답을 기다리는 AI 요청 {len(reqs)}개 (가장 오래 {longest:.0f}초)"


def _parse_ts(line: str) -> Optional[datetime.datetime]:
    m = _TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(1), _TS_FMT)
    except ValueError:
        return None


def prune_backups(directory: str = LOG_DIR, now: Optional[datetime.datetime] = None,
                  keep_days: int = KEEP_BACKUP_DAYS, max_bytes: int = MAX_BACKUP_BYTES) -> int:
    """translate_*.log 백업 중 keep_days일이 지난 것을 지우고, 남은 합계가 max_bytes를 넘으면 오래된 것부터 지운다.

    현재 파일(translate.log)은 건드리지 않는다. 지운 파일 수를 돌려준다."""
    now_ts = (now or datetime.datetime.now()).timestamp()
    files = []
    try:
        for fn in os.listdir(directory):
            if fn.startswith("translate_") and fn.endswith(".log"):
                path = os.path.join(directory, fn)
                try:
                    files.append((os.path.getmtime(path), os.path.getsize(path), path))
                except OSError:
                    pass
    except OSError:
        return 0
    files.sort()  # 오래된 것부터
    removed = 0
    total = sum(f[1] for f in files)
    for mtime, size, path in files:
        if now_ts - mtime <= keep_days * 86400 and total <= max_bytes:
            break
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1
    return removed


class TransLogFile:
    def __init__(self, directory: str = LOG_DIR, max_lines: int = DEFAULT_MAX_LINES,
                 now: Callable[[], datetime.datetime] = datetime.datetime.now):
        self.directory = directory
        self.path = os.path.join(directory, CURRENT_NAME)
        self.max_lines = parse_max_lines(max_lines)
        self._now = now
        self._lock = threading.Lock()
        self._lines = 0
        self._start: Optional[datetime.datetime] = None
        self._last: Optional[datetime.datetime] = None
        self._loaded = False

    # 앱을 다시 켜도 기존 파일의 줄 수와 시작 시각을 이어받는다
    def _load_existing(self):
        self._loaded = True
        prune_backups(self.directory)
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    self._lines += 1
                    ts = _parse_ts(line)
                    if ts is not None:
                        if self._start is None:
                            self._start = ts
                        self._last = ts
        except OSError as e:
            _log.warning("번역 로그 읽기 실패: %s", e)

    def set_max_lines(self, value):
        with self._lock:
            self.max_lines = parse_max_lines(value)
            if not self._loaded:
                self._load_existing()
            if self._lines >= self.max_lines:
                self._rotate()

    def write(self, text: str):
        if text is None:
            return
        with self._lock:
            if not self._loaded:
                self._load_existing()
            now = self._now()
            parts = str(text).splitlines() or [""]
            stamp = f"{now.strftime(_TS_FMT)}.{now.microsecond // 1000:03d}"
            body = f"[{stamp}] {parts[0]}\n" + "".join(f"    {p}\n" for p in parts[1:])
            try:
                os.makedirs(self.directory, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(body)
            except OSError as e:
                _log.warning("번역 로그 쓰기 실패: %s", e)
                return
            if self._start is None:
                self._start = now
            self._last = now
            self._lines += len(parts)
            if self._lines >= self.max_lines:
                self._rotate()

    def _rotate(self):
        """현재 파일을 시작·종료 시각이 붙은 이름으로 옮기고, 다음 쓰기부터 새 파일을 쓴다."""
        if not os.path.exists(self.path):
            self._lines, self._start, self._last = 0, None, None
            return
        fallback = datetime.datetime.fromtimestamp(os.path.getmtime(self.path))
        start = self._start or fallback
        end = self._last or fallback
        base = f"translate_{start.strftime(_NAME_FMT)}_{end.strftime(_NAME_FMT)}"
        target = os.path.join(self.directory, base + ".log")
        n = 2
        while os.path.exists(target):
            target = os.path.join(self.directory, f"{base}_{n}.log")
            n += 1
        try:
            os.replace(self.path, target)
        except OSError as e:
            _log.warning("번역 로그 백업 실패: %s", e)
            return
        self._lines, self._start, self._last = 0, None, None
        prune_backups(self.directory)


_writer: Optional[TransLogFile] = None
_writer_lock = threading.Lock()


def get_writer() -> TransLogFile:
    global _writer
    with _writer_lock:
        if _writer is None:
            _writer = TransLogFile()
        return _writer


def set_max_lines(value):
    get_writer().set_max_lines(value)


def write(text: str):
    get_writer().write(text)

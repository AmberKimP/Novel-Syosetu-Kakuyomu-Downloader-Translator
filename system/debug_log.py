import os
import sys
import time
import logging
import logging.handlers
import threading
import faulthandler

from system.config import DATA_FOLDER
from system import events

LOG_DIR = os.path.join(DATA_FOLDER, "logs")
KEEP_DAYS = 7
CRASH_MAX_BYTES = 1024 * 1024   # crash.log 상한: 넘으면 시작할 때 끝부분만 남긴다
CRASH_KEEP_BYTES = 256 * 1024
_ROOT_NAME = "app"
_installed = False
_crash_file = None


def get_logger(name=None):
    return logging.getLogger(f"{_ROOT_NAME}.{name}" if name else _ROOT_NAME)


def log_click(window_title, text, debug_name):
    get_logger("click").info("[CLICK] %s | %s | %s", window_title, text, debug_name)
    events.emit("ui.click", win=window_title, label=text, code=debug_name)


def flush_all():
    """프로세스를 강제로 끝내기 직전: 로그 파일과 crash.log를 디스크에 쓴다."""
    try:
        for h in logging.getLogger(_ROOT_NAME).handlers:
            try:
                h.flush()
            except Exception:
                pass
        if _crash_file is not None:
            _crash_file.flush()
    except Exception:
        pass


def _cleanup_old_logs():
    limit = time.time() - KEEP_DAYS * 86400
    try:
        for fn in os.listdir(LOG_DIR):
            if not fn.startswith(("app_", "usage_", "events_")):
                continue
            path = os.path.join(LOG_DIR, fn)
            try:
                if os.path.getmtime(path) < limit:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def trim_crash_log(path=None, max_bytes=None, keep_bytes=None):
    """crash.log가 상한(1MB)을 넘으면 마지막 256KB만 남긴다. faulthandler가 파일을 열기 전에 부른다."""
    path = path or os.path.join(LOG_DIR, "crash.log")
    max_bytes = CRASH_MAX_BYTES if max_bytes is None else max_bytes
    keep_bytes = CRASH_KEEP_BYTES if keep_bytes is None else keep_bytes
    try:
        if os.path.getsize(path) <= max_bytes:
            return False
        with open(path, "rb") as f:
            f.seek(-keep_bytes, os.SEEK_END)
            tail = f.read()
        nl = tail.find(b"\n")  # 잘린 첫 줄은 버린다
        if nl >= 0:
            tail = tail[nl + 1:]
        with open(path, "wb") as f:
            f.write(tail)
        return True
    except OSError:
        return False


def _formatter():
    """시각은 모든 로그 공통으로 YYYY-MM-DD HH:MM:SS.mmm (기본값의 ',mmm' 대신 '.mmm')."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fmt.default_msec_format = "%s.%03d"
    return fmt


class _DailyFileHandler(logging.handlers.RotatingFileHandler):
    """<prefix>_YYYYMMDD.log: 자정이 지나면 그날 날짜 파일로 옮겨 쓴다 (크기 제한은 그대로).

    예전에는 실행을 시작한 날짜 파일에 계속 써서, 자정을 넘긴 줄이 전날 파일에 남았다."""

    def __init__(self, prefix, **kwargs):
        self._prefix = prefix
        self._day = time.strftime("%Y%m%d")
        super().__init__(self._path_for(self._day), **kwargs)

    def _path_for(self, day):
        return os.path.join(LOG_DIR, f"{self._prefix}_{day}.log")

    def emit(self, record):
        day = time.strftime("%Y%m%d", time.localtime(record.created))
        if day != self._day:
            self.acquire()
            try:
                if day != self._day:
                    self._day = day
                    if self.stream:
                        self.stream.close()
                        self.stream = None
                    self.baseFilename = os.path.abspath(self._path_for(day))
            finally:
                self.release()
        super().emit(record)


def install(app=None):
    """로그 파일, 예외 훅, faulthandler, Qt 메시지 핸들러를 설치한다."""
    global _installed, _crash_file
    if _installed:
        return
    _installed = True

    os.makedirs(LOG_DIR, exist_ok=True)
    _cleanup_old_logs()

    logger = logging.getLogger(_ROOT_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    # 반복되는 Qt 경고 등으로 하루 파일이 끝없이 커지지 않게 5MB x 3개로 제한
    handler = _DailyFileHandler("app", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(_formatter())
    logger.addHandler(handler)
    logger.info("=== 로그 시작 (pid=%s) ===", os.getpid())
    try:
        from system.v import V
    except Exception:
        V = None
    try:
        events.open_log(LOG_DIR, app=V)
    except Exception:
        logger.exception("이벤트 로그 열기 실패")

    prev_hook = sys.excepthook

    def _excepthook(exc_type, exc, tb):
        logger.critical("처리되지 않은 예외", exc_info=(exc_type, exc, tb))
        events.exception(exc, where="main")
        try:
            prev_hook(exc_type, exc, tb)
        except Exception:
            pass

    sys.excepthook = _excepthook

    prev_thread_hook = threading.excepthook

    def _thread_hook(args):
        logger.critical(
            "스레드 예외 (%s)", getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        if args.exc_value is not None:
            events.exception(args.exc_value, where=getattr(args.thread, "name", "?"))
        try:
            prev_thread_hook(args)
        except Exception:
            pass

    threading.excepthook = _thread_hook

    trim_crash_log()
    try:
        _crash_file = open(os.path.join(LOG_DIR, "crash.log"), "a", encoding="utf-8")
        # faulthandler는 시각을 남기지 않는다: 실행마다 시작 줄을 먼저 적어 어느 실행의 충돌인지 앱 로그와 맞춰 볼 수 있게 한다
        faulthandler.enable(file=_crash_file, all_threads=True)
        try:
            import datetime
            _crash_file.write(f"=== 실행 시작 {datetime.datetime.now():%Y-%m-%d %H:%M:%S} (pid={os.getpid()}) ===\n")
            _crash_file.flush()
        except Exception:
            pass
    except Exception:
        logger.exception("faulthandler 설정 실패")

    try:
        from PySide6.QtCore import qInstallMessageHandler, QtMsgType

        levels = {
            QtMsgType.QtDebugMsg: logging.DEBUG,
            QtMsgType.QtInfoMsg: logging.INFO,
            QtMsgType.QtWarningMsg: logging.WARNING,
            QtMsgType.QtCriticalMsg: logging.ERROR,
            QtMsgType.QtFatalMsg: logging.CRITICAL,
        }
        qt_logger = get_logger("qt")
        qt_logger.setLevel(logging.INFO)  # Qt 디버그 메시지는 기록하지 않음

        def _qt_handler(mode, context, message):
            qt_logger.log(levels.get(mode, logging.INFO), "%s", message)
            if mode == QtMsgType.QtFatalMsg:
                for h in logging.getLogger(_ROOT_NAME).handlers:
                    h.flush()

        qInstallMessageHandler(_qt_handler)
    except Exception:
        logger.exception("Qt 메시지 핸들러 설치 실패")

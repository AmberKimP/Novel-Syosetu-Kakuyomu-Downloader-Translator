import ctypes

import UI.home as main_ui

import os
import sys
from PySide6.QtWidgets import (
    QApplication
)
from PySide6.QtGui import QFont
from PySide6.QtGui import QIcon

from load import resource_path

app = None
close_event = None

def main(callback = None):
    global app, close_event
    if sys.platform == "win32":
        try:
            myappid = 'mine.mn.downloader.v1'
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
        except Exception:
            pass
        
    app = QApplication(sys.argv)

    def _report_install_failure(name, err):
        # debug_log를 못 쓸 수 있으므로 stderr로 폴백한다. 창 없는 exe에서는 stderr가 None이다.
        if sys.stderr is not None:
            try:
                sys.stderr.write(f"[{name}] 설치 실패: {err!r}\n")
            except Exception:
                pass

    try:
        from system import debug_log
        debug_log.install(app)
    except Exception as e:
        _report_install_failure("debug_log", e)

    try:
        from UI import ui_codes
        ui_codes.install(app)
    except Exception as e:
        _report_install_failure("ui_codes", e)

    app.setWindowIcon(QIcon(resource_path("main.ico")))

    font = QFont("Pretendard", 10)
    font.setStyleHint(QFont.StyleHint.SansSerif)
    app.setFont(font)
    app.setStyleSheet(main_ui.data_iteam.MINIMAL_DARK_THEME)

    window = main_ui.MainWindow(app=app)
    window.setWindowIcon(QIcon(resource_path("main.ico")))
    callback()
    # Windows 종료·로그오프(WM_QUERYENDSESSION): 로그를 남기고 진행 중인 번역을 정리한다
    app.commitDataRequest.connect(window.on_os_session_end)
    window.show()
    code = app.exec()
    try:
        from ai.models.playground import PlaygroundModel
        PlaygroundModel.force_stop_all()
    except Exception:
        pass
    _exit_process(code)


def _exit_process(code):
    """정상 종료 줄을 남기고 프로세스를 끝낸다.

    os._exit도 Windows에서는 ExitProcess를 거쳐 DLL마다 정리 코드(DLL_PROCESS_DETACH)를 돌린다.
    그때 아직 살아 있던 다른 스레드는 이미 강제로 끝난 상태라, shiboken6가 정리하다 접근 위반(0xc0000005)으로
    죽는 일이 있었다(번역 중지 직후 종료할 때 반복). TerminateProcess는 정리 코드를 돌리지 않고 바로 끝낸다.
    파일 쓰기는 모두 끝난 뒤이므로(번역 스레드는 closeEvent에서 기다렸다) 잃을 것이 없다."""
    try:
        from system import debug_log
        debug_log.get_logger().info("=== 정상 종료 (code=%s) ===", code)
        from system import events
        events.run_end(code, reason="exit")
        debug_log.flush_all()
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
            k32.TerminateProcess(k32.GetCurrentProcess(), code & 0xFFFFFFFF)
        except Exception:
            pass
    os._exit(code)

if __name__ == "__main__":
    main()
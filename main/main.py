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
    window.show()
    code = app.exec()
    try:
        from ai.models.playground import PlaygroundModel
        PlaygroundModel.force_stop_all()
    except Exception:
        pass
    os._exit(code)
    
if __name__ == "__main__":
    main()
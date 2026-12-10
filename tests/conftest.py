import os
import shutil
import sys
import tempfile
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 앱은 DATA/, css/, theme/ 등을 현재 폴더 기준 상대 경로로 읽고 쓴다.
# 저장소의 실제 DATA/ 를 건드리지 않도록 임시 작업 폴더로 옮긴 뒤 테스트한다.
# 앱 모듈이 임포트될 때 바로 파일을 읽는 경우가 있어 conftest 임포트 시점에 옮긴다.
_WORK = tempfile.mkdtemp(prefix="mine_tests_")
for _rel in ("css", "theme"):
    shutil.copytree(os.path.join(ROOT, _rel), os.path.join(_WORK, _rel),
                    ignore=shutil.ignore_patterns("*.py", "__pycache__"))
os.makedirs(os.path.join(_WORK, "find"), exist_ok=True)
shutil.copy2(os.path.join(ROOT, "find", "tag.json"), os.path.join(_WORK, "find", "tag.json"))
os.makedirs(os.path.join(_WORK, "DATA"), exist_ok=True)
os.chdir(_WORK)


class _NoNetworkModelLoad:
    """ModelLoadThread 대역: 시작해도 아무것도 받지 않는다."""

    def __init__(self, *a, **k):
        class _Signal:
            def connect(self, *a, **k):
                pass

        self.models_loaded = _Signal()
        self.finished = _Signal()

    def start(self):
        pass

    def isRunning(self):
        return False


@pytest.fixture(autouse=True)
def _no_model_list_fetch(monkeypatch):
    # 앞선 테스트가 API 키를 넣어 두면 TranslateDialog 가 모델 목록을 네트워크로 받으러 간다.
    # 그 QThread 가 테스트 종료 시점까지 돌고 있으면 Qt 가 프로세스를 abort 한다(종료 코드 127).
    import UI.trans_view.model_panel as model_panel
    monkeypatch.setattr(model_panel, "ModelLoadThread", _NoNetworkModelLoad)


@pytest.fixture(autouse=True)
def _clear_overload_pause():
    # 서버 혼잡 공용 대기는 모듈 전역이다: 앞 테스트가 건 대기 때문에 다음 테스트가 실제로 기다리지 않게 지운다.
    yield
    try:
        from trans.trans_ai import config as trans_config
        trans_config._overload_until.clear()
    except Exception:
        pass


def pytest_unconfigure(config):
    # 인터프리터 종료 단계(atexit)까지 미루면 Qt 정리 중 프로세스가 먼저 끝나 폴더가 남는다.
    # 테스트 중 debug_log.install() 이 연 로그·crash.log 파일이 열려 있으면 Windows 에서 지워지지 않는다.
    import faulthandler
    import logging
    faulthandler.disable()
    debug_log = sys.modules.get("system.debug_log")
    if debug_log is not None and debug_log._crash_file is not None:
        debug_log._crash_file.close()
    logging.shutdown()
    os.chdir(ROOT)
    shutil.rmtree(_WORK, ignore_errors=True)

# 선택 의존성(playground_on_python)이 없는 환경에서도 임포트가 되도록 최소 스텁만 둔다.
try:
    import playground_on_python  # noqa: F401
except ImportError:
    class _Any:
        def __getattr__(self, n):
            return _Any()

        def __call__(self, *a, **k):
            return _Any()

    class _Meta(type):
        def __getattr__(cls, n):
            return _Any()

    _pg = types.ModuleType("playground_on_python")
    for _n in ("PlayGround", "PlayGroundConfig", "PlayGroundOptions", "PlayGroundPool"):
        setattr(_pg, _n, _Meta(_n, (), {}))
    sys.modules["playground_on_python"] = _pg

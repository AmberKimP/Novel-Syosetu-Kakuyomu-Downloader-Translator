import os
import json
import tempfile
import threading
import time

from system.data_clean import data_clean, data_get

def load_data(src=""):
    if src != "":
        if os.path.exists(src):
            try:
                with open(src, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                print(f"데이터 로드 실패 ({src}): {e}")
            return {}
    else:
        return data_get()

def _write_json_atomic(path, obj):
    """임시 파일에 다 쓴 뒤 교체한다. 쓰는 도중 종료돼도 기존 파일이 잘리지 않는다.

    임시 파일 이름은 호출마다 달라 동시 저장끼리 서로의 임시 파일을 덮지 않는다.
    Windows에서는 다른 곳(읽는 스레드, 백신 검사)이 대상 파일을 열고 있으면 교체가
    PermissionError로 실패하므로 잠시 기다렸다가 몇 번 다시 시도한다.
    """
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp",
                                   dir=os.path.dirname(os.path.abspath(path)))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=4)
            f.flush()
            os.fsync(f.fileno())
        for i in range(5):
            try:
                os.replace(tmp, path)
                tmp = None
                break
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.05 * (i + 1))
        return True
    except Exception as e:
        print(f"데이터 저장 실패 ({path}): {e}")
        return False
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def save_data(data, src=""):
    """저장 성공 여부를 돌려준다(기존 호출부는 반환값을 무시해도 된다)."""
    if src != "":
        return _write_json_atomic(src, data)
    d = data_clean(data)
    ok = True
    for s, i in d.items():
        ok = _write_json_atomic(s, i) and ok
    return ok

SAVE_LOCK = threading.RLock()


def update_data(mutator):
    """락 안에서 최신 데이터를 읽고 mutator(data)를 적용한 뒤 저장한다. mutator의 반환값을 돌려준다.

    오래된 사본이 그사이 다른 곳에서 저장한 값(예: 번역 중 자동 추가된 용어)을 덮어쓰지 않게 한다.
    mutator가 False를 돌려주면 저장하지 않는다. 파일 저장에 실패하면 OSError를 낸다.
    """
    with SAVE_LOCK:
        data = load_data()
        result = mutator(data)
        if result is not False and save_data(data) is False:
            raise OSError('데이터 저장 실패')
        return result

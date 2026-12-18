"""기계 분석용 이벤트 로그: logs/events_YYYYMMDD.jsonl (한 줄 = JSON 하나).

사람용 로그(app_*.log, translate.log, usage_*.log)는 그대로 두고 따로 남긴다.
도구(tools/events_query.py)나 jq로 바로 질의하려고 만든다:

- 모든 줄: ts(벽시계, ms), t(실행 시작부터 단조 시계 초), pid, run(프로세스마다 하나인 짧은 id), evt,
  그리고 bind()로 묶은 필드. span id는 프로세스 안에서만 유일하므로 (run, span)으로 짝을 짓는다
- span(): <name>.start / <name>.end 를 같은 span id로 남긴다. end에는 ok, dur_ms, 오류면 err/code/fp.
  start만 있고 end가 없는 span = 지금 진행 중인 요청 (멈춤과 느림을 구분)
- 오류 지문(fp): 예외 종류 + 호출 위치로 만든 짧은 해시. 전체 트레이스백은 지문마다 처음 한 번만(err.def)
- ref(): 긴 이름(작품 제목 등)은 처음 한 번 ref 이벤트로 짧은 id에 묶고 이후에는 id만 쓴다
- snapshot: 진행 중인 span을 (name, model, batch)별 개수와 가장 오래된 5건으로 남긴다.
  중지 요청 때, 그리고 진행 중인 span이 있으면 1분마다. 배치 모드는 요청 천 건이 몇 시간씩 열려 있어서 전부 나열하지 않는다
- ai.req.start의 batch=true: 배치 API로 가는 요청(응답이 몇 시간 걸려도 정상). batch.submit/state/done/cancel: 배치 작업 생애
- 날짜가 바뀌면 새 파일 맨 위에 run.start(rollover=true)와 지금까지의 ref를 다시 적어, 파일 하나만 읽어도 해석되게 한다
- 사용자 중지·취소(CancelledError, *Cancelled, ForceStopException)로 끝난 span은 오류가 아니라 ok=false, cancelled=true
- 비밀(API 키, Bearer 토큰, key=값, 사용자 폴더 이름)은 emit에서 모든 문자열 값에서 가린다
- ai.client: 대상(target)마다 프로세스당 한 번, 실제 적용된 시간 제한·SDK 재시도 설정

open_log()를 부르기 전(테스트, 도구)에는 아무것도 쓰지 않는다.
"""
import asyncio
import collections
import contextlib
import contextvars
import datetime
import hashlib
import itertools
import json
import os
import re
import sys
import threading
import time
import traceback
import uuid

SNAPSHOT_INTERVAL = 60.0
_MSG_MAX = 300

RUN_ID = uuid.uuid4().hex[:8]   # 프로세스마다 하나: pid는 재사용되고 span id는 프로세스 안에서만 유일하다

_lock = threading.Lock()   # 재진입 불가: 잠근 채로 emit()을 부르지 말 것
_fh = None
_dir = None
_day = None
_t0 = time.monotonic()
_ids = itertools.count(1)
_ctx: contextvars.ContextVar = contextvars.ContextVar("events_ctx", default={})
_inflight = {}          # span id -> (name, 시작 monotonic, 시작 필드)
_seen_fp = set()
_refs = {}              # (kind, text) -> id
_watchdog = None
_stop_watchdog = threading.Event()
_run_start = None       # 날짜가 바뀔 때 새 파일에 다시 적을 run.start 필드
_clients_logged = set()

_SECRET_RES = (
    (re.compile(r"AIza[\w-]{30,}"), "AIza***"),
    (re.compile(r"sk-ant-[\w-]+"), "sk-ant-***"),
    (re.compile(r"Bearer \S+"), "Bearer ***"),
    (re.compile(r"\b((?:api_)?key)=\S+"), r"\1=***"),
    (re.compile(r"(?i)C:\\Users\\[^\\\s\"'/]+"), r"C:\\Users\\<user>"),
)


def _mask(v):
    """문자열 값(리스트·딕트 안 포함)에서 비밀을 가린다."""
    if isinstance(v, str):
        for rx, sub in _SECRET_RES:
            v = rx.sub(sub, v)
        return v
    if isinstance(v, (list, tuple)):
        return [_mask(x) for x in v]
    if isinstance(v, dict):
        return {k: _mask(x) for k, x in v.items()}
    return v


def enabled() -> bool:
    return _fh is not None


def _open_for_today():
    global _fh, _day
    day = time.strftime("%Y%m%d")
    if _fh is not None and day == _day:
        return
    rollover = _fh is not None
    if rollover:
        try:
            _fh.close()
        except Exception:
            pass
    _day = day
    # 줄 버퍼: 강제 종료돼도 마지막 줄까지 남는다 (이벤트 수가 적어 비용이 작다)
    _fh = open(os.path.join(_dir, f"events_{day}.jsonl"), "a", encoding="utf-8", buffering=1)
    if rollover and _run_start is not None:
        # 자정을 넘긴 실행: 새 파일 맨 위에 헤더와 지금까지의 ref를 다시 적는다 (_lock을 잡은 채 호출됨)
        lines = [_build("run.start", dict(_run_start, rollover=True))]
        lines += [_build("ref", {"kind": k, "id": rid, "text": t}) for (k, t), rid in _refs.items()]
        _fh.write("\n".join(x for x in lines if x) + "\n")


def open_log(log_dir: str, **run_fields):
    """이벤트 파일을 열고 run.start(버전·환경)를 남긴다. 두 번째 호출부터는 무시."""
    global _dir, _watchdog, _run_start
    if _fh is not None:
        return
    os.makedirs(log_dir, exist_ok=True)
    _dir = log_dir
    with _lock:
        _open_for_today()
    _run_start = dict(py=sys.version.split()[0], frozen=bool(getattr(sys, "frozen", False)),
                      **_lib_versions(), **run_fields)
    emit("run.start", **_run_start)
    _stop_watchdog.clear()
    _watchdog = threading.Thread(target=_watchdog_loop, name="events-snapshot", daemon=True)
    _watchdog.start()


def close_log():
    """테스트용: 파일을 닫고 상태를 비운다."""
    global _fh, _dir, _day, _run_start
    _stop_watchdog.set()
    with _lock:
        if _fh is not None:
            try:
                _fh.close()
            except Exception:
                pass
        _fh = _dir = _day = _run_start = None
    _inflight.clear()
    _clients_logged.clear()
    _seen_fp.clear()
    _refs.clear()


def _lib_versions():
    out = {}
    for name, mod in (("genai", "google.genai"), ("anthropic", "anthropic"), ("qt", "PySide6")):
        try:
            m = __import__(mod, fromlist=["__version__"])
            out[name] = getattr(m, "__version__", None)
        except Exception:
            pass
    return out


def _build(evt: str, fields: dict):
    """이벤트 한 줄(JSON 문자열). 실패하면 None."""
    now = time.time()
    rec = {
        "ts": datetime.datetime.fromtimestamp(now).isoformat(timespec="milliseconds"),
        "t": round(time.monotonic() - _t0, 3),
        "pid": os.getpid(),
        "run": RUN_ID,
        "evt": evt,
    }
    rec.update(_ctx.get())
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    try:
        return json.dumps(_mask(rec), ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return None


def emit(evt: str, **fields):
    if _fh is None:
        return
    line = _build(evt, fields)
    if line is None:
        return
    with _lock:
        try:
            _open_for_today()
            _fh.write(line + "\n")
        except Exception:
            pass


@contextlib.contextmanager
def bind(**fields):
    """이 블록 안(같은 스레드·태스크)에서 남기는 모든 이벤트에 fields를 붙인다."""
    fields = {k: v for k, v in fields.items() if v is not None}
    token = _ctx.set({**_ctx.get(), **fields})
    try:
        yield
    finally:
        _ctx.reset(token)


def clean_context():
    """이 컨텍스트(태스크)에 묶인 bind·span 필드를 모두 지운다. 첫 요청자의 컨텍스트를 복사해 만든
    백그라운드 태스크(배치 수집기 등)가 청크·시도 필드를 이어받지 않게 맨 앞에서 부른다."""
    _ctx.set({})


def client_once(target, **fields):
    """ai.client: 대상마다 프로세스당 한 번, 실제 적용된 시간 제한·SDK 재시도 설정을 남긴다.
    제한이 없으면 값에 "none" 문자열을 쓴다."""
    if _fh is None or target in _clients_logged:
        return
    _clients_logged.add(target)
    emit("ai.client", target=int(target), **fields)


def annotate(**fields):
    """지금 컨텍스트(asyncio 태스크 하나, 또는 스레드 하나)의 남은 이벤트에 fields를 붙인다. 되돌리지 않는다:
    태스크마다 컨텍스트가 복사되는 곳(asyncio.gather의 각 코루틴 등)에서만 쓴다."""
    fields = {k: v for k, v in fields.items() if v is not None}
    _ctx.set({**_ctx.get(), **fields})


@contextlib.contextmanager
def span(name: str, **fields):
    """<name>.start / <name>.end 짝을 남긴다. yield한 dict에 넣은 값은 end 줄에 붙는다."""
    extra = {}
    if _fh is None:
        yield extra
        return
    sid = format(next(_ids), "x")
    parent = _ctx.get().get("span")
    token = _ctx.set({**_ctx.get(), "span": sid})
    t0 = time.monotonic()
    emit(name + ".start", parent=parent, **fields)
    _inflight[sid] = (name, t0, fields)
    err = None
    try:
        yield extra
    except BaseException as e:
        err = e
        raise
    finally:
        _inflight.pop(sid, None)
        end = {"ok": err is None, "dur_ms": int((time.monotonic() - t0) * 1000)}
        if err is not None:
            if is_cancel(err):
                end["cancelled"] = True    # 사용자 중지·취소는 오류가 아니다: 지문·트레이스백을 만들지 않는다
            else:
                end.update(error_fields(err))
        end.update(extra)
        emit(name + ".end", **end)
        _ctx.reset(token)


QUEUE_MIN_MS = 20   # 이보다 짧은 대기는 남기지 않는다 (거의 모든 요청에서 생겨 잡음만 늘린다)


def queued(kind: str, since: float, **fields):
    """since(time.monotonic())부터 지금까지 기다린 시간을 queue 이벤트로 남긴다.

    kind: rpm(분당 요청 제한) / slot(동시 작업 수) / retry(재시도 대기: 혼잡·연결·한도, 혼잡 공용 대기 포함) /
    overload(용어집 혼잡 재시도 대기) / budget(비용 상한 대기).
    ai.req의 dur_ms(서버 응답 시간)와 따로 보아, 느린 원인이 서버인지 우리 쪽 줄 서기인지 나눈다."""
    if _fh is None:
        return
    ms = int((time.monotonic() - since) * 1000)
    if ms >= QUEUE_MIN_MS:
        emit("queue", kind=kind, ms=ms, **fields)


@contextlib.contextmanager
def waiting(kind: str, **fields):
    """블록 안에서 기다린 시간을 queue 이벤트로 남긴다 (await를 감싸도 된다)."""
    t0 = time.monotonic()
    try:
        yield
    finally:
        queued(kind, t0, **fields)


def run_end(code=None, reason=None):
    """정상 종료 기록. run.start만 있고 run.end가 없는 실행 = 충돌이나 강제 종료."""
    emit("run.end", code=code, reason=reason, open_spans=len(_inflight) or None)
    with _lock:
        try:
            if _fh is not None:
                _fh.flush()
        except Exception:
            pass


@contextlib.contextmanager
def job(name: str, **fields):
    """작업 하나(번역 실행, 추천 한 번 등): <name>.start/.end span을 남기고,
    안의 모든 이벤트(그 안에서 만든 asyncio 태스크 포함)에 job=<span id>를 붙인다.
    tools/events_query.py jobs 가 이 id로 요청 수·판정·비용·대기 시간을 모은다."""
    with span(name, **fields) as sp:
        sid = _ctx.get().get("span")
        with bind(job=sid):
            yield sp


def is_cancel(err: BaseException) -> bool:
    name = type(err).__name__
    return isinstance(err, asyncio.CancelledError) or name.endswith("Cancelled") or name == "ForceStopException"


def _status_code(err):
    for attr in ("status_code", "code", "status"):
        val = getattr(err, attr, None)
        if isinstance(val, int):
            return val
    return None


def fingerprint(err: BaseException) -> str:
    """예외 종류 + 호출 위치(파일:함수, 줄 번호 제외)로 만든 8자리 지문. 같은 원인은 같은 지문.

    처음 계산한 지문을 예외 객체에 붙여 둔다: 위로 전파되며 트레이스백 프레임이 늘어도
    (ai.req span에서 계산한 지문과 호출부 로그에 적는 지문이) 같은 값이 되게 한다."""
    cached = getattr(err, "_events_fp", None)
    if cached:
        return cached
    frames = traceback.extract_tb(err.__traceback__) if err.__traceback__ else []
    sig = type(err).__qualname__ + "|" + "|".join(
        f"{os.path.basename(f.filename)}:{f.name}" for f in frames)
    fp = hashlib.sha1(sig.encode("utf-8", "replace")).hexdigest()[:8]
    try:
        err._events_fp = fp
    except Exception:
        pass
    return fp


def error_fields(err: BaseException) -> dict:
    fp = fingerprint(err)
    if fp not in _seen_fp:
        _seen_fp.add(fp)
        emit("err.def", fp=fp, err=type(err).__name__,
             tb="".join(traceback.format_exception(type(err), err, err.__traceback__))[-8000:])
    msg = str(err).replace("\n", " ")
    return {"err": type(err).__name__, "code": _status_code(err), "fp": fp,
            "msg": msg if len(msg) <= _MSG_MAX else msg[:_MSG_MAX] + "..."}


def exception(err: BaseException, where: str = None):
    """처리되지 않은 예외 등: 지문과 함께 한 줄로 남긴다."""
    if _fh is None:
        return
    emit("exc", where=where, **error_fields(err))


def ref(kind: str, text) -> str:
    """긴 이름을 짧은 id로. 처음 본 이름이면 ref 이벤트로 한 번 남긴다."""
    if text is None:
        return None
    text = str(text)
    key = (kind, text)
    with _lock:   # id 부여는 잠근 채로 (스레드 둘이 같은 id를 받지 않게), emit은 잠금 밖에서 (_lock은 재진입 불가)
        rid = _refs.get(key)
        new = rid is None
        if new:
            rid = f"{kind[:1]}{len(_refs) + 1}"
            _refs[key] = rid
    if new:
        emit("ref", kind=kind, id=rid, text=text)
    return rid


def inflight():
    now = time.monotonic()
    return [{"span": sid, "name": name, "age_s": round(now - t0, 1), **fields}
            for sid, (name, t0, fields) in list(_inflight.items())]


SNAPSHOT_OLDEST = 5


def snapshot(reason: str):
    """진행 중인 span: (name, model, batch)별 개수 + 가장 오래된 5건. 배치는 천 건이 몇 시간 열려 있어 전부 나열하지 않는다."""
    if _fh is None:
        return
    rows = inflight()
    groups = collections.Counter((r["name"], r.get("model"), bool(r.get("batch"))) for r in rows)
    oldest = sorted(rows, key=lambda r: -r["age_s"])[:SNAPSHOT_OLDEST]
    emit("snapshot", reason=reason, n=len(rows),
         groups=[{"name": k[0], "model": k[1], "batch": k[2], "n": n} for k, n in groups.most_common()],
         oldest=oldest)


def _watchdog_loop():
    while not _stop_watchdog.wait(SNAPSHOT_INTERVAL):
        if _inflight:
            snapshot("periodic")

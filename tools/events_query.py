"""이벤트 로그(events_YYYYMMDD.jsonl) 질의 도구.

  python tools/events_query.py inflight   # 응답을 기다리는 AI 요청 (start는 있고 end가 없는 span)
  python tools/events_query.py lat        # 모델별 응답 시간·성공률·오류 코드
  python tools/events_query.py errors     # 오류 지문별 횟수와 대표 메시지
  python tools/events_query.py queue      # 작업별 서버 응답 시간 vs 우리 쪽 대기(rpm·slot·pause·overload) 합계
  python tools/events_query.py jobs       # 작업(번역·추천·용어집)별 설정·결과·요청 수·판정·비용·대기 시간
  python tools/events_query.py runs       # 실행별 시작·종료 (end 없음 = 충돌이나 강제 종료)
  python tools/events_query.py run        # 실행별 환경(run.start, ai.client)
  python tools/events_query.py tail 30    # 마지막 N줄 (원본 JSON)

공통 옵션: --file PATH (기본: 가장 최근 events_*.jsonl), --pid N (기본: 파일의 마지막 실행)
"""
import argparse
import collections
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DIRS = [os.path.join(ROOT, "dist", "DATA", "logs"), os.path.join(ROOT, "DATA", "logs")]


def latest_file():
    files = [f for d in _DIRS for f in glob.glob(os.path.join(d, "events_*.jsonl"))]
    return max(files, key=os.path.getmtime) if files else None


def load(path):
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass   # 강제 종료로 잘린 마지막 줄
    return out


def pick_pid(recs, pid):
    if pid is None and recs:
        pid = recs[-1].get("pid")
    return [r for r in recs if r.get("pid") == pid], pid


def inflight(recs):
    """end가 없는 span. age_s는 이 실행의 마지막 이벤트 시각 기준."""
    open_spans = {}
    for r in recs:
        evt = r.get("evt", "")
        if not r.get("span"):
            continue   # run.start 같은 span 아닌 이벤트
        if evt.endswith(".start"):
            open_spans[r.get("span")] = r
        elif evt.endswith(".end"):
            open_spans.pop(r.get("span"), None)
    last_t = recs[-1]["t"] if recs else 0
    return [dict(r, age_s=round(last_t - r["t"], 1)) for r in open_spans.values()]


def _pct(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def latency(recs):
    # 모델은 start 줄에만 있다: end를 (pid, span)으로 start에 이어 모델별로 묶는다
    starts = {(r.get("pid"), r.get("span")): r for r in recs if r.get("evt") == "ai.req.start"}
    by = collections.defaultdict(list)
    for r in recs:
        if r.get("evt") == "ai.req.end":
            by[starts.get((r.get("pid"), r.get("span")), {}).get("model")].append(r)
    rows = []
    for model, ends in sorted(by.items(), key=lambda kv: str(kv[0])):
        ok = [e["dur_ms"] for e in ends if e.get("ok")]
        codes = collections.Counter(e.get("code") or e.get("err") for e in ends if not e.get("ok"))
        rows.append({
            "model": model, "n": len(ends), "ok": len(ok),
            "p50_s": round(_pct(ok, 50) / 1000, 1) if ok else None,
            "p95_s": round(_pct(ok, 95) / 1000, 1) if ok else None,
            "max_s": round(max(ok) / 1000, 1) if ok else None,
            "fail": dict(codes),
        })
    return rows


def errors(recs):
    count = collections.Counter()
    sample = {}
    for r in recs:
        fp = r.get("fp")
        if fp and r.get("evt") != "err.def":
            count[fp] += 1
            sample.setdefault(fp, r)
    return [{"fp": fp, "n": n, "err": sample[fp].get("err"), "code": sample[fp].get("code"),
             "evt": sample[fp].get("evt"), "msg": (sample[fp].get("msg") or "")[:160]}
            for fp, n in count.most_common()]


def queue(recs):
    """작업(task)별로 서버 응답 시간 합계와 줄 선 시간 합계를 나란히 본다."""
    rows = collections.defaultdict(lambda: {"req_n": 0, "req_s": 0.0, "queue_s": collections.Counter(), "wait_s": 0.0})
    for r in recs:
        task = r.get("task") or "-"
        if r.get("evt") == "ai.req.end":
            rows[task]["req_n"] += 1
            rows[task]["req_s"] += r.get("dur_ms", 0) / 1000
        elif r.get("evt") == "queue":
            rows[task]["queue_s"][r.get("kind")] += r.get("ms", 0) / 1000
        elif r.get("evt") == "wait":
            rows[task]["wait_s"] += r.get("s") or 0
    out = []
    for task, v in sorted(rows.items()):
        q = {k: round(x, 2) for k, x in v["queue_s"].most_common()}
        out.append({"task": task, "req_n": v["req_n"], "req_s": round(v["req_s"], 1),
                    "queue_s": round(sum(v["queue_s"].values()), 1), "by_kind": q,
                    "planned_wait_s": round(v["wait_s"], 1)})
    return out


_JOB_NAMES = ("translate.job", "recommend.job", "recommend.more", "glossary")


def jobs(recs):
    """작업 span마다: 시작 설정, 끝 결과, 그 안에서 생긴 요청·판정·비용·대기를 모은다."""
    out = collections.OrderedDict()
    for r in recs:
        evt = r.get("evt", "")
        name, _, edge = evt.rpartition(".")
        if name in _JOB_NAMES and edge == "start":
            row = {k: v for k, v in r.items() if k not in ("evt", "t", "pid", "parent")}
            row.update(name=name, req_n=0, req_fail=0, req_s=0.0, queue_s=0.0, planned_wait_s=0.0,
                       verdicts=collections.Counter(), cost=0.0, out_tok=0)
            out[r.get("span")] = row
            continue
        if name in _JOB_NAMES and edge == "end" and r.get("span") in out:
            row = out[r["span"]]
            row.update({k: v for k, v in r.items() if k not in ("evt", "t", "pid", "ts", "span", "task", "sid")})
            continue
        row = out.get(r.get("job"))
        if row is None:
            continue
        if evt == "ai.req.end":
            row["req_n"] += 1
            row["req_fail"] += 0 if r.get("ok") else 1
            row["req_s"] += r.get("dur_ms", 0) / 1000
        elif evt == "queue":
            row["queue_s"] += r.get("ms", 0) / 1000
        elif evt == "wait":
            row["planned_wait_s"] += r.get("s") or 0
        elif evt == "verdict":
            row["verdicts"][r.get("v")] += 1
        elif evt == "ai.usage":
            row["cost"] += r.get("cost") or 0
            row["out_tok"] += r.get("out_tok") or 0
    for row in out.values():
        row["req_s"] = round(row["req_s"], 1)
        row["queue_s"] = round(row["queue_s"], 1)
        row["planned_wait_s"] = round(row["planned_wait_s"], 1)
        row["cost"] = round(row["cost"], 4)
        row["verdicts"] = dict(row["verdicts"])
    return list(out.values())


def runs(recs):
    """pid별 실행: 시작·끝 시각, 종료 코드. clean=False면 run.end 없이 끝났다 (충돌·강제 종료·아직 실행 중)."""
    by = collections.OrderedDict()
    for r in recs:
        if r.get("evt") == "run.start":
            by[r.get("pid")] = {"pid": r.get("pid"), "app": r.get("app"), "start": r.get("ts"),
                                "last": r.get("ts"), "end": None, "code": None, "clean": False}
        row = by.get(r.get("pid"))
        if row is None:
            continue
        row["last"] = r.get("ts")
        if r.get("evt") == "run.end":
            row.update(end=r.get("ts"), code=r.get("code"), clean=True)
    return list(by.values())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["inflight", "lat", "errors", "queue", "jobs", "runs", "run", "tail"])
    ap.add_argument("n", nargs="?", type=int, default=30)
    ap.add_argument("--file")
    ap.add_argument("--pid", type=int)
    args = ap.parse_args(argv)

    path = args.file or latest_file()
    if not path or not os.path.exists(path):
        print("이벤트 로그 파일이 없습니다.", file=sys.stderr)
        return 1
    recs = load(path)
    if args.cmd == "run":
        rows = [r for r in recs if r.get("evt") in ("run.start", "ai.client")]
    elif args.cmd == "runs":
        rows = runs(recs)
    elif args.cmd == "tail":
        rows = recs[-args.n:]
    else:
        recs, _ = pick_pid(recs, args.pid)
        rows = {"inflight": inflight, "lat": latency, "errors": errors, "queue": queue, "jobs": jobs}[args.cmd](recs)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""이벤트 로그(events_YYYYMMDD.jsonl) 질의 도구.

  python tools/events_query.py inflight   # 응답을 기다리는 AI 요청 (start는 있고 end가 없는 span)
  python tools/events_query.py lat        # 모델별 응답 시간·성공률·오류 코드
  python tools/events_query.py errors     # 오류 지문별 횟수와 대표 메시지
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
    by = collections.defaultdict(list)
    for r in recs:
        if r.get("evt") == "ai.req.end":
            by[r.get("model")].append(r)
    starts = {r.get("span"): r for r in recs if r.get("evt") == "ai.req.start"}
    rows = []
    for model, ends in sorted(by.items(), key=lambda kv: str(kv[0])):
        ok = [e["dur_ms"] for e in ends if e.get("ok")]
        codes = collections.Counter(e.get("code") or e.get("err") for e in ends if not e.get("ok"))
        model = model or (starts.get(ends[0].get("span"), {}).get("model"))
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


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["inflight", "lat", "errors", "run", "tail"])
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
    elif args.cmd == "tail":
        rows = recs[-args.n:]
    else:
        recs, _ = pick_pid(recs, args.pid)
        rows = {"inflight": inflight, "lat": latency, "errors": errors}[args.cmd](recs)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

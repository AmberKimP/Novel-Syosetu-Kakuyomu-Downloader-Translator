import datetime
import os

from system import trans_log
from system.trans_log import TransLogFile, parse_max_lines


class _Clock:
    def __init__(self):
        self.t = datetime.datetime(2026, 12, 9, 0, 55, 0)

    def __call__(self):
        self.t += datetime.timedelta(seconds=1)
        return self.t


def _files(d):
    return sorted(os.listdir(d))


def test_parse_max_lines():
    assert parse_max_lines("5000") == 5000
    assert parse_max_lines(" 10000 줄") == 10000
    assert parse_max_lines("abc") == trans_log.DEFAULT_MAX_LINES
    assert parse_max_lines("5") == trans_log.MIN_MAX_LINES


def test_rotates_with_start_and_end_time(tmp_path):
    w = TransLogFile(str(tmp_path), max_lines=100, now=_Clock())
    for i in range(250):
        w.write(f"line {i}")
    files = _files(tmp_path)
    assert files == [
        "translate.log",
        "translate_20261209-005501_20261209-005640.log",
        "translate_20261209-005641_20261209-005820.log",
    ]
    with open(tmp_path / files[1], encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert len(lines) == 100 and lines[0] == "[2026-12-09 00:55:01.000] line 0"
    with open(tmp_path / "translate.log", encoding="utf-8") as f:
        assert len(f.read().splitlines()) == 50


def test_resumes_existing_file_after_restart(tmp_path):
    clock = _Clock()
    w = TransLogFile(str(tmp_path), max_lines=100, now=clock)
    for i in range(60):
        w.write(f"a {i}")
    w2 = TransLogFile(str(tmp_path), max_lines=100, now=clock)  # 앱 재시작
    for i in range(40):
        w2.write(f"b {i}")
    assert _files(tmp_path) == ["translate_20261209-005501_20261209-005640.log"]


def test_multiline_entry_counts_each_line(tmp_path):
    w = TransLogFile(str(tmp_path), max_lines=100, now=_Clock())
    w.write("head\nsecond\nthird")
    with open(tmp_path / "translate.log", encoding="utf-8") as f:
        assert f.read().splitlines() == ["[2026-12-09 00:55:01.000] head", "    second", "    third"]
    assert w._lines == 3


def test_lowering_limit_rotates_immediately(tmp_path):
    w = TransLogFile(str(tmp_path), max_lines=1000, now=_Clock())
    for i in range(150):
        w.write(f"x {i}")
    w.set_max_lines(100)
    assert len(_files(tmp_path)) == 1 and _files(tmp_path)[0].startswith("translate_")


def test_reads_old_lines_without_millis():
    assert trans_log._parse_ts("[2026-12-09 00:55:01] old") == datetime.datetime(2026, 12, 9, 0, 55, 1)
    assert trans_log._parse_ts("[2026-12-09 00:55:01.123] new") == datetime.datetime(2026, 12, 9, 0, 55, 1)

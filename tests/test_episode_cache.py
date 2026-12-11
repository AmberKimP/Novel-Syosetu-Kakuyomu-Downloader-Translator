"""작품 화 캐시: 같은 작품은 범위가 겹쳐도 이미 번역한 화를 건너뛰고, EPUB은 100화 단위 권으로 만든다."""
import os

import pytest

import down.down as down
from ai import AiTarget
import trans.trans_ai.chunk_utils as chunk_utils
import trans.trans_ai.novel_translator as nt
import trans.trans_ai.pipeline as pipeline
from trans.trans_ai import episode_cache as ec


class _RL:
    async def wait(self):
        pass


class _Worker:
    model_name = "fake"
    rpm = 60
    temperature = 0.1
    br_start = 0
    isno_x = True
    thinking_budget = None
    ai_target = int(AiTarget.OLLAMA)
    max_concurrent = 1
    semaphore = None
    rate_limiter = _RL()


_JA_KO = [('第', '제'), ('話', '화'), ('本文', '본문'), ('です。', '입니다.'), ('長い文', '긴문장'), ('。', '.')]


def _ko(text):
    out = []
    for l in text.splitlines():
        s = l.strip()
        if not s or s == '+---+' or set(s) == {'='}:
            out.append(l)
            continue
        for ja, ko in _JA_KO:
            l = l.replace(ja, ko)
        out.append('[KO]' + l)
    return '\n'.join(out)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(down.downin.base_data, "OUTFOLDER", str(tmp_path))
    calls, epubs = [], []

    async def fake_translate(chunk, **kw):
        calls.append(chunk)
        return _ko(chunk), None, False

    def fake_emit(epub_text, raw, log_callback=None):
        epubs.append(epub_text)
        return True

    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", fake_translate)
    monkeypatch.setattr(chunk_utils, "emit_translation_output", fake_emit)
    monkeypatch.setattr(nt, "emit_translation_output", fake_emit)
    monkeypatch.setattr(nt.config, "prepare_target_keys", lambda targets: "")
    monkeypatch.setattr(nt, "_create_model_workers", lambda *a, **k: [_Worker()])
    monkeypatch.setattr(nt.config, "persist_key_state", lambda: None)
    return {"calls": calls, "epubs": epubs, "out": tmp_path}


def _novel(lo, hi, title="作品A"):
    eps = ''.join(f'+---+\n第{n}話\n本文{n}です。\n' for n in range(lo, hi + 1))
    return f'{title}\n{lo} ~ {hi}\n' + eps


def _run(text, max_chars=5000, key="work:test:1", logs=None):
    return nt.TransAi_All(text, max_chars=max_chars, work_key=key,
                          log_callback=(logs.append if logs is not None else None))


@pytest.mark.parametrize("max_chars", [5000, 20])
def test_overlapping_range_skips_translated_episodes_and_builds_volume(env, max_chars):
    assert _run(_novel(1, 3), max_chars)
    first_calls = len(env["calls"])
    assert first_calls >= 1

    logs = []
    assert _run(_novel(2, 5), max_chars, logs=logs)
    new_src = ''.join(env["calls"][first_calls:])
    assert '第4話' in new_src and '第5話' in new_src
    assert '第2話' not in new_src and '第3話' not in new_src      # 이미 번역한 화는 다시 보내지 않는다
    assert any('전체 4화 중 2화는 이미 번역됨' in l for l in logs)

    vol = env["epubs"][-1]
    assert vol.startswith('作品A_번역\n1 ~ 100\n+---+\n')        # 1~100화 권 하나로
    body = vol.split('+---+', 1)[1]
    order = [body.index(f'[KO]제{n}화') for n in range(1, 6)]
    assert order == sorted(order)                                  # 1~5화가 순서대로 모두 들어 있다
    assert body.count('+---+') == 4                                # 화 5개 = 구분선 4개(첫 화 앞 제외)


def test_volume_split_by_100_episodes(env):
    assert _run(_novel(99, 102))
    vols = env["epubs"][-2:]
    assert vols[0].startswith('作品A_번역\n1 ~ 100\n') and '[KO]제99화' in vols[0] and '第101話' not in vols[0]
    assert vols[1].startswith('作品A_번역\n101 ~ 200\n') and '[KO]제102화' in vols[1] and '第100話' not in vols[1]


def test_unknown_range_falls_back_to_single_epub_but_still_caches(env):
    text = '作品A\n1 ~ 10\n' + _novel(1, 3).split('\n', 2)[2]          # 화 개수(3) ≠ 범위(10)
    assert _run(text)
    assert env["epubs"][-1].startswith('作品A_번역\n1 ~ 10\n+---+\n')   # 예전 방식 한 권
    n = len(env["calls"])
    assert _run(_novel(1, 3))                                          # 같은 화 → 번역 요청 없음
    assert len(env["calls"]) == n


def test_different_work_does_not_share_cache(env):
    assert _run(_novel(1, 2))
    n = len(env["calls"])
    # 같은 원문이라도 다른 작품 키면 화 캐시를 같이 쓰지 않는다 (제목이 같으면 실행별 청크 폴더가 겹치므로 제목은 바꾼다)
    assert _run(_novel(1, 2, title="作品B"), key="work:test:other")
    assert len(env["calls"]) > n


def test_edited_chunk_is_reflected_by_change_file(env):
    from trans.trans_ai.change_translator import Change_file
    assert _run(_novel(1, 2))
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 2', 5000)[2]
    path = os.path.join(ai_dir, '1.txt')
    with open(path, encoding='utf-8') as f:
        text = f.read()
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text.replace('[KO]본문2입니다.', '고친 본문2'))      # 청크 뷰어에서 고친 것처럼
    with open(os.path.join(ai_dir, '7.txt'), 'w', encoding='utf-8') as f:
        f.write('예전 실행의 남은 청크')                                   # 계획에 없는 청크는 무시
    assert Change_file(ai_dir, 5000)
    vol = env["epubs"][-1]
    assert '고친 본문2' in vol and '예전 실행' not in vol
    env["calls"].clear()
    assert _run(_novel(2, 2))                                          # 고친 번역이 화 캐시에 들어갔다
    assert not env["calls"] and '고친 본문2' in env["epubs"][-1]


def test_multi_batch_uses_shared_cache(env, tmp_path):
    f1 = tmp_path / 'a1.txt'
    f1.write_text(_novel(1, 3), encoding='utf-8')
    assert _run(_novel(1, 2))
    env["calls"].clear()
    saved = nt.TransAi_Multi([{'path': str(f1), 'title': 'work:test:1'}], max_chars=5000)
    assert saved
    assert '第3話' in ''.join(env["calls"]) and '第1話' not in ''.join(env["calls"])
    vol = env["epubs"][-1]
    assert vol.startswith('作品A_번역\n1 ~ 100\n') and all(f'[KO]제{n}화' in vol for n in (1, 2, 3))


# ---------- 단위 ----------
def _cache(tmp_path, raw=False, rng='1 ~ 3'):
    c = ec.WorkCache(str(tmp_path / 'w'), raw, '作品A')
    c.range = ec.parse_range(rng)
    return c


def test_parse_range():
    assert ec.parse_range('51 ~ 55') == (51, 55)
    assert ec.parse_range('5') == (5, 5)
    assert ec.parse_range('作者名') is None and ec.parse_range('5 ~ 3') is None


def test_long_episode_parts_assembled_when_all_done(tmp_path):
    c = _cache(tmp_path, rng='1')
    body = '第1話\n' + ''.join(f'長い文{i}。\n' for i in range(30))
    plan = c.plan(body, 60)
    assert len(plan) > 1 and all('part' in m for _, _, m in plan)
    key = plan[0][2]['part']['k']
    for src, _, meta in plan[:-1]:
        c.harvest(meta, _ko(src))
    assert c.get(key) is None                      # 조각이 다 모이기 전에는 화 전체가 없다
    c.harvest(plan[-1][2], _ko(plan[-1][0]))
    assert c.get(key) == _ko(body).strip()
    again = c.plan(body, 60)                       # 다음에는 기존 번역 한 청크
    assert len(again) == 1 and again[0][1] is not None


def test_mismatched_boundaries_not_cached(tmp_path):
    c = _cache(tmp_path)
    body = _novel(1, 3).split('+---+\n', 1)[1]
    (src, pre, meta), = c.plan(body, 5000)
    assert not c.harvest(meta, _ko(src).replace('+---+\n', '', 1))   # AI가 구분선 하나를 빠뜨림
    assert all(c.get(e['k']) is None for e in meta['eps'])


def test_raw_format_plan_and_harvest(tmp_path):
    c = _cache(tmp_path, raw=True, rng='1 ~ 2')
    eq = '=' * 30
    body = f'{eq}\n第1話\n{eq}\n\n本文1\n\n{eq}\n第2話\n{eq}\n\n本文2\n'
    (src, pre, meta), = c.plan(body, 5000)
    assert pre is None and len(meta['eps']) == 2 and c.numbered
    assert c.harvest(meta, _ko(src))
    (src2, pre2, _), = c.plan(body, 5000)
    assert pre2 is not None and '[KO]본문1' in pre2 and '[KO]본문2' in pre2


def test_failed_episode_falls_back_to_single_epub(env, monkeypatch):
    """이번 파일의 화가 번역에 실패하면 권에서 조용히 빠지지 않게 예전 방식 한 권(실패 표시 포함)으로 만든다."""
    async def failing(chunk, **kw):
        env["calls"].append(chunk)
        if '第2話' in chunk:
            raise RuntimeError('boom')
        return _ko(chunk), None, False
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", failing)
    logs = []
    _run(_novel(1, 3), max_chars=20, logs=logs)
    epub = env["epubs"][-1]
    assert epub.startswith('作品A_번역\n1 ~ 3\n') and '[번역 실패' in epub
    assert any('화 캐시에 없어' in l for l in logs)
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async",
                        lambda chunk, **kw: _async_ko(env, chunk))
    env["calls"].clear()
    assert _run(_novel(1, 3), max_chars=20)        # 실패 표시는 캐시에 없으므로 2화만 다시 번역
    assert len(env["calls"]) == 1 and '第2話' in env["calls"][0]
    assert env["epubs"][-1].startswith('作品A_번역\n1 ~ 100\n')


async def _async_ko(env, chunk):
    env["calls"].append(chunk)
    return _ko(chunk), None, False


def test_old_chunk_file_without_hash_not_trusted(env):
    """이전 버전 청크 파일(원문 해시 없음)은 화 캐시 모드에서 재사용·저장하지 않는다."""
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 1', 5000)[2]
    with open(os.path.join(ai_dir, '1.txt'), 'w', encoding='utf-8') as f:
        f.write('엉뚱한 다른 청크 번역')
    assert _run(_novel(1, 1))
    assert len(env["calls"]) == 1 and '엉뚱한' not in env["epubs"][-1]


def test_untranslated_or_failed_text_not_cached(tmp_path):
    c = _cache(tmp_path, rng='1')
    (src, _, meta), = c.plan('第1話\n本文1です。\n', 5000)
    assert not c.harvest(meta, src)                                   # 일본어 그대로(원문 유지)
    assert not c.harvest(meta, '\n+---+\n\n[번역 실패: 1번째 청크]\n\nerror+---+\n\nerror 청크 next\n')
    assert c.get(meta['eps'][0]['k']) is None


def test_stale_plan_cleared_without_work(env):
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 2', 5000)[2]
    assert _run(_novel(1, 2))
    assert ec.load_plan(ai_dir) is not None
    import asyncio
    asyncio.run(pipeline.run_translation_batch(
        [pipeline.TranslationItem(1, '第1話\n')], [_Worker()], '作品A_1 ~ 2', 5000,
        os.path.join(str(env["out"]), 'x.json'), 'x'))
    assert ec.load_plan(ai_dir) is None


# ---- 화 구분선이 깨진 번역 (로그 분석 2026-12-11) ----
def test_fix_marker_lines():
    from trans.trans_ai_utils import fix_marker_lines
    assert fix_marker_lines('가\n+---+,\n나\n「+---+」\n') == '가\n+---+\n나\n+---+\n'
    assert fix_marker_lines('가\r\n+---+.\r\n') == '가\r\n+---+\r\n'
    assert fix_marker_lines('a+---+b\n') == 'a+---+b\n'            # 글자 사이에 든 것은 구분선이 아니다
    assert fix_marker_lines('+---+,\n', raw=True) == '+---+,\n'


def _translate_with(monkeypatch, fn):
    calls = []

    async def fake(chunk, **kw):
        calls.append(chunk)
        return fn(_ko(chunk)), None, False
    monkeypatch.setattr(pipeline, "translate_chunk_safe_async", fake)
    return calls


def test_marker_with_comma_is_repaired_and_cached(env, monkeypatch):
    calls = _translate_with(monkeypatch, lambda t: t.replace('\n+---+\n', '\n+---+,\n'))
    logs = []
    assert _run(_novel(1, 3), logs=logs)
    assert not any('화 경계' in l for l in logs)
    assert '+---+,' not in env["epubs"][-1]
    n = len(calls)
    assert _run(_novel(1, 3))                                          # 화 캐시에 들어갔다: 다시 요청하지 않는다
    assert len(calls) == n


def test_missing_marker_registers_failed_chunk_and_retranslates_next_run(env, monkeypatch):
    broken = {"on": True}
    calls = _translate_with(monkeypatch, lambda t: t.replace('\n+---+\n', '\n') if broken["on"] else t)
    logs = []
    assert _run(_novel(1, 3), logs=logs) is not None
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 3', 5000)[2]
    assert any('화 경계가 원문과 다름' in l and '실패 청크로 기록' in l for l in logs)
    assert 1 in chunk_utils.load_failed(ai_dir)                       # 실패 청크로 등록 (배치 번역 창 '번역 오류')
    assert chunk_utils.load_failed_reasons(ai_dir)[1][0] == chunk_utils.REASON_BOUNDARY
    assert not os.path.exists(os.path.join(ai_dir, '1.txt'))           # 다음 실행이 건너뛰지 않게 옮겨 둔다
    assert os.path.exists(os.path.join(ai_dir, '1_boundary.txt'))
    n = len(calls)
    broken["on"] = False
    assert _run(_novel(1, 3))
    assert len(calls) == n + 1                                         # 그 청크를 다시 번역했다
    assert 1 not in chunk_utils.load_failed(ai_dir)
    assert not os.path.exists(os.path.join(ai_dir, '1_boundary.txt'))


def test_saved_chunk_with_missing_marker_is_registered_failed(env, monkeypatch):
    """이미 저장된 청크 파일의 화 경계가 틀렸으면(예전 실행) 건너뛰지 않고 실패 청크로 등록한다."""
    assert _run(_novel(1, 3))
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 3', 5000)[2]
    path = os.path.join(ai_dir, '1.txt')
    with open(path, encoding='utf-8') as f:
        text = f.read()
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text.replace('\n+---+\n', '\n', 1))
    logs = []
    assert _run(_novel(1, 3), key="work:test:fresh", logs=logs) is not None   # 화 캐시가 빈 작품 키: 저장된 청크를 읽는다
    assert any('화 경계가 원문과 다름' in l and '실패 청크로 기록' in l for l in logs)
    assert 1 in chunk_utils.load_failed(ai_dir) and os.path.exists(os.path.join(ai_dir, '1_boundary.txt'))


def test_boundary_failure_streak_warns(env, monkeypatch):
    """화 경계가 실행마다 계속 틀리면 '여러 번 연속 실패' 경고를 띄운다 (검열 차단 경고와 같은 방식)."""
    _translate_with(monkeypatch, lambda t: t.replace('\n+---+\n', '\n'))
    warn = f'화 경계 불일치로 {chunk_utils.BOUNDARY_MANUAL_STREAK}번 이상 연속 실패'
    for n in range(1, chunk_utils.BOUNDARY_MANUAL_STREAK + 1):
        logs = []
        _run(_novel(1, 3), logs=logs)
        ai_dir = nt.prepare_output_paths('作品A_1 ~ 3', 5000)[2]
        assert chunk_utils.load_failed_reasons(ai_dir)[1] == (chunk_utils.REASON_BOUNDARY, n)
        assert any(warn in l for l in logs) == (n == chunk_utils.BOUNDARY_MANUAL_STREAK)


def test_plan_summary_counts_broken_saved_chunk_separately(env):
    """번역 계획 로그: 화 경계가 틀린 저장 청크는 '저장된 청크 재사용'이 아니라 '화 경계 불일치'로 센다."""
    assert _run(_novel(1, 3))
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 3', 5000)[2]
    path = os.path.join(ai_dir, '1.txt')
    with open(path, encoding='utf-8') as f:
        text = f.read()
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text.replace('\n+---+\n', '\n', 1))
    logs = []
    _run(_novel(1, 3), key="work:test:fresh", logs=logs)
    plan = [l for l in logs if '번역 계획' in l]
    assert plan and '저장된 청크 재사용 0개' in plan[0] and '화 경계 불일치 1개' in plan[0]
    assert '실제 번역 0개' in plan[0]


def test_saved_chunk_with_comma_marker_is_repaired_on_disk(env):
    assert _run(_novel(1, 3))
    ai_dir = nt.prepare_output_paths('作品A_1 ~ 3', 5000)[2]
    path = os.path.join(ai_dir, '1.txt')
    with open(path, encoding='utf-8') as f:
        text = f.read()
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text.replace('\n+---+\n', '\n+---+,\n'))
    n = len(env["calls"])
    logs = []
    assert _run(_novel(1, 3), key="work:test:fresh", logs=logs)
    assert len(env["calls"]) == n and not any('화 경계' in l for l in logs)   # 다시 번역하지 않는다
    with open(path, encoding='utf-8') as f:
        assert '+---+,' not in f.read()                                      # 파일도 고쳐 썼다

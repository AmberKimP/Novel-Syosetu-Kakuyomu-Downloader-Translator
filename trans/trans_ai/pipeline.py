import asyncio
import os
import re
import time
import down.down as down
from ai import AiTarget
from trans.prompt_sanitizer import get_safety_settings
from trans.trans_ai_utils import save_translation_json, save_translation_txt, episode_range_labels, fix_marker_lines
from . import config
from .config import ForceStopException
from .chunk_utils import (
    clear_pieces,
    _is_stopped, prepare_output_paths, read_chunk_cache, write_chunk_cache, emit_translation_output,
    attach_last_success, previous_failed, update_failed, is_failure_text, too_much_japanese,
    pieces_dir_of, REASON_CENSOR, REASON_OVERLOAD, REASON_OTHER, REASON_BOUNDARY, CENSOR_MANUAL_STREAK, BOUNDARY_MANUAL_STREAK,
)
from system import events
from .chunk_translator import translate_chunk_safe_async, ChunkFailedError, CensorBlockedError, ServerOverloadError
from .episode_cache import emit_volumes, clear_plan
from .runner import run_worker_pool
from .new_terms import make_collector, strip_new_terms_block
from . import term_conflicts
from .model_worker import apply_batch_mode, worker_supports_batch
from ai import usage as ai_usage


def _start_claude_run(workers, pending_items, log_callback, check_i):
    """이번 실행의 유료 AI 사용량 계측기를 건다(비용 상한·배치 모드 포함)."""
    def _log(msg):
        if log_callback and not (check_i and check_i()):
            log_callback(msg)

    capped = {int(AiTarget.CLAUDE)}
    if config.BUDGET_INCLUDE_GEMINI:
        capped |= {int(AiTarget.GEMINI), int(AiTarget.VERTEX)}
    targets = {int(w.ai_target) for w in workers}
    has_capped = bool(targets & capped)
    wanted = set()
    if config.CLAUDE_BATCH:
        wanted.add(int(AiTarget.CLAUDE))
    if config.GEMINI_BATCH:
        wanted.add(int(AiTarget.GEMINI))
    # 배치를 지원하는 모델(Claude 전체, Gemini는 gemini-*)이 실제로 쓰일 때만 켠다
    batch = {int(w.ai_target) for w in workers if int(w.ai_target) in wanted and worker_supports_batch(w)}
    run = ai_usage.start_run(config.CLAUDE_BUDGET_USD if has_capped else 0, batch, _log, capped)
    if batch:
        apply_batch_mode(workers, pending_items, batch)
        names = ', '.join(ai_usage.target_label(t) for t in sorted(batch))
        _log(f'{names} 배치 모드: 남은 청크를 배치로 묶어 보냅니다 (50% 할인, 결과까지 수 분~수 시간)')
    if run.budget_usd > 0:
        names = ', '.join(ai_usage.target_label(t) for t in sorted(targets & capped))
        _log(f'AI 비용 상한: 이번 실행 약 ${run.budget_usd:g} (적용: {names}, 도달하면 해당 AI로는 남은 청크를 보내지 않습니다)')
    return run, _log


def work_tag(n, title, width=10):
    """로그 줄머리에 쓰는 짧은 작품 이름표: '#2 이세계 식당_1'. 전체 이름은 시작할 때 '작품 #2 = 이름' 한 줄로 남긴다."""
    return f'#{n} {str(title or "").strip()[:width]}'.rstrip()


def _chunk_logger(log_callback, tag):
    """여러 작품을 함께 돌릴 때 청크 줄('[467 - 모델] [0] [시도 1/3] ...')에 작품 이름표를 붙인다."""
    if not log_callback or not tag:
        return log_callback
    return lambda msg: log_callback(f'[{tag}] {msg}')


class _Handoff:
    """크레딧 소진·비용 상한으로 막힌 AI의 청크를 아직 쓸 수 있는 다른 AI 워커에게 넘긴다.

    asyncio 한 스레드 안에서만 쓰며, 확인과 put_nowait 사이에 await가 없어 경쟁이 없다.
    """

    IDLE_POLL = 0.2

    def __init__(self, run, workers):
        self.run = run
        # AI -> 아직 끝나지 않은 워커 태스크 수. 태스크가 시작되기 전부터 세어 둬야
        # 첫 요청이 곧바로 실패해도 넘겨받을 워커가 있다는 것을 안다(run_worker_pool과 같은 개수).
        self.active = {}
        for w in workers:
            t = int(w.ai_target)
            self.active[t] = self.active.get(t, 0) + int(w.max_concurrent)
        self.in_flight = {}  # AI -> 처리 중인 청크 수

    def leave(self, worker):
        t = int(worker.ai_target)
        self.active[t] = self.active.get(t, 1) - 1

    def blocked(self, worker):
        return self.run.blocked(worker.ai_target)

    def begin(self, worker):
        t = int(worker.ai_target)
        self.in_flight[t] = self.in_flight.get(t, 0) + 1

    def end(self, worker):
        t = int(worker.ai_target)
        self.in_flight[t] = self.in_flight.get(t, 1) - 1

    def should_wait(self, worker):
        """큐가 비었어도 다른 AI가 처리 중인 청크가 있으면 기다린다: 그 AI가 멈추면 청크를 넘겨받아야 한다."""
        if self.blocked(worker):
            return False
        mine = int(worker.ai_target)
        return any(n > 0 and t != mine for t, n in self.in_flight.items())

    def try_requeue(self, worker, entry, queue, check, check_i):
        """막힌 AI의 청크를 다시 큐에 넣는다. 받아 줄 다른 AI 워커가 없으면 False."""
        if _is_stopped(check, check_i) or not self.blocked(worker):
            return False
        if not any(n > 0 and not self.run.blocked(t) for t, n in self.active.items()):
            return False
        queue.put_nowait(entry)
        return True


def _harvest(work, item, text, log_callback, check_i, label='', skip_cached=False):
    """끝난 청크를 작품 화 캐시에 나눠 저장한다 (다른 범위를 번역할 때 이 화들은 건너뛴다).

    skip_cached: 화가 모두 이미 캐시에 있으면 다시 저장하지 않는다 (디스크에서 건너뛴 청크: 실행마다 같은 로그가 반복되지 않게).
    반환: 저장하지 못한 이유 ('' = 저장했거나 할 것 없음). 화 경계가 원문과 다르면(_boundary_broken) 로그는 호출자가 남긴다:
    그 청크는 실패 청크로 기록해 다음 실행에서 다시 번역한다."""
    meta = getattr(item, 'ep_meta', None)
    if work is None or not meta:
        return ''
    try:
        if skip_cached and work.has_all(meta):
            return ''
        why = work.harvest_check(meta, text)
        if why and 'eps' in meta and not _boundary_broken(why) and log_callback and not (check_i and check_i()):
            log_callback(f'{label}[{_chunk_tag(item)}] 화 캐시에 저장하지 않음: {why} (다음 번역 때 이 화들은 다시 번역)')
        return why or ''
    except Exception as e:
        if log_callback and not (check_i and check_i()):
            log_callback(f'{label}[{_chunk_tag(item)}] 화 캐시 저장 실패: {e}')
        return ''


def _boundary_broken(why):
    """화 캐시 저장 실패 이유가 '화 경계가 원문과 다름'인가: 번역문의 화 구분선이 빠지거나 더 생겼다 (다시 번역해야 한다)."""
    return bool(why) and why.startswith('화 경계가 원문과 다름')


def _log_boundary_failed(log_callback, check_i, label, item, why):
    if log_callback and not (check_i and check_i()):
        log_callback(f'{label}[{_chunk_tag(item)}] {why}: 실패 청크로 기록합니다 (지금 번역은 그대로 두고, '
                     f'같은 파일을 다시 번역하면 이 청크만 다시 번역)')




def _warn_short_glossary_keys(dicts, log_callback, check_i=None, label=''):
    """용어집의 한 글자 원어를 알린다: 그 글자가 나오는 모든 청크에 이름으로 번역하라는 지시가 붙는다
    ('雪 → 유키'면 '눈'이 나오는 청크마다 '유키'로 번역하라고 한다). 사용자가 넣은 용어라 지우지는 않는다."""
    if not dicts or not log_callback or (check_i and check_i()):
        return
    short = [f'{k}→{v}' for k, v in dicts.items() if len(str(k).strip()) == 1]
    if not short:
        return
    shown = ', '.join(short[:10]) + (f' 외 {len(short) - 10}개' if len(short) > 10 else '')
    log_callback(f'{label}알림: 용어집에 한 글자 원어가 {len(short)}개 있습니다 ({shown}). '
                 f'그 글자가 일반 단어로 쓰인 곳도 이름으로 번역될 수 있으니 [22] 용어집 관리 창에서 확인하세요')


def _find_mismatched_glossary_terms(dicts):
    """긴 용어(풀네임)의 번역에 그 안에 든 짧은 용어(성·이름)의 번역이 없는 쌍을 찾는다.
    반환: [(긴 원어, 긴 번역, 짧은 원어, 짧은 번역)]. 한 글자 원어는 따로 알리므로 뺀다."""
    terms = [(str(k).strip(), str(v).strip()) for k, v in (dicts or {}).items()]
    terms = [(k, v) for k, v in terms if len(k) > 1 and v]
    found = []
    for short, short_ko in terms:
        # '성검(엑스칼리버)'처럼 번역어가 여럿이면 하나만 들어 있어도 맞는 것으로 본다
        options = [o for o in re.split(r'[()（）,/]', re.sub(r'\s+', '', short_ko)) if o]
        # 가타카나 낱말의 일부일 뿐인 것('フレッド' 속 'レッド')은 같은 이름으로 보지 않는다
        pattern = re.escape(short)
        if re.match(r'[ァ-ヺー]', short):
            pattern = r'(?<![ァ-ヺー])' + pattern
        if re.search(r'[ァ-ヺー]$', short):
            pattern += r'(?![ァ-ヺー])'
        for full, full_ko in terms:
            if len(full) <= len(short) or short not in full or not re.search(pattern, full):
                continue
            target = re.sub(r'\s+', '', full_ko)
            if options and not any(o in target for o in options):
                found.append((full, full_ko, short, short_ko))
    return found


def _warn_mismatched_glossary_terms(dicts, log_callback, check_i=None, label=''):
    """풀네임과 성·이름의 번역이 어긋난 용어를 알린다. 일부러 다르게 둔 것일 수 있어 고치지는 않는다."""
    if not dicts or not log_callback or (check_i and check_i()):
        return
    found = _find_mismatched_glossary_terms(dicts)
    if not found:
        return
    shown = ', '.join(f'{a}→{b} / {c}→{d}' for a, b, c, d in found[:10])
    if len(found) > 10:
        shown += f' 외 {len(found) - 10}쌍'
    log_callback(f'{label}알림: 용어집에 서로 겹치지만 번역이 다른 용어가 {len(found)}쌍 있습니다 ({shown}). '
                 f'같은 인물이 다른 이름으로 번역될 수 있으니 [22] 용어집 관리 창에서 확인하세요')


async def _settle_term_conflicts(collector, chunk_key, item, result_text, worker, session_id,
                                 done_chunks, save_again, log_callback, check, check_i):
    """이 청크가 보고한 새 용어 충돌을 정리한다 (term_conflicts). 반환: 이 청크의 최종 번역문.

    틀린 이름은 번역문에서 맞는 이름으로 바꾼다 (다시 번역하지 않는다: term_conflicts.fix_names).
    done_chunks() -> [(pos, item, 청크 번호, 번역문)] 이번 실행에서 끝난 다른 청크,
    save_again(pos, item, text): 이름을 고친 다른 청크를 저장한다.
    호출자는 반환 직후(await 없이) 이 청크를 끝난 청크로 등록해야 한다: 그래야 그 뒤의 용어집 수정은 다른 청크가 이 청크를 고친다."""
    if collector is None or not config.AUTO_NEW_TERMS:
        return result_text

    def stopped():
        try:
            return bool((check and check()) or (check_i and check_i()))
        except Exception:
            return True

    def log(msg):
        if log_callback and not (check_i and check_i()):
            log_callback(msg)

    async def judge(src, existing, proposed, context):
        return await term_conflicts.ai_judge(
            src, existing, proposed, context, worker.model_name, worker.ai_target, session_id,
            rate_limiter=getattr(worker, 'rate_limiter', None), semaphore=getattr(worker, 'semaphore', None),
            stopped=stopped, log_callback=log_callback)

    def live(entries):
        """아직 유효한 수정만: 이름이 다시 바뀌어 '틀린 이름'이 지금 용어집 이름이 된 것은 뺀다."""
        return [r for r in entries if collector.current(r[0]) != r[1]]

    def current_fix(entries):
        """틀린 이름을 지금 용어집 이름으로 바꾸는 목록 (그사이 이름이 또 바뀌었으면 마지막 이름으로)."""
        return [(src, wrong, collector.current(src) or right) for src, wrong, right in live(entries)]

    source = item.source_text or item.orig_text
    fix_this, replaced = await term_conflicts.resolve(
        collector, chunk_key, result_text, source, judge, log, stopped=stopped)

    if replaced and not stopped():
        for pos, other, key, _text in done_chunks():
            if stopped():
                break
            # 앞 반복의 저장으로 바뀌었을 수 있다: 지금 글을 다시 읽는다 (읽기부터 저장 직전까지 await 없음)
            text = next((t for p, _i, _k, t in done_chunks() if p == pos), _text)
            other_src = other.source_text or other.orig_text or ''
            fixes = [f for f in current_fix(replaced) if f[0] in other_src]   # 이 청크 원문에 있는 원어만
            if not term_conflicts.needs_fix(other_src, text, fixes, collector.known_targets()):
                continue
            fixed = term_conflicts.fix_names(text, fixes, collector.known_targets(), source=other_src, log=log)
            if fixed == text:
                continue
            await save_again(pos, other, fixed)
            log(f'[용어 충돌] 청크 {key}: 이름을 고쳐 다시 저장했습니다 (다시 번역하지 않음)')

    # 이 청크가 번역되는 동안 다른 청크가 용어집을 고쳤으면, 이 청크도 옛 이름을 썼을 수 있다
    history = collector.replaced_history()
    late = [f for f in current_fix([r for r in history if r not in replaced]) if f[0] in (source or '')]
    if late and term_conflicts.needs_fix(source, result_text, late, collector.known_targets()):
        fix_this = list(fix_this) + late
        log(f'[용어 충돌] 청크 {chunk_key}: 번역 중에 용어집이 고쳐져 옛 이름이 남았습니다 -> 이름을 고칩니다')
    if fix_this:
        result_text = term_conflicts.fix_names(result_text, fix_this, collector.known_targets(), source=source, log=log)
    return result_text


def _save_on_stop(file_path, text, item):
    """용어 충돌 정리 중 강제 중지: 이 청크의 (이미 성공한) 번역은 저장해 둔다."""
    try:
        write_chunk_cache(file_path, text, item.source_text or item.orig_text)
    except Exception:
        pass


def _chunk_tag(item):
    """로그용 청크 이름: 여러 파일을 한 번에 번역하면 번역기 로그의 전체 번호도 함께 적는다 (같은 청크를 찾을 수 있게).
    실패 요약·조각 폴더·failed.json은 파일 안 번호를 쓰므로 두 번호를 함께 적어야 서로 이어진다."""
    g = getattr(item, 'global_idx', None)
    return f'{item.idx}번 청크' + (f' (번역 로그 번호 {g})' if g is not None and g != item.idx else '')


def _stale_untranslated(saved_text, item, prefix, log_callback, check_i):
    """저장된 청크 파일에 일본어가 많이 남았는가 (이전 버전이 분할 한계에서 원문을 그대로 저장한 파일).

    True면 건너뛰지 않고 다시 번역한다. 원문 자체에 일본어가 거의 없는 청크(번역 생략)는 해당하지 않는다."""
    if not too_much_japanese(saved_text) or not too_much_japanese(item.source_text or item.orig_text or ''):
        return False
    if log_callback and not (check_i and check_i()):
        try:
            from trans.trans_ai_utils import get_japanese_ratio
            ratio = f' ({get_japanese_ratio(saved_text):.1f}%)'
        except Exception:
            ratio = ''
        log_callback(f'{prefix}저장된 파일에 일본어가 많이 남음{ratio} → 다시 번역')
    return True


def _write_plan(work, ai_dir, items, log_callback, check_i, label=''):
    if work is None:
        clear_plan(ai_dir)
        return
    try:
        work.write_plan(ai_dir, items)
    except Exception as e:
        if log_callback and not (check_i and check_i()):
            log_callback(f'{label}화 캐시 계획 저장 실패: {e}')


def _failure_text(item):
    """실패한 청크 자리에 넣을 글: 마지막 성공본 → (소설) 실패 표시 → (JSON) 원문."""
    prev = getattr(item, 'prev_translation', None)
    if prev:
        return prev
    if item.on_error == 'novel':
        return f'''
+---+

[번역 실패: {item.idx}번째 청크]

error+---+

error 청크 next

'''
    return item.source_text


def _drop_error_file(ai_dir, idx):
    for name in (f'{idx}_error.txt',      # 예전 실행의 실패 원문 (이번에 성공)
                 f'{idx}_boundary.txt'):  # 화 경계가 틀려 따로 둔 예전 번역 (이번에 성공)
        try:
            os.remove(f'{ai_dir}/{name}')
        except OSError:
            pass


def _repair_saved_markers(file_path, text, item, raw):
    """저장된 청크의 깨진 화 구분선('+---+,')을 고치고, 고쳤으면 파일에도 다시 쓴다 (청크 탭·EPUB 다시 만들기도 같은 글을 읽게)."""
    fixed = fix_marker_lines(text, raw)
    if fixed != text:
        try:
            write_chunk_cache(file_path, fixed, item.source_text or item.orig_text)
        except Exception:
            pass
    return fixed


def _mark_boundary(idx, broken, ok_now, failed_now, fail_reasons, fail_times, item):
    """다시 번역해 저장한 다른 청크의 성공/실패 기록을 화 경계 검사 결과에 맞춘다 (호출자가 lock 을 잡는다).
    아직 끝나지 않은 청크는 그 청크가 끝날 때 기록하므로 건드리지 않는다."""
    if broken:
        ok_now.discard(idx)
        failed_now[idx] = item.source_text or item.orig_text or ''
        fail_reasons[idx] = REASON_BOUNDARY
        fail_times[idx] = time.time()
    elif fail_reasons.get(idx) == REASON_BOUNDARY:
        failed_now.pop(idx, None)
        fail_reasons.pop(idx, None)
        fail_times.pop(idx, None)
        ok_now.add(idx)


def _shelve_broken_chunk(ai_dir, idx):
    """화 경계가 원문과 다른 청크 파일을 '{idx}_boundary.txt'로 옮긴다: 청크 파일이 남아 있으면 다음 실행이 또 건너뛰어
    다시 번역되지 않는다. 옮긴 번역은 다시 번역이 실패할 때 마지막 성공본으로 쓴다 (_use_shelved_chunk)."""
    try:
        os.replace(f'{ai_dir}/{idx}.txt', f'{ai_dir}/{idx}_boundary.txt')
    except OSError:
        pass


def _use_shelved_chunk(ai_dir, item):
    """따로 둔 예전 번역이 있으면 마지막 성공본으로 붙인다 (다시 번역이 실패해도 실패 표시 대신 그 번역을 쓴다)."""
    if getattr(item, 'prev_translation', None):
        return
    try:
        with open(f'{ai_dir}/{item.idx}_boundary.txt', encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return
    if text.strip():
        item.prev_translation = text


PLAN_CACHE = 'cache'        # 화 캐시로 채운 청크 (번역하지 않음)
PLAN_REUSE = 'reuse'        # 저장된 청크 파일을 그대로 씀
PLAN_BOUNDARY = 'boundary'  # 저장된 청크의 화 경계가 원문과 달라 실패 청크로 기록 (다음 실행에서 다시 번역)
PLAN_TODO = 'todo'          # 이번에 번역을 요청함


def _saved_chunk_state(ai_dir, item, work=None, raw=False):
    """저장된 청크 파일의 쓰임 (번역 단계의 '이미 저장된 파일 존재 → 건너뜀'과 같은 기준, 로그·파일 쓰기 없이).
    PLAN_REUSE: 그대로 씀, PLAN_BOUNDARY: 화 경계가 틀려 실패 청크로 기록, None: 쓸 수 없어 다시 번역."""
    path = f'{ai_dir}/{item.idx}.txt'
    if not item.check_disk_cache or not os.path.exists(path):
        return None
    src = item.source_text or item.orig_text or ''
    meta = getattr(item, 'ep_meta', None)
    try:
        text = fix_marker_lines(strip_new_terms_block(read_chunk_cache(path, src, strict=bool(meta))), raw)
    except Exception:
        return None
    if not text or is_failure_text(text) or (too_much_japanese(text) and too_much_japanese(src)):
        return None
    if work is not None and meta:
        try:
            if not work.has_all(meta) and _boundary_broken(work.boundary_error(meta, text)):
                return PLAN_BOUNDARY
        except Exception:
            pass
    return PLAN_REUSE


def _plan_chunks(ai_dir, items, work=None, raw=False):
    """{청크 번호: PLAN_*}: 이번 실행에서 각 청크를 어떻게 처리할지 (번역 계획 로그·작업 현황 목록)."""
    plan = {}
    for it in items:
        if it.pre_translated is not None:
            plan[it.idx] = PLAN_CACHE
        else:
            plan[it.idx] = _saved_chunk_state(ai_dir, it, work, raw) or PLAN_TODO
    return plan


def _log_plan_summary(ai_dir, items, log_callback, check_i, label='', work=None, raw=False, plan=None):
    """실제로 번역을 요청할 청크 수를 알린다: 화 캐시만 보면 예전 버전으로 번역한 작품은 '전부 번역'처럼 보인다."""
    if not log_callback or (check_i and check_i()) or not items:
        return
    if plan is None:
        plan = _plan_chunks(ai_dir, items, work, raw)
    count = {k: sum(1 for v in plan.values() if v == k) for k in (PLAN_CACHE, PLAN_REUSE, PLAN_BOUNDARY, PLAN_TODO)}
    broken = (f' + 화 경계 불일치 {count[PLAN_BOUNDARY]}개 (실패 청크로 기록, 다음 실행에서 다시 번역)'
              if count[PLAN_BOUNDARY] else '')
    log_callback(f'{label}번역 계획: 청크 {len(items)}개 = 화 캐시 {count[PLAN_CACHE]}개 + 저장된 청크 재사용 '
                 f'{count[PLAN_REUSE]}개{broken} + 실제 번역 {count[PLAN_TODO]}개')


def _listed_chunk_callback(chunk_callback, shown, extra):
    """작업 현황 목록에는 이번 실행에서 처리할 청크만 올린다 (화 캐시·저장된 청크로 끝나는 청크는 빼고).
    목록에 없는 청크는 '완료' 알림을 버린다. 그래도 진행·오류 알림이 오면(예: 저장 파일을 읽지 못해 번역하게 됨)
    그때 카드를 만들 수 있게 라벨·원문·메타를 붙여 보낸다.
    shown: 목록에 올린 카드 번호 set, extra: {카드 번호: 카드에 붙일 필드}."""
    if chunk_callback is None:
        return None

    def cb(ev):
        if isinstance(ev, dict) and ev.get('type') == 'status' and ev.get('idx') not in shown:
            if ev.get('status') == '완료':
                return
            ev = {**extra.get(ev.get('idx'), {}), **ev}
            shown.add(ev.get('idx'))
        chunk_callback(ev)
    return cb


def _log_previous_failed(ai_dir, items, log_callback, check_i, label=''):
    try:
        prev = previous_failed(ai_dir, items)
    except Exception:
        return
    if prev and log_callback and not (check_i and check_i()):
        shown = ', '.join(map(str, prev[:10])) + (' …' if len(prev) > 10 else '')
        log_callback(f'{label}지난 번역에서 실패한 청크 {len(prev)}개 ({shown}) → 다시 번역합니다 (성공한 청크는 저장된 결과를 씁니다)')


def _reconcile_retried(ai_dir, items, parts, failed_now, fail_times, ok_now):
    """실행 중에 청크 탭에서 다시하기로 성공한 실패 청크를 성공으로 바꾼다.
    (실패 뒤에 원문 해시가 맞는 청크 파일이 새로 써졌으면 그 결과를 쓴다. 안 그러면 끝날 때 실패로 되돌린다.)
    반환: 성공으로 바꾼 항목 목록."""
    fixed = []
    for pos, it in enumerate(items):
        if it.idx not in failed_now:
            continue
        path = f'{ai_dir}/{it.idx}.txt'
        try:
            if os.path.getmtime(path) <= fail_times.get(it.idx, 0):
                continue  # 실패 전부터 있던 파일 (예전 성공본)
            text = read_chunk_cache(path, it.source_text or it.orig_text, strict=True)
        except OSError:
            continue
        if text and not is_failure_text(text):
            failed_now.pop(it.idx, None)
            ok_now.add(it.idx)
            parts[pos] = strip_new_terms_block(text)
            fixed.append(it)
    return fixed


def _stop_requested(check, check_i):
    """중지 요청이 있는가 (예외를 던지지 않는다: finally 안에서 쓴다)."""
    try:
        return bool((check and check()) or (check_i and check_i()))
    except Exception:
        return True


OVERLOAD_RETRY_LOG = ('서버 혼잡으로 실패 -> 다른 청크를 모두 번역한 뒤 한 번 더 시도합니다 '
                      '(혼잡은 대개 몇 분~수십 분 뒤 풀린다)')


def _fail_reason(e):
    """failed.json 에 남길 실패 사유."""
    if isinstance(e, CensorBlockedError):
        return REASON_CENSOR
    if isinstance(e, ServerOverloadError):
        return REASON_OVERLOAD
    return REASON_OTHER


def _finish_failed(ai_dir, failed_now, ok_now, log_callback, check_i, label='', reasons=None):
    """실패 청크 번호를 청크 폴더 failed.json 에 남기고 로그로 알린다."""
    try:
        state = update_failed(ai_dir, failed_now, ok_now, reasons)
    except Exception:
        state = {}
    if not failed_now or not log_callback or (check_i and check_i()):
        return
    nums = sorted(failed_now)
    shown = ', '.join(map(str, nums[:10])) + (' …' if len(nums) > 10 else '')
    by_reason = {}
    for n in nums:
        by_reason.setdefault((reasons or {}).get(n, REASON_OTHER), []).append(n)
    why = ', '.join(f'{r} {len(v)}개' for r, v in by_reason.items())
    log_callback(f'{label}실패한 청크 {len(nums)}개 ({shown}): 번호를 기억해 두었습니다 [사유: {why}]. '
                 '같은 파일을 다시 번역하거나 저장 JSON으로 복원하면 이 청크들만 다시 번역합니다.')
    if any(os.path.isdir(pieces_dir_of(ai_dir, n) or '') for n in nums):
        log_callback(f'{label}나눠서 번역하다 실패한 청크는 성공한 조각을 저장해 두었습니다: 다시 실행하면 실패한 조각만 다시 요청합니다.')
    stuck = [n for n in nums if state.get(n, ('', 0))[0] == REASON_CENSOR and state[n][1] >= CENSOR_MANUAL_STREAK]
    if stuck:
        log_callback(
            f'{label}경고: 청크 {", ".join(map(str, stuck))}은(는) 검열 차단으로 {CENSOR_MANUAL_STREAK}번 이상 연속 실패했습니다. '
            '자동 번역으로는 풀리지 않을 수 있습니다: 청크 탭에서 막힌 부분을 직접 번역·수정하거나, '
            '다른 AI 모델이나 세분화 검열 설정으로 다시 시도해 보세요.')
    looping = [n for n in nums if state.get(n, ('', 0))[0] == REASON_BOUNDARY and state[n][1] >= BOUNDARY_MANUAL_STREAK]
    if looping:
        log_callback(
            f'{label}경고: 청크 {", ".join(map(str, looping))}은(는) 화 경계 불일치로 {BOUNDARY_MANUAL_STREAK}번 이상 연속 실패했습니다. '
            '다시 번역해도 화 구분선(+---+)이 맞지 않습니다: 청크 탭에서 번역문의 화 구분선을 원문에 맞게 직접 고치거나, '
            '다른 AI 모델로 다시 시도해 보세요.')


class TranslationItem:
    def __init__(self, idx, source_text=None, orig_text=None, pre_translated=None, check_disk_cache=False, on_error='novel', log_extra=None, ep_meta=None, prev_translation=None):
        # 마지막으로 성공한 번역: 이번 번역이 실패하면 실패 표시·원문 대신 이것을 결과와 저장 JSON에 남긴다
        self.prev_translation = prev_translation
        self.ep_meta = ep_meta  # 작품 화 캐시: 이 청크에 든 화들 (episode_cache.WorkCache.plan)
        self.idx = idx
        self.source_text = source_text
        self.orig_text = orig_text if orig_text is not None else (source_text or '')
        self.pre_translated = pre_translated
        self.check_disk_cache = check_disk_cache
        self.on_error = on_error
        self.log_extra = log_extra


async def _run_translation_batch_body(
    items,
    workers,
    title,
    max_chars,
    json_path,
    json_title,
    raw=False,
    dicts=None,
    check=None,
    check_i=None,
    progress_callback=None,
    log_callback=None,
    raw_txt_info=None,
    epub_text_builder=None,
    session_id=None,
    chunk_callback=None,
    glossary_title=None,
    work=None
):
    out, safe, ai_dir = prepare_output_paths(title, max_chars)
    _write_plan(work, ai_dir, items, log_callback, check_i)
    attach_last_success(items, json_path)
    _log_previous_failed(ai_dir, items, log_callback, check_i)
    plan = _plan_chunks(ai_dir, items, work, raw)
    _log_plan_summary(ai_dir, items, log_callback, check_i, plan=plan)
    _warn_short_glossary_keys(dicts, log_callback, check_i)
    _warn_mismatched_glossary_terms(dicts, log_callback, check_i)
    failed_now = {}  # 이번에 실패한 청크 번호 -> 원문
    fail_reasons = {}  # 실패 사유 (검열 차단·서버 혼잡·번역 실패)
    fail_times = {}  # 실패한 시각 (그 뒤 청크 탭 다시하기로 파일이 생겼는지 본다)
    ok_now = set()   # 이번에 성공했거나 저장된 결과를 쓴 청크 번호
    safety_settings = get_safety_settings()
    # glossary_title이 None이면 세션에 등록된 작품명을 쓴다
    term_collector = make_collector(session_id, glossary_title, dicts, log_callback, check_i=check_i)

    translated_parts = [None] * len(items)
    original_chunks = [None] * len(items)
    fresh_text = {}   # 이번 실행에서 번역을 마친 청크 위치 -> 번역문 (용어 충돌로 다시 번역할 후보)
    queue = asyncio.Queue()

    for pos, item in enumerate(items):
        await queue.put((pos, item))

    completed_count = 0
    ignored = False
    lock = asyncio.Lock()
    total_items = len(items)
    pending_items = sum(1 for it in items if it.pre_translated is None)
    claude_run, _run_log = _start_claude_run(workers, pending_items, log_callback, check_i)
    handoff = _Handoff(claude_run, workers)
    overload_deferred = []    # 서버 혼잡으로 실패해 큐가 빈 뒤 한 번 더 보낼 (pos, item)
    overload_retried = set()  # 이미 한 번 미룬 청크 번호
    if chunk_callback:
        first_w = workers[0] if workers else None
        cards = [
            {
                'idx': it.idx,
                'label': f'청크 {it.idx} ({ep_label})',
                'source': it.orig_text or it.source_text or '',
                'status': '대기중',
                'result': '',
            }
            for it, ep_label in zip(items, episode_range_labels([i.orig_text or i.source_text or '' for i in items], raw=raw))
        ]
        # 작업 현황에는 이번에 번역할 청크(+ 화 경계가 틀려 실패로 기록할 저장 청크)만 올린다
        shown = {it.idx for it in items if plan.get(it.idx) in (PLAN_TODO, PLAN_BOUNDARY)}
        extra = {c['idx']: {'label': c['label'], 'source': c['source']} for c in cards if c['idx'] not in shown}
        chunk_callback({
            'type': 'init',
            'session_id': session_id or f'trans_{id(items)}',
            'kind': '번역',
            'title': title,
            'ai_dir': ai_dir,
            'json_path': json_path,
            'retry_config': {
                'model_name': first_w.model_name if first_w else 'gemini-2.5-flash-lite',
                'rpm': first_w.rpm if first_w else 15,
                'temperature': first_w.temperature if first_w else 0.1,
                'br_start': first_w.br_start if first_w else 0,
                'isno_x': first_w.isno_x if first_w else False,
                'thinking_budget': first_w.thinking_budget if first_w else '기본값',
                'ai_target': first_w.ai_target if first_w else 0,
                'raw': raw,
                'dicts': dicts or {},
            },
            'chunks': [c for c in cards if c['idx'] in shown],
        })
        chunk_callback = _listed_chunk_callback(chunk_callback, shown, extra)

    async def process_item(pos, item, worker):
        nonlocal completed_count, ignored
        if _is_stopped(check, check_i):
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{item.idx}/{total_items}] [{worker.model_name}] 중지: 대기 중인 청크 건너뜀')
            return

        file_path = f'{ai_dir}/{item.idx}.txt'

        if item.check_disk_cache and os.path.exists(file_path):
            try:
                saved_text = strip_new_terms_block(read_chunk_cache(
                    file_path, item.source_text or item.orig_text, strict=bool(item.ep_meta)))
                saved_text = _repair_saved_markers(file_path, saved_text, item, raw)
                if saved_text and not is_failure_text(saved_text) and not _stale_untranslated(
                        saved_text, item, f'[{item.idx}/{total_items}] [{worker.model_name}] ', log_callback, check_i):
                    skip_msg = f'[{item.idx}/{total_items}] [{worker.model_name}] 이미 저장된 파일 존재 → 건너뜀'
                    if log_callback and not (check_i and check_i()):
                        log_callback(skip_msg)
                    why = _harvest(work, item, saved_text, log_callback, check_i, skip_cached=True)
                    broken = _boundary_broken(why)
                    if broken:
                        _log_boundary_failed(log_callback, check_i, '', item, why)
                        _shelve_broken_chunk(ai_dir, item.idx)
                    if chunk_callback:
                        chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': item.idx,
                                        'status': '오류' if broken else '완료', 'result': saved_text})
                    async with lock:
                        if broken:
                            failed_now[item.idx] = item.source_text or item.orig_text or ''
                            fail_reasons[item.idx] = REASON_BOUNDARY
                            fail_times[item.idx] = time.time()
                        else:
                            ok_now.add(item.idx)
                        translated_parts[pos] = saved_text
                        original_chunks[pos] = item.orig_text
                        completed_count += 1
                        if progress_callback and not (check_i and check_i()):
                            progress_callback(completed_count, total_items, f'{completed_count}/{total_items} 청크 완료')
                    return
            except Exception:
                pass

        result_ignore_back = False
        try:
            if _is_stopped(check, check_i):
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{item.idx}/{total_items}] [{worker.model_name}] 실행 대기 중 청크 건너뜀')
                return

            if item.pre_translated is not None:
                result_text = item.pre_translated
            else:
                if chunk_callback:
                    chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': item.idx, 'status': '진행중'})
                if item.log_extra and log_callback and not (check_i and check_i()):
                    log_callback(item.log_extra)
                _use_shelved_chunk(ai_dir, item)
                if term_collector is not None:
                    term_collector.pop_conflicts(item.idx)   # 다른 AI로 넘겨졌다 다시 오는 청크: 지난 시도의 충돌은 버린다
                conc = (max(1, min(worker.max_concurrent, pending_items or total_items))
                        if int(worker.ai_target) == int(AiTarget.PLAYGROUND) else worker.max_concurrent)

                result_text, result_lines, result_ignore = await translate_chunk_safe_async(
                    chunk=item.source_text,
                    model_name=worker.model_name,
                    safety_settings=safety_settings,
                    rate_limiter=worker.rate_limiter,
                    temperature=worker.temperature,
                    log_callback=log_callback,
                    chunk_idx=item.idx,
                    raw=raw,
                    dicts=dicts or {},
                    check=check,
                    check_i=check_i,
                    br_start=worker.br_start,
                    isno_x=worker.isno_x,
                    thinking_budget=worker.thinking_budget,
                    ai_target=worker.ai_target,
                    semaphore=worker.semaphore,
                    concurrency=conc,
                    session_id=session_id,
                    term_collector=term_collector,
                    piece_dir=pieces_dir_of(ai_dir, item.idx)
                )

                if result_ignore or result_text is None or _is_stopped(check, check_i):
                    result_ignore_back = True
                    if handoff.try_requeue(worker, (pos, item), queue, check, check_i):
                        if chunk_callback:
                            chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': item.idx, 'status': '대기중'})
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'[{item.idx}/{total_items}] [{worker.model_name}] 이 AI는 멈춤 -> 다른 AI가 이어서 처리합니다')
                        return
                    async with lock:
                        ignored = True
                    return

            _is_stopped(check, check_i)
            result_text = strip_new_terms_block(result_text)  # 출력 전 최종 안전장치
            if item.pre_translated is None:
                result_text = fix_marker_lines(result_text, raw)   # 화 구분선에 붙은 쉼표 등

            if item.pre_translated is None:
                def _done():
                    return [(p, items[p], items[p].idx, t) for p, t in sorted(fresh_text.items()) if p != pos and t]

                async def _save(p, it, text):
                    try:
                        write_chunk_cache(f'{ai_dir}/{it.idx}.txt', text, it.source_text or it.orig_text)
                    except Exception as save_err:
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'[{it.idx}번 청크] 파일 저장 실패: {save_err}')
                    why = _harvest(work, it, text, log_callback, check_i)
                    bad = _boundary_broken(why)
                    if bad:
                        _log_boundary_failed(log_callback, check_i, '', it, why)
                        _shelve_broken_chunk(ai_dir, it.idx)
                    else:
                        _drop_error_file(ai_dir, it.idx)
                    fresh_text[p] = text
                    async with lock:
                        translated_parts[p] = text
                        _mark_boundary(it.idx, bad, ok_now, failed_now, fail_reasons, fail_times, it)
                    if chunk_callback:
                        chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': it.idx,
                                        'status': '오류' if bad else '완료', 'result': text})

                try:
                    result_text = await _settle_term_conflicts(
                        term_collector, item.idx, item, result_text, worker, session_id,
                        _done, _save, log_callback, check, check_i)
                except (ForceStopException, asyncio.CancelledError):
                    _save_on_stop(file_path, result_text, item)   # 이 청크는 이미 번역됐다: 다음 실행에서 다시 번역하지 않게
                    raise
                fresh_text[pos] = result_text   # await 없이 바로 등록: 이후 용어집 수정은 다른 청크가 이 청크를 고친다

            try:
                write_chunk_cache(file_path, result_text, item.source_text or item.orig_text)
                # 청크가 저장됐으니 나눠 번역한 조각은 필요 없다: 실행 끝(update_failed) 전에 끊기면 남은 조각이 나중에 다시 번역할 때 섞인다
                clear_pieces(ai_dir, item.idx)
            except Exception as save_err:
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{item.idx}번 청크] 파일 저장 실패: {save_err}')
            broken = False
            if item.pre_translated is None:
                why = _harvest(work, item, result_text, log_callback, check_i)
                broken = _boundary_broken(why)
                if broken:
                    _log_boundary_failed(log_callback, check_i, '', item, why)
                    _shelve_broken_chunk(ai_dir, item.idx)
                else:
                    _drop_error_file(ai_dir, item.idx)

            async with lock:
                if broken:   # 번역은 그대로 쓰되 실패 청크로 남겨 다음 실행에서 다시 번역한다
                    failed_now[item.idx] = item.source_text or item.orig_text or ''
                    fail_reasons[item.idx] = REASON_BOUNDARY
                    fail_times[item.idx] = time.time()
                else:
                    ok_now.add(item.idx)
                if pos in fresh_text:
                    result_text = fresh_text[pos]   # 저장을 기다리는 사이 다른 청크가 다시 번역해 저장했을 수 있다
                translated_parts[pos] = result_text
                original_chunks[pos] = item.orig_text

            if _is_stopped(check, check_i):
                result_ignore_back = True
                async with lock:
                    ignored = True
                return

            if chunk_callback:
                chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': item.idx,
                                'status': '오류' if broken else '완료', 'result': result_text})
            if item.pre_translated is None and log_callback and not (check_i and check_i()):
                log_callback(f'[{item.idx}/{total_items}] [{worker.model_name}] 청크 번역 완료: 성공{claude_run.cost_suffix()}')

        except (ForceStopException, asyncio.CancelledError):
            result_ignore_back = True
            raise ForceStopException()
        except Exception as e:
            if (isinstance(e, ServerOverloadError) and item.idx not in overload_retried
                    and item.pre_translated is None and not _is_stopped(check, check_i)):
                # 서버 혼잡으로 포기한 청크: 실패로 남기지 않고 큐가 빈 뒤 한 번 더 보낸다
                overload_retried.add(item.idx)
                overload_deferred.append((pos, item))
                result_ignore_back = True
                if chunk_callback:
                    chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': item.idx, 'status': '대기중'})
                if log_callback and not (check_i and check_i()):
                    log_callback(f' └ [{item.idx}번 청크] {OVERLOAD_RETRY_LOG}')
                return
            if chunk_callback:
                chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}', 'idx': item.idx, 'status': '오류', 'result': str(e)})
            if log_callback and not (check_i and check_i()):
                log_callback(f' └ [{item.idx}번 청크] [{worker.model_name}] 번역 최종 실패: {e}')

            # 실패한 청크는 청크 파일(마지막 성공본이 있을 수 있음)을 덮어쓰지 않고 번호만 기억한다
            if getattr(item, 'prev_translation', None) and log_callback and not (check_i and check_i()):
                log_callback(f' └ [{item.idx}번 청크] 마지막으로 성공한 번역을 그대로 둡니다')
            async with lock:
                failed_now[item.idx] = item.source_text or item.orig_text or ''
                fail_reasons[item.idx] = _fail_reason(e)
                fail_times[item.idx] = time.time()
                translated_parts[pos] = _failure_text(item)
                original_chunks[pos] = item.orig_text
            if item.on_error == 'novel':
                try:
                    error_path = f'{ai_dir}/{item.idx}_error.txt'
                    with open(error_path, 'w', encoding='utf-8') as f:
                        f.write(item.source_text)
                except Exception:
                    pass

        finally:
            if check_i and check_i():
                result_ignore_back = True

            if not result_ignore_back and not (check_i and check_i()):
                async with lock:
                    completed_count += 1
                    if progress_callback:
                        progress_callback(completed_count, total_items, f'{completed_count}/{total_items} 청크 완료')

    async def model_worker(worker, worker_number):
        try:
            while True:
                if _is_stopped(check, check_i) or handoff.blocked(worker):
                    return
                try:
                    pos, item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    if handoff.should_wait(worker):
                        await asyncio.sleep(handoff.IDLE_POLL)
                        continue
                    return
                handoff.begin(worker)
                try:
                    await process_item(pos, item, worker)
                finally:
                    handoff.end(worker)
                    queue.task_done()
        finally:
            handoff.leave(worker)

    try:
        await run_worker_pool(workers, model_worker, check_i)
        if overload_deferred and queue.empty() and not _is_stopped(check, check_i):
            if log_callback and not (check_i and check_i()):
                log_callback(f'서버 혼잡으로 실패한 청크 {len(overload_deferred)}개를 한 번 더 번역합니다')
            for entry in overload_deferred:
                queue.put_nowait(entry)
            overload_deferred.clear()
            handoff = _Handoff(claude_run, workers)   # 첫 워커들은 모두 끝났다: 다시 센다
            await run_worker_pool(workers, model_worker, check_i)
        if overload_deferred:   # 중지 등으로 다시 보내지 못했다: 미완료로 둔다
            ignored = True
        if not queue.empty():
            # 모든 AI가 크레딧 소진·비용 상한으로 멈춰 큐에 청크가 남았다: 미완료로 처리
            ignored = True
            if log_callback and not (check_i and check_i()):
                log_callback(f'중지: 남은 청크 {queue.qsize()}개는 요청하지 않았습니다. 같은 설정으로 다시 실행하면 이어서 번역합니다.')
    finally:
        if term_collector is not None:
            term_collector.finish()  # 완료·중지·오류 모두에서 새 용어 저장
        if claude_run.requests:
            _run_log(claude_run.summary())
        claude_run.log_summary("번역", len(failed_now))
        for it in _reconcile_retried(ai_dir, items, translated_parts, failed_now, fail_times, ok_now):
            if chunk_callback:   # 청크 탭에서 다시 번역해 성공한 청크: 작업 창의 실패 수를 고친다
                chunk_callback({'type': 'status', 'session_id': session_id or f'trans_{id(items)}',
                                'idx': it.idx, 'status': '완료'})
        _finish_failed(ai_dir, failed_now, ok_now, log_callback, check_i, reasons=fail_reasons)

    _is_stopped(check, check_i)

    json_saved = False
    try:
        first_br = workers[0].br_start if workers else 0
        first_tb = workers[0].thinking_budget if workers else None
        save_translation_json(
            translated_parts, original_chunks, max_chars, json_title, json_path,
            raw=raw, br_start=first_br, thinking_budget=first_tb, failed=failed_now
        )
        json_saved = True
    except Exception as e:
        if log_callback and not (check_i and check_i()):
            log_callback(f'JSON 저장 실패: {e}')

    if ignored or _is_stopped(check, check_i):
        if epub_text_builder and log_callback and not (check_i and check_i()):
            log_callback('JSON 복원 중지됨 → EPUB 변환은 생략합니다.')
        return 'ignore', ''

    final_result = '\n\n'.join(p for p in translated_parts if p)

    if raw and raw_txt_info:
        txt_path, r_title = raw_txt_info
        _is_stopped(check, check_i)
        if not _is_stopped(check, check_i):
            save_translation_txt(translated_parts, r_title, txt_path)

    if epub_text_builder:
        epub_text = epub_text_builder(final_result)
        _is_stopped(check, check_i)
        if not _is_stopped(check, check_i):
            emit_translation_output(epub_text, raw, log_callback)

    saved_path = json_path if (json_saved and os.path.exists(json_path)) else (json_path if json_saved else '')
    return final_result, saved_path


class MultiTranslationJob:
    def __init__(
        self,
        job_idx,
        session_id,
        title,
        max_chars,
        json_path,
        json_title,
        items,
        raw=False,
        dicts=None,
        raw_txt_info=None,
        epub_text_builder=None,
        on_completed=None,
        glossary_title='',
        work=None
    ):
        self.work = work  # 작품 화 캐시 (None 이면 예전 방식)
        self.job_idx = job_idx
        self.glossary_title = glossary_title or ''
        self.term_collector = None
        self.session_id = session_id
        self.title = title
        self.tag = title   # 로그용 짧은 이름표 (실행이 시작되면 work_tag 로 바뀐다)
        self.max_chars = max_chars
        self.json_path = json_path
        self.json_title = json_title
        self.items = items
        self.raw = raw
        self.dicts = dicts or {}
        self.raw_txt_info = raw_txt_info
        self.epub_text_builder = epub_text_builder
        self.on_completed = on_completed

        self.out = None
        self.safe = None
        self.ai_dir = None
        self.translated_parts = [None] * len(items)
        self.fresh_text = {}   # 이번 실행에서 번역을 마친 청크 위치 -> 번역문 (용어 충돌로 다시 번역할 후보)
        self.original_chunks = [None] * len(items)
        self.remaining = len(items)
        self.ignored = False
        self.saved_json_path = ''
        self.epub_error = None
        self.failed_now = {}  # 이번에 실패한 청크 번호 -> 원문
        self.fail_times = {}
        self.fail_reasons = {}
        self.ok_now = set()
        self.finalized = False   # 마무리(JSON·EPUB)를 한 번 했는가: 그 뒤 청크 탭에서 고친 청크가 있으면 다시 마무리한다


async def _run_multi_translation_batch_body(
    jobs,
    workers,
    batch_id,
    check=None,
    check_i=None,
    progress_callback=None,
    log_callback=None,
    chunk_callback=None
):
    safety_settings = get_safety_settings()
    queue = asyncio.Queue()

    total_items = sum(len(job.items) for job in jobs)
    pending_items = sum(1 for job in jobs for it in job.items if it.pre_translated is None)
    claude_run, _run_log = _start_claude_run(workers, pending_items, log_callback, check_i)
    handoff = _Handoff(claude_run, workers)
    completed_count = 0
    lock = asyncio.Lock()
    finalize_lock = asyncio.Lock()
    finalize_tasks = []
    overload_deferred = []    # 서버 혼잡으로 실패해 큐가 빈 뒤 한 번 더 보낼 (job, pos, item)
    overload_retried = set()  # 이미 한 번 미룬 (job, 청크 번호)

    first_w = workers[0] if workers else None
    first_br = workers[0].br_start if workers else 0
    first_tb = workers[0].thinking_budget if workers else None

    unified_chunks = []
    shown_cards = set()   # 작업 현황에 올린 카드 번호
    hidden_cards = {}     # 올리지 않은 카드 번호 -> 나중에 카드를 만들 때 붙일 필드
    batch_targets = []
    global_idx = 0
    collectors = {}  # 작품명 -> 새 용어 수집기
    warned_glossaries = set()  # 한 글자 원어 알림을 이미 띄운 용어집

    for n, job in enumerate(jobs, 1):
        # 긴 작품명을 줄마다 되풀이하지 않도록, 시작할 때 한 번 적고 이후 줄은 짧은 이름표를 쓴다
        job.tag = work_tag(n, job.title)
        if log_callback:
            log_callback(f'작품 #{n} = {job.title}')
        out, safe, ai_dir = prepare_output_paths(job.title, job.max_chars)
        job.out = out
        job.safe = safe
        job.ai_dir = ai_dir
        batch_targets.append(ai_dir)
        _write_plan(job.work, ai_dir, job.items, log_callback, check_i, label=f'[{job.tag}] ')
        attach_last_success(job.items, job.json_path)
        _log_previous_failed(ai_dir, job.items, log_callback, check_i, label=f'[{job.tag}] ')
        job_plan = _plan_chunks(ai_dir, job.items, job.work, job.raw)
        _log_plan_summary(ai_dir, job.items, log_callback, check_i, label=f'[{job.tag}] ', plan=job_plan)
        warn_key = job.glossary_title or id(job.dicts)   # 용어집 이름이 없는 작업은 용어집마다 따로 알린다
        if warn_key not in warned_glossaries:
            warned_glossaries.add(warn_key)
            _warn_short_glossary_keys(job.dicts, log_callback, check_i, label=f'[{job.glossary_title or job.title}] ')
            _warn_mismatched_glossary_terms(job.dicts, log_callback, check_i, label=f'[{job.glossary_title or job.title}] ')
        # 같은 작품명의 파일들은 수집기(작업 용어집)를 하나로 공유한다
        if job.glossary_title and job.glossary_title in collectors:
            job.term_collector = collectors[job.glossary_title]
        else:
            job.term_collector = make_collector(
                batch_id, job.glossary_title, job.dicts, log_callback,
                label=f'[{job.glossary_title or job.title}] ', check_i=check_i
            )
            if job.glossary_title and job.term_collector is not None:
                collectors[job.glossary_title] = job.term_collector

        job_retry_config = {
            'model_name': first_w.model_name if first_w else 'gemini-2.5-flash-lite',
            'rpm': first_w.rpm if first_w else 15,
            'temperature': first_w.temperature if first_w else 0.1,
            'br_start': first_w.br_start if first_w else 0,
            'isno_x': first_w.isno_x if first_w else False,
            'thinking_budget': first_w.thinking_budget if first_w else '기본값',
            'ai_target': first_w.ai_target if first_w else 0,
            'raw': job.raw,
            'dicts': dict(job.dicts),
        }

        job_total = len(job.items)
        job_ep_labels = episode_range_labels([it.orig_text or it.source_text or '' for it in job.items], raw=job.raw)
        for pos, item in enumerate(job.items):
            global_idx += 1
            item.global_idx = global_idx
            card = {
                'idx': global_idx,
                'label': f'[{job.title}] {item.idx}/{job_total} ({job_ep_labels[pos]})',
                'source': item.orig_text or item.source_text or '',
                'status': '대기중',
                'result': '',
                'meta': {
                    'ai_dir': ai_dir,
                    'json_path': job.json_path,
                    'local_idx': item.idx,
                    'retry_config': job_retry_config,
                },
            }
            # 작업 현황에는 이번에 번역할 청크(+ 화 경계가 틀려 실패로 기록할 저장 청크)만 올린다
            if job_plan.get(item.idx) in (PLAN_TODO, PLAN_BOUNDARY):
                unified_chunks.append(card)
                shown_cards.add(global_idx)
            else:
                hidden_cards[global_idx] = {k: card[k] for k in ('label', 'source', 'meta')}
            await queue.put((job, pos, item))

    if chunk_callback:
        chunk_callback({
            'type': 'init',
            'session_id': batch_id,
            'batch_id': batch_id,
            'batch_targets': batch_targets,
            'kind': '번역',
            'title': f'다중 번역 ({len(jobs)}개 파일)',
            'ai_dir': batch_targets[0] if batch_targets else '',
            'json_path': jobs[0].json_path if jobs else '',
            'retry_config': {
                'model_name': first_w.model_name if first_w else 'gemini-2.5-flash-lite',
                'rpm': first_w.rpm if first_w else 15,
                'temperature': first_w.temperature if first_w else 0.1,
                'br_start': first_w.br_start if first_w else 0,
                'isno_x': first_w.isno_x if first_w else False,
                'thinking_budget': first_w.thinking_budget if first_w else '기본값',
                'ai_target': first_w.ai_target if first_w else 0,
                'raw': False,
                'dicts': {},
            },
            'chunks': unified_chunks,
        })
        chunk_callback = _listed_chunk_callback(chunk_callback, shown_cards, hidden_cards)

    async def finalize_job(job):
        async with finalize_lock:
            job.finalized = True
            json_saved = False
            _emit_fixed(_reconcile_retried(job.ai_dir, job.items, job.translated_parts, job.failed_now, job.fail_times, job.ok_now))
            try:
                save_translation_json(
                    job.translated_parts,
                    job.original_chunks,
                    job.max_chars,
                    job.json_title,
                    job.json_path,
                    raw=job.raw,
                    br_start=first_br,
                    thinking_budget=first_tb,
                    failed=job.failed_now
                )
                json_saved = True
            except Exception as e:
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{job.tag}] JSON 저장 실패: {e}')

            if job.ignored or _is_stopped(check, check_i):
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{job.tag}] 중지됨 → EPUB 변환을 생략합니다.')
                return

            final_result = '\n\n'.join(p for p in job.translated_parts if p)

            if job.raw and job.raw_txt_info:
                try:
                    txt_path, r_title = job.raw_txt_info
                    if not _is_stopped(check, check_i):
                        await asyncio.to_thread(save_translation_txt, job.translated_parts, r_title, txt_path)
                except Exception as e:
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{job.tag}] RAW TXT 저장 실패: {e}')

            saved_path = job.json_path if (json_saved and os.path.exists(job.json_path)) else (job.json_path if json_saved else '')
            job.saved_json_path = saved_path

            if job.on_completed and saved_path and not _is_stopped(check, check_i):
                try:
                    await asyncio.to_thread(job.on_completed, saved_path)
                except Exception as e:
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{job.tag}] 자동 검사 중 오류: {e}')

            if job.work is not None and job.work.numbered and not _is_stopped(check, check_i):
                # 화 번호를 아는 작품: 100화 단위 권으로 만든다 (자동 검사가 고친 청크 파일도 화 캐시에 반영)
                try:
                    def _log(msg, _t=job.tag):
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'[{_t}] {msg}')
                    vol_ok = await asyncio.to_thread(emit_volumes, job.ai_dir, _log)
                    if vol_ok is not None:
                        if not vol_ok:
                            job.epub_error = 'EPUB 일부 생성 실패'
                        return
                except Exception as e:
                    job.epub_error = str(e)
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{job.tag}] 오류: EPUB 생성 실패 ({e})')
                    return

            if job.epub_text_builder and not _is_stopped(check, check_i):
                try:
                    epub_source = final_result
                    if saved_path and os.path.exists(saved_path):
                        try:
                            import json as _json
                            with open(saved_path, 'r', encoding='utf-8') as jf:
                                jdata = _json.load(jf)
                            updated_parts = [
                                jdata.get(str(i))
                                for i in range(len(job.items))
                                if jdata.get(str(i))
                            ]
                            if updated_parts:
                                epub_source = '\n\n'.join(updated_parts)
                        except Exception:
                            pass
                    epub_text = job.epub_text_builder(epub_source)
                    if not _is_stopped(check, check_i):
                        epub_ok = await asyncio.to_thread(emit_translation_output, epub_text, job.raw)
                        if log_callback and not (check_i and check_i()):
                            if epub_ok:
                                log_callback(f'[{job.tag}] EPUB 생성 완료')
                            else:
                                log_callback(f'[{job.tag}] 오류: EPUB 생성 실패 (본문 없음 또는 변환 오류)')
                except Exception as e:
                    job.epub_error = str(e)
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{job.tag}] 오류: EPUB 생성 실패 ({e})')

    def _emit_fixed(fixed):
        """청크 탭에서 다시 번역해 성공으로 바꾼 청크를 '완료'로 알린다 (작업 창의 실패 수를 고친다)."""
        if chunk_callback:
            for it in fixed:
                chunk_callback({'type': 'status', 'session_id': batch_id,
                                'idx': getattr(it, 'global_idx', it.idx), 'status': '완료'})

    def _schedule_finalize(job):
        task = asyncio.create_task(finalize_job(job))
        finalize_tasks.append(task)

    async def process_item(job, pos, item, worker):
        nonlocal completed_count
        job_total = len(job.items)
        g_idx = getattr(item, 'global_idx', item.idx)
        if _is_stopped(check, check_i):
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{job.tag}] [{g_idx}] 중지: 대기 중인 청크 건너뜀')
            return

        file_path = f'{job.ai_dir}/{item.idx}.txt'

        if item.check_disk_cache and os.path.exists(file_path):
            try:
                saved_text = strip_new_terms_block(read_chunk_cache(
                    file_path, item.source_text or item.orig_text, strict=bool(getattr(item, 'ep_meta', None))))
                saved_text = _repair_saved_markers(file_path, saved_text, item, job.raw)
                if saved_text and not is_failure_text(saved_text) and not _stale_untranslated(
                        saved_text, item, f'[{job.tag}] [{g_idx} - {worker.model_name}] ', log_callback, check_i):
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{job.tag}] [{g_idx} - {worker.model_name}] 이미 저장된 파일 존재 → 건너뜀')
                    should_finalize = False
                    why = _harvest(job.work, item, saved_text, log_callback, check_i, label=f'[{job.tag}] ', skip_cached=True)
                    broken = _boundary_broken(why)
                    if broken:
                        _log_boundary_failed(log_callback, check_i, f'[{job.tag}] ', item, why)
                        _shelve_broken_chunk(job.ai_dir, item.idx)
                    if chunk_callback:
                        chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': g_idx,
                                        'status': '오류' if broken else '완료', 'result': saved_text})
                    async with lock:
                        if broken:
                            job.failed_now[item.idx] = item.source_text or item.orig_text or ''
                            job.fail_reasons[item.idx] = REASON_BOUNDARY
                            job.fail_times[item.idx] = time.time()
                        else:
                            job.ok_now.add(item.idx)
                        job.translated_parts[pos] = saved_text
                        job.original_chunks[pos] = item.orig_text
                        job.remaining -= 1
                        should_finalize = (job.remaining == 0)
                        completed_count += 1
                        if progress_callback and not (check_i and check_i()):
                            progress_callback(completed_count, total_items, f'{completed_count}/{total_items} 청크 완료')
                    if should_finalize:
                        _schedule_finalize(job)
                    return
            except Exception:
                pass

        result_ignore_back = False
        should_finalize = False
        try:
            if _is_stopped(check, check_i):
                return

            if item.pre_translated is not None:
                result_text = item.pre_translated
            else:
                if chunk_callback:
                    chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': g_idx, 'status': '진행중'})
                if item.log_extra and log_callback and not (check_i and check_i()):
                    log_callback(f'[{job.tag}] {item.log_extra}')
                _use_shelved_chunk(job.ai_dir, item)
                if job.term_collector is not None:
                    job.term_collector.pop_conflicts(g_idx)   # 다른 AI로 넘겨졌다 다시 오는 청크: 지난 시도의 충돌은 버린다
                conc = (max(1, min(worker.max_concurrent, pending_items or total_items))
                        if int(worker.ai_target) == int(AiTarget.PLAYGROUND) else worker.max_concurrent)

                result_text, result_lines, result_ignore = await translate_chunk_safe_async(
                    chunk=item.source_text,
                    model_name=worker.model_name,
                    safety_settings=safety_settings,
                    rate_limiter=worker.rate_limiter,
                    temperature=worker.temperature,
                    log_callback=_chunk_logger(log_callback, job.tag if len(jobs) > 1 else ''),
                    chunk_idx=g_idx,
                    raw=job.raw,
                    dicts=job.dicts,
                    check=check,
                    check_i=check_i,
                    br_start=worker.br_start,
                    isno_x=worker.isno_x,
                    thinking_budget=worker.thinking_budget,
                    ai_target=worker.ai_target,
                    semaphore=worker.semaphore,
                    concurrency=conc,
                    session_id=batch_id,
                    term_collector=job.term_collector,
                    piece_dir=pieces_dir_of(job.ai_dir, item.idx)
                )

                if result_ignore or result_text is None or _is_stopped(check, check_i):
                    result_ignore_back = True
                    if handoff.try_requeue(worker, (job, pos, item), queue, check, check_i):
                        if chunk_callback:
                            chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': g_idx, 'status': '대기중'})
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'[{job.tag}] [{g_idx} - {worker.model_name}] 이 AI는 멈춤 -> 다른 AI가 이어서 처리합니다')
                        return
                    async with lock:
                        job.ignored = True
                    return

            _is_stopped(check, check_i)
            result_text = strip_new_terms_block(result_text)  # 출력 전 최종 안전장치
            if item.pre_translated is None:
                result_text = fix_marker_lines(result_text, job.raw)   # 화 구분선에 붙은 쉼표 등

            if item.pre_translated is None:
                def _done():
                    # 같은 작품(job)에서 이번에 번역한 청크만: 이 청크가 아직 남아 있어 job은 마무리되지 않았다
                    return [(p, job.items[p], getattr(job.items[p], 'global_idx', job.items[p].idx), t)
                            for p, t in sorted(job.fresh_text.items()) if p != pos and t]

                async def _save(p, it, text):
                    try:
                        write_chunk_cache(f'{job.ai_dir}/{it.idx}.txt', text, it.source_text or it.orig_text)
                    except Exception as save_err:
                        if log_callback and not (check_i and check_i()):
                            log_callback(f'[{job.tag}] [{_chunk_tag(it)}] 파일 저장 실패: {save_err}')
                    why = _harvest(job.work, it, text, log_callback, check_i, label=f'[{job.tag}] ')
                    bad = _boundary_broken(why)
                    if bad:
                        _log_boundary_failed(log_callback, check_i, f'[{job.tag}] ', it, why)
                        _shelve_broken_chunk(job.ai_dir, it.idx)
                    else:
                        _drop_error_file(job.ai_dir, it.idx)
                    job.fresh_text[p] = text
                    async with lock:
                        job.translated_parts[p] = text
                        _mark_boundary(it.idx, bad, job.ok_now, job.failed_now, job.fail_reasons, job.fail_times, it)
                    if chunk_callback:
                        chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': getattr(it, 'global_idx', it.idx),
                                        'status': '오류' if bad else '완료', 'result': text})

                try:
                    result_text = await _settle_term_conflicts(
                        job.term_collector, g_idx, item, result_text, worker, batch_id,
                        _done, _save, log_callback, check, check_i)
                except (ForceStopException, asyncio.CancelledError):
                    _save_on_stop(file_path, result_text, item)   # 이 청크는 이미 번역됐다: 다음 실행에서 다시 번역하지 않게
                    raise
                job.fresh_text[pos] = result_text   # await 없이 바로 등록: 이후 용어집 수정은 다른 청크가 이 청크를 고친다

            try:
                write_chunk_cache(file_path, result_text, item.source_text or item.orig_text)
                # 청크가 저장됐으니 나눠 번역한 조각은 필요 없다: 실행 끝(update_failed) 전에 끊기면 남은 조각이 나중에 다시 번역할 때 섞인다
                clear_pieces(job.ai_dir, item.idx)
            except Exception as save_err:
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{job.tag}] [{_chunk_tag(item)}] 파일 저장 실패: {save_err}')
            broken = False
            if item.pre_translated is None:
                why = _harvest(job.work, item, result_text, log_callback, check_i, label=f'[{job.tag}] ')
                broken = _boundary_broken(why)
                if broken:
                    _log_boundary_failed(log_callback, check_i, f'[{job.tag}] ', item, why)
                    _shelve_broken_chunk(job.ai_dir, item.idx)
                else:
                    _drop_error_file(job.ai_dir, item.idx)

            async with lock:
                if broken:   # 번역은 그대로 쓰되 실패 청크로 남겨 다음 실행에서 다시 번역한다
                    job.failed_now[item.idx] = item.source_text or item.orig_text or ''
                    job.fail_reasons[item.idx] = REASON_BOUNDARY
                    job.fail_times[item.idx] = time.time()
                else:
                    job.ok_now.add(item.idx)
                if pos in job.fresh_text:
                    result_text = job.fresh_text[pos]   # 저장을 기다리는 사이 다른 청크가 다시 번역해 저장했을 수 있다
                job.translated_parts[pos] = result_text
                job.original_chunks[pos] = item.orig_text
                job.remaining -= 1
                should_finalize = (job.remaining == 0)

            if _is_stopped(check, check_i):
                result_ignore_back = True
                async with lock:
                    job.ignored = True
                return

            if chunk_callback:
                chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': g_idx,
                                'status': '오류' if broken else '완료', 'result': result_text})
            if item.pre_translated is None and log_callback and not (check_i and check_i()):
                log_callback(f'[{job.tag}] [{item.idx}/{job_total}] [{worker.model_name}] 청크 번역 완료: 성공{claude_run.cost_suffix()}')

        except (ForceStopException, asyncio.CancelledError):
            result_ignore_back = True
            raise ForceStopException()
        except Exception as e:
            if (isinstance(e, ServerOverloadError) and (job, item.idx) not in overload_retried
                    and item.pre_translated is None and not _is_stopped(check, check_i)):
                # 서버 혼잡으로 포기한 청크: 실패로 남기지 않고 큐가 빈 뒤 한 번 더 보낸다 (작품 마무리도 그때까지 미룬다)
                overload_retried.add((job, item.idx))
                overload_deferred.append((job, pos, item))
                result_ignore_back = True
                if chunk_callback:
                    chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': g_idx, 'status': '대기중'})
                if log_callback and not (check_i and check_i()):
                    log_callback(f'[{job.tag}] └ [{_chunk_tag(item)}] {OVERLOAD_RETRY_LOG}')
                return
            if chunk_callback:
                chunk_callback({'type': 'status', 'session_id': batch_id, 'idx': g_idx, 'status': '오류', 'result': str(e)})
            if log_callback and not (check_i and check_i()):
                log_callback(f'[{job.tag}] └ [{_chunk_tag(item)}] [{worker.model_name}] 번역 최종 실패: {e}')

            # 실패한 청크는 청크 파일(마지막 성공본이 있을 수 있음)을 덮어쓰지 않고 번호만 기억한다
            if getattr(item, 'prev_translation', None) and log_callback and not (check_i and check_i()):
                log_callback(f'[{job.tag}] └ [{_chunk_tag(item)}] 마지막으로 성공한 번역을 그대로 둡니다')
            async with lock:
                job.failed_now[item.idx] = item.source_text or item.orig_text or ''
                job.fail_reasons[item.idx] = _fail_reason(e)
                job.fail_times[item.idx] = time.time()
                job.translated_parts[pos] = _failure_text(item)
                job.original_chunks[pos] = item.orig_text
                job.remaining -= 1
                should_finalize = (job.remaining == 0)
            if item.on_error == 'novel':
                try:
                    error_path = f'{job.ai_dir}/{item.idx}_error.txt'
                    with open(error_path, 'w', encoding='utf-8') as f:
                        f.write(item.source_text)
                except Exception:
                    pass

        finally:
            if check_i and check_i():
                result_ignore_back = True

            if not result_ignore_back and not (check_i and check_i()):
                async with lock:
                    completed_count += 1
                    if progress_callback:
                        progress_callback(completed_count, total_items, f'{completed_count}/{total_items} 청크 완료')

            if should_finalize and not result_ignore_back and not _is_stopped(check, check_i):
                _schedule_finalize(job)

    async def model_worker(worker, worker_number):
        try:
            while True:
                if _is_stopped(check, check_i) or handoff.blocked(worker):
                    return
                try:
                    job, pos, item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    if handoff.should_wait(worker):
                        await asyncio.sleep(handoff.IDLE_POLL)
                        continue
                    return
                handoff.begin(worker)
                try:
                    await process_item(job, pos, item, worker)
                finally:
                    handoff.end(worker)
                    queue.task_done()
        finally:
            handoff.leave(worker)

    try:
        await run_worker_pool(workers, model_worker, check_i)
        if overload_deferred and queue.empty() and not _is_stopped(check, check_i):
            if log_callback and not (check_i and check_i()):
                log_callback(f'서버 혼잡으로 실패한 청크 {len(overload_deferred)}개를 한 번 더 번역합니다')
            for entry in overload_deferred:
                queue.put_nowait(entry)
            overload_deferred.clear()
            handoff = _Handoff(claude_run, workers)   # 첫 워커들은 모두 끝났다: 다시 센다
            await run_worker_pool(workers, model_worker, check_i)
        for job, _pos, _item in overload_deferred:   # 중지 등으로 다시 보내지 못했다: 미완료로 둔다
            job.ignored = True
        if not queue.empty():
            # 모든 AI가 크레딧 소진·비용 상한으로 멈춰 큐에 청크가 남았다: 해당 작품은 미완료로 처리
            left = queue.qsize()
            while not queue.empty():
                job, _, _ = queue.get_nowait()
                job.ignored = True
            if log_callback and not (check_i and check_i()):
                log_callback(f'중지: 남은 청크 {left}개는 요청하지 않았습니다. 같은 설정으로 다시 실행하면 이어서 번역합니다.')
    finally:
        unique_collectors = {id(j.term_collector): j.term_collector for j in jobs if j.term_collector is not None}
        for collector in unique_collectors.values():
            collector.finish()  # 완료·중지·오류 모두에서 새 용어 저장
        if claude_run.requests:
            _run_log(claude_run.summary())
        claude_run.log_summary("번역", sum(len(j.failed_now) for j in jobs))
        for job in jobs:
            if job.ai_dir:
                fixed = _reconcile_retried(job.ai_dir, job.items, job.translated_parts, job.failed_now, job.fail_times, job.ok_now)
                _emit_fixed(fixed)
                # finally 안이라 예외를 던지는 _is_stopped 를 쓰지 않는다 (남은 작품의 실패 기록이 빠지지 않게)
                if fixed and job.finalized and not job.ignored and not _stop_requested(check, check_i):
                    # 작품을 마무리(EPUB 생성)한 뒤 청크 탭에서 다시 번역해 고친 청크: 그 결과로 다시 마무리한다
                    if log_callback and not (check_i and check_i()):
                        log_callback(f'[{job.tag}] 마무리 뒤 청크 탭에서 다시 번역한 청크 {len(fixed)}개 '
                                     f'({", ".join(str(it.idx) for it in fixed)})를 반영해 저장 JSON과 EPUB을 다시 만듭니다')
                    _schedule_finalize(job)
                _finish_failed(job.ai_dir, job.failed_now, job.ok_now, log_callback, check_i, label=f'[{job.tag}] ', reasons=job.fail_reasons)
    if finalize_tasks:
        await asyncio.gather(*finalize_tasks, return_exceptions=True)
    _is_stopped(check, check_i)

    return [job.saved_json_path for job in jobs if job.saved_json_path]


def _workers_snapshot(workers):
    """번역 설정 스냅샷 (이벤트 로그용): 실행끼리 설정과 결과를 비교한다."""
    if not events.enabled():
        return None
    out = []
    for w in workers or []:
        g = lambda name: getattr(w, name, None)   # noqa: E731 (테스트용 가짜 워커는 일부 속성이 없다)
        out.append({"target": g("ai_target"), "model": g("model_name"), "rpm": g("rpm"),
                    "conc": g("max_concurrent"), "temp": g("temperature"),
                    "think": g("thinking_budget"), "isno_x": g("isno_x") or None})
    return out


async def run_translation_batch(items, workers, title, max_chars, *args, **kwargs):
    with events.bind(task="translate"), events.job(
            "translate.job", work=events.ref("work", title), chunks=len(items), chunk_chars=max_chars,
            raw=kwargs.get("raw") or None, workers=_workers_snapshot(workers)) as sp:
        result = await _run_translation_batch_body(items, workers, title, max_chars, *args, **kwargs)
        sp["stopped"] = _stop_requested(kwargs.get("check"), kwargs.get("check_i")) or None
        return result


async def run_multi_translation_batch(jobs, workers, batch_id, *args, **kwargs):
    with events.bind(task="translate"), events.job(
            "translate.job", batch=batch_id, files=len(jobs),
            chunks=sum(len(j.items) for j in jobs), workers=_workers_snapshot(workers)) as sp:
        result = await _run_multi_translation_batch_body(jobs, workers, batch_id, *args, **kwargs)
        sp["stopped"] = _stop_requested(kwargs.get("check"), kwargs.get("check_i")) or None
        return result

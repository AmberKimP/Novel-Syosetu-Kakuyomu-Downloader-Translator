"""번역 중 새 용어 충돌: 같은 원어를 청크마다 다른 이름으로 보고했을 때 옳은 쪽을 고르고 다시 번역할 청크를 정한다.

동시에 번역되는 청크는 서로가 추가한 새 용어를 모른다. 그래서 같은 이름이 청크마다 다르게 번역될 수 있다.
청크가 끝날 때 그 청크가 보고한 충돌을 AI로 비교해,
- 뒤에 들어온 이름이 틀렸으면: 그 청크를 (맞는 이름이 든) 용어집으로 다시 번역하고,
- 뒤에 들어온 이름이 맞으면: 용어집을 바꾸고, 틀린 이름으로 번역된 다른 청크를 다시 번역한다.
번역 전부터 있던 용어(사용자 용어집)는 항상 맞는 쪽으로 본다.
"""
import re

from .config import ForceStopException

JUDGE_PROMPT = (
    "당신은 일본어 소설의 고유명사 한국어 표기를 검수합니다. "
    "같은 일본어 고유명사에 대한 한국어 표기 후보 두 개 중 원문 발음·한자 뜻·작품 맥락에 더 맞는 쪽을 고르십시오. "
    "답은 A 또는 B 한 글자만 쓰십시오."
)


def context_lines(source_text, src, limit=5):
    """원문에서 src 가 나오는 줄 (판단 근거)."""
    out = []
    for line in (source_text or '').splitlines():
        if src in line:
            out.append(line.strip()[:200])
            if len(out) >= limit:
                break
    return out


def parse_choice(text):
    """'A' / 'B' / None. 'B입니다'처럼 한글이 바로 붙은 답도 읽는다. 둘 다 나오면('A보다 B') 판단하지 않는다."""
    found = set(re.findall(r'(?<![A-Za-z])([AB])(?![A-Za-z])', (text or '').strip().upper()))
    return found.pop() if len(found) == 1 else None


_HANGUL = '가-힣'


def contains_name(text, name, known=()):
    """번역문 text 에 이름 name 이 (다른 이름의 일부가 아닌) 단어로 나오는가.

    '레온'을 찾을 때 '레온하르트'처럼 name 을 품은 다른 용어(known)는 먼저 지우고,
    앞에 한글이 붙은 경우('아레온')는 다른 단어로 본다. 뒤에는 조사(은/는/이/가…)가 붙으므로 따지지 않는다."""
    if not name or not text:
        return False
    for other in sorted((k for k in known if k and k != name and name in k), key=len, reverse=True):
        text = text.replace(other, ' ')
    return re.search(f'(?<![{_HANGUL}]){re.escape(name)}', text) is not None


async def ai_judge(src, existing, proposed, context, model_name, ai_target, session_id=None,
                   rate_limiter=None, semaphore=None, stopped=None, log_callback=None):
    """AI에게 묻는다. 반환: 'existing' | 'proposed' | None(판단 실패·중지·비용 상한).

    번역 요청과 같은 속도 제한(rate_limiter)·동시 작업 슬롯(semaphore)·비용 상한·중지 요청을 따른다.
    비용은 각 AI 모듈이 보낼 때 기록한다."""
    from glossary.glossary_text import _get_route, _target_api_key, get_safety_settings
    from .chunk_translator import _wait_budget, _NullAsyncContext
    if stopped and stopped():
        return None
    if not await _wait_budget(ai_target, f'[용어 충돌] {src}', log_callback, stopped, None):
        return None
    route, target, model = _get_route(model_name, ai_target)
    message = (f"일본어 고유명사: {src}\nA: {existing}\nB: {proposed}\n\n원문:\n" + '\n'.join(context or ['(없음)']))
    setting = {
        "ai_target": target,
        "model_name": model,
        "system_instruction": JUDGE_PROMPT,
        "temperature": 0.0,
        "top_p": 0.8,
        "safety_settings": get_safety_settings(),
        "session_id": session_id,
        "api_key": _target_api_key(target),
        "concurrency": 1,
        # 배치 모드여도 바로 보낸다: 짧은 요청 하나 때문에 청크가 배치 결과(수 분~수 시간)를 기다리지 않게
        "no_batch": True,
    }
    async with (semaphore if semaphore is not None else _NullAsyncContext()):
        if rate_limiter is not None:
            await rate_limiter.wait()
        if stopped and stopped():
            return None
        response = await route.send_text(message=message, setting=setting)
    choice = parse_choice(getattr(response, 'text', '') if response else '')
    return {'A': 'existing', 'B': 'proposed'}.get(choice)


async def resolve(collector, chunk_key, result_text, source_text, judge, log=None, stopped=None):
    """청크 chunk_key 가 보고한 충돌을 고른다.

    judge(src, existing, proposed, context) -> 'existing' | 'proposed' | None (async).
    stopped() 가 참이면 남은 충돌은 고르지 않고 멈춘다.
    반환: (이 청크를 다시 번역할지, [(원어, 틀린 번역, 맞는 번역)] = 용어집을 바꿔 다른 청크에서 찾아 고칠 것).
    """
    redo_this = False
    replaced = []
    for src, existing, proposed in collector.pop_conflicts(chunk_key):
        if stopped and stopped():
            break
        if collector.current(src) != existing:
            continue   # 그사이 다른 청크가 이미 정리했다
        if collector.is_base(src):
            winner, why = 'existing', '번역 전부터 있던 용어'
        else:
            try:
                winner = await judge(src, existing, proposed, context_lines(source_text, src))
            except ForceStopException:
                raise
            except Exception as e:
                winner = None
                if log:
                    log(f'[용어 충돌] {src}: AI 비교 실패 ({e}) -> 먼저 등록된 {existing} 유지')
            why = 'AI 비교'
            if winner is None:
                winner, why = 'existing', '판단 실패로 먼저 등록된 쪽'
        if winner == 'existing':
            if contains_name(result_text, proposed, collector.known_targets()):
                redo_this = True
                if log:
                    log(f'[용어 충돌] {src}: {existing}(용어집) / {proposed}(청크 {chunk_key}) -> {existing} ({why}). '
                        f'청크 {chunk_key}를 다시 번역합니다')
            elif log:
                log(f'[용어 충돌] {src}: {existing} 유지 ({why}), 청크 {chunk_key} 번역문에는 {proposed}가 없어 그대로 둡니다')
        elif collector.replace(src, existing, proposed):
            replaced.append((src, existing, proposed))
            if log:
                log(f'[용어 충돌] {src}: {existing} -> {proposed} ({why}, 청크 {chunk_key}의 이름이 맞음). '
                    f'용어집을 고치고 {existing}로 번역된 청크를 다시 번역합니다')
    return redo_this, replaced


def needs_fix(source_text, translated_text, replaced, known=()):
    """청크가 용어집이 바뀌기 전의 틀린 이름으로 번역됐는가. replaced: [(원어, 틀린 번역, 맞는 번역)]."""
    return any(src in (source_text or '') and contains_name(translated_text, wrong, set(known) | {right})
               for src, wrong, right in replaced)

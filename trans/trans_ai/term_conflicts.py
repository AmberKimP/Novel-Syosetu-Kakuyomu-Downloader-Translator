"""번역 중 새 용어 충돌: 같은 원어를 청크마다 다른 이름으로 보고했을 때 옳은 쪽을 고르고 다시 번역할 청크를 정한다.

동시에 번역되는 청크는 서로가 추가한 새 용어를 모른다. 그래서 같은 이름이 청크마다 다르게 번역될 수 있다.
청크가 끝날 때 그 청크가 보고한 충돌을 AI로 비교해,
- 뒤에 들어온 이름이 틀렸으면: 그 청크 번역문의 이름을 맞는 이름으로 바꾸고,
- 뒤에 들어온 이름이 맞으면: 용어집을 바꾸고, 틀린 이름으로 번역된 다른 청크의 이름을 바꾼다.
청크를 다시 번역하지 않는다: 이름 한 글자 때문에 검열 분할까지 처음부터 반복해 요청이 크게 늘었다 (2026-12-11 로그: 청크 762, 15건).
번역 전부터 있던 용어(사용자 용어집)는 항상 맞는 쪽으로 본다.
"""
import re

from .config import ForceStopException

JUDGE_PROMPT = (
    "당신은 일본어 소설의 고유명사 한국어 표기를 검수합니다. "
    "같은 일본어 고유명사에 대한 한국어 표기 후보 두 개 중 원문 발음·한자 뜻·작품 맥락에 더 맞는 쪽을 고르십시오. "
    "원문에서 그 말이 고유명사가 아니라 일반 단어(방향·지역·직함·사물 등, 예: 南部=남부)로 쓰였으면 "
    "한국 한자음으로 읽거나 뜻으로 옮긴 쪽을 고르십시오. "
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

# 숫자를 한국어로 읽었을 때 받침: 0 영, 1 일, 3 삼, 6 육, 7 칠, 8 팔 (받침 있음) / 2 이, 4 사, 5 오, 9 구
_DIGIT_FINAL = {'0': 21, '1': 8, '2': 0, '3': 16, '4': 0, '5': 0, '6': 21, '7': 8, '8': 8, '9': 0}


def josa(word, pair):
    """word 뒤에 붙일 조사. pair: '을/를', '이/가', '은/는', '으로/로'. 받침을 모르면 '을(를)'처럼 둘 다 쓴다."""
    with_final, without = pair.split('/')
    last = str(word or '').rstrip()[-1:]
    if '가' <= last <= '힣':
        final = (ord(last) - 0xAC00) % 28
    elif last in _DIGIT_FINAL:
        final = _DIGIT_FINAL[last]
    else:
        return f'{with_final}({without})'
    if pair == '으로/로':
        return without if final in (0, 8) else with_final   # ㄹ 받침은 '로'
    return with_final if final else without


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
    반환: ([(원어, 틀린 번역, 맞는 번역)] = 이 청크 번역문에서 고칠 이름 (비어 있으면 고칠 것 없음),
           [(원어, 틀린 번역, 맞는 번역)] = 용어집을 바꿔 다른 청크에서 찾아 고칠 것).
    """
    fix_this = []
    replaced = []
    for src, existing, proposed in collector.pop_conflicts(chunk_key):
        if stopped and stopped():
            break
        if collector.current(src) != existing:
            continue   # 그사이 다른 청크가 이미 정리했다
        if collector.is_base(src):
            winner, why = 'existing', '번역 전부터 있던 용어'
        elif collector.is_settled(src):
            winner, why = 'existing', '이번 번역에서 이미 정한 이름'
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
            elif winner == 'existing':
                collector.settle(src)
        if winner == 'existing':
            if contains_name(result_text, proposed, collector.known_targets()):
                fix_this.append((src, proposed, existing))
                if log:
                    log(f'[용어 충돌] {src}: {existing}(용어집) / {proposed}(청크 {chunk_key}) -> {existing} ({why}). '
                        f'청크 {chunk_key}의 {proposed}{josa(proposed, "을/를")} {existing}{josa(existing, "으로/로")} 고칩니다')
            elif log:
                log(f'[용어 충돌] {src}: {existing} 유지 ({why}), 청크 {chunk_key} 번역문에는 {proposed}{josa(proposed, "이/가")} 없어 그대로 둡니다')
        elif collector.replace(src, existing, proposed):
            collector.settle(src)
            replaced.append((src, existing, proposed))
            if log:
                log(f'[용어 충돌] {src}: {existing} -> {proposed} ({why}, 청크 {chunk_key}의 이름이 맞음). '
                    f'용어집을 고치고 {existing}{josa(existing, "으로/로")} 번역된 청크의 이름을 고칩니다')
        else:
            # 판정을 기다리는 사이 다른 청크가 같은 원어를 먼저 정했다: 그 이름을 따르고, 이 청크가 다른 이름을 썼으면 고친다
            cur = collector.current(src)
            if cur and cur != proposed and contains_name(result_text, proposed, collector.known_targets()):
                fix_this.append((src, proposed, cur))
                if log:
                    log(f'[용어 충돌] {src}: 다른 청크가 먼저 {cur}{josa(cur, "으로/로")} 정했습니다. '
                        f'청크 {chunk_key}의 {proposed}{josa(proposed, "을/를")} {cur}{josa(cur, "으로/로")} 고칩니다')
    return fix_this, replaced


# 이름 뒤 조사 (앞이 받침 있는 말 / 없는 말). 받침과 상관없는 조사는 같은 것을 두 번 쓴다
_PARTICLES = (('이라고', '이라고/라고'), ('이에요', '이에요/예요'), ('에게서', '에게서/에게서'),
              ('으로', '으로/로'), ('이랑', '이랑/랑'), ('이나', '이나/나'), ('이야', '이야/야'), ('이다', '이다/다'),
              ('라고', '이라고/라고'), ('예요', '이에요/예요'), ('에게', '에게/에게'), ('한테', '한테/한테'),
              ('에서', '에서/에서'), ('까지', '까지/까지'), ('처럼', '처럼/처럼'), ('보다', '보다/보다'),
              ('이', '이/가'), ('가', '이/가'), ('은', '은/는'), ('는', '은/는'), ('을', '을/를'), ('를', '을/를'),
              ('과', '과/와'), ('와', '과/와'), ('로', '으로/로'), ('랑', '이랑/랑'), ('나', '이나/나'), ('야', '이야/야'),
              ('의', '의/의'), ('도', '도/도'), ('만', '만/만'), ('에', '에/에'), ('께', '께/께'),
              ('님', '님/님'), ('씨', '씨/씨'), ('군', '군/군'), ('양', '양/양'),
              ('이었', '이었/였'), ('였', '이었/였'), ('하고', '하고/하고'), ('아', '아/야'),
              ('다', '다/다'), ('요', '요/요'), ('고', '고/고'))
_PARTICLE_PAIR = dict(_PARTICLES)


def fix_names(text, fixes, known=(), source=None, log=None):
    """번역문의 틀린 이름을 맞는 이름으로 바꾼다 (다시 번역하지 않고). 뒤에 붙은 조사도 받침에 맞게 고친다.

    fixes: [(원어, 틀린 이름, 맞는 이름)]. 다음은 건드리지 않는다:
    - 틀린 이름을 품은 다른 용어(known, 예: '레온'에 대한 '레온하르트'), 앞에 한글이 붙은 경우('아레온')
    - 뒤에 조사가 아닌 한글이 이어지는 경우('카이토'의 '카이')
    source(원문)를 주면, 짧은 이름(2자 이하)이 원문의 원어 수보다 많이 나올 때는 일반 단어('아이' 등)가 섞였을 수 있어 바꾸지 않고 log 로 알린다."""
    if not text:
        return text
    alts = '|'.join(re.escape(p) for p, _ in sorted(_PARTICLES, key=lambda x: -len(x[0])))   # 긴 조사부터
    for src, wrong, right in fixes:
        if not wrong or not right or wrong == right:
            continue
        guards = {}
        for i, other in enumerate(sorted((k for k in known if k and k != wrong and wrong in k), key=len, reverse=True)):
            mark = f'\uE000{i}\uE001'
            guards[mark] = other
            text = text.replace(other, mark)
        # 조사·호칭이 이어 붙어도 받는다 ('레온님이'): 첫 조사만 받침에 맞추고 나머지는 그대로 둔다
        pattern = re.compile(f'(?<![{_HANGUL}]){re.escape(wrong)}'
                             f'(?:(?P<p>{alts})(?P<rest>(?:{alts})*)(?![{_HANGUL}])|(?![{_HANGUL}]))')
        hits = len(pattern.findall(text))
        # 짧은 이름(2자 이하)만 본다: '아이'·'하루'처럼 일반 단어와 겹치기 쉽다. 긴 이름은 번역문에서 더 자주 나와도 그대로 바꾼다
        if hits and source is not None and len(wrong) <= 2 and hits > max(1, source.count(src)):
            if log:
                log(f'[용어 충돌] {wrong} → {right}: 번역문에 {hits}곳으로 원문의 {src}({source.count(src)}곳)보다 많아 '
                    f'일반 단어가 섞였을 수 있습니다. 바꾸지 않았으니 청크 탭에서 확인하세요')
        elif hits:
            def _sub(m):
                p = m.group('p')
                return right + (josa(right, _PARTICLE_PAIR[p]) + (m.group('rest') or '') if p else '')
            text = pattern.sub(_sub, text)
            if log and contains_name(text, wrong, set(known) | {right}):
                log(f'[용어 충돌] {wrong} → {right}: 일부는 조사 모양을 알 수 없어 바꾸지 못했습니다. 청크 탭에서 확인하세요')
        for mark, other in guards.items():
            text = text.replace(mark, other)
    return text


def needs_fix(source_text, translated_text, replaced, known=()):
    """청크가 용어집이 바뀌기 전의 틀린 이름으로 번역됐는가. replaced: [(원어, 틀린 번역, 맞는 번역)]."""
    return any(src in (source_text or '') and contains_name(translated_text, wrong, set(known) | {right})
               for src, wrong, right in replaced)

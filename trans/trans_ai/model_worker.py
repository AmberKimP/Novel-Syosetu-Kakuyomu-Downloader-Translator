import asyncio
from ai import AiTarget
from . import config
from .rate_limiter import AsyncRateLimiter


class ModelWorker:
    def __init__(
        self,
        model_name,
        rpm,
        max_concurrent,
        temperature,
        br_start=0,
        isno_x=False,
        thinking_budget=None,
        ai_target=AiTarget.GEMINI
    ):
        self.model_name = str(model_name).strip()
        self.rpm = max(1, int(rpm))
        self.max_concurrent = max(1, int(max_concurrent))
        self.temperature = float(temperature)
        self.br_start = max(0, int(br_start))
        self.isno_x = bool(isno_x)
        self.thinking_budget = thinking_budget
        self.ai_target = ai_target
        burst = self.max_concurrent if config.ONE_MAX else 1
        self.rate_limiter = AsyncRateLimiter(self.rpm, burst=burst, target=self.ai_target)
        self._semaphore = None
        self._loop = None

    @property
    def semaphore(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._semaphore is None or self._loop is not loop:
            self._semaphore = asyncio.Semaphore(self.max_concurrent)
            self._loop = loop
        return self._semaphore

    def __repr__(self):
        return (
            f"ModelWorker(target={self.ai_target},model={self.model_name},rpm={self.rpm},"
            f"concurrent={self.max_concurrent},temperature={self.temperature},"
            f"br_start={self.br_start},isno_x={self.isno_x},thinking={self.thinking_budget})"
        )


def _parse_models(model_name):
    if isinstance(model_name, str):
        models = [x.strip() for x in model_name.split(',') if x.strip()]
    else:
        models = [str(x).strip() for x in model_name if str(x).strip()]

    if not models:
        raise ValueError('사용할 모델이 없습니다.')

    return models


def _normalize_model_values(value, count, name):
    if isinstance(value, (tuple, list)):
        values = list(value)
        if len(values) == 1 and count > 1:
            values = values * count
    elif isinstance(value, str) and ',' in value:
        values = [x.strip() for x in value.split(',') if x.strip()]
    else:
        values = [value]

    if len(values) == 1 and count > 1:
        values = values * count

    if len(values) != count:
        raise ValueError(f'{name} 개수 불일치: 모델 {count}개 / {name} {len(values)}개')

    return values


def _create_model_workers(
    model_name,
    rpm,
    max_concurrent,
    temperature,
    br_start=0,
    isno_x=False,
    thinking_budget=None,
    ai_target=AiTarget.GEMINI
):
    models = _parse_models(model_name)
    rpms = _normalize_model_values(rpm, len(models), 'RPM')
    concurrencies = _normalize_model_values(max_concurrent, len(models), '동시 작업수')
    temperatures = _normalize_model_values(temperature, len(models), 'Temperature')
    br_starts = _normalize_model_values(br_start, len(models), '분할 시작')
    isno_xs = _normalize_model_values(isno_x, len(models), '검열 건너뛰기')
    thinking_budgets = _normalize_model_values(thinking_budget, len(models), '추론')
    ai_targets = _normalize_model_values(ai_target, len(models), 'AI 타깃')

    workers = []
    for i, model in enumerate(models):
        workers.append(ModelWorker(
            model,
            rpms[i],
            concurrencies[i],
            temperatures[i],
            br_starts[i],
            isno_xs[i],
            thinking_budgets[i],
            ai_targets[i]
        ))
    return workers

class _NoWaitLimiter:
    """배치 모드용: 요청은 배치로 묶여 나가므로 RPM 간격을 둘 필요가 없다."""

    async def wait(self):
        return

    def reset(self):
        pass


BATCH_MAX_CONCURRENT = 1000


def worker_supports_batch(worker) -> bool:
    """이 워커가 배치(50% 할인)로 보낼 수 있는 AI·모델인지."""
    t = int(worker.ai_target)
    if t == int(AiTarget.CLAUDE):
        return True
    if t == int(AiTarget.GEMINI):
        return str(worker.model_name).strip().lower().startswith('gemini')
    return False


def apply_batch_mode(workers, pending_items, targets):
    """배치 대상 AI 워커가 남은 청크를 한꺼번에 요청하도록 동시 작업수·RPM 제한을 푼다.

    요청은 각 모델의 배치 수집기가 하나의 배치로 묶으므로, 동시 작업수가 작으면
    배치가 작게 여러 번(매번 수 분 대기) 나가 오히려 느려진다. 바꾼 워커 목록을 돌려준다.
    """
    targets = {int(t) for t in targets}
    changed = []
    want = max(1, min(int(pending_items or 1), BATCH_MAX_CONCURRENT))
    for w in workers:
        if int(w.ai_target) not in targets or not worker_supports_batch(w):
            continue
        w.max_concurrent = max(w.max_concurrent, want)
        w.rate_limiter = _NoWaitLimiter()
        w._semaphore = None
        changed.append(w)
    return changed


def apply_claude_batch_mode(workers, pending_items):
    """예전 이름: Claude 워커만 배치 모드로."""
    return apply_batch_mode(workers, pending_items, {int(AiTarget.CLAUDE)})

"""유료 AI(Claude·Gemini·Vertex) 사용량·비용 계측.

- record(): 요청마다 토큰과 추정 비용을 app.usage 로그에 남기고 누적한다.
- start_run(): 번역 실행 하나의 계측기(CostRun)를 ContextVar에 건다.
  이후 만들어지는 asyncio 태스크는 컨텍스트를 복사하므로 워커·분할 태스크 모두 같은 계측기를 본다.
  계측기는 비용 상한(budget), 상한이 걸리는 AI 목록, 배치 모드 여부도 함께 들고 다닌다.

가격은 각 회사의 유료 정가(백만 토큰당 USD)이며 실제 청구액과 다를 수 있다.
무료 등급 키로 쓴 Gemini 요청도 정가로 계산된다.
"""
import contextvars
import datetime
import logging
import threading
from typing import Any, Callable, Dict, Iterable, Optional, Union

from ai.targets import AiTarget
from system import events

_log = logging.getLogger("app.usage")

# ---------- Claude: (입력, 캐시 쓰기, 캐시 읽기, 출력) - 백만 토큰당 USD ----------
_PRICES = {
    "claude-fable-5-2": (8.0, 10.0, 0.20, 40.0),
    "claude-mythos-5-2": (8.0, 10.0, 0.20, 40.0),
    "claude-fable-5-1": (10.0, 12.5, 1.00, 50.0),
    "claude-mythos-5-1": (10.0, 12.5, 1.00, 50.0),
    "claude-fable-5": (10.0, 12.5, 1.00, 50.0),
    "claude-opus-5-5": (4.0, 5.0, 0.20, 20.0),
    "claude-opus-5": (5.0, 6.25, 0.50, 25.0),
    "claude-opus-4": (5.0, 6.25, 0.50, 25.0),
    "claude-sonnet-5-5": (2.0, 2.5, 0.10, 10.0),
    "claude-sonnet-5": (2.0, 2.5, 0.20, 10.0),
    "claude-sonnet-4": (3.0, 3.75, 0.30, 15.0),
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
    "claude-haiku-4": (1.0, 1.25, 0.10, 5.0),
}
_PRICE_KEYS = sorted(_PRICES, key=len, reverse=True)
_UNKNOWN_PRICE = _PRICES["claude-opus-5-5"]
BATCH_DISCOUNT = 0.5

# ---------- Gemini (Gemini API·Vertex 공통) ----------
# (입력, 캐시 입력, 출력[추론 포함]) - 백만 토큰당 USD, 유료 Standard.
# 출처: aistudio.google.com/docs/pricing (2026-12-09 확인). 2.5-flash·2.5-pro·3-pro는 페이지에서 빠져 이전 정가.
_GEMINI_PRICES = {
    "gemini-4-carbon": (4.00, 0.20, 20.00),
    "gemini-4-argon": (4.00, 0.20, 20.00),
    "gemini-4-neon": (3.00, 0.15, 15.00),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50),
    "gemini-3.8-flash": (0.75, 0.075, 3.75),
    "gemini-3.6-flash": (0.75, 0.075, 3.75),
    "gemini-3.5-flash-lite": (0.30, 0.03, 2.50),
    "gemini-3.1-pro": (2.00, 0.20, 12.00),
    "gemini-3.1-flash-lite": (0.25, 0.025, 1.50),
    "gemini-3-pro": (2.00, 0.20, 12.00),
    "gemini-3-flash": (0.50, 0.05, 3.00),
    "gemini-2.5-pro": (1.25, 0.125, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.01, 0.40),
    "gemini-2.5-flash": (0.30, 0.03, 2.50),
    "gemini-2.0-flash-lite": (0.075, 0.075, 0.30),
    "gemini-2.0-flash": (0.10, 0.025, 0.40),
}
# 프롬프트가 200k 토큰을 넘으면 비싸지는 모델: (입력, 캐시 입력, 출력)
_GEMINI_LONG_PRICES = {
    "gemini-3.1-pro": (4.00, 0.40, 18.00),
    "gemini-3-pro": (4.00, 0.40, 18.00),
    "gemini-2.5-pro": (2.50, 0.25, 15.00),
}
GEMINI_LONG_CONTEXT = 200_000
# 2027-01-01부터 두 배가 되는 모델(요금 페이지 공지)
_GEMINI_DOUBLE_FROM = datetime.date(2027, 1, 1)
_GEMINI_DOUBLE_KEYS = ("gemini-3.8-flash", "gemini-3.6-flash")
_GEMINI_KEYS = sorted(_GEMINI_PRICES, key=len, reverse=True)
# 표에 없는 Gemini 모델은 상한이 늦게 걸리지 않도록 가장 비싼 단가로 센다
_GEMINI_UNKNOWN = _GEMINI_PRICES["gemini-4-carbon"]
_warned_unknown = set()

# 비용 상한 판단용 요청 비용 추정치: 일본어 원문은 대략 글자당 1토큰,
# 번역 결과(+낮은 추론)는 원문 글자수의 1.5배 토큰으로 넉넉히 잡는다.
_EST_IN_PER_CHAR = 1.0
_EST_OUT_PER_CHAR = 1.5


def price_for(model: str):
    """Claude 단가 (입력, 캐시 쓰기, 캐시 읽기, 출력)."""
    m = (model or "").strip().lower()
    for key in _PRICE_KEYS:
        if m.startswith(key):
            return _PRICES[key]
    return _UNKNOWN_PRICE


def _norm_model(model: str) -> str:
    # Vertex는 'publishers/google/models/gemini-...' 처럼 올 수 있다
    return (model or "").strip().lower().rsplit("/", 1)[-1]


def is_gemini(model: str) -> bool:
    return _norm_model(model).startswith("gemini")


def gemini_rates(model: str, prompt_tokens: int = 0, today: Optional[datetime.date] = None):
    """Gemini 단가 (입력, 캐시 입력, 출력). 긴 프롬프트 요금·2027년 인상을 반영한다."""
    m = _norm_model(model)
    key = next((k for k in _GEMINI_KEYS if m.startswith(k)), None)
    if key is None:
        if m not in _warned_unknown:
            _warned_unknown.add(m)
            _log.warning("요금표에 없는 Gemini 모델 %s: 가장 비싼 단가로 계산합니다", model)
        return _GEMINI_UNKNOWN
    rates = _GEMINI_PRICES[key]
    if prompt_tokens > GEMINI_LONG_CONTEXT and key in _GEMINI_LONG_PRICES:
        rates = _GEMINI_LONG_PRICES[key]
    if key in _GEMINI_DOUBLE_KEYS and (today or datetime.date.today()) >= _GEMINI_DOUBLE_FROM:
        rates = tuple(r * 2 for r in rates)
    return rates


def _u(usage: Any, name: str) -> int:
    if usage is None:
        return 0
    val = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def normalize_usage(model: str, usage: Any) -> Dict[str, int]:
    """Claude·Gemini 사용량을 같은 키(Claude 이름)로 맞춘다.

    Gemini의 prompt_token_count는 캐시된 토큰을 포함하므로 빼서 입력으로 세고,
    추론 토큰(thoughts)은 출력 요금이므로 출력에 더한다.
    """
    if is_gemini(model):
        prompt = _u(usage, "prompt_token_count") + _u(usage, "tool_use_prompt_token_count")
        cached = _u(usage, "cached_content_token_count")
        return {
            "input_tokens": max(0, prompt - cached),
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": cached,
            "output_tokens": _u(usage, "candidates_token_count") + _u(usage, "thoughts_token_count"),
            "thoughts_tokens": _u(usage, "thoughts_token_count"),  # 출력 중 추론 몫(로그용)
            "prompt_total": prompt,
        }
    return {
        "input_tokens": _u(usage, "input_tokens"),
        "cache_creation_input_tokens": _u(usage, "cache_creation_input_tokens"),
        "cache_read_input_tokens": _u(usage, "cache_read_input_tokens"),
        "output_tokens": _u(usage, "output_tokens"),
    }


def usage_cost(model: str, usage: Any, batch: bool = False) -> float:
    if is_gemini(model):
        t = normalize_usage(model, usage)
        p_in, p_cache, p_out = gemini_rates(model, t["prompt_total"])
        cost = (t["input_tokens"] * p_in + t["cache_read_input_tokens"] * p_cache
                + t["output_tokens"] * p_out) / 1_000_000
        return cost * (BATCH_DISCOUNT if batch else 1.0)
    p_in, p_cw, p_cr, p_out = price_for(model)
    cost = (
        _u(usage, "input_tokens") * p_in
        + _u(usage, "cache_creation_input_tokens") * p_cw
        + _u(usage, "cache_read_input_tokens") * p_cr
        + _u(usage, "output_tokens") * p_out
    ) / 1_000_000
    speed = usage.get("speed") if isinstance(usage, dict) else getattr(usage, "speed", None)
    if speed == "fast":
        cost *= 2
    if batch:
        cost *= BATCH_DISCOUNT
    return cost


def estimate_cost(model: str, system_chars: int, message_chars: int, batch: bool = False) -> float:
    if is_gemini(model):
        p_in, _, p_out = gemini_rates(model)
    else:
        p_in, _, _, p_out = price_for(model)
    cost = ((system_chars + message_chars) * _EST_IN_PER_CHAR * p_in
            + message_chars * _EST_OUT_PER_CHAR * p_out) / 1_000_000
    return cost * (BATCH_DISCOUNT if batch else 1.0)


_TARGET_LABELS = {int(AiTarget.CLAUDE): "Claude", int(AiTarget.GEMINI): "Gemini", int(AiTarget.VERTEX): "Vertex"}


def target_label(target: int) -> str:
    return _TARGET_LABELS.get(int(target), str(target))


class CostRun:
    """번역 실행 하나의 유료 AI 사용량, 비용 상한, 배치 모드.

    비용 상한은 capped_targets에 든 AI의 비용 합계에만 적용된다. 상한에 닿으면 그 AI들만 멈추고
    상한이 없는 AI(무료·로컬, 또는 상한에서 뺀 Gemini)는 남은 청크를 이어서 처리한다.
    """

    def __init__(self, budget_usd: float = 0.0, batch: Union[bool, Iterable[int]] = False,
                 log_callback: Optional[Callable[[str], None]] = None,
                 capped_targets: Optional[Iterable[int]] = None):
        try:
            self.budget_usd = max(0.0, float(budget_usd or 0))
        except (TypeError, ValueError):
            self.budget_usd = 0.0
        # 배치로 보낼 AI 목록. 예전처럼 bool을 받으면 True는 Claude만 뜻한다.
        if isinstance(batch, bool) or batch is None:
            self.batch_targets = {int(AiTarget.CLAUDE)} if batch else set()
        else:
            self.batch_targets = {int(t) for t in batch}
        self.log_callback = log_callback
        self.cost = 0.0          # 모든 AI 합계(표시용)
        self.capped_cost = 0.0   # 상한이 걸리는 AI 합계(판단용)
        self.reserved = 0.0      # 상한이 걸리는 AI의 진행 중 요청 추정 비용
        self.cost_by_target: Dict[int, float] = {}
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.thoughts_tokens = 0  # 출력 중 추론 몫(Gemini가 알려 줄 때만)
        self._budget_notified = False
        self.capped_targets = {int(t) for t in (capped_targets if capped_targets is not None else (AiTarget.CLAUDE,))}
        self.halted: Dict[int, str] = {}  # AI -> 중지 사유 (크레딧 소진처럼 더 요청해도 소용없는 오류)
        self._lock = threading.Lock()

    def add(self, usage: Any, cost: float, target: int = AiTarget.CLAUDE):
        """usage는 normalize_usage() 형식(Claude 키 이름)."""
        t = int(target)
        with self._lock:
            self.cost += cost
            self.cost_by_target[t] = self.cost_by_target.get(t, 0.0) + cost
            if t in self.capped_targets:
                self.capped_cost += cost
            self.requests += 1
            self.input_tokens += (_u(usage, "input_tokens") + _u(usage, "cache_creation_input_tokens")
                                  + _u(usage, "cache_read_input_tokens"))
            self.output_tokens += _u(usage, "output_tokens")
            self.thoughts_tokens += _u(usage, "thoughts_tokens")

    @property
    def batch(self) -> bool:
        return bool(self.batch_targets)

    def is_batch(self, target: int) -> bool:
        return int(target) in self.batch_targets

    def reserve(self, amount: float, target: int = AiTarget.CLAUDE):
        if int(target) not in self.capped_targets:
            return
        with self._lock:
            self.reserved += amount

    def release(self, amount: float, target: int = AiTarget.CLAUDE):
        if int(target) not in self.capped_targets:
            return
        with self._lock:
            self.reserved = max(0.0, self.reserved - amount)

    def halt(self, target: int, reason: str) -> bool:
        """이 AI의 이후 요청을 막는다. 처음 호출한 쪽만 True(안내를 한 번만 내기 위함)."""
        with self._lock:
            if int(target) in self.halted:
                return False
            self.halted[int(target)] = reason or "중단"
            return True

    def is_halted(self, target: int) -> bool:
        return int(target) in self.halted

    def is_capped(self, target: int) -> bool:
        return int(target) in self.capped_targets

    def blocked(self, target: int) -> bool:
        """이 AI로는 더 요청하지 않는다(크레딧 소진 또는 비용 상한 도달)."""
        return self.is_halted(target) or (self.is_capped(target) and self.budget_state() == "exceeded")

    def budget_state(self) -> str:
        """'ok' 요청 가능 / 'wait' 진행 중 요청이 끝나야 판단 가능 / 'exceeded' 상한 도달."""
        if self.budget_usd <= 0:
            return "ok"
        with self._lock:
            if self.capped_cost >= self.budget_usd:
                return "exceeded"
            if self.capped_cost + self.reserved >= self.budget_usd:
                return "wait" if self.reserved > 0 else "exceeded"
            return "ok"

    def claim_budget_notice(self) -> bool:
        """상한 도달 안내를 한 번만 내보내기 위한 플래그."""
        with self._lock:
            if self._budget_notified:
                return False
            self._budget_notified = True
            return True

    def notify(self, msg: str):
        _log.info(msg)
        if self.log_callback:
            try:
                self.log_callback(msg)
            except Exception:
                pass

    def capped_labels(self) -> str:
        return ", ".join(target_label(t) for t in sorted(self.capped_targets))

    def cost_suffix(self) -> str:
        if not self.requests:
            return ""
        return f" (AI 누적 약 ${self.cost:.2f})"

    def summary(self) -> str:
        parts = " · ".join(f"{target_label(t)} ${c:.2f}" for t, c in sorted(self.cost_by_target.items()))
        text = (f"AI 사용량: 요청 {self.requests}건 · 입력 {self.input_tokens:,} · "
                f"출력 {self.output_tokens:,}"
                + (f"(추론 {self.thoughts_tokens:,})" if self.thoughts_tokens else "")
                + f" 토큰 · 약 ${self.cost:.2f}")
        if len(self.cost_by_target) > 1:
            text += f" ({parts})"
        if self.batch_targets:
            names = ", ".join(target_label(t) for t in sorted(self.batch_targets))
            text += f" ({names} 배치 50% 할인 반영)"
        if self.budget_usd > 0:
            text += f" / 상한 ${self.budget_usd:g} (적용: {self.capped_labels()}, 상한 대상 약 ${self.capped_cost:.2f})"
        return text


ClaudeRun = CostRun  # 예전 이름

_current_run: contextvars.ContextVar = contextvars.ContextVar("claude_run", default=None)
_total_lock = threading.Lock()
_process_total = 0.0


def start_run(budget_usd: float = 0.0, batch: Union[bool, Iterable[int]] = False,
              log_callback: Optional[Callable[[str], None]] = None,
              capped_targets: Optional[Iterable[int]] = None) -> CostRun:
    run = CostRun(budget_usd, batch, log_callback, capped_targets)
    _current_run.set(run)
    return run


def current_run() -> Optional[CostRun]:
    return _current_run.get()


def record(model: str, usage: Any, batch: bool = False, target: Optional[int] = None) -> float:
    """요청 1건의 사용량을 기록하고 추정 비용을 돌려준다. target이 없으면 모델 이름으로 정한다."""
    global _process_total
    if usage is None:
        return 0.0
    if target is None:
        target = AiTarget.GEMINI if is_gemini(model) else AiTarget.CLAUDE
    tokens = normalize_usage(model, usage)
    cost = usage_cost(model, usage, batch)
    run = current_run()
    if run is not None:
        run.add(tokens, cost, target)
    with _total_lock:
        _process_total += cost
        total = _process_total
    events.emit("ai.usage", model=model, target=int(target), batch=batch or None,
                in_tok=tokens["input_tokens"], cache_w=tokens["cache_creation_input_tokens"],
                cache_r=tokens["cache_read_input_tokens"], out_tok=tokens["output_tokens"],
                think_tok=tokens.get("thoughts_tokens") or None, cost=round(cost, 6))
    think = f" (추론 {tokens['thoughts_tokens']})" if tokens.get("thoughts_tokens") else ""
    _log.info(
        "%s 요청 model=%s%s in=%d cache_w=%d cache_r=%d out=%d%s 비용≈$%.4f 실행누적≈%s 프로세스누적≈$%.2f",
        target_label(target), model, " [batch]" if batch else "",
        tokens["input_tokens"], tokens["cache_creation_input_tokens"],
        tokens["cache_read_input_tokens"], tokens["output_tokens"], think,
        cost, f"${run.cost:.2f}" if run is not None else "-", total,
    )
    return cost

import asyncio
import os
import types as pytypes

import pytest

from ai import AiTarget, usage
from ai.models import gemini as gem
from ai.models.gemini import GeminiModel, GeminiBatchRequestError, supports_batch


class _Meta:
    prompt_token_count = 1000
    cached_content_token_count = 0
    candidates_token_count = 2000
    thoughts_token_count = 0
    tool_use_prompt_token_count = 0


class _Resp:
    def __init__(self, text):
        self.text = text
        self.usage_metadata = _Meta()


class _FakeBatches:
    """Gemini Batch API 대역. end=True가 되면 성공 상태와 인라인 응답을 돌려준다."""

    def __init__(self, fail_keys=(), job_state="JOB_STATE_SUCCEEDED", end=True):
        self.created = []
        self.cancelled = []
        self.fail_keys = set(fail_keys)
        self.job_state = job_state
        self.end = end
        self._src = None

    async def create(self, *, model, src, config=None):
        self.created.append((model, len(src)))
        self._src = src
        return pytypes.SimpleNamespace(name="batches/b1", state="JOB_STATE_PENDING")

    async def get(self, *, name):
        if not self.end:
            return pytypes.SimpleNamespace(name=name, state="JOB_STATE_RUNNING", dest=None, error=None)
        responses = []
        # 순서를 뒤집어 돌려줘도 metadata 키로 맞춰지는지 확인
        for req in reversed(self._src):
            key = req.metadata["key"]
            if key in self.fail_keys:
                responses.append(pytypes.SimpleNamespace(
                    metadata={"key": key}, response=None,
                    error=pytypes.SimpleNamespace(code=400, message="bad")))
            else:
                responses.append(pytypes.SimpleNamespace(
                    metadata={"key": key}, response=_Resp(f"T:{req.contents}"), error=None))
        return pytypes.SimpleNamespace(
            name=name, state=self.job_state,
            dest=pytypes.SimpleNamespace(inlined_responses=responses),
            error=pytypes.SimpleNamespace(message="job failed"))

    async def cancel(self, *, name):
        self.cancelled.append(name)


class _FakeModels:
    def __init__(self):
        self.calls = 0

    async def generate_content(self, **kw):
        self.calls += 1
        return _Resp("realtime")


def _client(batches):
    c = pytypes.SimpleNamespace()
    c.aio = pytypes.SimpleNamespace(batches=batches, models=_FakeModels())
    return c


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(gem._GeminiBatchCollector, "FLUSH_DELAY", 0.01)
    monkeypatch.setattr(gem._GeminiBatchCollector, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(gem._GeminiBatchCollector, "CHECK_INTERVAL", 0.005)


def _run(model, client, body, **kw):
    async def go():
        run = usage.start_run(**kw)
        return run, await body(run)
    return asyncio.run(go())


def _model(monkeypatch, client):
    m = GeminiModel()
    monkeypatch.setattr(m, "get_client", lambda key=None: client)
    return m


SET = {"model_name": "gemini-3.5-flash-lite", "api_key": "k"}


def test_supports_batch_only_gemini_models():
    assert supports_batch("gemini-3.5-flash-lite")
    assert not supports_batch("gemma-4-27b-it")
    assert not supports_batch("")


def test_batch_groups_requests_and_discounts_cost(monkeypatch, fast):
    b = _FakeBatches()
    client = _client(b)
    m = _model(monkeypatch, client)

    async def body(run):
        res = await asyncio.gather(*(m.send_text(f"m{i}", SET) for i in range(3)))
        return [r.text for r in res]

    run, texts = _run(m, client, body, batch={int(AiTarget.GEMINI)})
    assert texts == ["T:m0", "T:m1", "T:m2"]
    assert b.created == [("gemini-3.5-flash-lite", 3)]
    assert client.aio.models.calls == 0
    one = (1000 * 0.30 + 2000 * 2.50) / 1e6
    assert run.cost == pytest.approx(3 * one * 0.5)
    assert run.reserved == 0
    assert "Gemini 배치" in run.summary()


def test_batch_request_error_raises(monkeypatch, fast):
    b = _FakeBatches(fail_keys={"r1"})
    m = _model(monkeypatch, _client(b))
    with pytest.raises(GeminiBatchRequestError):
        _run(m, None, lambda run: m.send_text("x", SET), batch={int(AiTarget.GEMINI)})


def test_failed_job_raises(monkeypatch, fast):
    b = _FakeBatches(job_state="JOB_STATE_FAILED")
    m = _model(monkeypatch, _client(b))
    with pytest.raises(GeminiBatchRequestError, match="job failed"):
        _run(m, None, lambda run: m.send_text("x", SET), batch={int(AiTarget.GEMINI)})


def test_batch_cancelled_when_caller_stops(monkeypatch, fast):
    b = _FakeBatches(end=False)
    m = _model(monkeypatch, _client(b))

    async def body(run):
        t = asyncio.ensure_future(m.send_text("x", SET))
        while not b.created:
            await asyncio.sleep(0.01)
        t.cancel()
        for _ in range(100):
            if b.cancelled:
                break
            await asyncio.sleep(0.01)

    _run(m, None, body, batch={int(AiTarget.GEMINI)})
    assert b.cancelled == ["batches/b1"]


def test_realtime_when_batch_only_for_claude_or_gemma(monkeypatch, fast):
    b = _FakeBatches()
    client = _client(b)
    m = _model(monkeypatch, client)

    async def body(run):
        await m.send_text("x", SET)
        await m.send_text("x", {"model_name": "gemma-4-27b-it", "api_key": "k"})

    _run(m, client, body, batch={int(AiTarget.CLAUDE)})
    _run(m, client, lambda run: m.send_text("x", {"model_name": "gemma-4-27b-it", "api_key": "k"}),
         batch={int(AiTarget.GEMINI)})
    assert b.created == [] and client.aio.models.calls == 3


def test_start_run_bool_batch_means_claude():
    run = usage.CostRun(batch=True)
    assert run.batch and run.is_batch(AiTarget.CLAUDE) and not run.is_batch(AiTarget.GEMINI)
    assert not usage.CostRun().batch


def test_pipeline_enables_batch_only_for_supported_workers(monkeypatch):
    from trans.trans_ai import config, pipeline
    from trans.trans_ai.model_worker import ModelWorker

    monkeypatch.setattr(config, "CLAUDE_BATCH", True)
    monkeypatch.setattr(config, "GEMINI_BATCH", True)
    gemini = ModelWorker("gemini-3.5-flash-lite", 15, 4, 0.1, ai_target=AiTarget.GEMINI)
    gemma = ModelWorker("gemma-4-27b-it", 15, 4, 0.1, ai_target=AiTarget.GEMINI)

    async def go(workers):
        run, _ = pipeline._start_claude_run(workers, 50, None, None)
        return run

    run = asyncio.run(go([gemini]))
    assert run.batch_targets == {int(AiTarget.GEMINI)} and gemini.max_concurrent == 50
    run = asyncio.run(go([gemma]))
    assert run.batch_targets == set() and gemma.max_concurrent == 4

    monkeypatch.setattr(config, "GEMINI_BATCH", False)
    g2 = ModelWorker("gemini-3.5-flash-lite", 15, 4, 0.1, ai_target=AiTarget.GEMINI)
    assert asyncio.run(go([g2])).batch_targets == set()


# ---------- UI: 선택한 모델이 쓸 수 있는 옵션만 보이기 ----------
def _panel():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from UI.trans_view.settings_panel import SettingsPanel
    return SettingsPanel()


def _shown(p):
    # 창을 띄우지 않으므로 isVisible 대신 숨김 플래그를 본다
    return {
        "budget": not p.claude_budget_combo.isHidden() and not p.budget_label.isHidden(),
        "include_gemini": not p.budget_gemini_check.isHidden(),
        "claude_batch": not p.claude_batch_check.isHidden(),
        "gemini_batch": not p.gemini_batch_check.isHidden(),
    }


@pytest.mark.parametrize("target,model,expect", [
    (AiTarget.CLAUDE, "claude-opus-5-5", {"budget": True, "include_gemini": False, "claude_batch": True, "gemini_batch": False}),
    (AiTarget.GEMINI, "gemini-3.5-flash-lite", {"budget": True, "include_gemini": True, "claude_batch": False, "gemini_batch": True}),
    (AiTarget.GEMINI, "gemma-4-27b-it", {"budget": True, "include_gemini": True, "claude_batch": False, "gemini_batch": False}),
    (AiTarget.VERTEX, "gemini-3.5-flash-lite", {"budget": True, "include_gemini": True, "claude_batch": False, "gemini_batch": False}),
    (AiTarget.OLLAMA, "llama", {"budget": False, "include_gemini": False, "claude_batch": False, "gemini_batch": False}),
    (AiTarget.PLAYGROUND, "x", {"budget": False, "include_gemini": False, "claude_batch": False, "gemini_batch": False}),
])
def test_cost_options_follow_selected_model(target, model, expect):
    p = _panel()
    p.update_cost_options(int(target), model)
    assert _shown(p) == expect


def test_cost_options_hidden_until_model_selected():
    p = _panel()
    assert not any(_shown(p).values())


def test_model_panel_select_updates_cost_options():
    p = _panel()
    from UI.trans_view.model_panel import ModelPanel
    mp = ModelPanel()
    mp.set_settings_panel(p)
    mp.selected_models = [
        {"ai_target": int(AiTarget.CLAUDE), "model": "claude-opus-5-5"},
        {"ai_target": int(AiTarget.OLLAMA), "model": "llama"},
    ]
    mp.select_model(0, save_current=False)
    assert _shown(p)["claude_batch"]
    mp.select_model(1, save_current=False)
    assert not any(_shown(p).values())


# ---------- 환경 설정 일반 탭: 로그 파일 최대 줄 수 ----------
def test_log_max_lines_in_general_tab():
    _panel()
    from main.setting import PathSettingsDialog
    from system import trans_log
    d = PathSettingsDialog({"translate_log_max_lines": 3000})
    assert d.get_data()["translate_log_max_lines"] == 3000
    d.general_tab.log_lines_item.combo.setCurrentText("12345")
    assert d.get_data()["translate_log_max_lines"] == 12345
    d.general_tab.log_lines_item.combo.setCurrentText("5")
    assert d.get_data()["translate_log_max_lines"] == trans_log.MIN_MAX_LINES
    assert not hasattr(_panel(), "log_max_lines_combo")


# ---------- 배치 모드면 RPM·동시 작업 숨김 ----------
def _params_shown(p):
    return {k: not combo.isHidden() and not label.isHidden()
            for k, (label, combo) in p.param_widgets.items() if k in ("rpm", "concurrency", "temperature")}


def test_batch_hides_rpm_and_concurrency_for_selected_model():
    from ai import AiRoute
    p = _panel()
    p.set_used_params(AiRoute.get_used_params(int(AiTarget.GEMINI)))
    p.update_cost_options(int(AiTarget.GEMINI), "gemini-3.5-flash-lite")
    assert _params_shown(p) == {"rpm": True, "concurrency": True, "temperature": True}

    p.gemini_batch_check.setChecked(True)  # 체크하는 즉시 반영
    assert _params_shown(p) == {"rpm": False, "concurrency": False, "temperature": True}

    p.claude_batch_check.setChecked(True)  # 다른 AI의 배치는 상관없다
    p.gemini_batch_check.setChecked(False)
    assert _params_shown(p)["rpm"] and _params_shown(p)["concurrency"]

    # Gemma는 배치를 못 쓰므로 Gemini 배치를 켜도 그대로 보인다
    p.gemini_batch_check.setChecked(True)
    p.update_cost_options(int(AiTarget.GEMINI), "gemma-4-27b-it")
    assert _params_shown(p)["rpm"] and _params_shown(p)["concurrency"]

    # Claude 선택 + Claude 배치: 숨김 (Claude는 temperature를 원래 안 씀)
    p.set_used_params(AiRoute.get_used_params(int(AiTarget.CLAUDE)))
    p.update_cost_options(int(AiTarget.CLAUDE), "claude-opus-5-5")
    assert _params_shown(p) == {"rpm": False, "concurrency": False, "temperature": False}
    p.claude_batch_check.setChecked(False)
    assert _params_shown(p) == {"rpm": True, "concurrency": True, "temperature": False}


def test_hidden_params_keep_their_values():
    p = _panel()
    from UI.trans_view.model_panel import ModelPanel
    mp = ModelPanel()
    mp.set_settings_panel(p)
    mp.selected_models = [{"ai_target": int(AiTarget.CLAUDE), "model": "claude-opus-5-5",
                           "rpm": 30, "concurrency": 8}]
    mp.select_model(0, save_current=False)
    p.claude_batch_check.setChecked(True)
    cfg = mp.get_active_model_config()
    assert cfg["rpm"] == 30 and cfg["concurrency"] == 8


# ---------- 매개변수 설명(툴팁) ----------
def test_every_parameter_has_tooltip_on_label_and_input():
    p = _panel()
    widgets = [p.selected_model_edit, p.chars_combo, p.budget_label, p.claude_budget_combo,
               p.claude_batch_check, p.gemini_batch_check, p.budget_gemini_check]
    for label, combo in p.param_widgets.values():
        widgets += [label, combo]
    missing = [w.objectName() or type(w).__name__ for w in widgets if not w.toolTip().strip()]
    assert missing == []
    # 라벨과 입력칸이 같은 설명을 보인다
    for key, (label, combo) in p.param_widgets.items():
        assert label.toolTip() == combo.toolTip(), key


# ---------- 배치 생성 거절(400 FAILED_PRECONDITION): 재시도·분할 없이 Gemini만 멈춤 ----------
def _precondition_error():
    from google.genai import errors
    body = {"error": {"code": 400, "message": "Precondition check failed.", "status": "FAILED_PRECONDITION"}}
    return errors.ClientError(400, body)


class _RejectingBatches(_FakeBatches):
    async def create(self, *, model, src, config=None):
        self.created.append((model, len(src)))
        raise _precondition_error()


def test_failed_precondition_on_create_is_batch_unavailable(monkeypatch, fast):
    from ai.models.gemini import GeminiBatchUnavailableError
    m = _model(monkeypatch, _client(_RejectingBatches()))
    with pytest.raises(GeminiBatchUnavailableError) as ei:
        _run(m, None, lambda run: m.send_text("x", SET), batch={int(AiTarget.GEMINI)})
    assert m.is_batch_unavailable_error(ei.value)
    assert not m.is_batch_unavailable_error(_precondition_error())  # 실시간 요청의 오류는 해당 없음
    assert not m.is_batch_unavailable_error(GeminiBatchRequestError("400", "bad"))


def test_batch_unavailable_halts_gemini_without_retry_or_split(monkeypatch, fast):
    from trans.trans_ai import config, chunk_translator
    b = _RejectingBatches()
    m = _model(monkeypatch, _client(b))
    monkeypatch.setattr(config.ai_route, "get_model", lambda target=None: m)

    class _RL:
        async def wait(self):
            pass

    logs = []
    text = "これは日本語の文章です。\n" * 40

    async def body(run):
        first = await chunk_translator.translate_chunk_safe_async(
            text, "gemini-3.5-flash-lite", None, _RL(), max_retries=3,
            ai_target=AiTarget.GEMINI, log_callback=logs.append)
        second = await chunk_translator.translate_chunk_safe_async(
            text, "gemini-3.5-flash-lite", None, _RL(), max_retries=3,
            ai_target=AiTarget.GEMINI, log_callback=logs.append)
        return first, second, run.is_halted(AiTarget.GEMINI), run.is_halted(AiTarget.CLAUDE)

    _, (first, second, g_halted, c_halted) = _run(m, None, body, batch={int(AiTarget.GEMINI)})
    assert first == (None, 0, True) and second == (None, 0, True)
    assert len(b.created) == 1          # 한 번 거절되면 더 보내지 않는다 (예전: 1,164번)
    assert g_halted and not c_halted
    assert sum("배치를 쓸 수 없습니다" in msg for msg in logs) == 1
    assert not any("분할" in msg for msg in logs)

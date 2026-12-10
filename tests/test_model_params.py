import sys, os

import pytest
from PySide6.QtWidgets import QApplication

from ai import AiRoute, AiTarget
from ai.registry import ALL_PARAMS, AiRegistry

_app = QApplication.instance() or QApplication([])


@pytest.fixture
def panels():
    from UI.trans_view.settings_panel import SettingsPanel
    from UI.trans_view.model_panel import ModelPanel
    sp = SettingsPanel()
    mp = ModelPanel()
    mp.set_settings_panel(sp)
    sp.set_model_panel(mp)
    return sp, mp


def _add(mp, target, model):
    mp.target_add_combo.setCurrentIndex(mp.target_add_combo.findData(int(target)))
    mp.model_add_combo.clear()
    mp.model_add_combo.addItem(model)
    mp.add_selected_model()


def _visible(sp, key):
    label, combo = sp.param_widgets[key]
    assert label.isHidden() == combo.isHidden()
    return not combo.isHidden()


def test_used_params_default_all():
    assert AiRoute.get_used_params(AiTarget.GEMINI) == ALL_PARAMS
    assert AiRoute.get_used_params(AiTarget.PLAYGROUND) == ALL_PARAMS
    assert "temperature" not in AiRoute.get_used_params(AiTarget.CLAUDE)
    assert "thinking_budget" not in AiRoute.get_used_params(AiTarget.OLLAMA)
    assert AiRegistry.get(AiTarget.GEMINI).used_params == ALL_PARAMS


@pytest.mark.parametrize("name,missing", [
    ("GEMINI", set()),
    ("VERTEX", set()),
    ("PLAYGROUND", set()),
    ("CLAUDE", {"temperature"}),
    ("OLLAMA", {"thinking_budget"}),
])
def test_per_target_used_params(name, missing):
    target = getattr(AiTarget, name, None)
    if target is None:
        pytest.skip(name)
    assert AiRoute.get_used_params(target) == ALL_PARAMS - missing
    # rpm/br_start/isno_x/concurrency are pipeline-generic: always used
    for p in ("rpm", "br_start", "isno_x", "concurrency"):
        assert p in AiRoute.get_used_params(target)


def test_claude_hides_temperature_and_applies_defaults(panels):
    sp, mp = panels
    _add(mp, AiTarget.CLAUDE, "claude-opus-5-5")
    assert not _visible(sp, "temperature")
    assert _visible(sp, "rpm") and _visible(sp, "thinking_budget")
    assert sp.rpm_combo.currentText() == "50"
    assert mp.get_model_configs()[-1]["rpm"] == 50


def test_switch_to_gemini_shows_again_with_defaults(panels):
    sp, mp = panels
    _add(mp, AiTarget.CLAUDE, "claude-opus-5-5")
    _add(mp, AiTarget.GEMINI, "gemini-2.5-flash")
    assert _visible(sp, "temperature")
    assert sp.rpm_combo.currentText() == "15"
    mp.select_model(0)
    assert not _visible(sp, "temperature")
    mp.select_model(1)
    assert _visible(sp, "temperature")


def test_ollama_hides_thinking(panels):
    sp, mp = panels
    _add(mp, AiTarget.OLLAMA, "translategemma:12b")
    assert not _visible(sp, "thinking_budget")
    assert _visible(sp, "temperature")


def test_saved_config_kept(panels):
    sp, mp = panels
    mp.selected_models = [
        {'ai_target': int(AiTarget.CLAUDE), 'model': 'claude-a', 'rpm': 7, 'temperature': 0.5,
         'concurrency': 2, 'br_start': 1, 'isno_x': True, 'thinking_budget': 'high'},
        {'ai_target': int(AiTarget.GEMINI), 'model': 'gemini-x', 'rpm': 3, 'temperature': 0.7,
         'concurrency': 9, 'br_start': 2, 'isno_x': False, 'thinking_budget': 'low'},
    ]
    mp.select_model(0, save_current=False)
    assert sp.rpm_combo.currentText() == "7"
    assert sp.concurrency_combo.currentText() == "2"
    assert not _visible(sp, "temperature")
    mp.select_model(1)
    assert sp.rpm_combo.currentText() == "3"
    assert sp.temp_combo.currentText() == "0.7"
    cfgs = mp.get_model_configs()
    assert cfgs[0]["rpm"] == 7 and cfgs[0]["temperature"] == 0.5  # unused value preserved
    assert cfgs[1]["concurrency"] == 9


def test_change_target_applies_all_defaults(panels):
    sp, mp = panels
    _add(mp, AiTarget.GEMINI, "gemini-2.5-flash")
    idx = len(mp.selected_models) - 1
    mp.change_selected_target(idx, int(AiTarget.CLAUDE))
    assert mp.selected_models[idx]['rpm'] == 50
    assert not _visible(sp, "temperature")

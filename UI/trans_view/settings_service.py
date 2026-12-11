from PySide6.QtWidgets import QMessageBox, QDialog
from ai import AiRoute, AiTarget
from system.load_save import load_data, save_data, update_data, SAVE_LOCK
import trans.preset as preset
import trans.trans_ai as trans_ai
from system import trans_log
from .model_utils import create_model_config, models_from_data
from .ui_factory import set_combo_value


def load_app_settings(settings_panel, model_panel, status_callback, log_callback):
    data = load_data()

    for target in AiRoute.TARGET_NAMES.keys():
        single_k, list_k, idx_k = AiRoute.get_storage_keys(target)
        api_val = str(data.get(single_k, '')).strip()
        keys_val = data.get(list_k, [])
        if not isinstance(keys_val, list):
            keys_val = [api_val] if api_val else []
        idx_val = data.get(idx_k, 0)

        if target == int(AiTarget.OLLAMA) and not api_val:
            api_val = str(data.get('ollama_url', 'http://localhost:11434')).strip()
            keys_val = [api_val]
            idx_val = 0

        if target == int(AiTarget.PLAYGROUND):
            api_val = api_val or 'default'
            if not keys_val:
                keys_val = [api_val]
                idx_val = 0

        if not api_val and keys_val:
            try:
                api_val = str(keys_val[idx_val]).strip()
            except (IndexError, TypeError):
                api_val = str(keys_val[0]).strip()

        trans_ai.set_target_keys(target, keys_val, idx_val)
        if target == AiRoute.DEFAULT_TARGET:
            api_val = api_val or trans_ai.API

        settings_panel.set_api_key(target, api_val)
        pool_keys = trans_ai.get_keys(target)
        if pool_keys:
            settings_panel.update_api_status_display(target, len(pool_keys), trans_ai.get_active_index(target))
        else:
            settings_panel.update_api_status_display(target, len(keys_val), idx_val)

    default_cfg = AiRoute.get_default_config(AiRoute.DEFAULT_TARGET)
    defaults = {
        'rpm': data.get('translate_rpm', default_cfg['rpm']),
        'temperature': data.get('translate_temperature', default_cfg['temperature']),
        'concurrency': data.get('translate_concurrency', default_cfg['concurrency']),
        'br_start': data.get('translate_br_start', default_cfg['br_start']),
        'isno_x': data.get('translate_isno_x', default_cfg['isno_x']),
        'thinking_budget': data.get('translate_thinking_budget', default_cfg['thinking_budget'])
    }

    model_panel.selected_models = models_from_data(data.get('translate_models'), defaults)
    if not model_panel.selected_models:
        default_model = data.get('translate_model') or AiRoute.DEFAULT_MODEL
        model_panel.selected_models = [create_model_config(default_model, defaults)]

    max_chars = str(data.get('translate_max_chars', 5000))
    set_combo_value(settings_panel.chars_combo, max_chars)

    settings_panel.glossary_enabled = bool(data.get('translate_glossary_enabled', True))
    settings_panel.auto_glossary_check.setChecked(bool(data.get('translate_auto_glossary', False)))
    settings_panel.update_glossary_button()
    auto_new_terms = bool(data.get('translate_auto_new_terms', True))
    settings_panel.auto_new_terms_check.setChecked(auto_new_terms)
    trans_ai.AUTO_NEW_TERMS = auto_new_terms
    budget = trans_ai.config.parse_budget(data.get('translate_claude_budget', 20))
    budget_text = f'{budget:g}' if budget > 0 else '0 (무제한)'
    set_combo_value(settings_panel.claude_budget_combo, budget_text)
    trans_ai.CLAUDE_BUDGET_USD = budget
    claude_batch = bool(data.get('translate_claude_batch', False))
    settings_panel.claude_batch_check.setChecked(claude_batch)
    trans_ai.CLAUDE_BATCH = claude_batch
    gemini_batch = bool(data.get('translate_gemini_batch', False))
    settings_panel.gemini_batch_check.setChecked(gemini_batch)
    trans_ai.GEMINI_BATCH = gemini_batch
    include_gemini = bool(data.get('translate_budget_include_gemini', True))
    settings_panel.budget_gemini_check.setChecked(include_gemini)
    trans_ai.config.BUDGET_INCLUDE_GEMINI = include_gemini
    trans_log.set_max_lines(data.get('translate_log_max_lines', trans_log.DEFAULT_MAX_LINES))

    active_idx = 0
    if model_panel.selected_models:
        try:
            active_idx = int(data.get('translate_active_model', 0))
        except (TypeError, ValueError):
            active_idx = 0
        if not (0 <= active_idx < len(model_panel.selected_models)):
            active_idx = 0
        model_panel.active_model_index = -1
        model_panel.select_model(active_idx, save_current=False)

    active_target = int(model_panel.selected_models[active_idx].get('ai_target', AiRoute.DEFAULT_TARGET)) if model_panel.selected_models else AiRoute.DEFAULT_TARGET
    idx_top = model_panel.target_add_combo.findData(active_target)
    if idx_top >= 0:
        model_panel.target_add_combo.setCurrentIndex(idx_top)
    active_api = settings_panel.get_api_key(active_target)

    if active_target == int(AiTarget.OLLAMA):
        active_api = active_api or str(data.get('ollama_url', 'http://localhost:11434')).strip()
        settings_panel.set_api_key(active_target, active_api)
        model_panel.load_models(active_api, target_idx=active_target, manual=False)
        settings_panel.setCurrentIndex(0)
    elif active_target == int(AiTarget.PLAYGROUND):
        active_api = active_api or 'default'
        settings_panel.set_api_key(active_target, active_api)
        if AiRoute(ai_target=active_target, api=active_api).check_login(api_key=active_api, target=active_target):
            model_panel.load_models(active_api, target_idx=active_target, manual=False)
            settings_panel.setCurrentIndex(0)
        else:
            settings_panel.setCurrentIndex(3)
            settings_panel.focus_api_sub_tab(active_target)
            status_callback('Playground 로그인이 필요합니다.')
    elif active_api:
        model_panel.load_models(active_api, target_idx=active_target, manual=False)
        settings_panel.setCurrentIndex(0)
    else:
        settings_panel.setCurrentIndex(3)
        settings_panel.focus_api_sub_tab(active_target)
        status_callback('API 키를 설정하세요.')

    log_callback('저장된 번역 설정을 불러왔습니다.')


def save_app_settings(settings_panel, model_panel, log_callback):
    try:
        def _apply_api_keys(data):
            for target, edit_widget in settings_panel.api_edits.items():
                single_k, list_k, idx_k = AiRoute.get_storage_keys(target)
                key_val = edit_widget.text().strip()

                if target == int(AiTarget.OLLAMA) and not key_val:
                    key_val = str(data.get('ollama_url', 'http://localhost:11434')).strip()
                    edit_widget.setText(key_val)

                if target == int(AiTarget.PLAYGROUND) and not key_val:
                    key_val = 'default'
                    edit_widget.setText(key_val)

                keys_val = data.get(list_k, [])
                if not isinstance(keys_val, list):
                    keys_val = []

                if key_val:
                    if key_val not in keys_val:
                        keys_val.insert(0, key_val)
                        idx = 0
                    else:
                        idx = keys_val.index(key_val)
                else:
                    idx = 0

                data[single_k] = key_val
                data[list_k] = keys_val
                data[idx_k] = idx

                if target == int(AiTarget.OLLAMA):
                    data['ollama_url'] = key_val

                if key_val or target != AiRoute.DEFAULT_TARGET:
                    trans_ai.set_target_keys(target, keys_val, idx)
                    pool_keys = trans_ai.get_keys(target)
                    if pool_keys:  # 중복 제거·인덱스 보정 결과를 저장값에 반영
                        data[list_k] = list(pool_keys)
                        data[idx_k] = trans_ai.get_active_index(target)

        update_data(_apply_api_keys)

        configs = model_panel.get_model_configs()
        if not configs:
            return False

        # 단일 모델 값(translate_model 등)은 번역에 쓰는 '선택'한 모델 기준
        first = model_panel.get_active_model_config() or configs[0]
        first_target = first.get('ai_target', AiRoute.DEFAULT_TARGET)

        def _apply_trans_settings(data):
            data.update({
                'translate_ai_target': first_target,
                'translate_model': first['model'],
                'translate_models': configs,
                # 저장 목록(configs)은 이름 없는 모델을 빼므로, 그 목록 기준 위치로 저장한다
                'translate_active_model': sum(
                    1 for x in model_panel.selected_models[:max(0, model_panel.active_model_index)]
                    if str(x.get('model', '')).strip()),
                'translate_rpm': first['rpm'],
                'translate_temperature': first['temperature'],
                'translate_concurrency': first['concurrency'],
                'translate_br_start': first['br_start'],
                'translate_isno_x': first['isno_x'],
                'translate_thinking_budget': first['thinking_budget'],
                'translate_max_chars': int(settings_panel.chars_combo.currentText()),
                'translate_glossary_enabled': settings_panel.glossary_enabled,
                'translate_auto_glossary': settings_panel.auto_glossary_check.isChecked(),
                'translate_auto_new_terms': settings_panel.auto_new_terms_enabled,
                'translate_claude_budget': settings_panel.claude_budget_usd,
                'translate_claude_batch': settings_panel.claude_batch_enabled,
                'translate_gemini_batch': settings_panel.gemini_batch_enabled,
                'translate_budget_include_gemini': settings_panel.budget_include_gemini,
            })
            data['dictionary'] = data.get('dictionary') if isinstance(data.get('dictionary'), dict) else {}
            data['pre'] = data.get('pre') if isinstance(data.get('pre'), dict) else {}

        update_data(_apply_trans_settings)

        trans_ai.set_ai_target(first_target)
        trans_ai.AUTO_NEW_TERMS = settings_panel.auto_new_terms_enabled
        trans_ai.CLAUDE_BUDGET_USD = settings_panel.claude_budget_usd
        trans_ai.CLAUDE_BATCH = settings_panel.claude_batch_enabled
        trans_ai.GEMINI_BATCH = settings_panel.gemini_batch_enabled
        trans_ai.config.BUDGET_INCLUDE_GEMINI = settings_panel.budget_include_gemini
        log_callback('번역 기본 설정이 저장되었습니다.')
        return True
    except Exception as e:
        log_callback(f'설정 저장 중 오류: {e}')
        return False


def save_app_preset(settings_panel, model_panel, log_callback):
    name = settings_panel.preset_name_edit.text().strip()
    configs = model_panel.get_model_configs()

    if not name or not configs:
        return False

    try:
        with SAVE_LOCK:
            data = load_data()
            data['pre'] = data.get('pre') if isinstance(data.get('pre'), dict) else {}
            data['pre'][name] = {
                'models': configs,
                'active_model': sum(
                    1 for x in model_panel.selected_models[:max(0, model_panel.active_model_index)]
                    if str(x.get('model', '')).strip()),
                'max_chars': int(settings_panel.chars_combo.currentText()),
                'glossary_enabled': settings_panel.glossary_enabled
            }
            if save_data(data) is False:
                raise OSError('데이터 저장 실패')
        settings_panel.preset_name_edit.setText(name)
        settings_panel.preset_status.setText(f'현재 프리셋: {name}')
        log_callback(f'프리셋 저장 완료: {name}')
        return True
    except Exception as e:
        log_callback(f'프리셋 저장 실패: {e}')
        return False


def load_app_preset(settings_panel, model_panel, parent_dialog, log_callback):
    data = load_data()
    presets = data.get('pre', {})
    if not isinstance(presets, dict) or not presets:
        QMessageBox.information(parent_dialog, '프리셋', '저장된 프리셋이 없습니다.')
        return False

    dialog = preset.PresetLoadDialog(presets, parent_dialog)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False

    name = dialog.selected_name
    presetq = presets.get(name)
    if not isinstance(presetq, dict):
        return False

    models = models_from_data(presetq.get('models'), presetq)
    if not models:
        return False

    model_panel.selected_models = models
    set_combo_value(settings_panel.chars_combo, presetq.get('max_chars', 5000))
    settings_panel.glossary_enabled = bool(presetq.get('glossary_enabled', True))
    settings_panel.update_glossary_button()
    settings_panel.preset_name_edit.setText(name)
    settings_panel.preset_status.setText(f'현재 프리셋: {name}')
    try:
        active_idx = int(presetq.get('active_model', 0))
    except (TypeError, ValueError):
        active_idx = 0
    model_panel.active_model_index = -1
    model_panel.select_model(active_idx if 0 <= active_idx < len(models) else 0, save_current=False)
    log_callback(f'프리셋 불러오기 완료: {name}')
    return True
import sys, os, json

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from glossary import glossary_key as gk  # noqa: E402


@pytest.fixture
def store(monkeypatch):
    """모든 저장 경로를 메모리 dict로 바꾼다."""
    disk = {"dictionary": {}, "global_dictionary": {}}

    def _load(*a, **k):
        return json.loads(json.dumps(disk))

    def _save(d, *a, **k):
        disk.clear()
        disk.update(json.loads(json.dumps(d)))
        return True

    import system.load_save as ls
    from trans.trans_ai import config
    monkeypatch.setattr(ls, "load_data", _load)
    monkeypatch.setattr(ls, "save_data", _save)
    monkeypatch.setattr(config, "load_data", _load)
    monkeypatch.setattr(config, "save_data", _save)
    import UI.trans_view.dialog as dlg_mod
    monkeypatch.setattr(dlg_mod, "load_data", _load)
    import glossary.glossary_manager as gm
    monkeypatch.setattr(gm, "load_data", _load)
    return disk


def _txt(tmp_path, name, first):
    p = tmp_path / name
    p.write_text(f"{first}\n1 ~ 15\n본문\n", encoding="utf-8")
    return str(p)


def _dialog(monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    for n in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, n, lambda *a, **k: None)
    import UI.trans_view.dialog as dlg_mod
    return dlg_mod.TranslateDialog()


# ---- 키 규칙 ----
@pytest.mark.parametrize("raw", ["Foo _ 1~15", "Foo _ 16~18", "Foo_1 ~ 15", "Foo | 16 ~ 18",
                                 "Foo _ 1~15.txt", "Foo_1 ~ 15_번역", "Foo _ 5"])
def test_strip_range(raw):
    assert gk.strip_range(raw) == "Foo"


def test_strip_range_keeps_plain_titles():
    assert gk.strip_range("Re:Zero 2") == "Re:Zero 2"
    assert gk.strip_range("작품_2") == "작품_2"


@pytest.mark.parametrize("url,key", [
    ("https://ncode.syosetu.com/N1234AB/", "work:syosetu:n1234ab"),
    ("https://novel18.syosetu.com/n9999zz/3/", "work:syosetu:n9999zz"),
    ("https://kakuyomu.jp/works/1177354054881234567", "work:kakuyomu:1177354054881234567"),
    ("https://kakuyomu.jp/works/1177354054881234567/episodes/16816452", "work:kakuyomu:1177354054881234567"),
    ("https://syosetu.org/novel/12345/", "work:hameln:12345"),
    ("https://example.com/", ""),
])
def test_work_key_from_url(url, key):
    assert gk.work_key_from_url(url) == key


def test_two_range_files_share_key_and_dialog_glossary(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    b = _txt(tmp_path, "Foo _ 16~18.txt", "Foo _ 16~18")  # 머리 줄에 범위가 붙은 파일도 같은 작품
    store["dictionary"] = {"Foo": {"勇者": "용사"}}
    assert gk.glossary_key_for(a, "Foo", store) == gk.glossary_key_for(b, "Foo _ 16~18", store) == "Foo"

    d = _dialog(monkeypatch)
    d.file_panel.set_files([a, b])
    assert len(d.dictionaries_by_title) == 1
    assert d.dictionaries_by_title["Foo"] == {"勇者": "용사"}
    assert [e["key"] for e in d.file_entries] == ["Foo", "Foo"]

    d.file_panel.set_files([b])
    assert d.current_dictionary == {"勇者": "용사"}


def test_mapped_work_id_wins_over_title(store, tmp_path):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    b = _txt(tmp_path, "Bar _ 16~18.txt", "Bar")  # 제목이 바뀐 뒤 받은 파일
    assert gk.record_download(a, "https://ncode.syosetu.com/n1234ab/", "Foo") == "work:syosetu:n1234ab"
    gk.record_download(b, "https://ncode.syosetu.com/n1234ab/", "Bar")
    data = json.loads(json.dumps(store))
    assert gk.glossary_key_for(a, "Foo", data) == "work:syosetu:n1234ab"
    assert gk.glossary_key_for(b, "Bar", data) == "work:syosetu:n1234ab"
    assert gk.display_title("work:syosetu:n1234ab", data) == "Foo"  # 처음 기록한 이름 유지
    # 기록 없는 파일이라도 작품 목록의 주소로 작품 ID를 찾는다
    store["list"] = {"Baz": {"src": "https://kakuyomu.jp/works/42", "down": "", "down_time": "0"}}
    c = _txt(tmp_path, "Baz _ 1~3.txt", "Baz")
    assert gk.glossary_key_for(c, "Baz", json.loads(json.dumps(store))) == "work:kakuyomu:42"


def test_migration_merges_old_entries_and_is_idempotent(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    gk.record_download(a, "https://ncode.syosetu.com/n1234ab/", "Foo")
    store["dictionary"] = {
        "Foo": {"勇者": "용사", "魔王": "마왕"},
        "Foo_1 ~ 15": {"勇者": "용자", "聖女": "성녀"},
        "Other": {"剣": "검"},
        "work:syosetu:n1234ab": {"勇者": "용사님"},  # 이미 있는 새 키의 용어가 이긴다
    }
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a])
    key = "work:syosetu:n1234ab"
    want = {"勇者": "용사님", "魔王": "마왕", "聖女": "성녀"}
    assert d.file_key == key and d.current_dictionary == want
    assert store["dictionary"][key] == want
    assert store["dictionary"]["Foo"] == {"勇者": "용사", "魔王": "마왕"}  # 옛 키는 지우지 않는다
    assert "Other" not in store["dictionary_aliases"]
    assert set(store["dictionary_aliases"]) == {"Foo", "Foo_1 ~ 15"}

    # 새 용어집에서 지운 용어가 다시 열 때 되살아나지 않는다 (한 번만 병합)
    store["dictionary"][key].pop("聖女")
    snapshot = json.loads(json.dumps(store))
    d.file_panel.set_files([a])
    assert store == snapshot
    assert "聖女" not in d.current_dictionary


def test_new_terms_persist_under_work_key(store, tmp_path, monkeypatch):
    from trans.trans_ai import new_terms, config
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    gk.record_download(a, "https://ncode.syosetu.com/n1234ab/", "Foo")
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a])
    key = d.file_key
    assert key == "work:syosetu:n1234ab"

    monkeypatch.setattr(config, "AUTO_NEW_TERMS", True)
    new_terms.register_session("runW", key)
    logs = []
    c = new_terms.make_collector("runW", None, {}, logs.append, label=f"[{key}] ")
    assert c.title == key and c.label == "[Foo] "
    c.offer([("ルミナス", "루미나스")], "ルミナスが来た")
    c.finish()
    new_terms.unregister_session("runW")
    assert store["dictionary"][key] == {"ルミナス": "루미나스"}
    assert "Foo" not in store["dictionary"]
    assert any("용어집 'Foo'" in m for m in logs)

    # 다중 번역: 번역기에 넘기는 title은 용어집 키
    b = _txt(tmp_path, "Foo _ 16~18.txt", "Foo")
    d.file_panel.set_files([a, b])
    assert [e["key"] for e in d.file_entries] == [key, key]


def test_glossary_manager_shows_display_title(store, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    store["dictionary"] = {"work:syosetu:n1234ab": {"勇者": "용사"}, "Foo": {"魔王": "마왕"}}
    store["dictionary_titles"] = {"work:syosetu:n1234ab": "Foo 작품"}
    store["dictionary_aliases"] = {"Foo": "work:syosetu:n1234ab"}
    import glossary.glossary_manager as gm
    dlg = gm.GlossaryManagerDialog()
    texts = [dlg.glossary_combo.itemText(i) for i in range(dlg.glossary_combo.count())]
    keys = [dlg.glossary_combo.itemData(i) for i in range(dlg.glossary_combo.count())]
    assert "Foo 작품" in texts and "work:syosetu:n1234ab" not in texts
    assert any("병합됨" in t for t in texts)
    i = keys.index("work:syosetu:n1234ab")
    dlg.glossary_combo.setCurrentIndex(i)
    assert dlg.current_glossary == "work:syosetu:n1234ab"
    dlg.rows[0][2].setText("용사님")
    dlg.save_all()
    assert store["dictionary"]["work:syosetu:n1234ab"] == {"勇者": "용사님"}


def test_settings_panel_shows_display_name(store, tmp_path, monkeypatch):
    a = _txt(tmp_path, "Foo _ 1~15.txt", "Foo")
    gk.record_download(a, "https://ncode.syosetu.com/n1234ab/", "Foo 작품")
    d = _dialog(monkeypatch)
    d.file_panel.set_files([a])
    lbl = d.settings_panel.dictionary_rows["work:syosetu:n1234ab"]
    assert lbl.text().startswith("Foo 작품") and "work:" not in lbl.text()


def test_data_clean_keeps_new_keys():
    import system.data_clean as dc
    from system.config import DATA_FILE_DICT
    data = {"dictionary_titles": {"work:a:1": "A"}, "dictionary_aliases": {"A": "work:a:1"},
            "download_work_ids": {"a _ 1~2.txt": "work:a:1"}}
    out = dc.data_clean(data)[DATA_FILE_DICT]
    for k, v in data.items():
        assert out[k] == v

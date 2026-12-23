import copy
import string

import pytest

from smart_overlay.config import (
    DEFAULTS, SCHEMA, ConfigStore, active_preset, find_preset, is_preset_id, load_config, new_preset, restart_needed,
    save_config, validate, visible_presets,
)
from smart_overlay.context_files import ContextFile
from smart_overlay.llm import LECTURE_RULES, MATH_RULE, ContextPack, build_instructions
from smart_overlay.i18n import MESSAGES, T, set_language


@pytest.fixture(autouse=True)
def russian():
    set_language("ru")
    yield
    set_language("ru")


def test_defaults_round_trip(tmp_path):
    path = tmp_path / "config.toml"
    save_config(DEFAULTS, path)
    assert load_config(path) == DEFAULTS
    assert "# answer = …" in path.read_text(encoding="utf-8")  # стандартный промпт не сохраняется


def test_tricky_strings_and_presets_round_trip(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["prompts"]["answer"] = 'Кавычки " и """ тройные,\nобратный слэш \\ и C:\\path\\n, конец "'
    cfg["gemini"]["api_key"] = 'ab"c\\d'
    cfg["presets"]["items"] = [
        {**new_preset("Созвон"), "context": 'Проект "X"\nстек: Python', "subject_id": "s-1", "group_name": "КН-21",
         "files": [{"id": "ab12", "name": 'конспект "1".pdf', "mime": "application/pdf", "size": 1234, "tokens": 0}]},
        new_preset("Лекція"),
        new_preset("Спрятан", hidden=True),
        # ключи, которых эта версия не знает, тоже не теряются
        new_preset("Новое", color="red", extra={"список": [1, 2.5, True, "две\nстроки"], "пусто": ""}),
    ]
    cfg["presets"]["active"] = cfg["presets"]["items"][0]["id"]
    path = tmp_path / "config.toml"
    save_config(cfg, path)
    assert load_config(path) == cfg


def test_old_whisper_language_is_migrated(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[whisper]\nlanguage = "uk"\nbeam_size = 2\n', encoding="utf-8")
    cfg = load_config(path)
    assert cfg["language"]["speech"] == "uk"
    assert "language" not in cfg["whisper"]
    assert cfg["whisper"]["beam_size"] == 2


def test_old_answer_window_size_moves_to_answer_windows(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[overlay]\nwidth = 985\nheight = 176\nmax_height_ratio = 0.95\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg["answers"]["width"] == 985  # ширина старой строки состояния была шириной окон ответов
    assert cfg["answers"]["height"] == 176 and cfg["answers"]["max_height_ratio"] == 0.95
    assert not {"width", "height", "max_height_ratio"} & cfg["overlay"].keys()


def test_simple_look_settings_are_dropped(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[overlay]\nwidth = 700\nheight = 0\nshow_transcript = false\n\n'
                    '[answers]\nengine = "qt"\nwidth = 0\n', encoding="utf-8")
    cfg = load_config(path)
    assert "engine" not in cfg["answers"] and "show_transcript" not in cfg["overlay"]
    assert cfg["answers"]["width"] == 700
    path.write_text("[answers]\nwidth = 0\n", encoding="utf-8")
    assert load_config(path)["answers"]["width"] == 520  # 0 значило «как у строки состояния», которой больше нет


def test_store_update_saves_and_switches_language(tmp_path):
    store = ConfigStore(tmp_path / "config.toml")
    old, new = store.update(lambda cfg: cfg["language"].__setitem__("interface", "uk"))
    assert old["language"]["interface"] == "ru" and new["language"]["interface"] == "uk"
    assert store.version == 1
    assert "Мова інтерфейсу" in (tmp_path / "config.toml").read_text(encoding="utf-8")  # комментарии на новом языке
    assert load_config(tmp_path / "config.toml") == new


def test_validate_keeps_secret_when_untouched():
    current = copy.deepcopy(DEFAULTS)
    current["gemini"]["api_key"] = "secret"
    cfg, errors = validate({"gemini": {"api_key": None, "answer_model": " gemini-x "}}, current)
    assert not errors
    assert cfg["gemini"]["api_key"] == "secret"
    assert cfg["gemini"]["answer_model"] == "gemini-x"


def test_validate_errors():
    values = {
        "audio": {"min_silence_ms": 10},
        "language": {"speech": "klingon"},
        "overlay": {"opacity": "abc"},
        "hotkeys": {"toggle": "ctrl+alt+a", "ask": "ctrl+alt+a", "clear": "ctrl+nope"},
    }
    _, errors = validate(values, DEFAULTS)
    assert set(errors) == {
        "audio.min_silence_ms", "language.speech", "overlay.opacity", "hotkeys.ask", "hotkeys.clear",
    }


def test_hotkey_conflict_with_unchanged_key_blames_changed_one():
    _, errors = validate({"hotkeys": {"toggle": "ctrl+alt+a"}}, DEFAULTS)  # ask = ctrl+alt+a по умолчанию
    assert set(errors) == {"hotkeys.toggle"}


def test_presets_validation():
    items = [{"name": " Созвон ", "context": " текст "}, {"name": "созвон", "context": ""}, {"name": "", "context": "x"}]
    cfg, errors = validate({"presets": {"items": items}}, DEFAULTS)
    assert set(errors) == {"presets.items.1.name", "presets.items.2.name"}
    first = cfg["presets"]["items"][0]
    assert first == {**new_preset("Созвон"), "context": "текст", "id": first["id"]} and is_preset_id(first["id"])

    files = [{"id": "abc1", "name": "a.pdf", "mime": "application/pdf", "size": 10, "tokens": 0},
             {"id": "../evil", "name": "b.txt", "mime": "text/plain", "size": 1, "tokens": 0},  # чужой путь не пропускаем
             {"id": "abc1", "name": "a.pdf", "mime": "application/pdf", "size": 10, "tokens": 0}]  # и повтор тоже
    cfg, errors = validate({"presets": {"items": [{"name": "А", "context": "", "files": files}]}}, DEFAULTS)
    assert not errors and cfg["presets"]["items"][0]["files"] == files[:1]

    _, errors = validate({"presets": {"active": "нет такого"}}, DEFAULTS)
    assert set(errors) == {"presets.active"}


OLD_CONFIG = """
[presets]
active = "Укр Мова"
[[presets.items]]
name = "Матан"
context = "границі"
[[presets.items]]
name = "Укр Мова"
context = "семінар"
files = [{ id = "ab12", name = "лекція.txt", mime = "text/plain", size = 10, tokens = 3 }]
[[schedule.lessons]]
name = "Українська"
start = "09:25"
end = "10:55"
link = ""
preset = "Укр Мова"
days = [0]
[[schedule.lessons]]
name = "Фізра"
start = "13:30"
end = "15:00"
link = ""
preset = "Давно удалён"
days = [0]
"""


def test_old_settings_get_preset_ids_once(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(OLD_CONFIG, encoding="utf-8")
    cfg = ConfigStore(path).get()
    maths, ukrainian = cfg["presets"]["items"]
    assert is_preset_id(maths["id"]) and is_preset_id(ukrainian["id"]) and maths["id"] != ukrainian["id"]
    assert ukrainian["context"] == "семінар" and ukrainian["files"][0]["id"] == "ab12"
    assert cfg["presets"]["active"] == ukrainian["id"] and active_preset(cfg) is ukrainian
    assert [lesson["preset"] for lesson in cfg["schedule"]["lessons"]] == [ukrainian["id"], "Давно удалён"]
    assert ConfigStore(path).get() == cfg  # id записаны в файл: при следующем запуске они те же


def test_copied_preset_in_the_file_gets_its_own_id(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    preset = new_preset("А")
    cfg["presets"].update(items=[preset, {**preset, "name": "Б"}], active=preset["id"])
    path = tmp_path / "config.toml"
    save_config(cfg, path)
    first, second = load_config(path)["presets"]["items"]
    assert first["id"] == preset["id"] != second["id"]


@pytest.fixture
def two_presets():
    cfg = copy.deepcopy(DEFAULTS)
    files = [{"id": "f1", "name": "a.txt", "mime": "text/plain", "size": 1, "tokens": 0},
             {"id": "f2", "name": "конспект.txt", "mime": "text/plain", "size": 2, "tokens": 0}]
    a = new_preset("А", context="тема", files=files, future="из новой версии")
    b = new_preset("Б", subject_id="s-2", group_name="КН-21")
    cfg["presets"].update(items=[a, b], active=a["id"])
    lesson = {"name": "Урок", "start": "09:00", "end": "10:00", "link": "", "days": [1]}
    cfg["schedule"]["lessons"] = [{**lesson, "preset": a["id"]}, {**lesson, "preset": b["id"]}]
    return cfg, a, b


def test_renaming_keeps_every_link(two_presets):
    current, a, b = two_presets
    cfg, errors = validate({"presets": {"items": [{"id": a["id"], "name": "А2"}]}}, current)
    assert not errors and cfg["presets"]["items"] == [{**a, "name": "А2"}, b]
    assert cfg["presets"]["active"] == a["id"] and cfg["schedule"] == current["schedule"]
    swapped = [{"id": a["id"], "name": "Б"}, {"id": b["id"], "name": "А"}]
    cfg, errors = validate({"presets": {"items": swapped}}, current)
    assert not errors and [p["name"] for p in cfg["presets"]["items"]] == ["Б", "А"]


def test_page_save_merges_with_what_the_app_added_meanwhile(two_presets):
    current, a, b = two_presets
    added = {"id": "f3", "name": "методичка.txt", "mime": "text/plain", "size": 3, "tokens": 0}
    # Страница открыта давно: она не знает ни о конспекте f2, ни о пресете Б — и ничего из этого не трогает
    change = {"id": a["id"], "context": "новая тема", "files": [a["files"][0], added], "files_remove": ["f1"],
              "subject_id": "чужой"}
    cfg, errors = validate({"presets": {"items": [change]}}, current)
    merged = cfg["presets"]["items"][0]
    assert not errors and cfg["presets"]["items"][1] == b
    assert merged["context"] == "новая тема" and merged["name"] == "А" and merged["future"] == "из новой версии"
    assert merged["subject_id"] == ""  # эти поля меняет только программа
    assert [f["id"] for f in merged["files"]] == ["f2", "f1", "f3"]  # f1 убрали и тут же добавили заново
    cfg, _ = validate({"presets": {"items": []}}, current)
    assert cfg["presets"] == current["presets"]  # пустой список — не удаление


def test_edit_of_a_removed_preset_does_not_bring_it_back(two_presets):
    current, a, _ = two_presets
    gone = new_preset("Удалён")["id"]
    cfg, errors = validate({"presets": {"items": [{"id": gone, "context": "правка"}]}}, current)
    assert not errors and cfg["presets"] == current["presets"]
    fresh = new_preset()["id"]
    cfg, errors = validate({"presets": {"items": [{"id": fresh, "name": "Новый", "context": ""}]}}, current)
    assert not errors and cfg["presets"]["items"][-1] == {**new_preset("Новый"), "id": fresh}
    _, errors = validate({"presets": {"items": [{"id": fresh, "name": "а", "context": ""}]}}, current)
    assert set(errors) == {f"presets.items.{fresh}.name"}  # имя занято пресетом, которого нет в запросе


def test_explicit_removal(two_presets):
    current, a, b = two_presets
    cfg, errors = validate({"presets": {"removed": [a["id"]]}}, current)
    assert not errors and cfg["presets"]["items"] == [b] and cfg["presets"]["active"] == ""
    assert [lesson["preset"] for lesson in cfg["schedule"]["lessons"]] == ["", b["id"]]
    # Предмет группы прячется, иначе синхронизация вернула бы его; название при этом свободно
    cfg, _ = validate({"presets": {"removed": [b["id"]]}}, current)
    assert cfg["presets"]["items"] == [a, {**b, "hidden": True}] and visible_presets(cfg) == [a]
    assert find_preset(cfg, b["id"]) is None
    _, errors = validate({"presets": {"items": [{"id": a["id"], "name": "Б"}]}}, cfg)
    assert not errors
    _, errors = validate({"presets": {"active": b["id"]}}, cfg)
    assert set(errors) == {"presets.active"}


def test_settings_page_save_keeps_attached_notes(tmp_path, two_presets):
    from smart_overlay.settings_server import SettingsServer

    current, a, b = two_presets
    store = ConfigStore(tmp_path / "config.toml")
    b["hidden"] = True
    store.update(lambda cfg: current)
    server = SettingsServer(store, None, lambda old, new: None, dict, *[lambda *args: None] * 3)
    try:
        assert [p["id"] for p in server.get_settings({})["values"]["presets"]["items"]] == [a["id"]]
        note = {"id": "f9", "name": "Конспект.txt", "mime": "text/plain", "size": 5, "tokens": 1}
        store.update(lambda cfg: cfg["presets"]["items"][0]["files"].append(note))  # урок закончился
        code, _ = server.save_settings({"values": {"presets": {"items": [{"id": a["id"], "name": "А2"}]}}})
        first, second = store.get()["presets"]["items"]
        assert code == 200 and first["name"] == "А2" and [f["id"] for f in first["files"]] == ["f1", "f2", "f9"]
        assert second["id"] == b["id"] and second["hidden"]
    finally:
        server._httpd.server_close()


def test_instructions_include_preset_and_answer_language():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["presets"] = {"active": "Созвон", "items": [{"id": "Созвон", "name": "Созвон", "context": "Проект Альфа на Go"}]}
    cfg["language"]["answer"] = "uk"
    answer, check = build_instructions(cfg)
    assert active_preset(cfg)["name"] == "Созвон"
    assert "Проект Альфа на Go" in answer and "Проект Альфа на Go" in check
    assert "украинский" in answer and "украинский" not in check

    cfg["presets"]["active"] = ""
    cfg["language"]["answer"] = "auto"
    answer, check = build_instructions(cfg)
    assert answer.startswith(f"{cfg['prompts']['answer']}\n{MATH_RULE}\n\n{LECTURE_RULES}") and "Созвон" not in answer + check

    pack = ContextPack(whole=[ContextFile("конспект.pdf", "application/pdf", b"")], searched=["лекция 1.txt"])
    cfg["detector"]["names"] = "Ростислав, Ростик"
    answer, check = build_instructions(cfg, pack)
    assert "«конспект.pdf»" in answer and "«лекция 1.txt»" in answer and "фрагменты" in answer
    assert "конспект" not in check and "«Ростислав», «Ростик»" in check


def test_restart_needed_only_for_recognition_settings():
    changed = copy.deepcopy(DEFAULTS)
    changed["overlay"]["font_size"] = 13
    changed["gemini"]["answer_model"] = "other"
    changed["claude"]["answer_model"] = "other"
    changed["ai"]["provider"] = "claude"
    changed["language"]["answer"] = "en"
    changed["presets"]["active"] = ""
    assert not restart_needed(DEFAULTS, changed)
    changed["language"]["speech"] = "uk"
    assert restart_needed(DEFAULTS, changed)


def _texts():
    for key, text in MESSAGES.items():
        yield key, text
    for section in SCHEMA:
        yield section.key, section.title
        if section.description:
            yield section.key, section.description
        for field in section.fields:
            yield f"{section.key}.{field.key}", field.label
            if field.help:
                yield f"{section.key}.{field.key}", field.help
            for value, label in field.options:
                if isinstance(label, T):
                    yield f"{section.key}.{field.key}.{value}", label


def test_every_text_is_translated_with_same_placeholders():
    def placeholders(text):
        return {name for _, name, _, _ in string.Formatter().parse(text) if name}

    for key, text in _texts():
        assert all(text), f"пустой перевод: {key}"
        assert placeholders(text.uk) == placeholders(text.ru) == placeholders(text.en), key


def test_config_with_bom_loads(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[overlay]\nfont_size = 13\n', encoding="utf-8-sig")
    assert load_config(path)["overlay"]["font_size"] == 13


def test_summary_saved_by_default_is_reset(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[lecture]\nsummary = true\n", encoding="utf-8")
    assert load_config(path)["lecture"]["ai_summary"] is False  # выжимка — только если включить

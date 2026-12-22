"""Модели ИИ: какая новее, что показать в настройках, когда заменять саму."""

import copy

import pytest

from smart_overlay import ai_models
from smart_overlay.config import DEFAULTS, load_config
from smart_overlay.usage import Usage

CLAUDE = ["claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2", "claude-haiku-5-5", "claude-opus-5-5",
          "claude-opus-4-5-20251101", "claude-haiku-4-5-20251001"]
GEMINI = ["gemini-3.8-flash", "gemini-3.9-flash-preview", "gemini-3.5-flash-lite", "gemini-4-neon", "gemini-2.5-pro"]


@pytest.mark.parametrize("old, new", [
    ("claude-opus-5-5", "claude-opus-5-6"),
    ("claude-opus-4-5-20251101", "claude-opus-5-6"),
    ("claude-3-5-sonnet-20241022", "claude-sonnet-5-6"),
    ("claude-haiku-5-5", "claude-haiku-5-5"),
    ("claude-opus-6", "claude-opus-6"),  # новее всего, что в списке, — назад не откатываем
    ("my-proxy-model", "my-proxy-model"),
    ("gemini-3.6-flash", "gemini-3.8-flash"),  # на preview с готовой модели не переходим
    ("gemini-3.1-pro-preview", "gemini-3.1-pro-preview"),
    ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite"),  # flash-lite — отдельное семейство
])
def test_newest_of_the_same_family(old, new):
    assert ai_models.newest(old, CLAUDE + GEMINI) == new


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(ai_models, "fetch", lambda name, key: [
        {"id": m, "name": m} for m in (CLAUDE if name == "claude" else GEMINI)])
    monkeypatch.setattr(ai_models, "resolve_api_key", lambda cfg, name: "key")
    return ai_models.ModelCatalog(None)


def old_config():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["claude"]["answer_model"] = "claude-opus-5-5"
    return cfg


def test_upgrade_only_when_new_model_answers(catalog, monkeypatch):
    cfg = old_config()
    monkeypatch.setattr(ai_models, "ping", lambda *args: "ок")
    upgrades = ai_models.check_upgrades(cfg, catalog)
    assert upgrades == [("claude", "answer_model", "claude-opus-5-5", "claude-opus-5-6")]
    assert ai_models.apply_upgrades(cfg, upgrades) == [("claude-opus-5-5", "claude-opus-5-6")]
    assert cfg["claude"]["answer_model"] == "claude-opus-5-6"
    assert ai_models.apply_upgrades(cfg, upgrades) == []

    def refuse(*args):
        raise RuntimeError("400")

    monkeypatch.setattr(ai_models, "ping", refuse)
    assert ai_models.check_upgrades(old_config(), catalog) == []


def test_upgrade_respects_the_user(catalog, monkeypatch):
    monkeypatch.setattr(ai_models, "ping", lambda *args: "ок")
    off = old_config()
    off["ai"]["auto_update_models"] = False
    assert ai_models.check_upgrades(off, catalog) == []
    fast = old_config()
    fast["claude"]["fast_mode"] = True  # у Opus 5.6 быстрого режима нет
    assert ai_models.check_upgrades(fast, catalog) == []


def test_options_newest_first_and_cached(catalog, tmp_path):
    assert [m["id"] for m in catalog.options("claude") if m["main"]] == list(ai_models.BUILTIN["claude"])  # без сети
    saved = ai_models.ModelCatalog(tmp_path / "ai_models.json")
    assert saved.refresh("claude", "key")
    options = ai_models.ModelCatalog(tmp_path / "ai_models.json").options("claude")
    assert [m["id"] for m in options if m["main"]] == list(ai_models.BUILTIN["claude"])
    assert options[-1]["id"] == "claude-haiku-4-5-20251001" or not options[-1]["main"]
    (tmp_path / "ai_models.json").write_text('{"claude": []}', encoding="utf-8")
    assert ai_models.ModelCatalog(tmp_path / "ai_models.json").ids("claude") == []


def test_unknown_claude_still_counts_towards_the_limit():
    assert Usage("claude", "claude-opus-5-6", output=1_000_000).cost == 20
    assert Usage("claude", "claude-opus-4-5-20251101", output=1_000_000).cost == 25
    assert Usage("claude", "claude-nova-9", output=1_000_000).cost == 50
    assert Usage("gemini", "gemini-3.8-flash", output=1_000_000).cost is None


def test_old_default_phrase_length_is_migrated_once(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[audio]\nmin_speech_ms = 400\n", encoding="utf-8")
    assert load_config(path)["audio"]["min_speech_ms"] == 250
    path.write_text("[ai]\nauto_update_models = true\n[audio]\nmin_speech_ms = 400\n", encoding="utf-8")
    assert load_config(path)["audio"]["min_speech_ms"] == 400  # выбрали сами

"""Что проверять не на каждой системе."""

import sys

import pytest

# Установщик, обновление и Планировщик есть только на Windows; остальное здесь опирается на CUDA как выбор по умолчанию
# (на Mac такого значения в настройках нет вовсе). Для Mac то же проверяет test_macos.py.
WINDOWS_ONLY = {
    "test_installer.py", "test_updater.py", "test_locked_libraries_cover_the_dependencies",
    "test_scheduler_starts_the_permanent_launcher", "test_token_is_encrypted_and_never_shown",
    "test_detection_failures_mean_unknown", "test_configured_pc_is_offered_only_when_something_is_wrong",
    "test_refit_that_confirms_the_current_model", "test_refit_stops_and_restarts_recognition",
    "test_configured_pc_is_only_told", "test_loading_walks_down_the_plan",
}


def pytest_collection_modifyitems(items):
    if sys.platform == "win32":
        return
    for item in items:
        if item.path.name in WINDOWS_ONLY or item.originalname in WINDOWS_ONLY:
            item.add_marker(pytest.mark.skip(reason="только для Windows"))

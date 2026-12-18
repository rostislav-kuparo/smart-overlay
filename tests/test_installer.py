"""Установщик: первая установка, обновление поверх, починка, удаление. Без ярлыков и реестра."""

import json
import sys
from pathlib import Path

import pytest

from test_updater import FakeGitHub

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / p) for p in ("release", "smart_overlay")]
import installer  # noqa: E402
import launcher  # noqa: E402 — те же файлы, но как в папке boot: без пакета
import updater  # noqa: E402

sys.path[:2] = []


@pytest.fixture
def releases(tmp_path, monkeypatch):
    """Папка с файлами релиза; release(версия) кладёт в неё новый."""
    boot = tmp_path / "setup" / "boot"
    boot.mkdir(parents=True)
    for name in ("launcher.py", "pythonw.exe"):
        (boot / name).write_text("x", encoding="utf-8")
    monkeypatch.setattr(installer, "BOOT", boot)
    monkeypatch.setattr(updater, "has_nvidia", lambda: False)
    folder = tmp_path / "files"
    folder.mkdir()
    github = FakeGitHub()
    github.close()

    def release(version: str) -> updater.FolderSource:
        body = github.release(version)
        for path, data in github.files.items():
            if f"/v{version}/" in path:
                (folder / path.rsplit("/", 1)[1]).write_bytes(data)
        (folder / "manifest.json").write_text(json.dumps(body), encoding="utf-8")
        return updater.FolderSource(folder)

    return release


def test_first_install_then_newer_one_over_it(tmp_path, releases):
    root = tmp_path / "Программа"
    assert installer.install(root, releases("1.0.0")) == "1.0.0"
    state = launcher.read_state(root)
    assert state["active"] == "1.0.0" and state["previous"] == "" and state["trial"]
    assert (root / "boot" / "launcher.py").is_file() and not list((root / "components").glob("cublas-*"))
    launcher.update_state(root, lambda s: s.update(trial=None, bad=["1.1.0"]))
    installer.install(root, releases("1.1.0"))  # человек ставит сам — можно и ту, что раньше не запустилась
    state = launcher.read_state(root)
    assert (state["active"], state["previous"], state["bad"]) == ("1.1.0", "1.0.0", [])
    assert installer.install(root, releases("1.0.0")) == "1.1.0"  # понижать нельзя
    assert launcher.read_state(root)["active"] == "1.1.0"


def test_same_version_repairs_damaged_files(tmp_path, releases):
    root = tmp_path / "Программа"
    installer.install(root, releases("1.0.0"))
    damaged = next((root / "components").glob("runtime-*")) / "pythonw.exe"
    good = damaged.read_bytes()
    damaged.write_bytes(b"")
    installer.install(root, releases("1.0.0"))
    assert damaged.read_bytes() == good


def test_foreign_folder_and_running_program_are_left_alone(tmp_path, releases):
    foreign = tmp_path / "Документы"
    foreign.mkdir()
    (foreign / "диплом.docx").write_bytes(b"1")
    source = releases("1.0.0")
    for action in (lambda: installer.install(foreign, source), lambda: installer.uninstall(foreign, False)):
        with pytest.raises(installer.SetupError):
            action()
    root = tmp_path / "Программа"
    installer.install(root, source)
    lock = launcher.FileLock(root / launcher.RUN_LOCK)
    assert lock.acquire()
    try:
        for action in (lambda: installer.install(root, source), lambda: installer.uninstall(root, False)):
            with pytest.raises(installer.SetupError):
                action()
    finally:
        lock.release()


def test_uninstall_removes_only_what_was_installed(tmp_path, releases):
    root = tmp_path / "Программа"
    installer.install(root, releases("1.0.0"))
    (root / "заметка.txt").write_text("моя", encoding="utf-8")
    installer.uninstall(root, integration=False)
    assert [p.name for p in root.iterdir()] == ["заметка.txt"]

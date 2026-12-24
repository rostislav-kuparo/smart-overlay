"""Установщик: первая установка, обновление поверх, починка, удаление. Без ярлыков и реестра."""

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_updater import FakeGitHub

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / p) for p in ("release", "smart_overlay")]
import build  # noqa: E402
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


def test_too_old_windows_is_told_so_before_anything_is_written(tmp_path, releases, monkeypatch):
    root = tmp_path / "Программа"
    source = releases("1.0.0")
    monkeypatch.setattr(installer.sys, "getwindowsversion", lambda: SimpleNamespace(build=17134))
    with pytest.raises(installer.SetupError, match="1809"):
        installer.install(root, source)
    assert not root.exists()
    monkeypatch.setattr(installer.sys, "getwindowsversion", lambda: SimpleNamespace(build=19045))  # Windows 10 22H2
    assert installer.install(root, source) == "1.0.0"


def test_setup_exe_passes_arguments_exit_code_and_cleans_up(tmp_path):
    """Настоящий exe, но вместо программы внутри — крошечная: печатает, что ей передали."""
    archive, exe, temp = tmp_path / "setup.zip", tmp_path / "Установщик Setup.exe", tmp_path / "temp"
    temp.mkdir()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.write(Path(os.environ["SystemRoot"]) / "System32" / "where.exe", "boot/python.exe")
        bundle.writestr("boot/installer.py", "")
    build.build_setup_exe(archive, exe)
    done = subprocess.run([exe, "a b\\"], env={**os.environ, "TEMP": str(temp), "TMP": str(temp)},
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    assert done.returncode == 2  # where.exe не понял ключей — код дошёл до нас
    assert not list(temp.iterdir())
    data = exe.read_bytes()
    assert b'level="asInvoker"' in data and b"8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a" in data

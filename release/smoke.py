"""Проверочный запуск собранной программы: установить из папки релиза в чистое место и дождаться, что она сама
подтвердит удачный запуск — тем же путём, что и у пользователя.

    python release/smoke.py ПАПКА\\files [--work ПАПКА] [--keep] [--integration]

--integration — ещё и ярлыки, запись в «Установленных приложениях» и удаление. Только для GitHub Actions: на своём ПК
это заменило бы ярлыки настоящей программы.

Настройки и конспекты этого ПК не затрагиваются: APPDATA и LOCALAPPDATA — временные. Звука и видеокарты для проверки
не нужно (--demo), поэтому распознавание речи здесь проверяется только загрузкой библиотек.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "smart_overlay"))
import launcher  # noqa: E402

IMPORTS = r"""
import re, sys
sys.path.insert(0, sys.argv[1])
import ctranslate2, faster_whisper, onnxruntime, av, soxr, pyaudiowpatch, mss, PIL.ImageGrab, numpy, hf_xet
import google.genai, anthropic, httpx, httpx2, certifi, tokenizers
from PySide6 import QtCore, QtGui, QtWidgets
app = QtWidgets.QApplication([])
from smart_overlay import app as program, tinyasr
tinyasr._library()
import ctypes
from ctypes import wintypes
handles = (wintypes.HMODULE * 2048)()
size = wintypes.DWORD()
ctypes.windll.psapi.EnumProcessModules(wintypes.HANDLE(-1), handles, ctypes.sizeof(handles), ctypes.byref(size))
name = ctypes.create_unicode_buffer(1024)
get_name = ctypes.windll.kernel32.GetModuleFileNameW
get_name.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
for handle in handles[:size.value // ctypes.sizeof(wintypes.HMODULE)]:
    get_name(handle, name, 1024)
    path = name.value.lower()
    if re.search(r"\\system32\\(msvcp|vcruntime|vcomp|concrt)\d+[^\\]*$", path):
        sys.exit("на чистой Windows этого файла не будет: " + path)
print("библиотеки загружаются")
"""


def run(command: list, **options) -> None:
    subprocess.run([str(x) for x in command], check=True, **options)


def smoke(files: Path, work: Path, integration: bool) -> None:
    root, setup, data = work / "Smart Overlay", work / "setup", work / "data"
    with zipfile.ZipFile(files / "SmartOverlay-Setup.zip") as bundle:
        bundle.extractall(setup)
    for name in ("Roaming", "Local"):
        (data / name).mkdir(parents=True)
    env = {**os.environ, "APPDATA": str(data / "Roaming"), "LOCALAPPDATA": str(data / "Local"),
           "HF_HOME": str(data / "hf")}
    started = time.monotonic()
    quiet = {"env": env, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
    run(["cmd.exe", "/d", "/c", setup / "Install Smart Overlay.cmd", "--help"], **quiet)  # из архива — хотя бы открылся
    run([files / "SmartOverlay-Setup.exe", "--root", root, "--from", files, "--no-start",
         *([] if integration else ["--no-integration"])], **quiet)
    if list(Path(tempfile.gettempdir()).glob("SmartOverlaySetup-*")):
        raise SystemExit("установщик не убрал за собой временную папку")
    version = launcher.read_state(root)["active"]
    print(f"установлено {version} за {time.monotonic() - started:.0f} с", flush=True)

    info = launcher.version_info(root, version)
    runtime = root / "components" / next(p["dir"] for p in info["components"] if p["name"] == "runtime")
    home = root / "versions" / version
    started = time.monotonic()
    run([runtime / "python.exe", "-X", "utf8", "-c", IMPORTS, home], env=env, cwd=work, timeout=180)
    print(f"  за {time.monotonic() - started:.0f} с")

    # Программа при запуске правит задание Планировщика. Windows ищет schtasks.exe сначала рядом с pythonw.exe,
    # поэтому подставная программа не даёт проверке тронуть настоящее задание на этом ПК.
    shutil.copy2(Path(os.environ["SystemRoot"]) / "System32" / "where.exe", runtime / "schtasks.exe")
    probe = subprocess.run([str(runtime / "python.exe"), "-c",
                            "import subprocess; print(subprocess.run(['schtasks.exe', '/?'], capture_output=True, "
                            "text=True, errors='replace').stdout)"], capture_output=True, text=True, errors="replace")
    if probe.returncode or probe.stdout.strip():  # настоящая печатает справку, подставная без своих ресурсов — ничего
        raise SystemExit("подмена schtasks.exe не сработала — дальше проверять небезопасно")

    settings = data / "Roaming" / "SmartOverlay"
    if settings.exists():  # по отсутствию config.toml программа узнаёт первый запуск
        raise SystemExit("установщик создал настройки — экран первого запуска не появится")
    check_first_run(root, env, settings)

    launcher.update_state(root, lambda s: s.update(trial={"version": version, "attempts": 0}))
    started = time.monotonic()
    boot = subprocess.Popen([str(root / "boot" / "pythonw.exe"), str(root / "boot" / "launcher.py"), "--demo"], env=env)
    try:
        while launcher.read_state(root)["trial"] is not None:
            if boot.poll() not in (None, 0) or time.monotonic() - started > 180:
                raise SystemExit("программа не подтвердила запуск")
            time.sleep(0.5)
        state = launcher.read_state(root)
        if state["failure"] or state["active"] != version or not launcher.is_running(root):
            raise SystemExit(f"запуск не удался: {state}")
        print(f"программа запустилась и подтвердила это за {time.monotonic() - started:.0f} с")
    finally:
        for log in (root / "launcher.log", settings / "smart_overlay.log"):
            if log.exists():
                print(f"--- {log.name}\n" + log.read_text(encoding="utf-8", errors="replace")[-3000:])
        stop(settings)
        if boot.poll() is None:
            subprocess.run(["taskkill.exe", "/PID", str(boot.pid), "/T", "/F"], capture_output=True)
    if integration:
        check_uninstall(root)


def stop(settings: Path) -> None:
    """Останавливает только программу, которую запустила эта проверка: её pid — в её же временной папке."""
    try:
        pid = json.loads((settings / "instance.json").read_text(encoding="utf-8"))["pid"]
        subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], capture_output=True)
        (settings / "instance.json").unlink()
    except (OSError, ValueError, KeyError):
        pass


def check_first_run(root: Path, env: dict, settings: Path) -> None:
    """Обычный первый запуск на новом ПК: экран подбора модели ждёт человека, и ничего ещё не скачивается."""
    boot = subprocess.Popen([str(root / "boot" / "pythonw.exe"), str(root / "boot" / "launcher.py")], env=env)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline, state = time.monotonic() + 120, None
    try:
        while state is None:
            if time.monotonic() > deadline:
                raise SystemExit("первый запуск: программа не ответила")
            time.sleep(0.5)
            try:
                info = json.loads((settings / "instance.json").read_text(encoding="utf-8"))
                request = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/setup",
                                                 headers={"X-Token": info["token"]})
                with opener.open(request, timeout=30) as response:
                    state = json.load(response)
            except (OSError, ValueError, KeyError):
                continue
        if not state["ok"] or not state["fresh"] or state["phase"] != "choose":
            raise SystemExit(f"первый запуск: нет экрана подбора модели: {state.get('phase')}")
        print("первый запуск: экран подбора модели;", "; ".join(x["value"] for x in state["hardware"]))
        while launcher.read_state(root)["trial"] is not None:
            if time.monotonic() > deadline:
                raise SystemExit("первый запуск не подтверждён")
            time.sleep(0.5)
    finally:
        stop(settings)
        if boot.poll() is None:
            subprocess.run(["taskkill.exe", "/PID", str(boot.pid), "/T", "/F"], capture_output=True)
    deadline = time.monotonic() + 15
    while launcher.is_running(root) and time.monotonic() < deadline:
        time.sleep(0.2)


def check_uninstall(root: Path) -> None:
    """Удаляет программу её же средствами и смотрит, что ничего не осталось."""
    import winreg

    links = [Path(line) for line in subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", "'Programs','Desktop'|%{[Environment]::GetFolderPath($_)}"],
        capture_output=True, text=True, check=True).stdout.splitlines()]
    links = [folder / "Smart Overlay.lnk" for folder in links]
    if not all(link.is_file() for link in links):
        raise SystemExit("ярлыки не создались")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\CurrentVersion\Uninstall\SmartOverlay") as key:
        command = winreg.QueryValueEx(key, "UninstallString")[0]
    time.sleep(2)  # программа только что остановлена
    subprocess.run(command, check=True)
    deadline = time.monotonic() + 60
    while root.exists() and time.monotonic() < deadline:
        time.sleep(1)
    if root.exists() or any(link.exists() for link in links):
        raise SystemExit("после удаления что-то осталось")
    print("ярлыки и удаление работают")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("files", type=Path)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--integration", action="store_true")
    args = parser.parse_args()
    print("Windows, сборка", sys.getwindowsversion().build, flush=True)
    work = args.work or Path(tempfile.mkdtemp(prefix="smart-overlay-"))
    work.mkdir(parents=True, exist_ok=True)
    try:
        smoke(args.files.resolve(), work.resolve(), args.integration)
    finally:
        if not args.keep:
            time.sleep(1)
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()

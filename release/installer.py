"""Установка, починка и удаление Smart Overlay на ПК, где нет ни Python, ни Node.js.

Запускает его SmartOverlay-Setup.exe или «Install Smart Overlay.cmd» своим маленьким Python из папки boot. Права администратора не нужны:
всё ставится в профиль пользователя. Скачивает те же части и с теми же проверками, что и обновление (updater.py).

    --root ПАПКА       куда ставить (обычно %LOCALAPPDATA%\\Programs\\SmartOverlay)
    --from ПАПКА       взять файлы релиза из папки, а не с GitHub: с флешки или для проверки сборки
    --no-integration   без ярлыков и записи в «Установленных приложениях»
    --no-start         не запускать после установки
    --uninstall        удалить программу; настройки и конспекты остаются
"""

import argparse
import contextlib
import ctypes
import filecmp
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import launcher
import updater

NAME = "Smart Overlay"
TASK_NAME = "Smart Overlay — уроки"  # как в smart_overlay/autostart.py
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\SmartOverlay"
BOOT = Path(__file__).resolve().parent
NETWORK_TRIES = 20
MIN_BUILD = 17763  # Windows 10 1809: на более старых не работает Qt, а с ним и вся программа

# ru, uk, en
TEXTS = {
    "downloading": ("Скачиваю", "Завантажую", "Downloading"),
    "unpacking": ("Распаковываю…", "Розпаковую…", "Unpacking…"),
    "done": ("Готово. Программа — в меню «Пуск» и на рабочем столе.",
             "Готово. Програма — у меню «Пуск» і на робочому столі.",
             "Done. The app is in the Start menu and on the desktop."),
    "running": ("Программа сейчас работает. Закройте её (значок в трее → «Выход») и запустите установку ещё раз.",
                "Програма зараз працює. Закрийте її (значок у треї → «Вихід») і запустіть встановлення ще раз.",
                "The app is running. Quit it from the tray icon and start the setup again."),
    "offline": ("Связь прервалась — пробую ещё раз…", "Зв'язок перервався — пробую ще раз…",
                "Connection lost, retrying…"),
    "failed": ("Не получилось", "Не вдалося", "Failed"),
    "disk": ("Мало места на диске.", "Мало місця на диску.", "Not enough disk space."),
    "none": ("Релизов программы пока нет.", "Релізів програми поки немає.", "There are no releases yet."),
    "removed": ("Программа удалена. Настройки остались в %APPDATA%\\SmartOverlay.",
                "Програму видалено. Налаштування залишилися в %APPDATA%\\SmartOverlay.",
                "The app is removed. Your settings are still in %APPDATA%\\SmartOverlay."),
    "old_windows": ("Нужна Windows 10 версии 1809 или новее. Обновите Windows: Параметры → Обновление и безопасность.",
                    "Потрібна Windows 10 версії 1809 або новіша. Оновіть Windows: Параметри → Оновлення та захист.",
                    "Windows 10 version 1809 or later is required. Update Windows: Settings → Update & Security."),
    "foreign": ("В этой папке что-то другое, не трогаю её", "У цій теці щось інше, не чіпаю її",
                "This folder holds something else, leaving it alone"),
}


def text(key: str) -> str:
    language = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF
    return TEXTS[key][{0x19: 0, 0x22: 1}.get(language, 2)]


class SetupError(Exception):
    pass


# ---------- установка ----------

def _copy_boot(root: Path) -> None:
    """Загрузчик с маленьким Python. Занятый файл (задание Планировщика как раз ждёт) с тем же содержимым не помеха."""
    for source in BOOT.rglob("*"):
        if "__pycache__" in source.parts or source.is_dir():
            continue
        target = root / "boot" / source.relative_to(BOOT)
        if target.is_file() and filecmp.cmp(source, target, shallow=False):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".new")
        shutil.copyfile(source, tmp)
        os.replace(tmp, target)


def _stage(root: Path, manifest: dict, source) -> None:
    shown = -1

    def progress(done: int, total: int) -> None:
        nonlocal shown
        percent = done * 100 // total
        if percent != shown:
            shown = percent
            end = "\n" if done == total else ""
            print(f"\r{text('downloading')}: {done / 1e6:.0f} / {total / 1e6:.0f} MB ({percent}%)   ", end=end,
                  flush=True)

    for attempt in range(NETWORK_TRIES):
        try:
            updater.stage(root, manifest, source, updater.has_nvidia(), progress)
            return
        except updater.UpdateError as e:
            if e.code != "offline" or attempt == NETWORK_TRIES - 1:
                raise
            print("\n" + text("offline"), flush=True)
            time.sleep(10)


def install(root: Path, source) -> str:
    """Ставит последнюю версию. Запущенная на уже установленной программе — чинит её. Возвращает версию."""
    if sys.getwindowsversion().build < MIN_BUILD:
        raise SetupError(text("old_windows"))
    if root.exists() and any(root.iterdir()) and not (root / "boot").is_dir():
        raise SetupError(f"{text('foreign')}: {root}")
    root.mkdir(parents=True, exist_ok=True)
    if launcher.is_running(root):
        raise SetupError(text("running"))
    lock = launcher.FileLock(root / updater.INSTALL_LOCK)
    if not lock.acquire(timeout=5):
        raise SetupError(text("running"))
    try:
        manifest = updater.parse_manifest(source.manifest())
        if manifest["launcher"] > launcher.PROTOCOL:
            raise SetupError("SmartOverlay-Setup.zip: old")
        version = manifest["version"]
        _copy_boot(root)
        state = launcher.read_state(root)
        if state["active"] and launcher.parse_version(state["active"]) > launcher.parse_version(version):
            return state["active"]  # понижать версию нельзя и установщику
        if state["active"] == version:  # починка: какой файл испорчен, неизвестно — раскладываем всё заново
            updater._remove(root / "versions" / version)
            for part in manifest["components"]:
                if part["name"] != "app":
                    updater._remove(root / "components" / part["dir"])
        _stage(root, manifest, source)

        def change(s: dict) -> None:
            old = s["active"] if s["active"] != version and launcher.version_info(root, s["active"]) else ""
            s.update(active=version, previous=old, pending="", failure=None,
                     trial={"version": version, "attempts": 0}, bad=[v for v in s["bad"] if v != version])

        launcher.update_state(root, change)
        return version
    finally:
        lock.release()


# ---------- ярлыки и «Установленные приложения» ----------

def _powershell(script: str, **values: str) -> str:
    """Значения — через окружение: в путях бывают кавычки и кириллица."""
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[Text.Encoding]::UTF8;$ErrorActionPreference='Stop';" + script],
        env={**os.environ, **{f"SO_{k.upper()}": v for k, v in values.items()}}, capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
    if done.returncode:
        raise SetupError(done.stderr.strip()[:300])
    return done.stdout


LINKS = "$s=New-Object -ComObject WScript.Shell;foreach($d in 'Programs','Desktop'){" \
        "$p=Join-Path ([Environment]::GetFolderPath($d)) 'Smart Overlay.lnk';"


def integrate(root: Path, version: str) -> None:
    import winreg

    boot = root / "boot"
    _powershell(LINKS + "$l=$s.CreateShortcut($p);$l.TargetPath=$env:SO_EXE;$l.Arguments=$env:SO_ARGS;"
                        "$l.WorkingDirectory=$env:SO_ROOT;$l.IconLocation=$env:SO_ICON;$l.Save()}",
                exe=str(boot / "pythonw.exe"), args=f'"{boot / "launcher.py"}"', root=str(root),
                icon=str(boot / "icon.ico"))
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
        for name, value in {
            "DisplayName": NAME, "DisplayVersion": version, "Publisher": "Smart Overlay",
            "DisplayIcon": str(boot / "icon.ico"), "InstallLocation": str(root),
            "UninstallString": f'"{boot / "python.exe"}" -X utf8 "{boot / "installer.py"}" --uninstall',
        }.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)


def separate(root: Path) -> None:
    """Убирает ярлыки и задание Планировщика — только те, что ведут в эту папку."""
    import winreg

    with contextlib.suppress(SetupError):
        _powershell(LINKS + "if(Test-Path -LiteralPath $p){$l=$s.CreateShortcut($p);"
                            "if($l.TargetPath -and $l.TargetPath.StartsWith($env:SO_ROOT+'\\',"
                            "[StringComparison]::OrdinalIgnoreCase)){Remove-Item -LiteralPath $p}}}", root=str(root))
    with contextlib.suppress(SetupError):
        _powershell("$t=Get-ScheduledTask -TaskName $env:SO_TASK -ErrorAction SilentlyContinue;"
                    "if($t -and ($t.Actions|Where-Object{$_.Execute.Trim('\"').StartsWith($env:SO_ROOT+'\\',"
                    "[StringComparison]::OrdinalIgnoreCase)})){Unregister-ScheduledTask -TaskName $env:SO_TASK "
                    "-Confirm:$false}", root=str(root), task=TASK_NAME)
    with contextlib.suppress(OSError):
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)


# ---------- удаление ----------

OURS = ("versions", "components", "downloads", "boot")
OUR_FILES = (launcher.STATE_NAME, launcher.RUN_LOCK, launcher.LAUNCH_LOCK, launcher.STATE_LOCK, updater.INSTALL_LOCK,
             updater.CHECK_NAME, "launcher.log", "launcher.old.log", launcher.STATE_NAME + ".tmp",
             updater.CHECK_NAME + ".tmp")


def uninstall(root: Path, integration: bool = True) -> None:
    if not (root / launcher.STATE_NAME).is_file() or not (root / "boot" / "launcher.py").is_file():
        raise SetupError(f"{text('foreign')}: {root}")
    if launcher.is_running(root):
        raise SetupError(text("running"))
    if integration:
        separate(root)
    for name in OURS:
        if name != "boot" or BOOT != root / "boot":
            shutil.rmtree(root / name, ignore_errors=True)
    for name in OUR_FILES:
        with contextlib.suppress(OSError):
            (root / name).unlink()
    if BOOT == root / "boot":  # себя удалить нельзя — доделает cmd, когда мы выйдем; чужие файлы в папке не тронет
        subprocess.Popen(
            'cmd.exe /d /c "ping -n 4 127.0.0.1 >nul & rmdir /s /q "%SO_BOOT%" & rmdir "%SO_ROOT%""',
            env={**os.environ, "SO_BOOT": str(BOOT), "SO_ROOT": str(root)}, cwd=os.environ["SystemRoot"],
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        with contextlib.suppress(OSError):
            root.rmdir()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    parser.add_argument("--from", dest="folder", type=Path)
    parser.add_argument("--no-integration", action="store_true")
    parser.add_argument("--no-start", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    here = BOOT.parent if (BOOT.parent / launcher.STATE_NAME).is_file() else None  # запущены из установленной папки
    root = (args.root or here or Path(os.environ["LOCALAPPDATA"]) / "Programs" / "SmartOverlay").resolve()
    try:
        if args.uninstall:
            uninstall(root, not args.no_integration)
            print(text("removed"))
            return 0
        version = install(root, updater.FolderSource(args.folder) if args.folder else updater.GitHubSource())
        if not args.no_integration:
            integrate(root, version)
        print(text("done"))
        if not args.no_start:
            subprocess.Popen([str(root / "boot" / "pythonw.exe"), str(root / "boot" / "launcher.py")], cwd=root)
        return 0
    except updater.UpdateError as e:
        print(f"\n{text(e.code) if e.code in TEXTS else text('failed')} [{e.code}] {e}")
    except (SetupError, launcher.LaunchError, OSError) as e:
        print(f"\n{text('failed')}: {e}")
    return 1


if __name__ == "__main__":
    sys.exit(main())

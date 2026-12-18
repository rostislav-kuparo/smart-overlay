"""Запускающая часть установленной программы: какую версию запустить, переключение на новую, откат.

Этот файл живёт в двух местах: в пакете (отсюда им пользуется updater.py) и отдельно, в папке `boot` установленной
программы рядом со своим Python, — его запускают ярлык и Планировщик Windows. Путь к `boot` не меняется никогда,
поэтому ярлык и задание работают после любого обновления. Только стандартная библиотека и никаких импортов из пакета.

Папка программы:
    boot/                     свой Python и этот файл; обновление их не трогает
    versions/<версия>/        код программы и version.json (какие части ей нужны)
    components/<часть>-<хэш>/ большие части: Python с библиотеками, Electron, cuBLAS; общие для версий
    downloads/                недокачанное
    state.json                что запускать; меняется только целиком, одной заменой файла
    run.lock                  занят, пока программа работает (держит release/run.py)

Переключение версии — одна запись state.json. Новая версия сначала на испытании (trial): пока она сама не подтвердила
запуск (updater.confirm), загрузчик следит за ней и при сбое возвращает прежнюю.
"""

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger("launcher")

PROTOCOL = 1  # растёт, если новой версии программы нужен новый загрузчик; такая версия сама не ставится
STATE_NAME, RUN_LOCK, LAUNCH_LOCK, STATE_LOCK = "state.json", "run.lock", "launch.lock", "state.lock"
VERSION_FILE = "version.json"
VERSION_RE = re.compile(r"(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})")
DIR_RE = re.compile(r"[a-z0-9]+-[0-9a-f]{12}")

TRIAL_TIMEOUT_S = 240  # первый запуск после обновления: Defender проверяет тысячи новых файлов
TRIAL_ATTEMPTS = 3  # столько запусков без подтверждения (ПК выключили, программу сразу закрыли) — и откат
EXIT_WAIT_S = 150  # программа при выходе до минуты дораспознаёт урок
LOCK_WAIT_S = 30  # столько запущенная программа может не успевать занять run.lock
LESSON_MARGIN = timedelta(minutes=30)

NEW_STATE = {
    "schema": 1,
    "active": "",      # эту версию запускать
    "previous": "",    # к этой вернуться
    "trial": None,     # {"version", "attempts"} — active ещё не подтвердила запуск
    "pending": "",     # скачана и проверена, поставится при следующем запуске
    "bad": [],         # не запустились: сами больше не ставятся
    "failure": None,   # {"version", "reason", "at"} — последний откат, чтобы программа о нём рассказала
    "lessons": [],     # [{"days", "start", "end"}] — рядом с уроками версию не меняем
}


class LaunchError(Exception):
    pass


def parse_version(text: str) -> tuple[int, int, int]:
    match = VERSION_RE.fullmatch(text) if isinstance(text, str) else None
    if not match:
        raise ValueError(f"не версия: {text!r}")
    return int(match[1]), int(match[2]), int(match[3])


# ---------- файлы: любая запись переживает выключение ПК ----------

def write_atomic(path: Path, data: bytes) -> None:
    """Либо старое содержимое, либо новое целиком."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # антивирус или поиск Windows на миг открыли файл
            if attempt == 19:
                raise
            time.sleep(0.05)


class FileLock:
    """Блокировка на файле. Windows снимает её сама, если процесс умер, — «забытых» блокировок не бывает."""

    def __init__(self, path: Path):
        self._path = path
        self._file = None

    def acquire(self, timeout: float = 0) -> bool:
        import msvcrt

        deadline = time.monotonic() + timeout
        file = open(self._path, "a+b")
        while True:
            try:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                self._file = file
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    file.close()
                    return False
                time.sleep(0.05)

    def release(self) -> None:
        if self._file is not None:
            import msvcrt

            self._file.seek(0)
            msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            self._file.close()
            self._file = None


def is_running(root: Path) -> bool:
    lock = FileLock(root / RUN_LOCK)
    if lock.acquire():
        lock.release()
        return False
    return True


# ---------- состояние ----------

def version_info(root: Path, version: str) -> dict | None:
    """version.json, если версия на месте целиком: и код, и все обязательные части."""
    try:
        parse_version(version)
        info = json.loads((root / "versions" / version / VERSION_FILE).read_text(encoding="utf-8"))
        if info["version"] != version:
            return None
        for part in info["components"]:
            if not DIR_RE.fullmatch(part["dir"]):
                return None
            if not part.get("when") and not (root / "components" / part["dir"]).is_dir():
                return None
        return info
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _rebuilt_state(root: Path) -> dict:
    """state.json пропал или испорчен: берём самую новую версию из целых."""
    versions = root / "versions"
    names = [p.name for p in versions.iterdir() if version_info(root, p.name)] if versions.is_dir() else []
    names.sort(key=parse_version)
    state = {**NEW_STATE, "active": names[-1] if names else "", "previous": names[-2] if len(names) > 1 else ""}
    if state["previous"]:  # подтверждала ли запуск самая новая, уже не узнать
        state["trial"] = {"version": state["active"], "attempts": 0}
    return state


def read_state(root: Path) -> dict:
    for attempt in range(40):
        try:
            data = (root / STATE_NAME).read_bytes()
            break
        except FileNotFoundError:
            return _rebuilt_state(root)
        except OSError as e:  # файл как раз заменяют или его держит антивирус: это не повод считать его испорченным
            if attempt == 39:
                raise LaunchError(f"state.json не читается: {e}") from e
            time.sleep(0.05)
    try:
        raw = json.loads(data.decode("utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("active"), str):
            raise ValueError("не состояние")
    except ValueError as e:
        log.warning("state.json испорчен (%s) — восстанавливаю по папкам", e)
        return _rebuilt_state(root)
    state = {**NEW_STATE, **raw}
    if not isinstance(state["bad"], list):
        state["bad"] = []
    if not isinstance(state["lessons"], list):
        state["lessons"] = []
    trial = state["trial"]
    if not (isinstance(trial, dict) and trial.get("version") == state["active"]
            and isinstance(trial.get("attempts"), int)):
        state["trial"] = None
    return state


def update_state(root: Path, change: Callable[[dict], None]) -> dict:
    """Единственный способ менять state.json: и программа, и загрузчик делают это под одной блокировкой."""
    lock = FileLock(root / STATE_LOCK)
    if not lock.acquire(timeout=10):
        raise LaunchError("state.json занят")
    try:
        state = read_state(root)
        before = json.dumps(state, sort_keys=True)
        change(state)
        if json.dumps(state, sort_keys=True) != before or not (root / STATE_NAME).exists():
            write_atomic(root / STATE_NAME, json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8"))
        return state
    finally:
        lock.release()


def lesson_near(lessons: list, now: datetime, margin: timedelta = LESSON_MARGIN) -> bool:
    """Идёт урок или до него меньше margin. lessons — [{"days": [0..6], "start": "ЧЧ:ММ", "end": "ЧЧ:ММ"}]."""
    for lesson in lessons:
        try:
            start = datetime.strptime(lesson["start"], "%H:%M").time()
            end = datetime.strptime(lesson["end"], "%H:%M").time()
            for offset in (0, 1):  # урок сразу после полуночи
                day = now.date() + timedelta(days=offset)
                if day.weekday() in lesson["days"] and (
                        datetime.combine(day, start) - margin <= now < datetime.combine(day, end)):
                    return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


# ---------- запуск ----------

def command(root: Path, version: str, args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Чем запустить версию: команда и переменные окружения."""
    info = version_info(root, version)
    if info is None:
        raise LaunchError(f"версия {version} повреждена или не установлена")
    parts = {part["name"]: root / "components" / part["dir"] for part in info["components"]}
    python = parts["runtime"] / "pythonw.exe"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    return [str(python), str(root / "versions" / version / "run.py"), *args], env


def _start(root: Path, version: str, args: list[str]) -> subprocess.Popen:
    cmd, env = command(root, version, args)
    log.info("Запускаю %s", version)
    return subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def _kill(process: subprocess.Popen) -> None:
    """Вместе с Electron: иначе его окна остались бы на экране."""
    subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(10)


def switch(root: Path) -> dict:
    """Скачанная версия становится основной — одной записью, сразу вместе с «на испытании» и «куда вернуться»."""
    def change(state: dict) -> None:
        new, old = state["pending"], state["active"]
        state["pending"] = ""
        if (not new or new in state["bad"] or version_info(root, new) is None
                or old and parse_version(new) <= parse_version(old)):
            return
        log.info("Переключаю %s → %s", old or "—", new)
        state.update(active=new, previous=old, trial={"version": new, "attempts": 0})

    return update_state(root, change)


def roll_back(root: Path, version: str, reason: str) -> dict | None:
    """Возвращает прежнюю версию, а эту больше не ставит. Возвращаться некуда — остаёмся на ней.
    None — версия в последний миг успела подтвердить запуск, откатывать нечего."""
    confirmed = False

    def change(state: dict) -> None:
        nonlocal confirmed
        if state["active"] != version or state["trial"] is None:
            confirmed = True
            return
        state["trial"] = None
        state["failure"] = {"version": version, "reason": reason,
                            "at": datetime.now().isoformat(timespec="seconds")}
        if state["previous"] and version_info(root, state["previous"]):
            log.warning("Версия %s: %s — возвращаю %s", version, reason, state["previous"])
            state.update(active=state["previous"], previous="", bad=[*state["bad"], version][-20:])
        else:
            log.warning("Версия %s: %s, а прежней нет", version, reason)

    state = update_state(root, change)
    return None if confirmed else state


def _watch_trial(root: Path, version: str, process: subprocess.Popen, timeout: float) -> str:
    """Ждёт подтверждения. Возвращает причину отката или пусто. Сон ПК во время ожидания не считается."""
    waited, last = 0.0, time.monotonic()
    while True:
        try:
            code = process.wait(0.25)
        except subprocess.TimeoutExpired:
            code = None
        state = read_state(root)
        if state["active"] != version or state["trial"] is None:
            return ""
        if code is not None:
            return "" if code == 0 else f"exit {code}"  # закрыли сами — попробуем ещё раз при следующем запуске
        now = time.monotonic()
        waited, last = waited + min(now - last, 2), now
        if waited >= timeout:
            return "timeout"


def launch(root: Path, args: list[str], wait_exit: bool = False, now: datetime | None = None,
           timeout: float = TRIAL_TIMEOUT_S, start: Callable = _start) -> subprocess.Popen | None:
    """Запускает программу; перед этим, если можно, ставит скачанную версию. Возвращает процесс программы.

    wait_exit — перезапуск по кнопке «Обновить»: сначала дождаться, пока прежняя программа закроется.
    """
    gate = FileLock(root / LAUNCH_LOCK)
    if wait_exit:
        deadline = time.monotonic() + EXIT_WAIT_S
        while is_running(root):
            if time.monotonic() > deadline:
                log.warning("Программа так и не закрылась — обновление подождёт следующего запуска")
                return None
            time.sleep(0.2)
    while not gate.acquire(timeout=0.5):
        if is_running(root):  # другой загрузчик уже запустил программу и ждёт подтверждения
            return start(root, read_state(root)["active"], args)
    try:
        state = read_state(root)
        if is_running(root):
            return start(root, state["active"], args)  # второй запуск: программа сама откроет настройки
        if (state["pending"] and "--background" not in args  # к уроку запускаем то, что точно работает
                and not lesson_near(state["lessons"], now or datetime.now())):
            state = switch(root)
        for _ in range(2):  # второй раз — после отката
            version, trial = state["active"], state["trial"]
            if trial is not None and trial["attempts"] >= TRIAL_ATTEMPTS:
                state = roll_back(root, version, "not confirmed") or read_state(root)
                version, trial = state["active"], state["trial"]
            if trial is None and version_info(root, version) is None:
                if not state["previous"]:
                    raise LaunchError(f"версия {version or '—'} повреждена")
                state = update_state(root, lambda s: s.update(active=s["previous"], previous=""))
                version = state["active"]
            if trial is None:
                process = start(root, version, args)
                deadline = time.monotonic() + LOCK_WAIT_S
                while process.poll() is None and not is_running(root) and time.monotonic() < deadline:
                    time.sleep(0.05)  # иначе второй щелчок по ярлыку запустил бы вторую программу
                return process

            def count(s: dict) -> None:
                if s["trial"] is not None:
                    s["trial"]["attempts"] += 1

            update_state(root, count)  # до запуска: если ПК сейчас выключат, попытка уже посчитана
            process = None
            try:
                process = start(root, version, args)
            except (OSError, LaunchError) as e:
                reason = f"start: {e}"
            else:
                reason = _watch_trial(root, version, process, timeout)
                if not reason:
                    return process
            state = roll_back(root, version, reason)
            if state is None:
                return process
            if process is not None and process.poll() is None:
                _kill(process)
            if state["active"] == version:  # вернуться некуда
                raise LaunchError(f"версия {version} не запустилась: {reason}")
        raise LaunchError("не запустилась ни новая версия, ни прежняя")
    finally:
        gate.release()


# ---------- точка входа для ярлыка и Планировщика ----------

def _setup_log(root: Path) -> None:
    path = root / "launcher.log"
    with contextlib.suppress(OSError):
        if path.stat().st_size > 200_000:
            os.replace(path, path.with_suffix(".old.log"))
    logging.basicConfig(filename=path, level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)-7s %(message)s")


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = root or Path(__file__).resolve().parent.parent
    wait_exit = "--wait-exit" in args
    args = [a for a in args if a != "--wait-exit"]
    with contextlib.suppress(OSError):
        _setup_log(root)
    try:
        process = launch(root, args, wait_exit)
        if process is not None and "--background" in args:
            process.wait()  # задание Планировщика «выполняется», пока работает программа, — как и раньше
        return 0
    except Exception as e:
        log.exception("Запуск не удался")
        if "--background" not in args:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None, f"Не удалось запустить Smart Overlay: {e}\n\nСкачайте установщик и запустите его ещё раз — "
                      f"настройки и конспекты сохранятся.\nЖурнал: {root / 'launcher.log'}", "Smart Overlay", 0x10)
        return 1


if __name__ == "__main__":
    sys.exit(main())

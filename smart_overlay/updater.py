"""Обновление программы из релизов GitHub: проверить, скачать в фоне, сверить, подготовить к следующему запуску.

Здесь нет Qt и нет решений «когда можно»: их принимает программа через busy(). Переключает версию и откатывает её
launcher.py — когда программа не работает. Только стандартная библиотека: этим же кодом пользуется установщик
(release/installer.py), у которого ещё нет ни одной зависимости.

Обновляется только папка, созданная установщиком (managed_root). Папка с git и установка через install.bat узнают
о новой версии, но не меняются никогда.
"""

import contextlib
import ctypes
import hashlib
import http.client
import json
import logging
import os
import random
import re
import shutil
import ssl
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

try:
    from . import launcher
except ImportError:  # в папке boot файлы лежат рядом, без пакета
    import launcher

log = logging.getLogger(__name__)

REPO = "rostislav-kuparo/smart-overlay"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
MANIFEST = "manifest.json"
MANIFEST_LIMIT = 256 * 1024
FILE_LIMIT = 2 * 1024**3  # предел GitHub на файл релиза
UNPACKED_LIMIT = 6 * 1024**3
REQUIRED = ("app", "runtime", "electron")
INSTALL_LOCK, CHECK_NAME = "install.lock", "check.json"

FIRST_CHECK_S = 60  # не мешать запуску программы
CHECK_S = 6 * 3600
CHECK_MIN_S = 1800  # программу перезапускают часто — проверять при каждом запуске незачем
RETRY_S = 900  # нет сети или сервер ответил ошибкой
TICK_S = 30
NETWORK_TIMEOUT_S = 30
CHUNK = 256 * 1024
DROPS_LIMIT = 5  # обрывов подряд без единого нового байта
DROP_WAIT_S = 2

NAME_RE = re.compile(r"[a-z][a-z0-9]{1,20}")
FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
RESERVED = {"con", "prn", "aux", "nul", *(f"{n}{i}" for n in ("com", "lpt") for i in range(10))}


class UpdateError(Exception):
    """code — для перевода в интерфейсе: offline, limit, server, manifest, hash, unpack, disk, launcher."""

    def __init__(self, code: str, text: str = "", retry_after: float = 0):
        super().__init__(text or code)
        self.code, self.retry_after = code, retry_after


class Paused(Exception):
    """Сейчас нельзя (идёт запись): скачанное останется, продолжим с этого места."""


# ---------- откуда качаем ----------

class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed: Callable[[str], bool]):
        self._allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self._allowed(newurl):
            raise UpdateError("server", f"перенаправление на чужой адрес: {urllib.parse.urlsplit(newurl).hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _tls() -> ssl.SSLContext:
    """Хранилище Windows плюс certifi: на свежей Windows нужного корневого сертификата в хранилище может ещё не быть."""
    context = ssl.create_default_context()
    bundle = Path(__file__).with_name("cacert.pem")
    if not bundle.is_file():
        try:
            import certifi

            bundle = Path(certifi.where())
        except ImportError:
            return context
    context.load_verify_locations(bundle)
    return context


class GitHubSource:
    """Файлы релизов одного репозитория. Адрес нельзя задать ни из манифеста, ни из настроек: в манифесте только
    тег и имя файла. Берём файлы обычными ссылками, а не через API: у API предел 60 запросов в час на IP-адрес,
    а у группы в одной сети он общий."""

    def __init__(self, base: str = f"https://github.com/{REPO}", cdn: str = ".githubusercontent.com",
                 allow_http: bool = False):
        self._base, self._cdn, self._schemes = base, cdn, ("https", "http") if allow_http else ("https",)
        self._opener: urllib.request.OpenerDirector | None = None

    def _allowed(self, url: str) -> bool:
        parts, base = urllib.parse.urlsplit(url), urllib.parse.urlsplit(self._base)
        if parts.scheme not in self._schemes or parts.username or ".." in parts.path:
            return False
        if parts.netloc == base.netloc:
            return parts.path.startswith(base.path + "/releases/")
        return (parts.hostname or "").endswith(self._cdn) and parts.port in (None, 443)

    def manifest(self) -> bytes:
        with self._open(f"{self._base}/releases/latest/download/{MANIFEST}") as response:
            data = response.read(MANIFEST_LIMIT + 1)
        if len(data) > MANIFEST_LIMIT:
            raise UpdateError("manifest", "манифест слишком большой")
        return data

    def open(self, part: dict, offset: int):
        """Поток файла с места offset. Возвращает (ответ, с какого места он на самом деле)."""
        response = self._open(f"{self._base}/releases/download/{part['tag']}/{part['file']}",
                              {"Range": f"bytes={offset}-"} if offset else {})
        if offset and response.status == 206 and response.headers.get("Content-Range", "").startswith(
                f"bytes {offset}-"):
            return response, offset
        if response.status != 200:
            response.close()
            raise UpdateError("server", f"неожиданный ответ {response.status}")
        return response, 0

    def _open(self, url: str, headers: dict | None = None):
        if self._opener is None:  # чтение сертификатов занимает до полсекунды — не при запуске программы
            self._opener = urllib.request.build_opener(
                _Redirects(self._allowed), urllib.request.HTTPSHandler(context=_tls()))
        request = urllib.request.Request(url, headers={"User-Agent": "SmartOverlay-Updater", **(headers or {})})
        try:
            return self._opener.open(request, timeout=NETWORK_TIMEOUT_S)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (403, 429):
                raise UpdateError("limit", f"HTTP {e.code}", _retry_after(e.headers)) from None
            raise UpdateError("none" if e.code == 404 else "server", f"HTTP {e.code}") from None
        except (OSError, http.client.HTTPException) as e:
            raise UpdateError("offline", str(e)) from None


class FolderSource:
    """Файлы релиза из папки (флешка, проверка сборки). Проверки те же, что и для скачанных."""

    def __init__(self, folder: Path):
        self._folder = folder

    def manifest(self) -> bytes:
        try:
            return (self._folder / MANIFEST).read_bytes()
        except OSError as e:
            raise UpdateError("none", str(e)) from None

    def open(self, part: dict, offset: int):
        try:
            file = open(self._folder / part["file"], "rb")
        except OSError as e:
            raise UpdateError("none", str(e)) from None
        file.seek(offset)
        return file, offset


def _retry_after(headers) -> float:
    """Когда сервер разрешил прийти снова, в секундах от сейчас."""
    try:
        if headers.get("Retry-After"):
            return min(max(float(headers["Retry-After"]), 60), 86400)
        if headers.get("X-RateLimit-Remaining") == "0":
            return min(max(float(headers["X-RateLimit-Reset"]) - time.time(), 60), 86400)
    except (TypeError, ValueError):
        pass
    return 3600


# ---------- манифест ----------

def parse_manifest(data: bytes) -> dict:
    """Проверенный манифест: только известные поля известного вида. Всё остальное в нём — не наше дело."""
    try:
        raw = json.loads(data.decode("utf-8"))
        if raw["schema"] != 1:
            raise ValueError("незнакомый формат")
        launcher.parse_version(raw["version"])
        parts = []
        for item in raw["components"]:
            part = {key: item[key] for key in ("name", "tag", "file", "sha256", "size", "unpacked")}
            for key, rule in (("name", NAME_RE), ("tag", FILE_RE), ("file", FILE_RE), ("sha256", SHA_RE)):
                if not isinstance(part[key], str) or not rule.fullmatch(part[key]) or ".." in part[key]:
                    raise ValueError(f"{key}: {part[key]!r}")
            for key, limit in (("size", FILE_LIMIT), ("unpacked", UNPACKED_LIMIT)):
                if type(part[key]) is not int or not 0 < part[key] <= limit:
                    raise ValueError(f"{key}: {part[key]!r}")
            part["when"] = item.get("when", "")
            if part["when"] not in ("", "nvidia"):
                continue  # часть для условия, которого эта версия программы не знает
            part["dir"] = f"{part['name']}-{part['sha256'][:12]}"
            parts.append(part)
        names = [part["name"] for part in parts]
        if len(set(names)) != len(names) or any(
                not any(p["name"] == name and not p["when"] for p in parts) for name in REQUIRED):
            raise ValueError("не хватает частей или они повторяются")
        return {"version": raw["version"], "launcher": int(raw.get("launcher", 1)), "components": parts}
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise UpdateError("manifest", f"манифест не принят: {e}") from None


# ---------- скачать и распаковать ----------

def download(source, part: dict, folder: Path, progress: Callable[[int], None] = lambda done: None,
             check: Callable[[], None] = lambda: None) -> Path:
    """Скачивает часть в folder, продолжая с места обрыва. Возвращает файл, у которого сошлись размер и SHA-256.

    check() вызывается по ходу дела и прерывает загрузку исключением; скачанное при этом не пропадает.
    """
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{part['sha256']}.part"
    digest, done = hashlib.sha256(), 0
    if path.exists():
        with open(path, "rb") as file:
            while data := file.read(1024 * 1024):
                digest.update(data)
                done += len(data)
        if done > part["size"]:
            path.unlink()
            digest, done = hashlib.sha256(), 0
    drops = 0
    while done < part["size"]:
        check()
        if drops:
            time.sleep(DROP_WAIT_S * drops)
        before = done
        try:
            response, offset = source.open(part, done)
            with response, open(path, "ab") as file:
                if offset != done:  # сервер не умеет продолжать — сначала
                    file.truncate(0)
                    digest, done, before = hashlib.sha256(), 0, 0
                while data := response.read(CHUNK):
                    done += len(data)
                    if done > part["size"]:
                        break
                    file.write(data)
                    digest.update(data)
                    progress(done)
                    check()
        except (OSError, http.client.HTTPException, UpdateError) as e:
            if isinstance(e, UpdateError) and e.code != "offline":
                raise
            log.info("Загрузка %s прервалась на %d: %s", part["file"], done, e)
        if done > part["size"]:
            path.unlink()
            raise UpdateError("hash", f"{part['file']}: больше, чем в манифесте")
        drops = 0 if done > before else drops + 1
        if drops >= DROPS_LIMIT:
            raise UpdateError("offline", f"{part['file']}: загрузка обрывается")
    if digest.hexdigest() != part["sha256"]:
        path.unlink()  # продолжать испорченное бессмысленно
        raise UpdateError("hash", f"{part['file']}: не сошлась контрольная сумма")
    return path


def _member_path(target: Path, name: str) -> Path:
    """Куда распаковать файл архива. Всё, что могло бы выйти за папку или обмануть Windows, — ошибка."""
    pieces = name.rstrip("/").split("/")
    for piece in pieces:
        if (piece in ("", ".", "..") or re.search(r'[\\:*?"<>|\x00-\x1f]', piece) or piece[-1] in ". "
                or piece.split(".")[0].lower() in RESERVED):
            raise UpdateError("unpack", f"недопустимое имя в архиве: {name!r}")
    return target.joinpath(*pieces)


def unpack(archive: Path, target: Path, limit: int) -> None:
    """Распаковывает в новую папку target. Каждый файл дописан на диск: после переименования папки выключение ПК
    уже не оставит в ней пустых файлов."""
    target.mkdir(parents=True)
    total, seen = 0, set()
    try:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                path = _member_path(target, info.filename)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise UpdateError("unpack", f"ссылка в архиве: {info.filename!r}")
                if info.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                if str(path).lower() in seen:
                    raise UpdateError("unpack", f"файл в архиве дважды: {info.filename!r}")
                seen.add(str(path).lower())
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as packed, open(path, "xb") as file:
                    while data := packed.read(1024 * 1024):
                        total += len(data)
                        if total > limit:  # архив-бомба
                            raise UpdateError("unpack", "распаковано больше, чем в манифесте")
                        file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
    except (zipfile.BadZipFile, NotImplementedError, EOFError, ValueError) as e:
        raise UpdateError("unpack", f"архив не читается: {e}") from None


def _move(source: Path, target: Path) -> None:
    for attempt in range(60):
        try:
            os.rename(source, target)
            return
        except PermissionError:  # антивирус ещё проверяет только что распакованное
            if attempt == 59:
                raise
            time.sleep(0.25)


def _remove(path: Path) -> None:
    """Сначала переименовать: недоудалённая папка не должна выглядеть целой."""
    if not path.name.startswith("."):
        trash = path.with_name(f".trash-{path.name}-{random.randrange(10**9)}")
        try:
            os.rename(path, trash)
        except OSError:
            return  # занята — уберём в другой раз
        path = trash
    shutil.rmtree(path, ignore_errors=True)


def has_nvidia() -> bool:
    """Есть ли видеокарта, на которой работает CUDA. nvcuda.dll ставит драйвер."""
    try:
        cuda = ctypes.WinDLL("nvcuda.dll", winmode=0x800)  # только из System32
        count = ctypes.c_int()
        return cuda.cuInit(0) == 0 and cuda.cuDeviceGetCount(ctypes.byref(count)) == 0 and count.value > 0
    except (OSError, AttributeError):
        return False


def stage(root: Path, manifest: dict, source, nvidia: bool, progress: Callable[[int, int], None] = lambda d, t: None,
          check: Callable[[], None] = lambda: None) -> None:
    """Скачивает недостающие части и раскладывает их. Что уже есть, второй раз не качает, поэтому обычное обновление —
    это только код программы. Прерывать можно в любом месте: целой версия становится последним шагом."""
    version = manifest["version"]
    need = [p for p in manifest["components"] if p["name"] != "app" and (nvidia or not p["when"])
            and not (root / "components" / p["dir"]).is_dir()]
    if launcher.version_info(root, version) is None:
        need += [p for p in manifest["components"] if p["name"] == "app"]  # последним: с ним версия становится целой
    total = sum(p["size"] for p in need)
    if need and shutil.disk_usage(root).free < total + sum(p["unpacked"] for p in need) + 200 * 1024**2:
        raise UpdateError("disk", "мало места на диске")
    ready = 0
    for part in need:
        archive = download(source, part, root / "downloads", lambda done, base=ready: progress(base + done, total), check)
        ready += part["size"]
        _place(root, part, archive, manifest)
        archive.unlink(missing_ok=True)
    if launcher.version_info(root, version) is None:
        raise UpdateError("unpack", "версия разложена не полностью")


def _place(root: Path, part: dict, archive: Path, manifest: dict) -> None:
    app = part["name"] == "app"
    home = root / ("versions" if app else "components")
    target = home / (manifest["version"] if app else part["dir"])
    tmp = home / f".tmp-{part['dir']}-{random.randrange(10**9)}"
    try:
        unpack(archive, tmp, part["unpacked"])
        if app:
            text = (tmp / "smart_overlay" / "__init__.py").read_text(encoding="utf-8")
            if f'__version__ = "{manifest["version"]}"' not in text or not (tmp / "run.py").is_file():
                raise UpdateError("unpack", "в архиве не та версия программы")
            info = {"version": manifest["version"], "components": [
                p for p in manifest["components"] if p["name"] != "app"]}
            launcher.write_atomic(tmp / launcher.VERSION_FILE, json.dumps(info, indent=1).encode("utf-8"))
        if target.exists():  # недокомплект: например, антивирус унёс version.json
            _remove(target)
        _move(tmp, target)
    except BaseException as e:
        shutil.rmtree(tmp, ignore_errors=True)
        if isinstance(e, OSError):
            raise UpdateError("disk", str(e)) from e
        raise


def prune(root: Path) -> None:
    """Убирает версии и части, которые больше никому не нужны, и обрывки. Вызывать под install.lock."""
    state = launcher.read_state(root)
    keep = {state["active"], state["previous"], state["pending"]}
    parts = set()
    for version in keep:
        info = launcher.version_info(root, version)
        if info is not None:
            parts |= {part["dir"] for part in info["components"]}
    if not parts:  # состояние непонятно — лучше ничего не трогать
        return
    for home, names in (("versions", keep), ("components", parts)):
        if (root / home).is_dir():
            for path in (root / home).iterdir():
                if path.name not in names:
                    log.info("Убираю ненужное: %s/%s", home, path.name)
                    _remove(path)


# ---------- что за установка ----------

def managed_root(package: Path | None = None) -> Path | None:
    """Папка программы, если её создал установщик и её можно обновлять; None — не обновлять никогда.

    Разрешено только явно узнанное: …/versions/<версия>/smart_overlay, рядом boot/launcher.py и state.json, и нигде
    между ними нет .git. Папка с git, `pip install --editable` и любая другая раскладка сюда не подходят.
    """
    package = (package or Path(__file__).parent).resolve()
    version, versions = package.parent, package.parent.parent
    root = versions.parent
    if package.name != "smart_overlay" or versions.name != "versions":
        return None
    if any((folder / ".git").exists() for folder in (package, version, versions, root)):
        return None
    if not (root / launcher.STATE_NAME).is_file() or not (root / "boot" / "launcher.py").is_file():
        return None
    return root if launcher.version_info(root, version.name) is not None else None


# ---------- для программы ----------

class Updater:
    """Фоновый поток обновления и кнопка «Обновить».

    version — версия работающей программы; root — managed_root() или None (только сообщать о новой версии);
    busy() — почему сейчас нельзя: recording, notes, sending или пусто. Вызывается из потока обновления;
    lessons() — уроки расписания [{"days", "start", "end"}], пусто, если расписание выключено;
    auto() — скачивать ли самим; on_change() — состояние изменилось (из потока обновления).
    """

    def __init__(self, version: str, root: Path | None, busy: Callable[[], str] = lambda: "",
                 lessons: Callable[[], list[dict]] = list, auto: Callable[[], bool] = lambda: True,
                 on_change: Callable[[], None] = lambda: None, source=None,
                 nvidia: Callable[[], bool] = has_nvidia, now: Callable[[], datetime] = datetime.now):
        self.version, self.root = version, root
        self._busy, self._lessons, self._auto, self._on_change = busy, lessons, auto, on_change
        self._source, self._nvidia, self._now = source or GitHubSource(), nvidia, now
        self._stopping, self._wake = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._latest, self._stage, self._error, self._progress = "", "idle", "", 0.0
        self._manifest: dict | None = None
        self._wanted = False  # «Скачать» нажали вручную
        self._pruned = False
        self._complete = False  # все ли части, нужные этому ПК, на месте
        self._next_check = 0.0  # time.time()
        self._retry_at = 0.0

    # ---------- извне ----------

    def start(self) -> None:
        last = self._load_check()
        self._next_check = max(time.time() + FIRST_CHECK_S, min(last, time.time()) + CHECK_MIN_S)
        self._thread = threading.Thread(target=self._run, name="updater", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Загрузку не ждём: она продолжится при следующем запуске."""
        self._stopping.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def check_now(self, download_too: bool = False) -> None:
        """Кнопки «Проверить» и «Скачать». Вторая нужна, если автоматическая загрузка выключена."""
        self._wanted = self._wanted or download_too
        self._next_check = self._retry_at = 0.0
        self._wake.set()

    def blocked(self) -> str:
        """Почему сейчас нельзя ставить и качать: recording, notes, sending, lesson или пусто."""
        return self._busy() or ("lesson" if launcher.lesson_near(self._lessons(), self._now()) else "")

    def confirm(self) -> None:
        """Программа запустилась и работает: окна открыты. Без этого загрузчик вернёт прежнюю версию."""
        if self.root is None:
            return

        def change(state: dict) -> None:
            if state["active"] == self.version:
                state["trial"] = None

        launcher.update_state(self.root, change)

    def take_failure(self) -> dict | None:
        """Последний откат — чтобы один раз рассказать о нём человеку: {"version", "reason", "at"}."""
        if self.root is None:
            return None
        failure = launcher.read_state(self.root)["failure"]
        if failure:
            launcher.update_state(self.root, lambda s: s.update(failure=None))
        return failure if isinstance(failure, dict) else None

    def retry_bad(self, version: str) -> None:
        """Человек сам просит ещё раз поставить версию, которая не запустилась."""
        if self.root is not None:
            launcher.update_state(self.root, lambda s: s.update(bad=[v for v in s["bad"] if v != version]))
            self.check_now(download_too=True)

    def install_now(self) -> str:
        """Кнопка «Обновить сейчас». Пусто — загрузчик ждёт выхода, программа должна сразу закрыться; иначе — почему
        нельзя: blocked() или "nothing"."""
        if self.root is None or not launcher.read_state(self.root)["pending"]:
            return "nothing"
        if reason := self.blocked():
            return reason
        self._save_lessons()
        boot = self.root / "boot"
        subprocess.Popen([str(boot / "pythonw.exe"), str(boot / "launcher.py"), "--wait-exit"], cwd=self.root,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        return ""

    def state(self) -> dict:
        """Для интерфейса. stage: idle | checking | downloading | paused | ready; error — код UpdateError."""
        saved = launcher.read_state(self.root) if self.root is not None else launcher.NEW_STATE
        return {"managed": self.root is not None, "version": self.version, "latest": self._latest,
                "available": self._newer(self._latest), "stage": "ready" if saved["pending"] else self._stage,
                "pending": saved["pending"], "progress": self._progress, "error": self._error,
                "bad": self._latest in saved["bad"], "blocked": self.blocked(), "url": RELEASES_PAGE}

    # ---------- поток ----------

    def _run(self) -> None:
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                self.step()
            except Exception:
                log.exception("Ошибка обновления")
                self._retry_at = time.time() + RETRY_S
            self._wake.wait(TICK_S)

    def step(self) -> None:
        """Один обход: проверить, если пора; докачать, если можно."""
        self._save_lessons()
        self._tidy()
        now = time.time()
        if now < self._retry_at:
            return
        try:
            if now >= self._next_check:
                self._check()
            if self._manifest is not None and self.root is not None and (self._auto() or self._wanted):
                self._fetch()
            elif self._stage != "idle":
                self._set(stage="idle")
            if not self._complete and self._auto():
                self._pause_if_busy()
                if self.add_optional_parts():
                    log.info("cuBLAS докачан — распознавание перейдёт на видеокарту после перезапуска")
                self._complete = True
        except Paused:
            self._set(stage="paused")
        except UpdateError as e:
            level = logging.INFO if e.code in ("offline", "none") else logging.WARNING
            log.log(level, "Обновление: %s (%s)", e, e.code)
            self._retry_at = now + max(RETRY_S, e.retry_after)
            self._set(stage="idle", error="" if e.code == "none" else e.code)

    def _check(self) -> None:
        self._set(stage="checking")
        self._next_check = time.time() + CHECK_S + random.uniform(0, 1800)  # не всей группой в одну минуту
        try:
            manifest = parse_manifest(self._source.manifest())
        except UpdateError:
            self._next_check = 0.0  # повторим, когда пройдёт _retry_at
            raise
        self._save_check()
        self._latest = manifest["version"]
        self._set(error="")
        if self.root is not None:
            self._withdraw(manifest["version"])
        self._manifest = None
        if not self._newer(manifest["version"]):
            return  # та же или старее: понижать версию нельзя, даже если так сказал сервер
        if manifest["launcher"] > launcher.PROTOCOL:
            raise UpdateError("launcher", "для этой версии нужно скачать установщик заново")
        self._manifest = manifest
        log.info("Есть новая версия: %s", manifest["version"])

    def _withdraw(self, latest: str) -> None:
        """Скачанную, но не поставленную версию убрали из релизов — значит, с ней что-то не так."""
        def change(state: dict) -> None:
            if state["pending"] and launcher.parse_version(latest) < launcher.parse_version(state["pending"]):
                log.warning("Версия %s отозвана — не ставлю", state["pending"])
                state["pending"] = ""

        launcher.update_state(self.root, change)

    def _fetch(self) -> None:
        manifest = self._manifest
        version = manifest["version"]
        state = launcher.read_state(self.root)
        if version == state["pending"] or version in state["bad"]:
            self._manifest = None
            self._set(stage="idle")
            return
        self._pause_if_busy()
        lock = launcher.FileLock(self.root / INSTALL_LOCK)
        if not lock.acquire():
            raise Paused  # рядом работает установщик
        try:
            self._set(stage="downloading", progress=0.0)
            prune(self.root)
            wanted = {f"{p['sha256']}.part" for p in manifest["components"]}
            for path in (self.root / "downloads").glob("*"):
                if path.name not in wanted:  # осталось от версии, которую так и не докачали
                    path.unlink(missing_ok=True)
            stage(self.root, manifest, self._source, self._nvidia(), self._on_progress, self._pause_if_busy)

            def change(state: dict) -> None:
                if self._newer(version) and version not in state["bad"]:
                    state["pending"] = version

            launcher.update_state(self.root, change)
        finally:
            lock.release()
        log.info("Версия %s скачана и проверена — поставится при следующем запуске", version)
        self._manifest, self._wanted = None, False
        self._set(stage="ready", progress=1.0)

    def _tidy(self) -> None:
        """Один раз за запуск, когда версия уже подтверждена: убрать прежние версии, кроме одной."""
        if self._pruned or self.root is None or launcher.read_state(self.root)["trial"] is not None:
            return
        lock = launcher.FileLock(self.root / INSTALL_LOCK)
        if lock.acquire():
            try:
                prune(self.root)
                self._pruned = True
            finally:
                lock.release()

    def add_optional_parts(self) -> bool:
        """Докачать cuBLAS, если видеокарта NVIDIA появилась после установки. True — нужен перезапуск программы."""
        info = launcher.version_info(self.root, self.version) if self.root is not None else None
        if info is None or not self._nvidia():
            return False
        missing = [p for p in info["components"] if p.get("when") and not (self.root / "components" / p["dir"]).is_dir()]
        if not missing:
            return False
        lock = launcher.FileLock(self.root / INSTALL_LOCK)
        if not lock.acquire():
            raise Paused
        try:
            for part in missing:
                archive = download(self._source, part, self.root / "downloads", check=self._pause_if_busy)
                _place(self.root, part, archive, {"version": self.version})
                archive.unlink(missing_ok=True)
        finally:
            lock.release()
        return True

    # ---------- мелочи ----------

    def _pause_if_busy(self) -> None:
        if self._stopping.is_set() or self.blocked():
            raise Paused

    def _newer(self, version: str) -> bool:
        return bool(version) and launcher.parse_version(version) > launcher.parse_version(self.version)

    def _on_progress(self, done: int, total: int) -> None:
        value = done / total
        if value - self._progress >= 0.01:
            self._set(progress=value)

    def _set(self, **fields) -> None:
        changed = False
        for key, value in fields.items():
            changed |= getattr(self, "_" + key) != value
            setattr(self, "_" + key, value)
        if changed:
            self._on_change()

    def _save_lessons(self) -> None:
        """Загрузчик не читает настройки программы, поэтому время уроков кладём ему рядом."""
        if self.root is None:
            return
        lessons = [{"days": sorted(x["days"]), "start": x["start"], "end": x["end"]} for x in self._lessons()]
        if launcher.read_state(self.root)["lessons"] != lessons:
            launcher.update_state(self.root, lambda s: s.update(lessons=lessons))

    def _load_check(self) -> float:
        try:
            return float(json.loads((self.root / CHECK_NAME).read_text(encoding="utf-8"))["at"])
        except (OSError, ValueError, KeyError, TypeError):
            return 0.0

    def _save_check(self) -> None:
        if self.root is not None:
            with contextlib.suppress(OSError):
                launcher.write_atomic(self.root / CHECK_NAME, json.dumps({"at": time.time()}).encode("utf-8"))

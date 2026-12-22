"""Локальный веб-сервер окон настроек и истории и запуск этих окон (браузер на Chromium в режиме приложения).

Сервер слушает только 127.0.0.1 на случайном порту. Каждый запрос проверяется по токену, а заголовок Host —
по адресу сервера: так сторонние сайты в браузере не смогут ни прочитать, ни изменить настройки и историю.
"""

import base64
import binascii
import copy
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import answer_bank, app_windows
from .bank_generator import BankJobs
from .config import (
    CONFIG_PATH, LOCAL_DIR, LOG_PATH, ConfigStore, find_preset, restart_needed, schema_json, validate, visible_presets,
)
from .context_files import MAX_FILE_BYTES, store_upload
from .history import HistoryStore
from .i18n import get_language, msg, web_messages
from .llm import KEY_ENV, KEY_PREFIX, PROVIDER_NAMES, env_key

log = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).parent
PAGES = {
    "/": PACKAGE_DIR / "web" / "settings.html",
    "/history": PACKAGE_DIR / "web" / "history.html",
    "/setup": PACKAGE_DIR / "web" / "setup.html",
}
ICON_PATH = PACKAGE_DIR / "assets" / "icon.png"
CONTROLS = ("listening", "overlay_visible", "move_mode")
HISTORY_PAGE_SIZE = 50
# Окно открыто, но страница ещё не загрузилась: заголовок у него пока — адрес, по нему окно не найти.
# В это время повторные нажатия ничего не открывают. Страница сообщает о загрузке первым запросом к серверу.
WINDOW_LOADING_S = 15
WINDOW_TITLED_S = 2  # после загрузки страница ставит свой заголовок — даём на это пару секунд
MAX_BODY_BYTES = MAX_FILE_BYTES * 2  # файл приходит в base64 внутри JSON
MAC_BROWSERS = ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium", "Vivaldi")  # умеют режим --app


class _Rejected(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("validation failed")
        self.errors = errors


def _find_browser() -> str | None:
    if sys.platform == "darwin":
        for name in MAC_BROWSERS:
            for base in (Path("/Applications"), Path.home() / "Applications"):
                if (path := base / f"{name}.app" / "Contents" / "MacOS" / name).exists():
                    return str(path)
        return None
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base and (path := Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe").exists():
            return str(path)
    return None


def open_app_window(url: str) -> None:
    """Открывает страницу отдельным окном без адресной строки; без подходящего браузера — в браузере по умолчанию."""
    browser = _find_browser()
    if browser is None:
        webbrowser.open(url)
        return
    if sys.platform == "win32":
        hidden = {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        hidden = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    subprocess.Popen(
        [
            browser,
            f"--app={url}",
            "--window-size=1000,920",
            f"--user-data-dir={LOCAL_DIR / 'webui'}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate",
        ],
        **hidden,
    )


def _first(query: dict, name: str, default: str = "") -> str:
    return query.get(name, [default])[0]


class SettingsServer:
    def __init__(
        self,
        store: ConfigStore,
        history: HistoryStore,
        on_changed: Callable[[dict, dict], None],
        get_status: Callable[[], dict],
        on_control: Callable[[str, bool], None],
        on_history_ask: Callable[[dict], None],
        set_hotkeys_enabled: Callable[[bool], None],
        usage=None,
        telegram=None,
        models=None,
    ):
        from .ai_models import ModelCatalog

        self._models = models or ModelCatalog(None)
        self._telegram = telegram  # telegram_link.TelegramLink
        self.fitting = None  # setup_flow.SetupFlow — подбор модели под ПК
        self._usage = usage
        self._store = store
        self.banks = BankJobs(store.get, usage)
        self._history = history
        self._on_changed = on_changed
        self._get_status = get_status
        self._on_control = on_control
        self._on_history_ask = on_history_ask
        self._set_hotkeys_enabled = set_hotkeys_enabled
        self.token = secrets.token_urlsafe(18)
        self._opening: dict[str, float] = {}  # страница → до какого момента её окно считается открывающимся
        # Открыть страницу в окне программы (Electron): (страница, адрес) → получилось ли. Иначе — Edge.
        self.window_opener: Callable[[str, str], bool] | None = None
        self._open_lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.owner = self
        self.port = self._httpd.server_address[1]

    def url(self, page: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{page}?t={quote(self.token)}"

    def start(self) -> None:
        threading.Thread(target=self._httpd.serve_forever, name="settings-http", daemon=True).start()
        log.info("Настройки: %s", f"http://127.0.0.1:{self.port}/")

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if sys.platform == "darwin":
            # На Mac браузер не закрывается вместе с последним окном, и его значок остался бы в Dock.
            # Закрываем только копию с отдельным профилем окна настроек, браузера пользователя это не касается.
            subprocess.run(["pkill", "-f", f"user-data-dir={LOCAL_DIR / 'webui'}"], check=False)

    def open_window(self, page: str = "/") -> None:
        """Открывает окно настроек или истории. Если оно уже открыто — разворачивает и поднимает его."""
        if self.window_opener is not None and self.window_opener(page, self.url(page)):
            return
        titles = {"/history": app_windows.HISTORY_TITLES, "/setup": app_windows.SETUP_TITLES}.get(
            page, app_windows.SETTINGS_TITLES)
        with self._open_lock:
            if existing := app_windows.find(titles):
                app_windows.focus(existing[0])
                return
            if time.monotonic() < self._opening.get(page, 0.0):
                return  # окно уже открывается — второе не нужно
            self._opening[page] = time.monotonic() + WINDOW_LOADING_S
        open_app_window(self.url(page))

    def _page_loaded(self, page: str) -> None:
        with self._open_lock:
            if page in self._opening:
                self._opening[page] = min(self._opening[page], time.monotonic() + WINDOW_TITLED_S)

    # ---------- настройки ----------

    def get_settings(self, query: dict) -> dict:
        self._page_loaded("/")
        cfg = self._store.get()
        values = copy.deepcopy(cfg)
        values["presets"]["items"] = visible_presets(values)  # спрятанные странице не нужны: сохранение их не тронет
        for name in PROVIDER_NAMES:
            values[name]["api_key"] = None  # сам ключ в браузер не отдаём
        return {
            "schema": schema_json(),
            "values": values,
            "version": self._store.version,
            "language": get_language(),
            "messages": web_messages(),
            "keys": {
                name: {"set": bool(cfg[name]["api_key"]), "env": bool(env_key(name)), "env_name": KEY_ENV[name][0],
                       "prefix": KEY_PREFIX[name], "title": title}
                for name, title in PROVIDER_NAMES.items()
            },
            "models": {name: self._models.options(name) for name in PROVIDER_NAMES},
            "config_path": str(CONFIG_PATH),
            "log_path": str(LOG_PATH),
        }

    def get_models(self, query: dict) -> dict:
        """Список моделей от самих сервисов. С force — заново, даже если недавно уже спрашивали."""
        from .llm import resolve_api_key
        from .ai_models import FRESH_S

        cfg = self._store.get()
        ok = True
        for name in PROVIDER_NAMES:
            if key := resolve_api_key(cfg, name):
                ok &= self._models.refresh(name, key, 0 if _first(query, "force") else FRESH_S)
        return {"ok": ok, "models": {name: self._models.options(name) for name in PROVIDER_NAMES}}

    def get_devices(self, query: dict) -> dict:
        from .audio import list_loopback_devices
        from .screenshot import list_monitors

        try:
            audio = [d["name"] for d in list_loopback_devices()]
        except Exception:
            log.exception("Не удалось получить список аудиоустройств")
            audio = []
        return {"audio": audio, "monitors": list_monitors()}

    def get_status(self, query: dict) -> dict:
        spent = self._usage.today("claude") if self._usage is not None else 0.0
        return {**self._get_status(), "history_version": self._history.version, "claude_today": round(spent, 4)}

    def save_settings(self, body: dict) -> tuple[int, dict]:
        """Принимает только изменённые поля — так правки из трея и мыши не затираются старыми значениями.

        Пресеты сливаются по id (config._validate_presets): пока страница открыта, к ним мог добавиться конспект.
        """

        def change(cfg: dict) -> dict:
            new, errors = validate(body.get("values") or {}, cfg)
            if errors:
                raise _Rejected(errors)
            return new

        try:
            old, new = self._store.update(change)
        except _Rejected as e:
            return 400, {"ok": False, "errors": e.errors}
        self._on_changed(old, new)
        restart = restart_needed(old, new)
        log.info("Настройки сохранены%s", " — перезапуск распознавания" if restart else "")
        return 200, {"ok": True, "restart": restart, "version": self._store.version}

    def control(self, body: dict) -> tuple[int, dict]:
        name = body.get("name")
        if name not in CONTROLS:
            return 400, {"ok": False}
        self._on_control(name, bool(body.get("value")))
        return 200, {"ok": True}

    def test_ai(self, body: dict) -> tuple[int, dict]:
        from .llm import ping, resolve_api_key

        name = body.get("provider")
        if name not in PROVIDER_NAMES:
            return 400, {"ok": False}
        cfg = self._store.get()
        key = body.get("api_key") or resolve_api_key(cfg, name)
        model = body.get("model") or cfg[name]["answer_model"]
        if not key:
            return 200, {"ok": False, "message": msg("test.no_key")}
        started = time.monotonic()
        try:
            ping(name, key, model)
        except Exception as e:
            return 200, {"ok": False, "message": str(e)[:300]}
        return 200, {"ok": True, "message": msg("test.ok", model=model, seconds=f"{time.monotonic() - started:.1f}")}

    def upload_context_file(self, body: dict) -> tuple[int, dict]:
        """Файл контекста для пресета: сохраняем копию, в пресет он попадёт после «Сохранить»."""
        name = str(body.get("name") or "")
        try:
            data = base64.b64decode(str(body.get("data") or ""), validate=True)
            return 200, {"ok": True, "file": store_upload(name, data)}
        except (binascii.Error, ValueError) as e:
            return 200, {"ok": False, "message": str(e) or msg("error.invalid")}
        except OSError as e:
            log.exception("Не удалось сохранить файл контекста")
            return 200, {"ok": False, "message": str(e)}

    # ---------- банк ответов пресета ----------

    def _bank_preset(self, raw) -> str | None:
        """Банк есть только у сохранённого пресета: id приходит из окна настроек — сверяем с настройками."""
        preset_id = str(raw or "")
        return preset_id if find_preset(self._store.get(), preset_id) else None

    def _bank_reply(self, preset: str, bank: answer_bank.AnswerBank | None = None, **extra) -> tuple[int, dict]:
        bank = bank if bank is not None else self.banks.bank(preset)
        return 200, {"ok": True, "bank": bank.to_json(), "job": self.banks.state(preset), **extra}

    def get_bank(self, query: dict) -> dict:
        preset = self._bank_preset(_first(query, "preset"))
        if preset is None:
            return {"ok": False, "message": msg("bank.no_preset")}
        return self._bank_reply(preset)[1]

    def bank_action(self, path: str, body: dict) -> tuple[int, dict]:
        preset = self._bank_preset(body.get("preset"))
        if preset is None:
            return 200, {"ok": False, "message": msg("bank.no_preset")}
        number = body.get("number")
        if path == "questions":
            try:
                data = base64.b64decode(str(body.get("data") or ""), validate=True)
                name = Path(str(body.get("name") or "")).name[:120]
                items = answer_bank.parse_questions(name, data)
            except (binascii.Error, ValueError) as e:
                return 200, {"ok": False, "message": str(e) or msg("error.invalid")}
            log.info("Банк ответов «%s»: %d вопросов из %s", preset, len(items), name)
            return self._bank_reply(preset, self.banks.set_questions(preset, items, name))
        if path == "generate":
            numbers = body.get("numbers")
            if numbers is not None and not (isinstance(numbers, list) and all(isinstance(n, int) for n in numbers)):
                return 400, {"ok": False}
            if error := self.banks.start(preset, numbers):
                return 200, {"ok": False, "message": error}
            return self._bank_reply(preset)
        if path == "cancel":
            self.banks.cancel(preset)
            return self._bank_reply(preset)
        if path == "clear":
            self.banks.clear(preset)
            return self._bank_reply(preset)
        if not isinstance(number, int):
            return 400, {"ok": False}
        try:
            if path == "answer":
                return self._bank_reply(preset, self.banks.edit(preset, number, str(body.get("answer") or "")))
            if path == "delete":
                return self._bank_reply(preset, self.banks.remove(preset, number))
        except KeyError:
            return 200, {"ok": False, "message": msg("error.invalid")}
        return 404, {"ok": False}

    # ---------- группа в Telegram ----------

    def get_telegram(self, query: dict) -> dict:
        return {"ok": True, **self._telegram.state()} if self._telegram is not None else {"ok": False}

    def telegram_action(self, path: str, body: dict) -> tuple[int, dict]:
        """Применяется сразу, мимо «Сохранить»: за каждым действием стоит запрос к серверу или очередь."""
        if self._telegram is None:
            return 404, {"ok": False}
        message = self._telegram.action(path, body)
        if message is None:
            return 404, {"ok": False}
        return 200, {"ok": not message, "message": message, **self._telegram.state()}

    # ---------- подбор модели под ПК ----------

    def get_setup(self, query: dict) -> dict:
        self._page_loaded("/setup")
        return self.fitting.state() if self.fitting is not None else {"ok": False}

    def setup_action(self, name: str, body: dict) -> tuple[int, dict]:
        if name == "open":
            self.open_window("/setup")
            return 200, {"ok": True}
        done = self.fitting is not None and self.fitting.action(name, body)
        return (200 if done else 404), {"ok": done}

    def set_hotkeys(self, body: dict) -> tuple[int, dict]:
        # Пока пользователь записывает сочетание, наши глобальные клавиши отключены — иначе система
        # отдаст нажатие программе, а не странице настроек.
        self._set_hotkeys_enabled(bool(body.get("enabled", True)))
        return 200, {"ok": True}

    def open_settings(self, body: dict) -> tuple[int, dict]:
        self.open_window()
        return 200, {"ok": True}

    # ---------- история ----------

    def get_history(self, query: dict) -> dict:
        self._page_loaded("/history")
        try:
            offset = max(0, int(_first(query, "offset", "0")))
        except ValueError:
            offset = 0
        events = self._history.events(
            filter=_first(query, "filter"), query=_first(query, "q").strip(), day=_first(query, "day"),
            limit=HISTORY_PAGE_SIZE + 1, offset=offset,
        )
        return {
            "enabled": self._store.get()["history"]["enabled"],
            "events": events[:HISTORY_PAGE_SIZE],
            "more": len(events) > HISTORY_PAGE_SIZE,
            "days": self._history.days(),
            "version": self._history.version,
            "language": get_language(),
            "messages": web_messages(),
        }

    def get_phrases(self, query: dict) -> dict:
        return {"phrases": self._history.phrases(_first(query, "day"))}

    def history_ask(self, body: dict) -> tuple[int, dict]:
        if not isinstance(body.get("event_id"), int) and not isinstance(body.get("phrase_id"), int):
            return 400, {"ok": False}
        self._on_history_ask(body)
        return 200, {"ok": True}

    def history_delete(self, body: dict) -> tuple[int, dict]:
        if not isinstance(body.get("id"), int):
            return 400, {"ok": False}
        self._history.delete_event(body["id"])
        return 200, {"ok": True}

    def history_clear(self, body: dict) -> tuple[int, dict]:
        self._history.clear()
        log.info("История очищена")
        return 200, {"ok": True}

    def history_file(self, path: str, query: dict) -> tuple[int, bytes, str, dict]:
        """Файлы для <img> и скачивания: скриншот события или выгрузка всей истории."""
        if path == "/api/history/shot":
            try:
                jpeg = self._history.screenshot(int(_first(query, "id", "0")))
            except ValueError:
                jpeg = None
            if jpeg is None:
                return 404, b"", "text/plain", {}
            return 200, jpeg, "image/jpeg", {}
        body, content_type, filename = self._history.export(_first(query, "format", "md"))
        return 200, body, content_type, {"Content-Disposition": f'attachment; filename="{filename}"'}


class _Handler(BaseHTTPRequestHandler):
    server_version = "SmartOverlay"

    def log_message(self, fmt, *args) -> None:
        log.debug("http: " + fmt, *args)

    @property
    def owner(self) -> SettingsServer:
        return self.server.owner

    def _send(self, code: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        port = self.owner.port
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _token_ok(self, token: str | None) -> bool:
        return hmac.compare_digest(token or "", self.owner.token)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if not self._host_ok():
            return self._send(403, b"Forbidden", "text/plain")
        if url.path == "/icon.png":
            return self._send(200, ICON_PATH.read_bytes(), "image/png")
        if url.path in PAGES or url.path in ("/api/history/shot", "/api/history/export"):
            # Страницы, картинки и скачивание открываются браузером без наших заголовков — токен в адресе
            if not self._token_ok(_first(query, "t")):
                return self._send(403, msg("server.open_from_tray").encode(), "text/plain; charset=utf-8")
            if url.path in PAGES:
                return self._send(200, PAGES[url.path].read_bytes(), "text/html; charset=utf-8")
            return self._send(*self.owner.history_file(url.path, query))
        if not self._token_ok(self.headers.get("X-Token")):
            return self._json(403, {"ok": False, "error": "bad token"})
        routes = {
            "/api/settings": self.owner.get_settings,
            "/api/devices": self.owner.get_devices,
            "/api/models": self.owner.get_models,
            "/api/status": self.owner.get_status,
            "/api/history": self.owner.get_history,
            "/api/history/phrases": self.owner.get_phrases,
            "/api/bank": self.owner.get_bank,
            "/api/telegram": self.owner.get_telegram,
            "/api/setup": self.owner.get_setup,
        }
        if url.path not in routes:
            return self._json(404, {"ok": False})
        self._json(200, routes[url.path](query))

    def do_POST(self) -> None:
        url = urlsplit(self.path)
        if not self._host_ok() or not self._token_ok(self.headers.get("X-Token")):
            return self._json(403, {"ok": False, "error": "forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                return self._json(413, {"ok": False, "message": msg("error.file_too_big", mb=MAX_FILE_BYTES // 2**20)})
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "bad json"})
        routes = {
            "/api/settings": self.owner.save_settings,
            "/api/control": self.owner.control,
            "/api/test-ai": self.owner.test_ai,
            "/api/context-files": self.owner.upload_context_file,
            "/api/hotkeys": self.owner.set_hotkeys,
            "/api/open-settings": self.owner.open_settings,
            "/api/ping": lambda body: (200, {"ok": True}),  # запуск к уроку: программа уже работает
            "/api/history/ask": self.owner.history_ask,
            "/api/history/delete": self.owner.history_delete,
            "/api/history/clear": self.owner.history_clear,
        }
        if url.path.startswith("/api/bank/"):
            return self._json(*self.owner.bank_action(url.path.removeprefix("/api/bank/"), body))
        if url.path.startswith("/api/setup/"):
            return self._json(*self.owner.setup_action(url.path.removeprefix("/api/setup/"), body))
        if url.path.startswith("/api/telegram/"):
            return self._json(*self.owner.telegram_action(url.path.removeprefix("/api/telegram/"), body))
        if url.path not in routes:
            return self._json(404, {"ok": False})
        self._json(*routes[url.path](body))

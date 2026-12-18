"""Автообновление целиком: релиз отдаёт локальный сервер вместо GitHub, программу изображает маленький скрипт."""

import contextlib
import hashlib
import http.server
import io
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

import pytest

from smart_overlay import launcher, updater

REPO_PATH = "/owner/repo"


def make_zip(files: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in files.items():
            bundle.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), data)  # одинаковое содержимое — одинаковый хэш
    return buffer.getvalue()


def app_zip(version: str, **extra) -> bytes:
    return make_zip({"run.py": "# запуск\n", "smart_overlay/__init__.py": f'__version__ = "{version}"\n', **extra})


class FakeGitHub:
    """Релизы в памяти. Считает запросы, умеет обрывать связь, отдавать не то и отказывать."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []  # путь, заголовок Range
        self.cut_after = 0  # оборвать ответ после стольких байт
        self.cuts = 0  # столько раз
        self.status = 0
        self.headers: dict[str, str] = {}
        self.ranges = True
        self.redirect = ""
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                asked = self.headers.get("Range", "")
                fake.requests.append((self.path, asked))
                if fake.status or fake.redirect:
                    self.send_response(fake.status or 302)
                    for name, value in fake.headers.items():
                        self.send_header(name, value)
                    if fake.redirect:
                        self.send_header("Location", fake.redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = fake.files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                start = int(asked[6:-1]) if asked and fake.ranges else 0
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                body = data[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if fake.cuts > 0 and "manifest" not in self.path:
                    fake.cuts -= 1
                    body = body[:fake.cut_after]
                    self.close_connection = True
                self.wfile.write(body)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}{REPO_PATH}"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def release(self, version: str, runtime: bytes | str = "runtime-1", app: bytes | None = None, **manifest) -> dict:
        tag = f"v{version}"
        blobs = {
            "app": app or app_zip(version),
            "runtime": runtime if isinstance(runtime, bytes) else make_zip({"pythonw.exe": runtime * 5000}),
            "electron": make_zip({"electron.exe": "окна"}), "cublas": make_zip({"nvidia/cublas/bin/x.dll": "gpu"})}
        parts = []
        for name, data in blobs.items():
            self.files[f"{REPO_PATH}/releases/download/{tag}/{name}.zip"] = data
            parts.append({"name": name, "tag": tag, "file": f"{name}.zip", "size": len(data),
                          "sha256": hashlib.sha256(data).hexdigest(), "unpacked": 10_000_000,
                          **({"when": "nvidia"} if name == "cublas" else {})})
        body = {"schema": 1, "version": version, "launcher": 1, "components": parts, **manifest}
        self.files[f"{REPO_PATH}/releases/latest/download/manifest.json"] = json.dumps(body).encode()
        return body

    def downloads(self) -> list[str]:
        return [path.rsplit("/", 1)[1] for path, _ in self.requests if "/download/v" in path]


@pytest.fixture
def github():
    fake = FakeGitHub()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(updater, "DROP_WAIT_S", 0)
    monkeypatch.setattr(updater, "_tls", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))  # сервер в тестах без TLS


@pytest.fixture
def root(tmp_path, github):
    """Установленная программа версии 1.0.0."""
    folder = tmp_path / "Программа с пробелом"
    folder.mkdir()
    (folder / "boot").mkdir()
    (folder / "boot" / "launcher.py").write_text("", encoding="utf-8")
    updater.stage(folder, updater.parse_manifest(json.dumps(github.release("1.0.0")).encode()), source(github), False)
    launcher.update_state(folder, lambda s: s.update(active="1.0.0"))
    github.requests.clear()
    return folder


def source(github) -> updater.GitHubSource:
    return updater.GitHubSource(github.url, allow_http=True)


def make(root, github, version="1.0.0", gpu=False, **options) -> updater.Updater:
    return updater.Updater(version, root, source=source(github), nvidia=lambda: gpu, **options)


def run_step(item: updater.Updater) -> dict:
    item.check_now()
    item.step()
    return item.state()


# ---------- удачное обновление ----------

def test_update_downloads_only_what_changed_and_waits_for_restart(root, github):
    github.release("1.1.0")
    state = run_step(make(root, github))
    assert state["stage"] == "ready" and state["pending"] == "1.1.0" and not state["error"]
    assert github.downloads() == ["app.zip"]  # Python, Electron и cuBLAS те же — второй раз не качаются
    saved = launcher.read_state(root)
    assert saved["active"] == "1.0.0"  # работающая версия не тронута
    assert launcher.version_info(root, "1.1.0") and not list((root / "downloads").iterdir())


def test_changed_runtime_gets_its_own_folder(root, github):
    github.release("1.1.0", runtime="runtime-2")
    assert run_step(make(root, github))["stage"] == "ready"
    assert sorted(github.downloads()) == ["app.zip", "runtime.zip"]
    assert len(list((root / "components").glob("runtime-*"))) == 2  # прежняя версия ещё нужна для отката


def test_cublas_only_with_nvidia(root, github):
    github.release("1.1.0")
    assert run_step(make(root, github, gpu=True))["stage"] == "ready"
    assert sorted(github.downloads()) == ["app.zip", "cublas.zip"]  # одна cuBLAS на обе версии


def test_cublas_added_when_card_appears(root, github):
    github.release("1.0.0")
    item = make(root, github)
    assert item.add_optional_parts() is False
    item._nvidia = lambda: True
    assert item.add_optional_parts() is True
    assert list((root / "components").glob("cublas-*/nvidia/cublas/bin/x.dll"))
    assert item.add_optional_parts() is False


def test_same_version_changes_nothing(root, github):
    github.release("1.0.0")
    state = run_step(make(root, github))
    assert not state["available"] and not state["pending"] and github.downloads() == []


def test_no_releases_yet_is_not_an_error(root, github):
    github.files.clear()
    assert run_step(make(root, github))["error"] == ""


# ---------- битая загрузка, обрыв ----------

def test_broken_download_is_rejected(root, github):
    github.release("1.1.0")
    path = f"{REPO_PATH}/releases/download/v1.1.0/app.zip"
    data = github.files[path]
    github.files[path] = data[:-1] + bytes([data[-1] ^ 1])  # размер тот же
    state = run_step(make(root, github))
    assert state["error"] == "hash" and not state["pending"]
    assert not list((root / "downloads").iterdir()) and not (root / "versions" / "1.1.0").exists()


def test_bigger_file_is_rejected_without_reading_it_all(root, github):
    github.release("1.1.0")
    github.files[f"{REPO_PATH}/releases/download/v1.1.0/app.zip"] += b"x" * 5_000_000
    assert run_step(make(root, github))["error"] == "hash"


def test_download_resumes_after_connection_drops(root, github):
    runtime = make_zip({"pythonw.exe": os.urandom(900_000)})
    github.release("1.1.0", runtime=runtime)
    github.cuts, github.cut_after = 2, 300_000
    assert run_step(make(root, github))["stage"] == "ready"
    ranges = [asked for path, asked in github.requests if path.endswith("runtime.zip")]
    assert ranges == ["", "bytes=300000-", "bytes=600000-"]


def test_download_resumes_after_restart(root, github):
    runtime = make_zip({"pythonw.exe": os.urandom(900_000)})
    part = next(p for p in github.release("1.1.0", runtime=runtime)["components"] if p["name"] == "runtime")
    (root / "downloads").mkdir(exist_ok=True)
    (root / "downloads" / f"{part['sha256']}.part").write_bytes(runtime[:500_000])
    (root / "downloads" / "старое.part").write_bytes(b"1")
    assert run_step(make(root, github))["stage"] == "ready"
    assert ("bytes=500000-") in [asked for _, asked in github.requests]
    assert not list((root / "downloads").iterdir())


def test_server_without_ranges_starts_over(root, github):
    runtime = make_zip({"pythonw.exe": os.urandom(900_000)})
    github.release("1.1.0", runtime=runtime)
    github.cuts, github.cut_after, github.ranges = 1, 300_000, False
    assert run_step(make(root, github))["stage"] == "ready"


def test_offline_is_quiet_and_retried(root, github, monkeypatch):
    item = make(root, github)
    github.close()
    assert run_step(item)["error"] == "offline"
    assert item._retry_at > time.time() + 600
    asked = []
    monkeypatch.setattr(item._source, "manifest", lambda: asked.append(1))
    item.step()
    assert not asked  # до повтора сеть не трогаем


def test_rate_limit_is_respected(root, github):
    github.status, github.headers = 403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(time.time() + 7200)}
    item = make(root, github)
    assert run_step(item)["error"] == "limit"
    assert 7000 < item._retry_at - time.time() <= 7200
    github.status, github.headers = 429, {"Retry-After": "3000"}
    run_step(item)
    assert 2900 < item._retry_at - time.time() <= 3000


# ---------- чужое и опасное ----------

@pytest.mark.parametrize("url", [
    "https://evil.example/app.zip", "http://github.com/owner/repo/releases/x", "https://githubusercontent.com.evil.example/x",
    "https://github.com/other/repo/releases/download/v1/app.zip", "file:///C:/Windows/win.ini",
    "https://github.com/owner/repo/releases/../../other/x", "https://user@github.com/owner/repo/releases/x",
])
def test_only_https_and_only_this_repository(url):
    assert not updater.GitHubSource("https://github.com/owner/repo")._allowed(url)


def test_github_cdn_is_allowed():
    allowed = updater.GitHubSource()._allowed
    assert allowed("https://release-assets.githubusercontent.com/github-production-release-asset/1?sig=2")
    assert allowed(f"https://github.com/{updater.REPO}/releases/download/v1.0.0/app.zip")


def test_foreign_redirect_is_refused(root, github):
    github.redirect = "http://evil.example/manifest.json"
    assert run_step(make(root, github))["error"] == "server"


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", "/evil.txt", "C:/evil.txt", "a\\..\\evil.txt",
                                  "run.py:stream", "nul", "a/CON.txt", "evil.", "a//b"])
def test_archive_cannot_escape_its_folder(tmp_path, name):
    archive = tmp_path / "a.zip"
    info = zipfile.ZipInfo("x")
    info.filename = name
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(info, b"1")
    with pytest.raises(updater.UpdateError) as error:
        updater.unpack(archive, tmp_path / "out" / "in", 1000)
    assert error.value.code == "unpack"
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and p != archive]


def test_archive_with_link_or_bomb_is_refused(tmp_path):
    archive = tmp_path / "a.zip"
    link = zipfile.ZipInfo("link")
    link.external_attr = 0o120777 << 16
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(link, "C:/Windows")
    with pytest.raises(updater.UpdateError):
        updater.unpack(archive, tmp_path / "one", 1000)
    archive.write_bytes(make_zip({"big": b"0" * 1_000_000}))
    with pytest.raises(updater.UpdateError):
        updater.unpack(archive, tmp_path / "two", 1000)


@pytest.mark.parametrize("change", [
    {"version": "1.1"}, {"version": "../1.1.0"}, {"schema": 2}, {"components": []},
    {"file": "../app.zip"}, {"file": "https://evil.example/x"}, {"tag": "v1/../x"}, {"sha256": "0"}, {"size": -1},
    {"size": 3 * 1024**3}, {"size": True}, {"name": "../x"},
])
def test_bad_manifest_is_refused(github, change):
    body = github.release("1.1.0")
    (body if set(change) & {"version", "schema", "components"} else body["components"][0]).update(change)
    with pytest.raises(updater.UpdateError) as error:
        updater.parse_manifest(json.dumps(body).encode())
    assert error.value.code == "manifest"


def test_archive_with_other_version_is_refused(root, github):
    github.release("1.1.0", app=app_zip("1.0.9"))
    assert run_step(make(root, github))["error"] == "unpack"


def test_newer_launcher_needs_the_installer(root, github):
    github.release("1.1.0", launcher=launcher.PROTOCOL + 1)
    state = run_step(make(root, github))
    assert state["error"] == "launcher" and state["available"] and github.downloads() == []


# ---------- понижение и отзыв ----------

def test_downgrade_is_refused_by_updater_and_launcher(root, github):
    github.release("0.9.0")
    state = run_step(make(root, github))
    assert not state["available"] and not state["pending"] and github.downloads() == []
    updater.stage(root, updater.parse_manifest(json.dumps(github.release("0.9.0")).encode()), source(github), False)
    launcher.update_state(root, lambda s: s.update(pending="0.9.0"))
    assert launcher.switch(root)["active"] == "1.0.0"


def test_withdrawn_release_is_not_installed(root, github):
    github.release("1.1.0")
    item = make(root, github)
    assert run_step(item)["pending"] == "1.1.0"
    github.release("1.0.0")
    assert run_step(item)["pending"] == ""


# ---------- когда нельзя ----------

@pytest.mark.parametrize("reason", ["recording", "notes", "sending"])
def test_nothing_is_downloaded_or_installed_while_busy(root, github, reason):
    github.release("1.1.0")
    busy = [reason]
    item = make(root, github, busy=lambda: busy[0])
    state = run_step(item)
    assert state["stage"] == "paused" and state["available"] and state["blocked"] == reason
    assert github.downloads() == []
    busy[0] = ""
    item.step()  # без новой проверки
    assert item.state()["stage"] == "ready"
    busy[0] = reason
    assert item.install_now() == reason


def test_recording_interrupts_download_and_it_continues_later(root, github):
    github.release("1.1.0", runtime=make_zip({"pythonw.exe": os.urandom(2_000_000)}))
    asked = []

    def busy() -> str:
        asked.append(1)
        return "recording" if 4 < len(asked) < 20 else ""

    item = make(root, github, busy=busy)
    item.check_now()
    item.step()
    assert item._stage == "paused"
    kept = sum(p.stat().st_size for p in (root / "downloads").iterdir())
    assert kept > 0
    asked.extend([1] * 30)
    item.step()
    assert item.state()["stage"] == "ready"
    assert f"bytes={kept}-" in [r for _, r in github.requests]


LESSON = {"days": [0], "start": "09:00", "end": "10:30"}  # понедельник


@pytest.mark.parametrize("clock, near", [("08:29", False), ("08:31", True), ("10:29", True), ("10:31", False)])
def test_lesson_soon_blocks_update(root, github, clock, near):
    now = datetime.fromisoformat(f"2026-12-21 {clock}")
    item = make(root, github, lessons=lambda: [LESSON], now=lambda: now)
    assert item.blocked() == ("lesson" if near else "")
    assert launcher.lesson_near([{"days": [1], "start": "00:10", "end": "01:00"}],
                                datetime.fromisoformat("2026-12-21 23:50"))  # урок сразу после полуночи


def test_lessons_are_left_for_the_launcher(root, github):
    make(root, github, lessons=lambda: [{**LESSON, "name": "Матан", "link": "x"}]).step()
    assert launcher.read_state(root)["lessons"] == [LESSON]


def test_manual_mode_only_tells(root, github):
    github.release("1.1.0")
    item = make(root, github, auto=lambda: False)
    state = run_step(item)
    assert state["available"] and not state["pending"] and github.downloads() == []
    item.check_now(download_too=True)
    item.step()
    assert item.state()["pending"] == "1.1.0"


def test_restart_button_starts_the_permanent_launcher(root, github, monkeypatch):
    item = make(root, github)
    assert item.install_now() == "nothing"
    launcher.update_state(root, lambda s: s.update(pending="1.1.0"))
    started = []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda cmd, **_: started.append(cmd))
    assert item.install_now() == ""
    assert started == [[str(root / "boot" / "pythonw.exe"), str(root / "boot" / "launcher.py"), "--wait-exit"]]


# ---------- папка с git и --editable ----------

def test_git_checkout_only_hears_about_new_version(tmp_path, github):
    package = tmp_path / "repo" / "smart_overlay"
    package.mkdir(parents=True)
    (tmp_path / "repo" / ".git").mkdir()
    before = sorted(tmp_path.rglob("*"))
    assert updater.managed_root(package) is None
    github.release("1.1.0")
    item = make(updater.managed_root(package), github)
    item.check_now(download_too=True)
    item.step()
    item.confirm()
    state = item.state()
    assert state["available"] and state["latest"] == "1.1.0" and not state["managed"] and not state["pending"]
    assert github.downloads() == [] and item.install_now() == "nothing"
    assert sorted(tmp_path.rglob("*")) == before


def test_this_very_folder_is_never_updated():
    assert updater.managed_root() is None  # здесь git или --editable


def test_managed_folder_is_recognised_unless_git_appears(root):
    package = root / "versions" / "1.0.0" / "smart_overlay"
    assert updater.managed_root(package) == root.resolve()
    for place in (root, package.parent):
        (place / ".git").write_text("gitdir: x")
        assert updater.managed_root(package) is None
        (place / ".git").unlink()
    (root / "boot" / "launcher.py").unlink()
    assert updater.managed_root(package) is None


# ---------- выключение ПК на любом шаге ----------

class PowerLoss(BaseException):
    pass


def test_update_survives_power_loss_at_every_step(tmp_path, github, monkeypatch):
    """Обрываем обновление на каждой записи на диск по очереди. Прежняя версия всегда цела, а следующий запуск
    доводит дело до конца."""
    real = {name: getattr(os, name) for name in ("replace", "rename", "fsync", "unlink", "mkdir")}
    step = 0
    while True:
        step += 1
        root = tmp_path / str(step)
        (root / "boot").mkdir(parents=True)
        updater.stage(root, updater.parse_manifest(json.dumps(github.release("1.0.0")).encode()), source(github), False)
        launcher.update_state(root, lambda s: s.update(active="1.0.0"))
        github.release("1.1.0", runtime="runtime-2")
        left = [step]
        dead = []

        def wrap(name):
            def call(*args, **kwargs):
                left[0] -= 1
                if left[0] <= 0:  # «ПК выключен»: ни одна следующая операция тоже не выполнится
                    dead.append(name)
                    raise PowerLoss
                return real[name](*args, **kwargs)
            return call

        item = make(root, github)
        item.check_now()
        with monkeypatch.context() as patch, contextlib.suppress(PowerLoss):
            for name in real:
                patch.setattr(os, name, wrap(name))
            item.step()
            launcher.switch(root)
        if not dead:
            break
        state = launcher.read_state(root)
        assert launcher.version_info(root, state["active"]), step
        assert state["pending"] == "" or launcher.version_info(root, state["pending"]), step
        item = make(root, github)
        item.check_now()
        item.step()
        launcher.switch(root)
        state = launcher.read_state(root)
        assert state["active"] == "1.1.0" and state["previous"] == "1.0.0" and state["trial"], step
    assert step > 15  # обрывали действительно на разных шагах


def test_unused_versions_are_removed_but_not_the_previous_one(root, github):
    for version, runtime in (("1.1.0", "runtime-2"), ("1.2.0", "runtime-3")):
        github.release(version, runtime=runtime)
        item = make(root, github, version=launcher.read_state(root)["active"])
        run_step(item)
        launcher.switch(root)
        make(root, github, version=version).confirm()
    make(root, github, version="1.2.0")._tidy()
    assert sorted(p.name for p in (root / "versions").iterdir()) == ["1.1.0", "1.2.0"]
    assert len(list((root / "components").glob("runtime-*"))) == 2


# ---------- загрузчик ----------

@pytest.fixture
def staged(root, github):
    github.release("1.1.0")
    run_step(make(root, github))
    return root


class FakeApp:
    """Запускает вместо программы маленький Python-скрипт — настоящим процессом."""

    GOOD = "launcher.update_state(root, lambda s: s.update(trial=None)); time.sleep(1)"

    def __init__(self, **scripts):
        self.scripts = {key.replace("v", "").replace("_", "."): code for key, code in scripts.items()}
        self.started: list[tuple[str, list[str]]] = []

    def __call__(self, root, version, args):
        self.started.append((version, args))
        code = (f"import sys, time; sys.path.insert(0, {str(Path(launcher.__file__).parent)!r}); import launcher; "
                f"from pathlib import Path; root = Path({str(root)!r}); lock = launcher.FileLock(root / 'run.lock'); "
                f"lock.acquire(); {self.scripts.get(version, 'time.sleep(1)')}")
        return subprocess.Popen([sys.executable, "-c", code])

    @property
    def versions(self):
        return [version for version, _ in self.started]


def test_new_version_starts_and_confirms(staged):
    app = FakeApp(v1_1_0=FakeApp.GOOD)
    launcher.launch(staged, ["--settings"], start=app).wait()
    state = launcher.read_state(staged)
    assert app.started == [("1.1.0", ["--settings"])]
    assert state["active"] == "1.1.0" and state["trial"] is None and state["pending"] == ""


def test_crashing_version_is_rolled_back_and_never_returns(staged, github):
    app = FakeApp(v1_1_0="sys.exit(3)")
    launcher.launch(staged, [], start=app).wait()
    state = launcher.read_state(staged)
    assert app.versions == ["1.1.0", "1.0.0"]
    assert state["active"] == "1.0.0" and state["bad"] == ["1.1.0"] and state["failure"]["reason"] == "exit 3"
    item = make(staged, github)
    github.requests.clear()
    assert run_step(item)["bad"] and github.downloads() == []
    assert item.take_failure()["version"] == "1.1.0" and item.take_failure() is None
    github.release("1.1.1")  # исправленная — ставится
    assert run_step(item)["pending"] == "1.1.1"


def test_hanging_version_is_killed_and_rolled_back(staged):
    app = FakeApp(v1_1_0="time.sleep(60)")
    launcher.launch(staged, [], start=app, timeout=1.5).wait()
    assert app.versions == ["1.1.0", "1.0.0"]
    assert launcher.read_state(staged)["failure"]["reason"] == "timeout"


def test_power_loss_during_trial_does_not_condemn_the_version(staged):
    """ПК выключили на испытании: версия получает ещё попытки, но не бесконечно."""
    for _ in range(launcher.TRIAL_ATTEMPTS):
        app = FakeApp(v1_1_0="sys.exit(0)")  # закрылась, не подтвердив, — как и при выключении
        launcher.launch(staged, [], start=app)
        assert app.versions == ["1.1.0"]
    app = FakeApp()
    launcher.launch(staged, [], start=app).wait()
    assert app.versions == ["1.0.0"] and launcher.read_state(staged)["bad"] == ["1.1.0"]


def test_launch_for_a_lesson_keeps_the_proven_version(staged):
    app = FakeApp()
    launcher.launch(staged, ["--background"], start=app).wait()
    launcher.update_state(staged, lambda s: s.update(lessons=[LESSON]))
    launcher.launch(staged, [], now=datetime.fromisoformat("2026-12-21 08:45"), start=app).wait()
    assert app.versions == ["1.0.0", "1.0.0"] and launcher.read_state(staged)["pending"] == "1.1.0"


def test_running_program_is_never_switched(staged):
    lock = launcher.FileLock(staged / launcher.RUN_LOCK)
    assert lock.acquire()
    try:
        app = FakeApp()
        launcher.launch(staged, [], start=app).wait()
        assert app.versions == ["1.0.0"] and launcher.read_state(staged)["pending"] == "1.1.0"
    finally:
        lock.release()


def test_restart_waits_until_the_program_closes(staged):
    lock = launcher.FileLock(staged / launcher.RUN_LOCK)
    lock.acquire()
    closed = []

    def close():
        closed.append(time.monotonic())
        lock.release()

    threading.Timer(0.7, close).start()
    app = FakeApp(v1_1_0=FakeApp.GOOD)
    launcher.launch(staged, [], wait_exit=True, start=app).wait()
    assert closed and app.versions == ["1.1.0"]


def test_damaged_state_is_rebuilt_from_folders(staged):
    (staged / "state.json").write_text("{", encoding="utf-8")
    state = launcher.read_state(staged)
    assert state["active"] == "1.1.0" and state["previous"] == "1.0.0" and state["trial"]


def test_damaged_version_falls_back_to_previous(staged):
    launcher.launch(staged, [], start=FakeApp(v1_1_0=FakeApp.GOOD)).wait()
    (staged / "versions" / "1.1.0" / "version.json").unlink()
    app = FakeApp()
    launcher.launch(staged, [], start=app).wait()
    assert app.versions == ["1.0.0"]


def test_command_ignores_foreign_python_settings(root, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "C:\\чужое")
    cmd, env = launcher.command(root, "1.0.0", ["--background"])
    assert cmd[0].endswith("pythonw.exe") and cmd[1] == str(root / "versions" / "1.0.0" / "run.py")
    assert cmd[2:] == ["--background"] and "PYTHONPATH" not in env

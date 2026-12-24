"""Сборка релиза: части программы в zip, манифест и установщик.

    python release/build.py plan                       — нужен ли релиз (для GitHub Actions)
    python release/build.py build --out ПАПКА          — собрать всё, что изменилось с прошлого релиза
    python release/build.py build --out ПАПКА --local  — то же без оглядки на GitHub; cuBLAS — только с --cublas
    python release/build.py fetch ПАПКА                — докачать к файлам релиза части из прежних, для smoke.py

Части и их «ключи»: ключ считается из всего, что входит в часть (версия Python, списки библиотек с хэшами, версия
Electron, RECIPE). Ключ не изменился с прошлого релиза — часть не собирается, манифест указывает на файл прежнего
релиза, и у пользователей она уже есть. Поэтому прежние релизы удалять нельзя.

Нужен Python 3.14 (архивы сжаты Zstandard) и Node.js.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tomllib
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
sys.path.insert(0, str(PROJECT / "smart_overlay"))  # не пакет: его __init__ может обрасти зависимостями
import launcher  # noqa: E402
import updater  # noqa: E402

PYTHON_VERSION = "3.14.11"
PYTHON_SHA256 = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"
PYTHON_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
RECIPE = {"runtime": 1, "electron": 1, "cublas": 1}  # увеличить, если поменялась сама сборка части
SETUP_NAME, SETUP_EXE = "SmartOverlay-Setup.zip", "SmartOverlay-Setup.exe"
PATH_LIMIT = 150  # вместе с C:\Users\…\AppData\Local\Programs\SmartOverlay\components\… должно быть меньше 260

# Не нужно программе: окна на Electron, от Qt — только Core, Gui и Widgets
QT_EXTRA = ("qml", "translations", "metatypes", "resources", "typesystems", "include", "lib", "scripts", "support",
            "*.exe", "Qt6Quick*", "Qt6Qml*", "Qt6Designer*", "Qt6Labs*", "QtQuick*", "QtQml*", "QtDesigner*",
            "opengl32sw.dll", "plugins/qmltooling", "plugins/qmllint", "plugins/qmlls", "plugins/designer")
MSVC = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "msvcp140_codecvt_ids.dll", "vcomp140.dll")
LOCALES = ("en-US.pak", "ru.pak", "uk.pak")


def project_version() -> str:
    version = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    launcher.parse_version(version)
    code = (PROJECT / "smart_overlay" / "__init__.py").read_text(encoding="utf-8")
    if f'__version__ = "{version}"' not in code:
        raise SystemExit(f"В smart_overlay/__init__.py не та версия, что в pyproject.toml ({version})")
    return version


def previous_manifest() -> dict | None:
    """Манифест последнего релиза; None — релизов ещё нет. Нет сети — ошибка, а не «релизов нет»."""
    try:
        data = updater.GitHubSource().manifest()
    except updater.UpdateError as e:
        if e.code == "none":
            return None
        raise
    updater.parse_manifest(data)
    return json.loads(data)


def plan() -> None:
    version, previous = project_version(), previous_manifest()
    last = previous["version"] if previous else ""
    release = not last or launcher.parse_version(version) > launcher.parse_version(last)
    print(f"Версия {version}, последний релиз {last or '—'}: " + ("выпускаем" if release else "релиз не нужен"))
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"version={version}\nrelease={'true' if release else 'false'}\n")


# ---------- ключи ----------

def _electron_lock() -> dict:
    return json.loads((PROJECT / "electron" / "package-lock.json").read_text(encoding="utf-8"))["packages"]


def keys() -> dict[str, str]:
    electron = _electron_lock()["node_modules/electron"]
    inputs = {
        "runtime": [PYTHON_SHA256, (HERE / "requirements.txt").read_text(encoding="utf-8"), QT_EXTRA, MSVC],
        "electron": [electron["version"], electron["integrity"], LOCALES],
        "cublas": [(HERE / "cublas.txt").read_text(encoding="utf-8")],
    }
    return {name: hashlib.sha256(json.dumps([RECIPE[name], *value]).encode()).hexdigest()[:16]
            for name, value in inputs.items()}


# ---------- сборка частей ----------

def python_archive(cache: Path) -> bytes:
    path = cache / f"python-{PYTHON_VERSION}.zip"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(PYTHON_URL, timeout=60) as response:
            path.write_bytes(response.read())
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != PYTHON_SHA256:
        path.unlink()
        raise SystemExit("Python с python.org не совпал с закреплённой контрольной суммой")
    return data


def _pip(requirements: str, target: Path) -> None:
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile",
                    "--require-hashes", "--no-deps", "--only-binary", ":all:", "--platform", "win_amd64",
                    "--python-version", "3.14", "--implementation", "cp", "--target", str(target),
                    "-r", str(HERE / requirements)], check=True)


def build_runtime(folder: Path, cache: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(python_archive(cache))) as bundle:
        bundle.extractall(folder)
    site = folder / "Lib" / "site-packages"
    _pip("requirements.txt", site)
    # Этот файл отключает PYTHONPATH, реестр и папку пользователя: чужой Python на ПК не мешает
    next(folder.glob("python*._pth")).write_text(
        "\n".join([next(folder.glob("python3*.zip")).name, ".", "Lib/site-packages"]) + "\n", encoding="utf-8")
    qt = site / "PySide6"
    for name in MSVC:  # на свежей Windows их может не быть, а ctranslate2 и onnxruntime без них не загрузятся
        shutil.copy2(qt / name, folder / name)
    for pattern in QT_EXTRA:
        for path in qt.glob(pattern):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    shutil.rmtree(site / "bin", ignore_errors=True)
    for path in site.rglob("*.pyi"):
        path.unlink()


def npm(args: list[str], cwd: Path) -> None:
    subprocess.run([shutil.which("npm") or "npm", *args, "--no-fund", "--no-audit", "--loglevel=error"], cwd=cwd,
                   check=True)


def install_node_modules(work: Path) -> Path:
    """electron/node_modules по package-lock.json — в стороне от рабочей папки проекта."""
    work.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "package-lock.json"):
        shutil.copy2(PROJECT / "electron" / name, work / name)
    npm(["ci", "--ignore-scripts"], work)
    return work / "node_modules"


def build_electron(folder: Path, modules: Path) -> None:
    # install.js самого пакета electron скачивает программу и сверяет её с контрольными суммами из пакета
    subprocess.run(["node", "install.js"], cwd=modules / "electron", check=True)
    shutil.copytree(modules / "electron" / "dist", folder, dirs_exist_ok=True)
    if not (folder / "electron.exe").is_file():
        raise SystemExit("electron.exe не скачался")
    for path in (folder / "locales").iterdir():
        if path.name not in LOCALES:
            path.unlink()


def build_cublas(folder: Path) -> None:
    _pip("cublas.txt", folder)


def build_app(folder: Path, modules: Path) -> None:
    skip = shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", "package-lock.json")
    shutil.copytree(PROJECT / "smart_overlay", folder / "smart_overlay", ignore=skip)
    shutil.copytree(PROJECT / "electron", folder / "electron", ignore=skip)
    shutil.copy2(HERE / "run.py", folder / "run.py")
    packages = _electron_lock()
    wanted = [name for name in packages[""]["dependencies"] if name != "electron"]
    done = set()
    while wanted:
        name = wanted.pop()
        if name not in done:
            done.add(name)
            shutil.copytree(modules / name, folder / "electron" / "node_modules" / name)
            wanted += packages[f"node_modules/{name}"].get("dependencies", {})


# ---------- упаковка ----------

def pack(folder: Path, archive: Path) -> dict:
    total = 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_ZSTANDARD, compresslevel=15) as bundle:
        for path in sorted(folder.rglob("*")):
            name = path.relative_to(folder).as_posix()
            if len(name) > PATH_LIMIT:
                raise SystemExit(f"Слишком длинный путь для Windows: {name}")
            updater._member_path(folder, name)  # распаковщик примет такое имя?
            if path.is_file():
                total += path.stat().st_size
                bundle.write(path, name)
    with open(archive, "rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return {"file": archive.name, "size": archive.stat().st_size, "sha256": digest, "unpacked": total}


def build_setup(folder: Path, cache: Path) -> None:
    """Установщик: маленький Python (он же потом запускает программу) и три файла из этого репозитория."""
    boot = folder / "boot"
    with zipfile.ZipFile(io.BytesIO(python_archive(cache))) as bundle:
        bundle.extractall(boot)
    for path in (PROJECT / "smart_overlay" / "launcher.py", PROJECT / "smart_overlay" / "updater.py",
                 HERE / "installer.py", PROJECT / "smart_overlay" / "assets" / "icon.ico"):
        shutil.copy2(path, boot / path.name)
    certificates = cache / "certifi"
    if not certificates.exists():
        line = next(x for x in (HERE / "requirements.txt").read_text(encoding="utf-8").splitlines()
                    if x.startswith("certifi=="))
        listing = cache / "certifi.txt"
        listing.write_text(line + "\n", encoding="utf-8")
        _pip(str(listing), certificates)
    shutil.copy2(certificates / "certifi" / "cacert.pem", boot / "cacert.pem")
    text = (HERE / "install.cmd").read_text(encoding="utf-8")
    (folder / "Install Smart Overlay.cmd").write_text(text, encoding="utf-8", newline="\r\n")


def build(out: Path, local: bool, cublas: bool, fetch: bool) -> None:
    version = project_version()
    tag = f"v{version}"
    previous = None if local else previous_manifest()
    old = {p["name"]: p for p in previous["components"]} if previous else {}
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"Папка {out} не пуста")
    work, files = out / "work", out / "files"
    cache = work / "cache"
    for folder in (work, files, cache):
        folder.mkdir(parents=True)

    wanted = keys()
    reuse = {name: old[name] for name in wanted if name in old and old[name].get("key") == wanted[name]}
    if local and not cublas:
        del wanted["cublas"]
    fresh = [name for name in wanted if name not in reuse]
    print("Собираем:", ", ".join(["app", *fresh]), "| из прежних релизов:", ", ".join(reuse) or "—", flush=True)

    python_archive(cache)
    modules = install_node_modules(work / "npm")
    build_app(work / "app", modules)
    steps = {"runtime": lambda: build_runtime(work / "runtime", cache),
             "electron": lambda: build_electron(work / "electron", modules),
             "cublas": lambda: build_cublas(work / "cublas")}

    def make(name: str) -> dict:
        if name in steps:
            steps[name]()
        part = {"name": name, "tag": tag, **pack(work / name, files / f"{name}-{version}.zip")}
        if name in wanted:
            part["key"] = wanted[name]
        if name == "cublas":
            part["when"] = "nvidia"
        print(f"  {name}: {part['size'] / 1e6:.1f} МБ, на диске {part['unpacked'] / 1e6:.0f} МБ", flush=True)
        return part

    with ThreadPoolExecutor() as pool:  # распаковка и сжатие отпускают GIL
        parts = {part["name"]: part for part in pool.map(make, ["app", *fresh])}
    parts.update(reuse)
    manifest = {"schema": 1, "version": version, "launcher": launcher.PROTOCOL,
                "components": [parts[name] for name in ("app", "runtime", "electron", "cublas") if name in parts]}
    data = json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
    checked = updater.parse_manifest(data)
    (files / updater.MANIFEST).write_bytes(data)

    build_setup(work / "setup", cache)
    pack_setup(work / "setup", files / SETUP_NAME)
    build_setup_exe(files / SETUP_NAME, files / SETUP_EXE)
    print(f"  установщик: {(files / SETUP_NAME).stat().st_size / 1e6:.1f} МБ")
    (out / "upload.txt").write_text("\n".join(sorted(p.name for p in files.iterdir())) + "\n", encoding="utf-8")

    if fetch:
        fetch_reused(files, checked, work / "reused")


def fetch_reused(files: Path, manifest: dict, work: Path) -> None:
    """Для проверочного запуска нужны и части из прежних релизов; cuBLAS без видеокарты не проверить."""
    for part in manifest["components"]:
        if not part["when"] and not (files / part["file"]).exists():
            os.replace(updater.download(updater.GitHubSource(), part, work), files / part["file"])


def pack_setup(folder: Path, archive: Path) -> None:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:  # его открывает Проводник
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(folder).as_posix())


def build_setup_exe(archive: Path, target: Path) -> None:
    """Тот же установщик одним файлом: архив внутри setup.cs. Компилятор — из самой Windows."""
    framework = Path(os.environ["SystemRoot"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319"
    subprocess.run([str(framework / "csc.exe"), "/nologo", "/target:exe", "/platform:anycpu", "/optimize+",
                    "/codepage:65001", "/warnaserror+", f"/out:{target}", f"/resource:{archive},setup.zip",
                    f"/win32icon:{PROJECT / 'smart_overlay' / 'assets' / 'icon.ico'}",
                    f"/win32manifest:{HERE / 'setup.manifest'}", "/reference:System.IO.Compression.dll",
                    "/reference:System.Windows.Forms.dll", str(HERE / "setup.cs")], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan")
    make = commands.add_parser("build")
    make.add_argument("--out", type=Path, required=True)
    make.add_argument("--local", action="store_true", help="не смотреть на прошлый релиз")
    make.add_argument("--cublas", action="store_true", help="с --local: собрать и cuBLAS")
    make.add_argument("--fetch-reused", action="store_true", help="скачать и неизменившиеся части — для smoke.py")
    more = commands.add_parser("fetch")
    more.add_argument("files", type=Path)
    args = parser.parse_args()
    if args.command == "plan":
        plan()
    elif args.command == "fetch":
        files = args.files.resolve()
        fetch_reused(files, updater.parse_manifest((files / updater.MANIFEST).read_bytes()), files / "reused")
    else:
        build(args.out.resolve(), args.local, args.cublas, args.fetch_reused)


if __name__ == "__main__":
    main()

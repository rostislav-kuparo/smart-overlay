"""Первое, что выполняется в установленной программе: показать Python папки этой версии и запустить её.

Лежит в versions/<версия>/run.py, запускает его boot/launcher.py. Здесь же берётся run.lock — по нему загрузчик знает,
что программа работает и версию менять нельзя. Windows освобождает его сама, чем бы программа ни закончилась.
"""

import json
import os
import sys
from pathlib import Path

HOME = Path(__file__).resolve().parent
ROOT = HOME.parent.parent


def main() -> None:
    parts = {p["name"]: ROOT / "components" / p["dir"]
             for p in json.loads((HOME / "version.json").read_text(encoding="utf-8"))["components"]}
    sys.path.insert(0, str(HOME))
    if "cublas" in parts and parts["cublas"].is_dir():
        sys.path.append(str(parts["cublas"]))  # transcriber.py находит cuBLAS через `import nvidia`
    os.environ["SMART_OVERLAY_ELECTRON"] = str(parts["electron"] / "electron.exe")
    os.environ["SMART_OVERLAY_BOOT"] = str(ROOT / "boot")

    from smart_overlay import launcher

    main.lock = launcher.FileLock(ROOT / launcher.RUN_LOCK)  # ссылка — чтобы файл не закрылся
    main.lock.acquire(timeout=1)  # занят — программа уже работает, этот экземпляр только передаст ей просьбу

    from smart_overlay.__main__ import main as start

    start()


if __name__ == "__main__":
    main()

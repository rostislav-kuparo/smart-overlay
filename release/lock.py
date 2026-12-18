"""Пересобирает списки библиотек с точными версиями и хэшами: requirements.txt (Python-часть), cublas.txt и
requirements-test.txt (только для тестов на GitHub).

    .venv\\Scripts\\python.exe release\\lock.py            — версии, которые стоят в этом окружении (проверены в работе)
    .venv\\Scripts\\python.exe release\\lock.py --upgrade  — самые новые

Запускать, когда в pyproject.toml поменялись зависимости (об этом напомнит tests/test_release.py).
"""

import json
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent

def resolve(requirements: list[str], constraints: str) -> str:
    with tempfile.TemporaryDirectory() as folder:
        limits = Path(folder) / "constraints.txt"
        limits.write_text(constraints, encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet", "--report", "-",
             "--only-binary", ":all:", "--platform", "win_amd64", "--python-version", "3.14", "--implementation", "cp",
             "--target", folder, "-c", str(limits), *requirements],
            check=True, capture_output=True, text=True, encoding="utf-8")
    lines = []
    for item in json.loads(done.stdout)["install"]:
        info = item["metadata"]
        digest = item["download_info"]["archive_info"]["hashes"]["sha256"]
        lines.append(f"{info['name'].lower().replace('_', '-')}=={info['version']} --hash=sha256:{digest}")
    return "\n".join(sorted(lines)) + "\n"


def main() -> None:
    project = tomllib.loads((HERE.parent / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    constraints = ""
    if "--upgrade" not in sys.argv:
        frozen = subprocess.run([sys.executable, "-m", "pip", "freeze", "--exclude-editable"], check=True,
                                capture_output=True, text=True).stdout
        constraints = "\n".join(line for line in frozen.splitlines() if "==" in line)
    extras = project["optional-dependencies"]
    for name, wanted in (("requirements.txt", project["dependencies"]), ("cublas.txt", extras["nvidia"]),
                         ("requirements-test.txt", extras["dev"])):
        text = resolve(wanted, constraints)
        (HERE / name).write_text(text, encoding="utf-8", newline="\n")
        print(f"{name}: {len(text.splitlines())} библиотек")


if __name__ == "__main__":
    main()

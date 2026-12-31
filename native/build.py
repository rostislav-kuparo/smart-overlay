"""Собирает smart_overlay/assets/tinyasr.dll из исходников tinyasr по закреплённому коммиту. Подробности — README.md.

    .venv\\Scripts\\python.exe native\\build.py
"""

import hashlib
import os
import shutil
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CRATE = HERE / "tinyasr"
COMMIT = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
SOURCE = f"https://raw.githubusercontent.com/dkaraush/tinyasr/{COMMIT}/"
FILES = ["Cargo.toml", "LICENSE", *(f"src/{name}.rs" for name in (
    "compat", "context", "fbank", "ffi", "file", "kernels", "lib", "model", "no_std_runtime", "onnx", "par", "pool",
    "session", "text", "tinypar", "vad", "zapformer", "lid/ffi", "lid/gemm", "lid/mod"))]
SHA256 = "a4ef09c12750032df6c5b8fb15044e68d3663f3c851deba111b39ddf092ae12a"  # всех файлов подряд


def fetch(folder: Path) -> None:
    def get(name: str) -> bytes:
        with urllib.request.urlopen(SOURCE + name, timeout=60) as response:
            return response.read()

    with ThreadPoolExecutor(8) as pool:
        contents = list(pool.map(get, FILES))
    digest = hashlib.sha256(b"".join(contents)).hexdigest()
    if digest != SHA256:
        raise SystemExit(f"Исходники движка не те: {digest}")
    shutil.rmtree(folder, ignore_errors=True)
    for name, content in zip(FILES, contents):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(content)


def main() -> None:
    fetch(CRATE / "engine")
    # Среда выполнения C — внутри DLL: на чистой Windows vcruntime140.dll нет. Пути сборки в файл не попадают
    subprocess.run(["cargo", "build", "--release", "--locked"], cwd=CRATE, check=True,
                   env={**os.environ, "CARGO_ENCODED_RUSTFLAGS": "\x1f".join(
                       ["-C", "target-feature=+crt-static", f"--remap-path-prefix={CRATE}=.",
                        f"--remap-path-prefix={Path.home()}=~"])})
    target = Path(os.environ.get("CARGO_TARGET_DIR") or CRATE / "target")
    result = HERE.parent / "smart_overlay" / "assets" / "tinyasr.dll"
    shutil.copy2(target / "release" / "tinyasr.dll", result)
    shutil.copy2(CRATE / "engine" / "LICENSE", result.with_name("tinyasr.LICENSE.txt"))
    print(result, result.stat().st_size)


if __name__ == "__main__":
    main()

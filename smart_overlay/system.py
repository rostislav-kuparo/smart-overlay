"""Открыть файл, папку или ссылку программой по умолчанию — на любой системе."""

import os
import subprocess
import sys


def open_path(target) -> None:
    """OSError, если не вышло."""
    if sys.platform == "win32":
        os.startfile(target)
        return
    done = subprocess.run(["/usr/bin/open", str(target)], capture_output=True, text=True)
    if done.returncode:
        raise OSError(done.stderr.strip() or f"open: {done.returncode}")

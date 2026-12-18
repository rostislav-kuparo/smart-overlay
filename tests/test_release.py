"""Сценарии выпуска: списки библиотек не отстали от pyproject.toml, а GitHub Actions настроены безопасно."""

import re
import tomllib
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
WORKFLOWS = PROJECT / ".github" / "workflows"


def test_locked_libraries_cover_the_dependencies():
    project = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    for name, dependencies in (("requirements.txt", project["dependencies"]), ("cublas.txt", extras["nvidia"]),
                               ("requirements-test.txt", extras["dev"])):
        lines = (PROJECT / "release" / name).read_text(encoding="utf-8").splitlines()
        locked = {re.sub(r"[-_.]+", "-", line.split("==")[0]).lower() for line in lines}
        wanted = {re.sub(r"[-_.]+", "-", re.match(r"[\w.-]+", d)[0]).lower() for d in dependencies}
        assert wanted <= locked, "запустите release/lock.py"
        assert all(re.fullmatch(r"[\w.-]+==[\w.+!-]+ --hash=sha256:[0-9a-f]{64}", line) for line in lines)
        assert name == "cublas.txt" or not any("nvidia" in line for line in lines)  # 915 МБ — не всем


def test_version_is_the_same_everywhere():
    version = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert f'__version__ = "{version}"' in (PROJECT / "smart_overlay" / "__init__.py").read_text(encoding="utf-8")


def test_actions_are_pinned_and_only_one_job_can_write():
    for path in WORKFLOWS.glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        for used in re.findall(r"uses:\s*(\S+)", text):
            assert used.startswith("./") or re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", used), used
        assert "pull_request_target" not in text
        assert re.search(r"^permissions:\n  contents: read$", text, re.M), path.name
    release = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "pull_request" not in release  # релиз — только после обновления main
    assert release.count("contents: write") == 1
    assert "write" not in (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")


def test_lock_names_match_between_launcher_and_run():
    text = (PROJECT / "release" / "run.py").read_text(encoding="utf-8")
    assert "launcher.RUN_LOCK" in text

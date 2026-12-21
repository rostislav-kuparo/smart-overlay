"""Задание Планировщика Windows: запустить Smart Overlay за пару минут до каждого урока и разбудить компьютер.

Одно задание на все уроки — по еженедельному триггеру на урок. Программа запускается с --background:
если она уже работает, второй экземпляр тихо выходит.
"""

import logging
import os
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from .schedule import Lesson

log = logging.getLogger(__name__)

TASK_NAME = "Smart Overlay — уроки"
LEAD_MIN = 2  # запуск раньше входа: загрузка модели распознавания занимает до минуты
DAY_TAGS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def launch_command() -> tuple[str, str, str]:
    """(программа, аргументы, рабочая папка) — тот же Python без консоли.

    У установленной программы — загрузчик: его путь не меняется при обновлениях, а путь к версии меняется.
    """
    if boot := os.environ.get("SMART_OVERLAY_BOOT"):
        return str(Path(boot) / "pythonw.exe"), f'"{Path(boot) / "launcher.py"}" --background', str(Path(boot).parent)
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return str(pythonw if pythonw.exists() else exe), "-m smart_overlay --background", str(Path(__file__).parent.parent)


def task_xml(lessons: list[Lesson], before_min: int, command: str, arguments: str, workdir: str,
             today: date | None = None) -> str:
    today = today or date.today()
    triggers = []
    for lesson in lessons:
        start = datetime.combine(today, lesson.start) - timedelta(minutes=before_min + LEAD_MIN)
        if start.date() != today:  # урок сразу после полуночи — запускаемся в полночь того же дня
            start = datetime.combine(today, datetime.min.time())
        days = "".join(f"<{DAY_TAGS[d]} />" for d in sorted(lesson.days))
        triggers.append(
            f"<CalendarTrigger><StartBoundary>{start:%Y-%m-%dT%H:%M:%S}</StartBoundary><Enabled>true</Enabled>"
            f"<ScheduleByWeek><WeeksInterval>1</WeeksInterval><DaysOfWeek>{days}</DaysOfWeek></ScheduleByWeek>"
            f"</CalendarTrigger>")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape("Запуск Smart Overlay к урокам по расписанию")}</Description></RegistrationInfo>
  <Triggers>{"".join(triggers)}</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>false</StartWhenAvailable>
    <WakeToRun>true</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments>
    <WorkingDirectory>{escape(workdir)}</WorkingDirectory></Exec></Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks.exe", *args], capture_output=True, text=True, errors="replace",
                          creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)


def apply(lessons: list[Lesson], enabled: bool, before_min: int) -> None:
    """Создаёт или обновляет задание; без уроков или с выключенным автозапуском — удаляет его."""
    if sys.platform != "win32":  # Планировщика нет: на Mac к началу урока программа должна быть запущена
        return
    if not enabled or not lessons:
        done = _schtasks("/Delete", "/TN", TASK_NAME, "/F")
        if done.returncode == 0:
            log.info("Задание автозапуска к урокам удалено")
        return
    xml = task_xml(lessons, before_min, *launch_command())
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "task.xml"
        path.write_text(xml, encoding="utf-16")
        done = _schtasks("/Create", "/TN", TASK_NAME, "/XML", str(path), "/F")
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout).strip() or f"schtasks: код {done.returncode}")
    log.info("Задание автозапуска к урокам обновлено: %d урок(ов)", len(lessons))

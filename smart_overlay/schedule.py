"""Расписание уроков: когда заходить на встречу и когда выходить. Без Qt и Windows — только время.

Урок в настройках: {"name", "days": [0..6] (0 — понедельник), "start": "ЧЧ:ММ", "end": "ЧЧ:ММ", "link", "preset"},
preset — id пресета.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
LINK_RE = re.compile(r"^(https://teams\.(microsoft|live)\.com/|msteams:)", re.IGNORECASE)


@dataclass(frozen=True)
class Lesson:
    index: int
    name: str
    days: frozenset[int]
    start: time
    end: time
    link: str = ""
    preset: str = ""


@dataclass(frozen=True)
class Occurrence:
    lesson: Lesson
    start: datetime
    end: datetime

    @property
    def key(self) -> str:
        """Одно занятие: урок + дата. По нему понятно, что на этот урок сегодня уже заходили."""
        return f"{self.lesson.index}:{self.start:%Y-%m-%d}"


def parse_time(text: str) -> time:
    match = TIME_RE.match(str(text).strip())
    if not match:
        raise ValueError(text)
    return time(int(match.group(1)), int(match.group(2)))


def parse(items: list[dict]) -> list[Lesson]:
    """Уроки из настроек; испорченные записи пропускаются (настройки проверяются при сохранении)."""
    lessons = []
    for index, item in enumerate(items):
        try:
            start, end = parse_time(item["start"]), parse_time(item["end"])
        except (KeyError, ValueError):
            continue
        days = frozenset(d for d in item.get("days", []) if isinstance(d, int) and 0 <= d <= 6)
        if days and end > start:
            lessons.append(Lesson(index, str(item.get("name", "")), days, start, end,
                                  str(item.get("link", "")).strip(), str(item.get("preset", ""))))
    return lessons


def on_day(lessons: list[Lesson], day: date) -> list[Occurrence]:
    return sorted((Occurrence(lesson, datetime.combine(day, lesson.start), datetime.combine(day, lesson.end))
                   for lesson in lessons if day.weekday() in lesson.days), key=lambda o: o.start)


def due(lessons: list[Lesson], now: datetime, before: timedelta) -> list[Occurrence]:
    """Уроки, на которые пора заходить: уже «за минуту до начала» и ещё не закончились."""
    return [o for o in on_day(lessons, now.date()) if o.start - before <= now < o.end]


def upcoming(lessons: list[Lesson], now: datetime, days: int = 7) -> Occurrence | None:
    """Ближайший урок, который ещё не закончился (для подсказки в трее)."""
    for offset in range(days + 1):
        for occurrence in on_day(lessons, now.date() + timedelta(days=offset)):
            if occurrence.end > now:
                return occurrence
    return None


def meeting_uri(link: str) -> str:
    """Ссылка на встречу → адрес, который открывает сразу приложение Teams, а не браузер."""
    link = link.strip()
    for prefix in ("https://teams.microsoft.com", "https://teams.live.com"):
        if link.lower().startswith(prefix):
            return "msteams:" + link[len(prefix):]
    return link


def clean_items(raw) -> list[dict]:
    """Уроки из окна настроек → записи для config.toml. ValueError(номер урока, что не так) — при ошибке."""
    if not isinstance(raw, list):
        raise ValueError((0, "invalid"))
    items = []
    for number, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError((number, "invalid"))
        name = str(item.get("name") or "").strip()[:80]
        days = sorted({int(d) for d in item.get("days") or [] if str(d).isdigit() and 0 <= int(d) <= 6})
        if not days:
            raise ValueError((number, "days"))
        try:
            start, end = parse_time(item.get("start", "")), parse_time(item.get("end", ""))
        except ValueError:
            raise ValueError((number, "time")) from None
        if end <= start:
            raise ValueError((number, "order"))
        link = str(item.get("link") or "").strip()
        if link and not LINK_RE.match(link):
            raise ValueError((number, "link"))
        items.append({"name": name, "days": days, "start": f"{start:%H:%M}", "end": f"{end:%H:%M}",
                      "link": link, "preset": str(item.get("preset") or "")})
    return items

from datetime import datetime, timedelta

import pytest

from smart_overlay import schedule

ITEMS = [
    {"name": "Вища математика", "days": [0, 2], "start": "09:25", "end": "10:55",
     "link": "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0?context=%7b%7d", "preset": "Матан"},
    {"name": "Фізкультура", "days": [0], "start": "13:30", "end": "15:00", "link": "", "preset": ""},
    {"name": "Сломанный", "days": [1], "start": "25:00", "end": "26:00"},
]
MONDAY = datetime(2026, 12, 7)


def test_parse_skips_broken_items():
    lessons = schedule.parse(ITEMS)
    assert [lesson.name for lesson in lessons] == ["Вища математика", "Фізкультура"]
    assert lessons[0].days == {0, 2} and lessons[0].index == 0


def test_due_one_minute_before_until_the_end():
    lessons = schedule.parse(ITEMS)
    minute = timedelta(minutes=1)
    assert schedule.due(lessons, MONDAY.replace(hour=9, minute=23), minute) == []
    found = schedule.due(lessons, MONDAY.replace(hour=9, minute=24), minute)
    assert [o.lesson.name for o in found] == ["Вища математика"]
    assert found[0].key == "0:2026-12-07" and found[0].end == MONDAY.replace(hour=10, minute=55)
    assert schedule.due(lessons, MONDAY.replace(hour=10, minute=54), minute)  # программу запустили посреди урока
    assert schedule.due(lessons, MONDAY.replace(hour=10, minute=55), minute) == []
    assert schedule.due(lessons, (MONDAY + timedelta(days=1)).replace(hour=9, minute=30), minute) == []


def test_upcoming_rolls_over_to_next_days():
    lessons = schedule.parse(ITEMS)
    assert schedule.upcoming(lessons, MONDAY.replace(hour=16)).start == datetime(2026, 12, 9, 9, 25)
    assert schedule.upcoming(lessons, MONDAY.replace(hour=10)).lesson.name == "Вища математика"  # идёт сейчас
    assert schedule.upcoming([], MONDAY) is None


def test_meeting_uri_opens_the_app():
    assert schedule.meeting_uri(ITEMS[0]["link"]).startswith("msteams:/l/meetup-join/19%3ameeting_abc")
    assert schedule.meeting_uri("msteams:/l/meetup-join/x") == "msteams:/l/meetup-join/x"


def test_clean_items():
    items = schedule.clean_items([{**ITEMS[0], "days": ["2", 0, 0, 9], "start": "9:25"}])
    assert items[0]["days"] == [0, 2] and items[0]["start"] == "09:25"
    for broken, reason in [({**ITEMS[1], "days": []}, "days"), ({**ITEMS[1], "start": "x"}, "time"),
                           ({**ITEMS[1], "end": "13:00"}, "order"), ({**ITEMS[1], "link": "https://evil.example"}, "link")]:
        with pytest.raises(ValueError) as error:
            schedule.clean_items([ITEMS[0], broken])
        assert error.value.args[0] == (2, reason)


# ---------- автозапуск и вход по расписанию ----------

def test_task_xml_wakes_before_each_lesson():
    from datetime import date

    from smart_overlay import autostart

    xml = autostart.task_xml(schedule.parse(ITEMS), 1, r"C:\venv\pythonw.exe", "-m smart_overlay --background",
                             r"E:\app & co", today=date(2026, 12, 9))
    assert xml.count("<CalendarTrigger>") == 2
    assert "<StartBoundary>2026-12-09T09:22:00</StartBoundary>" in xml  # 9:25 − 1 мин входа − 2 мин на запуск
    assert "<Monday /><Wednesday />" in xml and "<WakeToRun>true</WakeToRun>" in xml
    assert r"E:\app &amp; co" in xml and "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml


class FakeMeeting:
    def __init__(self):
        self.present = False

    def __call__(self):
        return (42 if self.present else None), False


@pytest.fixture
def automation(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from smart_overlay import autojoin

    QApplication.instance() or QApplication([])  # не QCoreApplication: после него любое окно роняет процесс
    meeting = FakeMeeting()
    monkeypatch.setattr(autojoin.lecture, "find_meeting_window", meeting)
    joined, left = [], []
    monkeypatch.setattr(autojoin.LessonAutomation, "_join", lambda self, occ: (joined.append(occ), self._busy.clear()))
    monkeypatch.setattr(autojoin.LessonAutomation, "_leave", lambda self: (left.append(1), self._busy.clear()))
    cfg = {"schedule": {"enabled": True, "join_before_min": 1, "record": True, "leave": True, "leave_after_min": 10,
                        "autostart": False, "lessons": ITEMS[:1]}}
    speech = {"at": 0.0}
    bot = autojoin.LessonAutomation(lambda: cfg, lambda: speech["at"])
    events = []
    bot.start_recording.connect(lambda title, preset: events.append(("start", title, preset)))
    bot.stop_recording.connect(lambda: events.append(("stop",)))
    return bot, meeting, joined, left, events, speech


def wait_idle(bot):
    for _ in range(100):
        if not bot._busy.is_set():
            return
        import time
        time.sleep(0.01)


def test_joins_once_and_leaves_after_silence(automation):
    import time

    bot, meeting, joined, left, events, speech = automation
    bot.tick(MONDAY.replace(hour=9, minute=23))
    assert events == [] and joined == []
    bot.tick(MONDAY.replace(hour=9, minute=24))
    wait_idle(bot)
    assert events == [("start", "Вища математика", "Матан")] and len(joined) == 1
    meeting.present = True
    speech["at"] = time.monotonic()  # после конца урока ещё говорят — не уходим
    bot.tick(MONDAY.replace(hour=10, minute=58))
    assert bot.current is not None and left == []
    speech["at"] = time.monotonic() - 200
    bot.tick(MONDAY.replace(hour=10, minute=59))
    wait_idle(bot)
    assert left == [1] and events[-1] == ("stop",) and bot.current is None
    bot.tick(MONDAY.replace(hour=10, minute=0))  # тот же урок в тот же день — второй раз не заходим
    assert len(joined) == 1


def test_meeting_closed_early_stops_recording(automation):
    import time

    bot, meeting, joined, left, events, speech = automation
    speech["at"] = time.monotonic()
    meeting.present = True
    bot.tick(MONDAY.replace(hour=9, minute=30))
    wait_idle(bot)
    bot.tick(MONDAY.replace(hour=9, minute=31))
    meeting.present = False
    bot.tick(MONDAY.replace(hour=10, minute=0))
    assert bot.current is not None  # одна пропущенная проверка — ещё не конец
    bot.tick(MONDAY.replace(hour=10, minute=1))
    assert bot.current is None and events[-1] == ("stop",) and left == []

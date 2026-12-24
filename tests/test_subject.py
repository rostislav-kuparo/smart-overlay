"""Старт и конец записи в Controller: один вход, окно выбора предмета, ожидание фраз, восстановление, настройки."""

import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QObject, QTimer

from smart_overlay import app as app_module
from smart_overlay import context_files, electron_ui, lecture, lecture_notes, subjects
from smart_overlay.app import Controller
from smart_overlay.config import ConfigStore, find_preset, new_preset
from smart_overlay.i18n import set_language
from tests.test_electron_ui import EventHost, qapp  # noqa: F401 — фикстура
from tests.test_journal import broken, events, no_screen


class FakePipeline:
    asr_model, asr_device = "small", "cpu"
    role = "speech"
    lecture_quiet = False
    loading = False

    def __init__(self, *args):
        self.calls = []
        self.drains = []
        self.left = 0

    def drain(self, token):
        self.drains.append(token)

    def pending(self, token):
        return self.left

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


def names(pipeline):
    return [call[0] for call in pipeline.calls]


@pytest.fixture
def ctl(qapp, tmp_path, monkeypatch):  # noqa: F811
    """Controller без окон, звука и настоящих настроек: всё на временных папках."""
    set_language("ru")
    monkeypatch.setattr(context_files, "CONTEXT_DIR", tmp_path / "files")
    monkeypatch.setattr(lecture, "MeetingGrabber", lambda: no_screen)
    meeting = {"name": ""}
    monkeypatch.setattr(lecture, "meeting_name", lambda: meeting["name"])
    store = ConfigStore(tmp_path / "config.toml")
    maths, ukrainian, physics = new_preset("Матан", subject_id="s-1"), new_preset("Укр Мова"), new_preset("Фізика")

    def setup(cfg):
        cfg["presets"].update(items=[maths, ukrainian, physics, new_preset("Спрятан", hidden=True)],
                              active=ukrainian["id"])
        cfg["lecture"].update(folder=str(tmp_path / "lessons"), interval_s=0.5, open_when_done=False)

    store.update(setup)
    c = Controller.__new__(Controller)
    QObject.__init__(c)
    c.store, c.pipeline, c.overlay, c._tray = store, FakePipeline(), MagicMock(), MagicMock()
    c.usage, c.glass, c.answers = MagicMock(), MagicMock(), {}
    c.telegram = MagicMock()
    c.telegram.queue.hold.return_value = c.telegram.can_draft.return_value = False
    c._share_queue = []
    c._tray_rebuild, c._lecture_timer = MagicMock(), MagicMock()
    c._drain_progress = {}
    c._drain_timer = QTimer(c, interval=10)
    c._drain_timer.timeout.connect(c._follow_drain)
    c.runtime = {"listening": True}
    c.lessons = SimpleNamespace(current=None)
    c.status = ("", "")
    c._lecture, c._draining, c._finishing, c._exiting = None, {}, {}, False
    c._auto_lecture = c._meeting_declined = False
    c._meeting_missing, c._lesson_preset, c._lesson_hint, c._offered = 0, None, "", None
    c._meetings = subjects.MeetingMemory(tmp_path / "meetings.json")
    c.host = EventHost()
    c.subject = electron_ui.ElectronSubject(c.host)
    c.subject.picked.connect(c._on_subject_picked)
    c._subject_timer = QTimer(c, singleShot=True, interval=60)
    c._subject_timer.timeout.connect(c._accept_subject)
    c.subject.dismissed.connect(lambda _: c._subject_timer.stop())
    c.offer, c.notice = electron_ui.ElectronCard(c.host, "offer"), electron_ui.ElectronCard(c.host, "notice")
    c.share = electron_ui.ElectronCard(c.host, "share")
    c.share.clicked.connect(c._on_share)
    c.share.dismissed.connect(lambda: c._on_share("later"))
    c.offer.clicked.connect(c._on_offer)
    c.offer.dismissed.connect(lambda: c._on_offer("later"))
    c.notice.clicked.connect(c._on_notice)
    c.notice.dismissed.connect(lambda: c._on_notice("ok"))
    c.meeting_checked.connect(c._on_meeting_checked)
    c.done = []
    c.lecture_done.connect(lambda *args: c.done.append(args))
    c.settings_changed.connect(c._apply)
    c.meeting, c.maths, c.ukrainian, c.physics = meeting, maths, ukrainian, physics
    c.root = tmp_path / "lessons"
    yield c
    for recorder in [c._lecture, *(r for r, _ in c._draining.values())]:
        if recorder is not None:
            recorder.stop()


def spin(qapp, condition, timeout=5.0):  # noqa: F811
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "не дождались"
        qapp.processEvents()
        time.sleep(0.01)


def window(ctl) -> dict | None:
    """Что сейчас показывает окно выбора."""
    last = [m for m in ctl.host.sent if m["type"] == "subject"]
    return last[-1] if last and last[-1]["action"] == "open" else None


def answer(ctl, value: str, action: str = "pick", recording: str = "") -> None:
    ctl.host.event.emit({"type": "subject_action", "action": action, "value": value,
                         "recording": recording or ctl._lecture.recording_id})


def subject(ctl) -> tuple:
    last = [e for e in events(ctl._lecture.folder) if e["type"] == "subject"][-1]
    assert last["preset_id"] == ctl._lecture.preset_id and last["source"] == ctl._lecture.subject_source
    return last["name"], last["source"]


# ---------- подсказка ----------

def test_suggestion_order(ctl):
    cfg, memory = ctl.store.get(), ctl._meetings
    memory.remember("Лекція  з фізики", ctl.physics["id"])
    memory.remember("Видалена", "нет такого")

    def hint(**kwargs):
        s = subjects.suggest(cfg, memory, **kwargs)
        return s.preset["name"] if s.preset else None, s.source

    assert hint(lesson_preset=ctl.maths["id"], meeting="лекція з Фізики") == ("Матан", "schedule")
    assert hint(lesson_preset="удалён", meeting="лекція з Фізики") == ("Фізика", "remembered")
    assert hint(meeting="Видалена")[0] == "Укр Мова"
    assert hint(meeting="Фізика (консультація)") == ("Фізика", "named")
    assert hint(meeting="Українська мова, семінар") == ("Укр Мова", "named")
    assert hint(meeting="Фізика й укр мова")[1] == "named"  # названы оба — берём более полное название
    assert hint(meeting="Загальні збори") == ("Укр Мова", "default")
    cfg["presets"]["active"] = ""
    assert hint()[0] is None
    assert subjects.MeetingMemory(memory._path).get("ЛЕКЦІЯ З ФІЗИКИ") == ctl.physics["id"]


def test_broken_memory_is_not_fatal(tmp_path):
    (tmp_path / "m.json").write_text("[1", encoding="utf-8")
    assert not subjects.MeetingMemory(tmp_path / "m.json").get("a")


# ---------- старт ----------

def test_recording_starts_at_once_and_stays_unconfirmed_without_an_answer(ctl, qapp):  # noqa: F811
    ctl.meeting["name"] = "Семінар"
    ctl.toggle_lecture()
    assert ctl._lecture is not None
    shown = window(ctl)
    assert shown["suggested"] == ctl.ukrainian["id"] and shown["until"] == 0
    assert [i["label"] for i in shown["items"]] == ["Матан", "Укр Мова", "Фізика"]
    assert subject(ctl) == ("Укр Мова", "unconfirmed")
    answer(ctl, "", "dismiss")
    assert window(ctl) is None
    time.sleep(0.1)
    qapp.processEvents()
    assert subject(ctl) == ("Укр Мова", "unconfirmed") and not ctl._meetings.get("Семінар")

    ctl.choose_subject()  # позже, с панели
    answer(ctl, ctl.physics["id"], recording="другая запись")
    assert subject(ctl) == ("Укр Мова", "unconfirmed")
    answer(ctl, ctl.physics["id"])
    assert window(ctl) is None and subject(ctl) == ("Фізика", "picked")
    assert ctl._meetings.get("семінар") == ctl.physics["id"]
    ctl.choose_subject()
    assert window(ctl)["suggested"] == ctl.physics["id"]
    answer(ctl, "")
    assert subject(ctl) == ("", "picked") and ctl._lecture.confirmed


def test_agreeing_keeps_the_source_of_the_suggestion(ctl):
    ctl._meetings.remember("Семінар", ctl.maths["id"])
    ctl.meeting["name"] = "Семінар"
    ctl.start_lecture()
    answer(ctl, ctl.maths["id"])
    assert subject(ctl) == ("Матан", "remembered")


def test_lesson_accepts_its_subject_by_itself(ctl, qapp):  # noqa: F811
    ctl._start_lesson("Вища математика", ctl.maths["id"])
    assert ctl._lecture is not None
    shown = window(ctl)
    assert shown["suggested"] == ctl.maths["id"] and shown["until"] > time.time() * 1000
    assert subject(ctl)[1] == "unconfirmed"
    spin(qapp, lambda: ctl._lecture.confirmed)
    assert subject(ctl) == ("Матан", "schedule") and window(ctl) is None
    assert events(ctl._lecture.folder)[0]["trigger"] == "schedule"


def test_dismissing_the_window_cancels_the_countdown(ctl, qapp):  # noqa: F811
    ctl._start_lesson("Урок", ctl.maths["id"])
    answer(ctl, "", "dismiss")
    time.sleep(0.15)
    qapp.processEvents()
    assert subject(ctl) == ("Матан", "unconfirmed")


def test_lesson_adopts_a_running_recording(ctl, qapp):  # noqa: F811
    ctl.start_lecture("auto")
    running = ctl._lecture
    ctl._start_lesson("Урок", ctl.maths["id"])
    assert ctl._lecture is running and window(ctl)["suggested"] == ctl.maths["id"]
    spin(qapp, lambda: running.confirmed)
    assert subject(ctl) == ("Матан", "schedule")


def test_lesson_does_not_override_the_users_choice(ctl, qapp):  # noqa: F811
    ctl.start_lecture()
    answer(ctl, ctl.physics["id"])
    ctl._start_lesson("Урок", ctl.maths["id"])
    assert window(ctl)["suggested"] == ctl.maths["id"] and window(ctl)["until"] == 0  # только предложение
    time.sleep(0.15)
    qapp.processEvents()
    assert subject(ctl) == ("Фізика", "picked")
    answer(ctl, ctl.maths["id"])
    assert subject(ctl) == ("Матан", "schedule")


def test_manual_start_during_a_lesson_suggests_it_without_a_countdown(ctl, monkeypatch):
    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 14, 9, 30)  # понедельник

    monkeypatch.setattr(app_module, "datetime", Now)
    ctl.store.update(lambda cfg: cfg["schedule"].update(lessons=[
        {"name": "Матан", "days": [0], "start": "09:25", "end": "10:55", "link": "", "preset": ctl.maths["id"]}]))
    ctl.start_lecture()
    assert window(ctl)["suggested"] == ctl.maths["id"]
    assert window(ctl)["until"] == 0 and not ctl._subject_timer.isActive()


def test_meeting_name_learned_during_the_recording(ctl):
    ctl._meetings.remember("Фізика (лекція)", ctl.physics["id"])
    ctl.start_lecture()
    ctl.meeting["name"] = "Фізика (лекція)"
    ctl._follow_meeting()
    assert window(ctl)["suggested"] == ctl.physics["id"] and subject(ctl) == ("Фізика", "unconfirmed")
    assert "Фізика (лекція)" in [e["name"] for e in events(ctl._lecture.folder) if e["type"] == "meeting"]


def test_no_presets_no_window(ctl):
    ctl.store.update(lambda cfg: cfg["presets"].update(items=[], active=""))
    ctl.start_lecture()
    assert ctl._lecture is not None and window(ctl) is None and not ctl._lecture.confirmed


# ---------- конец ----------

def test_stop_waits_for_the_last_phrases(ctl, qapp):  # noqa: F811
    ctl.start_lecture()
    first = ctl._lecture
    answer(ctl, ctl.physics["id"])
    spoken = time.monotonic()
    time.sleep(0.02)
    ctl.stop_lecture()
    assert ctl._lecture is None and window(ctl) is None
    assert ctl.pipeline.drains == [first.recording_id]
    assert lecture.read_events(first.folder)[-1]["type"] != "stop"
    ctl.start_lecture()  # следующий урок можно начать сразу
    second = ctl._lecture
    ctl._on_phrase("Домашнє завдання.", spoken, spoken + 0.01, None)
    ctl._on_drained(first.recording_id)
    spin(qapp, lambda: ctl.done)
    ctl._on_drained(first.recording_id)  # предел ожидания сработал позже — уже ничего
    log = events(first.folder)
    assert [e["text"] for e in log if e["type"] == "phrase"] == ["Домашнє завдання."] and log[-1]["reason"] == "user"
    assert not any(e["type"] == "phrase" for e in events(second.folder))
    assert "Домашнє завдання." in Path(ctl.done[0][0]).read_text(encoding="utf-8") and len(ctl.done) == 1
    assert len(find_preset(ctl.store.get(), ctl.physics["id"])["files"]) == 1  # прикрепился к выбранному предмету
    assert find_preset(ctl.store.get(), ctl.ukrainian["id"])["files"] == []


def test_waiting_has_a_limit(ctl, qapp, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_module, "DRAIN_LIMIT_S", 0.05)
    ctl.start_lecture()
    folder = ctl._lecture.folder
    ctl.stop_lecture("meeting_ended")
    spin(qapp, lambda: ctl.done)
    assert not ctl._draining and events(folder)[-1]["reason"] == "meeting_ended"


def test_slow_recognition_shows_progress_until_it_stalls(ctl, qapp, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_module, "DRAIN_STALL_S", 0.3)
    ctl.pipeline.left = 5
    ctl.start_lecture()
    ctl.stop_lecture()
    for left in (4, 3, 2):  # дольше предела простоя, но очередь движется
        end = time.monotonic() + 0.2
        spin(qapp, lambda: time.monotonic() > end)
        assert ctl._draining and str(ctl.pipeline.left) in ctl.status[0]
        ctl.pipeline.left = left
    spin(qapp, lambda: ctl.done)
    assert not ctl._draining and not ctl._drain_timer.isActive()


def test_exit_during_a_lesson(ctl, monkeypatch):
    monkeypatch.setattr(app_module, "EXIT_DRAIN_S", 0.1)
    ctl.start_lecture()
    folder = ctl._lecture.folder
    ctl._exiting = True
    ctl._finish_lectures_at_exit()
    assert events(folder)[-1]["reason"] == "app_exit" and (folder / lecture_notes.HTML_NAME).exists()


def test_recovery_at_start(ctl):
    ctl.root.mkdir()
    folder = broken(ctl.root, "Сбой", {"type": "subject", "t": 1, "preset_id": ctl.maths["id"], "name": "Матан",
                                       "source": "picked"})
    ctl.start_lecture()
    ctl._recover_lectures()
    ctl._recover_lectures()
    assert (folder / lecture_notes.HTML_NAME).exists() and lecture_notes.load(folder).stopped == "recovered"
    assert len(find_preset(ctl.store.get(), ctl.maths["id"])["files"]) == 1
    assert events(ctl._lecture.folder)[-1]["type"] == "subject"  # идущую запись не тронули


# ---------- настройки ----------

def changed(ctl, section, key, value):
    return ctl.store.update(lambda cfg: cfg[section].__setitem__(key, value))


def test_new_settings_reach_the_pipeline_even_with_a_new_schedule(ctl, monkeypatch):
    monkeypatch.setattr(ctl, "_update_autostart", MagicMock())
    ctl.runtime["listening"] = False  # пауза
    lesson = {"name": "Матан", "days": [0], "start": "09:25", "end": "10:55", "link": "", "preset": ctl.maths["id"]}
    old, new = changed(ctl, "schedule", "lessons", [lesson])
    ctl._apply(old, new)
    assert ("update_config", new) in ctl.pipeline.calls and ctl._update_autostart.called
    assert ctl.runtime["listening"] is False  # смена расписания паузу не снимает


def test_restart_resumes_listening(ctl, monkeypatch):
    monkeypatch.setattr(app_module, "Pipeline", FakePipeline)
    ctl.events = ctl.history = None
    ctl.runtime["listening"] = False
    before = ctl.pipeline
    ctl._apply(*changed(ctl, "whisper", "model", "small"))
    assert "stop" in names(before) and ctl.pipeline is not before and "start" in names(ctl.pipeline)
    assert ctl.runtime["listening"] is True


# ---------- предмет записи = предмет ответов ----------

def active(ctl) -> str:
    return ctl.store.get()["presets"]["active"]


def test_subject_of_the_recording_becomes_active(ctl, qapp):  # noqa: F811
    ctl.start_lecture()
    answer(ctl, ctl.physics["id"])
    assert active(ctl) == ctl.physics["id"] and subject(ctl) == ("Фізика", "picked")


def test_switching_subject_changes_the_recording(ctl, qapp):  # noqa: F811
    ctl.start_lecture()
    ctl._on_picked("preset", ctl.maths["id"])  # панель и трей
    assert subject(ctl) == ("Матан", "picked") and window(ctl) is None  # спрашивать больше не о чем
    ctl.next_preset() if hasattr(ctl, "next_preset") else ctl._next_preset()
    assert subject(ctl)[0] == "Укр Мова" and active(ctl) == ctl.ukrainian["id"]


def test_picking_the_same_subject_confirms_it(ctl, qapp):  # noqa: F811
    ctl.start_lecture()
    assert not ctl._lecture.confirmed
    ctl._on_picked("preset", ctl.ukrainian["id"])
    assert ctl._lecture.confirmed and subject(ctl) == ("Укр Мова", "picked")


def test_lesson_returns_the_previous_subject(ctl, qapp):  # noqa: F811
    ctl._start_lesson("Пара", ctl.physics["id"])
    assert active(ctl) == ctl.physics["id"]
    ctl._stop_lesson("schedule")
    assert active(ctl) == ctl.ukrainian["id"]


def test_lesson_keeps_the_subject_chosen_during_it(ctl, qapp):  # noqa: F811
    ctl._start_lesson("Пара", ctl.physics["id"])
    ctl._on_picked("preset", ctl.maths["id"])
    ctl._stop_lesson("schedule")
    assert active(ctl) == ctl.maths["id"]


# ---------- «записать эту пару?» ----------

def card(ctl, name) -> dict | None:
    last = [m for m in ctl.host.sent if m["type"] == "card" and m["name"] == name]
    return last[-1] if last and last[-1]["action"] == "open" else None


def press(ctl, name, value) -> None:
    ctl.host.event.emit({"type": "card_action", "name": name, "value": value})


@pytest.fixture
def teams(ctl, qapp, monkeypatch):  # noqa: F811
    """Окно встречи Teams: present — открыто ли, joined — что ответила проверка."""
    t = SimpleNamespace(present=True, joined=True, checks=0)

    def in_meeting(_controls):
        t.checks += 1
        return t.joined

    monkeypatch.setattr(lecture, "find_meeting_window", lambda: (77, "Лекція") if t.present else (None, ""))
    monkeypatch.setattr(lecture, "window_center", lambda hwnd: (100, 100))
    monkeypatch.setattr(app_module.teams_ui, "scan", lambda: [])
    monkeypatch.setattr(app_module.teams_ui, "in_meeting", in_meeting)
    monkeypatch.setattr(Controller, "_meeting_present", lambda self: t.present)

    def look():
        ctl._meeting_check_at = 0.0
        ctl._watch_meeting()
        spin(qapp, lambda: not ctl._checking_meeting)

    t.look = look
    return t


def test_offer_starts_the_recording_with_the_subject(ctl, teams):
    teams.look()
    offer = card(ctl, "offer")
    assert offer["title"] == "Записать эту пару?" and offer["at"]
    assert {i["label"] for i in offer["items"]} == {"Матан", "Укр Мова", "Фізика"}  # спрятанный не показан
    press(ctl, "offer", "subject:" + ctl.physics["id"])
    assert subject(ctl) == ("Фізика", "picked") and active(ctl) == ctl.physics["id"]
    assert window(ctl) is None and card(ctl, "offer") is None  # второй раз предмет не спрашиваем
    teams.present = False
    for _ in range(app_module.MEETING_GONE_CHECKS):
        ctl._watch_meeting()
    assert ctl._lecture is None  # встреча кончилась — запись тоже


def test_offer_without_a_subject(ctl, teams):
    teams.look()
    press(ctl, "offer", "subject:")
    assert ctl._lecture.confirmed and ctl._lecture.preset_id == "" and active(ctl) == ""


@pytest.mark.parametrize("value", ["later", None])
def test_offer_declined_until_the_meeting_ends(ctl, teams, value):
    teams.look()
    press(ctl, "offer", value)
    teams.look()
    assert ctl._lecture is None and card(ctl, "offer") is None
    teams.present = False
    for _ in range(app_module.MEETING_GONE_CHECKS):
        ctl._watch_meeting()
    teams.present = True
    teams.look()
    assert card(ctl, "offer")


def test_no_offer_again_after_stop(ctl, teams):
    teams.look()
    press(ctl, "offer", "subject:" + ctl.maths["id"])
    ctl.toggle_lecture()
    teams.look()
    assert ctl._lecture is None and card(ctl, "offer") is None


def test_no_offer_before_joining(ctl, teams):
    teams.joined = False
    for _ in range(5):
        teams.look()
    assert card(ctl, "offer") is None
    teams.joined = True
    teams.look()
    assert card(ctl, "offer")


def test_offer_when_teams_tells_nothing(ctl, teams):
    teams.joined = None
    teams.look()
    assert card(ctl, "offer") is None
    for _ in range(app_module.MEETING_DOUBTS):
        teams.look()
    assert card(ctl, "offer")


def test_offer_goes_away_with_the_meeting(ctl, teams):
    teams.look()
    teams.present = False
    for _ in range(app_module.MEETING_GONE_CHECKS):
        ctl._watch_meeting()
    assert card(ctl, "offer") is None


@pytest.mark.parametrize("section, key, value", [("lecture", "offer", False), ("whisper", "role", "receive")])
def test_no_offer_when_not_needed(ctl, teams, section, key, value):
    ctl.store.update(lambda cfg: cfg[section].update({key: value}))
    teams.look()
    assert card(ctl, "offer") is None and teams.checks == 0


# ---------- «слайды не сохраняются» ----------

def test_notice_about_minimized_teams(ctl, qapp, monkeypatch):  # noqa: F811
    state = SimpleNamespace(hidden=True, language=False)
    monkeypatch.setattr(lecture.LectureRecorder, "share_hidden", property(lambda self: state.hidden))
    monkeypatch.setattr(lecture.LectureRecorder, "unknown_language", property(lambda self: state.language))
    restored = []
    monkeypatch.setattr(lecture, "restore_meeting", lambda: restored.append(1))
    ctl.start_lecture()
    ctl._update_lecture_view()
    assert "свёрнуто" in card(ctl, "notice")["text"]
    press(ctl, "notice", "restore")
    ctl._update_lecture_view()
    assert restored and card(ctl, "notice") is None  # окно ещё разворачивается — второй раз не показываем
    state.hidden = False
    ctl._update_lecture_view()
    state.hidden = True
    ctl._update_lecture_view()
    assert card(ctl, "notice")  # свернули снова
    state.hidden = False
    ctl._update_lecture_view()
    assert card(ctl, "notice") is None  # развернули сами — исчезло
    state.language = True
    ctl._update_lecture_view()
    assert "на языке" in card(ctl, "notice")["text"]
    ctl.stop_lecture()
    assert card(ctl, "notice") is None


# ---------- делиться ли конспектом ----------

def share_card(ctl) -> dict | None:
    last = [m for m in ctl.host.sent if m.get("name") == "share"]
    return last[-1] if last and last[-1]["action"] == "open" else None


def press_share(ctl, value) -> None:
    ctl.host.event.emit({"type": "card_action", "name": "share", "value": value})


def test_stop_asks_before_sharing(ctl):
    queue = ctl.telegram.queue
    queue.hold.return_value = True
    ctl.start_lecture(title="Екологія")
    assert ctl.telegram.begin.call_args.kwargs == {"ask": True}
    first = ctl._lecture.recording_id
    ctl.stop_lecture()
    card = share_card(ctl)
    assert "Екологія" in card["text"] and [b["value"] for b in card["buttons"]] == ["no", "yes"]
    ctl.start_lecture(title="Фізика")  # не ответили, а уже идёт следующая: вопросы по очереди
    second = ctl._lecture.recording_id
    ctl.stop_lecture("meeting_ended")
    assert "Екологія" in share_card(ctl)["text"]
    press_share(ctl, "no")
    queue.share.assert_called_once_with(first, False)
    assert "Фізика" in share_card(ctl)["text"]
    press_share(ctl, "yes")
    queue.share.assert_called_with(second, True)
    assert share_card(ctl) is None


def test_closing_the_question_is_not_an_answer(ctl):
    ctl.telegram.queue.hold.return_value = True
    ctl.start_lecture()
    ctl.stop_lecture()
    press_share(ctl, None)
    ctl.telegram.queue.share.assert_not_called()
    assert "настройках" in ctl._tray.showMessage.call_args.args[1] and share_card(ctl) is None


def test_no_question_when_nothing_would_be_sent_or_nobody_is_there(ctl):
    ctl.start_lecture()
    ctl.stop_lecture()  # отправка выключена
    assert share_card(ctl) is None
    queue = ctl.telegram.queue
    queue.hold.return_value = True
    ctl.start_lecture("schedule", "Урок", ctl.maths["id"])
    assert ctl.telegram.begin.call_args.kwargs == {"ask": False}
    recording = ctl._lecture.recording_id
    ctl._stop_lesson("schedule")
    queue.hold.assert_called_with(recording, ask=False)
    assert share_card(ctl) is None
    ctl.start_lecture()
    ctl.stop_lecture("app_exit")  # окна уже закрываются — спросим при следующем запуске
    assert share_card(ctl) is None


def test_schedule_does_not_share_what_it_did_not_start(ctl):
    """Урок по расписанию кончился, а запись внутри него начали рукой: спрашиваем."""
    queue = ctl.telegram.queue
    queue.hold.return_value = True
    ctl.start_lecture("schedule", "Урок", ctl.maths["id"])
    ctl.stop_lecture()
    press_share(ctl, "no")
    ctl.start_lecture()
    ctl._stop_lesson("schedule")
    queue.hold.assert_called_with(queue.hold.call_args.args[0])
    assert share_card(ctl) is not None
    press_share(ctl, "yes")
    ctl.start_lecture()
    ctl.start_lecture("schedule", "Урок", ctl.maths["id"])  # расписание приняло идущую запись
    ctl._stop_lesson("schedule")
    assert queue.hold.call_args.kwargs == {"ask": False} and share_card(ctl) is None


def test_card_follows_what_was_decided_elsewhere(ctl):
    ctl.telegram.queue.waiting.return_value = [{"id": "a", "title": "Екологія", "added": 1}, {"id": "b", "title": "Фізика", "added": 2}]
    ctl._ask_waiting()
    ctl._on_share_decided("a")
    assert "Фізика" in share_card(ctl)["text"]
    old, new = ctl.store.update(lambda cfg: cfg["telegram"].__setitem__("send", True))
    ctl._apply(new, old)  # отправку выключили
    assert share_card(ctl) is None and ctl._share_queue == []
    ctl._apply(old, new)
    assert "Екологія" in share_card(ctl)["text"]


def test_one_card_at_a_time(ctl, monkeypatch):
    monkeypatch.setattr(Controller, "_meeting_present", staticmethod(lambda: False))
    ctl._ask_share("a", "вопрос")
    ctl._show_offer(0)
    assert share_card(ctl) is None and ctl.offer.opened
    ctl._show_share()
    assert share_card(ctl) is None
    ctl.offer.close()
    ctl._watch_meeting()
    assert share_card(ctl)["text"] == "вопрос"


def test_slide_is_replaced_even_if_someone_reads_it(tmp_path):
    from threading import Timer
    from PIL import Image
    path = tmp_path / "001.jpg"
    path.write_bytes(b"old")
    reader = path.open("rb")
    Timer(0.1, reader.close).start()
    lecture.save_jpeg(Image.new("RGB", (32, 32)), path)
    assert path.read_bytes()[:2] == b"\xff\xd8"


def test_unanswered_recordings_are_asked_about_after_restart(ctl):
    ctl.telegram.queue.waiting.return_value = [{"id": "a", "title": "Екологія", "added": time.time()}]
    ctl._ask_waiting()
    ctl._ask_waiting()  # второй раз о той же не спрашиваем
    assert "Екологія" in share_card(ctl)["text"]
    press_share(ctl, "yes")
    ctl.telegram.queue.share.assert_called_once_with("a", True)
    assert share_card(ctl) is None


def test_draft_button(ctl):
    ctl.send_draft()  # ничего не пишем
    ctl.start_lecture()
    ctl.send_draft()  # запись не для группы
    ctl.telegram.queue.draft.assert_not_called()
    ctl.telegram.can_draft.return_value = True
    ctl.send_draft()
    ctl.telegram.queue.draft.assert_called_once_with(ctl._lecture.recording_id)
    assert ctl._lecture is not None and "Передаю" in ctl.status[0]
    ctl._on_draft_done("")
    assert "в личку" in ctl.status[0]
    ctl._on_draft_done("нет сети")
    assert ctl.status == ("Промежуточный конспект не передан: нет сети", "error")

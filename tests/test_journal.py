"""Журнал урока (docs/bot-contract.md): события schema 2, происхождение снимков, чтение старых журналов, восстановление."""

import json
import time
import tomllib
from pathlib import Path

import pytest
from PIL import Image

from smart_overlay import __version__, lecture, lecture_notes, teams_ui
from smart_overlay.config import new_preset
from tests.test_lecture import FakeScreen, config, wait_for


def events(folder: Path) -> list[dict]:
    return [json.loads(line) for line in (folder / lecture.JOURNAL).read_text(encoding="utf-8").splitlines()]


def no_screen(cfg):
    raise lecture.MeetingHidden


def test_schema_2_events(tmp_path):
    cfg = config(tmp_path)
    cfg["language"]["speech"] = "uk"
    recorder = lecture.LectureRecorder(cfg, "Матан", root=tmp_path, grabber=no_screen, trigger="auto",
                                       meeting="Вища математика (лекція)", asr_device="cpu")
    preset = new_preset("Матан", subject_id="s-1")
    recorder.set_subject(preset, "unconfirmed")
    assert not recorder.confirmed
    recorder.set_subject(None, "picked")
    recorder.set_subject(preset, "remembered")
    assert recorder.set_meeting("Інша зустріч")
    assert not recorder.set_meeting("Інша зустріч") and not recorder.set_meeting("")
    now = time.monotonic()
    recorder.phrase("Запишите.", now, now + 0.01, quality=(-0.23456, 0.01))
    start, *rest = events(recorder.stop("meeting_ended"))
    assert start["schema"] == 2 and start["t"] == 0
    assert start["recording_id"] == recorder.recording_id and len(start["recording_id"]) == 36
    assert start["started_utc"].endswith("Z") and isinstance(start["tz_offset_min"], int)
    assert (start["meeting_name"], start["trigger"], start["language"]) == ("Вища математика (лекція)", "auto", "uk")
    assert (start["asr_model"], start["asr_device"]) == (cfg["whisper"]["model"], "cpu")
    assert start["app_version"] == __version__
    subjects = [e for e in rest if e["type"] == "subject"]
    assert [(e["preset_id"], e["subject_id"], e["name"], e["source"]) for e in subjects] == [
        (preset["id"], "s-1", "Матан", "unconfirmed"), ("", None, "", "picked"), (preset["id"], "s-1", "Матан", "remembered")]
    phrase = next(e for e in rest if e["type"] == "phrase")
    assert phrase["lp"] == pytest.approx(-0.23456, abs=0.01) and phrase["nsp"] == 0.01
    assert [e["name"] for e in rest if e["type"] == "meeting"] == ["Інша зустріч"]
    assert rest[-1]["type"] == "stop" and rest[-1]["reason"] == "meeting_ended"
    notes = lecture_notes.load(recorder.folder)
    assert (notes.recording_id, notes.preset_id, notes.subject, notes.stopped) == (
        recorder.recording_id, preset["id"], "Матан", "meeting_ended")


def test_version_matches_the_package():
    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == __version__


def test_old_journal_still_reads(tmp_path):
    (tmp_path / lecture.JOURNAL).write_text("\n".join(json.dumps(e) for e in [
        {"type": "start", "t": 0, "title": "Старый", "wall": "2026-12-09T14:00:00"},
        {"type": "slide", "t": 0, "file": "slides/001.jpg"},
        {"type": "phrase", "t": 1, "end": 2, "text": "Начали."},
        {"type": "из будущего", "t": 2}, [1, 2], {"t": 3},
        {"type": "stop", "t": 5},
    ]), encoding="utf-8")
    notes = lecture_notes.load(tmp_path)
    assert (notes.title, notes.slides, notes.duration, notes.preset_id) == ("Старый", 1, 5, "")
    assert lecture.shareable_files(tmp_path) == []  # происхождение неизвестно — в группу нельзя


# ---------- фразы после «Стоп» ----------

def test_phrases_spoken_before_the_cut_are_kept(tmp_path):
    recorder = lecture.LectureRecorder(config(tmp_path), "Урок", root=tmp_path, grabber=no_screen)
    before = time.monotonic()
    time.sleep(0.05)
    recorder.cut()
    after = time.monotonic()
    recorder.phrase("Последняя фраза", before, after + 1)  # распозналась уже после «Стоп»
    recorder.phrase("Следующий урок", after + 0.1, after + 2)
    time.sleep(0.5)
    log = events(recorder.stop())
    phrases = [e for e in log if e["type"] == "phrase"]
    assert [e["text"] for e in phrases] == ["Последняя фраза"]
    assert phrases[0]["end"] <= log[-1]["t"] < 0.5  # время остановки — когда нажали, а не когда дождались
    recorder.phrase("Поздно", before, after)
    assert recorder.stop("app_exit") == recorder.folder and events(recorder.folder) == log


# ---------- происхождение снимков ----------

CFG = {"lecture": {"source": "teams"}, "screenshot": {"monitor": 1}}
SHARE = ((0.1, 0.1, 0.9, 0.9), True)
TRIMMED = ((0.1, 0.1, 0.9, 0.9), False)


class FakeMss:
    monitors = [{}, {"left": 0, "top": 0, "width": 4, "height": 2}]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def grab(self, region):
        size = region["width"], region["height"]
        return type("S", (), {"size": size, "bgra": bytes(size[0] * size[1] * 4)})


@pytest.fixture
def teams(monkeypatch):
    """Teams с окном встречи 7: window — снимок окна (None — не снялось), share — что отвечает UI Automation."""
    state = {"hwnd": 7, "minimized": False, "window": Image.new("RGB", (800, 450), "white"), "share": [SHARE]}

    def bounds(hwnd, timeout=None):
        share = state["share"].pop(0) if len(state["share"]) > 1 else state["share"][0]
        if isinstance(share, Exception):
            raise share
        return share

    monkeypatch.setattr(lecture, "find_meeting_window", lambda: (state["hwnd"], state["minimized"]))
    monkeypatch.setattr(lecture, "capture_window", lambda hwnd: state["window"])
    monkeypatch.setattr(lecture, "_window_rect", lambda hwnd: (0, 0, 8, 6))
    monkeypatch.setattr(lecture, "_MSS", FakeMss)
    monkeypatch.setattr(teams_ui, "share_bounds", bounds)
    monkeypatch.setattr(lecture.MeetingGrabber, "_refresh_share", lambda self, hwnd: None)
    return state


def test_only_the_share_is_captured(teams):
    grabber = lecture.MeetingGrabber()
    assert grabber(CFG) is None  # где демонстрация, ещё неизвестно
    grabber._share = (7, None)
    assert grabber(CFG) is None  # встреча идёт, но ничего не показывают
    grabber._share = (7, SHARE)
    assert grabber(CFG).origin == "share_exact" and grabber(CFG).image.size == (640, 360)
    grabber._share = (7, TRIMMED)
    assert grabber(CFG).origin == "share_trimmed"
    grabber._share = (8, SHARE)  # область чужого окна не годится
    assert grabber(CFG) is None
    teams["window"] = None  # окно не снялось: берём место на экране, а поверх может лежать что угодно
    grabber._share = (7, SHARE)
    assert grabber(CFG).origin == "monitor" and grabber(CFG).share == SHARE
    teams["hwnd"] = None
    with pytest.raises(lecture.MeetingHidden):
        grabber(CFG)
    assert grabber({**CFG, "lecture": {"source": "monitor"}}).origin == "monitor"  # монитор — только по выбору


def test_share_for_a_question(teams):
    assert lecture.grab_now(CFG).origin == "share_exact"
    teams["share"] = [None]
    assert lecture.grab_now(CFG) is None
    teams["hwnd"], teams["share"] = None, [SHARE]
    assert lecture.grab_now(CFG) is None
    assert lecture.grab_now({**CFG, "lecture": {"source": "monitor"}}).origin == "monitor"


def test_minimized_during_the_share(teams):
    grabber = lecture.MeetingGrabber()

    def hidden(minimized):
        teams.update(hwnd=None, minimized=minimized)
        with pytest.raises(lecture.MeetingHidden):
            grabber(CFG)
        return grabber.share_hidden

    assert not hidden(True)  # ничего не показывали — слайды не пропадают
    teams["hwnd"] = 7
    grabber._share = (7, SHARE)
    grabber(CFG)
    assert hidden(True)
    teams["hwnd"] = 7
    grabber(CFG)
    assert not grabber.share_hidden
    assert not hidden(False) and not hidden(True)  # встреча закончилась, а следующую свернули сразу


def test_unknown_teams_language_is_noticed(teams, monkeypatch):
    grabber = lecture.MeetingGrabber()
    asked = []
    monkeypatch.setattr(teams_ui, "unknown_language", lambda hwnd: asked.append(hwnd) or True)
    grabber._check_language(7)
    assert not grabber.unknown_language and not asked  # может, просто ещё не показывают
    grabber.LANGUAGE_CHECK_S = 0
    grabber._check_language(7)
    grabber._check_language(7)
    assert grabber.unknown_language and asked == [7]
    grabber._ask_share(7)
    assert not grabber.unknown_language


def confirmed(teams, shares, retake=True, seen=SHARE):
    grabber = lecture.MeetingGrabber()
    grabber._share = (7, seen)
    teams["share"] = list(shares)
    return grabber.confirm(grabber(CFG), CFG, retake)


def test_share_is_confirmed_after_the_shot(teams):
    moved = ((0.2, 0.1, 0.9, 0.9), True)
    almost = ((0.102, 0.1, 0.9, 0.9), True)
    assert confirmed(teams, [almost]).origin == "share_exact"
    assert confirmed(teams, [None]) is None  # демонстрация кончилась, а область ещё помнилась
    shot = confirmed(teams, [moved, moved])  # демонстрация сдвинулась — снимок переделан по новой области
    assert shot.origin == "share_exact" and shot.share == moved
    assert confirmed(teams, [moved, SHARE]) is None  # всё время меняется — не ручаемся
    assert confirmed(teams, [moved], retake=False) is None
    assert confirmed(teams, [RuntimeError("PowerShell")]) is None
    assert confirmed(teams, [TRIMMED, TRIMMED]).origin == "share_trimmed"
    teams["window"] = None
    assert confirmed(teams, [None]) is None  # снимок экрана вместо окна тоже только во время демонстрации


class Confirming(FakeScreen):
    """Показывают с перерывами: showing — есть ли демонстрация, sure — подтвердится ли снимок."""
    showing, sure = True, True

    def __call__(self, cfg):
        return super().__call__(cfg) if self.showing else None

    def confirm(self, shot, cfg, retake=True):
        return shot if self.sure else None


def test_unconfirmed_slide_is_saved_later(tmp_path):
    screen = Confirming()
    screen.sure = False
    recorder = lecture.LectureRecorder(config(tmp_path), "Урок", root=tmp_path, grabber=screen)
    time.sleep(0.3)
    recorder.mark()
    assert recorder.slides == 0 and recorder.sharing  # не подтвердилось — не сохранили ничего
    screen.showing, screen.sure = False, True
    wait_for(lambda: not recorder.sharing)
    recorder.mark()
    screen.showing = True
    wait_for(lambda: recorder.slides == 1)  # тот же слайд снова на экране — он не потерялся
    log = events(recorder.stop())
    assert [e for e in log if e["type"] == "mark"] == [{"type": "mark", "t": e["t"]} for e in log if e["type"] == "mark"]
    assert not (recorder.folder / "marks").exists()


def test_first_slide_time_when_the_share_started_late(tmp_path, monkeypatch):
    monkeypatch.setattr(lecture, "FIRST_SLIDE_S", 0.2)
    screen = Confirming()
    screen.showing = False
    recorder = lecture.LectureRecorder(config(tmp_path), "Урок", root=tmp_path, grabber=screen)
    time.sleep(0.4)
    screen.showing = True
    wait_for(lambda: recorder.slides)
    assert next(e for e in events(recorder.stop()) if e["type"] == "slide")["t"] >= 0.3


class OriginScreen(FakeScreen):
    origin = lecture.SHARE_EXACT

    def __call__(self, cfg):
        return lecture.Shot(self.image, self.origin)


def test_slide_file_never_changes_its_origin_class(tmp_path):
    """Дописанный слайд заменяет файл — но снимок монитора поверх снимка демонстрации не ложится."""
    screen = OriginScreen()
    recorder = lecture.LectureRecorder(config(tmp_path), "Урок", root=tmp_path, grabber=screen)
    results = ["new", "update", "update", "update"]
    after = [lecture.SHARE_TRIMMED, lecture.MONITOR, lecture.MONITOR, lecture.MONITOR]

    def feed(frame):
        if not results:
            return None
        screen.origin = after.pop(0)  # следующий снимок будет уже таким
        return results.pop(0)

    recorder._detector.feed = feed
    wait_for(lambda: not results)
    time.sleep(0.15)
    recorder.mark()
    folder = recorder.stop()
    log = [(e["type"], e.get("file"), e.get("origin")) for e in events(folder)]
    assert log[1:-1] == [
        ("slide", "slides/001.jpg", "share_exact"), ("slide_update", "slides/001.jpg", "share_trimmed"),
        ("slide", "slides/002.jpg", "monitor"), ("slide_update", "slides/002.jpg", "monitor"),
        ("mark", "marks/001.jpg", "monitor"),
    ]
    assert lecture.shareable_files(folder) == ["slides/001.jpg"]


def test_shareable_files_need_a_clean_history(tmp_path):
    folder = tmp_path / "lesson"
    (folder / "slides").mkdir(parents=True)
    log = [("slide", "slides/001.jpg", "share_exact"), ("slide_update", "slides/001.jpg", "teams_window"),
           ("slide", "slides/002.jpg", "share_trimmed"), ("slide", "slides/003.jpg", "share_exact"),  # файла нет
           ("slide", "../secret.jpg", "share_exact"), ("mark", "marks/001.jpg", "share_exact")]
    (folder / lecture.JOURNAL).write_text("\n".join(
        json.dumps({"type": kind, "t": 0, "file": file, "origin": origin}) for kind, file, origin in log), encoding="utf-8")
    for name in ("slides/001.jpg", "slides/002.jpg", "../secret.jpg"):
        (folder / name).write_bytes(b"x")
    assert lecture.shareable_files(folder) == ["slides/002.jpg"]


# ---------- восстановление ----------

def broken(root: Path, name: str, *more: dict) -> Path:
    folder = root / name
    folder.mkdir()
    log = [{"type": "start", "t": 0, "title": name, "wall": "2026-12-09T14:00:00"},
           {"type": "phrase", "t": 3, "end": 7.5, "text": 'Слово "type": "stop" в речи.'}, *more]
    # Обрыв посреди русской буквы: в файле остаётся половина её байтов
    tail = '{"type": "phrase", "text": "обры'.encode()[:-1]
    (folder / lecture.JOURNAL).write_bytes("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in log).encode() + tail)
    return folder


def test_interrupted_recordings_are_recovered_once(tmp_path):
    crashed = broken(tmp_path, "Сбой")
    done = broken(tmp_path, "Готов")
    (done / lecture.JOURNAL).write_text('{"type": "start", "t": 0}\n{"type": "stop", "t": 1}\n', encoding="utf-8")
    (tmp_path / "Чужая папка").mkdir()
    edited = broken(tmp_path, "Поправлен")
    (edited / lecture_notes.HTML_NAME).write_text("мои правки", encoding="utf-8")
    running = lecture.LectureRecorder(config(tmp_path), "Идёт", root=tmp_path, grabber=no_screen)
    try:
        assert set(lecture.unfinished(tmp_path)) == {edited, crashed}
        assert lecture_notes.recover(crashed) and not lecture_notes.recover(edited)
    finally:
        running.stop()
    assert "Слово" in (crashed / lecture_notes.HTML_NAME).read_text(encoding="utf-8")
    assert (edited / lecture_notes.HTML_NAME).read_text(encoding="utf-8") == "мои правки"
    last = lecture.read_events(crashed)[-1]
    assert last["type"] == "stop" and last["t"] == 7.5 and last["reason"] == "recovered"
    assert lecture_notes.load(crashed).stopped == "recovered" and lecture.unfinished(tmp_path) == []


def test_missing_lectures_folder(tmp_path):
    assert lecture.unfinished(tmp_path / "нет") == []

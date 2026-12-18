import json
import time
from pathlib import Path

import numpy as np
from PIL import Image

from smart_overlay import lecture, lecture_notes
from smart_overlay.config import DEFAULT_KEYPHRASES, load_config
from smart_overlay.lecture import SlideDetector, find_keyphrase, parse_keyphrases
from smart_overlay.usage import Usage

H, W = lecture.SIGNATURE_SIZE[1], lecture.SIGNATURE_SIZE[0]


def slide(seed: int) -> np.ndarray:
    """«Слайд»: светлый фон и тёмные полосы-строки, разные для разных seed."""
    rng = np.random.default_rng(seed)
    frame = np.full((H, W), 230, np.uint8)
    for row in rng.choice(range(2, H - 2, 3), size=6, replace=False):
        start = rng.integers(0, W // 3)
        frame[row:row + 2, start:start + rng.integers(W // 3, W - start)] = 30
    return frame


def with_video(frame: np.ndarray, rng) -> np.ndarray:
    """Плитка с камерой в правом нижнем углу — меняется каждый кадр."""
    frame = frame.copy()
    frame[H - 10:, W - 16:] = rng.integers(0, 255, (10, 16))
    return frame


def run(detector: SlideDetector, frames) -> list:
    return [detector.feed(f) for f in frames]


def test_first_stable_frame_is_a_slide_and_repeats_are_not():
    results = run(SlideDetector(), [slide(1)] * 6)
    assert results.count("new") == 1 and results.count("update") == 0


def test_new_slide_after_transition_settles():
    a, b = slide(1), slide(2)
    blend = ((a.astype(int) + b) // 2).astype(np.uint8)  # кадр посреди анимации перехода
    results = run(SlideDetector(), [a] * 4 + [blend] + [b] * 4)
    assert results.count("new") == 2
    assert results[4] is None  # середина перехода не сохраняется


def test_cursor_does_not_make_a_slide():
    a = slide(1)
    moved = a.copy()
    moved[10, 10] = 0  # курсор — одна точка уменьшенного кадра
    results = run(SlideDetector(), [a] * 3 + [moved] * 3 + [a] * 3)
    assert results.count("new") == 1


def test_added_bullet_updates_the_same_slide():
    a = slide(1)
    grown = a.copy()
    grown[H - 4:H - 2, 4:30] = 30  # появился ещё один пункт — ~2% картинки
    results = run(SlideDetector(threshold=0.05), [a] * 3 + [grown] * 3)
    assert results.count("new") == 1 and results.count("update") == 1


def test_lecturer_video_is_ignored():
    rng = np.random.default_rng(0)
    frames = [with_video(slide(1), rng) for _ in range(10)] + [with_video(slide(2), rng) for _ in range(6)]
    results = run(SlideDetector(), frames)
    assert results.count("new") == 2


def test_keyphrases_whole_words_both_languages():
    keys = parse_keyphrases(DEFAULT_KEYPHRASES)
    assert find_keyphrase("Так, запишите: интеграл по частям", keys) == "запишите"
    assert find_keyphrase("Це буде на іспиті, зверніть увагу!", keys) in ("буде на іспиті", "на іспиті", "зверніть увагу")
    assert find_keyphrase("Важливо запам’ятати формулу", keys) == "важливо запам'ятати"
    assert find_keyphrase("ЭТО ВАЖНО, ребята", keys) == "это важно"
    assert find_keyphrase("Не записывайтесь на курсы", keys) == ""  # «записывайте» — только целым словом


class FakeScreen:
    def __init__(self):
        self.image = Image.new("RGB", (320, 180), "white")

    def show(self, seed: int) -> None:
        self.image = Image.fromarray(np.repeat(np.kron(slide(seed), np.ones((5, 5), np.uint8))[..., None], 3, axis=2))

    def __call__(self, cfg):
        return lecture.Shot(self.image, lecture.SHARE_EXACT)


def config(tmp_path: Path) -> dict:
    cfg = load_config(tmp_path / "config.toml")
    cfg["lecture"]["interval_s"] = 0.05
    return cfg


def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("не дождались")


def test_recording_and_notes(tmp_path):
    screen = FakeScreen()
    screen.show(1)
    recorder = lecture.LectureRecorder(config(tmp_path), "Математика", root=tmp_path, grabber=screen)
    now = time.monotonic
    wait_for(lambda: recorder.slides == 1)
    recorder.phrase("Сегодня говорим про производные.", now() - 2, now())  # началась ещё до старта записи
    recorder.phrase("Это важно, запишите определение.", now(), now() + 0.5)
    screen.show(2)
    wait_for(lambda: recorder.slides == 2)
    time.sleep(0.1)
    recorder.phrase("Второй слайд: правило цепочки.", now(), now() + 1)
    recorder.mark()
    folder = recorder.stop()

    assert (folder / "slides" / "001.jpg").exists() and (folder / "slides" / "002.jpg").exists()
    assert (folder / "marks" / "001.jpg").exists()
    events = [json.loads(line) for line in (folder / lecture.JOURNAL).read_text(encoding="utf-8").splitlines()]
    assert [e["type"] for e in events][0] == "start" and events[-1]["type"] == "stop"
    assert any(e.get("key") == "это важно" for e in events)

    notes = lecture_notes.load(folder)
    assert notes.title == "Математика" and notes.slides == 2
    first, second = notes.sections
    assert [p.text for p in first.items] == ["Сегодня говорим про производные.", "Это важно, запишите определение."]
    assert second.items[0].text == "Второй слайд: правило цепочки."
    assert isinstance(second.items[1], lecture_notes.Mark)

    html_path = lecture_notes.build(folder)
    page = html_path.read_text(encoding="utf-8")
    assert '<img src="slides/001.jpg"' in page and "<mark>Это важно, запишите определение.</mark>" in page
    assert "Отмечено вами" in page
    md = (folder / lecture_notes.MD_NAME).read_text(encoding="utf-8")
    assert "![Слайд 2](slides/002.jpg)" in md and "==Это важно, запишите определение.==" in md
    txt = (folder / lecture_notes.TXT_NAME).read_text(encoding="utf-8")
    assert "=== Слайд 1 · 00:00:00 ===" in txt and "(!) Это важно" in txt


def write_journal(folder: Path, events: list[dict]) -> None:
    folder.mkdir()
    (folder / lecture.JOURNAL).write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events)
                                          + "\n{\"type\": \"phr", encoding="utf-8")  # недописанная строка


def test_speech_before_first_slide_and_speakers(tmp_path):
    folder = tmp_path / "lesson"
    write_journal(folder, [
        {"type": "start", "t": 0, "title": "Урок", "wall": "2026-12-09T14:00:00"},
        {"type": "phrase", "t": 1, "end": 3, "text": "Здравствуйте.", "speaker": "Преподаватель"},
        {"type": "slide", "t": 10, "file": "slides/001.jpg"},
        {"type": "phrase", "t": 11, "end": 12, "text": "Начнём.", "speaker": "Преподаватель"},
        {"type": "phrase", "t": 12.5, "end": 13, "text": "А можно вопрос?", "speaker": "Студент"},
    ])
    notes = lecture_notes.load(folder)
    assert [s.file for s in notes.sections] == ["", "slides/001.jpg"]
    paragraphs = lecture_notes._paragraphs(notes.sections[1].items)
    assert [[p.speaker for p in par] for par in paragraphs] == [["Преподаватель"], ["Студент"]]
    page = lecture_notes.render_html(notes)
    assert "Начало · 00:00:00" in page and '<span class="who">Студент:</span>' in page


class FakeClient:
    def __init__(self):
        self.requests = []

    def answer(self, request, screenshot):
        self.requests.append(request)
        yield "## Коротко\n- Производные\n"
        yield "- **Правило цепочки**"
        yield Usage("gemini", "model", 10, 5)


def test_summary_is_saved_and_kept_on_rebuild(tmp_path):
    folder = tmp_path / "lesson"
    write_journal(folder, [
        {"type": "start", "t": 0, "title": "Урок", "wall": "2026-12-09T14:00:00"},
        {"type": "slide", "t": 0, "file": "slides/001.jpg"},
        {"type": "phrase", "t": 1, "end": 2, "text": "Это важно.", "key": "это важно"},
    ])
    client = FakeClient()
    cfg = load_config(tmp_path / "config.toml")
    summary = lecture_notes.summarize(cfg, lecture_notes.load(folder), client_factory=lambda c, n, u: client)
    assert "(!) Это важно." in client.requests[0] and "[Слайд 1 · 00:00:00]" in client.requests[0]
    lecture_notes.build(folder, summary)
    page = lecture_notes.build(folder).read_text(encoding="utf-8")  # пересборка без новой выжимки
    assert "<h3>Коротко</h3>" in page and "<li><strong>Правило цепочки</strong></li>" in page


def test_markdown_to_html_escapes():
    out = lecture_notes.markdown_to_html("# Тема <b>\n1. первый\n2. **второй**\nтекст")
    assert out == ("<h2>Тема &lt;b&gt;</h2>\n<ul>\n<li>первый</li>\n<li><strong>второй</strong></li>\n</ul>\n"
                   "<p>текст</p>")


def test_lecture_folder_names(tmp_path):
    from datetime import datetime

    moment = datetime(2026, 12, 9, 14, 5)
    first = lecture.new_lecture_dir(tmp_path, 'Алгебра: "лекция" 3?', moment)
    second = lecture.new_lecture_dir(tmp_path, 'Алгебра: "лекция" 3?', moment)
    assert first.name == "2026-12-09 14-05 Алгебра лекция 3"
    assert second.name == "2026-12-09 14-05 Алгебра лекция 3 (2)"
    assert (first / "slides").is_dir()


def test_context_text_for_preset(tmp_path):
    folder = tmp_path / "lesson"
    write_journal(folder, [
        {"type": "start", "t": 0, "title": "Алгебра", "wall": "2026-12-09T14:00:00"},
        {"type": "slide", "t": 0, "file": "slides/001.jpg"},
        {"type": "phrase", "t": 1, "end": 2, "text": "Запишите формулу.", "key": "запишите"},
    ])
    text = lecture_notes.render_context(lecture_notes.load(folder), "## Коротко\n- Формулы")
    assert text.startswith("Конспект урока «Алгебра», 2026-12-09 14:00\n\nВЫЖИМКА\n## Коротко")
    assert "[Слайд 1 · 00:00:00]\n(!) Запишите формулу." in text and "Урок: Алгебра" not in text


def test_meeting_window_is_told_apart_from_main_window():
    assert lecture.is_meeting_title("Вища математика (лекція) | Microsoft Teams")
    assert lecture.is_meeting_title("Компактное представление собрания | Вища математика | Microsoft Teams")
    for main in ("Calendar | Microsoft Teams", "Календарь | Microsoft Teams", "Чат | Іван | Microsoft Teams",
                 "Microsoft Teams", ""):
        assert not lecture.is_meeting_title(main)


def test_minimized_meeting_skips_frames(tmp_path):
    calls = []

    def hidden(cfg):
        calls.append(1)
        raise lecture.MeetingHidden

    recorder = lecture.LectureRecorder(config(tmp_path), "Урок", root=tmp_path, grabber=hidden)
    wait_for(lambda: len(calls) >= 3)
    assert recorder.meeting_hidden and recorder.slides == 0
    recorder.mark()  # отметка без снимка
    folder = recorder.stop()
    assert not (folder / "marks").exists()
    assert lecture_notes.load(folder).sections[0].items[0].file == ""


# ---------- доска, сдвиг, обрезка ----------

def board(strokes: int, seed: int = 3) -> np.ndarray:
    """Доска: белый фон и тонкие рукописные штрихи; strokes — сколько уже написано."""
    rng = np.random.default_rng(seed)
    frame = np.full((H, W), 240, np.uint8)
    frame[:6] = 60  # шапка браузера — не меняется
    for _ in range(strokes):
        row, col = rng.integers(10, H - 4), rng.integers(4, W - 30)
        frame[row, col:col + rng.integers(8, 25)] = 40
    return frame


def test_writing_on_the_board_updates_the_same_slide():
    frames = [board(10)] * 3 + [board(40)] * 3 + [board(90)] * 3  # дописали — штрихов стало втрое больше
    results = run(SlideDetector(), frames)
    assert results.count("new") == 1 and results.count("update") == 2


def test_cleared_board_and_scroll_are_new_slides():
    full = board(90)
    assert run(SlideDetector(), [full] * 3 + [board(0)] * 3).count("new") == 2  # стёрли доску
    assert run(SlideDetector(), [full] * 3 + [np.roll(full, -9, axis=0)] * 3).count("new") == 2  # прокрутили


def test_one_point_shift_is_not_a_change():
    a = slide(1)
    shifted = np.roll(a, 1, axis=1)  # Teams чуть сдвинул или перемасштабировал демонстрацию
    assert run(SlideDetector(), [a] * 3 + [shifted] * 3).count("new") == 1


def test_trim_borders_keeps_only_the_shared_screen():
    stage = Image.new("RGB", (400, 300), (31, 31, 31))  # сцена Teams
    stage.paste(Image.new("RGB", (300, 200), (250, 250, 250)), (50, 40))  # демонстрация
    stage.paste(Image.new("RGB", (36, 10), (220, 220, 220)), (5, 285))  # подпись с именем докладчика
    assert lecture.trim_borders(stage).size == (300, 200)
    dark = Image.new("RGB", (400, 300), (31, 31, 31))  # тёмный слайд целиком — не режем
    assert lecture.trim_borders(dark).size == (400, 300)


def test_pick_share():
    from smart_overlay.teams_ui import pick_share

    window = ["window", "", 5748, 1046, 2904, 1572]
    # Так Teams показывает презентацию PowerPoint (снято с живой встречи): берём картинку самого слайда
    ppt = [window, ["ControlType.Group", "Представление общего содержимого", 5765, 1201, 2871, 1401],
           ["ControlType.Group", "Текущий слайд: слайд 2", 5805, 1430, 2790, 1071],
           ["ControlType.Image", "", 6486, 1430, 1428, 1071],
           ["ControlType.Image", "", 5765, 1201, 900, 400]]  # не внутри слайда целиком — но внутри демонстрации
    (x0, y0, x1, y1), exact = pick_share(ppt)
    assert exact and round(x0, 3) == 0.254 and round(x1, 3) == 0.746
    screen = [window, ["ControlType.Button", "Общий контент от пользователя Галина", 5765, 1300, 2871, 1300]]
    assert pick_share(screen)[1] is False  # демонстрация экрана: поля сцены ещё срежет trim_borders
    camera = [window, ["ControlType.Image", "", 5765, 1201, 2871, 1401]]
    assert pick_share(camera) is None  # без демонстрации картинка — это камера, слайдом её не считаем


def test_no_monitor_after_the_meeting_closed(monkeypatch):
    cfg = {"lecture": {"source": "teams"}, "screenshot": {"monitor": 1}}
    window = {"hwnd": 7}
    monkeypatch.setattr(lecture, "find_meeting_window", lambda: (window["hwnd"], False))
    monkeypatch.setattr(lecture, "capture_window", lambda hwnd: Image.new("RGB", (800, 450), "white"))
    monkeypatch.setattr(lecture, "grab", lambda cfg: lecture.Shot("monitor", lecture.MONITOR))
    grabber = lecture.MeetingGrabber()
    monkeypatch.setattr(grabber, "_refresh_share", lambda hwnd: None)
    assert grabber(cfg).image.size == (800, 450) and grabber(cfg).origin == "teams_window"
    window["hwnd"] = None
    try:
        grabber(cfg)
        raise AssertionError("снял монитор после конца встречи")
    except lecture.MeetingHidden:
        pass
    assert lecture.MeetingGrabber()(cfg).origin == "monitor"  # встречи не было — монитор, как в настройке

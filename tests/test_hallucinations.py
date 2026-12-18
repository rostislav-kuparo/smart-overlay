import json

from smart_overlay import hallucinations, lecture_notes
from smart_overlay.lecture import JOURNAL


def test_whole_fake_phrases_dropped():
    for text in ("Дякую за перегляд!", "Субтитрувальниця Оля Шор", "Дякую.", "Дякую! Дякую!",
                 "Субтитры сделал DimaTorzok", "Thank you for watching!", "Спасибо."):
        assert hallucinations.clean(text) == "", text


def test_real_speech_kept():
    for text in ("Так, дякую.", "Дякую за увагу, тепер перейдемо до задачі.", "Розглянемо класифікацію професії.",
                 "Чотири."):
        assert hallucinations.clean(text) == text, text


def test_fake_sentence_cut_from_real_phrase():
    assert hallucinations.clean("Похідна дорівнює чотирьом. Дякую за перегляд!") == "Похідна дорівнює чотирьом."


def test_notes_skip_fake_phrases(tmp_path):
    events = [{"type": "start", "title": "Урок", "wall": ""},
              {"type": "phrase", "t": 1, "end": 2, "text": "Дякую за перегляд!"},
              {"type": "phrase", "t": 3, "end": 4, "text": "Розглянемо класифікацію."}]
    (tmp_path / JOURNAL).write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events), encoding="utf-8")
    lecture = lecture_notes.load(tmp_path)
    assert [p.text for p in lecture.phrases] == ["Розглянемо класифікацію."]

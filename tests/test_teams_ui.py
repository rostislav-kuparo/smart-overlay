from smart_overlay.teams_ui import Control, join_button, leave_button, switches_to_press

MEETING = "Вища математика (лекція) | Microsoft Teams"


def controls(*names, toggle=""):
    return [Control(1, MEETING, name, toggle) for name in names]


def test_in_meeting_with_everything_off():
    # Так выглядит панель встречи, когда микрофон и камера уже выключены (снято с живого Teams)
    found = controls("Поднять руку", "Включить камеру", "Открыть параметры видео", "Включить микрофон",
                     "Открыть параметры звука", "Выйти",
                     "Олександр Васильович Хворостяний, уведомления отключены, Доступно контекстное меню")
    assert switches_to_press(found) == []
    assert leave_button(found).name == "Выйти"
    assert join_button(found) is None


def test_turns_devices_off_before_joining():
    found = controls("Присоединиться сейчас", "Выключить микрофон", "Turn camera off", "Параметры звука")
    found += controls("Микрофон", "Камера", toggle="On")
    found += controls("Фоновые эффекты", toggle="On")
    assert [c.name for c in switches_to_press(found)] == ["Выключить микрофон", "Turn camera off", "Микрофон", "Камера"]
    assert join_button(found).name == "Присоединиться сейчас"
    assert switches_to_press(controls("Микрофон", "Камера", toggle="Off")) == []


def test_join_and_leave_names_are_exact():
    assert join_button(controls("Присоединиться по ИД", "Join with an ID")) is None
    assert join_button(controls("Приєднатися зараз")).name == "Приєднатися зараз"
    assert join_button(controls("Join now")).name == "Join now"
    assert leave_button(controls("Выйти из учётной записи", "Leave (Ctrl+Shift+H)")).name == "Leave (Ctrl+Shift+H)"

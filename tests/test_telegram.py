"""Группа в Telegram: подключение, предметы → пресеты, очередь отправки. Сервер поддельный, данные выдуманные."""

import io
import json
import re
import time
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from smart_overlay import lecture, lecture_upload, subject_sync
from smart_overlay import context_files, group_notes, llm
from smart_overlay.bot_client import Account, BotClient, BotError, normalize_server
from smart_overlay.config import BOT_SERVER, ConfigStore, find_preset, new_preset, visible_presets
from smart_overlay.i18n import MESSAGES, set_language
from smart_overlay.settings_server import SettingsServer
from smart_overlay.telegram_link import TelegramLink, error_text

SERVER = "https://bot.example.com"
TOKEN = "sod_test-token-not-real"
RID = "11111111-2222-4333-8444-555555555555"


def jpeg(color=(200, 200, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (64, 36), color).save(out, format="JPEG")
    return out.getvalue()


def make_lecture(root, rid=RID, stop=True, slides=(("001", "share_exact"), ("002", "share_trimmed")), extra=()):
    """Папка записи: журнал и файлы слайдов."""
    folder = root / f"lesson-{rid[:4]}"
    (folder / "slides").mkdir(parents=True)
    (folder / "marks").mkdir()
    (folder / "marks" / "001.jpg").write_bytes(jpeg())
    lines = [{"type": "start", "t": 0, "title": "Історія", "wall": "2026-12-18T10:00:00", "schema": 2, "recording_id": rid,
              "started_utc": "2026-12-18T08:00:00Z", "tz_offset_min": 120, "app_version": "0.3.0"},
             {"type": "subject", "t": 0, "preset_id": "p", "subject_id": "s-1", "name": "Історія", "source": "picked"},
             {"type": "phrase", "t": 1, "end": 3, "text": "Добрий день"},
             {"type": "mark", "t": 2, "file": "marks/001.jpg", "origin": "monitor"}]
    for number, origin in slides:
        name = f"slides/{number}.jpg"
        (folder / name).write_bytes(jpeg((int(number), 90, 90)))
        lines.append({"type": "slide", "t": 2, "file": name, "origin": origin})
    lines += extra
    if stop:
        lines.append({"type": "stop", "t": 9, "reason": "user"})
    (folder / "events.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return folder


class FakeServer:
    """Сервер бота по договору; fail — чем ответить на следующие запросы: (шаблон «МЕТОД путь», ответ или ошибка)."""

    def __init__(self):
        self.calls, self.fail, self.files = [], [], {}
        self.subjects = [{"id": "s-1", "name": "Історія", "archived": False}]
        self.status, self.closed, self.post_url = {}, "processing", None
        self.group = "-100"
        self.notes = []  # конспекты группы: [{id, version, subject_id, started, about, recordings, text}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        call = f"{request.method} {path}"
        self.calls.append(call)
        for rule in self.fail:
            if re.search(rule[0], call):
                self.fail.remove(rule)
                if isinstance(rule[1], Exception):
                    raise rule[1]
                return rule[1]
        if call == "POST /pair":
            return httpx.Response(200, json={"device_token": TOKEN, "device_id": "d", "user": {"name": "Олена"},
                                             "group": {"id": self.group, "title": "ІС-21"}})
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return error(401, "unauthorized")
        if call == "GET /subjects":
            return httpx.Response(200, json={"revision": 1, "subjects": self.subjects})
        if call == "POST /recordings":
            rid = json.loads(request.content)["start"]["recording_id"]
            return httpx.Response(200, json={"recording_id": rid, "status": self.status.setdefault(rid, "uploading")})
        if call == "DELETE /me/device" or call.endswith("/heartbeat"):
            return httpx.Response(204)
        if call == "GET /notes":
            revision = str(hash(json.dumps(self.notes)))
            if request.url.params.get("known") == revision:
                return httpx.Response(200, json={"revision": revision, "same": True})
            return httpx.Response(200, json={"revision": revision, "notes": [
                {k: v for k, v in n.items() if k != "text"} for n in self.notes]})
        if call.startswith("GET /notes/"):
            found = [n for n in self.notes if n["id"] == path.split("/")[2]]
            return httpx.Response(200, json=found[0]) if found else error(404, "not_found")
        rid = path.split("/")[2]
        if request.method == "PUT":
            self.files[path.split("/", 3)[3].removeprefix("files/")] = request.content
            return httpx.Response(204)
        if call.endswith("/complete"):
            names = json.loads(request.content)["files"]
            missing = [n for n in names if n not in self.files]
            if not missing:
                self.status[rid] = self.closed
            return httpx.Response(200, json={"status": self.status[rid], "missing": missing})
        return httpx.Response(200, json={"status": self.status[rid], "post_url": self.post_url})

    def sent(self, pattern) -> int:
        return sum(bool(re.search(pattern, call)) for call in self.calls)


def error(status, code, **headers):
    return httpx.Response(status, json={"error": {"code": code, "message": "x"}}, headers=headers)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Подключённая программа, отправка включена, поток очереди не запущен: обходы делает тест (step)."""
    set_language("ru")
    w = SimpleNamespace(server=FakeServer(), changes=[], notices=[], now=1_000_000.0, root=tmp_path, reloads=[])
    w.notes = group_notes.GroupNotes(tmp_path / "notes")
    monkeypatch.setattr(group_notes, "_shared", w.notes)
    w.store = ConfigStore(tmp_path / "config.toml")

    def program():
        w.link = TelegramLink(w.store, lambda old, new: w.changes.append(new), tmp_path / "telegram.dat",
                              tmp_path / "queue.json", httpx.MockTransport(w.server), w.notices.append,
                              w.notes, lambda: w.reloads.append(1))
        w.link.queue._clock = lambda: w.now
        return w.link

    def step(after=0):
        w.now += after
        w.link.queue.step()
        return w.link.queue.snapshot()[0] if w.link.queue.snapshot() else None

    def add(folder, rid=RID):
        w.link.begin(SimpleNamespace(recording_id=rid, folder=folder, title="Історія", elapsed=5.0, subject_id="s-1",
                                     subject_name="Історія", confirmed=True))
        w.link.finished(rid)

    w.program, w.step, w.add = program, step, add
    program()
    assert w.link.action("pair", {"server": "bot.example.com", "code": "ABCD-1234"}) == ""
    assert w.link.action("send", {"value": True}) == ""
    w.server.calls.clear()
    return w


# ---------- подключение ----------

@pytest.mark.parametrize("raw, expected", [
    ("bot.example.com", "https://bot.example.com"), (" https://bot.example.com/api/ ", "https://bot.example.com"),
    ("http://127.0.0.1:8080", "http://127.0.0.1:8080"), ("http://localhost:1", "http://localhost:1"),
    ("http://bot.example.com", None), ("https://u:p@bot.example.com", None), ("ftp://x", None), ("", None),
    ("https://bot example", None), ("https://bot.example.com:99999", None)])
def test_server_address(raw, expected):
    if expected:
        assert normalize_server(raw) == expected
    else:
        with pytest.raises(BotError, match="bad_server"):
            normalize_server(raw)


def test_token_is_encrypted_and_never_shown(world):
    raw = (world.root / "telegram.dat").read_bytes()
    assert TOKEN.encode() not in raw and TOKEN.encode() not in __import__("base64").b64decode(raw)
    assert Account(world.root / "telegram.dat").get()["device_token"] == TOKEN
    assert TOKEN not in (world.root / "config.toml").read_text(encoding="utf-8")
    server = SettingsServer(world.store, None, lambda old, new: None, dict, *[lambda *a: None] * 3, telegram=world.link)
    try:
        state = server.get_telegram({})
        assert state["linked"] and state["group"] == "ІС-21" and state["user"] == "Олена" and state["send"]
        assert TOKEN not in json.dumps([state, server.get_settings({}), server.telegram_action("sync", {})])
        assert server.telegram_action("nothing", {})[0] == 404
    finally:
        server._httpd.server_close()


def test_server_address_is_filled_in_before_pairing(world):
    """Студент вводит только код: адрес бота уже подставлен, даже если в настройках он пуст."""
    world.link.action("unpair", {})
    world.store.update(lambda cfg: {**cfg, "telegram": {**cfg["telegram"], "server": ""}})
    assert world.store.get()["telegram"]["server"] == ""
    assert world.link.state()["server"] == BOT_SERVER


def test_broken_account_file_means_not_linked(tmp_path):
    (tmp_path / "t.dat").write_bytes(b"garbage")
    assert not Account(tmp_path / "t.dat").linked


def test_redirect_does_not_leak_token():
    seen = []

    def server(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://evil.example/"})

    with pytest.raises(BotError, match="server"):
        BotClient(SERVER, TOKEN, httpx.MockTransport(server)).subjects()
    assert seen == ["bot.example.com"]


def test_wrong_code_and_offline(world):
    world.server.fail = [("pair", error(400, "bad_code")), ("pair", httpx.ConnectError("x"))]
    assert "устарел" in world.link.action("pair", {"server": SERVER, "code": "X"})
    assert "недоступен" in world.link.action("pair", {"server": SERVER, "code": "X"})
    assert world.link.account.linked  # прежнее подключение цело


def test_unpair(world):
    assert world.link.action("unpair", {}) == ""
    assert world.server.calls == ["DELETE /me/device"]
    assert not world.link.account.linked and not world.store.get()["telegram"]["send"]
    assert not (world.root / "telegram.dat").exists()
    assert world.link.action("send", {"value": True})  # без подключения включить нельзя
    assert not world.store.get()["telegram"]["send"]


def test_new_group_needs_new_consent(world):
    world.server.group = "-200"
    world.link.action("pair", {"server": SERVER, "code": "X"})
    assert not world.store.get()["telegram"]["send"]


def test_every_error_is_explained_in_three_languages():
    for code in ("unauthorized", "recording_conflict", "too_many_devices", "upgrade_required", "too_many_attempts",
                 "daily_limit", "device_quota", "storage_full", "telegram_unavailable", "offline"):
        text = MESSAGES[f"tg.err.{code}"]
        assert text.ru and text.uk and text.en and text.ru != text.en
    set_language("ru")
    assert error_text("something_new") == error_text("server")
    for state in (*lecture_upload.OPEN_STATES, "published", "failed", "error", "needs_subject"):
        assert f"tg.state.{state}" in MESSAGES


# ---------- отправка ----------

def test_whole_way(world):
    world.add(make_lecture(world.root))
    assert world.step()["state"] == "watching"
    assert set(world.server.files) == {"journal", "slides/001.jpg", "slides/002.jpg"}
    assert world.server.calls[-1].endswith("/complete")
    world.server.status[RID], world.server.post_url = "published", "https://t.me/c/100/5"
    item = world.step(60)
    assert item["state"] == "published" and item["post_url"] == "https://t.me/c/100/5"
    calls = len(world.server.calls)
    world.step(10_000)
    assert len([c for c in world.server.calls[calls:] if "subjects" not in c]) == 0


def test_only_share_slides_leave_the_pc(world):
    extra = [{"type": "slide_update", "t": 3, "file": "slides/002.jpg", "origin": "teams_window"},
             {"type": "slide", "t": 4, "file": "marks/001.jpg", "origin": "share_exact"},
             {"type": "slide", "t": 4, "file": "../x.jpg", "origin": "share_exact"},
             {"type": "secret_future_event", "t": 5, "text": "не для группы"}]
    world.add(make_lecture(world.root, extra=extra, slides=(
        ("001", "share_exact"), ("002", "share_exact"), ("003", "monitor"), ("004", "teams_window"), ("005", ""))))
    world.step()
    assert set(world.server.files) == {"journal", "slides/001.jpg"}
    journal = world.server.files["journal"].decode()
    events = [json.loads(line) for line in journal.splitlines()]
    assert [e["file"] for e in events if "file" in e] == ["slides/001.jpg"]
    assert [e for e in events if e["type"] == "mark"] == [{"type": "mark", "t": 2}]
    assert "secret_future_event" not in journal and "monitor" not in journal and "marks/" not in journal


def test_origin_is_checked_again_right_before_sending(world, monkeypatch):
    """Список составлен, а файл тем временем оказался снимком окна: он не уходит."""
    folder = make_lecture(world.root)
    world.add(folder)
    monkeypatch.setattr(lecture, "shareable_files", lambda f: ["slides/001.jpg", "slides/002.jpg"])
    journal = (folder / "events.jsonl").read_text(encoding="utf-8").replace("share_trimmed", "teams_window")
    (folder / "events.jsonl").write_text(journal, encoding="utf-8")
    world.step()
    assert set(world.server.files) == {"journal", "slides/001.jpg"}
    assert "slides/002" not in world.server.files["journal"].decode()


def test_nothing_is_sent_without_consent(world):
    world.link.action("send", {"value": False})
    world.add(make_lecture(world.root))
    assert world.step() is None
    world.link.action("send", {"value": True})  # запись сделана до включения — в группу не уйдёт
    assert world.step() is None and not world.server.sent("recordings")


def test_turning_off_cancels_the_lecture(world):
    """Отправку выключили посреди лекции: когда её включат снова, та лекция сама не уйдёт."""
    world.add(make_lecture(world.root))
    world.link.action("send", {"value": False})
    world.link.action("send", {"value": True})
    item = world.step()
    assert item["state"] == "error" and "выключена" in error_text(item["error"]) and not world.server.sent("recordings")
    assert world.link.action("retry", {"id": RID}) == ""  # но по кнопке — можно
    assert world.step()["state"] == "watching"


def test_waits_for_the_journal_to_close(world):
    """Событие stop приходит через минуты после «Стоп», а после сбоя его допишет восстановление."""
    folder = make_lecture(world.root, stop=False)
    world.add(folder)
    assert world.step()["state"] == "recording" and not world.server.sent("PUT")
    with (folder / "events.jsonl").open("a", encoding="utf-8") as f:  # ещё пишут
        f.write('{"type": "stop", "t": 9, "reason": "user"}\n')
        f.flush()
        assert world.step(10)["state"] == "recording"
    assert world.step(10)["state"] == "watching"


def test_heartbeat_while_recording(world):
    folder = make_lecture(world.root, stop=False)
    recorder = SimpleNamespace(recording_id=RID, folder=folder, title="x", elapsed=5.0, subject_id="s-1",
                               subject_name="Історія", confirmed=True)
    world.link.begin(recorder)
    world.step()
    world.step(10)
    assert world.server.sent("heartbeat") == 1 and world.server.sent("POST /recordings$") == 1
    world.server.fail = [("heartbeat", httpx.ConnectError("x"))]
    assert world.step(60)["state"] == "recording"
    assert world.step(60)["error"] == "" and world.server.sent("heartbeat") == 3
    assert not world.server.sent("PUT")


def test_connection_lost_and_program_restarted(world):
    world.add(make_lecture(world.root))
    world.server.fail = [("files/slides/002", httpx.ReadError("x"))]
    item = world.step()
    assert (item["state"], item["error"], item["slides"]) == ("queued", "offline", 1)
    calls = len(world.server.calls)
    world.step(5)
    assert not [c for c in world.server.calls[calls:] if "subjects" not in c]  # пауза
    world.program()  # перезапуск: очередь — с диска
    assert world.step(60)["state"] == "watching"
    assert world.server.sent("files/slides/001") == 1  # отправленное второй раз не шлём


def test_pauses_grow(world):
    world.add(make_lecture(world.root))
    waits = []
    for _ in range(8):
        world.server.fail = [("POST /recordings$", httpx.ConnectError("x"))]
        item = world.step()
        waits.append(item["next"] - world.now)
        world.now = item["next"]
    assert waits == [30, 60, 120, 300, 600, 1800, 1800, 1800]


def test_lost_answer_to_complete(world):
    """Сервер принял запись, а ответ потерялся: второй раз она не создаётся."""
    world.add(make_lecture(world.root))
    world.server.fail = [("complete", httpx.ReadError("x"))]
    world.step()
    world.server.status[RID] = "processing"
    puts = world.server.sent("PUT")
    assert world.step(60)["state"] == "watching"
    assert world.server.sent("PUT") == puts and world.server.sent("complete") == 1


def test_missing_slides_are_sent_again(world):
    world.add(make_lecture(world.root))
    world.server.fail = [("complete", httpx.ReadError("x"))]
    world.step()
    del world.server.files["slides/001.jpg"]
    assert world.step(60)["state"] == "watching" and "slides/001.jpg" in world.server.files


@pytest.mark.parametrize("status, code", [(401, "unauthorized"), (426, "upgrade_required")])
def test_refusals_stop_the_queue_until_the_person_acts(world, status, code):
    world.add(make_lecture(world.root))
    world.server.fail = [("POST /recordings$", error(status, code))]
    item = world.step()
    assert item["state"] == "queued" and world.link.state()["problem"] == code
    assert world.notices == [error_text(code)]
    calls = len(world.server.calls)
    world.step(10_000)
    assert len(world.server.calls) == calls
    if code == "unauthorized":  # подключили заново к той же группе — согласие и очередь на месте
        assert world.link.action("pair", {"server": SERVER, "code": "X"}) == ""
    else:
        assert world.link.action("sync", {}) == ""
    assert world.step()["state"] == "watching"


@pytest.mark.parametrize("status, code", [(429, "daily_limit"), (507, "device_quota"), (507, "storage_full")])
def test_limits_wait_an_hour(world, status, code):
    world.add(make_lecture(world.root))
    world.server.fail = [("POST /recordings$", error(status, code))]
    item = world.step()
    assert item["state"] == "queued" and item["next"] - world.now == 3600
    assert error_text(code) != error_text("server")
    assert world.step(3600)["state"] == "watching"


def test_conflict_is_final(world):
    world.add(make_lecture(world.root))
    world.server.fail = [("POST /recordings$", error(409, "recording_conflict"))]
    assert world.step()["state"] == "error"
    calls = world.server.sent("recordings")
    world.step(10_000)
    assert world.server.sent("recordings") == calls


def test_subject_unknown_and_failed(world, monkeypatch):
    world.add(make_lecture(world.root))
    world.server.closed = "needs_subject"
    world.step()
    assert "выберите предмет" in world.link.state()["queue"][0]["text"]
    world.server.status[RID] = "failed"
    assert world.step(60)["state"] == "failed"
    assert "не смог" in world.link.state()["queue"][0]["text"]


def test_lecture_never_goes_to_another_group(world):
    world.add(make_lecture(world.root))
    world.server.group = "-200"
    world.link.action("pair", {"server": SERVER, "code": "X"})
    world.link.action("send", {"value": True})
    world.server.calls.clear()
    assert world.step()["error"] == "other_group" and not world.server.sent("recordings")


def test_deleted_folder_and_remove(world):
    folder = make_lecture(world.root)
    world.add(folder)
    folder.rename(world.root / "gone")
    assert world.step()["error"] == "no_folder"
    world.link.action("remove", {"id": RID})
    assert world.link.queue.snapshot() == []


def test_one_bad_slide_does_not_block_the_lecture(world):
    folder = make_lecture(world.root)
    (folder / "slides/001.jpg").write_bytes(b"not a picture")
    world.add(folder)
    assert world.step()["state"] == "watching"
    assert set(world.server.files) == {"journal", "slides/002.jpg"}
    assert "slides/001" not in world.server.files["journal"].decode()


def test_big_slide_is_made_smaller():
    import os
    out = io.BytesIO()
    Image.frombytes("RGB", (2400, 1400), os.urandom(2400 * 1400 * 3)).save(out, format="JPEG", quality=95)
    assert len(out.getvalue()) > lecture_upload.FILE_MAX
    small = lecture_upload.fit_jpeg(out.getvalue())
    assert small[:2] == b"\xff\xd8" and len(small) <= lecture_upload.FILE_MAX


def test_queue_survives_a_broken_file(world):
    (world.root / "queue.json").write_text("{oops", encoding="utf-8")
    world.program()
    assert world.link.queue.snapshot() == [] and (world.root / "queue.broken").exists()


def test_thread_starts_and_stops(world):
    world.add(make_lecture(world.root))
    world.link.start()
    deadline = time.monotonic() + 5
    while world.link.queue.snapshot()[0]["state"] != "watching" and time.monotonic() < deadline:
        time.sleep(0.02)
    world.link.stop()
    assert world.link.queue.snapshot()[0]["state"] == "watching" and not world.link.queue._thread.is_alive()


# ---------- предметы → пресеты ----------

def subjects(*names, archived=()):
    return [{"id": f"s-{n}", "name": n, "archived": n in archived} for n in names]


def test_similar_names():
    same = [("Українська мова", "Укр Мова"), ("Екологія", "екологія (лекція)"), ("Фізика", "Физика"),
            ("Комп'ютерні мережі", "Компʼютерні мережі")]
    other = [("Історія", "Географія"), ("Вища математика", "Дискретна математика"), ("Українська мова", "Англійська мова")]
    assert all(subject_sync.similarity(a, b) for a, b in same)
    assert not any(subject_sync.similarity(a, b) for a, b in other)


def test_presets_follow_subjects(world):
    mine = new_preset("Укр Мова", context="мой текст")
    world.store.update(lambda cfg: cfg["presets"].update(items=[mine], active=mine["id"]))
    group = subjects("Українська мова", "Історія", "Старе", archived=("Старе",))
    world.server.subjects = group
    world.link.sync()
    cfg = world.store.get()
    assert [p["name"] for p in cfg["presets"]["items"]] == ["Укр Мова", "Історія"]  # похожий не связан без спроса
    assert cfg["presets"]["active"] == mine["id"]
    offer = world.link.state()["suggestions"]
    assert [(o["name"], o["preset"]) for o in offer] == [("Українська мова", "Укр Мова")]
    version = world.store.version
    world.link.sync()
    assert world.store.version == version  # нечего менять — настройки не переписываются

    assert world.link.action("link", {"subject_id": offer[0]["subject_id"], "preset_id": mine["id"]}) == ""
    linked = find_preset(world.store.get(), mine["id"])
    assert (linked["name"], linked["context"], linked["subject_id"]) == ("Укр Мова", "мой текст", group[0]["id"])
    assert world.link.state()["suggestions"] == []


def test_same_name_is_linked_without_asking(world):
    mine = new_preset("укр мова", context="мой текст")
    world.store.update(lambda cfg: cfg["presets"].update(items=[mine, new_preset("Фізика"), new_preset("фізика")],
                                                         active=mine["id"]))
    world.server.subjects = subjects("Укр Мова", "Фізика")
    world.link.sync()
    items = world.store.get()["presets"]["items"]
    assert items[0]["subject_id"] == "s-Укр Мова" and items[0]["context"] == "мой текст"
    assert len(items) == 3 and not items[1].get("subject_id") and not items[2].get("subject_id")
    assert [o["name"] for o in world.link.state()["suggestions"]] == ["Фізика"]  # подходят двое — решает человек


def test_separate_preset_instead_of_similar(world):
    world.store.update(lambda cfg: cfg["presets"].update(items=[new_preset("Історія"), new_preset("історія")]))
    world.store.update(lambda cfg: cfg["presets"].update(active=""))
    world.server.subjects = subjects("Історія")
    world.link.sync()
    world.link.action("link", {"subject_id": "s-Історія"})
    assert [p["name"] for p in visible_presets(world.store.get())] == ["Історія", "історія", "Історія (ІС-21)"]


def test_renamed_archived_and_hidden(world):
    world.store.update(lambda cfg: cfg["presets"].update(items=[], active=""))
    world.server.subjects = subjects("Історія", "Фізика")
    world.link.sync()
    first, second = (p["id"] for p in world.store.get()["presets"]["items"])

    def edit(cfg):
        find_preset(cfg, first)["context"] = "важное"
        next(p for p in cfg["presets"]["items"] if p["id"] == second)["hidden"] = True

    world.store.update(edit)
    world.server.subjects = [{"id": "s-Історія", "name": "Історія України", "archived": True},
                             {"id": "s-Фізика", "name": "Фізика 2", "archived": False}]
    world.link.sync()
    items = ConfigStore(world.root / "config.toml").get()["presets"]["items"]  # и пережило запись на диск
    assert [(p["name"], p.get("archived", False), p.get("hidden", False)) for p in items] == [
        ("Історія України", True, False), ("Фізика", False, True)]
    assert items[0]["context"] == "важное"


# ---------- конспекты группы ----------

def note(number, subject="s-1", version=1, text="", recordings=()):
    return {"id": f"n{number}", "version": version, "subject_id": subject, "started": f"2026-12-{number:02}T10:00:00+02:00",
            "about": f"Лекція {number}", "recordings": list(recordings), "text": text or f"Конспект {number}"}


@pytest.fixture
def notes(world):
    mine = new_preset("Історія", subject_id="s-1")
    world.store.update(lambda cfg: cfg["presets"].update(items=[mine], active=mine["id"]))
    world.server.notes = [note(1), note(2), note(3, "s-чужий")]
    world.link.sync_notes()
    return world


def texts(world, subject_id="s-1"):
    return [f.text for f in world.notes.files(subject_id)]


def test_notes_come_from_the_server(notes):
    assert texts(notes) == ["Конспект 2", "Конспект 1"] and notes.reloads == [1]
    assert not texts(notes, "s-чужий")  # предмета, которого у человека нет, не скачиваем
    assert notes.server.sent("GET /notes/n3") == 0
    notes.server.calls.clear()
    notes.link.sync_notes()
    assert notes.server.calls == ["GET /notes"] and notes.reloads == [1]  # новостей нет

    notes.server.notes = [note(2, version=2, text="Доповнений")]
    notes.link.sync_notes()
    assert texts(notes) == ["Доповнений"] and len(notes.reloads) == 2
    assert [f.name for f in (notes.root / "notes").glob("*.txt")] == ["n2.txt"]
    again = group_notes.GroupNotes(notes.root / "notes")  # программу перезапустили
    assert [f.text for f in again.files("s-1")] == ["Доповнений"]
    assert notes.link.state()["notes"]["s-1"][0]["about"] == "Лекція 2"


def test_new_subject_gets_its_notes_though_the_list_is_the_same(notes):
    notes.store.update(lambda cfg: cfg["presets"]["items"].append(new_preset("Чужий", subject_id="s-чужий")))
    notes.link.sync_notes()
    assert texts(notes, "s-чужий") == ["Конспект 3"] and notes.reloads == [1]  # отвечаем сейчас по другому предмету


def test_many_notes_come_in_parts(notes, monkeypatch):
    monkeypatch.setattr(group_notes, "BATCH", 3)
    notes.server.notes = [note(n) for n in range(1, 10)]
    for _ in range(3):
        notes.link.sync_notes()
    assert len(texts(notes)) == 9


def test_connection_lost_between_notes(notes):
    notes.server.notes += [note(4), note(5)]
    notes.server.fail = [("notes/n4", httpx.ConnectError("x"))]
    notes.link.sync_notes()
    assert len(texts(notes)) == 3
    notes.link.sync_notes()
    assert len(texts(notes)) == 4


def test_missing_note_is_not_asked_in_a_loop(notes):
    notes.server.notes = [note(1), note(2), note(4)]
    for _ in range(2):
        notes.server.fail = [("notes/n4", error(404, "not_found"))]
        notes.link.sync_notes()
        assert notes.link._notes_at > time.monotonic() + 60
    notes.link.sync_notes()
    assert len(texts(notes)) == 3


def test_bad_answers_do_not_touch_files(notes):
    notes.server.notes = [{**note(1), "id": "../../evil"}, {**note(2), "version": "x"}, note(4)]
    notes.link.sync_notes()
    assert texts(notes) == ["Конспект 4"] and not (notes.root.parent / "evil.txt").exists()


def test_old_server_is_asked_rarely(notes):
    notes.server.fail = [("GET /notes", error(404, "not_found"))]
    notes.link.sync_notes()
    assert len(texts(notes)) == 2 and notes.link._notes_at > time.monotonic() + 3000


def test_notes_leave_with_the_group(notes):
    notes.link.action("unpair", {})
    assert not texts(notes) and not list((notes.root / "notes").glob("*"))


def test_notes_in_the_context_of_answers(notes, monkeypatch):
    monkeypatch.setattr(context_files, "CONTEXT_DIR", notes.root / "files")
    own = {**context_files.store_upload("Моя пара.txt", "Своя, вже в групі".encode()), "recording": "rec-1"}
    other = {**context_files.store_upload("Ще одна.txt", "Своя, в групі немає".encode()), "recording": "rec-2"}
    notes.server.notes = [note(1, recordings=["rec-1"])]
    notes.link.sync_notes()
    notes.store.update(lambda cfg: cfg["presets"]["items"][0].update(files=[own, other]))
    pack = llm.build_pack(notes.store.get())
    assert [f.text for f in pack.whole] == ["Своя, в групі немає", "Конспект 1"]
    notes.store.update(lambda cfg: cfg["files"].update(group_notes=False))
    assert [f.text for f in llm.build_pack(notes.store.get()).whole] == ["Своя, вже в групі", "Своя, в групі немає"]
    notes.link.sync_notes()
    assert not texts(notes)


# ---------- промежуточный конспект и «делиться или нет» ----------

@pytest.fixture
def live(world, monkeypatch):
    """Урок идёт, перед отправкой спросим. done — чем кончились просьбы о промежуточном конспекте."""
    world.done = []
    world.link.queue._on_draft = world.done.append
    world.folder = make_lecture(world.root, stop=False)
    world.link.begin(SimpleNamespace(recording_id=RID, folder=world.folder, title="Історія", elapsed=5.0,
                                     subject_id="s-1", subject_name="Історія", confirmed=True), ask=True)
    world.step()
    world.server.calls.clear()
    original = FakeServer.__call__

    def call(self, request):
        path = request.url.path.removeprefix("/api/v1")
        if not self.fail and (path.endswith("/draft") or request.method == "DELETE" and "/recordings/" in path):
            self.calls.append(f"{request.method} {path}")
            return httpx.Response(204)
        return original(self, request)

    monkeypatch.setattr(FakeServer, "__call__", call)
    return world


def close(world):
    with (world.folder / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"type": "stop", "t": 9, "reason": "user"}\n')
    world.link.finished(RID)


def test_draft_leaves_the_recording_open(live):
    assert live.link.can_draft(RID) and live.link.queue.draft(RID)
    item = live.step()
    assert item["state"] == "recording" and live.done == [""]
    assert live.server.calls[-2:] == [f"PUT /recordings/{RID}/journal", f"POST /recordings/{RID}/draft"]
    assert set(live.server.files) == {"journal", "slides/001.jpg", "slides/002.jpg"}
    assert b"monitor" not in live.server.files["journal"] and not live.server.sent("complete")
    # второй раз уходит только то, что изменилось
    (live.folder / "slides/002.jpg").write_bytes(jpeg((1, 2, 3)))
    live.server.calls.clear()
    live.link.queue.draft(RID)
    live.step()
    assert live.server.sent("PUT .*slides/") == 1 and live.server.files["slides/002.jpg"] == jpeg((1, 2, 3))


def test_slide_that_grew_after_the_draft_is_replaced_at_the_end(live):
    live.link.queue.draft(RID)
    live.step()
    (live.folder / "slides/001.jpg").write_bytes(jpeg((9, 9, 9)))
    close(live)
    live.link.queue.share(RID, True)
    assert live.step()["state"] == "watching"
    assert live.server.files["slides/001.jpg"] == jpeg((9, 9, 9)) and b'"stop"' in live.server.files["journal"]


def test_bot_asks_for_the_draft(live):
    live.server.fail = [("heartbeat", httpx.Response(200, json={"draft": True}))]
    live.step(60)
    assert live.server.sent("/draft$") == 1 and live.done == []  # просили в боте — там и ответят


def test_failed_draft_is_reported_and_not_repeated(live):
    live.server.fail = [("journal", httpx.ConnectError("x"))]
    live.link.queue.draft(RID)
    live.step()
    assert live.done == ["offline"]
    live.step(60)
    assert not live.server.sent("/draft$")


def test_draft_needs_a_live_shared_recording(live):
    assert not live.link.queue.draft("другая")
    close(live)
    assert not live.link.can_draft(RID) and not live.link.queue.draft(RID)


def test_nothing_is_published_until_the_person_answers(live):
    assert live.link.queue.hold(RID)
    close(live)
    assert live.step()["state"] == "ask" and live.step(100_000)["state"] == "ask"
    assert not live.server.sent("PUT|complete")
    live.program()  # перезапуск: вопрос остаётся
    assert [i["title"] for i in live.link.queue.waiting()] == ["Історія"]
    assert live.link.action("retry", {}) == "" and live.step()["state"] == "ask"  # «повторить всё» — не согласие
    assert live.link.action("share", {"id": RID, "value": True}) == ""
    assert live.step()["state"] == "watching" and not live.link.queue.waiting()


def test_answer_may_come_before_the_last_phrases(live):
    live.link.queue.share(RID, True)
    assert live.step()["state"] == "recording"
    close(live)
    assert live.step()["state"] == "watching"


def test_declined_recording_is_erased_from_the_server(live):
    live.link.queue.draft(RID)
    live.step()
    live.link.queue.share(RID, False)
    live.server.fail = [("DELETE", httpx.Response(404, text="404 page not found"))]  # прокси: сервер перезапускается
    assert live.step()["state"] == "declining"
    close(live)
    item = live.step(60)
    assert item["state"] == "declined" and live.server.sent("DELETE") == 2 and not live.server.sent("complete")
    live.server.calls.clear()
    live.step(100_000)
    assert not live.server.sent("recordings") and (live.folder / "events.jsonl").exists()
    live.link.action("retry", {"id": RID})  # передумали
    assert live.step()["state"] == "watching" and live.server.sent("PUT .*slides/") == 2


def test_declining_what_the_server_never_saw(live):
    live.server.fail = [("DELETE", error(404, "not_found"))]
    live.link.queue.share(RID, False)
    assert live.step()["state"] == "declined"


def test_turning_sending_off_and_on_keeps_the_question(live):
    live.link.queue.draft(RID)
    live.step()
    live.link.action("send", {"value": False})
    live.link.action("send", {"value": True})
    live.link.action("retry", {"id": RID})
    assert live.link.queue.hold(RID)
    close(live)
    assert live.step()["state"] == "ask" and not live.server.sent("complete")
    live.link.action("send", {"value": False})
    live.link.queue.share(RID, False)  # ответили, пока отправка выключена
    live.link.action("send", {"value": True})
    assert live.step()["state"] == "declined" and live.server.sent("DELETE") == 1


def test_answer_in_settings_is_told_to_the_program(live):
    told = []
    live.link.queue._on_decided = told.append
    live.link.action("share", {"id": RID, "value": True})
    live.link.action("share", {"id": RID, "value": False})  # уже решено
    assert told == [RID]


def test_scheduled_recording_goes_without_a_question(live):
    assert live.link.queue.hold(RID, ask=False)
    close(live)
    assert live.step()["state"] == "watching" and not live.link.queue.hold(RID)

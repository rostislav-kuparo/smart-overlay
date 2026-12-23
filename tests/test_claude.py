"""Запросы к Claude: что именно уходит на сервер (кэш, файлы, быстрый режим) — на поддельном сервере, без сети."""

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from smart_overlay import context_files
from smart_overlay.claude_client import ClaudeClient
from smart_overlay.config import DEFAULTS
from smart_overlay.i18n import set_language
from smart_overlay.llm import guess_level, make_client

MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
           "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class FakeAnthropic(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers), None))
        self._json(200, {"data": [], "has_more": False, "first_id": None, "last_id": None})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, dict(self.headers), body))
        if body.get("speed") == "fast" and self.server.fast_limited:
            return self._json(429, {"type": "error", "error": {"type": "rate_limit_error", "message": "fast limit"}},
                              {"x-should-retry": "false"})
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            start = {**MESSAGE, "stop_reason": None}
            events = [("message_start", {"type": "message_start", "message": start}),
                      ("content_block_start", {"type": "content_block_start", "index": 0,
                                               "content_block": {"type": "text", "text": ""}})]
            for word in ("Привет", ", мир"):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                       "delta": {"type": "text_delta", "text": word}}))
            events += [("content_block_stop", {"type": "content_block_stop", "index": 0}),
                       ("message_delta", {"type": "message_delta", "delta": {"stop_reason": self.server.stop_reason,
                                                                             "stop_sequence": None},
                                          "usage": {"output_tokens": 2}}),
                       ("message_stop", {"type": "message_stop"})]
            for event, data in events:
                self.wfile.write(_sse(event, data))
            return None
        if body["max_tokens"] == 0:
            return self._json(200, {**MESSAGE, "stop_reason": "max_tokens"})
        check = {"topic": "Python", "subject": "", "kind": "content", "question": "Что такое GIL в Python?", "repeats_recent": False,
                 "difficulty": self.server.difficulty}
        return self._json(200, {**MESSAGE, "content": [{"type": "text", "text": json.dumps(check, ensure_ascii=False)}]})

    def _json(self, code, data, headers=None):
        payload = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def server(monkeypatch, tmp_path):
    set_language("ru")
    monkeypatch.setattr(context_files, "CONTEXT_DIR", tmp_path / "files")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
    httpd.daemon_threads = True
    httpd.requests, httpd.fast_limited, httpd.stop_reason = [], False, "end_turn"
    httpd.difficulty = "easy"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    yield httpd
    httpd.shutdown()


@pytest.fixture
def cfg():
    cfg = copy.deepcopy(DEFAULTS)
    cfg["ai"]["provider"] = "claude"
    cfg["claude"].update(api_key="test", fast_mode=True)
    return cfg


def test_warm_up_check_and_answer_requests(server, cfg):
    notes = context_files.store_upload("конспект.txt", "GIL — глобальная блокировка".encode())
    cfg["presets"] = {"active": "Пара", "items": [{"id": "Пара", "name": "Пара", "context": "курс Python", "files": [notes]}]}
    cfg["claude"]["auto_model"] = False
    client = make_client(cfg)
    assert isinstance(client, ClaudeClient)

    client.warm_up()
    assert client.check_question("— начнём\n>>> А что такое GIL") == "Что такое GIL в Python?"
    server.fast_limited = True  # лимит быстрого режима исчерпан — ответ всё равно приходит, в обычном режиме
    chunks = list(client.answer("Вопрос: что такое GIL", b"jpeg"))
    assert "".join(c for c in chunks if isinstance(c, str)) == "Привет, мир"
    assert chunks[-1].model == "claude-opus-5-5" and chunks[-1].cost is not None

    (_, _, warm), (_, _, check), (_, _, limited), (path, headers, answer) = server.requests
    file_block = {"type": "document", "title": "конспект.txt", "cache_control": {"type": "ephemeral", "ttl": "1h"},
                  "source": {"type": "text", "media_type": "text/plain", "data": "GIL — глобальная блокировка"}}
    # Прогрев: тот же префикс (инструкции, файлы, глубина, скорость), что у настоящего ответа, и без ответа
    assert warm["max_tokens"] == 0 and warm["speed"] == "fast"
    assert warm["messages"][0]["content"] == [file_block, {"type": "text", "text": "warmup"}]
    assert warm["system"] == answer["system"] and warm["output_config"] == answer["output_config"] == {"effort": "low"}
    assert answer["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "«конспект.txt»" in answer["system"][0]["text"] and "курс Python" in answer["system"][0]["text"]

    assert check["model"] == "claude-haiku-5-5" and check["output_config"]["effort"] == "low"
    assert check["output_config"]["format"]["type"] == "json_schema"

    assert limited["speed"] == "fast" and "speed" not in answer
    assert answer["model"] == "claude-opus-5-5" and answer["stream"] is True
    assert [block["type"] for block in answer["messages"][0]["content"]] == ["document", "image", "text"]
    # Отказ модели по соображениям безопасности сервер переспрашивает у подходящей модели
    assert path.startswith("/v1/messages") and answer["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in headers["anthropic-beta"]


def test_refusal_is_reported(server, cfg):
    server.stop_reason = "refusal"
    with pytest.raises(RuntimeError, match="отказалась"):
        list(make_client(cfg).answer("вопрос", None))


def test_fast_mode_only_for_opus(server, cfg):
    cfg["claude"].update(answer_model="claude-haiku-5-5", auto_model=False)
    list(make_client(cfg).answer("вопрос", None))
    (_, headers, body), = server.requests
    assert "speed" not in body and "fallbacks" not in body  # у Haiku нет ни быстрого режима, ни подмены модели


# ---------- «авто»: модель по сложности ----------

@pytest.mark.parametrize("level, model, fast, fallbacks", [
    ("easy", "claude-haiku-5-5", False, False), ("medium", "claude-sonnet-5-5", False, True),
    ("hard", "claude-opus-5-5", True, True), ("?", "claude-sonnet-5-5", False, True)])
def test_auto_model_by_level(server, cfg, level, model, fast, fallbacks):
    client = make_client(cfg)
    chosen = client.for_level(level)
    list(chosen.answer("вопрос", None))
    body = server.requests[-1][2]
    assert body["model"] == chosen.answer_model == model
    assert (body.get("speed") == "fast") is fast and ("fallbacks" in body) is fallbacks
    assert client.answer_model == "claude-opus-5-5"  # общий клиент не меняется


def test_check_tells_the_level_and_warm_up_costs_nothing(server, cfg):
    client = make_client(cfg)
    client.warm_up()
    assert [body for _, _, body in server.requests] == [None]  # только соединение, без платных запросов
    question = client.check_question(">>> Что такое GIL")
    assert question == "Что такое GIL в Python?" and question.level == "easy"


def test_one_model_when_auto_is_off(server, cfg):
    cfg["claude"].update(auto_model=False, answer_model="claude-sonnet-5-5")
    client = make_client(cfg)
    assert client.for_level("easy") is client and client.answer_model == "claude-sonnet-5-5"


@pytest.mark.parametrize("question, screenshot, level", [
    ("Що таке реквізит?", False, "easy"), ("А кто написал «Кобзаря»?", False, "easy"), ("When did WWII end?", False, "easy"),
    ("Обчисліть інтеграл від x²", False, "hard"), ("Доведіть, що √2 ірраціональне", False, "hard"),
    ("Что такое матрица и как найти её определитель?", False, "hard"), ("Реши уравнение x + 2 = 5", False, "hard"),
    ("Чому скасували Січ і які були наслідки?", False, "medium"), ("Чем отличается стек от очереди?", False, "medium"),
    (None, True, "hard"), (None, False, "medium"), ("", True, "hard")])
def test_level_without_a_check(question, screenshot, level):
    assert guess_level(question, screenshot) == level

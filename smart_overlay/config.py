"""Настройки: схема (из неё строятся значения по умолчанию, WebUI и config.toml), чтение, проверка и запись."""

import copy
import datetime
import json
import logging
import os
import re
import threading
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .i18n import INTERFACE_LANGUAGES, T, msg, set_language, tr

APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / "SmartOverlay"
LOCAL_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SmartOverlay"
CONFIG_PATH = APP_DIR / "config.toml"
LOG_PATH = APP_DIR / "smart_overlay.log"
INSTANCE_PATH = APP_DIR / "instance.json"

log = logging.getLogger(__name__)

ANSWER_PROMPT = """\
Ты — ассистент, который в реальном времени помогает пользователю во время разговора, созвона или занятия.
Тебе передают:
- расшифровку недавней речи (распознана автоматически и может содержать ошибки — учитывай похожие по звучанию слова);
- вопрос, на который нужно ответить;
- скриншот экрана пользователя (если приложен).

Правила:
- Отвечай сразу, без вступлений и без повторения вопроса.
- Первая строка — суть ответа в 1–2 предложениях, выделенная жирным.
- Затем, если нужно, 2–5 коротких пунктов с ключевыми деталями.
- Если вопрос касается того, что видно на экране (код, задача, текст, таблица), опирайся на скриншот.
- Если нужен код — дай короткий рабочий фрагмент.
- Отвечай на языке вопроса.
"""

CHECK_PROMPT = """\
Тебе дают автоматическую расшифровку разговора (в ней бывают ошибки распознавания). \
Последняя реплика отмечена «>>>».
Определи, есть ли в ПОСЛЕДНЕЙ реплике вопрос или просьба, на которые слушателю стоит ответить \
(например: «как работает…», «расскажите про…», «объясните…», «сколько будет…», «what is…»).
Не считаются вопросом: риторические вопросы, явно оборванные на середине фразы, вопросы, на которые говорящий \
тут же отвечает сам, реплики из рекламы или фонового видео.
Также НЕ считаются вопросом организационные и технические реплики, на которые не нужен ответ по существу:
— проверка связи: «слышно меня?», «видно экран?», «звук/видео идёт?», «чути мене?», «видно презентацію?», \
«йде звук?», «can you hear me?»;
— перекличка и организация: «все подключились?», «кто отсутствует?», «можно начинать?», «готовы?», \
«есть вопросы?», «всем понятно?»;
— просьбы к группе: «включите микрофон», «напишите в чат плюс», «откройте презентацию».
Нужны только вопросы по теме занятия или разговора, на которые нужен содержательный ответ.
"""

# Важные фразы в речи лектора — выделяются в конспекте урока
BOT_SERVER = "https://bot.torvena.eu"  # бот группы: студентам остаётся ввести только код
DEFAULT_KEYPHRASES = (
    "это важно, важно запомнить, запишите, записывайте, обратите внимание, на экзамене, будет на экзамене, "
    "будет на контрольной, это надо знать, "
    "це важливо, важливо запам'ятати, запишіть, записуйте, зверніть увагу, на іспиті, буде на іспиті, "
    "на екзамені, буде на контрольній, це треба знати"
)

LANGUAGES = (
    ("ru", T("Русский", "Російська", "Russian")),
    ("uk", T("Украинский", "Українська", "Ukrainian")),
    ("en", T("Английский", "Англійська", "English")),
    ("de", T("Немецкий", "Німецька", "German")),
    ("es", T("Испанский", "Іспанська", "Spanish")),
    ("fr", T("Французский", "Французька", "French")),
    ("pl", T("Польский", "Польська", "Polish")),
)
# Название языка для инструкции модели (инструкции у нас на русском)
MODEL_LANGUAGE_NAMES = {code: name.ru.lower() for code, name in LANGUAGES}

PROVIDERS = (("gemini", T("Gemini (Google)", "Gemini (Google)", "Gemini (Google)")),
             ("claude", T("Claude (Anthropic)", "Claude (Anthropic)", "Claude (Anthropic)")))

CLAUDE_EFFORTS = (
    ("low", T("Низкая — быстрее всего", "Низька — найшвидше", "Low — fastest")),
    ("medium", T("Средняя", "Середня", "Medium")),
    ("high", T("Высокая — точнее, но медленнее", "Висока — точніше, але повільніше", "High — more accurate, slower")),
    ("xhigh", T("Очень высокая", "Дуже висока", "Extra high")),
    ("max", T("Максимальная — медленно", "Максимальна — повільно", "Max — slow")),
)

THINKING_LEVELS = (
    ("", T("По умолчанию модели", "За замовчуванням моделі", "Model default")),
    ("minimal", T("Минимальная — быстрее всего", "Мінімальна — найшвидше", "Minimal — fastest")),
    ("low", T("Низкая", "Низька", "Low")),
    ("medium", T("Средняя", "Середня", "Medium")),
    ("high", T("Высокая — точнее, но медленнее", "Висока — точніше, але повільніше", "High — more accurate, slower")),
)


@dataclass(frozen=True)
class Field:
    key: str
    default: object
    label: T
    help: T | None = None
    # text | secret | int | float | bool | select | textarea | hotkey | audio_device | monitor | hidden
    # | preset_active | preset_list | lesson_list
    kind: str = ""
    options: tuple = ()  # для select — допустимые (значение, подпись); для text — подсказки (значение, "")
    min: float | None = None
    max: float | None = None
    step: float | None = None
    save_default: bool = True  # False — значение по умолчанию не пишется в файл, чтобы получать его обновления
    quick: bool = False  # переключатель на панели «Управление»: применяется сразу, без кнопки «Сохранить»
    restart: bool | None = None  # перезапуск распознавания при изменении; None — как у раздела

    @property
    def type(self) -> str:
        if self.kind:
            return self.kind
        return {bool: "bool", int: "int", float: "float"}.get(type(self.default), "text")


@dataclass(frozen=True)
class Section:
    key: str
    title: T
    fields: tuple[Field, ...]
    restart: bool = False  # изменение перезапускает распознавание (перезагрузка модели, ~10 с)
    description: T | None = None

    def restarts(self, field: Field) -> bool:
        return self.restart if field.restart is None else field.restart


def _hotkey(key: str, default: str, label: T) -> Field:
    return Field(key, default, label, kind="hotkey")


SCHEMA: tuple[Section, ...] = (
    Section("presets", T("Предметы", "Предмети", "Subjects"), (
        Field("active", "", T("Активный предмет", "Активний предмет", "Active subject"), kind="preset_active"),
        Field("items", [], T("Предметы", "Предмети", "Subjects"), kind="preset_list"),
    ), description=T(
        "Контекст задачи, который добавляется к каждому запросу: тема, ваша роль, стек, термины — и файлы: конспект, "
        "методичка, слайды, резюме. Модели проще сориентироваться — ответы точнее и по делу. Переключать предметы можно "
        "в «Управлении», в трее и горячей клавишей.",
        "Контекст завдання, який додається до кожного запиту: тема, ваша роль, стек, терміни — і файли: конспект, "
        "методичка, слайди, резюме. Моделі легше зорієнтуватися — відповіді точніші й по суті. Перемикати предмети "
        "можна в «Керуванні», у треї та гарячою клавішею.",
        "Task context added to every request: topic, your role, tech stack, terms — plus files: notes, a manual, "
        "slides, a résumé. It helps the model get oriented, so answers are more precise. Switch subjects in Controls, "
        "in the tray menu or with a hotkey.",
    )),
    Section("files", T("Файлы контекста", "Файли контексту", "Context files"), (
        Field("enabled", True, T("Использовать файлы контекста", "Використовувати файли контексту",
                                 "Use context files"),
              T("Файлы активного предмета (лекции, конспекты). Если выключить, модель отвечает только по разговору, "
                "скриншоту и своим знаниям — и каждый вопрос дешевле. Кнопка 📚 есть и на строке состояния.",
                "Файли активного предмета (лекції, конспекти). Якщо вимкнути, модель відповідає лише за розмовою, "
                "скриншотом і своїми знаннями — і кожне питання дешевше. Кнопка 📚 є й на рядку стану.",
                "The active subject's files (lectures, notes). When off, the model answers from the conversation, "
                "the screenshot and its own knowledge only — and each question is cheaper. The 📚 button is also on "
                "the status window."),
              quick=True),
        Field("group_notes", True, T("Конспекты группы", "Конспекти групи", "Group notes"),
              T("Конспекты, которые бот опубликовал в группе, в том числе чужие, сами добавляются в контекст ответов по "
                "этому предмету. Нужна подключённая группа Telegram.",
                "Конспекти, які бот опублікував у групі, зокрема чужі, самі додаються в контекст відповідей із цього "
                "предмета. Потрібна підключена група Telegram.",
                "Notes the bot posted in the group, including other people's, are added to the context of answers for that "
                "subject. Needs a connected Telegram group.")),
        Field("mode", "auto", T("Как отправлять файлы", "Як надсилати файли", "How files are sent"),
              T("Целиком — модель видит всё, но каждый вопрос стоит дороже. Фрагменты — к вопросу прикладываются "
                "только подходящие куски текста: в десятки раз дешевле. PDF и картинки всегда уходят целиком.",
                "Повністю — модель бачить усе, але кожне питання коштує дорожче. Фрагменти — до питання додаються "
                "лише відповідні шматки тексту: у десятки разів дешевше. PDF і зображення завжди йдуть повністю.",
                "Whole: the model sees everything, but each question costs more. Fragments: only the matching parts "
                "of the text are attached — dozens of times cheaper. PDFs and images are always sent whole."),
              kind="select", options=(
                  ("auto", T("Сам решает: небольшие — целиком, большие — фрагментами",
                             "Сам вирішує: невеликі — повністю, великі — фрагментами",
                             "Automatic: small files whole, large ones as fragments")),
                  ("whole", T("Всегда целиком", "Завжди повністю", "Always whole")),
                  ("search", T("Всегда только подходящие фрагменты", "Завжди лише відповідні фрагменти",
                               "Always matching fragments only")),
              )),
        Field("whole_limit_k", 30, T("Целиком — до, тыс. токенов", "Повністю — до, тис. токенів",
                                     "Whole up to, thousand tokens"),
              T("В автоматическом режиме: если текстовые файлы предмета больше, по ним ищутся фрагменты. "
                "Полуторачасовая лекция — примерно 15–20 тысяч токенов.",
                "В автоматичному режимі: якщо текстові файли предмета більші, у них шукаються фрагменти. "
                "Півторагодинна лекція — приблизно 15–20 тисяч токенів.",
                "In automatic mode: if the subject's text files are larger, fragments are searched instead. "
                "A 90-minute lecture is roughly 15–20 thousand tokens."),
              min=5, max=500, step=5),
        Field("fragments_k", 8, T("Фрагментов к вопросу, тыс. токенов", "Фрагментів до питання, тис. токенів",
                                  "Fragments per question, thousand tokens"),
              T("Больше — модель видит больше материала, но вопрос дороже и ответ чуть медленнее.",
                "Більше — модель бачить більше матеріалу, але питання дорожче й відповідь трохи повільніша.",
                "More shows the model more material, but each question costs more and answers a bit slower."),
              min=2, max=50, step=1),
    )),
    Section("language", T("Язык", "Мова", "Language"), (
        Field("interface", "ru", T("Язык интерфейса", "Мова інтерфейсу", "Interface language"),
              T("Окно настроек, меню в трее и надписи в окне ответа.",
                "Вікно налаштувань, меню в треї та написи у вікні відповіді.",
                "Settings window, tray menu and labels in the answer window."),
              kind="select", options=tuple((code, T(name, name, name)) for code, name in INTERFACE_LANGUAGES)),
        Field("speech", "ru", T("Язык речи", "Мова розмови", "Speech language"),
              T("На каком языке говорят в звуке, который распознаётся. Автоопределение на коротких фразах иногда "
                "ошибается — лучше указать язык явно.",
                "Якою мовою говорять у звуці, що розпізнається. Автовизначення на коротких фразах іноді помиляється — "
                "краще вказати мову явно.",
                "The language spoken in the audio. Auto-detection sometimes fails on short phrases, so it's better "
                "to set it explicitly."),
              kind="select", restart=True,
              options=LANGUAGES + (("auto", T("Определять автоматически", "Визначати автоматично", "Detect automatically")),)),
        Field("answer", "auto", T("Язык ответов", "Мова відповідей", "Answer language"),
              T("На каком языке модель пишет ответы.", "Якою мовою модель пише відповіді.",
                "The language the model answers in."),
              kind="select", options=(("auto", T("Как в вопросе", "Як у питанні", "Same as the question")),) + LANGUAGES),
    )),
    Section("ai", T("Модель ИИ", "Модель ШІ", "AI model"), (
        Field("provider", "gemini", T("Кто отвечает", "Хто відповідає", "Who answers"),
              T("Переключается сразу. Ниже — настройки того, кто отвечает сейчас. Быстро сменить можно и на панели.",
                "Перемикається одразу. Нижче — налаштування того, хто відповідає зараз. Швидко змінити можна й на панелі.",
                "Switches right away. Below are the settings of the one answering now. The toolbar can switch it too."),
              kind="select", options=PROVIDERS),
    )),
    Section("gemini", T("Gemini", "Gemini", "Gemini"), (
        Field("api_key", "", T("Ключ API", "Ключ API", "API key"),
              T("Бесплатно: aistudio.google.com/apikey. Хранится только в файле настроек на этом ПК. Если пусто — "
                "берётся из переменной окружения GEMINI_API_KEY.",
                "Безкоштовно: aistudio.google.com/apikey. Зберігається лише у файлі налаштувань на цьому ПК. Якщо "
                "порожньо — береться зі змінної середовища GEMINI_API_KEY.",
                "Free at aistudio.google.com/apikey. Stored only in the settings file on this PC. If empty, the "
                "GEMINI_API_KEY environment variable is used."),
              kind="secret"),
        Field("answer_model", "gemini-3.8-flash", T("Модель для ответа", "Модель для відповіді", "Answer model"),
              T("Получает вопрос, контекст разговора и скриншот.", "Отримує питання, контекст розмови та скриншот.",
                "Receives the question, conversation context and screenshot."),
              options=(("gemini-3.8-flash", ""), ("gemini-3.6-flash", ""), ("gemini-3.1-pro-preview", ""))),
        Field("answer_thinking", "low",
              T("Глубина размышлений при ответе", "Глибина міркувань під час відповіді", "Answer thinking level"),
              T("Больше — точнее, но медленнее. У gemini-3.8-flash минимальный уровень — «Низкая».",
                "Більше — точніше, але повільніше. У gemini-3.8-flash мінімальний рівень — «Низька».",
                "Higher is more accurate but slower. The lowest level for gemini-3.8-flash is “Low”."),
              kind="select", options=THINKING_LEVELS),
        Field("check_model", "gemini-3.5-flash-lite",
              T("Модель для проверки «это вопрос?»", "Модель для перевірки «це питання?»",
                "Model for the “is it a question?” check"),
              T("Быстрая дешёвая модель, вызывается на каждую фразу, похожую на вопрос.",
                "Швидка дешева модель, викликається на кожну фразу, схожу на питання.",
                "A fast, cheap model called for every phrase that looks like a question."),
              options=(("gemini-3.5-flash-lite", ""), ("gemini-3.1-flash-lite", ""))),
        Field("check_thinking", "minimal",
              T("Глубина размышлений при проверке", "Глибина міркувань під час перевірки", "Check thinking level"),
              kind="select", options=THINKING_LEVELS),
    )),
    Section("claude", T("Claude", "Claude", "Claude"), (
        Field("api_key", "", T("Ключ API", "Ключ API", "API key"),
              T("Создаётся на platform.claude.com → API keys (платно, по токенам). Хранится только в файле настроек "
                "на этом ПК. Если пусто — берётся из переменной окружения ANTHROPIC_API_KEY.",
                "Створюється на platform.claude.com → API keys (платно, за токени). Зберігається лише у файлі "
                "налаштувань на цьому ПК. Якщо порожньо — береться зі змінної середовища ANTHROPIC_API_KEY.",
                "Create one at platform.claude.com → API keys (paid per token). Stored only in the settings file on "
                "this PC. If empty, the ANTHROPIC_API_KEY environment variable is used."),
              kind="secret"),
        Field("auto_model", True, T("Подбирать модель под вопрос", "Добирати модель під питання", "Pick the model per question"),
              T("Простой вопрос — Haiku, средний — Sonnet, сложный — Opus. Сложность оценивает та же проверка «это вопрос?», "
                "лишнего запроса нет. Выключите, чтобы всегда отвечала одна модель.",
                "Просте питання — Haiku, середнє — Sonnet, складне — Opus. Складність оцінює та сама перевірка «це "
                "питання?», зайвого запиту немає. Вимкніть, щоб завжди відповідала одна модель.",
                "Easy questions go to Haiku, medium to Sonnet, hard to Opus. The same “is it a question?” check rates the "
                "difficulty, so there is no extra request. Turn it off to always use one model.")),
        Field("answer_model", "claude-opus-5-5", T("Модель для ответа", "Модель для відповіді", "Answer model"),
              T("claude-opus-5-5 — самая умная; claude-sonnet-5-5 и claude-haiku-5-5 — быстрее и дешевле.",
                "claude-opus-5-5 — найрозумніша; claude-sonnet-5-5 і claude-haiku-5-5 — швидші й дешевші.",
                "claude-opus-5-5 is the smartest; claude-sonnet-5-5 and claude-haiku-5-5 are faster and cheaper."),
              options=(("claude-opus-5-5", ""), ("claude-sonnet-5-5", ""), ("claude-haiku-5-5", ""))),
        Field("answer_effort", "low", T("Глубина размышлений при ответе", "Глибина міркувань під час відповіді",
                                        "Answer effort"),
              T("Больше — точнее, но первые слова появляются позже.",
                "Більше — точніше, але перші слова з'являються пізніше.",
                "Higher is more accurate, but the first words appear later."),
              kind="select", options=CLAUDE_EFFORTS),
        Field("fast_mode", False, T("Быстрый режим", "Швидкий режим", "Fast mode"),
              T("Только для claude-opus-5-5: текст печатается до 2,5 раза быстрее, но токены вдвое дороже.",
                "Лише для claude-opus-5-5: текст друкується до 2,5 раза швидше, але токени вдвічі дорожчі.",
                "claude-opus-5-5 only: text streams up to 2.5× faster, at twice the token price.")),
        Field("check_model", "claude-haiku-5-5",
              T("Модель для проверки «это вопрос?»", "Модель для перевірки «це питання?»",
                "Model for the “is it a question?” check"),
              T("Быстрая дешёвая модель, вызывается на каждую фразу, похожую на вопрос.",
                "Швидка дешева модель, викликається на кожну фразу, схожу на питання.",
                "A fast, cheap model called for every phrase that looks like a question."),
              options=(("claude-haiku-5-5", ""), ("claude-sonnet-5-5", ""))),
        Field("check_effort", "low", T("Глубина размышлений при проверке", "Глибина міркувань під час перевірки",
                                       "Check effort"),
              kind="select", options=CLAUDE_EFFORTS[:3]),
        Field("daily_limit", 2.0, T("Лимит расходов в день, $", "Ліміт витрат на день, $", "Daily spending limit, $"),
              T("Когда примерные расходы на Claude за сегодня достигают лимита, отвечает Gemini. 0 — без лимита. "
                "Это страховка программы; жёсткий лимит задайте ещё и в консоли Anthropic (Settings → Limits).",
                "Коли приблизні витрати на Claude за сьогодні сягають ліміту, відповідає Gemini. 0 — без ліміту. "
                "Це запобіжник програми; жорсткий ліміт задайте ще й у консолі Anthropic (Settings → Limits).",
                "When today's estimated Claude spending reaches the limit, Gemini answers instead. 0 means no limit. "
                "This is the app's safeguard; also set a hard limit in the Anthropic console (Settings → Limits)."),
              min=0.0, max=100.0, step=0.5),
    )),
    Section("audio", T("Звук", "Звук", "Audio"), (
        Field("device", "", T("Устройство вывода", "Пристрій виведення", "Output device"),
              T("Распознаётся то, что играет на этом устройстве. По умолчанию — устройство, выбранное в Windows.",
                "Розпізнається те, що грає на цьому пристрої. За замовчуванням — пристрій, вибраний у Windows.",
                "Audio playing on this device is transcribed. By default, the device selected in Windows."),
              kind="audio_device"),
        Field("vad_threshold", 0.5, T("Чувствительность к речи", "Чутливість до мовлення", "Speech sensitivity"),
              T("Выше — меньше реакции на шум и музыку, но тихая речь может пропускаться.",
                "Вище — менше реакції на шум і музику, але тихе мовлення може пропускатися.",
                "Higher reacts less to noise and music, but quiet speech may be missed."),
              min=0.1, max=0.9, step=0.05),
        Field("min_silence_ms", 700, T("Пауза в конце фразы, мс", "Пауза в кінці фрази, мс", "End-of-phrase pause, ms"),
              T("Меньше — ответ приходит быстрее, но вопрос чаще режется на части.",
                "Менше — відповідь приходить швидше, але питання частіше ріжеться на частини.",
                "Lower answers sooner but splits questions more often."),
              min=300, max=2000, step=50),
        Field("min_speech_ms", 400, T("Минимальная длина фразы, мс", "Мінімальна довжина фрази, мс",
                                      "Minimum phrase length, ms"),
              T("Более короткие звуки игнорируются.", "Коротші звуки ігноруються.", "Shorter sounds are ignored."),
              min=100, max=2000, step=50),
        Field("max_phrase_s", 25, T("Максимальная длина фразы, с", "Максимальна довжина фрази, с",
                                    "Maximum phrase length, s"),
              T("Длинный монолог режется на куски такой длины.", "Довгий монолог ріжеться на шматки такої довжини.",
                "Long monologues are cut into chunks of this length."),
              min=5, max=60, step=1),
    ), restart=True),
    Section("whisper", T("Распознавание речи", "Розпізнавання мовлення", "Speech recognition"), (
        Field("role", "speech", T("Что делает этот ПК", "Що робить цей ПК", "What this PC does"),
              T("Слайды и отметки записываются и без распознавания речи — для слабых ПК. «Только получать конспекты»: "
                "ничего не записывать, конспекты приходят в группу Telegram от других.",
                "Слайди та позначки записуються й без розпізнавання мовлення — для слабких ПК. «Лише отримувати "
                "конспекти»: нічого не записувати, конспекти приходять у групу Telegram від інших.",
                "Slides and marks are recorded even without speech recognition — for weak PCs. “Only receive notes”: "
                "record nothing, notes come to the Telegram group from others."),
              kind="select", options=(
                  ("speech", T("Распознавать речь", "Розпізнавати мовлення", "Recognize speech")),
                  ("slides", T("Только слайды и отметки", "Лише слайди та позначки", "Slides and marks only")),
                  ("receive", T("Только получать конспекты", "Лише отримувати конспекти", "Only receive notes")),
              )),
        Field("model", "tinyasr", T("Модель распознавания", "Модель розпізнавання", "Recognition model"),
              T("Скачивается при первом запуске. Модели меньше работают быстрее, но ошибаются чаще.",
                "Завантажується під час першого запуску. Менші моделі працюють швидше, але частіше помиляються.",
                "Downloaded on first run. Smaller models are faster but make more mistakes."),
              kind="select", options=(
                  ("tinyasr", T("TinyASR — слова на лету, без видеокарты (40 МБ; укр., рус., англ.)",
                                "TinyASR — слова на льоту, без відеокарти (40 МБ; укр., рос., англ.)",
                                "TinyASR — live words, no GPU (40 MB; Ukrainian, Russian, English)")),
                  ("large-v3-turbo", T("large-v3-turbo — для видеокарты (1,6 ГБ)", "large-v3-turbo — для відеокарти (1,6 ГБ)",
                                       "large-v3-turbo — for a GPU (1.6 GB)")),
                  ("large-v3", T("large-v3 — точнее, медленнее (3 ГБ)", "large-v3 — точніша, повільніша (3 ГБ)",
                                 "large-v3 — more accurate, slower (3 GB)")),
                  ("medium", T("medium (1,5 ГБ)", "medium (1,5 ГБ)", "medium (1.5 GB)")),
                  ("small", T("small — быстрая (0,5 ГБ)", "small — швидка (0,5 ГБ)", "small — fast (0.5 GB)")),
                  ("base", T("base — очень быстрая, неточная", "base — дуже швидка, неточна", "base — very fast, inaccurate")),
              )),
        Field("device", "cuda", T("Где распознавать", "Де розпізнавати", "Run on"), kind="select", options=(
            ("cuda", T("Видеокарта NVIDIA (CUDA)", "Відеокарта NVIDIA (CUDA)", "NVIDIA GPU (CUDA)")),
            ("cpu", T("Процессор — медленно", "Процесор — повільно", "CPU — slow")),
        ), help=T("TinyASR всегда работает на процессоре. Whisper на процессоре распознаёт по несколько "
                  "фраз сразу, поэтому во время записи лекции ответы на вопросы выключены.",
                  "TinyASR завжди працює на процесорі. Whisper на процесорі розпізнає по кілька фраз "
                  "одразу, тому під час запису лекції відповіді на питання вимкнені.",
                  "TinyASR always runs on the CPU. Whisper on the CPU recognizes several phrases at once, "
                  "so answers to questions are off while a lecture is being recorded.")),
        Field("compute_type", "float16", T("Точность вычислений", "Точність обчислень", "Compute precision"),
              T("Для процессора выберите int8.", "Для процесора виберіть int8.", "Choose int8 for the CPU."),
              kind="select", options=(
                  ("float16", T("float16 — для видеокарты", "float16 — для відеокарти", "float16 — for GPU")),
                  ("int8_float16", T("int8_float16 — меньше видеопамяти", "int8_float16 — менше відеопам'яті",
                                     "int8_float16 — less VRAM")),
                  ("int8_float32", T("int8_float32 — для GTX 10xx", "int8_float32 — для GTX 10xx",
                                     "int8_float32 — for GTX 10xx")),
                  ("int8", T("int8 — для процессора", "int8 — для процесора", "int8 — for CPU")),
              )),
        Field("beam_size", 5, T("Ширина поиска (beam size)", "Ширина пошуку (beam size)", "Beam size"),
              T("1 — чуть быстрее, 5 — чуть точнее.", "1 — трохи швидше, 5 — трохи точніше.",
                "1 is slightly faster, 5 slightly more accurate."),
              min=1, max=10, step=1),
        Field("live", True, T("Слова на лету", "Слова на льоту", "Live words"),
              T("Речь видна в панели, пока её ещё говорят, а вопрос проверяется, не дожидаясь паузы, — ответ приходит "
                "раньше. Нагружает процессор, пока кто-то говорит. Работает только с TinyASR.",
                "Мовлення видно в панелі, поки його ще вимовляють, а питання перевіряється, не чекаючи паузи, — "
                "відповідь приходить раніше. Навантажує процесор, поки хтось говорить. Працює лише з TinyASR.",
                "Speech shows in the panel while it's still being spoken, and a question is checked without waiting for "
                "the pause, so answers come sooner. Uses the CPU while someone is talking. TinyASR only.")),
        Field("terms", "", T("Термины и фамилии", "Терміни та прізвища", "Terms and names"),
              T("Редкие слова ваших занятий, через запятую: «Потебня, фразеологізм, Шевельов». TinyASR будет писать их "
                "правильнее; учитываются первые 60. На Whisper не влияет.",
                "Рідкісні слова ваших занять, через кому: «Потебня, фразеологізм, Шевельов». TinyASR писатиме їх "
                "правильніше; враховуються перші 60. На Whisper не впливає.",
                "Rare words from your classes, comma-separated. TinyASR will spell them better; the first 60 are used. "
                "Doesn't affect Whisper.")),
    ), restart=True),
    Section("detector", T("Определение вопросов", "Визначення питань", "Question detection"), (
        Field("auto_answer", True, T("Отвечать автоматически", "Відповідати автоматично", "Answer automatically"),
              T("Если выключить, программа только слушает и копит контекст, а отвечает по команде «Спросить вручную».",
                "Якщо вимкнути, програма лише слухає та накопичує контекст, а відповідає за командою «Запитати вручну».",
                "When off, the app only listens and keeps context; it answers on the “Ask manually” command."),
              quick=True),
        Field("use_llm_check", True, T("Проверять вопрос через модель ИИ", "Перевіряти питання через модель ШІ",
                                       "Confirm questions with the AI model"),
              T("Если выключить, ответ приходит на ~0,9 с быстрее, но ложных срабатываний больше.",
                "Якщо вимкнути, відповідь приходить на ~0,9 с швидше, але хибних спрацювань більше.",
                "When off, answers arrive ~0.9 s sooner but with more false triggers."),
              quick=True),
        Field("rhetorical_wait_ms", 1000, T("Ждать после вопроса, мс", "Чекати після питання, мс",
                                            "Wait after a question, ms"),
              T("Если сразу после вопроса говорящий продолжает (например, лектор сам объясняет термин), вопрос "
                "перепроверяется вместе с продолжением — так отсеиваются риторические вопросы. Проверка вопроса и так "
                "идёт около секунды, поэтому до ~1000 мс ожидание почти не добавляет задержки. 0 — не ждать.",
                "Якщо одразу після питання мовець продовжує (наприклад, лектор сам пояснює термін), питання "
                "перевіряється ще раз разом із продовженням — так відсіюються риторичні питання. Перевірка питання й так "
                "триває близько секунди, тому до ~1000 мс очікування майже не додає затримки. 0 — не чекати.",
                "If the speaker keeps talking right after a question (say, the lecturer explains the term), the "
                "question is re-checked with the continuation — this filters out rhetorical questions. The check takes "
                "about a second anyway, so up to ~1000 ms adds almost no delay. 0 means don't wait."),
              min=0, max=3000, step=100),
        Field("check_by", "gemini", T("Кто проверяет «это вопрос?»", "Хто перевіряє «це питання?»",
                                      "Who runs the “is it a question?” check"),
              T("Gemini (flash-lite) проверяет за ~0,8 с и бесплатно, Claude Haiku — за ~1,5 с. Если ключа Gemini нет, "
                "проверяет тот же сервис, что отвечает.",
                "Gemini (flash-lite) перевіряє за ~0,8 с і безкоштовно, Claude Haiku — за ~1,5 с. Якщо ключа Gemini "
                "немає, перевіряє той самий сервіс, що відповідає.",
                "Gemini (flash-lite) checks in ~0.8 s for free, Claude Haiku in ~1.5 s. Without a Gemini key, the "
                "answering service checks."),
              kind="select", options=(
                  ("gemini", T("Всегда Gemini — быстрее и бесплатно", "Завжди Gemini — швидше й безкоштовно",
                               "Always Gemini — faster and free")),
                  ("same", T("Тот же сервис, что отвечает", "Той самий сервіс, що відповідає",
                             "The answering service")),
              )),
        Field("early_answer", "gemini", T("Начинать ответ, не дожидаясь проверки",
                                          "Починати відповідь, не чекаючи перевірки",
                                          "Start answering before the check finishes"),
              T("Ответ готовится одновременно с проверкой «это вопрос?» и появляется на 0,5–1 с раньше. Если проверка "
                "решит, что это не вопрос, ответ отменяется, но начало запроса уже оплачено — с Claude это лишние "
                "деньги на каждую ложную тревогу.",
                "Відповідь готується одночасно з перевіркою «це питання?» і з'являється на 0,5–1 с раніше. Якщо "
                "перевірка вирішить, що це не питання, відповідь скасовується, але початок запиту вже оплачено — з "
                "Claude це зайві гроші на кожну хибну тривогу.",
                "The answer is prepared while the “is it a question?” check runs, so it shows up 0.5–1 s sooner. If "
                "the check says it isn't a question, the answer is cancelled, but the request is already paid for — "
                "with Claude that's extra money for every false alarm."),
              kind="select", options=(
                  ("gemini", T("Только с Gemini (бесплатно)", "Лише з Gemini (безкоштовно)", "Only with Gemini (free)")),
                  ("always", T("Всегда", "Завжди", "Always")),
                  ("never", T("Никогда", "Ніколи", "Never")),
              )),
        Field("names", "", T("Ваше имя", "Ваше ім'я", "Your name"),
              T("Как к вам обращаются, через запятую: «Ростислав, Ростик». Фраза с вашим именем и следующая за ней "
                "считаются возможным вопросом к вам, а распознавание речи правильнее пишет имя.",
                "Як до вас звертаються, через кому: «Ростислав, Ростик». Фраза з вашим ім'ям і наступна за нею "
                "вважаються можливим питанням до вас, а розпізнавання мовлення правильніше пише ім'я.",
                "What people call you, comma-separated: “Alex, Sasha”. A phrase with your name and the next one are "
                "treated as a possible question to you, and speech recognition spells the name better.")),
        Field("memory_minutes", 40, T("Память лекции, мин", "Пам'ять лекції, хв", "Lecture memory, min"),
              T("Сколько последней речи учитывать в ответе. Claude видит не больше 10 минут, чтобы вопросы не дорожали; "
                "проверка «это вопрос?» — тоже 10. После длинного перерыва память начинается заново.",
                "Скільки останнього мовлення враховувати у відповіді. Claude бачить не більше 10 хвилин, щоб питання не "
                "дорожчали; перевірка «це питання?» — теж 10. Після довгої перерви пам'ять починається заново.",
                "How much recent speech an answer takes into account. Claude sees at most 10 minutes, to keep questions "
                "cheap; so does the “is it a question?” check. After a long break the memory starts over."),
              min=2, max=60, step=1),
    )),
    Section("screenshot", T("Скриншот", "Скриншот", "Screenshot"), (
        Field("enabled", True, T("Прикладывать скриншот", "Додавати скриншот", "Attach a screenshot"),
              T("К автоответу — то, что сейчас показывают в Teams; не показывают — без снимка. По кнопке «Спросить» — весь "
                "экран: код, задача, таблица.",
                "До автовідповіді — те, що зараз показують у Teams; не показують — без знімка. За кнопкою «Запитати» — увесь "
                "екран: код, задача, таблиця.",
                "Automatic answers get what is being shared in Teams, or no picture if nothing is. The Ask button sends the "
                "whole screen: code, a task, a table."),
              quick=True),
        Field("monitor", 1, T("Монитор", "Монітор", "Monitor"), kind="monitor"),
        Field("max_side", 1600, T("Максимальный размер, px", "Максимальний розмір, px", "Maximum size, px"),
              T("Снимок уменьшается до этого размера по длинной стороне.",
                "Знімок зменшується до цього розміру по довшій стороні.",
                "The screenshot is scaled down to this size on its longer side."),
              min=640, max=3840, step=80),
        Field("jpeg_quality", 80, T("Качество JPEG", "Якість JPEG", "JPEG quality"), min=30, max=95, step=5),
    )),
    # ---------- письмо на стекле (glass.py) ----------
    Section("glass", T("Письмо на стекле", "Написи на склі", "Writing on glass"), (
        Field("enabled", True, T("Ответы прямо на экране", "Відповіді просто на екрані", "Answers right on the screen"),
              T("Горячая клавиша — снимок экрана, и у каждого пропуска, вопроса или варианта ответа появляется точка "
                "с коротким ответом. Ещё раз — убрать.",
                "Гаряча клавіша — знімок екрана, і біля кожного пропуску, питання чи варіанта відповіді з'являється "
                "крапка з короткою відповіддю. Ще раз — прибрати.",
                "A hotkey takes a screenshot and puts a dot with a short answer next to every blank, question or "
                "answer option. Press it again to clear."),
              quick=True),
        Field("monitor", 0, T("Монитор", "Монітор", "Monitor"),
              T("«Под курсором» — тот монитор, где сейчас мышь.", "«Під курсором» — той монітор, де зараз миша.",
                "“Under the cursor” — the monitor the mouse is on."), kind="monitor"),
        Field("max_side", 2560, T("Размер снимка, px", "Розмір знімка, px", "Screenshot size, px"),
              T("Больше — точнее метки на мелком тексте, но дольше и дороже. Claude получает не больше 2576.",
                "Більше — точніші мітки на дрібному тексті, але довше й дорожче. Claude отримує не більше 2576.",
                "Larger is more precise on small text but slower and pricier. Claude gets at most 2576."),
              min=1024, max=3840, step=128),
        Field("claude_effort", "medium", T("Глубина размышлений Claude", "Глибина міркувань Claude", "Claude effort"),
              T("На «низкой» Claude (особенно Haiku) часто ставит метку варианта ответа не на ту строку. "
                "«Средняя» — точно и всё ещё быстро.",
                "На «низькій» Claude (особливо Haiku) часто ставить мітку варіанта відповіді не на той рядок. "
                "«Середня» — точно й усе ще швидко.",
                "On “low”, Claude (especially Haiku) often puts the mark for an answer option on the wrong line. "
                "“Medium” is accurate and still fast."),
              kind="select", options=CLAUDE_EFFORTS),
        Field("esc_clears", True, T("Esc убирает метки", "Esc прибирає мітки", "Esc clears the marks"),
              T("Пока метки на экране, Esc не доходит до других программ.",
                "Поки мітки на екрані, Esc не доходить до інших програм.",
                "While marks are shown, Esc doesn't reach other apps.")),
    ), description=T(
        "Сервис и предмет — те же, что для обычных ответов. Горячие клавиши — в разделе «Горячие клавиши».",
        "Сервіс і предмет — ті самі, що для звичайних відповідей. Гарячі клавіші — у розділі «Гарячі клавіші».",
        "Uses the same service and subject as regular answers. Hotkeys are in the Hotkeys section.",
    )),
    # ---------- конспект урока (lecture.py, lecture_notes.py) ----------
    Section("lecture", T("Конспект урока", "Конспект уроку", "Lecture notes"), (
        Field("source", "teams", T("Что снимать", "Що знімати", "What to capture"),
              T("Слайды сохраняются, только пока в Teams кто-то показывает экран или презентацию. Другие окна поверх Teams "
                "в них не попадут, но сворачивать его нельзя.",
                "Слайди зберігаються, лише поки в Teams хтось показує екран або презентацію. Інші вікна поверх Teams у них "
                "не потраплять, але згортати його не можна.",
                "Slides are saved only while someone is sharing a screen or a presentation in Teams. Other windows on top of "
                "Teams stay out of them, but don't minimize it."),
              kind="select", options=(
                  ("teams", T("Демонстрацию в Teams", "Демонстрацію в Teams", "The screen share in Teams")),
                  ("monitor", T("Весь монитор всегда (Zoom, Meet)", "Увесь монітор завжди (Zoom, Meet)",
                                "The whole monitor, always (Zoom, Meet)")),
              )),
        Field("interval_s", 1.5, T("Сравнивать экран раз в, с", "Порівнювати екран раз на, с", "Compare the screen every, s"),
              min=0.5, max=5.0, step=0.5),
        Field("sensitivity", 5, T("Новый слайд, если изменилось, %", "Новий слайд, якщо змінилося, %",
                                  "New slide when changed, %"),
              T("Меньше — чаще новые слайды (в том числе от мелких изменений), больше — реже. Видео преподавателя "
                "и плитки участников не учитываются: программа сама замечает места, которые всё время меняются.",
                "Менше — частіше нові слайди (зокрема від дрібних змін), більше — рідше. Відео викладача "
                "й плитки учасників не враховуються: програма сама помічає місця, що весь час змінюються.",
                "Lower means more slides (including from small changes), higher means fewer. The lecturer's video and "
                "participant tiles are ignored: the app notices areas that change all the time."),
              min=1, max=50, step=1),
        Field("keyphrases", DEFAULT_KEYPHRASES, T("Важные фразы", "Важливі фрази", "Key phrases"),
              T("Через запятую. Фраза, в которой прозвучало одно из них, выделяется в конспекте.",
                "Через кому. Фраза, у якій прозвучала одна з них, виділяється в конспекті.",
                "Comma-separated. A phrase containing one of them is highlighted in the notes."),
              kind="textarea", save_default=False),
        Field("offer", True, T("Предлагать запись на встрече", "Пропонувати запис на зустрічі", "Offer to record meetings"),
              T("Вы зашли на встречу Teams — посреди экрана появится вопрос «Записать эту пару?». Нажали «Не сейчас» — до "
                "конца встречи больше не спросит.",
                "Ви зайшли на зустріч Teams — посеред екрана з'явиться питання «Записати цю пару?». Натиснули «Не зараз» — "
                "до кінця зустрічі більше не спитає.",
                "When you join a Teams meeting, “Record this class?” appears in the middle of the screen. Choose “Not now” "
                "and it won't ask again until the meeting ends.")),
        Field("auto_start", False, T("Начинать запись, когда открыта встреча Teams",
                                     "Починати запис, коли відкрита зустріч Teams", "Start recording when a Teams meeting is open"),
              T("Программа сама замечает встречу и пишет конспект с её названием, а когда встреча закрыта — "
                "останавливает запись. Остановили вручную — до конца этой встречи больше не начинает.",
                "Програма сама помічає зустріч і пише конспект з її назвою, а коли зустріч закрита — зупиняє "
                "запис. Зупинили вручну — до кінця цієї зустрічі більше не починає.",
                "The app notices the meeting and records notes under its name, and stops when the meeting is "
                "closed. If you stop it yourself, it won't start again until this meeting ends.")),
        Field("answer_questions", False, T("Отвечать на вопросы во время записи", "Відповідати на питання під час запису",
                                           "Answer questions while recording"),
              T("Выключено — окна с ответами не появляются, пока идёт запись конспекта.",
                "Вимкнено — вікна з відповідями не з'являються, поки триває запис конспекту.",
                "Off: no answer windows pop up while the notes are being recorded.")),
        Field("ai_summary", False, T("Выжимка ИИ в конце", "Стислий виклад ШІ наприкінці", "AI summary at the end"),
              T("После урока выбранная модель пишет короткую выжимку: главное, по темам и что велели запомнить. "
                "Уходит только текст урока, без слайдов и файлов предмета.",
                "Після уроку вибрана модель пише короткий виклад: головне, за темами і що наказали запам'ятати. "
                "Надсилається лише текст уроку, без слайдів і файлів предмета.",
                "After the lesson the selected model writes a short summary: key points, by topic and what to "
                "remember. Only the lesson text is sent, no slides or subject files.")),
        Field("attach_to_preset", True, T("Прикреплять конспект к предмету", "Прикріплювати конспект до предмета",
                                          "Attach the notes to the subject"),
              T("Готовый конспект (выжимка и текст) сам добавляется к предмету записи, и на следующих занятиях модель "
                "отвечает с учётом пройденного.",
                "Готовий конспект (виклад і текст) сам додається до предмета запису, і на наступних заняттях модель "
                "відповідає з урахуванням пройденого.",
                "The finished notes (summary and text) are added to the recording's subject, so in later classes the model "
                "answers with what was covered in mind.")),
        Field("open_when_done", True, T("Открыть конспект, когда готов", "Відкрити конспект, коли готовий",
                                        "Open the notes when ready")),
        Field("folder", "", T("Папка для конспектов", "Тека для конспектів", "Notes folder"),
              T("Пусто — «Документы\\Smart Overlay\\Конспекты». У каждого урока своя папка: слайды, полный текст, "
                "конспект.html и конспект.md.",
                "Порожньо — «Документи\\Smart Overlay\\Конспекти». У кожного уроку своя тека: слайди, повний текст, "
                "конспект.html і конспект.md.",
                "Empty means Documents\\Smart Overlay\\Конспекты. Each lesson gets its own folder: slides, the full "
                "text, конспект.html and конспект.md.")),
    ), description=T(
        "Кнопка ● на панели, пункт в трее или Ctrl+Alt+L: программа записывает речь и сохраняет слайд каждый раз, "
        "когда картинка на экране сменилась. Ctrl+Alt+K — отметить важный момент. После остановки — конспект: "
        "каждый слайд, а под ним то, что говорили, пока он был на экране.",
        "Кнопка ● на панелі, пункт у треї або Ctrl+Alt+L: програма записує мовлення і зберігає слайд щоразу, "
        "коли картинка на екрані змінилася. Ctrl+Alt+K — позначити важливий момент. Після зупинки — конспект: "
        "кожен слайд, а під ним те, що казали, поки він був на екрані.",
        "The ● toolbar button, the tray item or Ctrl+Alt+L: the app records speech and saves a slide every time "
        "the picture on screen changes. Ctrl+Alt+K marks an important moment. When you stop, you get notes: "
        "each slide followed by what was said while it was on screen.",
    )),
    Section("schedule", T("Расписание уроков", "Розклад уроків", "Lesson schedule"), (
        Field("enabled", False, T("Заходить на уроки по расписанию", "Заходити на уроки за розкладом",
                                  "Join lessons on schedule"),
              T("За минуту до начала программа открывает встречу в Teams под вашей учётной записью, выключает "
                "микрофон и камеру и нажимает «Присоединиться». Если кнопок не нашлось — не жмёт наугад, а "
                "просит зайти самим.",
                "За хвилину до початку програма відкриває зустріч у Teams під вашим обліковим записом, вимикає "
                "мікрофон і камеру й натискає «Приєднатися». Якщо кнопок не знайшлося — не тисне навмання, а "
                "просить зайти самостійно.",
                "A minute before the start the app opens the meeting in Teams under your account, turns the "
                "microphone and camera off and presses Join. If it can't find the buttons it doesn't click "
                "blindly and asks you to join yourself.")),
        Field("join_before_min", 1, T("Заходить заранее, мин", "Заходити заздалегідь, хв", "Join early, min"),
              min=0, max=15, step=1),
        Field("record", True, T("Записывать конспект урока", "Записувати конспект уроку", "Record lecture notes")),
        Field("leave", True, T("Выходить из встречи после урока", "Виходити із зустрічі після уроку",
                               "Leave the meeting after the lesson"),
              T("Когда время урока вышло и 3 минуты никто не говорит — или когда прошло ещё столько минут, "
                "сколько указано ниже. Если встречу завершили раньше, запись останавливается сама.",
                "Коли час уроку минув і 3 хвилини ніхто не говорить — або коли минуло ще стільки хвилин, "
                "скільки вказано нижче. Якщо зустріч завершили раніше, запис зупиняється сам.",
                "When the lesson time is over and nobody has spoken for 3 minutes — or after the extra minutes "
                "below. If the meeting ends earlier, recording stops by itself.")),
        Field("leave_after_min", 10, T("Не дольше конца урока плюс, мин", "Не довше кінця уроку плюс, хв",
                                       "At most lesson end plus, min"), min=0, max=60, step=1),
        Field("autostart", True, T("Запускать программу к уроку", "Запускати програму до уроку",
                                   "Start the app for the lesson"),
              T("Задание в Планировщике Windows запускает Smart Overlay за пару минут до урока, если он закрыт, "
                "и будит компьютер из сна.",
                "Завдання в Планувальнику Windows запускає Smart Overlay за кілька хвилин до уроку, якщо його "
                "закрито, і будить комп'ютер зі сну.",
                "A Windows Task Scheduler task starts Smart Overlay a couple of minutes before the lesson if it's "
                "closed, and wakes the computer from sleep.")),
        Field("lessons", [], T("Уроки", "Уроки", "Lessons"), kind="lesson_list"),
    ), description=T(
        "Уроки по дням недели со ссылкой на встречу Teams. Ссылку можно скопировать в Teams: событие в "
        "календаре → «Копировать ссылку». Предмет урока включается на время встречи — конспект прикрепится к нему.",
        "Уроки за днями тижня з посиланням на зустріч Teams. Посилання можна скопіювати в Teams: подія в "
        "календарі → «Копіювати посилання». Предмет уроку вмикається на час зустрічі — конспект прикріпиться до нього.",
        "Lessons by weekday with a Teams meeting link. Copy the link in Teams: the calendar event → Copy link. "
        "The lesson's subject is switched on for the meeting, and the notes are attached to it.",
    )),
    # Этот раздел страница рисует сама (renderTelegram): остальное о группе живёт вне настроек — telegram_link.py
    Section("telegram", T("Группа в Telegram", "Група в Telegram", "Telegram group"), (
        Field("server", BOT_SERVER, T("Адрес сервера бота", "Адреса сервера бота", "Bot server address"), kind="text"),
        Field("send", False, T("Отправлять лекции в группу", "Надсилати лекції в групу", "Send lectures to the group")),
    )),
    Section("updates", T("Обновления", "Оновлення", "Updates"), (
        Field("auto", True, T("Скачивать новые версии самим", "Завантажувати нові версії автоматично",
                              "Download new versions automatically"),
              T("Новая версия скачивается в фоне и ставится при следующем запуске, но не во время записи и не перед "
                "уроком. Если она не запустится, вернётся прежняя.",
                "Нова версія завантажується у фоні та встановлюється під час наступного запуску, але не під час "
                "запису й не перед уроком. Якщо вона не запуститься, повернеться попередня.",
                "A new version downloads in the background and installs at the next start, never during recording or "
                "right before a lesson. If it doesn't start, the previous one comes back.")),
    )),
    Section("overlay", T("Строка состояния и вид окон", "Рядок стану та вигляд вікон", "Status window and look"), (
        Field("position", "top-right", T("Положение строки состояния", "Розташування рядка стану",
                                         "Status window position"),
              T("Строку можно просто перетащить мышью — тогда здесь будет «Своё место».",
                "Рядок можна просто перетягнути мишею — тоді тут буде «Своє місце».",
                "You can simply drag the window with the mouse — this then becomes “Custom”."),
              kind="select", options=(
                  ("top-right", T("Справа сверху", "Праворуч угорі", "Top right")),
                  ("top-left", T("Слева сверху", "Ліворуч угорі", "Top left")),
                  ("bottom-right", T("Справа снизу", "Праворуч унизу", "Bottom right")),
                  ("bottom-left", T("Слева снизу", "Ліворуч унизу", "Bottom left")),
                  ("custom", T("Своё место (перетащено мышью)", "Своє місце (перетягнуто мишею)",
                               "Custom (dragged with the mouse)")),
              )),
        Field("x", 0, T("X", "X", "X"), kind="hidden"),
        Field("y", 0, T("Y", "Y", "Y"), kind="hidden"),
        # Размер панели, растянутой руками; 0 — обычный. Имена width и height заняты старыми настройками (_migrate)
        Field("bar_width", 0, T("Ширина", "Ширина", "Width"), kind="hidden"),
        Field("drawer_height", 0, T("Высота", "Висота", "Height"), kind="hidden"),
        Field("collapsed", False, T("Свернуть неактивные кнопки панели", "Згорнути неактивні кнопки панелі",
                                    "Collapse inactive toolbar buttons"),
              T("На панели остаются «Спросить сейчас» и то, что включено. Переключает и стрелка на самой панели.",
                "На панелі лишаються «Запитати зараз» і те, що ввімкнено. Перемикає і стрілка на самій панелі.",
                "Only “Ask now” and whatever is on stay on the toolbar. The arrow on the toolbar toggles it too.")),
        Field("margin", 24, T("Отступ от края экрана, px", "Відступ від краю екрана, px", "Margin from the screen edge, px"),
              min=0, max=200, step=4),
        Field("font_size", 11, T("Размер шрифта, pt", "Розмір шрифту, pt", "Font size, pt"),
              T("Для строки состояния и окон ответов.", "Для рядка стану та вікон відповідей.",
                "For the status window and answer windows."),
              min=7, max=24, step=1),
        Field("opacity", 0.94, T("Непрозрачность", "Непрозорість", "Opacity"),
              T("Для строки состояния и окон ответов.", "Для рядка стану та вікон відповідей.",
                "For the status window and answer windows."),
              min=0.3, max=1.0, step=0.02),
        Field("translucent", True, T("Полупрозрачные окна", "Напівпрозорі вікна", "Translucent windows"),
              T("Фон окон программы пропускает размытое изображение под ними, текст остаётся чётким. Нужна Windows 11 "
                "и новый вид программы (Electron). Окна настроек и истории меняются при следующем открытии.",
                "Фон вікон програми пропускає розмите зображення під ними, текст лишається чітким. Потрібна Windows 11 "
                "і новий вигляд програми (Electron). Вікна налаштувань та історії змінюються при наступному відкритті.",
                "Window backgrounds let a blurred image of what is underneath show through; text stays sharp. Needs "
                "Windows 11 and the new look (Electron). Settings and history windows change the next time they open.")),
        Field("click_through", False, T("Пропускать клики сквозь строку состояния", "Пропускати кліки крізь рядок стану",
                                        "Click-through status window"),
              T("Выключено — строку можно таскать мышью и растягивать за края. Включено — мышь проходит сквозь неё; "
                "двигать её тогда можно в режиме «Двигать и растягивать». Окна ответов всегда можно двигать и закрыть.",
                "Вимкнено — рядок можна перетягувати мишею й розтягувати за краї. Увімкнено — миша проходить крізь "
                "нього; рухати його тоді можна в режимі «Рухати й розтягувати». Вікна відповідей завжди можна рухати "
                "й закрити.",
                "Off: drag the status window and stretch it by its edges. On: the mouse passes through it; use "
                "“Move and resize” mode to reposition it. Answer windows can always be moved and closed."),
              quick=True),
        Field("exclude_from_capture", True, T("Скрывать окна от захвата экрана", "Приховувати вікна від захоплення екрана",
                                              "Hide windows from screen capture"),
              T("Окна программы не попадают на скриншоты, поэтому модель не видит свои прошлые ответы. Побочный эффект: "
                "их не видно и при записи или демонстрации экрана.",
                "Вікна програми не потрапляють на скриншоти, тому модель не бачить своїх попередніх відповідей. "
                "Побічний ефект: їх не видно й під час запису чи демонстрації екрана.",
                "The app's windows are left out of screenshots, so the model doesn't see its own previous answers. "
                "Side effect: they are also invisible in screen recordings and screen sharing.")),
    )),
    Section("answers", T("Окна ответов", "Вікна відповідей", "Answer windows"), (
        Field("position", "below", T("Где открывать новое окно", "Де відкривати нове вікно", "Where new windows open"),
              T("Окна открываются лесенкой, если открыто несколько. Если перетащить окно ответа мышью, новые будут "
                "открываться там же.",
                "Вікна відкриваються драбинкою, якщо відкрито кілька. Якщо перетягнути вікно відповіді мишею, нові "
                "відкриватимуться там само.",
                "Several windows open in a cascade. Drag an answer window and new ones will open in the same place."),
              kind="select", options=(
                  ("below", T("Под строкой состояния", "Під рядком стану", "Below the status window")),
                  ("custom", T("Там, куда перетащено последнее окно", "Там, куди перетягнуто останнє вікно",
                               "Where the last window was dragged")),
              )),
        Field("x", 0, T("X", "X", "X"), kind="hidden"),
        Field("y", 0, T("Y", "Y", "Y"), kind="hidden"),
        Field("width", 520, T("Ширина нового окна, px", "Ширина нового вікна, px", "New window width, px"),
              T("Проще растянуть любое окно ответа мышью — новые откроются такими же.",
                "Простіше розтягнути будь-яке вікно відповіді мишею — нові відкриються такими ж.",
                "Easier: stretch any answer window and new ones open the same size."),
              min=280, max=3000, step=10),
        Field("height", 0, T("Высота нового окна, px", "Висота нового вікна, px", "New window height, px"),
              T("0 — окно растёт вместе с ответом, до максимальной высоты.",
                "0 — вікно росте разом із відповіддю, до максимальної висоти.",
                "0 means the window grows with the answer, up to the maximum height."),
              min=0, max=3000, step=10),
        Field("max_height_ratio", 0.6, T("Максимальная высота, доля экрана", "Максимальна висота, частка екрана",
                                         "Maximum height, share of the screen"),
              T("Когда высота подстраивается под ответ.", "Коли висота підлаштовується під відповідь.",
                "When the height fits the answer."),
              min=0.2, max=0.95, step=0.05),
    ), description=T(
        "Каждый ответ открывается в своём окне и висит, пока вы его не закроете (✕). Закрыть последнее — горячей "
        "клавишей, все сразу — в трее.",
        "Кожна відповідь відкривається у своєму вікні й висить, доки ви його не закриєте (✕). Закрити останнє — "
        "гарячою клавішею, усі одразу — у треї.",
        "Each answer opens in its own window and stays until you close it (✕). Close the latest with a hotkey, "
        "all of them from the tray.",
    )),
    Section("history", T("История", "Історія", "History"), (
        Field("enabled", True, T("Вести историю", "Вести історію", "Keep history"),
              T("Расшифровка, найденные вопросы и ответы сохраняются только на этом ПК.",
                "Розшифровка, знайдені питання й відповіді зберігаються лише на цьому ПК.",
                "The transcript, detected questions and answers are stored on this PC only.")),
        Field("save_screenshots", True, T("Сохранять скриншоты", "Зберігати скриншоти", "Save screenshots"),
              T("Скриншот, отправленный вместе с вопросом, — чтобы потом видеть, что было на экране.",
                "Скриншот, надісланий разом із питанням, — щоб потім бачити, що було на екрані.",
                "The screenshot sent with a question, so you can later see what was on screen.")),
        Field("keep_days", 30, T("Хранить, дней", "Зберігати, днів", "Keep for, days"),
              T("Более старые записи и скриншоты удаляются автоматически.",
                "Старіші записи та скриншоти видаляються автоматично.",
                "Older entries and screenshots are deleted automatically."),
              min=1, max=365, step=1),
    ), description=T(
        "Всё, что заметил алгоритм: каждая фраза, каждое срабатывание детектора и его итог — ответ, «не вопрос», "
        "повтор или ошибка. Открыть — кнопкой «История» вверху или в трее.",
        "Усе, що помітив алгоритм: кожна фраза, кожне спрацювання детектора та його підсумок — відповідь, "
        "«не питання», повтор чи помилка. Відкрити — кнопкою «Історія» вгорі або в треї.",
        "Everything the algorithm noticed: every phrase, every detector trigger and its outcome — answer, "
        "“not a question”, repeat or error. Open it with the History button at the top or from the tray.",
    )),
    Section("hotkeys", T("Горячие клавиши", "Гарячі клавіші", "Hotkeys"), (
        _hotkey("toggle", "ctrl+alt+h", T("Показать / скрыть строку состояния", "Показати / сховати рядок стану",
                                          "Show / hide the status window")),
        _hotkey("ask", "ctrl+alt+a", T("Спросить сейчас: список последних предложений",
                                       "Запитати зараз: список останніх речень",
                                       "Ask now: list of the latest sentences")),
        _hotkey("chat", "ctrl+alt+t", T("Спросить текстом (окно для вопроса)", "Запитати текстом (вікно для питання)",
                                        "Ask in writing (question window)")),
        _hotkey("clear", "ctrl+alt+x", T("Закрыть последнее окно ответа", "Закрити останнє вікно відповіді",
                                         "Close the latest answer window")),
        _hotkey("reopen", "ctrl+alt+z", T("Вернуть закрытое окно ответа", "Повернути закрите вікно відповіді",
                                          "Reopen the closed answer window")),
        _hotkey("pause", "ctrl+alt+p", T("Пауза / продолжить", "Пауза / продовжити", "Pause / resume")),
        _hotkey("move", "ctrl+alt+m", T("Двигать и растягивать окно (вкл / выкл)", "Рухати й розтягувати вікно (увімк / вимк)",
                                        "Move and resize the window (on / off)")),
        _hotkey("next_preset", "ctrl+alt+n", T("Следующий предмет", "Наступний предмет", "Next subject")),
        _hotkey("switch_provider", "ctrl+alt+c", T("Переключить Gemini ↔ Claude", "Перемкнути Gemini ↔ Claude",
                                                   "Switch Gemini ↔ Claude")),
        _hotkey("scroll_up", "ctrl+alt+up", T("Прокрутить последний ответ вверх", "Прокрутити останню відповідь угору",
                                              "Scroll the latest answer up")),
        _hotkey("scroll_down", "ctrl+alt+down", T("Прокрутить последний ответ вниз", "Прокрутити останню відповідь униз",
                                                  "Scroll the latest answer down")),
        _hotkey("glass", "ctrl+alt+w", T("Ответы на экране: показать / убрать", "Відповіді на екрані: показати / прибрати",
                                         "Answers on screen: show / clear")),
        _hotkey("glass_rescan", "ctrl+alt+shift+w", T("Ответы на экране: пересканировать", "Відповіді на екрані: пересканувати",
                                                "Answers on screen: rescan")),
        _hotkey("lecture", "ctrl+alt+l", T("Конспект урока: начать / закончить", "Конспект уроку: почати / закінчити",
                                           "Lecture notes: start / stop")),
        _hotkey("lecture_mark", "ctrl+alt+k", T("Конспект: отметить важный момент", "Конспект: позначити важливий момент",
                                                "Lecture notes: mark an important moment")),
        _hotkey("settings", "ctrl+alt+s", T("Открыть настройки", "Відкрити налаштування", "Open settings")),
        _hotkey("quit", "ctrl+alt+q", T("Выход", "Вихід", "Quit")),
    ), description=T(
        "Нажмите на поле и затем сочетание клавиш. Backspace — отключить, Esc — закончить запись.",
        "Натисніть на поле, а потім сполучення клавіш. Backspace — вимкнути, Esc — завершити запис.",
        "Click a field, then press the key combination. Backspace disables it, Esc stops recording.",
    )),
    Section("prompts", T("Инструкции для модели", "Інструкції для моделі", "Model instructions"), (
        Field("answer", ANSWER_PROMPT, T("Как отвечать", "Як відповідати", "How to answer"), kind="textarea",
              save_default=False),
        Field("check", CHECK_PROMPT, T("Как определять вопрос", "Як визначати питання", "How to detect a question"),
              kind="textarea", save_default=False),
    )),
)

FILE_KEYS = ("id", "name", "mime", "size", "tokens")  # запись о файле контекста у пресета

DEFAULTS = {s.key: {f.key: copy.deepcopy(f.default) for f in s.fields} for s in SCHEMA}


# ---------- пресеты ----------
# Пресет: {id, name, context, files, subject_id, group_name, hidden} (docs/bot-contract.md). На id ссылаются активный
# пресет, уроки расписания, банк ответов и записи уроков — поэтому переименование ничего не рвёт.

PRESET_DEFAULTS = {"name": "", "context": "", "files": [], "subject_id": "", "group_name": "", "hidden": False}


def new_preset(name: str = "", **fields) -> dict:
    return {"id": str(uuid.uuid4()), **copy.deepcopy(PRESET_DEFAULTS), "name": name, **fields}


def find_preset(cfg: dict, preset_id: str) -> dict | None:
    """Пресет по id; спрятанные (удалённый предмет группы) не находятся."""
    return next((p for p in visible_presets(cfg) if p["id"] == preset_id), None) if preset_id else None


def visible_presets(cfg: dict) -> list[dict]:
    return [p for p in cfg["presets"]["items"] if not p.get("hidden")]


def active_preset(cfg: dict) -> dict | None:
    return find_preset(cfg, cfg["presets"]["active"])


def preset_name(cfg: dict, preset_id: str) -> str:
    preset = find_preset(cfg, preset_id)
    return preset["name"] if preset else ""


def is_preset_id(value) -> bool:
    try:
        return str(uuid.UUID(str(value))) == value
    except ValueError:
        return False


def drop_preset(cfg: dict, preset_id: str) -> None:
    """Удаляет пресет и ссылки на него. Предмет группы только прячется — иначе синхронизация вернула бы его."""
    presets = cfg["presets"]
    for preset in presets["items"]:
        if preset["id"] == preset_id and preset.get("subject_id"):
            preset["hidden"] = True
    presets["items"] = [p for p in presets["items"] if p["id"] != preset_id or p.get("hidden")]
    if presets["active"] == preset_id:
        presets["active"] = ""
    cfg["schedule"]["lessons"] = [{**lesson, "preset": ""} if lesson.get("preset") == preset_id else lesson
                                  for lesson in cfg["schedule"]["lessons"]]


# ---------- чтение и запись ----------

def _merge(base: dict, override: dict) -> None:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def _migrate(data: dict) -> None:
    """Переносит ключи из старых версий config.toml."""
    old_speech = data.get("whisper", {}).pop("language", None)
    if old_speech is not None:
        data.setdefault("language", {}).setdefault("speech", old_speech)
    # Ответы переехали в отдельные окна: высоту старого общего окна (её растягивали ради ответов)
    # и его максимальную высоту получают окна ответов, а строка состояния снова подстраивается под текст.
    early = data.get("detector", {}).get("early_answer")
    if isinstance(early, bool):
        data["detector"]["early_answer"] = "always" if early else "never"
    # Новая клавиша не отбирает сочетание, которое человек уже назначил другому действию
    hotkeys = data.get("hotkeys", {})
    if hotkeys and "reopen" not in hotkeys:
        same = set(DEFAULTS["hotkeys"]["reopen"].split("+"))
        if any(set(str(combo).lower().replace(" ", "").split("+")) == same for combo in hotkeys.values()):
            hotkeys["reopen"] = ""
    overlay = data.get("overlay", {})
    if "answers" not in data and "max_height_ratio" in overlay:
        data["answers"] = {"height": overlay.pop("height", 0), "max_height_ratio": overlay.pop("max_height_ratio")}
    # Простой вид окон (на Qt) убран: ширина его строки состояния была шириной новых окон ответов по умолчанию
    answers = data.get("answers", {})
    answers.pop("engine", None)
    old_width = overlay.pop("width", None)
    if not answers.get("width") and old_width:
        data.setdefault("answers", {})["width"] = old_width
    elif answers.get("width") == 0:
        answers.pop("width")
    overlay.pop("height", None)
    overlay.pop("show_transcript", None)
    # Выжимка была включена по умолчанию и записалась в файл сама — теперь она только по выбору
    data.get("lecture", {}).pop("summary", None)


def _link_presets(cfg: dict) -> bool:
    """Раньше на пресет ссылались по названию. Даёт пресетам id и переводит ссылки на них; True — что-то поменялось."""
    changed = False
    by_name: dict[str, str] = {}
    ids: set[str] = set()
    for preset in cfg["presets"]["items"]:
        if not is_preset_id(preset.get("id")) or preset["id"] in ids:  # нет id — или пресет скопировали в файле руками
            preset["id"] = str(uuid.uuid4())
            changed = True
        ids.add(preset["id"])
        if not preset.get("hidden"):
            by_name.setdefault(preset["name"], preset["id"])
    active = cfg["presets"]["active"]
    if active not in ids and active in by_name:
        cfg["presets"]["active"] = by_name[active]
        changed = True
    for lesson in cfg["schedule"]["lessons"]:
        name = lesson.get("preset", "")
        if name not in ids and name in by_name:
            lesson["preset"] = by_name[name]
            changed = True
    return changed


def load_config(path: Path = CONFIG_PATH) -> dict:
    return _load(path)[0]


def _load(path: Path) -> tuple[dict, bool]:
    """(настройки, перенесли ли ссылки на пресеты — тогда файл нужно сразу сохранить: новые id должны остаться теми же)"""
    cfg = copy.deepcopy(DEFAULTS)
    if path.exists():
        # utf-8-sig: Блокнот и PowerShell дописывают в начало BOM, а TOML его не допускает
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        _migrate(data)
        _merge(cfg, data)
    for preset in cfg["presets"]["items"]:
        for key, value in PRESET_DEFAULTS.items():
            preset.setdefault(key, copy.deepcopy(value))
        for file in preset["files"]:
            file.setdefault("tokens", 0)
    return cfg, _link_presets(cfg)


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items() if v is not None) + " }"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    text = str(value)
    if "\n" in text:
        return '"""\n' + text.replace("\\", "\\\\").replace('"', '\\"') + '"""'
    return json.dumps(text, ensure_ascii=False)  # строка JSON — допустимая базовая строка TOML


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def save_config(cfg: dict, path: Path = CONFIG_PATH) -> None:
    lines = [f"# {msg('config.header')}", ""]
    for section in SCHEMA:
        lines.append(f"[{section.key}]")
        tables = []
        for field in section.fields:
            value = cfg[section.key][field.key]
            if field.type in ("preset_list", "lesson_list"):
                tables.append((field, value))  # массив таблиц пишется после простых ключей раздела
                continue
            lines.append(f"# {tr(field.label)}" + (f". {tr(field.help)}" if field.help else ""))
            if not field.save_default and value == field.default:
                lines.append(f"# {field.key} = …")
            else:
                lines.append(f"{field.key} = {_toml_value(value)}")
        lines.append("")
        for field, items in tables:
            for item in items if field.type == "lesson_list" else ():
                lines += [f"[[{section.key}.{field.key}]]"]
                lines += [f"{key} = {_toml_value(item.get(key, ''))}" for key in ("name", "start", "end", "link", "preset")]
                lines += ["days = [" + ", ".join(str(int(d)) for d in item.get("days", [])) + "]", ""]
            for item in items if field.type == "preset_list" else ():
                # Все ключи, какие есть: незнакомые (из более новой версии) тоже должны пережить сохранение
                lines.append(f"[[{section.key}.{field.key}]]")
                for key, entry in item.items():
                    if key == "files":
                        entry = [{k: f.get(k, 0) for k in (*FILE_KEYS, *f)} for f in entry]
                    if entry is not None and entry != PRESET_DEFAULTS.get(key) or key in ("name", "context"):
                        lines.append(f"{_toml_key(key)} = {_toml_value(entry)}")
                lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(path)


class ConfigStore:
    """Текущие настройки, общие для всех потоков.

    Словарь из get() никогда не меняется на месте: update() собирает новый, сохраняет его в файл и подменяет
    целиком. Поэтому читать можно из любого потока, а изменения из трея и из окна настроек не затирают друг друга.
    """

    def __init__(self, path: Path = CONFIG_PATH):
        self._path = path
        self._lock = threading.Lock()
        self.fresh = not path.exists()  # программу запустили впервые
        self._cfg, migrated = _load(path)
        self.version = 0
        set_language(self._cfg["language"]["interface"])
        if migrated:
            log.info("Настройки: ссылки на пресеты переведены с названий на постоянные id")
        if migrated or not path.exists():
            save_config(self._cfg, path)

    def get(self) -> dict:
        return self._cfg

    def update(self, change: Callable[[dict], dict | None]) -> tuple[dict, dict]:
        """change получает копию настроек и меняет её на месте (или возвращает новую). Возвращает (было, стало)."""
        with self._lock:
            old = self._cfg
            new = copy.deepcopy(old)
            new = change(new) or new
            set_language(new["language"]["interface"])
            save_config(new, self._path)
            self._cfg = new
            self.version += 1
            return old, new


# ---------- проверка значений из окна настроек ----------

def validate(values: dict, current: dict) -> tuple[dict, dict[str, str]]:
    """Накладывает изменённые в WebUI поля на current. Возвращает (новый конфиг, ошибки {"section.key": текст})."""
    cfg = copy.deepcopy(current)
    errors: dict[str, str] = {}
    for section in SCHEMA:
        incoming = values.get(section.key, {})
        for field in section.fields:
            if field.key in incoming and not field.type.startswith("preset_"):
                try:
                    cfg[section.key][field.key] = _coerce(field, incoming[field.key], current[section.key][field.key])
                except ValueError as e:
                    errors[f"{section.key}.{field.key}"] = str(e)
    _validate_presets(values.get("presets", {}), current, cfg, errors)
    _validate_hotkeys(values.get("hotkeys", {}), cfg, errors)
    return cfg, errors


def _coerce(field: Field, raw, current):
    kind = field.type
    if kind == "bool":
        return bool(raw)
    if kind in ("int", "float", "monitor", "hidden"):
        try:
            number = float(raw) if kind == "float" else int(raw)
        except (TypeError, ValueError):
            raise ValueError(msg("error.number")) from None
        if field.min is not None and number < field.min or field.max is not None and number > field.max:
            raise ValueError(msg("error.range", min=f"{field.min:g}", max=f"{field.max:g}"))
        return number
    if kind == "secret" and raw is None:
        return current
    if kind == "lesson_list":
        from .schedule import clean_items

        try:
            return clean_items(raw)
        except ValueError as e:
            number, reason = e.args[0]
            raise ValueError(msg("error.lesson_" + reason, n=number)) from None  # поле не трогали — ключ остаётся прежним
    text = "" if raw is None else str(raw)
    if kind == "select" and text not in {value for value, _ in field.options}:
        raise ValueError(msg("error.invalid"))
    if kind in ("hotkey", "text", "secret", "audio_device"):
        text = text.strip()
    if kind == "hotkey":
        text = text.lower().replace(" ", "")
    return text


def _validate_presets(incoming: dict, current: dict, cfg: dict, errors: dict[str, str]) -> None:
    """Сливает правки страницы с пресетами по id — в списке current могли появиться файлы или пресеты, о которых
    открытая страница ещё не знает.

    items — только изменённые и новые пресеты, в них — только изменённые поля: name, context, files (добавить файлы),
    files_remove (id файлов, которые убрали). removed — id удалённых пресетов. Чего страница не прислала, то остаётся.
    Остальные поля пресета (subject_id и прочие) страница менять не может.
    """
    raw, removed = incoming.get("items", []), incoming.get("removed", [])
    if not isinstance(raw, list) or not isinstance(removed, list):
        errors["presets.items"] = msg("error.invalid")
        return
    for preset_id in removed:
        drop_preset(cfg, preset_id)
    by_id = {p["id"]: p for p in cfg["presets"]["items"]}
    named: list[tuple[str, dict]] = []  # (метка поля на странице, пресет): названия, которые прислала страница
    for index, item in enumerate(raw):
        item = item if isinstance(item, dict) else {}
        preset_id = item.get("id")
        preset = by_id.get(preset_id) if isinstance(preset_id, str) else None
        if preset is None:
            if preset_id and "name" not in item:
                continue  # правка пресета, который тем временем удалили
            preset = new_preset()
            if is_preset_id(preset_id):
                preset["id"] = preset_id
            by_id[preset["id"]] = preset
            cfg["presets"]["items"].append(preset)
        elif preset.get("hidden"):
            continue
        if "name" in item:
            preset["name"] = str(item["name"] or "").strip()[:60]
            named.append((str(preset_id or index), preset))
        if "context" in item:
            preset["context"] = str(item["context"] or "").strip()
        dropped = item.get("files_remove")
        dropped = set(map(str, dropped)) if isinstance(dropped, list) else set()
        files = [f for f in preset.get("files", []) if f["id"] not in dropped]
        known = {f["id"] for f in files}
        preset["files"] = files + [f for f in _preset_files(item.get("files")) if f["id"] not in known]
    pending = {id(preset) for _, preset in named}
    taken = {p["name"].casefold() for p in visible_presets(cfg) if id(p) not in pending}
    for label, preset in named:
        name = preset["name"]
        if not name:
            errors[f"presets.items.{label}.name"] = msg("error.preset_name_empty")
        elif name.casefold() in taken:
            errors[f"presets.items.{label}.name"] = msg("error.preset_name_taken", name=name)
        taken.add(name.casefold())
    if "active" in incoming:
        active = str(incoming["active"] or "")
        if active and find_preset(cfg, active) is None:
            errors["presets.active"] = msg("error.no_preset", name=active)
        else:
            cfg["presets"]["active"] = active


def _preset_files(raw) -> list[dict]:
    """Файлы пресета из окна настроек: берём только корректные записи (сами файлы уже загружены на сервер)."""
    files, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        file_id, name, mime = str(item.get("id") or ""), str(item.get("name") or "").strip(), str(item.get("mime") or "")
        size, tokens = item.get("size"), item.get("tokens", 0)
        if file_id.isalnum() and name and mime and isinstance(size, int) and isinstance(tokens, int) \
                and file_id not in seen:
            seen.add(file_id)
            files.append({"id": file_id, "name": name[:120], "mime": mime, "size": size, "tokens": tokens})
    return files


def _validate_hotkeys(changed: dict, cfg: dict, errors: dict[str, str]) -> None:
    """Сочетания проверяем по итоговому набору: конфликт возможен и с клавишей, которую сейчас не меняли."""
    from .hotkeys import parse_hotkey

    section = next(s for s in SCHEMA if s.key == "hotkeys")
    seen: dict[tuple[int, int], Field] = {}
    for field in section.fields:
        name = f"hotkeys.{field.key}"
        if name in errors or not cfg["hotkeys"][field.key]:
            continue
        try:
            combo = parse_hotkey(cfg["hotkeys"][field.key])
        except ValueError as e:
            errors[name] = str(e)
            continue
        if combo in seen:
            other = seen[combo]
            blamed, owner = (other, field) if other.key in changed and field.key not in changed else (field, other)
            errors[f"hotkeys.{blamed.key}"] = msg("error.hotkey_taken", other=tr(owner.label))
        seen[combo] = field


# ---------- для окна настроек ----------

def schema_json() -> list[dict]:
    return [
        {
            "key": s.key,
            "title": tr(s.title),
            "description": tr(s.description) if s.description else "",
            "restart": s.restart,
            "fields": [
                {
                    "key": f.key, "label": tr(f.label), "help": tr(f.help) if f.help else "", "type": f.type,
                    "default": f.default, "options": [[value, tr(label) or value] for value, label in f.options],
                    "min": f.min, "max": f.max, "step": f.step, "quick": f.quick, "restart": s.restarts(f),
                }
                for f in s.fields
            ],
        }
        for s in SCHEMA
    ]


def restart_needed(old: dict, new: dict) -> bool:
    return any(
        old[s.key][f.key] != new[s.key][f.key] for s in SCHEMA for f in s.fields if s.restarts(f)
    )

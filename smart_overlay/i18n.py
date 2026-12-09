"""Переводы интерфейса: русский, украинский, английский.

Тексты для модели (промпты, обрамление запроса) не переводятся — модель понимает их на любом языке,
а язык ответа задаётся отдельной настройкой.
"""

from typing import NamedTuple


class T(NamedTuple):
    ru: str
    uk: str
    en: str


INTERFACE_LANGUAGES = (("ru", "Русский"), ("uk", "Українська"), ("en", "English"))

_language = "ru"


def set_language(language: str) -> None:
    global _language
    _language = language if language in T._fields else "ru"


def get_language() -> str:
    return _language


def tr(text: T | str) -> str:
    return getattr(text, _language) if isinstance(text, T) else text


def msg(name: str, /, **kwargs) -> str:
    text = tr(MESSAGES[name])
    return text.format(**kwargs) if kwargs else text


def web_messages() -> dict[str, str]:
    return {key[4:]: tr(text) for key, text in MESSAGES.items() if key.startswith("web.")}


MESSAGES: dict[str, T] = {
    "config.header": T(
        "Smart Overlay — настройки. Удобнее менять через окно настроек (значок в трее → «Настройки»).",
        "Smart Overlay — налаштування. Зручніше змінювати у вікні налаштувань (значок у треї → «Налаштування»).",
        "Smart Overlay settings. Easier to change in the settings window (tray icon → Settings).",
    ),
    # ---------- состояние ----------
    "status.starting": T("Запуск…", "Запуск…", "Starting…"),
    "status.loading_model": T(
        "Загрузка модели распознавания (при первом запуске — скачивание, несколько минут)…",
        "Завантаження моделі розпізнавання (під час першого запуску — звантаження, кілька хвилин)…",
        "Loading the speech model (the first run downloads it and may take a few minutes)…",
    ),
    "status.cpu_fallback": T(
        "Видеокарта недоступна — распознаю на процессоре (медленнее)…",
        "Відеокарта недоступна — розпізнаю на процесорі (повільніше)…",
        "GPU unavailable — transcribing on the CPU (slower)…",
    ),
    "status.whisper_failed": T("Whisper не запустился: {error}", "Whisper не запустився: {error}",
                               "Whisper failed to start: {error}"),
    "status.no_audio": T("Нет доступа к звуку: {error}", "Немає доступу до звуку: {error}",
                         "Can't capture audio: {error}"),
    "status.listening": T("Слушаю", "Слухаю", "Listening"),
    "status.listening_manual": T("Слушаю — отвечаю только по команде", "Слухаю — відповідаю лише за командою",
                                 "Listening — answering on demand only"),
    "status.paused": T("Пауза — звук не обрабатывается", "Пауза — звук не обробляється", "Paused — audio is ignored"),
    "status.thinking": T("Думаю…", "Думаю…", "Thinking…"),
    "status.ai_error": T("{name}: {error}", "{name}: {error}", "{name}: {error}"),
    "error.refusal": T(
        "модель отказалась отвечать на этот запрос",
        "модель відмовилася відповідати на цей запит",
        "the model declined to answer this request",
    ),
    "error.limit": T(
        "дневной лимит Claude исчерпан: потрачено ≈{spent} из {limit}. Поднимите лимит в настройках или спросите Gemini",
        "денний ліміт Claude вичерпано: витрачено ≈{spent} з {limit}. Підніміть ліміт у налаштуваннях або спитайте Gemini",
        "Claude's daily limit is used up: ≈{spent} of {limit}. Raise the limit in the settings or ask Gemini",
    ),
    "error.file_too_big": T("файл больше {mb} МБ", "файл більший за {mb} МБ", "the file is larger than {mb} MB"),
    "error.file_type": T(
        "такой формат не поддерживается — подойдут PDF, Word (.docx), текст и картинки",
        "такий формат не підтримується — підійдуть PDF, Word (.docx), текст і зображення",
        "this format isn't supported — use PDF, Word (.docx), text or images",
    ),
    "error.no_key": T(
        "нет ключа API — откройте настройки (значок в трее)",
        "немає ключа API — відкрийте налаштування (значок у треї)",
        "no API key — open the settings (tray icon)",
    ),
    # ---------- окно ответа ----------
    "overlay.manual_question": T(
        "Ручной запрос: последний вопрос или то, что на экране",
        "Ручний запит: останнє питання або те, що на екрані",
        "Manual request: the last question or what's on screen",
    ),
    "overlay.move_hint": T(
        "Тащите окно мышью, края и углы — растянуть. {hotkey} — закрепить",
        "Тягніть вікно мишею, краї й кути — розтягнути. {hotkey} — закріпити",
        "Drag the window; drag edges and corners to resize. {hotkey} locks it",
    ),
    "overlay.move_hint_tray": T(
        "Тащите окно мышью, края и углы — растянуть. Закрепить — снова пункт в трее",
        "Тягніть вікно мишею, краї й кути — розтягнути. Закріпити — знову пункт у треї",
        "Drag the window; drag edges and corners to resize. Lock it again from the tray",
    ),
    # ---------- трей ----------
    "tray.settings": T("Настройки…", "Налаштування…", "Settings…"),
    "tray.history": T("История…", "Історія…", "History…"),
    "tray.listen": T("Слушать звук", "Слухати звук", "Listen to audio"),
    "tray.auto_answer": T("Отвечать автоматически", "Відповідати автоматично", "Answer automatically"),
    "tray.screenshots": T("Прикладывать скриншот", "Додавати скриншот", "Attach screenshot"),
    "tray.llm_check": T("Проверять вопрос через ИИ", "Перевіряти питання через ШІ", "Confirm questions with the AI"),
    "tray.provider": T("Модель ИИ", "Модель ШІ", "AI model"),
    "tray.context": T("Использовать файлы контекста", "Використовувати файли контексту", "Use context files"),
    "overlay.settings": T("Настройки", "Налаштування", "Settings"),
    "chat.title": T("Спросить текстом", "Запитати текстом", "Ask in writing"),
    "chat.placeholder": T("Вопрос, который не расслышала программа…", "Питання, яке програма не розчула…",
                          "A question the app did not catch…"),
    "chat.placeholder_bank": T("Вопрос или номер из банка ответов, например 3", "Питання або номер із банку відповідей, наприклад 3",
                               "A question or a number from the answer bank, e.g. 3"),
    "chat.hint": T("Enter — спросить · Shift+Enter — новая строка · ↑↓ — вопрос из банка · Esc — закрыть",
                   "Enter — запитати · Shift+Enter — новий рядок · ↑↓ — питання з банку · Esc — закрити",
                   "Enter — ask · Shift+Enter — new line · ↑↓ — bank question · Esc — close"),
    "chat.hint_plain": T("Enter — спросить · Shift+Enter — новая строка · Esc — закрыть",
                         "Enter — запитати · Shift+Enter — новий рядок · Esc — закрити",
                         "Enter — ask · Shift+Enter — new line · Esc — close"),
    "chat.bank": T("Банк ответов — готовый ответ сразу", "Банк відповідей — готова відповідь одразу",
                   "Answer bank — instant ready answer"),
    "chat.nothing": T("В банке такого нет — спросим модель", "У банку такого немає — запитаємо модель",
                      "Not in the bank — the model will answer"),
    "chat.send": T("Спросить (Enter)", "Запитати (Enter)", "Ask (Enter)"),
    "page.unsaved": T("Есть несохранённые изменения", "Є незбережені зміни", "There are unsaved changes"),
    "page.unsaved_detail": T("Закрыть окно и потерять их?", "Закрити вікно й втратити їх?", "Close the window and lose them?"),
    "page.leave": T("Закрыть без сохранения", "Закрити без збереження", "Close without saving"),
    "page.stay": T("Остаться", "Лишитися", "Stay"),
    "toolbar.transcript": T("Распознанная речь", "Розпізнане мовлення", "Transcribed speech"),
    "toolbar.transcript_empty": T("Пока ничего не распознано", "Поки нічого не розпізнано", "Nothing transcribed yet"),
    "toolbar.history": T("История", "Історія", "History"),
    "toolbar.provider": T("Сменить модель", "Змінити модель", "Switch model"),
    "toolbar.preset": T("Следующий пресет", "Наступний пресет", "Next preset"),
    "toolbar.glass_off": T("Убрать ответы с экрана", "Прибрати відповіді з екрана", "Clear answers from the screen"),
    "overlay.pause": T("Остановить прослушивание", "Зупинити прослуховування", "Stop listening"),
    "overlay.resume": T("Продолжить прослушивание", "Продовжити прослуховування", "Resume listening"),
    "overlay.context_on": T("Файлы контекста используются — нажмите, чтобы отвечать без них",
                            "Файли контексту використовуються — натисніть, щоб відповідати без них",
                            "Context files are in use — click to answer without them"),
    "overlay.context_off": T("Файлы контекста выключены — нажмите, чтобы включить",
                             "Файли контексту вимкнено — натисніть, щоб увімкнути",
                             "Context files are off — click to turn them on"),
    "tray.preset": T("Пресет", "Пресет", "Preset"),
    "tray.no_preset": T("Без пресета", "Без пресету", "No preset"),
    "tray.show_window": T("Показывать строку состояния", "Показувати рядок стану", "Show status window"),
    "tray.close_answers": T("Закрыть все ответы ({n})", "Закрити всі відповіді ({n})", "Close all answers ({n})"),
    "answer.copy": T("Копировать выделенное или весь ответ", "Копіювати виділене або всю відповідь",
                     "Copy the selection or the whole answer"),
    "answer.copy_menu": T("Копировать", "Копіювати", "Copy"),
    "answer.select_all": T("Выделить всё", "Виділити все", "Select all"),
    "answer.stop": T("Остановить ответ", "Зупинити відповідь", "Stop the answer"),
    "answer.stopped": T("остановлено", "зупинено", "stopped"),
    "answer.tokens": T("ввод {input}, вывод {output} ток.", "ввід {input}, вивід {output} ток.",
                       "{input} in, {output} out tokens"),
    "answer.limit_fallback": T("лимит Claude исчерпан (≈{spent}) — отвечает Gemini",
                               "ліміт Claude вичерпано (≈{spent}) — відповідає Gemini",
                               "Claude limit used up (≈{spent}) — Gemini answers"),
    "answer.reask": T("Спросить то же самое у {name}", "Спитати те саме в {name}", "Ask {name} the same question"),
    "answer.waiting": T("жду ответ… {seconds} с", "чекаю відповідь… {seconds} с", "waiting… {seconds} s"),
    "answer.timing_first": T("первые слова через {first} с", "перші слова через {first} с", "first words in {first} s"),
    "answer.timing_done": T("{first} с до первых слов, {total} с всего", "{first} с до перших слів, {total} с загалом",
                            "{first} s to first words, {total} s total"),
    "answer.close": T("Закрыть", "Закрити", "Close"),
    "tray.click_through": T("Пропускать клики сквозь окно", "Пропускати кліки крізь вікно", "Click-through window"),
    "tray.move": T("Двигать строку состояния", "Рухати рядок стану", "Move status window"),
    "tray.ask": T("Спросить сейчас", "Запитати зараз", "Ask now"),
    "tray.chat": T("Спросить текстом…", "Запитати текстом…", "Ask in writing…"),
    "tray.quit": T("Выход", "Вихід", "Quit"),
    # ---------- мониторы ----------
    "monitor.all": T("Все мониторы ({w}×{h})", "Усі монітори ({w}×{h})", "All monitors ({w}×{h})"),
    "monitor.one": T("Монитор {n}: {w}×{h}", "Монітор {n}: {w}×{h}", "Monitor {n}: {w}×{h}"),
    "monitor.primary": T(" — основной", " — основний", " — primary"),
    # ---------- сервер настроек ----------
    "server.open_from_tray": T(
        "Откройте настройки через значок Smart Overlay в трее.",
        "Відкрийте налаштування через значок Smart Overlay у треї.",
        "Open the settings from the Smart Overlay tray icon.",
    ),
    "test.no_key": T("Ключ не задан", "Ключ не задано", "No API key set"),
    "test.ok": T("Ключ работает: {model} ответила за {seconds} с", "Ключ працює: {model} відповіла за {seconds} с",
                 "The key works: {model} replied in {seconds} s"),
    # ---------- ошибки проверки ----------
    "error.number": T("нужно число", "потрібне число", "must be a number"),
    "error.range": T("допустимо от {min} до {max}", "допустимо від {min} до {max}", "allowed: {min} to {max}"),
    "error.invalid": T("недопустимое значение", "неприпустиме значення", "invalid value"),
    # ---------- письмо на стекле ----------
    "glass.scanning": T("✎ Ищу задания на экране", "✎ Шукаю завдання на екрані", "✎ Looking for tasks on screen"),
    "glass.found": T("✎ {n} отв. · {name} · {seconds} с", "✎ {n} відп. · {name} · {seconds} с",
                     "✎ {n} answers · {name} · {seconds} s"),
    "glass.nothing": T("✎ {name}: заданий на экране не нашлось", "✎ {name}: завдань на екрані не знайшлося",
                       "✎ {name}: no tasks found on screen"),
    "glass.error": T("✎ Ошибка: {error}", "✎ Помилка: {error}", "✎ Error: {error}"),
    "tray.glass": T("Ответы на экране", "Відповіді на екрані", "Answers on screen"),
    "tray.glass_rescan": T("Пересканировать экран", "Пересканувати екран", "Rescan the screen"),
    "web.glass_cursor": T("Под курсором мыши", "Під курсором миші", "Under the mouse cursor"),
    "error.hotkey_taken": T("то же сочетание, что у «{other}»", "те саме сполучення, що й у «{other}»",
                            "same combination as “{other}”"),
    "error.hotkey_modifier": T("неизвестный модификатор «{mod}»", "невідомий модифікатор «{mod}»",
                               "unknown modifier “{mod}”"),
    "error.hotkey_key": T("неизвестная клавиша «{key}»", "невідома клавіша «{key}»", "unknown key “{key}”"),
    "error.preset_name_empty": T("у пресета должно быть название", "пресет повинен мати назву", "a preset needs a name"),
    "error.preset_name_taken": T("название «{name}» уже занято", "назва «{name}» вже зайнята",
                                 "the name “{name}” is already taken"),
    "error.no_preset": T("нет пресета «{name}»", "немає пресету «{name}»", "no preset named “{name}”"),
    # ---------- демо ----------
    "demo.transcript": T(
        "Хорошо, тогда следующий вопрос. Чем процесс отличается от потока?",
        "Добре, тоді наступне питання. Чим процес відрізняється від потоку?",
        "Okay, next question. What's the difference between a process and a thread?",
    ),
    "demo.question": T("Чем процесс отличается от потока?", "Чим процес відрізняється від потоку?",
                       "What's the difference between a process and a thread?"),
    "demo.answer": T(
        "**Процесс — отдельная программа со своей памятью, поток — ход выполнения внутри процесса, "
        "который делит память с другими потоками.**\n\n"
        "- У каждого процесса своё адресное пространство; потоки одного процесса видят общие данные.\n"
        "- Создать поток и переключиться на него дешевле, чем на процесс.\n"
        "- Ошибка в одном потоке может уронить весь процесс; процессы изолированы друг от друга.\n"
        "- Процессы обмениваются данными через IPC (`pipe`, сокеты, shared memory), потокам нужна синхронизация "
        "(`mutex`).\n",
        "**Процес — окрема програма зі своєю пам'яттю, потік — хід виконання всередині процесу, "
        "який ділить пам'ять з іншими потоками.**\n\n"
        "- Кожен процес має власний адресний простір; потоки одного процесу бачать спільні дані.\n"
        "- Створити потік і перемкнутися на нього дешевше, ніж на процес.\n"
        "- Помилка в одному потоці може обвалити весь процес; процеси ізольовані один від одного.\n"
        "- Процеси обмінюються даними через IPC (`pipe`, сокети, shared memory), потокам потрібна синхронізація "
        "(`mutex`).\n",
        "**A process is a separate program with its own memory; a thread is a path of execution inside a process "
        "that shares memory with other threads.**\n\n"
        "- Each process has its own address space; threads of one process see shared data.\n"
        "- Creating and switching to a thread is cheaper than to a process.\n"
        "- A crash in one thread can take down the whole process; processes are isolated from each other.\n"
        "- Processes exchange data via IPC (`pipe`, sockets, shared memory); threads need synchronization "
        "(`mutex`).\n",
    ),
    # ---------- окно настроек ----------
    "web.title": T("Smart Overlay — настройки", "Smart Overlay — налаштування", "Smart Overlay — settings"),
    "web.save": T("Сохранить", "Зберегти", "Save"),
    "web.revert": T("Отменить", "Скасувати", "Revert"),
    "web.status_title": T("Состояние программы", "Стан програми", "App status"),
    "web.load_failed": T(
        "Не удалось загрузить настройки. Откройте окно заново через значок Smart Overlay в трее.",
        "Не вдалося завантажити налаштування. Відкрийте вікно знову через значок Smart Overlay у треї.",
        "Couldn't load the settings. Reopen this window from the Smart Overlay tray icon.",
    ),
    "web.saved": T("Сохранено и применено", "Збережено й застосовано", "Saved and applied"),
    "web.saved_restart": T("Сохранено. Распознавание перезапускается…", "Збережено. Розпізнавання перезапускається…",
                           "Saved. Restarting speech recognition…"),
    "web.save_failed": T("Не сохранено — исправьте отмеченные поля", "Не збережено — виправте позначені поля",
                         "Not saved — fix the highlighted fields"),
    "web.apply_failed": T("Не удалось применить", "Не вдалося застосувати", "Couldn't apply the change"),
    "web.not_running": T("Программа не запущена — изменения не сохранятся", "Програма не запущена — зміни не збережуться",
                         "The app isn't running — changes won't be saved"),
    "web.app_closed": T(
        "Программа Smart Overlay закрыта. Запустите её снова из меню «Пуск» — окно настроек откроется заново.",
        "Програму Smart Overlay закрито. Запустіть її знову з меню «Пуск» — вікно налаштувань відкриється знову.",
        "Smart Overlay has been closed. Start it again from the Start menu and the settings will reopen.",
    ),
    "web.restart_badge": T("перезапуск распознавания", "перезапуск розпізнавання", "restarts recognition"),
    "web.restart_title": T(
        "После сохранения модель распознавания перезагрузится, это ~10 секунд",
        "Після збереження модель розпізнавання перезавантажиться, це ~10 секунд",
        "Saving reloads the speech model (~10 seconds)",
    ),
    "web.key_saved": T("Ключ сохранён — вставьте новый, чтобы заменить", "Ключ збережено — вставте новий, щоб замінити",
                       "Key saved — paste a new one to replace it"),
    "web.key_env": T("Используется ключ из переменной {env}", "Використовується ключ зі змінної {env}",
                     "Using the key from {env}"),
    "web.key_empty": T("Вставьте ключ {prefix}…", "Вставте ключ {prefix}…", "Paste your {prefix}… key"),
    "web.provider_no_key": T(
        "Для {name} не задан ключ API — вставьте его в разделе «{name}» ниже.",
        "Для {name} не задано ключ API — вставте його в розділі «{name}» нижче.",
        "No API key for {name} — paste it in the {name} section below.",
    ),
    "web.in_use": T("используется", "використовується", "in use"),
    "web.files_add": T("Добавить файл", "Додати файл", "Add file"),
    "web.files_hint": T(
        "PDF, Word (.docx), текст, картинки — до 10 МБ. Можно перетащить сюда мышью. Файлы уходят модели с каждым "
        "вопросом, пока пресет активен: чем они больше, тем дороже запрос.",
        "PDF, Word (.docx), текст, зображення — до 10 МБ. Можна перетягнути сюди мишею. Файли йдуть моделі з кожним "
        "питанням, поки пресет активний: що вони більші, то дорожчий запит.",
        "PDF, Word (.docx), text, images — up to 10 MB. You can drop them here. Files are sent to the model with "
        "every question while the preset is active: the bigger they are, the more a request costs.",
    ),
    "web.file_remove": T("Убрать файл из пресета", "Прибрати файл із пресету", "Remove the file from the preset"),
    "web.uploading": T("Загружаю «{name}»…", "Завантажую «{name}»…", "Uploading “{name}”…"),
    "web.upload_failed": T("«{name}»: {error}", "«{name}»: {error}", "“{name}”: {error}"),
    "web.files_tokens": T("≈{n} тыс. ток.", "≈{n} тис. ток.", "≈{n}k tokens"),
    "web.files_whole": T(
        "Всего ≈{n} тыс. токенов — уходят целиком с каждым вопросом.",
        "Усього ≈{n} тис. токенів — ідуть повністю з кожним питанням.",
        "≈{n}k tokens in total — sent whole with every question.",
    ),
    "web.files_search": T(
        "Всего ≈{n} тыс. токенов — к каждому вопросу пойдут только подходящие фрагменты, до ≈{k} тыс.",
        "Усього ≈{n} тис. токенів — до кожного питання підуть лише відповідні фрагменти, до ≈{k} тис.",
        "≈{n}k tokens in total — only matching fragments, up to ≈{k}k, go with each question.",
    ),
    "web.switch_title": T("Кто отвечает — переключается сразу ({hotkey})", "Хто відповідає — перемикається одразу ({hotkey})",
                          "Who answers — switches instantly ({hotkey})"),
    "web.spent_today": T("Claude сегодня: ≈{spent}", "Claude сьогодні: ≈{spent}", "Claude today: ≈{spent}"),
    "web.files_save": T("Нажмите «Сохранить», чтобы пресет начал использовать файлы",
                        "Натисніть «Зберегти», щоб пресет почав використовувати файли",
                        "Click Save so the preset starts using the files"),
    # ---------- банк ответов ----------
    "bank.model": T("Банк ответов", "Банк відповідей", "Answer bank"),
    "bank.usage": T("Из банка ответов · вопрос {number}", "З банку відповідей · питання {number}",
                    "From the answer bank · question {number}"),
    "bank.need_text": T(
        "для списка вопросов нужен текстовый файл: .txt, .md, .docx или .json",
        "для списку питань потрібен текстовий файл: .txt, .md, .docx або .json",
        "the question list must be a text file: .txt, .md, .docx or .json",
    ),
    "bank.no_questions": T("в файле не нашлось вопросов", "у файлі не знайшлося питань", "no questions found in the file"),
    "bank.no_preset": T("Сначала сохраните пресет", "Спершу збережіть пресет", "Save the preset first"),
    "bank.empty": T("В банке нет вопросов — загрузите файл с вопросами", "У банку немає питань — завантажте файл із питаннями",
                    "The bank has no questions — upload a question file"),
    "bank.running": T("Банк уже генерируется", "Банк уже генерується", "The bank is already being generated"),
    "bank.nothing_to_do": T("На все вопросы ответы уже есть", "На всі питання відповіді вже є",
                            "Every question already has an answer"),
    "bank.empty_answer": T("модель вернула пустой ответ", "модель повернула порожню відповідь",
                           "the model returned an empty answer"),
    "bank.failed_many": T("Остановлено после нескольких ошибок подряд: {error}",
                          "Зупинено після кількох помилок поспіль: {error}",
                          "Stopped after several errors in a row: {error}"),
    "web.bank_title": T("Банк ответов", "Банк відповідей", "Answer bank"),
    "web.bank_hint": T(
        "Загрузите вопросы к занятию заранее (.txt, .md, .docx, .json; можно с номерами «1.», «Вопрос 3», «Питання 3:») "
        "и сгенерируйте ответы. Когда прозвучит «вопрос 3», «третє питання» или сам вопрос, готовый ответ появится "
        "сразу, без запроса к модели.",
        "Завантажте питання до заняття заздалегідь (.txt, .md, .docx, .json; можна з номерами «1.», «Питання 3:», "
        "«Вопрос 3») і згенеруйте відповіді. Коли прозвучить «питання 3», «третє питання» або саме питання, готова "
        "відповідь з'явиться одразу, без запиту до моделі.",
        "Upload the session's questions in advance (.txt, .md, .docx, .json; numbering like “1.”, “Question 3” works) "
        "and generate the answers. When someone says “question 3”, “the third question” or the question itself, the "
        "prepared answer appears instantly, without asking the model.",
    ),
    "web.bank_count": T("{ready} из {total} с ответами", "{ready} з {total} з відповідями", "{ready} of {total} answered"),
    "web.bank_unsaved": T("Сохраните пресет, чтобы завести для него банк ответов",
                          "Збережіть пресет, щоб завести для нього банк відповідей",
                          "Save the preset to give it an answer bank"),
    "web.bank_upload": T("Загрузить вопросы", "Завантажити питання", "Upload questions"),
    "web.bank_replace": T("Заменить вопросы", "Замінити питання", "Replace questions"),
    "web.bank_generate": T("Сгенерировать банк ответов", "Згенерувати банк відповідей", "Generate the answer bank"),
    "web.bank_regenerate_all": T("Сгенерировать все заново", "Згенерувати все заново", "Regenerate all"),
    "web.bank_regenerate_confirm": T(
        "Сгенерировать заново все ответы? Ответы, поправленные вручную, тоже заменятся.",
        "Згенерувати заново всі відповіді? Відповіді, виправлені вручну, теж заміняться.",
        "Regenerate every answer? Answers you edited by hand will be replaced too.",
    ),
    "web.bank_cancel": T("Остановить", "Зупинити", "Stop"),
    "web.bank_clear": T("Очистить банк", "Очистити банк", "Clear the bank"),
    "web.bank_clear_confirm": T("Удалить все вопросы и ответы этого банка?", "Видалити всі питання й відповіді цього банку?",
                                "Delete every question and answer in this bank?"),
    "web.bank_progress": T("Генерирую… {done} из {total}", "Генерую… {done} з {total}", "Generating… {done} of {total}"),
    "web.bank_finished": T("Готово: {done} из {total}", "Готово: {done} з {total}", "Done: {done} of {total}"),
    "web.bank_stopped": T("Остановлено: {done} из {total}", "Зупинено: {done} з {total}", "Stopped: {done} of {total}"),
    "web.bank_failed": T("ошибок: {n}", "помилок: {n}", "errors: {n}"),
    "web.bank_cost": T("≈{cost}", "≈{cost}", "≈{cost}"),
    "web.bank_regenerate": T("Сгенерировать заново", "Згенерувати заново", "Regenerate"),
    "web.bank_remove": T("Убрать вопрос из банка", "Прибрати питання з банку", "Remove the question from the bank"),
    "web.bank_no_answer": T("ответа пока нет", "відповіді поки немає", "no answer yet"),
    "web.bank_writing": T("пишется…", "пишеться…", "writing…"),
    "web.bank_edited": T("поправлено вручную", "виправлено вручну", "edited by hand"),
    "web.bank_answer_ph": T("Ответ — можно написать или поправить вручную", "Відповідь — можна написати чи виправити вручну",
                            "Answer — you can write or edit it by hand"),
    "web.bank_saved": T("Ответ сохранён", "Відповідь збережено", "Answer saved"),
    "web.bank_loaded": T("Вопросов загружено: {n}", "Питань завантажено: {n}", "Questions loaded: {n}"),
    "web.bank_source": T("Из файла «{name}»", "З файлу «{name}»", "From “{name}”"),
    "web.key_stored": T("Ключ сохранён", "Ключ збережено", "Key saved"),
    "web.show": T("Показать", "Показати", "Show"),
    "web.hide": T("Скрыть", "Сховати", "Hide"),
    "web.test": T("Проверить", "Перевірити", "Test"),
    "web.testing": T("Проверяю…", "Перевіряю…", "Testing…"),
    "web.hotkey_off": T("отключено", "вимкнено", "disabled"),
    "web.hotkey_need_mod": T(
        "Нужен Ctrl, Alt, Shift или Win — иначе клавиша перестанет работать в других программах",
        "Потрібен Ctrl, Alt, Shift або Win — інакше клавіша перестане працювати в інших програмах",
        "Add Ctrl, Alt, Shift or Win — otherwise the key stops working in other apps",
    ),
    "web.help": T("Подсказка", "Підказка", "Help"),
    "web.on": T("Вкл.", "Увімк.", "On"),
    "web.off": T("Выкл.", "Вимк.", "Off"),
    "web.reset_text": T("Вернуть стандартный текст", "Повернути стандартний текст", "Restore the default text"),
    "web.device_default": T("Устройство по умолчанию в Windows", "Пристрій за замовчуванням у Windows",
                            "Windows default device"),
    "web.device_missing": T("(сейчас не подключено)", "(зараз не підключено)", "(not connected)"),
    "web.config_file": T("Файл настроек:", "Файл налаштувань:", "Settings file:"),
    "web.log_file": T("Журнал:", "Журнал:", "Log:"),
    "web.control": T("Управление", "Керування", "Controls"),
    "web.cat_main": T("Главное", "Головне", "Main"),
    "web.cat_models": T("Модели ИИ", "Моделі ШІ", "AI models"),
    "web.cat_listening": T("Слух и вопросы", "Слух і питання", "Listening"),
    "web.cat_screen": T("Экран", "Екран", "Screen"),
    "web.cat_windows": T("Окна", "Вікна", "Windows"),
    "web.cat_app": T("Программа", "Програма", "App"),
    "web.control_desc": T("Переключатели применяются сразу, сохранять не нужно.",
                          "Перемикачі застосовуються одразу, зберігати не потрібно.",
                          "Switches apply instantly — no need to save."),
    "web.listening": T("Слушать звук", "Слухати звук", "Listen to audio"),
    "web.listening_help": T("Выключите, чтобы поставить программу на паузу.", "Вимкніть, щоб поставити програму на паузу.",
                            "Turn off to pause the app."),
    "web.overlay_visible": T("Показывать строку состояния", "Показувати рядок стану", "Show the status window"),
    "web.move_window": T("Двигать и растягивать строку состояния", "Рухати й розтягувати рядок стану",
                         "Move and resize the status window"),
    "web.move_help": T(
        "Нужно, только если включены сквозные клики: временно делает окно «хватаемым» мышью. "
        "Место и размер запоминаются сами.",
        "Потрібно, лише якщо ввімкнено наскрізні кліки: тимчасово робить вікно «хапальним» для миші. "
        "Місце й розмір запам'ятовуються самі.",
        "Only needed when click-through is on: temporarily lets you grab the window with the mouse. "
        "Position and size are remembered automatically.",
    ),
    "web.preset_none": T("Без пресета", "Без пресету", "No preset"),
    "web.preset_add": T("Добавить пресет", "Додати пресет", "Add preset"),
    "web.preset_delete": T("Удалить", "Видалити", "Delete"),
    "web.preset_active": T("активный", "активний", "active"),
    "web.preset_name_ph": T("Название, например «Созвон по проекту»", "Назва, наприклад «Дзвінок щодо проєкту»",
                            "Name, e.g. “Project call”"),
    "web.preset_context_ph": T(
        "Тема, ваша роль, стек, термины, что важно в ответах. Например: «Я backend-разработчик, стек — Python, "
        "Django, PostgreSQL. Обсуждаем переход на микросервисы. Отвечай коротко, с примерами кода.»",
        "Тема, ваша роль, стек, терміни, що важливо у відповідях. Наприклад: «Я backend-розробник, стек — Python, "
        "Django, PostgreSQL. Обговорюємо перехід на мікросервіси. Відповідай коротко, з прикладами коду.»",
        "Topic, your role, tech stack, terms, what matters in answers. For example: “I'm a backend developer, "
        "stack: Python, Django, PostgreSQL. We're discussing a move to microservices. Keep answers short, "
        "with code examples.”",
    ),
    # ---------- окно истории ----------
    "web.history": T("История", "Історія", "History"),
    "web.settings": T("Настройки", "Налаштування", "Settings"),
    "web.history_title": T("Smart Overlay — история", "Smart Overlay — історія", "Smart Overlay — history"),
    "web.tab_events": T("Вопросы и ответы", "Питання й відповіді", "Questions & answers"),
    "web.tab_transcript": T("Расшифровка", "Розшифровка", "Transcript"),
    "web.search_ph": T("Поиск по вопросам и ответам", "Пошук у питаннях і відповідях", "Search questions and answers"),
    "web.all_days": T("Все дни", "Усі дні", "All days"),
    "web.filter_all": T("Все", "Усі", "All"),
    "web.filter_answered": T("Ответы", "Відповіді", "Answered"),
    "web.filter_rejected": T("Отсеяно", "Відсіяно", "Filtered out"),
    "web.filter_errors": T("Ошибки", "Помилки", "Errors"),
    "web.filter_manual": T("Вручную", "Вручну", "Manual"),
    "web.status_answering": T("Отвечает…", "Відповідає…", "Answering…"),
    "web.status_answered": T("Ответ", "Відповідь", "Answered"),
    "web.status_interrupted": T("Прервано новым вопросом", "Перервано новим питанням", "Interrupted by a newer question"),
    "web.status_stopped": T("Остановлено", "Зупинено", "Stopped"),
    "web.status_not_question": T("Не вопрос — отсеяно проверкой", "Не питання — відсіяно перевіркою",
                                 "Not a question — filtered out by the check"),
    "web.status_repeat": T("Повтор — пропущено", "Повтор — пропущено", "Repeat — skipped"),
    "web.status_error": T("Ошибка", "Помилка", "Error"),
    "web.kind_auto": T("автоматически", "автоматично", "automatic"),
    "web.kind_manual": T("ручной запрос", "ручний запит", "manual request"),
    "web.kind_reask": T("повторный запрос", "повторний запит", "asked again"),
    "web.heard": T("Услышано", "Почуто", "Heard"),
    "web.question": T("Вопрос", "Питання", "Question"),
    "web.preset": T("Пресет", "Пресет", "Preset"),
    "web.model": T("Модель", "Модель", "Model"),
    "web.context": T("Контекст разговора", "Контекст розмови", "Conversation context"),
    "web.screenshot": T("Скриншот", "Скриншот", "Screenshot"),
    "web.timing_check": T("проверка", "перевірка", "check"),
    "web.timing_wait": T("до первых слов", "до перших слів", "to first words"),
    "web.timing_answer": T("ответ целиком", "уся відповідь", "full answer"),
    "web.seconds": T("{n} с", "{n} с", "{n} s"),
    "web.ask_again": T("Спросить снова", "Запитати знову", "Ask again"),
    "web.answer_this": T("Ответить на это", "Відповісти на це", "Answer this"),
    "web.asked": T("Отправлено — ответ появится в окне ответа", "Надіслано — відповідь з'явиться у вікні відповіді",
                   "Sent — the answer will appear in the answer window"),
    "web.copy": T("Копировать ответ", "Копіювати відповідь", "Copy answer"),
    "web.copied": T("Скопировано", "Скопійовано", "Copied"),
    "web.delete": T("Удалить", "Видалити", "Delete"),
    "web.delete_confirm": T("Удалить эту запись?", "Видалити цей запис?", "Delete this entry?"),
    "web.load_more": T("Показать ещё", "Показати ще", "Show more"),
    "web.export": T("Экспорт", "Експорт", "Export"),
    "web.clear": T("Очистить историю", "Очистити історію", "Clear history"),
    "web.clear_confirm": T(
        "Удалить всю историю, расшифровку и скриншоты? Это нельзя отменить.",
        "Видалити всю історію, розшифровку та скриншоти? Це не можна скасувати.",
        "Delete all history, transcripts and screenshots? This can't be undone.",
    ),
    "web.empty_events": T(
        "Пока пусто. Здесь появятся вопросы, которые заметила программа, и ответы на них.",
        "Поки порожньо. Тут з'являться питання, які помітила програма, і відповіді на них.",
        "Nothing yet. Questions the app notices and their answers will appear here.",
    ),
    "web.empty_transcript": T("За этот день расшифровки нет.", "За цей день розшифровки немає.",
                              "No transcript for this day."),
    "web.transcript_hint": T(
        "Все распознанные фразы. Если программа пропустила вопрос, нажмите «Ответить на это» рядом с фразой.",
        "Усі розпізнані фрази. Якщо програма пропустила питання, натисніть «Відповісти на це» поруч із фразою.",
        "Every transcribed phrase. If the app missed a question, click “Answer this” next to the phrase.",
    ),
    "web.history_off": T(
        "История выключена — новые записи не сохраняются. Включить можно в настройках, раздел «История».",
        "Історію вимкнено — нові записи не зберігаються. Увімкнути можна в налаштуваннях, розділ «Історія».",
        "History is off — nothing new is saved. Turn it on in Settings → History.",
    ),
    "web.preset_empty": T(
        "Пресетов пока нет. Добавьте первый — например, для созвонов по проекту или для учёбы.",
        "Пресетів поки немає. Додайте перший — наприклад, для дзвінків щодо проєкту чи для навчання.",
        "No presets yet. Add one — for example, for project calls or for studying.",
    ),
}

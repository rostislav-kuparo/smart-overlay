// Демо без Python: панель инструментов, окно ответа с формулами и таблицей. npx electron . --demo
const STRINGS = {
  waiting: "жду ответ… {seconds} с", timing_first: "первые слова через {first} с",
  timing_done: "{first} с до первых слов, {total} с всего", stopped: "остановлено", stop: "Остановить ответ",
  copy: "Копировать выделенное или весь ответ", copy_menu: "Копировать", select_all: "Выделить всё",
  close: "Закрыть", reask: "Спросить то же самое у Claude",
};
const STATUS_STRINGS = {
  pause: "Остановить прослушивание", resume: "Продолжить прослушивание", ask: "Спросить сейчас",
  glass: "Ответы на экране", glass_off: "Убрать ответы с экрана", context_on: "Файлы контекста используются",
  context_off: "Файлы контекста выключены", transcript: "Распознанная речь", history: "История",
  settings: "Настройки", provider: "Сменить модель", preset: "Предмет",
  transcript_empty: "Пока ничего не распознано",
};

function run(handle) {
  handle({
    type: "status", state: {
      text: "Слушаю", kind: "ok", provider: "Gemini", preset: "Укр Мова", listening: true, context: true,
      glass_enabled: true, glass_active: false, strings: STATUS_STRINGS,
      style: { font_size: 11, opacity: 0.97, exclude_from_capture: false, translucent: true },
      place: { position: "top-right", margin: 24 },
    },
  });
  const phrases = ["Добрый день, начинаем семинар.", "Сегодня говорим про площадь фигур.",
    "Как найти площадь круга, если известен диаметр?"];
  phrases.forEach((text, i) => setTimeout(() => handle({ type: "transcript", text, time: `12:0${i}` }), 300 * i));

  const spoken = "А теперь подумайте, чему равна площадь кольца".split(" ");
  spoken.forEach((_, i) => setTimeout(() => handle({
    type: "live", id: 1, sure: "", maybe: spoken.slice(0, i + 1).join(" "),
  }), 1200 + 250 * i));

  const answer = [
    "**Коротко:** площадь круга считается по формуле $S = \\pi r^2$, где $r$ — радиус.\n\n",
    "Если известен диаметр $d$, то $r = d/2$ и\n\n$$S = \\frac{\\pi d^2}{4}$$\n\n",
    "Пример:\n\n1. Радиус 3 см.\n2. $S = \\pi \\cdot 9 \\approx 28{,}27$ см².\n\n",
    "| Радиус | Площадь |\n|---|---|\n| 1 | 3,14 |\n| 2 | 12,57 |\n| 3 | 28,27 |\n\n",
    "> Запомнить просто: «пи эр квадрат».\n\nКод для проверки: `Math.PI * r ** 2`.",
  ].join("");
  if (process.argv.includes("--chat")) { // окно «спросить текстом» с банком ответов
    setTimeout(() => handle({
      type: "chat", action: "open", fontSize: 11, style: { opacity: 1, exclude_from_capture: false, translucent: true },
      strings: { title: "Спросить текстом", placeholder_bank: "Вопрос или номер из банка ответов, например 3",
        hint: "Enter — спросить · Shift+Enter — новая строка · ↑↓ — вопрос из банка · Esc — закрыть",
        bank: "Банк ответов — готовый ответ сразу", nothing: "В банке такого нет — спросим модель",
        send: "Спросить (Enter)", close: "Закрыть" },
      questions: [
        { number: 1, question: "Що таке фонетика?" },
        { number: 2, question: "Що таке фонема і чим вона відрізняється від звуку?" },
        { number: 3, question: "Які є стилі сучасної української літературної мови?" },
        { number: 4, question: "Назвіть основні реквізити ділового документа." },
        { number: 5, question: "Що вивчає морфологія?" },
      ],
    }), 800);
  }

  if (process.argv.includes("--glass")) { // метки «письма на стекле» на основном мониторе
    const { screen } = require("electron");
    const d = screen.getPrimaryDisplay();
    const s = d.scaleFactor;
    const monitor = { left: 0, top: 0, width: d.size.width * s, height: d.size.height * s };
    const mark = (answer, x, y, color, outline, kind = "blank") => ({
      kind, answer, box: [x * s, (y - 12) * s, (x + 120) * s, (y + 12) * s], dot: [x * s, y * s],
      text_at: [(x + 10) * s, y * s], color, outline,
    });
    setTimeout(() => handle({ type: "glass", action: "scanning", capturable: true, monitor, marks: [],
      status: { text: "Сканирую экран", kind: "busy" } }), 500);
    setTimeout(() => handle({
      type: "glass", action: "marks", capturable: true, monitor,
      status: { text: "Найдено 3 · Gemini · 6.8 с", kind: "ok", hideAfter: 4000 },
      marks: [mark("Париж", 300, 300, "#ff2bd6", "#000000"), mark("C", 300, 360, "#ffe600", "#000000", "choice"),
        mark("Тарас Шевченко", 300, 420, "#00e5ff", "#000000", "question")],
    }), 2500);
  }

  setTimeout(() => {
    handle({
      type: "open", id: 1, question: "Как найти площадь круга, если известен диаметр?",
      meta: ["12:00:00", "Укр Мова", "gemini-flash"], reask: "Claude", strings: STRINGS,
      x: 600, y: 300, width: 560, height: 0, maxRatio: 0.6,
      style: { font_size: 11, opacity: 0.97, exclude_from_capture: false, translucent: true },
    });
    const words = answer.split(/(?<= )/);
    let i = 0;
    setTimeout(function tick() {
      if (i < words.length) {
        handle({ type: "append", id: 1, text: words[i++] });
        setTimeout(tick, 35);
      } else {
        handle({ type: "finish", id: 1, usage: "1 240 токенов · ~$0.0004" });
      }
    }, 700);
  }, 1200);
}

module.exports = { run };

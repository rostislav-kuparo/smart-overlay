// Окна ответов Smart Overlay на Electron (проба).
//
// Программа на Python запускает этот процесс сама и управляет им через локальное TCP-соединение:
// строки JSON в обе стороны (см. smart_overlay/electron_ui.py). Распознавание речи и ИИ остаются в Python,
// здесь только окна.
//
// Запуск без Python, чтобы посмотреть окно: npx electron . --demo

const { app, BrowserWindow, Menu, clipboard, ipcMain, screen } = require("electron");
const net = require("net");
const path = require("path");

const arg = (name) => {
  const prefix = `--${name}=`;
  const found = process.argv.find((a) => a.startsWith(prefix));
  return found ? found.slice(prefix.length) : null;
};
const PORT = Number(arg("port"));
const TOKEN = arg("token");
const DEMO = process.argv.includes("--demo");

const MIN_WIDTH = 280;
const MIN_HEIGHT = 60;
const BACKGROUND = "#121216";

app.commandLine.appendSwitch("disable-renderer-backgrounding"); // скрытое запасное окно не «засыпает»
app.commandLine.appendSwitch("force-color-profile", "srgb");

let link = null; // соединение с Python
const windows = new Map(); // номер ответа → { win, state }
let spare = null; // заранее загруженное скрытое окно: новое окно ответа появляется сразу

function send(message) {
  if (link && !link.destroyed) link.write(JSON.stringify(message) + "\n");
  else if (DEMO && message.type !== "log") console.log("→ python:", message);
}

function log(text) {
  send({ type: "log", text: String(text) });
}

// ---------- окна ----------

function createWindow() {
  const win = new BrowserWindow({
    show: false,
    width: 520,
    height: 120,
    minWidth: MIN_WIDTH,
    minHeight: MIN_HEIGHT,
    frame: false, // рамка Windows не нужна, но край «толстый»: растягивание и тень — средствами системы
    backgroundColor: BACKGROUND,
    alwaysOnTop: true,
    skipTaskbar: true,
    focusable: false, // как раньше: окно ответа не забирает фокус у программы, где идёт разговор
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: false,
    },
  });
  win.setAlwaysOnTop(true, "screen-saver");
  win.setMenu(null);
  win.webContents.setVisualZoomLevelLimits(1, 1);
  win.webContents.on("before-input-event", (event, input) => {
    // Ctrl+колёсико / Ctrl+= обрабатывает само окно (размер шрифта ответа), а не масштаб Chromium
    if (input.control && ["+", "-", "=", "0"].includes(input.key)) event.preventDefault();
  });
  win.loadFile(path.join(__dirname, "answer.html")).catch((error) => log(`окно не загрузилось: ${error.message}`));
  return win;
}

function prepareSpare() {
  if (!spare || spare.isDestroyed()) spare = createWindow();
}

function takeWindow() {
  prepareSpare();
  const win = spare;
  spare = null;
  setTimeout(prepareSpare, 300); // следующее запасное — когда текущее уже на экране
  return win;
}

// Python передаёт и получает координаты в физических пикселях: у Qt и Chromium разные «логические»
// координаты, когда у мониторов разный масштаб (например, 4K на 150 % и Full HD на 100 %).
const toDip = (point) => (screen.screenToDipPoint ? screen.screenToDipPoint(point) : point);
const toPhysical = (point) => (screen.dipToScreenPoint ? screen.dipToScreenPoint(point) : point);

function workAreaAt(x, y) {
  return screen.getDisplayNearestPoint({ x: Math.round(x) + 20, y: Math.round(y) + 20 }).workArea;
}

// Ставит окно по «якорю» (левый верхний угол) и нужной высоте, не вылезая за край экрана.
function fit(entry) {
  const { win, state } = entry;
  if (win.isDestroyed() || state.dragging) return;
  const area = workAreaAt(state.x, state.y);
  const width = Math.min(Math.max(state.width, MIN_WIDTH), area.width);
  let height = state.fixedHeight || Math.min(state.contentHeight, Math.round(area.height * state.maxRatio));
  height = Math.min(Math.max(height, MIN_HEIGHT), area.height);
  const x = Math.min(Math.max(state.x, area.x), area.x + area.width - width);
  const y = Math.min(Math.max(state.y, area.y), area.y + area.height - height);
  const now = win.getBounds();
  if (now.x !== x || now.y !== y || now.width !== width || now.height !== height) {
    state.programmatic = true;
    win.setBounds({ x, y, width, height });
    // При переходе на монитор с другим масштабом Windows пересчитывает размер по старому масштабу —
    // второй вызов ставит точный размер уже на новом мониторе
    const after = win.getBounds();
    if (after.width !== width || after.height !== height) win.setBounds({ x, y, width, height });
    state.programmatic = false;
  }
}

function applyStyle(win, style) {
  if (!style || win.isDestroyed()) return;
  win.setOpacity(style.opacity ?? 1);
  win.setContentProtection(Boolean(style.exclude_from_capture));
}

function openAnswer(message) {
  const win = takeWindow();
  const anchor = toDip({ x: Math.round(message.x), y: Math.round(message.y) });
  const state = {
    x: anchor.x,
    y: anchor.y,
    width: message.width || 520,
    fixedHeight: message.height || 0,
    maxRatio: message.maxRatio || 0.6,
    contentHeight: 120,
    dragging: false,
    programmatic: false,
    shown: false,
    openedAt: Date.now(),
  };
  const entry = { win, state, id: message.id, queue: [] }; // queue — команды, пришедшие до загрузки окна
  windows.set(message.id, entry);
  applyStyle(win, message.style);

  win.on("will-move", () => { if (!state.programmatic) state.dragging = true; });
  win.on("will-resize", () => { if (!state.programmatic) state.dragging = true; });
  win.on("moved", () => {
    if (!state.dragging) return;
    state.dragging = false;
    const b = win.getBounds();
    state.x = b.x;
    state.y = b.y;
    const p = toPhysical({ x: b.x, y: b.y });
    send({ type: "moved", id: entry.id, x: p.x, y: p.y });
  });
  win.on("resized", () => {
    if (!state.dragging) return;
    state.dragging = false;
    const b = win.getBounds();
    Object.assign(state, { x: b.x, y: b.y, width: b.width, fixedHeight: b.height });
    const p = toPhysical({ x: b.x, y: b.y });
    send({ type: "resized", id: entry.id, x: p.x, y: p.y, width: b.width, height: b.height });
  });
  win.on("closed", () => {
    if (windows.get(entry.id) === entry) windows.delete(entry.id);
    send({ type: "closed", id: entry.id });
    if (DEMO && windows.size === 0) app.quit();
  });

  const start = () => {
    win.webContents.send("answer", { ...message, type: "open", sentAt: state.openedAt });
    for (const queued of entry.queue) win.webContents.send("answer", queued);
    entry.queue = null;
    fit(entry);
    win.showInactive();
    state.shown = true;
  };
  if (win.webContents.isLoading()) win.webContents.once("did-finish-load", start);
  else start();
}

function forward(message) {
  const entry = windows.get(message.id);
  if (!entry || entry.win.isDestroyed()) return;
  if (entry.queue) entry.queue.push(message); // окно ещё загружается
  else entry.win.webContents.send("answer", message);
}

function handle(message) {
  switch (message.type) {
    case "open":
      openAnswer(message);
      break;
    case "append":
    case "finish":
    case "fail":
    case "scroll":
      forward(message);
      break;
    case "close": {
      const entry = windows.get(message.id);
      if (entry && !entry.win.isDestroyed()) entry.win.close();
      break;
    }
    case "style":
      for (const { win } of windows.values()) applyStyle(win, message.style);
      for (const entry of windows.values()) entry.win.webContents.send("answer", message);
      break;
    case "hide_all":
      for (const { win } of windows.values()) if (!win.isDestroyed()) win.hide();
      break;
    case "quit":
      app.quit();
      break;
    default:
      log(`неизвестная команда: ${message.type}`);
  }
}

// ---------- сообщения от окон ----------

function entryOf(event) {
  const win = BrowserWindow.fromWebContents(event.sender);
  for (const entry of windows.values()) if (entry.win === win) return entry;
  return null;
}

ipcMain.on("content-height", (event, height) => {
  const entry = entryOf(event);
  if (!entry) return;
  entry.state.contentHeight = Math.ceil(height);
  if (!entry.state.fixedHeight) fit(entry);
});

ipcMain.on("action", (event, action, payload) => {
  const entry = entryOf(event);
  if (!entry) return;
  switch (action) {
    case "close":
      entry.win.close();
      break;
    case "stop":
      send({ type: "stop", id: entry.id });
      break;
    case "reask":
      send({ type: "reask", id: entry.id });
      break;
    case "copy":
      clipboard.writeText(String(payload || ""));
      break;
    case "menu": {
      const menu = Menu.buildFromTemplate([
        { label: payload.copyLabel, click: () => entry.win.webContents.send("answer", { type: "copy" }) },
        { label: payload.selectAllLabel, click: () => entry.win.webContents.selectAll() },
      ]);
      menu.popup({ window: entry.win });
      break;
    }
  }
});

// ---------- связь с Python ----------

function connect() {
  link = net.createConnection({ host: "127.0.0.1", port: PORT }, () => {
    link.setNoDelay(true);
    send({ type: "hello", token: TOKEN });
    send({ type: "ready" });
  });
  link.setEncoding("utf8");
  let buffer = "";
  link.on("data", (chunk) => {
    buffer += chunk;
    let index;
    while ((index = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, index);
      buffer = buffer.slice(index + 1);
      if (!line.trim()) continue;
      try {
        handle(JSON.parse(line));
      } catch (error) {
        log(`ошибка команды: ${error.stack || error}`);
      }
    }
  });
  // Python закрылся или упал — окна без него бесполезны
  link.on("close", () => app.quit());
  link.on("error", () => app.quit());
}

// ---------- демо без Python ----------

function runDemo() {
  const strings = {
    waiting: "жду ответ… {seconds} с",
    timing_first: "первые слова через {first} с",
    timing_done: "{first} с до первых слов, {total} с всего",
    stopped: "остановлено",
    stop: "Остановить ответ",
    copy: "Копировать выделенное или весь ответ",
    copy_menu: "Копировать",
    select_all: "Выделить всё",
    close: "Закрыть",
    reask: "Спросить то же самое у Claude",
  };
  const answer = [
    "**Коротко:** площадь круга считается по формуле $S = \\pi r^2$, где $r$ — радиус.\n\n",
    "Если известен диаметр $d$, то $r = d/2$ и\n\n$$S = \\frac{\\pi d^2}{4}$$\n\n",
    "Пример:\n\n1. Радиус 3 см.\n2. $S = \\pi \\cdot 9 \\approx 28{,}27$ см².\n\n",
    "| Радиус | Площадь |\n|---|---|\n| 1 | 3,14 |\n| 2 | 12,57 |\n| 3 | 28,27 |\n\n",
    "> Запомнить просто: «пи эр квадрат».\n\nКод для проверки: `Math.PI * r ** 2`.",
  ].join("");
  openAnswer({
    id: 1, question: "Как найти площадь круга, если известен диаметр?", meta: "12:00:00 · Демо · gemini-flash",
    reask: "Claude", strings, x: 200, y: 160, width: 560, height: 0, maxRatio: 0.6,
    style: { font_size: 11, opacity: 0.97, exclude_from_capture: false },
  });
  const words = answer.split(/(?<= )/);
  let i = 0;
  setTimeout(function tick() {
    if (i < words.length) {
      forward({ type: "append", id: 1, text: words[i++] });
      setTimeout(tick, 35);
    } else {
      forward({ type: "finish", id: 1, usage: "1 240 токенов · ~$0.0004" });
    }
  }, 900);
}

app.whenReady().then(() => {
  prepareSpare();
  if (DEMO) runDemo();
  else connect();
});

// Окна ответов закрываются по одному — программа продолжает работать, пока её не закроет Python
app.on("window-all-closed", () => { if (DEMO) app.quit(); });

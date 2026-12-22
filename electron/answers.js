// Окна ответов: каждое раскрывается из точки, растёт вместе с ответом, двигается и растягивается мышью.

const { BrowserWindow, Menu, clipboard, ipcMain } = require("electron");
const {
  send, log, toDip, toPhysical, workAreaAt, placeWindow, floatingWindow, applyStyle, easeOut, onUserMoved,
} = require("./common");

const MIN_WIDTH = 280;
const MIN_HEIGHT = 60;
const OPEN_MS = 190; // раскрытие окна из точки
const OPEN_FRAME_MS = 8;
const SEED = 14; // размер «точки», из которой раскрывается окно

const windows = new Map(); // номер ответа → { win, state, id, queue }
let spare = null; // заранее загруженное скрытое окно: новое окно ответа появляется сразу
let onEmpty = null;

function createWindow() {
  return floatingWindow("answer.html", { minWidth: MIN_WIDTH, minHeight: MIN_HEIGHT });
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

// Где должно стоять окно: от «якоря» (левый верхний угол), нужной высоты, не вылезая за край экрана.
function targetBounds(state) {
  const area = workAreaAt(state.x, state.y);
  const width = Math.min(Math.max(state.width, MIN_WIDTH), area.width);
  // Запомненная высота — только начальная: длинному ответу окно всё равно подрастает
  let height = state.fixedHeight
    || Math.max(state.minHeight, Math.min(state.contentHeight, Math.round(area.height * state.maxRatio)));
  height = Math.min(Math.max(height, MIN_HEIGHT), area.height);
  const x = Math.min(Math.max(state.x, area.x), area.x + area.width - width);
  const y = Math.min(Math.max(state.y, area.y), area.y + area.height - height);
  return { x, y, width, height };
}

function fit(entry) {
  const { win, state } = entry;
  if (win.isDestroyed() || state.dragging || state.animating) return;
  const target = targetBounds(state);
  const now = win.getBounds();
  if (now.x !== target.x || now.y !== target.y || now.width !== target.width || now.height !== target.height) {
    state.programmatic = true;
    placeWindow(win, target);
    state.programmatic = false;
  }
}

// Раскрытие из точки: окно уже стоит на нужном мониторе (скрытым), показываем его крошечным и растим
function expand(entry) {
  const { win, state } = entry;
  const final = targetBounds(state);
  state.programmatic = true;
  placeWindow(win, final); // сначала на место — чтобы Windows применил масштаб нужного монитора
  const origin = { x: final.x + 18, y: final.y + 16 };
  win.setMinimumSize(1, 1);
  win.setBounds({ x: origin.x - SEED / 2, y: origin.y - SEED / 2, width: SEED, height: SEED });
  state.animating = true;
  win.showInactive();
  const started = Date.now();
  const timer = setInterval(() => {
    if (win.isDestroyed()) return clearInterval(timer);
    const t = Math.min(1, (Date.now() - started) / OPEN_MS);
    const k = easeOut(t);
    const goal = targetBounds(state); // ответ мог уже подрасти
    const lerp = (a, b) => Math.round(a + (b - a) * k);
    win.setBounds({
      x: lerp(origin.x - SEED / 2, goal.x),
      y: lerp(origin.y - SEED / 2, goal.y),
      width: lerp(SEED, goal.width),
      height: lerp(SEED, goal.height),
    });
    if (t >= 1) {
      clearInterval(timer);
      win.setMinimumSize(MIN_WIDTH, MIN_HEIGHT);
      state.animating = false;
      state.programmatic = false;
      fit(entry);
      win.webContents.send("ui", { type: "settled" });
    }
  }, OPEN_FRAME_MS);
}

function open(message) {
  const win = takeWindow();
  const anchor = toDip({ x: message.x, y: message.y });
  const state = {
    x: anchor.x,
    y: anchor.y,
    width: message.width || 520,
    minHeight: message.height || 0,
    fixedHeight: 0, // окно сжали мышью ниже ответа — таким и держим, текст листается
    maxRatio: message.maxRatio || 0.6,
    contentHeight: 120,
    dragging: false,
    programmatic: false,
    animating: false,
    openedAt: Date.now(),
  };
  const entry = { win, state, id: message.id, queue: [] }; // queue — команды, пришедшие до загрузки окна
  windows.set(message.id, entry);
  applyStyle(win, message.style);

  win.on("will-resize", () => { if (!state.programmatic) state.dragging = state.resizing = true; });
  const moved = () => {
    if (!state.dragging || state.resizing) return;
    state.dragging = false;
    const b = win.getBounds();
    state.x = b.x;
    state.y = b.y;
    const p = toPhysical({ x: b.x, y: b.y });
    send({ type: "moved", id: entry.id, x: p.x, y: p.y });
  };
  onUserMoved(win, { programmatic: () => state.programmatic || state.resizing, start: () => { state.dragging = true; }, done: moved });
  win.on("resized", () => {
    state.resizing = false;
    if (!state.dragging) return;
    state.dragging = false;
    const b = win.getBounds();
    const shrunk = b.height < state.contentHeight - 1;
    Object.assign(state, { x: b.x, y: b.y, width: b.width, minHeight: b.height, fixedHeight: shrunk ? b.height : 0 });
    const p = toPhysical({ x: b.x, y: b.y });
    send({ type: "resized", id: entry.id, x: p.x, y: p.y, width: b.width, height: b.height });
  });
  win.on("closed", () => {
    if (windows.get(entry.id) === entry) windows.delete(entry.id);
    send({ type: "closed", id: entry.id });
    if (windows.size === 0 && onEmpty) onEmpty();
  });

  const start = () => {
    const width = targetBounds(state).width;
    win.webContents.send("ui", { ...message, type: "open", sentAt: state.openedAt, layoutWidth: width });
    for (const queued of entry.queue) win.webContents.send("ui", queued);
    entry.queue = null;
    // Высоту под содержимое окно сообщит само; раскрываемся, когда она уже известна
    setTimeout(() => expand(entry), 16);
  };
  if (win.webContents.isLoading()) win.webContents.once("did-finish-load", start);
  else start();
}

function forward(message) {
  const entry = windows.get(message.id);
  if (!entry || entry.win.isDestroyed()) return;
  if (entry.queue) entry.queue.push(message); // окно ещё загружается
  else entry.win.webContents.send("ui", message);
}

function close(id) {
  const entry = windows.get(id);
  if (entry && !entry.win.isDestroyed()) entry.win.close();
}

function restyle(style) {
  for (const entry of windows.values()) {
    applyStyle(entry.win, style);
    entry.win.webContents.send("ui", { type: "style", style });
  }
}

function entryOf(event) {
  const win = BrowserWindow.fromWebContents(event.sender);
  for (const entry of windows.values()) if (entry.win === win) return entry;
  return null;
}

function setup({ whenEmpty } = {}) {
  onEmpty = whenEmpty;
  prepareSpare();

  ipcMain.on("content-height", (event, height) => {
    const entry = entryOf(event);
    if (!entry) return;
    entry.state.contentHeight = Math.ceil(height);
    if (!entry.state.fixedHeight) fit(entry);
  });

  ipcMain.on("answer-action", (event, action, payload) => {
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
          { label: payload.copyLabel, click: () => entry.win.webContents.send("ui", { type: "copy" }) },
          { label: payload.selectAllLabel, click: () => entry.win.webContents.selectAll() },
        ]);
        menu.popup({ window: entry.win });
        break;
      }
      default:
        log(`окно ответа: неизвестное действие ${action}`);
    }
  });
}

module.exports = { setup, open, forward, close, restyle, windows };

// Панель инструментов (бывшая строка состояния): стоит у выбранного края экрана или там, куда её перетащили.
// Ширина постоянная, высота — по содержимому: поле вопроса и распознанная речь выдвигаются вниз.
// Окно не забирает фокус, пока не открыто поле вопроса.

const { ipcMain, screen } = require("electron");
const { send, toDip, toPhysical, rectToPhysical, placeWindow, floatingWindow, applyStyle, easeOut } = require("./common");

let win = null;
let state = {};
let size = { width: 420, height: 44 };
let visible = true;
let dragging = false;
let programmatic = false;
let lastSent = "";
let questionShownAt = 0;
let questionOpen = false;
let resize = null; // идёт плавное изменение высоты: { timer }
const RESIZE_MS = 160; // блоки под панелью выдвигаются плавно, а не скачком
const RESIZE_FRAME_MS = 8;
const BLUR_GRACE_MS = 400; // сразу после показа Windows иногда на миг отдаёт фокус обратно — не закрываемся

function ensureWindow() {
  if (win && !win.isDestroyed()) return win;
  win = floatingWindow("status.html", { resizable: false, width: size.width, height: size.height });
  win.on("will-move", () => { if (!programmatic) dragging = true; });
  win.on("blur", () => {
    if (win.isFocusable() && Date.now() - questionShownAt > BLUR_GRACE_MS) {
      win.webContents.send("ui", { type: "question", action: "close" });
    }
  });
  win.on("moved", () => {
    if (!dragging) return;
    dragging = false;
    const b = win.getBounds();
    const p = toPhysical({ x: b.x, y: b.y });
    send({ type: "status_moved", x: p.x, y: p.y });
    reportBounds();
  });
  win.webContents.once("did-finish-load", () => {
    win.webContents.send("ui", { type: "state", state });
    place();
    if (visible) win.showInactive();
  });
  return win;
}

function targetBounds() {
  const place = state.place || { position: "top-right", margin: 24 };
  const width = size.width;
  const height = size.height;
  const margin = place.margin ?? 24;
  if (place.position === "custom") {
    const anchor = toDip({ x: place.x, y: place.y });
    const area = screen.getDisplayNearestPoint({ x: anchor.x + 20, y: anchor.y + 20 }).workArea;
    return {
      x: Math.min(Math.max(anchor.x, area.x), area.x + area.width - width),
      y: Math.min(Math.max(anchor.y, area.y), area.y + area.height - height),
      width, height,
    };
  }
  const area = screen.getPrimaryDisplay().workArea;
  const right = place.position.endsWith("right");
  const bottom = place.position.startsWith("bottom");
  return {
    x: right ? area.x + area.width - width - margin : area.x + margin,
    y: bottom ? area.y + area.height - height - margin : area.y + margin,
    width, height,
  };
}

// Смена «может ли окно брать фокус» в Windows пересоздаёт стиль окна, и оно может сдвинуться —
// это не перетаскивание: возвращаем окно на место
function setFocusable(on) {
  if (!win || win.isDestroyed() || win.isFocusable() === on) return;
  const before = win.getBounds();
  programmatic = true;
  win.setFocusable(on);
  const after = win.getBounds();
  if (after.x !== before.x || after.y !== before.y) win.setBounds(before);
  programmatic = false;
  dragging = false;
}

function stopResize() {
  if (resize) clearInterval(resize.timer);
  resize = null;
}

// Если поменялась только высота (раскрыли или свернули блок), окно растёт от своего края плавно
function place() {
  if (!win || win.isDestroyed() || dragging) return;
  const target = targetBounds();
  const now = win.getBounds();
  // При масштабе 150 % Windows округляет размеры окна: разница в пиксель — то же самое
  const near = (a, b) => Math.abs(a - b) <= 2;
  const sameWidth = near(now.width, target.width) && near(now.x, target.x);
  if (sameWidth && near(now.y, target.y) && near(now.height, target.height)) {
    if (!resize) reportBounds();
    return;
  }
  if (resize && sameWidth) return; // анимация сама дойдёт до нового размера
  // Поменялась только высота (раскрыли блок или пришло состояние, пока он выдвигается) — плавно
  const heightOnly = sameWidth && (near(now.y, target.y) || near(now.y + now.height, target.y + target.height));
  stopResize();
  if (!heightOnly || !win.isVisible()) {
    programmatic = true;
    placeWindow(win, target);
    programmatic = false;
    reportBounds();
    return;
  }
  const started = Date.now();
  const from = now;
  resize = { timer: setInterval(() => {
    if (!win || win.isDestroyed() || dragging) return stopResize();
    const t = Math.min(1, (Date.now() - started) / RESIZE_MS);
    const k = easeOut(t);
    const goal = targetBounds();
    const lerp = (a, b) => Math.round(a + (b - a) * k);
    programmatic = true;
    win.setBounds({ x: goal.x, y: lerp(from.y, goal.y), width: goal.width, height: lerp(from.height, goal.height) });
    programmatic = false;
    if (t >= 1) {
      stopResize();
      reportBounds();
    }
  }, RESIZE_FRAME_MS) };
}

// Python ставит окна ответов под панелью — ему нужно знать, где она
function reportBounds() {
  const b = rectToPhysical(win.getBounds());
  const key = `${b.x},${b.y},${b.width},${b.height}`;
  if (key === lastSent) return;
  lastSent = key;
  send({ type: "status_bounds", x: b.x, y: b.y, width: b.width, height: b.height });
}

function applyState(next) {
  state = next;
  const w = ensureWindow();
  applyStyle(w, state.style);
  w.setIgnoreMouseEvents(Boolean(state.click_through && !state.move_mode));
  if (!w.webContents.isLoading()) w.webContents.send("ui", { type: "state", state });
  place();
}

function transcript(text, time) {
  const w = ensureWindow();
  if (!w.webContents.isLoading()) w.webContents.send("ui", { type: "transcript", text, time });
}

// «Спросить текстом»: поле под панелью; на это время окно может взять фокус
function question(message) {
  const w = ensureWindow();
  if (w.webContents.isLoading()) {
    w.webContents.once("did-finish-load", () => question(message));
    return;
  }
  if (message.action === "close") {
    w.webContents.send("ui", { type: "question", action: "close" });
    return;
  }
  if (!w.isVisible()) w.showInactive();
  questionShownAt = Date.now();
  questionOpen = true;
  setFocusable(true);
  w.focus();
  w.webContents.focus();
  w.webContents.send("ui", { ...message, type: "question" });
}

// «Спросить сейчас»: список последних предложений под панелью. Фокус окну не нужен — выбирают мышью
function ask(message) {
  const w = ensureWindow();
  if (w.webContents.isLoading()) {
    w.webContents.once("did-finish-load", () => ask(message));
    return;
  }
  w.webContents.send("ui", { ...message, type: "ask" });
}

function setVisible(show) {
  visible = show;
  const w = ensureWindow();
  if (w.webContents.isLoading()) return;
  if (show) w.showInactive();
  else w.hide();
}

function setup() {
  ipcMain.on("status-height", (_event, content) => {
    const next = { width: Math.max(200, content.width), height: Math.max(36, content.height) };
    size = next;
    place();
  });
  ipcMain.on("status-action", (_event, action) => {
    if (typeof action === "string") {
      send({ type: "status_action", action });
    } else if (action && action.action === "pick" && ["preset", "provider"].includes(action.kind)) {
      send({ type: "status_action", action: "pick", kind: action.kind, value: String(action.value ?? "") });
    } else if (action && action.action === "ask_pick") {
      send({ type: "status_action", action: "ask_pick", value: String(action.value ?? "") });
    } else if (action && action.action === "ask_closed") {
      send({ type: "status_action", action: "ask_closed" });
    } else if (action && action.action === "chat_ask" && typeof action.text === "string" && action.text.trim()) {
      send({ type: "chat_ask", text: action.text.trim().slice(0, 4000) });
    } else if (action && action.action === "chat_closed" && win && !win.isDestroyed()) {
      questionOpen = false;
      setFocusable(false);
      win.blur();
    }
  });
  screen.on("display-metrics-changed", place);
  screen.on("display-added", place);
  screen.on("display-removed", place);
}

// Где панель сейчас (null — её не видно): рядом с ней открывается окно выбора предмета
function visibleBounds() {
  return win && !win.isDestroyed() && win.isVisible() ? win.getBounds() : null;
}

module.exports = { setup, applyState, transcript, setVisible, question, ask, visibleBounds };

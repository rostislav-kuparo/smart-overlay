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
let handle = null; // выступ над панелью: за него её перетаскивают
let held = null; // панель держат за выступ: { cursor, bounds }
let stretch = null; // панель растягивают: какие края стоят на месте — { edge, left, right, top }
const HANDLE = { width: 76, height: 13 };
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
  for (const event of ["move", "resize", "show", "hide"]) win.on(event, placeHandle);
  win.on("closed", () => { if (handle && !handle.isDestroyed()) handle.destroy(); });
  win.webContents.once("did-finish-load", () => {
    win.webContents.send("ui", { type: "state", state });
    place();
    if (visible) win.showInactive();
  });
  return win;
}

// ---------- выступ ----------

// Отдельное окошко: у самой панели системные тень, скругление и стекло, вырезать в ней выступ нельзя
function ensureHandle() {
  if (handle && !handle.isDestroyed()) return handle;
  handle = floatingWindow("handle.html", {
    ...HANDLE, resizable: false, transparent: true, backgroundColor: "#00000000", hasShadow: false, thickFrame: false,
  });
  // Ниже ~38 точек Windows окно не делает: лишнее отрезаем, иначе невидимый низ ловил бы щелчки по кнопкам панели
  handle.setShape([{ x: 0, y: 0, width: HANDLE.width + 1, height: HANDLE.height }]);
  handle.webContents.once("did-finish-load", () => { styleHandle(); placeHandle(); });
  return handle;
}

function styleHandle() {
  if (!handle || handle.isDestroyed()) return;
  handle.setContentProtection(Boolean(state.style?.exclude_from_capture));
  handle.setOpacity(state.style?.opacity ?? 1);
  handle.webContents.send("ui", { type: "handle", title: state.strings?.drag });
}

function placeHandle() {
  if (!win || win.isDestroyed()) return;
  const h = ensureHandle();
  if (h.webContents.isLoading()) return;
  // Мышь проходит сквозь панель — и выступ не должен её ловить
  if (!win.isVisible() || (state.click_through && !state.move_mode)) {
    if (h.isVisible()) h.hide();
    return;
  }
  const b = win.getBounds();
  h.setBounds({ x: Math.round(b.x + (b.width - HANDLE.width) / 2), y: b.y - HANDLE.height + 1, ...HANDLE });
  if (!h.isVisible()) h.showInactive();
}

// Панель поставили сюда руками: теперь это «своё место»
function movedByHand() {
  const b = win.getBounds();
  const p = toPhysical({ x: b.x, y: b.y });
  state = { ...state, place: { ...state.place, position: "custom", x: p.x, y: p.y } };
  send({ type: "status_moved", x: p.x, y: p.y });
  reportBounds();
}

function drag(phase) {
  if (!win || win.isDestroyed()) return;
  if (phase === "start") {
    stopResize();
    held = { cursor: screen.getCursorScreenPoint(), bounds: win.getBounds() };
    return;
  }
  if (!held) return;
  const cursor = screen.getCursorScreenPoint();
  const { bounds } = held;
  const area = screen.getDisplayNearestPoint(cursor).workArea;
  const x = bounds.x + cursor.x - held.cursor.x;
  const y = bounds.y + cursor.y - held.cursor.y;
  const next = { x: Math.min(Math.max(x, area.x), Math.max(area.x, area.x + area.width - bounds.width)),
    y: Math.min(Math.max(y, area.y + HANDLE.height), Math.max(area.y + HANDLE.height, area.y + area.height - bounds.height)),
    width: bounds.width, height: bounds.height };
  const moved = cursor.x !== held.cursor.x || cursor.y !== held.cursor.y;
  if (moved) {
    programmatic = true;
    placeWindow(win, next);
    programmatic = false;
  }
  if (phase === "end") {
    held = null;
    if (moved) movedByHand();
    place();
  }
}

// ---------- растягивание ----------

// Размер считает страница (она знает, сколько места нужно кнопкам), здесь — какой край стоит на месте
function stretching({ phase, edge, width, height }) {
  if (!win || win.isDestroyed()) return;
  if (phase === "start") {
    stopResize();
    const b = win.getBounds();
    stretch = { edge: String(edge), left: b.x, right: b.x + b.width, top: b.y };
    return;
  }
  const before = win.getBounds();
  const wasStretching = Boolean(stretch);
  stretch = null;
  const whole = (value) => Math.max(0, Math.round(Number(value) || 0));
  send({ type: "status_resized", width: whole(width), height: whole(height) });
  if (!wasStretching) return; // двойной щелчок: обычный размер, место прежнее
  const home = targetBounds();
  if (Math.abs(home.x - before.x) > 2 || Math.abs(home.y - before.y) > 2) movedByHand();
  place();
}

function targetBounds() {
  const place = state.place || { position: "top-right", margin: 24 };
  const width = size.width;
  const height = size.height;
  if (stretch) return { x: stretch.edge.includes("w") ? stretch.right - width : stretch.left, y: stretch.top, width, height };
  const margin = place.margin ?? 24;
  if (place.position === "custom") {
    const anchor = toDip({ x: place.x, y: place.y });
    const area = screen.getDisplayNearestPoint({ x: anchor.x + 20, y: anchor.y + 20 }).workArea;
    return {
      x: Math.min(Math.max(anchor.x, area.x), area.x + area.width - width),
      y: Math.max(Math.min(anchor.y, area.y + area.height - height), area.y + HANDLE.height), // сверху — место выступу
      width, height,
    };
  }
  const area = screen.getPrimaryDisplay().workArea;
  const right = place.position.endsWith("right");
  const bottom = place.position.startsWith("bottom");
  return {
    x: right ? area.x + area.width - width - margin : area.x + margin,
    y: bottom ? area.y + area.height - height - margin : area.y + Math.max(margin, HANDLE.height),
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
  if (!win || win.isDestroyed() || dragging || held) return;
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
  if (!heightOnly || !win.isVisible() || stretch) {
    programmatic = true;
    placeWindow(win, target);
    programmatic = false;
    reportBounds();
    return;
  }
  const started = Date.now();
  const from = now;
  resize = { timer: setInterval(() => {
    if (!win || win.isDestroyed() || dragging || held || stretch) return stopResize();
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
  styleHandle();
  placeHandle();
}

function transcript(text, time) {
  const w = ensureWindow();
  if (!w.webContents.isLoading()) w.webContents.send("ui", { type: "transcript", text, time });
}

// Фраза, которую ещё говорят: слова могут уточниться
function live(message) {
  const w = ensureWindow();
  if (!w.webContents.isLoading()) w.webContents.send("ui", message);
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
    } else if (action && action.action === "drag") {
      drag(action.phase);
    } else if (action && action.action === "stretch") {
      stretching(action);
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

module.exports = { setup, applyState, transcript, live, setVisible, question, ask, visibleBounds };

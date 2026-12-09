// Панель инструментов (бывшая строка состояния): стоит у выбранного края экрана или там, куда её перетащили.
// Размер — по содержимому; при раскрытии списка распознанной речи растёт от своего края.

const { ipcMain, screen } = require("electron");
const { send, toDip, toPhysical, rectToPhysical, placeWindow, floatingWindow, applyStyle } = require("./common");

let win = null;
let state = {};
let size = { width: 420, height: 44 };
let visible = true;
let dragging = false;
let programmatic = false;
let lastSent = "";

function ensureWindow() {
  if (win && !win.isDestroyed()) return win;
  win = floatingWindow("status.html", { resizable: false, width: size.width, height: size.height });
  win.on("will-move", () => { if (!programmatic) dragging = true; });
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

function place() {
  if (!win || win.isDestroyed() || dragging) return;
  const target = targetBounds();
  const now = win.getBounds();
  if (now.x !== target.x || now.y !== target.y || now.width !== target.width || now.height !== target.height) {
    programmatic = true;
    placeWindow(win, target);
    programmatic = false;
  }
  reportBounds();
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

function setVisible(show) {
  visible = show;
  const w = ensureWindow();
  if (w.webContents.isLoading()) return;
  if (show) w.showInactive();
  else w.hide();
}

function setup() {
  ipcMain.on("status-height", (_event, content) => {
    size = { width: Math.max(200, content.width), height: Math.max(36, content.height) };
    place();
  });
  ipcMain.on("status-action", (_event, action) => send({ type: "status_action", action }));
  screen.on("display-metrics-changed", place);
  screen.on("display-added", place);
  screen.on("display-removed", place);
}

module.exports = { setup, applyState, transcript, setVisible };

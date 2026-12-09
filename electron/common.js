// Общее для всех окон: связь с Python, перевод координат, базовые настройки окна.

const { BrowserWindow, screen } = require("electron");
const path = require("path");

let sender = () => {};

function setSender(fn) {
  sender = fn;
}

function send(message) {
  sender(message);
}

function log(text) {
  send({ type: "log", text: String(text) });
}

// Python передаёт и получает координаты в физических пикселях: у Qt и Chromium разные «логические»
// координаты, когда у мониторов разный масштаб (например, 4K на 150 % и Full HD на 100 %).
const toDip = (point) =>
  screen.screenToDipPoint ? screen.screenToDipPoint({ x: Math.round(point.x), y: Math.round(point.y) }) : point;
const toPhysical = (point) => (screen.dipToScreenPoint ? screen.dipToScreenPoint(point) : point);
const rectToPhysical = (rect) => (screen.dipToScreenRect ? screen.dipToScreenRect(null, rect) : rect);

function workAreaAt(x, y) {
  return screen.getDisplayNearestPoint({ x: Math.round(x) + 20, y: Math.round(y) + 20 }).workArea;
}

// setBounds с поправкой: при переходе на монитор с другим масштабом Windows сначала пересчитывает размер
// по старому масштабу — второй вызов ставит точный размер уже на новом мониторе.
function placeWindow(win, bounds) {
  const b = { x: Math.round(bounds.x), y: Math.round(bounds.y), width: Math.round(bounds.width), height: Math.round(bounds.height) };
  win.setBounds(b);
  const after = win.getBounds();
  if (after.width !== b.width || after.height !== b.height || after.x !== b.x || after.y !== b.y) win.setBounds(b);
}

// Окно поверх экрана: без рамки (но с системными тенью, скруглением и растягиванием), не берёт фокус.
function floatingWindow(page, options = {}) {
  const win = new BrowserWindow({
    show: false,
    width: 520,
    height: 120,
    frame: false,
    backgroundColor: "#121216",
    alwaysOnTop: true,
    skipTaskbar: true,
    focusable: false,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    ...options,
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
  win.webContents.setVisualZoomLevelLimits(1, 1).catch(() => {});
  win.webContents.on("before-input-event", (event, input) => {
    // Ctrl+колёсико / Ctrl+= обрабатывает само окно (размер шрифта), а не масштаб Chromium
    if (input.control && ["+", "-", "=", "0"].includes(input.key)) event.preventDefault();
  });
  guardNavigation(win);
  win.webContents.on("console-message", (event) => { // ошибки страниц — в журнал программы
    if (event.level === "error") log(`${page}: ${event.message} (${event.sourceId}:${event.lineNumber})`);
  });
  win.loadFile(path.join(__dirname, page)).catch((error) => log(`окно ${page} не загрузилось: ${error.message}`));
  return win;
}

// Ссылки из ответа открываются в браузере, а не внутри окна
function guardNavigation(win, allowed = () => false) {
  const { shell } = require("electron");
  const external = (url) => {
    if (/^https?:/i.test(url)) shell.openExternal(url);
  };
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (!allowed(url)) external(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, url) => {
    if (allowed(url)) return;
    event.preventDefault();
    external(url);
  });
}

function applyStyle(win, style) {
  if (!style || win.isDestroyed()) return;
  win.setOpacity(style.opacity ?? 1);
  win.setContentProtection(Boolean(style.exclude_from_capture));
}

const easeOut = (t) => 1 - Math.pow(1 - t, 3);

module.exports = {
  send, setSender, log, toDip, toPhysical, rectToPhysical, workAreaAt, placeWindow, floatingWindow, guardNavigation,
  applyStyle, easeOut,
};

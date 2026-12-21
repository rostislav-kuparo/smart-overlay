// Общее для всех окон: связь с Python, перевод координат, базовые настройки окна.

const { BrowserWindow, screen } = require("electron");
const path = require("path");

const MAC = process.platform === "darwin";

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

// Поверх всего; на Mac — ещё и на всех рабочих столах и над программами, развёрнутыми на весь экран
function floatEverywhere(win) {
  win.setAlwaysOnTop(true, "screen-saver");
  if (MAC) win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
}

// Пользователь перетащил окно. На Windows «moved» приходит один раз, когда отпустили мышь. На Mac это то же самое,
// что «move»: событие на каждый шаг, — поэтому ждём, пока окно остановится.
const MOVE_SETTLE_MS = 250;
const MOVE_ARMED_MS = 5000; // держали мышь на месте и повели дальше — это всё ещё то же перетаскивание
function onUserMoved(win, { programmatic, start, done }) {
  if (!MAC) {
    win.on("will-move", () => { if (!programmatic()) start(); });
    win.on("moved", done);
    return;
  }
  let armedUntil = 0;
  let timer = null;
  win.on("will-move", () => {
    if (programmatic()) return;
    armedUntil = Date.now() + MOVE_ARMED_MS;
    start();
    clearTimeout(timer);
    timer = setTimeout(done, MOVE_ARMED_MS); // нажали на заголовок, но не сдвинули
  });
  win.on("move", () => {
    if (programmatic() || Date.now() > armedUntil) return;
    armedUntil = Date.now() + MOVE_ARMED_MS;
    start();
    clearTimeout(timer);
    timer = setTimeout(() => { if (!win.isDestroyed()) done(); }, MOVE_SETTLE_MS);
  });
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
    // На Mac: панель, щелчок по которой не делает программу активной; первый щелчок сразу нажимает кнопку
    ...(MAC ? { type: "panel", acceptFirstMouse: true } : {}),
    ...options,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: false,
    },
  });
  floatEverywhere(win);
  win.setMenu(null);
  win.webContents.setVisualZoomLevelLimits(1, 1).catch(() => {});
  win.webContents.on("before-input-event", (event, input) => {
    // Ctrl+колёсико / Ctrl+= обрабатывает само окно (размер шрифта), а не масштаб Chromium
    if (input.control && ["+", "-", "=", "0"].includes(input.key)) event.preventDefault();
  });
  guardNavigation(win);
  // CSS полупрозрачности, вставленный до загрузки страницы, пропадает вместе со старым документом
  win.webContents.on("dom-ready", () => { if (win.translucentOn) setTranslucent(win, true, true); });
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
  win.setContentProtection(Boolean(style.exclude_from_capture));
  setTranslucent(win, style.translucent);
  win.setOpacity(translucentOpacity(win, style.opacity ?? 1));
}

// Полупрозрачные окна: фон страницы полупрозрачный, плитки, поля и кнопки — нет (карточки на стекле).
// Сквозь фон видно то, что под окном, только если у окна материал acrylic и оно «слоистое» (прозрачность < 1):
// иначе Windows заливает неактивное окно серым. Активное окно (настройки, вопрос) ещё и размывает фон.
// На Mac размытие даёт vibrancy, и «слоистость» ей не нужна.
const MATERIAL_SUPPORTED = MAC || (process.platform === "win32" && Number(require("os").release().split(".")[2]) >= 22621);
const TRANSLUCENT_CSS = `
  :root { --bg: rgba(18, 18, 22, 0.76) !important; }
  html { background: transparent !important; }
  body { background: var(--bg) !important; min-height: 100vh; }
  /* заголовок, полоса тегов, заголовок окна: свой фон не нужен — общий полупрозрачный под ними тот же,
     а прокручиваемый текст под ними размывается */
  header, footer#meta, body::before { background: transparent !important; backdrop-filter: blur(18px); }
`;

function setTranslucent(win, on, force = false) {
  if (win.isDestroyed()) return;
  on = Boolean(on) && MATERIAL_SUPPORTED;
  if (!force && Boolean(win.translucentOn) === on) return;
  win.translucentOn = on;
  try {
    win.setBackgroundColor(on ? "#00000000" : "#121216");
    if (MAC) win.setVibrancy(on ? "under-window" : null);
    else win.setBackgroundMaterial(on ? "acrylic" : "none");
  } catch (error) {
    log(`полупрозрачный фон недоступен: ${error.message}`);
  }
  const contents = win.webContents;
  if (contents.translucentKey && !force) contents.removeInsertedCSS(contents.translucentKey).catch(() => {});
  contents.translucentKey = null;
  if (on) contents.insertCSS(TRANSLUCENT_CSS).then((key) => { contents.translucentKey = key; }).catch(() => {});
  win.setOpacity(translucentOpacity(win, win.getOpacity()));
}

const translucentOpacity = (win, opacity) => (win.translucentOn && !MAC ? Math.min(opacity, 0.99) : opacity);

const easeOut = (t) => 1 - Math.pow(1 - t, 3);

module.exports = {
  MAC, floatEverywhere, onUserMoved, send, setSender, log, toDip, toPhysical, rectToPhysical, workAreaAt, placeWindow, floatingWindow, guardNavigation,
  applyStyle, setTranslucent, easeOut,
};

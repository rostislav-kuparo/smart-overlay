// Окно «спросить текстом» — как строка поиска: появляется посреди экрана с курсором, берёт фокус,
// прячется после вопроса, по Esc и когда фокус ушёл в другое окно.

const { ipcMain, screen } = require("electron");
const { send, floatingWindow, placeWindow, applyStyle } = require("./common");

const WIDTH = 580;
const MAX_HEIGHT = 520;
const BLUR_GRACE_MS = 400; // сразу после показа Windows иногда на миг отдаёт фокус обратно — не прячемся

let win = null;
let loaded = false;
let pending = null;
let height = 150;
let shownAt = 0;

function ensureWindow() {
  if (win && !win.isDestroyed()) return win;
  loaded = false;
  win = floatingWindow("chat.html", { focusable: true, resizable: false, width: WIDTH, height });
  win.on("blur", () => {
    if (Date.now() - shownAt > BLUR_GRACE_MS) hide();
  });
  win.on("closed", () => { win = null; });
  win.webContents.once("did-finish-load", () => {
    loaded = true;
    if (pending) open(pending);
  });
  return win;
}

function place() {
  const area = screen.getDisplayNearestPoint(screen.getCursorScreenPoint()).workArea;
  placeWindow(win, {
    x: area.x + (area.width - WIDTH) / 2,
    y: area.y + Math.round(area.height * 0.2),
    width: WIDTH,
    height: Math.min(height, MAX_HEIGHT),
  });
}

function open(message) {
  ensureWindow();
  if (!loaded) {
    pending = message;
    return;
  }
  pending = null;
  applyStyle(win, message.style);
  win.webContents.send("ui", { ...message, type: "open" });
  if (!win.isVisible()) place();
  shownAt = Date.now();
  win.show();
  win.focus();
  win.webContents.focus();
}

function hide() {
  if (win && !win.isDestroyed() && win.isVisible()) win.hide();
}

function setup() {
  ensureWindow(); // заранее: окно откроется сразу
  ipcMain.on("chat-height", (event, value) => {
    if (!win || event.sender !== win.webContents) return;
    height = Math.max(60, Math.ceil(Number(value) || 0));
    const b = win.getBounds();
    if (b.height !== Math.min(height, MAX_HEIGHT)) placeWindow(win, { ...b, height: Math.min(height, MAX_HEIGHT) });
  });
  ipcMain.on("chat-action", (event, payload) => {
    if (!win || event.sender !== win.webContents || !payload) return;
    if (payload.action === "ask" && typeof payload.text === "string" && payload.text.trim()) {
      hide();
      send({ type: "chat_ask", text: payload.text.trim().slice(0, 4000) });
    } else if (payload.action === "close") {
      hide();
    }
  });
}

module.exports = { setup, open, hide };

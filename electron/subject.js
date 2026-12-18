// Окно «какой предмет записываем?»: появляется, когда запись уже идёт. Фокус не забирает — в Teams могут печатать.
// Сам предмет выбирает Python: и по нажатию, и когда истёк отсчёт; окно только показывает и передаёт нажатия.

const { ipcMain, screen } = require("electron");
const { send, floatingWindow, placeWindow, applyStyle } = require("./common");
const statusbar = require("./statusbar");

const WIDTH = 360;
const MAX_HEIGHT = 460;
const GAP = 10;
const MARGIN = 24;

let win = null;
let loaded = false;
let message = null; // открытый вопрос; null — окно спрятано
let height = 160;

function ensureWindow() {
  if (win && !win.isDestroyed()) return;
  loaded = false;
  win = floatingWindow("subject.html", { resizable: false, width: WIDTH, height });
  win.on("closed", () => { win = null; });
  win.webContents.once("did-finish-load", () => {
    loaded = true;
    show();
  });
}

// Под панелью инструментов (над ней, если внизу нет места); панель спрятана — в правом верхнем углу
function place() {
  const bar = statusbar.visibleBounds();
  const area = (bar ? screen.getDisplayMatching(bar) : screen.getPrimaryDisplay()).workArea;
  let x = area.x + area.width - WIDTH - MARGIN;
  let y = area.y + MARGIN;
  if (bar) {
    x = bar.x + bar.width - WIDTH;
    const below = bar.y + bar.height + GAP;
    y = below + height <= area.y + area.height ? below : bar.y - GAP - height;
  }
  x = Math.min(Math.max(x, area.x), area.x + area.width - WIDTH);
  y = Math.min(Math.max(y, area.y), area.y + area.height - height);
  placeWindow(win, { x, y, width: WIDTH, height });
}

function show() {
  if (!message || !loaded) return;
  applyStyle(win, message.style);
  win.webContents.send("ui", message); // окно покажется, когда страница сообщит высоту
}

function handle(next) {
  if (next.action === "open") {
    message = next;
    ensureWindow();
    show();
  } else {
    message = null;
    if (win && !win.isDestroyed()) {
      win.hide();
      if (loaded) win.webContents.send("ui", { action: "close" });
    }
  }
}

function setup() {
  ipcMain.on("subject-height", (event, value) => {
    if (!message || !win || win.isDestroyed() || event.sender !== win.webContents) return;
    const next = Math.min(Math.max(80, Math.ceil(Number(value) || 0)), MAX_HEIGHT);
    if (win.isVisible() && next === height) return;
    height = next;
    if (win.isVisible()) { // окно уже могли перетащить — оставляем его на месте
      const { x, y } = win.getBounds();
      placeWindow(win, { x, y, width: WIDTH, height });
      return;
    }
    place();
    win.showInactive();
  });
  ipcMain.on("subject-action", (event, action) => {
    if (!message || !win || event.sender !== win.webContents || !action) return;
    if (action.action !== "pick" && action.action !== "dismiss") return;
    send({ type: "subject_action", recording: message.recording, action: action.action, value: String(action.value ?? "") });
  });
}

module.exports = { setup, handle };

// Карточки на экране: «Записать эту пару?», «Поделиться конспектом?» и «Вышла новая версия» по центру, «Слайды не сохраняются» и «Похоже, другой предмет» сверху. Фокус не забирают: в это время
// в Teams могут печатать. Что на них написано и что делать по нажатию, решает Python.

const { ipcMain, screen } = require("electron");
const { send, floatingWindow, placeWindow, applyStyle, toDip } = require("./common");
const statusbar = require("./statusbar");

const WIDTHS = { offer: 480, share: 440, notice: 420, mismatch: 420, update: 440 };
const MARGIN = 24;

const cards = new Map(); // имя → { win, loaded, message, height }

function cardOf(webContents) {
  return [...cards.values()].find((card) => card.win && !card.win.isDestroyed() && card.win.webContents === webContents);
}

function ensureWindow(name) {
  const card = cards.get(name) || { name, win: null, loaded: false, message: null, height: 160 };
  cards.set(name, card);
  if (card.win && !card.win.isDestroyed()) return card;
  card.loaded = false;
  card.win = floatingWindow("card.html", { resizable: false, width: WIDTHS[name], height: card.height });
  card.win.on("closed", () => { card.win = null; });
  card.win.webContents.once("did-finish-load", () => {
    card.loaded = true;
    show(card);
  });
  return card;
}

// at — точка (физические пиксели) на том мониторе, где встреча; без неё — монитор с панелью программы
function areaFor(message) {
  if (message.at) return screen.getDisplayNearestPoint(toDip({ x: message.at[0], y: message.at[1] })).workArea;
  const bar = statusbar.visibleBounds();
  return (bar ? screen.getDisplayMatching(bar) : screen.getPrimaryDisplay()).workArea;
}

function place(card) {
  const area = areaFor(card.message);
  const width = WIDTHS[card.name];
  const height = Math.min(card.height, area.height);
  const x = area.x + Math.round((area.width - width) / 2);
  const y = ["offer", "share", "update"].includes(card.name) ? area.y + Math.round((area.height - height) / 2) : area.y + MARGIN;
  placeWindow(card.win, { x, y, width, height });
}

function show(card) {
  if (!card.message || !card.loaded) return;
  applyStyle(card.win, card.message.style);
  card.win.webContents.send("ui", card.message); // окно покажется, когда страница сообщит высоту
}

function handle(message) {
  if (!(message.name in WIDTHS)) return;
  if (message.action === "open") {
    const card = ensureWindow(message.name);
    card.message = message;
    show(card);
    return;
  }
  const card = cards.get(message.name);
  if (!card) return;
  card.message = null;
  if (card.win && !card.win.isDestroyed()) card.win.hide();
}

function setup() {
  ipcMain.on("card-height", (event, value) => {
    const card = cardOf(event.sender);
    if (!card || !card.message) return;
    const next = Math.max(80, Math.ceil(Number(value) || 0));
    if (card.win.isVisible() && next === card.height) return;
    card.height = next;
    if (card.win.isVisible()) { // карточку уже могли перетащить — оставляем её на месте
      placeWindow(card.win, { ...card.win.getBounds(), width: WIDTHS[card.name], height: next });
      return;
    }
    place(card);
    card.win.showInactive();
  });
  ipcMain.on("card-action", (event, value) => {
    const card = cardOf(event.sender);
    if (card && card.message) send({ type: "card_action", name: card.name, value: value === null ? null : String(value) });
  });
}

module.exports = { setup, handle };

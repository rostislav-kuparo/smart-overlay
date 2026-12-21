// «Письмо на стекле»: прозрачное окно во весь монитор, клики проходят насквозь, на снимки не попадает.
// Метки (точка + короткий ответ) приходят из Python в физических пикселях рабочего стола, на Mac — в пунктах.

const { BrowserWindow, screen } = require("electron");
const path = require("path");
const { MAC, floatEverywhere, toDip, placeWindow, log } = require("./common");

let win = null;
let pending = null;

function ensureWindow() {
  if (win && !win.isDestroyed()) return win;
  win = new BrowserWindow({
    show: false,
    frame: false,
    transparent: true,
    backgroundColor: "#00000000",
    hasShadow: false,
    resizable: false,
    focusable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    ...(MAC ? { type: "panel", enableLargerThanScreen: true } : {}), // иначе macOS не пустит окно под строку меню
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, sandbox: true },
  });
  floatEverywhere(win);
  win.setIgnoreMouseEvents(true);
  win.loadFile(path.join(__dirname, "glass.html")).catch((error) => log(`окно стекла: ${error.message}`));
  win.webContents.once("did-finish-load", () => {
    if (pending) show(pending);
  });
  return win;
}

function show(message) {
  const w = ensureWindow();
  if (w.webContents.isLoading()) {
    pending = message;
    return;
  }
  pending = null;
  if (message.action === "clear") {
    w.webContents.send("ui", message);
    setTimeout(() => { if (!w.isDestroyed()) w.hide(); }, 160);
    return;
  }
  const m = message.monitor;
  const center = toDip({ x: m.left + m.width / 2, y: m.top + m.height / 2 });
  const display = screen.getDisplayNearestPoint(center);
  // На пиксель ниже монитора: окно ровно во весь экран Windows считает полноэкранной программой
  placeWindow(w, { ...display.bounds, height: display.bounds.height - 1 });
  w.setContentProtection(!message.capturable);
  w.webContents.send("ui", { ...message, scale: MAC ? 1 : display.scaleFactor });
  w.showInactive();
}

module.exports = { show };

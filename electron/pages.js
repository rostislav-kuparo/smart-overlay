// Окна настроек и истории: страницы с локального сервера Python в окнах программы.
// Верхняя панель страницы становится заголовком окна, кнопки Windows рисуются поверх справа.

const { app, BrowserWindow, dialog, nativeImage } = require("electron");
const { MAC, guardNavigation, log, setTranslucent } = require("./common");

const TITLE_BAR = { color: "#121216", symbolColor: "#ececf1", height: 40 };
const SIZES = { "/": { width: 1180, height: 860 }, "/history": { width: 1100, height: 820 },
  "/setup": { width: 900, height: 860 } };
const windows = new Map(); // страница → окно

function open(page, url, icon, strings = {}, style = {}) {
  const existing = windows.get(page);
  if (existing && !existing.isDestroyed()) {
    if (existing.isMinimized()) existing.restore();
    existing.show();
    if (MAC) app.focus({ steal: true }); // программа без значка в Dock сама вперёд не выходит
    existing.focus();
    return;
  }
  const translucent = style.translucent && page !== "/setup"; // первую настройку читают — фон под ней мешал бы
  const origin = new URL(url).origin;
  const size = SIZES[page] || SIZES["/"];
  const win = new BrowserWindow({
    ...size,
    minWidth: 640,
    minHeight: 480,
    show: false,
    backgroundColor: "#121216",
    titleBarStyle: "hidden",
    titleBarOverlay: TITLE_BAR,
    icon: icon ? nativeImage.createFromPath(icon) : undefined,
    autoHideMenuBar: true,
    webPreferences: { contextIsolation: true, sandbox: true, spellcheck: true },
  });
  win.setMenu(null);
  guardNavigation(win, (target) => target.startsWith(origin)); // свои страницы — здесь, чужие — в браузере
  windows.set(page, win);
  win.on("closed", () => windows.delete(page));
  // Полупрозрачный фон: вставленный CSS живёт до перехода на другую страницу — ставим заново на каждой
  win.webContents.on("dom-ready", () => setTranslucent(win, translucent, true));
  if (translucent) {
    try { win.setTitleBarOverlay({ ...TITLE_BAR, color: "#00000000" }); } catch {} // кнопки окна — на общем фоне
  }
  // Страница не даёт уйти, пока есть несохранённые изменения: спрашиваем, как это делает браузер
  win.webContents.on("will-prevent-unload", (event) => {
    const choice = dialog.showMessageBoxSync(win, {
      type: "question",
      title: "Smart Overlay",
      message: strings.unsaved || "Есть несохранённые изменения",
      detail: strings.unsaved_detail || "",
      buttons: [strings.leave || "Закрыть без сохранения", strings.stay || "Остаться"],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
    });
    if (choice === 0) event.preventDefault(); // preventDefault здесь — «уйти всё равно»
  });
  win.once("ready-to-show", () => {
    win.show();
    if (MAC) app.focus({ steal: true });
    win.focus();
  });
  const address = new URL(url);
  address.searchParams.set("frame", "electron");
  win.loadURL(address.toString()).catch((error) => log(`страница ${page} не открылась: ${error.message}`));
}

function closeAll() {
  for (const win of windows.values()) if (!win.isDestroyed()) win.close();
}

module.exports = { open, closeAll };

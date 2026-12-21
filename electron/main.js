// Окна Smart Overlay на Electron: панель инструментов, окна ответов, настройки и история, трей, «письмо на стекле».
//
// Программа на Python запускает этот процесс сама и управляет им через локальное TCP-соединение:
// строки JSON в обе стороны (см. smart_overlay/electron_ui.py). Распознавание речи, ИИ и горячие клавиши
// остаются в Python, здесь только окна.
//
// Запуск без Python, чтобы посмотреть окна: npx electron . --demo

const { app, Menu } = require("electron");
const net = require("net");
const answers = require("./answers");
const statusbar = require("./statusbar");
const subject = require("./subject");
const pages = require("./pages");
const tray = require("./tray");
const glass = require("./glass");
const { MAC, send, setSender, log } = require("./common");

const arg = (name) => {
  const prefix = `--${name}=`;
  const found = process.argv.find((a) => a.startsWith(prefix));
  return found ? found.slice(prefix.length) : null;
};
const PORT = Number(arg("port"));
const TOKEN = arg("token");
const DEMO = process.argv.includes("--demo");

app.commandLine.appendSwitch("disable-renderer-backgrounding"); // скрытое запасное окно не «засыпает»
app.commandLine.appendSwitch("force-color-profile", "srgb");
app.setAppUserModelId("SmartOverlay");
if (MAC) app.setActivationPolicy("accessory"); // в Dock — только значок самой Smart Overlay.app

// На Mac ⌘C, ⌘V и остальные работают в полях, только если есть в меню программы. ⌘Q закрывает всю программу через Python:
// если выйдет один Electron, Python решит, что он упал, и запустит его снова.
function macMenu() {
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { label: "Smart Overlay", submenu: [
      { label: "Quit Smart Overlay", accelerator: "Cmd+Q", click: () => (DEMO ? app.quit() : send({ type: "app_quit" })) }] },
    { role: "editMenu" },
    { label: "Window", submenu: [{ role: "minimize" }, { role: "close" }] },
  ]));
}

let link = null; // соединение с Python

setSender((message) => {
  if (link && !link.destroyed) link.write(JSON.stringify(message) + "\n");
  else if (DEMO) console.log(message.type === "log" ? `log: ${message.text}` : "→ python:", message.type === "log" ? "" : message);
});

function handle(message) {
  switch (message.type) {
    case "open": answers.open(message); break;
    case "append":
    case "finish":
    case "fail":
    case "scroll": answers.forward(message); break;
    case "close": answers.close(message.id); break;
    case "style": answers.restyle(message.style); break;
    case "status": statusbar.applyState(message.state); break;
    case "status_visible": statusbar.setVisible(message.visible); break;
    case "transcript": statusbar.transcript(message.text, message.time); break;
    case "page": pages.open(message.page, message.url, message.icon, message.strings, message.style); break;
    case "tray": tray.update(message); break;
    case "glass": glass.show(message); break;
    case "chat": statusbar.question(message); break;
    case "subject": subject.handle(message); break;
    case "quit": app.quit(); break;
    default: log(`неизвестная команда: ${message.type}`);
  }
}

function connect() {
  link = net.createConnection({ host: "127.0.0.1", port: PORT }, () => {
    link.setNoDelay(true);
    link.write(JSON.stringify({ type: "hello", token: TOKEN }) + "\n");
    link.write(JSON.stringify({ type: "ready" }) + "\n");
  });
  link.setEncoding("utf8");
  let buffer = "";
  link.on("data", (chunk) => {
    buffer += chunk;
    let index;
    while ((index = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, index);
      buffer = buffer.slice(index + 1);
      if (!line.trim()) continue;
      try {
        handle(JSON.parse(line));
      } catch (error) {
        log(`ошибка команды: ${error.stack || error}`);
      }
    }
  });
  // Python закрылся или упал — окна без него бесполезны
  link.on("close", () => app.quit());
  link.on("error", () => app.quit());
}

app.on("before-quit", () => tray.destroy());
// Окна закрываются по одному — программа работает, пока её не закроет Python
app.on("window-all-closed", () => { if (DEMO) app.quit(); });

app.whenReady().then(() => {
  if (MAC) macMenu();
  answers.setup();
  statusbar.setup();
  subject.setup();
  if (DEMO) require("./demo").run(handle);
  else connect();
});

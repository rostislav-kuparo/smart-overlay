// Значок в трее и его меню. Меню собирает Python (те же пункты, что были в Qt) и присылает целиком.

const { Menu, Tray, nativeImage } = require("electron");
const { MAC, send } = require("./common");

let tray = null;

function build(items) {
  return items.map((item) => {
    if (item.type === "separator") return { type: "separator" };
    if (item.submenu) return { label: item.label, submenu: build(item.submenu) };
    return {
      label: item.label,
      type: item.type || "normal",
      checked: Boolean(item.checked),
      enabled: item.enabled !== false,
      click: () => send({ type: "tray_click", id: item.id }),
    };
  });
}

function update(message) {
  if (!tray) {
    const icon = nativeImage.createFromPath(message.icon);
    tray = new Tray(MAC ? icon.resize({ width: 18, height: 18, quality: "best" }) : icon); // строка меню Mac сама не уменьшает
    tray.on("double-click", () => send({ type: "tray_double_click" }));
  }
  if (message.tooltip !== undefined) tray.setToolTip(message.tooltip);
  if (message.items) tray.setContextMenu(Menu.buildFromTemplate(build(message.items)));
  if (message.balloon) {
    tray.displayBalloon({ title: String(message.balloon.title || ""), content: String(message.balloon.content || ""),
      iconType: "info" });
  }
}

function destroy() {
  if (tray) tray.destroy();
  tray = null;
}

module.exports = { update, destroy };

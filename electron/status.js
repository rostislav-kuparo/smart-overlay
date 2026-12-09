// Панель инструментов: состояние, модель и пресет тегами, кнопки. Распознанная речь — по кнопке, списком.
"use strict";

const $ = (id) => document.getElementById(id);
const MAX_PHRASES = 40;
let state = {};
let drawerOpen = false;

const send = (action) => window.overlay.send("status-action", action);

function render() {
  const s = state;
  const t = s.strings || {};
  document.body.dataset.kind = s.kind || "idle";
  $("status-text").textContent = s.text || "";
  $("provider").textContent = s.provider || "";
  $("provider").title = t.provider || "";
  $("preset").textContent = s.preset || "";
  $("preset").title = t.preset || "";

  const listen = $("listen");
  listen.classList.toggle("paused", !s.listening);
  listen.classList.toggle("attention", !s.listening);
  listen.title = s.listening ? t.pause : t.resume;
  $("ask").title = t.ask || "";
  $("chat").title = t.chat || "";
  $("context").classList.toggle("on", Boolean(s.context));
  $("context").title = s.context ? t.context_on : t.context_off;
  $("glass").hidden = !s.glass_enabled;
  $("glass").classList.toggle("on", Boolean(s.glass_active));
  $("glass").classList.toggle("busy", Boolean(s.glass_busy));
  $("glass").title = s.glass_active ? t.glass_off : t.glass;
  $("transcript-toggle").classList.toggle("on", drawerOpen);
  $("transcript-toggle").title = t.transcript || "";
  $("history").title = t.history || "";
  $("settings").title = t.settings || "";
  $("empty").textContent = t.transcript_empty || "";

  document.body.classList.toggle("moving", Boolean(s.move_mode));
  $("hint").hidden = !s.move_mode;
  $("hint").textContent = s.hint || "";
  // Сквозь панель проходят клики — кнопки бессмысленны, остаётся только состояние
  $("tools").hidden = Boolean(s.click_through && !s.move_mode);
  if (s.style) document.documentElement.style.setProperty("--fs", `${s.style.font_size}pt`);
}

function addPhrase(text, time) {
  const list = $("phrases");
  const row = document.createElement("div");
  row.className = "phrase";
  const stamp = document.createElement("time");
  stamp.textContent = time;
  row.append(stamp, text);
  list.append(row);
  while (list.children.length > MAX_PHRASES) list.firstChild.remove();
  $("empty").hidden = true;
  const drawer = $("drawer");
  drawer.scrollTop = drawer.scrollHeight;
}

function toggleDrawer(open = !drawerOpen) {
  drawerOpen = open;
  $("drawer").hidden = !open;
  if (open) $("drawer").scrollTop = $("drawer").scrollHeight;
  render();
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const action = button.dataset.action;
  if (action === "transcript") toggleDrawer();
  else send(action);
});

window.overlay.onMessage((message) => {
  if (message.type === "state") {
    state = message.state;
    render();
  } else if (message.type === "transcript") {
    addPhrase(message.text, message.time);
  }
});

// Размер окна — по содержимому: Electron подгоняет окно и держит его у выбранного края экрана
new ResizeObserver(() => {
  const r = $("root").getBoundingClientRect();
  window.overlay.send("status-height", { width: Math.ceil(r.width), height: Math.ceil(r.height) });
}).observe($("root"));

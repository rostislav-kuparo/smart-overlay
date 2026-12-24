// Панель инструментов: состояние (нажатие — пауза), модель и пресет тегами (нажатие — список), кнопки.
// Ниже выдвигаются поле вопроса и распознанная речь. Ширина панели постоянная: она не прыгает по экрану.
"use strict";

const $ = (id) => document.getElementById(id);
const MAX_PHRASES = 40;
let state = {};
let drawerOpen = false;
let pickerKind = ""; // открытый список под тегом: "provider" | "preset" | ""
let pickerTimer = 0;
const PICKER_IDLE_MS = 8000; // список сам закрывается, если ничего не выбрали

const send = (action) => window.overlay.send("status-action", action);

function render() {
  const s = state;
  const t = s.strings || {};
  document.body.dataset.kind = s.kind || "idle";
  // Индикатор: пауза — серый, автоответы — зелёный, запись конспекта — красный, запись и автоответы — фиолетовый
  const recording = Boolean(s.lecture && s.listening);
  document.body.classList.toggle("recording", recording && !s.lecture_answers);
  document.body.classList.toggle("recording-answers", recording && Boolean(s.lecture_answers));
  // Идёт запись конспекта — время записи перед состоянием
  $("status-text").textContent = s.lecture && s.lecture_text ? `${s.lecture_text} · ${s.text || ""}` : s.text || "";
  $("state").title = s.listening ? t.pause : t.resume;
  $("state").classList.toggle("paused", !s.listening);
  $("provider").textContent = s.provider || "";
  $("provider").title = t.provider || "";
  $("provider").dataset.provider = (s.provider || "").toLowerCase(); // Gemini синий, Claude оранжевый
  $("preset").textContent = s.preset || t.no_preset || "";
  $("preset").classList.toggle("empty", !s.preset);
  $("preset").title = t.preset || "";

  $("answers").classList.toggle("on", Boolean(s.answers));
  $("answers").title = s.answers ? t.answers_on || "" : t.answers_off || "";
  const lecture = $("lecture");
  lecture.classList.toggle("rec", Boolean(s.lecture));
  lecture.title = s.lecture ? `${t.lecture_stop || ""} (${s.lecture_info || ""})` : t.lecture_start || "";
  $("draft").hidden = !(s.lecture && s.can_draft);
  document.documentElement.style.setProperty("--extra", $("draft").hidden ? 0 : 1); // место под эту кнопку
  $("draft").title = t.draft || "";
  // Выбранный предмет виден в теге выше; строка — только пока его не подтвердили (и есть из чего выбрать)
  const canPick = Boolean(s.lecture && !s.subject_confirmed && (s.menus?.preset || []).length > 1);
  $("subject").hidden = !canPick || Boolean(s.click_through && !s.move_mode);
  $("subject").classList.toggle("unset", !s.subject_confirmed);
  const label = s.subject ? t.subject_confirm : t.subject_unset;
  $("subject").textContent = (label || "").replace("{name}", () => s.subject);
  $("subject").title = t.subject || "";
  $("ask").title = t.ask || "";
  $("ask").classList.toggle("on", window.Ask.isOpen());
  $("reopen").hidden = !s.closed_answers;
  $("reopen").title = (t.reopen || "").replace("{n}", s.closed_answers || 0);
  $("chat").title = t.chat || "";
  $("chat").classList.toggle("on", window.Question.isOpen());
  $("context").classList.toggle("on", Boolean(s.context));
  $("context").title = s.context ? t.context_on : t.context_off;
  $("glass").hidden = !s.glass_enabled;
  $("glass").classList.toggle("on", Boolean(s.glass_active));
  $("glass").classList.toggle("busy", Boolean(s.glass_busy));
  $("glass").title = s.glass_active ? t.glass_off : t.glass;
  $("transcript-toggle").classList.toggle("on", drawerOpen);
  $("provider").classList.toggle("open", pickerKind === "provider");
  $("preset").classList.toggle("open", pickerKind === "preset");
  renderPicker();
  $("transcript-toggle").title = t.transcript || "";
  $("history").title = t.history || "";
  $("settings").title = t.settings || "";
  $("empty").textContent = t.transcript_empty || "";

  document.body.classList.toggle("moving", Boolean(s.move_mode));
  $("hint").hidden = !s.move_mode;
  $("hint").textContent = s.hint || "";
  // Сквозь панель проходят клики — кнопки бессмысленны, остаётся только состояние
  $("tools").hidden = Boolean(s.click_through && !s.move_mode);
  renderCollapsed(Boolean(s.collapsed), t);
  if (s.style) document.documentElement.style.setProperty("--fs", `${s.style.font_size}pt`);
}

// Свёрнутая панель: остаются «Спросить», возврат окна, стрелка и всё, что сейчас включено. Панель сужается ровно на
// спрятанные кнопки, поэтому остальное не сдвигается. Стрелка стоит у того края, за который держится панель, —
// так она остаётся под курсором, когда ширина меняется.
function renderCollapsed(collapsed, t) {
  let hidden = 0;
  for (const tool of document.querySelectorAll("#tools .tool")) {
    const active = ["keep", "on", "rec", "busy", "attention"].some((name) => tool.classList.contains(name));
    tool.classList.toggle("folded", collapsed && !active);
    if (collapsed && !active && !tool.hidden) hidden += 1;
  }
  document.documentElement.style.setProperty("--folded", hidden);
  document.body.classList.toggle("collapsed", collapsed);
  document.body.classList.toggle("arrow-first", !String(state.place?.position || "").endsWith("right"));
  $("collapse").title = (collapsed ? t.expand : t.collapse) || "";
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

// Список под тегом — внутри панели: окно растёт вниз, ширина та же, фокус у Teams не отнимается
function renderPicker() {
  const items = pickerKind ? (state.menus || {})[pickerKind] || [] : [];
  $("picker").hidden = !items.length;
  $("picker").replaceChildren(...items.map((item) => {
    const row = document.createElement("button");
    row.className = "pick" + (item.checked ? " checked" : "");
    if (pickerKind === "provider") row.dataset.provider = item.value;
    row.disabled = item.enabled === false;
    row.textContent = item.label;
    row.addEventListener("click", () => {
      send({ action: "pick", kind: pickerKind, value: item.value });
      togglePicker("");
    });
    return row;
  }));
}

function togglePicker(kind) {
  pickerKind = kind === pickerKind ? "" : kind;
  clearTimeout(pickerTimer);
  if (pickerKind) pickerTimer = setTimeout(() => togglePicker(""), PICKER_IDLE_MS);
  render();
}
$("picker").addEventListener("mousemove", () => {
  clearTimeout(pickerTimer);
  pickerTimer = setTimeout(() => togglePicker(""), PICKER_IDLE_MS);
});

function toggleDrawer(open = !drawerOpen) {
  drawerOpen = open;
  $("drawer").hidden = !open;
  if (open) $("drawer").scrollTop = $("drawer").scrollHeight;
  render();
}

document.addEventListener("click", (event) => {
  const tag = event.target.closest("[data-menu]");
  if (tag) {
    window.Ask.dismiss(); // открыт один список
    togglePicker(tag.dataset.menu);
    return;
  }
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const action = button.dataset.action;
  if (action === "transcript") toggleDrawer();
  else if (action === "chat" && window.Question.isOpen()) window.Question.close();
  else send(action);
});

window.overlay.onMessage((message) => {
  if (message.type === "state") {
    state = message.state;
    render();
  } else if (message.type === "transcript") {
    addPhrase(message.text, message.time);
  } else if (message.type === "ask") {
    if (message.action === "close") window.Ask.close();
    else {
      if (pickerKind) togglePicker("");
      window.Question.close();
      window.Ask.open(message, render);
    }
  } else if (message.type === "question") {
    window.Ask.dismiss();
    if (message.action === "close") window.Question.close();
    else {
      window.Question.open(message, render);
      render();
    }
  }
});

// Высота окна — по содержимому (ширина постоянная): Electron держит окно у выбранного края экрана
new ResizeObserver(() => {
  const r = $("root").getBoundingClientRect();
  window.overlay.send("status-height", { width: Math.ceil(r.width), height: Math.ceil(r.height) });
}).observe($("root"));

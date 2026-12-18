// Страница окна выбора предмета: предложенный предмет — крупной кнопкой (с отсчётом, если он выберется сам), ниже
// остальные и «без предмета».
"use strict";

const $ = (id) => document.getElementById(id);
const send = (action) => window.overlay.send("subject-action", action);
let timer = 0;

function row(item, cls = "") {
  const button = document.createElement("button");
  button.className = "item " + cls;
  const name = Object.assign(document.createElement("span"), { className: "name", textContent: item.label });
  button.append(name);
  if (item.group) button.append(Object.assign(document.createElement("span"), { className: "group", textContent: item.group }));
  button.addEventListener("click", () => send({ action: "pick", value: item.value }));
  return button;
}

function stopCountdown() {
  clearInterval(timer);
  for (const animation of $("bar").getAnimations()) animation.cancel();
}

function countdown(until, text) {
  stopCountdown();
  const left = until - Date.now();
  $("countdown").hidden = $("bar").hidden = left <= 0;
  if (left <= 0) return;
  const tick = () => {
    $("countdown").textContent = text.replace("{seconds}", Math.max(0, Math.ceil((until - Date.now()) / 1000)));
  };
  tick();
  timer = setInterval(tick, 250);
  $("bar").animate([{ transform: "scaleX(1)" }, { transform: "scaleX(0)" }], { duration: left, fill: "forwards" });
}

$("later").addEventListener("click", () => send({ action: "dismiss" }));

window.overlay.onMessage((message) => {
  if (message.action !== "open") {
    stopCountdown();
    return;
  }
  const t = message.strings;
  if (message.style) document.documentElement.style.setProperty("--fs", `${message.style.font_size}pt`);
  $("title").textContent = t.title;
  $("recording").textContent = t.recording;
  $("later").title = t.later;
  $("later").setAttribute("aria-label", t.later);
  const suggested = message.items.find((item) => item.value === message.suggested);
  $("suggested").hidden = !suggested;
  $("suggested-name").textContent = suggested ? suggested.label : "";
  $("reason").textContent = message.reason;
  $("suggested").onclick = () => send({ action: "pick", value: suggested.value });
  countdown(suggested ? message.until : 0, t.accept_in);
  const others = message.items.filter((item) => item !== suggested);
  $("others").hidden = !suggested || !others.length;
  $("others").textContent = t.others;
  $("items").replaceChildren(...others.map((item) => row(item)), row({ value: "", label: t.none }, "none"));
  $("items").scrollTop = 0;
  reportHeight();
});

// Высота — по содержимому, но список не длиннее, чем помещается: дальше он прокручивается
const reportHeight = () => window.overlay.send("subject-height", $("root").getBoundingClientRect().height);
new ResizeObserver(reportHeight).observe($("root"));

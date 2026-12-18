// Страница карточки: заголовок, пояснение, при желании — список (предметы) и кнопки.
"use strict";

const $ = (id) => document.getElementById(id);
const send = (value) => window.overlay.send("card-action", value);

function make(tag, className, text) {
  return Object.assign(document.createElement(tag), { className, textContent: text });
}

function item(entry) {
  const button = make("button", "item" + (entry.suggested ? " suggested" : ""), "");
  button.append(make("span", "name", entry.label));
  if (entry.note) button.append(make("span", "note", entry.note));
  button.addEventListener("click", () => send(entry.value));
  return button;
}

$("close").addEventListener("click", () => send(null));

window.overlay.onMessage((message) => {
  if (message.action !== "open") return;
  if (message.style) document.documentElement.style.setProperty("--fs", `${message.style.font_size}pt`);
  $("title").textContent = message.title;
  $("text").textContent = message.text;
  $("text").hidden = !message.text;
  $("close").title = message.close;
  $("close").setAttribute("aria-label", message.close);
  const items = message.items || [];
  $("items").hidden = !items.length;
  $("items").classList.toggle("single", items.length < 4);
  $("items").replaceChildren(...items.map(item));
  $("items").scrollTop = 0;
  $("actions").replaceChildren(...message.buttons.map((entry) => {
    const button = make("button", entry.primary ? "primary" : "", entry.label);
    button.addEventListener("click", () => send(entry.value));
    return button;
  }));
  reportHeight();
});

const reportHeight = () => window.overlay.send("card-height", $("root").getBoundingClientRect().height);
new ResizeObserver(reportHeight).observe($("root"));

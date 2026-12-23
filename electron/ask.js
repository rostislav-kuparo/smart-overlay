// «Спросить сейчас» — список последних предложений под панелью: нажали на предложение — программа отвечает на него.
// Список не обновляется, пока открыт: иначе строка уехала бы из-под курсора. Фокус окно не забирает.
"use strict";

window.Ask = (() => {
  const $ = (id) => document.getElementById(id);
  const IDLE_MS = 20000; // сам закрывается, если ничего не выбрали и мышь не двигалась
  let timer = 0;
  let onChange = () => {};

  const send = (payload) => window.overlay.send("status-action", payload);

  function wait() {
    clearTimeout(timer);
    timer = setTimeout(dismiss, IDLE_MS);
  }

  function hide() {
    clearTimeout(timer);
    if ($("ask-list").hidden) return false;
    $("ask-list").hidden = true;
    onChange();
    return true;
  }

  // Закрыли сами, без команды программы — она должна об этом знать
  function dismiss() {
    if (hide()) send({ action: "ask_closed" });
  }

  function pick(value) {
    if (hide()) send({ action: "ask_pick", value });
  }

  function row(item, index, strings) {
    const button = document.createElement("button");
    button.className = "sentence" + (item.question ? " likely" : "") + (item.answered ? " answered" : "");
    const time = Object.assign(document.createElement("time"), { textContent: item.time });
    const text = Object.assign(document.createElement("span"), { className: "text", textContent: item.text });
    button.append(time, text);
    button.title = item.answered ? strings.answered || "" : "";
    button.addEventListener("click", () => pick(String(index)));
    return button;
  }

  function open(message, changed) {
    onChange = changed || (() => {});
    const strings = message.strings || {};
    const items = message.items || [];
    $("ask-title").textContent = strings.title || "";
    $("ask-last").textContent = strings.last || "";
    $("ask-empty").textContent = strings.empty || "";
    $("ask-empty").hidden = items.length > 0;
    $("ask-items").replaceChildren(...items.map((item, index) => row(item, index, strings)));
    $("ask-list").hidden = false;
    $("ask-list").scrollTop = 0;
    wait();
    onChange();
  }

  $("ask-last").addEventListener("click", () => pick(""));
  $("ask-list").addEventListener("mousemove", wait);
  $("ask-list").addEventListener("wheel", wait, { passive: true });

  return { open, close: hide, dismiss, isOpen: () => !$("ask-list").hidden };
})();

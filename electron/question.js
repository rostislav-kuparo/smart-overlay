// «Спросить текстом» — выдвижной блок под панелью инструментов: поле вопроса и банк ответов активного пресета.
// Enter — спросить, Shift+Enter — новая строка, ↑/↓ — выбрать вопрос из банка, Esc — закрыть.
"use strict";

window.Question = (() => {
  const $ = (id) => document.getElementById(id);
  const input = $("input");
  let questions = []; // [{number, question}]
  let shown = [];
  let picked = -1; // индекс в shown, выбранный стрелками
  const asked = []; // набранное за сеанс: ↑ в пустом поле возвращает прошлый вопрос
  let recall = -1;
  let onClose = () => {};

  const send = (payload) => window.overlay.send("status-action", payload);
  const words = (text) => text.toLowerCase().split(/[^\p{L}\p{N}]+/u).filter((w) => w.length > 1);
  const bareNumber = (text) => (/^\s*№?\s*(\d{1,4})\s*$/.exec(text) || [])[1];

  function ask(text) {
    text = text.trim();
    if (!text) return;
    if (asked[asked.length - 1] !== text) asked.push(text);
    recall = -1;
    input.value = "";
    update();
    send({ action: "chat_ask", text: text.slice(0, 4000) });
    close();
  }

  function highlight(text, needles) {
    const span = document.createElement("span");
    span.className = "q";
    if (!needles.length) {
      span.textContent = text;
      return span;
    }
    const pattern = new RegExp(`(${needles.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "giu");
    text.split(pattern).forEach((part, index) => {
      if (index % 2) span.append(Object.assign(document.createElement("mark"), { textContent: part }));
      else if (part) span.append(part);
    });
    return span;
  }

  function update() {
    const text = input.value;
    $("send").disabled = !text.trim();
    input.style.height = "auto";
    input.style.height = `${input.scrollHeight}px`;

    const number = bareNumber(text);
    const needles = number ? [] : words(text);
    shown = number ? questions : questions.filter((q) => needles.every((n) => q.question.toLowerCase().includes(n)));
    picked = number ? shown.findIndex((q) => String(q.number) === number) : Math.min(picked, shown.length - 1);
    if (!number && !needles.length) picked = -1;

    $("bank").hidden = !questions.length;
    $("nothing").hidden = shown.length > 0;
    $("items").replaceChildren(...shown.map((q, index) => {
      const row = document.createElement("button");
      row.className = "item" + (index === picked ? " picked" : "");
      row.append(Object.assign(document.createElement("span"), { className: "num", textContent: q.number }));
      row.append(highlight(q.question, needles));
      row.addEventListener("click", () => ask(String(q.number)));
      return row;
    }));
    $("items").children[picked]?.scrollIntoView({ block: "nearest" });
  }

  function move(step) {
    if (!shown.length) return;
    picked = picked < 0 ? (step > 0 ? 0 : shown.length - 1) : (picked + step + shown.length) % shown.length;
    [...$("items").children].forEach((row, index) => row.classList.toggle("picked", index === picked));
    $("items").children[picked].scrollIntoView({ block: "nearest" });
  }

  function close() {
    if ($("question").hidden) return;
    $("question").hidden = true;
    send({ action: "chat_closed" }); // окно панели снова не забирает фокус
    onClose();
  }

  input.addEventListener("input", () => { recall = -1; update(); });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      // выбранный стрелками вопрос банка — по номеру; иначе — как набрано (номер и текст разберёт программа)
      const choice = picked >= 0 && !bareNumber(input.value) ? shown[picked] : null;
      ask(choice ? String(choice.number) : input.value);
    } else if (event.key === "Escape") {
      close();
    } else if (event.key === "ArrowUp" && !input.value && asked.length && recall < 0 && picked < 0) {
      event.preventDefault();
      recall = asked.length - 1;
      input.value = asked[recall];
      update();
    } else if ((event.key === "ArrowDown" || event.key === "ArrowUp") && shown.length && !input.value.includes("\n")) {
      event.preventDefault();
      move(event.key === "ArrowDown" ? 1 : -1);
    }
  });
  $("send").addEventListener("click", () => ask(input.value));

  function open(message, closed) {
    onClose = closed || (() => {});
    const t = message.strings || {};
    $("send").title = t.send || "";
    input.placeholder = message.questions?.length ? t.placeholder_bank || t.placeholder : t.placeholder || "";
    $("question-hint").textContent = (message.questions?.length ? t.hint : t.hint_plain || t.hint) || "";
    $("bank-title").textContent = t.bank || "";
    $("nothing").textContent = t.nothing || "";
    questions = message.questions || [];
    picked = -1;
    input.value = message.text || "";
    $("question").hidden = false;
    update();
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  return { open, close, isOpen: () => !$("question").hidden };
})();

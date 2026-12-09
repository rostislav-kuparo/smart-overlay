"use strict";
// Метки на стекле. Координаты — физические пиксели рабочего стола; переводим в пиксели окна этого монитора.

const marksEl = document.getElementById("marks");
const statusEl = document.getElementById("status");
let hideTimer = 0;

function setStatus(status) {
  clearTimeout(hideTimer);
  if (!status || !status.text) {
    statusEl.classList.add("hidden");
    return;
  }
  statusEl.dataset.kind = status.kind || "idle";
  statusEl.querySelector("span").textContent = status.text;
  statusEl.classList.remove("hidden");
  if (status.hideAfter) hideTimer = setTimeout(() => statusEl.classList.add("hidden"), status.hideAfter);
}

function drawMarks(message) {
  const { monitor, scale } = message;
  const local = ([x, y]) => [(x - monitor.left) / scale, (y - monitor.top) / scale];
  marksEl.replaceChildren();
  message.marks.forEach((mark, index) => {
    const [dx, dy] = local(mark.dot);
    const [tx] = local(mark.text_at);
    const lineHeight = (mark.box[3] - mark.box[1]) / scale;
    const fontPx = Math.min(27, Math.max(13, lineHeight * 0.82));
    const el = document.createElement("div");
    el.className = "mark";
    el.style.setProperty("--fill", mark.color);
    el.style.setProperty("--outline", mark.outline);
    el.style.setProperty("--stroke", `${Math.min(3, Math.max(2, fontPx * 0.16))}px`);
    el.style.animationDelay = `${Math.min(index * 35, 400)}ms`;
    el.style.transformOrigin = `${dx}px ${dy}px`;
    const dot = document.createElement("div");
    dot.className = "dot";
    dot.style.left = `${dx}px`;
    dot.style.top = `${dy}px`;
    const answer = document.createElement("div");
    answer.className = "answer";
    answer.textContent = mark.answer;
    answer.style.fontSize = `${fontPx}px`;
    answer.style.top = `${dy}px`;
    answer.style.left = `${tx}px`;
    el.append(dot, answer);
    marksEl.append(el);
    // Не влезает справа — пишем слева от точки
    const width = answer.getBoundingClientRect().width;
    if (tx + width > window.innerWidth) answer.style.left = `${dx - 9 - width}px`;
  });
}

window.overlay.onMessage((message) => {
  document.body.classList.remove("leaving");
  switch (message.action) {
    case "scanning":
      marksEl.replaceChildren();
      setStatus(message.status);
      break;
    case "marks":
      drawMarks(message);
      setStatus(message.status);
      break;
    case "error":
      marksEl.replaceChildren();
      setStatus(message.status);
      break;
    case "clear":
      document.body.classList.add("leaving");
      setTimeout(() => { marksEl.replaceChildren(); setStatus(null); }, 150);
      break;
  }
});

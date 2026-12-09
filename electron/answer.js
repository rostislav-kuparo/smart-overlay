// Окно одного ответа: текст приходит кусками, уже готовые абзацы не перерисовываются —
// перерисовывается только последний, ещё дописывающийся. Поэтому окно не мерцает и не дёргает прокрутку.

"use strict";

const md = window.markdownit({ html: false, linkify: true, breaks: true });

const $ = (id) => document.getElementById(id);
const els = {
  question: $("question"), meta: $("meta"), stable: $("stable"), tail: $("tail"), error: $("error"),
  stop: $("stop"), copy: $("copy"), close: $("close"), reask: $("reask"),
};

const ZOOM_LIMITS = [-4, 10];

const answer = {
  text: "",
  stableUpto: 0, // текст до этого места уже нарисован в #stable и больше не меняется
  tailSource: null,
  strings: {},
  meta: "",
  opened: performance.now(),
  first: null, // через сколько секунд пришли первые слова
  done: false,
  stopped: false,
  usage: "",
  fontSize: 11,
  zoom: 0,
  timer: null,
  frame: 0,
};

const format = (template, values) =>
  String(template || "").replace(/\{(\w+)\}/g, (_, key) => (key in values ? values[key] : `{${key}}`));

// ---------- формулы ----------
// То же правило, что в smart_overlay/math_render.py: код и \$ пропускаем, $…$ — как в pandoc
// (сразу после открывающего и перед закрывающим долларом нет пробела, за закрывающим нет цифры).
const MATH = new RegExp(
  [
    String.raw`(?:^[ \t]*\x60\x60\x60[\s\S]*?(?:^[ \t]*\x60\x60\x60|(?![\s\S])))`,
    String.raw`\x60[^\x60\n]*\x60`,
    String.raw`\\\$`,
    String.raw`\$\$(?<dollars>[\s\S]+?)\$\$`,
    String.raw`\\\[(?<brackets>[\s\S]+?)\\\]`,
    String.raw`\\\((?<parens>[\s\S]+?)\\\)`,
    String.raw`(?<![\\\p{L}\p{N}_$])\$(?<inline>[^\s$](?:[^$\n]*?[^\s\\$])?)\$(?!\d)`,
  ].join("|"),
  "gmu",
);

function renderMarkdown(source) {
  const formulas = [];
  const protectedText = source.replace(MATH, (match, ...rest) => {
    const groups = rest[rest.length - 1];
    const display = groups.dollars ?? groups.brackets;
    const latex = (display ?? groups.parens ?? groups.inline)?.trim();
    if (!latex) return match;
    formulas.push({ latex, display: display !== undefined, source: match });
    return `MATHSLOT${formulas.length - 1}X`;
  });
  const formula = (index) => {
    const f = formulas[Number(index)];
    try {
      return window.katex.renderToString(f.latex, {
        displayMode: f.display, throwOnError: false, output: "htmlAndMathml", strict: "ignore",
      });
    } catch {
      return md.utils.escapeHtml(f.source);
    }
  };
  // Формула одна в абзаце — самостоятельный блок; внутри текста — строчная
  return md.render(protectedText)
    .replace(/<p>MATHSLOT(\d+)X<\/p>/g, (_, index) => formula(index))
    .replace(/MATHSLOT(\d+)X/g, (_, index) => formula(index));
}

// ---------- вывод текста по мере поступления ----------

// Ищет последнее место, где текст можно «зафиксировать»: пустая строка вне блока кода и вне $$…$$.
function stableBoundary(text, from) {
  let boundary = from;
  let fence = null;
  let math = false;
  let index = from;
  while (index < text.length) {
    const end = text.indexOf("\n", index);
    if (end < 0) break; // последняя строка ещё дописывается
    const line = text.slice(index, end);
    const trimmed = line.trim();
    if (fence) {
      if (trimmed.startsWith(fence)) fence = null;
    } else if (/^(```|~~~)/.test(trimmed)) {
      fence = trimmed.slice(0, 3);
    } else {
      const dollars = (line.match(/\$\$/g) || []).length;
      if (dollars % 2 === 1) math = !math;
      if (/^\\\[/.test(trimmed) && !/\\\]/.test(trimmed)) math = true;
      if (/\\\]\s*$/.test(trimmed) && !/^\\\[/.test(trimmed)) math = false;
      if (!trimmed && !math) boundary = end + 1;
    }
    index = end + 1;
  }
  return boundary;
}

function render() {
  answer.frame = 0;
  const boundary = stableBoundary(answer.text, answer.stableUpto);
  if (boundary > answer.stableUpto) {
    const block = document.createElement("div");
    block.className = "block fresh";
    block.innerHTML = renderMarkdown(answer.text.slice(answer.stableUpto, boundary));
    els.stable.appendChild(block);
    answer.stableUpto = boundary;
  }
  const tail = answer.text.slice(answer.stableUpto);
  if (tail !== answer.tailSource) {
    answer.tailSource = tail;
    els.tail.innerHTML = tail.trim() ? renderMarkdown(tail) : "";
  }
}

function scheduleRender() {
  if (!answer.frame) answer.frame = requestAnimationFrame(render);
}

// ---------- строка со временем ----------

function updateMeta() {
  const parts = [answer.meta];
  const elapsed = (performance.now() - answer.opened) / 1000;
  const s = answer.strings;
  if (answer.stopped) parts.push(s.stopped);
  else if (answer.first === null) {
    if (!answer.done) parts.push(format(s.waiting, { seconds: elapsed.toFixed(1) }));
  } else if (answer.done) {
    parts.push(format(s.timing_done, { first: answer.first.toFixed(1), total: elapsed.toFixed(1) }));
    if (answer.usage) parts.push(answer.usage);
  } else {
    parts.push(format(s.timing_first, { first: answer.first.toFixed(1) }));
  }
  els.meta.textContent = parts.filter(Boolean).join(" · ");
}

// ---------- команды от программы ----------

function open(message) {
  if (message.sentAt) answer.opened -= Math.max(0, Date.now() - message.sentAt); // секундомер — с момента вопроса
  answer.strings = message.strings || {};
  answer.meta = message.meta || "";
  els.question.textContent = message.question || "";
  document.title = "Smart Overlay — " + (message.question || "").slice(0, 60);
  const s = answer.strings;
  els.stop.title = s.stop || "";
  els.copy.title = s.copy || "";
  els.close.title = s.close || "";
  if (message.reask) {
    els.reask.textContent = "↻ " + message.reask;
    els.reask.title = s.reask || "";
    answer.canReask = true;
  }
  els.stop.hidden = false;
  applyStyle(message.style);
  updateMeta();
  answer.timer = setInterval(updateMeta, 100);
}

function append(text) {
  if (answer.stopped || answer.done) return;
  if (!answer.text) {
    answer.first = (performance.now() - answer.opened) / 1000;
    clearInterval(answer.timer);
    document.body.classList.add("has-text");
    els.copy.hidden = false;
    updateMeta();
  }
  answer.text += text;
  scheduleRender();
}

function finish(usage) {
  if (answer.done) return;
  answer.done = true;
  answer.usage = usage || "";
  clearInterval(answer.timer);
  if (answer.frame) cancelAnimationFrame(answer.frame);
  render();
  document.body.classList.add("done");
  els.stop.hidden = true;
  els.reask.hidden = !answer.canReask || answer.stopped;
  updateMeta();
}

function fail(error) {
  if (answer.stopped) return;
  finish("");
  els.error.textContent = error;
  els.error.hidden = false;
}

function applyStyle(style) {
  if (!style) return;
  answer.fontSize = style.font_size || answer.fontSize;
  applyZoom();
}

function applyZoom() {
  document.documentElement.style.setProperty("--fs", `${Math.max(6, answer.fontSize + answer.zoom)}pt`);
}

window.overlay.onMessage((message) => {
  switch (message.type) {
    case "open": open(message); break;
    case "append": append(message.text); break;
    case "finish": finish(message.usage); break;
    case "fail": fail(message.error); break;
    case "style": applyStyle(message.style); break;
    case "scroll": window.scrollBy({ top: message.direction * window.innerHeight * 0.8, behavior: "smooth" }); break;
    case "copy": copyAnswer(); break;
  }
});

// ---------- копирование ----------

// Выделенный текст; формулы — их исходником LaTeX, а не набором символов
function selectedText() {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || !els.question.parentNode) return "";
  const holder = document.createElement("div");
  holder.style.cssText = "position:fixed;left:-99999px;top:0;white-space:normal";
  for (let i = 0; i < selection.rangeCount; i++) holder.appendChild(selection.getRangeAt(i).cloneContents());
  for (const katexEl of holder.querySelectorAll(".katex")) {
    const tex = katexEl.querySelector('annotation[encoding="application/x-tex"]');
    const display = katexEl.parentElement?.classList.contains("katex-display");
    const text = tex ? (display ? `$$${tex.textContent}$$` : `$${tex.textContent}$`) : katexEl.querySelector(".katex-html")?.textContent || "";
    katexEl.replaceWith(document.createTextNode(text));
  }
  for (const mathml of holder.querySelectorAll(".katex-mathml")) mathml.remove();
  document.body.appendChild(holder);
  const text = holder.innerText;
  holder.remove();
  return text.trim();
}

function copyAnswer() {
  const text = selectedText() || answer.text;
  if (!text) return;
  window.overlay.action("copy", text);
  els.copy.classList.add("done");
  setTimeout(() => els.copy.classList.remove("done"), 1200);
}

// ---------- кнопки и мышь ----------

els.close.addEventListener("click", () => window.overlay.action("close"));
els.copy.addEventListener("click", copyAnswer);
els.stop.addEventListener("click", () => {
  answer.stopped = true;
  finish("");
  window.overlay.action("stop");
});
els.reask.addEventListener("click", () => window.overlay.action("reask"));

window.addEventListener("contextmenu", (event) => {
  event.preventDefault();
  window.overlay.action("menu", { copyLabel: answer.strings.copy_menu, selectAllLabel: answer.strings.select_all });
});

// Ctrl + колёсико — размер текста ответа
window.addEventListener("wheel", (event) => {
  if (!event.ctrlKey) return;
  event.preventDefault();
  const zoom = Math.min(Math.max(answer.zoom + (event.deltaY < 0 ? 1 : -1), ZOOM_LIMITS[0]), ZOOM_LIMITS[1]);
  if (zoom !== answer.zoom) {
    answer.zoom = zoom;
    applyZoom();
  }
}, { passive: false });

// Высота окна следует за содержимым (до предела, который задаёт программа)
new ResizeObserver(() => {
  window.overlay.contentHeight(document.body.getBoundingClientRect().height);
}).observe(document.body);

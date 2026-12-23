// Окно одного ответа: текст приходит кусками, уже готовые абзацы не перерисовываются —
// перерисовывается только последний, ещё дописывающийся. Поэтому окно не мерцает и не дёргает прокрутку.

"use strict";

const md = window.markdownit({ html: false, linkify: true, breaks: true });

const $ = (id) => document.getElementById(id);
const els = {
  question: $("question"), meta: $("meta"), stable: $("stable"), tail: $("tail"), error: $("error"),
  copy: $("copy"), close: $("close"), reask: $("reask"),
};

const ZOOM_LIMITS = [-4, 10];

const answer = {
  text: "",
  stableUpto: 0, // текст до этого места уже нарисован в #stable и больше не меняется
  tailSource: null,
  stableChars: 0, // сколько символов (textContent) уже в #stable
  renderedChars: 0,
  fades: [],
  strings: {},
  meta: "",
  opened: performance.now(),
  first: null, // через сколько секунд пришли первые слова
  done: false,
  stopped: false,
  usage: "",
  provider: "", // чья модель отвечает: цвет её тега
  restored: false, // окно вернули после закрытия: сколько ждали ответа, уже неважно
  fontSize: 11,
  zoom: 0,
  timer: null,
  frame: 0,
};

const format = (template, values) =>
  String(template || "").replace(/\{(\w+)\}/g, (_, key) => (key in values ? values[key] : `{${key}}`));

// ---------- формулы ----------
// Код и \$ пропускаем, $…$ — как в pandoc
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

// ---------- плавное появление новых слов ----------
// Новый текст проявляется (opacity 0 → 1). Последний абзац перерисовывается целиком, поэтому помним,
// какие символы когда появились, и при каждой перерисовке продолжаем их анимацию с того же места.

const FADE_MS = 340;

function noteNewText(previous, total) {
  if (total > previous) answer.fades.push({ from: previous, to: total, at: performance.now() });
}

function applyFades(root, base) {
  const now = performance.now();
  answer.fades = answer.fades.filter((f) => now - f.at < FADE_MS);
  if (!answer.fades.length) return;
  const nodes = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(), offset = base; node; node = walker.nextNode()) {
    nodes.push([node, offset]);
    offset += node.data.length;
  }
  for (const [node, start] of nodes) {
    const end = start + node.data.length;
    const fades = answer.fades.filter((f) => f.from < end && f.to > start);
    if (!fades.length) continue;
    const formula = node.parentElement && node.parentElement.closest(".katex-display, .katex");
    if (formula) { // формулу проявляем целиком, внутрь вёрстки KaTeX не вмешиваемся
      if (!formula.classList.contains("fade")) fadeElement(formula, fades[0].at, now);
      continue;
    }
    const fragment = document.createDocumentFragment();
    let cursor = 0;
    for (const f of fades) {
      const a = Math.max(f.from, start) - start;
      const b = Math.min(f.to, end) - start;
      if (a > cursor) fragment.appendChild(document.createTextNode(node.data.slice(cursor, a)));
      const span = document.createElement("span");
      span.textContent = node.data.slice(Math.max(a, cursor), b);
      fadeElement(span, f.at, now);
      fragment.appendChild(span);
      cursor = Math.max(cursor, b);
    }
    if (cursor < node.data.length) fragment.appendChild(document.createTextNode(node.data.slice(cursor)));
    node.replaceWith(fragment);
  }
}

function fadeElement(element, at, now) {
  element.classList.add("fade");
  element.style.animationDelay = `${-(now - at)}ms`;
}

function render() {
  answer.frame = 0;
  const before = answer.renderedChars;
  const boundary = stableBoundary(answer.text, answer.stableUpto);
  let block = null;
  const stableBase = answer.stableChars;
  if (boundary > answer.stableUpto) {
    block = document.createElement("div");
    block.className = "block";
    block.innerHTML = renderMarkdown(answer.text.slice(answer.stableUpto, boundary));
    els.stable.appendChild(block);
    answer.stableUpto = boundary;
    answer.stableChars += block.textContent.length;
  }
  const tail = answer.text.slice(answer.stableUpto);
  if (tail !== answer.tailSource || block) {
    answer.tailSource = tail;
    els.tail.innerHTML = tail.trim() ? renderMarkdown(tail) : "";
  }
  answer.renderedChars = answer.stableChars + els.tail.textContent.length;
  noteNewText(before, answer.renderedChars);
  if (block) applyFades(block, stableBase);
  applyFades(els.tail, answer.stableChars);
}

function scheduleRender() {
  if (!answer.frame) answer.frame = requestAnimationFrame(render);
}

// ---------- строка со временем ----------

function updateMeta() {
  const parts = [];
  const elapsed = (performance.now() - answer.opened) / 1000;
  const s = answer.strings;
  if (answer.stopped) parts.push(s.stopped);
  else if (answer.restored) {
    if (answer.usage) parts.push(answer.usage);
  }
  else if (answer.first === null) {
    if (!answer.done) parts.push(format(s.waiting, { seconds: elapsed.toFixed(1) }));
  } else if (answer.done) {
    parts.push(format(s.timing_done, { first: answer.first.toFixed(1), total: elapsed.toFixed(1) }));
    if (answer.usage) parts.push(answer.usage);
  } else {
    parts.push(format(s.timing_first, { first: answer.first.toFixed(1) }));
  }
  // Всё тегами: время и расход — нейтральные, пресет и модель — цветные
  const [time, ...names] = answer.meta;
  const tag = (text, kind) => Object.assign(document.createElement("span"), { className: `tag ${kind}`, textContent: text });
  const usage = parts.flatMap((part) => String(part).split(" · ")).filter(Boolean);
  els.meta.replaceChildren(
    ...(time ? [tag(time, "plain")] : []),
    // последним — название модели: Gemini синий, Claude оранжевый
    ...names.map((name, index) => name && tag(name, index === names.length - 1 && answer.provider || "accent")).filter(Boolean),
    ...usage.map((part, index) => tag(part, index === 0 && !answer.done && !answer.stopped ? "live" : "plain")),
  );
}

// ---------- команды от программы ----------

function open(message) {
  if (message.sentAt) answer.opened -= Math.max(0, Date.now() - message.sentAt); // секундомер — с момента вопроса
  answer.strings = message.strings || {};
  answer.provider = ["gemini", "claude"].includes(message.provider) ? message.provider : "";
  answer.restored = Boolean(message.restored);
  document.body.dataset.color = message.color ?? 0;
  answer.meta = Array.isArray(message.meta) ? message.meta : [message.meta || ""];
  if (message.layoutWidth) { // пока окно раскрывается, текст сразу свёрстан по итоговой ширине
    document.body.style.minWidth = `${message.layoutWidth}px`;
    document.documentElement.classList.add("opening");
  }
  els.question.textContent = message.question || "";
  document.title = "Smart Overlay — " + (message.question || "").slice(0, 60);
  const s = answer.strings;
  els.copy.title = s.copy || "";
  els.close.title = s.close || "";
  if (message.reask) {
    els.reask.innerHTML = window.ICONS.reask;
    els.reask.append(message.reask);
    if (message.reaskProvider) els.reask.classList.add(message.reaskProvider);
    els.reask.title = s.reask || "";
    answer.canReask = true;
  }
  applyStyle(message.style);
  updateMeta();
  if (!answer.restored) answer.timer = setInterval(updateMeta, 100);
}

function append(text) {
  if (answer.done) return;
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

function finish(usage, stopped) {
  if (answer.done) return;
  answer.done = true;
  answer.stopped = Boolean(stopped);
  answer.usage = usage || "";
  clearInterval(answer.timer);
  if (answer.frame) cancelAnimationFrame(answer.frame);
  render();
  document.body.classList.add("done");
  els.reask.hidden = !answer.canReask;
  updateMeta();
}

function fail(error) {
  if (answer.done) return;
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
    case "settled":
      document.body.style.minWidth = "";
      document.documentElement.classList.remove("opening");
      break;
    case "append": append(message.text); break;
    case "finish": finish(message.usage, message.stopped); break;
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
  window.overlay.send("answer-action", "copy", text);
  els.copy.classList.add("done");
  setTimeout(() => els.copy.classList.remove("done"), 1200);
}

// ---------- кнопки и мышь ----------

els.close.addEventListener("click", () => window.overlay.send("answer-action", "close"));
els.copy.addEventListener("click", copyAnswer);
els.reask.addEventListener("click", () => window.overlay.send("answer-action", "reask"));

window.addEventListener("contextmenu", (event) => {
  event.preventDefault();
  window.overlay.send("answer-action", "menu", { copyLabel: answer.strings.copy_menu, selectAllLabel: answer.strings.select_all });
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
// (без пустого места над тегами, которое появляется, когда окно выше ответа)
const spacer = $("spacer");
new ResizeObserver(() => {
  const height = document.body.getBoundingClientRect().height - spacer.getBoundingClientRect().height;
  window.overlay.send("content-height", height);
}).observe(document.body);

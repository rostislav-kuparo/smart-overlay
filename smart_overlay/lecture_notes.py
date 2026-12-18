"""Конспект из записи урока (журнал events.jsonl из lecture.py): каждый слайд — раздел, под ним текст, сказанный,
пока этот слайд был на экране. Важное выделено, в конце — выжимка ИИ (по желанию).

На выходе в папке урока: transcript.txt (полный текст с метками времени), конспект.md и конспект.html
(картинки лежат рядом, в папке slides).
"""

import copy
import html
import logging
import re
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from . import hallucinations
from .lecture import mark_recovered, read_events
from .usage import Usage

log = logging.getLogger(__name__)

PARAGRAPH_GAP_S = 6.0  # пауза в речи длиннее — новый абзац
HTML_NAME = "конспект.html"
MD_NAME = "конспект.md"
TXT_NAME = "transcript.txt"
SUMMARY_NAME = "summary.md"

SUMMARY_PROMPT = """\
Тебе дают автоматическую расшифровку урока или лекции (распознана по звуку и может содержать ошибки — \
учитывай похожие по звучанию слова). Расшифровка разбита по слайдам, которые показывали на экране; \
строки с «(!)» преподаватель отметил как важные, строки с «★» отметил сам слушатель.

Напиши краткую выжимку для конспекта, в Markdown:
## Коротко
3–7 пунктов: о чём урок и главные мысли.
## По темам
Для каждой смысловой части — заголовок «### …» и 2–5 пунктов с ключевыми определениями, фактами, формулами, \
примерами. Указывай номер слайда в скобках, например «(слайд 4)», если он понятен.
## Важно запомнить
Что преподаватель просил записать, запомнить, что будет на экзамене или контрольной, домашнее задание, сроки. \
Если такого не было — пропусти раздел.

Правила: только то, что действительно прозвучало — ничего не додумывай. Исправляй очевидные ошибки распознавания. \
Без вступлений и заключений. Пиши на языке лекции, если ниже не сказано иначе.
"""


@dataclass
class Phrase:
    t: float
    end: float
    text: str
    key: str = ""
    speaker: str = ""


@dataclass
class Mark:
    t: float
    file: str = ""


@dataclass
class Section:
    t: float
    file: str = ""  # слайд; пусто — речь до первого слайда
    number: int = 0
    items: list = field(default_factory=list)  # Phrase и Mark по времени


@dataclass
class Lecture:
    folder: Path
    title: str = ""
    wall: str = ""
    duration: float = 0.0
    recording_id: str = ""  # у журналов до schema 2 — пусто, как и предмет
    preset_id: str = ""  # последний выбранный предмет
    subject: str = ""
    stopped: str = ""  # почему остановили запись; "" — журнал оборван или старый
    sections: list[Section] = field(default_factory=list)

    @property
    def phrases(self) -> list[Phrase]:
        return [item for s in self.sections for item in s.items if isinstance(item, Phrase)]

    @property
    def slides(self) -> int:
        return sum(1 for s in self.sections if s.file)


def clock(seconds: float) -> str:
    seconds = int(max(0, seconds))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def load(folder: Path) -> Lecture:
    lecture = Lecture(folder)
    slides: list[dict] = []
    phrases: list[Phrase] = []
    marks: list[Mark] = []
    for event in read_events(folder):
        kind = event["type"]
        lecture.duration = max(lecture.duration, float(event.get("end", event.get("t", 0))))
        if kind == "start":
            lecture.title, lecture.wall = event.get("title", ""), event.get("wall", "")
            lecture.recording_id = event.get("recording_id", "")
        elif kind == "subject":
            lecture.preset_id, lecture.subject = event.get("preset_id") or "", event.get("name") or ""
        elif kind == "stop":
            lecture.stopped = event.get("reason", "")
        elif kind == "slide":
            slides.append(event)
        elif kind == "phrase":
            # Журналы, записанные до фильтра в распознавании, тоже чистим от выдумок Whisper
            if text := hallucinations.clean(event.get("text", "")):
                phrases.append(Phrase(event["t"], event.get("end", event["t"]), text, event.get("key", ""),
                                      event.get("speaker", "")))
        elif kind == "mark":
            marks.append(Mark(event["t"], event.get("file", "")))

    sections = [Section(s["t"], s["file"], n) for n, s in enumerate(sorted(slides, key=lambda s: s["t"]), start=1)]
    if not sections or sections[0].t > 0:
        sections.insert(0, Section(0.0))
    starts = [s.t for s in sections]

    def section_at(moment: float) -> Section:
        index = max(i for i, start in enumerate(starts) if start <= moment) if moment >= starts[0] else 0
        return sections[index]

    for item in sorted([*phrases, *marks], key=lambda i: i.t):
        section_at(item.t).items.append(item)
    # Пустое «Начало» (до первого слайда ничего не сказали) не нужно
    lecture.sections = [s for s in sections if s.file or s.items]
    return lecture


def _paragraphs(items: list) -> list[list]:
    """Фразы подряд — в абзац; пауза или отметка — новый абзац. Отметка — отдельный «абзац» из неё одной."""
    result: list[list] = []
    current: list[Phrase] = []
    last_end = None
    for item in items:
        if isinstance(item, Mark):
            if current:
                result.append(current)
            result.append([item])
            current, last_end = [], None
            continue
        new_speaker = current and item.speaker != current[-1].speaker
        if current and (new_speaker or last_end is not None and item.t - last_end > PARAGRAPH_GAP_S):
            result.append(current)
            current = []
        current.append(item)
        last_end = item.end
    if current:
        result.append(current)
    return result


def _section_title(section: Section) -> str:
    return f"Слайд {section.number} · {clock(section.t)}" if section.file else f"Начало · {clock(section.t)}"


# ---------- текст ----------

def render_txt(lecture: Lecture) -> str:
    lines = [lecture.title, lecture.wall.replace("T", " "), ""]
    for section in lecture.sections:
        lines.append(f"=== {_section_title(section)} ===")
        for item in section.items:
            if isinstance(item, Mark):
                lines.append(f"[{clock(item.t)}] ★ отметка")
            else:
                who = f"{item.speaker}: " if item.speaker else ""
                lines.append(f"[{clock(item.t)}] {'(!) ' if item.key else ''}{who}{item.text}")
        lines.append("")
    return "\n".join(lines)


def render_context(lecture: Lecture, summary: str = "") -> str:
    """Конспект простым текстом — для файлов пресета: модель на следующих уроках сможет на него опираться."""
    head = f"Конспект урока «{lecture.title}», {lecture.wall.replace('T', ' ')[:16]}"
    parts = [head, ""]
    if summary:
        parts += ["ВЫЖИМКА", summary.strip(), "", "ПОЛНЫЙ ТЕКСТ ПО СЛАЙДАМ"]
    request = summary_request(lecture)
    parts.append(request.partition("\n")[2] if lecture.title else request)  # без строки «Урок: …» — она в заголовке
    return "\n".join(parts).strip() + "\n"


def summary_request(lecture: Lecture) -> str:
    parts = [f"Урок: {lecture.title}"] if lecture.title else []
    for section in lecture.sections:
        parts.append(f"\n[{_section_title(section)}]")
        for item in section.items:
            if isinstance(item, Mark):
                parts.append("★ (слушатель отметил этот момент)")
            else:
                who = f"{item.speaker}: " if item.speaker else ""
                parts.append(f"{'(!) ' if item.key else ''}{who}{item.text}")
    return "\n".join(parts)


# ---------- Markdown ----------

def render_md(lecture: Lecture, summary: str = "") -> str:
    out = [f"# {lecture.title or 'Урок'}", "",
           f"{lecture.wall.replace('T', ' ')} · {clock(lecture.duration)} · слайдов: {lecture.slides}", ""]
    for section in lecture.sections:
        out += [f"## {_section_title(section)}", ""]
        if section.file:
            out += [f"![Слайд {section.number}]({section.file})", ""]
        for paragraph in _paragraphs(section.items):
            if isinstance(paragraph[0], Mark):
                mark = paragraph[0]
                out += [f"> ★ **Отмечено вами · {clock(mark.t)}**", ""]
                if mark.file:
                    out += [f"![Отметка]({mark.file})", ""]
                continue
            who = f"**{paragraph[0].speaker}:** " if paragraph[0].speaker else ""
            text = " ".join(f"=={p.text}==" if p.key else p.text for p in paragraph)
            out += [f"{who}{text}", ""]
    if summary:
        out += ["---", "", "## Выжимка", "", summary.strip(), ""]
    return "\n".join(out)


# ---------- HTML ----------

CSS = """
body { font: 16px/1.6 "Segoe UI", system-ui, sans-serif; color: #1d1d1f; background: #f5f5f7; margin: 0; }
main { max-width: 980px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { margin: 0 0 4px; font-size: 28px; }
.meta { color: #6e6e73; margin-bottom: 28px; }
section { background: #fff; border-radius: 14px; padding: 20px 24px; margin: 0 0 20px;
  box-shadow: 0 1px 3px rgba(0,0,0,.08); }
h2 { font-size: 17px; margin: 0 0 12px; color: #6e6e73; font-weight: 600; }
img { display: block; max-width: 100%; border-radius: 8px; border: 1px solid #e5e5ea; margin: 0 0 14px; }
p { margin: 0 0 12px; }
mark { background: #fff1a8; padding: 0 2px; border-radius: 3px; }
.star { border-left: 4px solid #f5b400; background: #fffaf0; padding: 10px 14px; border-radius: 6px; margin: 0 0 12px; }
.star img { margin: 10px 0 0; }
.who { font-weight: 600; }
.t { color: #8e8e93; font-size: 13px; margin-right: 6px; }
.summary h2, .summary h3 { color: #1d1d1f; }
.summary h2 { font-size: 20px; margin-top: 8px; }
.summary h3 { font-size: 16px; margin: 14px 0 6px; }
.summary ul { margin: 0 0 12px; padding-left: 22px; }
@media print { body { background: #fff; } section { box-shadow: none; break-inside: avoid-page; } }
"""


def _inline(text: str) -> str:
    text = html.escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", text)


def markdown_to_html(text: str) -> str:
    """Небольшой Markdown модели (заголовки, списки, жирный) → HTML. Остальное — абзацами."""
    out: list[str] = []
    in_list = False
    for raw in text.splitlines():
        line = raw.strip()
        bullet = re.match(r"^([-*•]|\d+[.)])\s+(.*)", line)
        if in_list and not bullet:
            out.append("</ul>")
            in_list = False
        if not line:
            continue
        if heading := re.match(r"^(#{1,6})\s+(.*)", line):
            level = min(len(heading.group(1)) + 1, 4)  # «#» модели — это уже h2 внутри конспекта
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
        elif bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(bullet.group(2))}</li>")
        else:
            out.append(f"<p>{_inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def render_html(lecture: Lecture, summary: str = "") -> str:
    esc = html.escape
    title = lecture.title or "Урок"
    body = [f"<h1>{esc(title)}</h1>",
            f'<div class="meta">{esc(lecture.wall.replace("T", " "))} · {clock(lecture.duration)} · '
            f"слайдов: {lecture.slides}</div>"]
    for section in lecture.sections:
        body.append(f"<section><h2>{esc(_section_title(section))}</h2>")
        if section.file:
            body.append(f'<img src="{esc(section.file)}" alt="Слайд {section.number}" loading="lazy">')
        for paragraph in _paragraphs(section.items):
            if isinstance(paragraph[0], Mark):
                mark = paragraph[0]
                image = f'<img src="{esc(mark.file)}" alt="Отметка" loading="lazy">' if mark.file else ""
                body.append(f'<div class="star">★ <b>Отмечено вами</b> · {clock(mark.t)}{image}</div>')
                continue
            who = f'<span class="who">{esc(paragraph[0].speaker)}:</span> ' if paragraph[0].speaker else ""
            text = " ".join(f"<mark>{esc(p.text)}</mark>" if p.key else esc(p.text) for p in paragraph)
            body.append(f'<p><span class="t">{clock(paragraph[0].t)}</span>{who}{text}</p>')
        body.append("</section>")
    if summary:
        body.append(f'<section class="summary"><h2>Выжимка</h2>{markdown_to_html(summary)}</section>')
    return (f'<!DOCTYPE html>\n<html lang="ru">\n<head>\n<meta charset="utf-8">\n<title>{esc(title)}</title>\n'
            f"<style>{CSS}</style>\n</head>\n<body>\n<main>\n" + "\n".join(body) + "\n</main>\n</body>\n</html>\n")


# ---------- выжимка ИИ ----------

def summarize(cfg: dict, lecture: Lecture, on_usage=None, client_factory=None) -> str:
    """Выжимка выбранной моделью. Файлы контекста пресета не прикладываются — только расшифровка."""
    if not lecture.phrases:
        return ""
    from .llm import make_client

    cfg = copy.deepcopy(cfg)
    cfg["prompts"]["answer"] = SUMMARY_PROMPT
    cfg["files"]["enabled"] = False
    client = (client_factory or make_client)(cfg, None, on_usage)
    parts: list[str] = []
    with closing(client.answer(summary_request(lecture), None)) as stream:
        for chunk in stream:
            if not isinstance(chunk, Usage):
                parts.append(chunk)
    return "".join(parts).strip()


def recover(folder: Path) -> bool:
    """Запись оборвалась (сбой, выключили ПК): собирает конспект и отмечает её законченной. True — конспект собран;
    False — он уже был (его мог поправить пользователь), не трогаем."""
    fresh = not (folder / HTML_NAME).exists()
    if fresh:
        build(folder)
    mark_recovered(folder)  # в конце: если сборка не удалась, попробуем при следующем запуске
    return fresh


def build(folder: Path, summary: str | None = None) -> Path:
    """Пишет transcript.txt, конспект.md и конспект.html. Возвращает путь к HTML.

    Выжимка хранится в summary.md: при пересборке без новой выжимки берётся прежняя.
    """
    summary_path = folder / SUMMARY_NAME
    if summary:
        summary_path.write_text(summary, encoding="utf-8")
    elif summary is None and summary_path.exists():
        summary = summary_path.read_text(encoding="utf-8")
    summary = summary or ""
    lecture = load(folder)
    (folder / TXT_NAME).write_text(render_txt(lecture), encoding="utf-8")
    (folder / MD_NAME).write_text(render_md(lecture, summary), encoding="utf-8")
    path = folder / HTML_NAME
    path.write_text(render_html(lecture, summary), encoding="utf-8")
    return path

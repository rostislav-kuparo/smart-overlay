"""Предметы группы (темы в Telegram) → пресеты. Правила — в docs/bot-contract.md.

Связь держится на subject_id. Контекст, файлы и активный пресет не трогаются никогда, удалённый пользователем предмет
(hidden) не возвращается, архивный только помечается. Пресет, который человек завёл сам, связывается с предметом сразу,
если называется так же; если только похоже — предлагаем, решает он.
"""

import re
from difflib import SequenceMatcher

from .config import new_preset, visible_presets

MIN_PREFIX = 3  # «Укр» — сокращение от «Українська», «У» — нет
SIMILAR = 0.8


def _words(name: str) -> list[str]:
    """Значащие слова названия: без регистра, апострофов и пояснений в скобках («Екологія (лекція)»)."""
    text = re.sub(r"\([^)]*\)", " ", name.casefold())
    return re.findall(r"\w+", re.sub(r"['’ʼ`]", "", text))


def similarity(a: str, b: str) -> float:
    """0…1: насколько похоже, что это один предмет."""
    first, second = _words(a), _words(b)
    if not first or not second:
        return 0.0
    if first == second:
        return 1.0
    if len(first) == len(second) and all(
            x == y or min(len(x), len(y)) >= MIN_PREFIX and (x.startswith(y) or y.startswith(x))
            for x, y in zip(first, second)):
        return 0.9
    ratio = SequenceMatcher(None, " ".join(first), " ".join(second)).ratio()
    return ratio if ratio >= SIMILAR else 0.0


def suggestions(cfg: dict, subjects: list[dict]) -> list[dict]:
    """Предметы без пресета, для которых у человека есть свой похожий пресет: [{subject_id, name, preset_id, preset}]."""
    linked = {p.get("subject_id") for p in cfg["presets"]["items"]}
    free = [p for p in visible_presets(cfg) if not p.get("subject_id")]
    pairs = sorted(((similarity(s["name"], p["name"]), n, m) for n, s in enumerate(subjects) for m, p in enumerate(free)
                    if not s.get("archived") and s["id"] not in linked), key=lambda x: (-x[0], x[1], x[2]))
    found, used = {}, set()
    for score, n, m in pairs:
        if score and n not in found and m not in used:
            found[n] = m
            used.add(m)
    return [{"subject_id": subjects[n]["id"], "name": subjects[n]["name"], "preset_id": free[m]["id"],
             "preset": free[m]["name"]} for n, m in sorted(found.items())]


def _link_same_names(cfg: dict, subjects: list[dict], group: str) -> bool:
    """«Укр Мова» у человека и «Укр мова» в группе — один предмет, спрашивать не о чем. Но если под название подходят
    двое, выбирает человек."""
    changed = False
    free = [p for p in visible_presets(cfg) if not p.get("subject_id")]
    for offer in suggestions(cfg, subjects):
        same = [p for p in free if similarity(offer["name"], p["name"]) == 1.0]
        twins = [s for s in subjects if not s.get("archived") and similarity(offer["name"], s["name"]) == 1.0]
        if len(same) == len(twins) == 1:
            changed = link(cfg, twins[0], same[0]["id"], group) or changed
    return changed


def _free_name(cfg: dict, name: str, group: str, skip: dict | None = None) -> str:
    """Названия видимых пресетов не повторяются — к занятому добавляем группу, потом номер."""
    name = " ".join(name.split())[:60] or "?"
    taken = {p["name"].casefold() for p in visible_presets(cfg) if p is not skip}
    options = [name, f"{name[:40]} ({group[:17]})" if group else name]
    options += [f"{name[:55]} {n}" for n in range(2, 1000)]
    return next(option for option in options if option.casefold() not in taken)


def _create(cfg: dict, subject: dict, group: str) -> None:
    cfg["presets"]["items"].append(new_preset(
        _free_name(cfg, subject["name"], group), subject_id=subject["id"], group_name=group,
        subject_name=subject["name"]))


def apply(cfg: dict, subjects: list[dict], group: str) -> bool:
    """Привести пресеты в соответствие с предметами группы. cfg меняется на месте; True — что-то изменилось."""
    changed = _link_same_names(cfg, subjects, group)
    by_subject = {p["subject_id"]: p for p in cfg["presets"]["items"] if p.get("subject_id")}
    waiting = {s["subject_id"] for s in suggestions(cfg, subjects)}
    for subject in subjects:
        preset = by_subject.get(subject["id"])
        if preset is None:
            if not subject.get("archived") and subject["id"] not in waiting:
                _create(cfg, subject, group)
                changed = True
            continue
        before = dict(preset)
        preset["group_name"] = group
        if subject.get("archived"):
            preset["archived"] = True
        else:
            preset.pop("archived", None)
        # Тему переименовали — переименовываем и пресет, если человек не дал ему своего названия
        old = preset.get("subject_name", "")
        if old and old != subject["name"] and preset["name"] == old and not preset.get("hidden"):
            preset["name"] = _free_name(cfg, subject["name"], group, skip=preset)
        preset["subject_name"] = subject["name"]
        changed = changed or preset != before
    return changed


def link(cfg: dict, subject: dict, preset_id: str, group: str) -> bool:
    """Решение по предложению: связать предмет с этим пресетом, а если preset_id пуст — завести отдельный."""
    if any(p.get("subject_id") == subject["id"] for p in cfg["presets"]["items"]):
        return False
    if not preset_id:
        _create(cfg, subject, group)
        return True
    preset = next((p for p in visible_presets(cfg) if p["id"] == preset_id and not p.get("subject_id")), None)
    if preset is None:
        return False
    preset.update(subject_id=subject["id"], group_name=group, subject_name=subject["name"])
    return True

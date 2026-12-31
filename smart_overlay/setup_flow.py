"""Первый запуск и «Подобрать заново»: ход подбора модели (autosetup.py) и всё, что показывает его страница web/setup.html.

Решения принимаются в потоке GUI: страница присылает действие (web-поток → сигнал), тест идёт в своём потоке. На новом ПК
результат применяется сразу, на уже настроенном — только после «Применить». Пока идёт тест, распознавание остановлено
(hold), потом запускается снова (release). Начатая запись урока важнее: interrupt().
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import replace

from PySide6.QtCore import QObject, Signal, Slot

from . import autosetup, hardware, models
from .autosetup import RECEIVE, SLIDES, SPEECH, Outcome, Rung, SetupFile
from .config import LANGUAGES, ConfigStore
from .hardware import Hardware
from .i18n import INTERFACE_LANGUAGES, get_language, msg, tr, web_messages

log = logging.getLogger(__name__)

FULL, BACKUP = "full", "backup"  # роли на странице: «распознавать речь» бывает полной и запасной
ROLES = (FULL, BACKUP, SLIDES, RECEIVE)
UNLOAD_WAIT_S = 120  # столько ждём, пока прежняя модель освободит видеопамять

CHOOSE, RUNNING, DONE, PROPOSED, FAILED = "choose", "running", "done", "proposed", "failed"


def windows_language() -> str:
    """На каком языке говорить при первом запуске: язык интерфейса Windows, а если он другой — язык региона (английская
    Windows с украинскими датами и числами — обычное дело)."""
    known = {0x22: "uk", 0x19: "ru"}
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        return known.get(kernel32.GetUserDefaultUILanguage() & 0x3FF) or known.get(
            kernel32.GetUserDefaultLCID() & 0x3FF, "en")
    except (AttributeError, OSError):
        return "uk"


def number(value: float) -> str:
    text = f"{value:.1f}".removesuffix(".0")
    return text if get_language() == "en" else text.replace(".", ",")


def size(mb: float) -> str:
    return msg("setup.gb", n=number(mb / 1000)) if mb >= 1000 else msg("setup.mb", n=round(mb))


def rung_name(rung: Rung) -> str:
    if rung.model == models.TINY:
        return f"TinyASR · {msg('setup.on_cpu')}"
    where = msg("setup.on_gpu") if rung.device == "cuda" else msg("setup.on_cpu")
    return f"{rung.model} · {where} · {rung.compute_type}"


class SetupFlow(QObject):
    _asked = Signal(str, object)  # действие страницы — в поток GUI
    _fitted = Signal(object, object)  # (поток теста, итог)

    def __init__(self, store: ConfigStore, setup: SetupFile, *, recording: Callable[[], bool], hold: Callable,
                 release: Callable, apply: Callable[[dict, dict], None], used_vram: Callable[[], int] = lambda: 0,
                 detect: Callable[[], Hardware] = hardware.detect, make=autosetup.make_transcriber):
        super().__init__()
        self._store, self.setup = store, setup
        self._recording, self._hold, self._release, self._apply_config = recording, hold, release, apply
        self._used_vram, self._detect, self._make = used_vram, detect, make
        self._hw: Hardware | None = None
        self._hw_lock = threading.Lock()
        self.phase = CHOOSE
        self._choice = ""
        self._speech = ""
        self._progress: dict = {}
        self._outcome: Outcome | None = None
        self._proposal: tuple[Rung | None, autosetup.Speed | None] = (None, None)  # None — только слайды
        self._skipped = False
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._asked.connect(self._act)
        self._fitted.connect(self._on_fitted)

    @property
    def fresh(self) -> bool:
        return self.setup.state == "new"

    def hw(self, again: bool = False) -> Hardware:
        with self._hw_lock:
            if self._hw is None or again:
                self._hw = self._detect()
            return self._hw

    # ---------- действия ----------

    def action(self, name: str, body: dict) -> bool:
        """Со страницы, из web-потока."""
        if name == "opened":  # страницу открыли заново: прошлый итог уже не нужен
            if self.phase in (DONE, FAILED) and not self.fresh:
                self._asked.emit("again", {})
            return True
        if name not in ("start", "skip", "cancel", "apply", "keep", "again", "language"):
            return False
        self._asked.emit(name, body)
        return True

    @Slot(str, object)
    def _act(self, name: str, body: dict) -> None:
        if name == "start":
            self.start(str(body.get("role") or ""), str(body.get("speech") or ""))
        elif name == "skip":
            self.skip(str(body.get("speech") or ""))
        elif name == "cancel":
            self._cancel.set()
        elif name == "apply" and self.phase == PROPOSED and not self._recording():
            self._accept(*self._proposal)
        elif name == "keep" and self.phase == PROPOSED:
            self.setup.update(state="done", hardware=self.hw().fingerprint())
            self.phase = CHOOSE
        elif name == "again" and self.phase != RUNNING:
            self.phase = CHOOSE
            self._skipped = False
            self._hw = None
        elif name == "language" and body.get("value") in dict(INTERFACE_LANGUAGES):
            self._change(lambda cfg: cfg["language"].__setitem__("interface", body["value"]))

    def start(self, choice: str, speech: str = "") -> None:
        if self.phase == RUNNING or choice not in ROLES or self._recording():
            return
        self._skipped = False
        self._choice, self._speech = choice, speech if speech in (*dict(LANGUAGES), "auto") else ""
        self._outcome = None
        if choice in (SLIDES, RECEIVE):
            self._finish_role(choice)
            return
        self.phase = RUNNING
        self._progress = {"step": "prepare", "rung": None, "part": 0.0}
        self._cancel = threading.Event()
        stopped = self._hold()
        self._thread = threading.Thread(
            target=self._run, args=(stopped, self._cancel, self._language()), name="setup", daemon=True)
        self._thread.start()

    def _language(self) -> str:
        return self._speech or self._store.get()["language"]["speech"]

    def _run(self, stopped, cancel: threading.Event, language: str) -> None:
        outcome = Outcome(cancelled=True)
        try:
            if stopped is not None:
                stopped.wait_stopped(UNLOAD_WAIT_S)
            hw = self.hw(again=True)
            rungs = autosetup.ladder(hw, self._choice == BACKUP, self.setup.struggled_on(hw), language)

            def progress(step: str, rung: Rung, part: float) -> None:
                self._progress = {"step": step, "rung": rung, "part": part}

            outcome = autosetup.fit(hw, rungs, language, progress, cancel.is_set, self._make)
        except Exception:
            log.exception("Подбор модели не удался")
            outcome = Outcome()
        self._fitted.emit(threading.current_thread(), outcome)

    @Slot(object, object)
    def _on_fitted(self, thread: threading.Thread, outcome: Outcome) -> None:
        if thread is not self._thread or self.phase != RUNNING:
            return  # подбор прервала запись урока
        self._outcome = outcome
        if outcome.cancelled:
            self.phase = CHOOSE
        elif outcome.offline:
            self.phase = FAILED
        else:
            best = outcome.best
            self._proposal = (best.rung, best.speed) if best else (None, None)
            if self.fresh:
                self._accept(*self._proposal)
            elif self._proposal_is_current():
                self._remember("done", *self._proposal)
                self.phase = DONE
            else:
                self.phase = PROPOSED
        if not self.fresh:  # первый запуск без результата: ждём, что решит человек
            self._release(thread)

    def _proposal_is_current(self) -> bool:
        cfg = self._store.get()
        rung = self._proposal[0]
        if self._speech and self._speech != cfg["language"]["speech"]:
            return False
        return rung == Rung.of(cfg) if rung and cfg["whisper"]["role"] == SPEECH else \
            rung is None and cfg["whisper"]["role"] == SLIDES

    def _accept(self, rung: Rung | None, speed) -> None:
        self._remember("done", rung, speed)
        self._put(SPEECH if rung else SLIDES, rung)
        self.phase = DONE

    def _finish_role(self, role: str) -> None:
        self._proposal = (None, None)
        self._remember("done", None, None)
        self._put(role, None)
        self.phase = DONE

    def _remember(self, state: str, rung: Rung | None, speed) -> None:
        hw = self.hw()
        self.setup.update(struggled=list(self.setup.struggled_on(hw)), state=state, rung=rung, speed=speed,
                          hardware=hw.fingerprint())

    def _put(self, role: str, rung: Rung | None) -> None:
        def change(cfg: dict) -> None:
            cfg["whisper"]["role"] = role
            if rung is not None:
                rung.put(cfg)
            if self._speech:
                cfg["language"]["speech"] = self._speech

        self._change(change)
        self._release(self._thread)

    def _change(self, change: Callable[[dict], None]) -> None:
        old, new = self._store.update(change)
        if old != new:
            self._apply_config(old, new)

    def skip(self, speech: str = "") -> None:
        """Первый запуск без теста: модель — по таблице."""
        if not self.fresh:
            return
        self._cancel.set()
        self._speech = speech if speech in (*dict(LANGUAGES), "auto") else ""
        rung = next(iter(autosetup.ladder(self.hw(), language=self._language())), None)
        log.info("Подбор пропущен, по таблице: %s", rung or "только слайды")
        self._proposal = (rung, None)
        self._remember("skipped", rung, None)
        self._put(SPEECH if rung else SLIDES, rung)
        self._skipped, self._outcome = True, None
        self.phase = DONE

    def interrupt(self) -> None:
        """Началась запись урока: распознавание нужно сейчас."""
        if self.fresh:
            self.skip()
            return
        self._cancel.set()
        self.phase = CHOOSE
        self._release(self._thread)

    def cancel(self) -> None:
        self._cancel.set()

    # ---------- страница ----------

    def _usable_hw(self) -> Hardware:
        """Железо с учётом того, что память, занятая нашей моделью, к тесту освободится."""
        hw = self.hw()
        used = self._used_vram()
        return replace(hw, vram_free_mb=hw.vram_free_mb + used) if used and hw.vram_free_mb is not None else hw

    def state(self) -> dict:
        cfg = self._store.get()
        hw = self._usable_hw()
        phase = self.phase
        return {
            "ok": True, "phase": phase, "fresh": self.fresh, "recording": self._recording(),
            "language": get_language(), "messages": web_messages(),
            "interfaces": [list(item) for item in INTERFACE_LANGUAGES],
            "speeches": [[value, tr(label)] for value, label in LANGUAGES],
            # Группе нужен украинский, а в настройках по умолчанию — русский
            "speech": self._speech or ("uk" if self.fresh else cfg["language"]["speech"]),
            "hardware": self._hardware_lines(hw), "roles": self._roles(hw, cfg),
            "current": "" if self.fresh else self._describe(cfg),
            "progress": self._progress_view() if phase == RUNNING else None,
            "attempts": self._attempts() if phase in (RUNNING, DONE, PROPOSED, FAILED) else [],
            "result": self._result() if phase in (DONE, PROPOSED, FAILED) else None,
        }

    @staticmethod
    def _describe(cfg: dict) -> str:
        role = cfg["whisper"]["role"]
        return rung_name(Rung.of(cfg)) if role == SPEECH else msg(f"setup.role_{role}")

    @staticmethod
    def _hardware_lines(hw: Hardware) -> list[dict]:
        unknown = msg("setup.unknown")
        if hw.cuda:
            free, total = hw.vram_free_mb, hw.vram_total_mb
            gpu = hw.gpu + (", " + msg("setup.vram", free=number(free / 1024), total=number(total / 1024))
                            if free is not None and total else "")
        elif hw.cuda_types:
            gpu = f"{hw.gpu} — " + msg("setup.no_cublas")
        else:
            gpu = msg("setup.no_nvidia") + (f" ({hw.other_gpus[0]})" if hw.other_gpus else "")
        cores = hw.cpu or unknown
        if hw.cores:
            cores += ", " + msg("setup.cores", n=hw.cores)
        if hw.avx2 is False:
            cores += ", " + msg("setup.no_avx2")
        lines = [("gpu", gpu), ("cpu", cores),
                 ("ram", msg("setup.gb", n=round(hw.ram_gb)) if hw.ram_gb else unknown),
                 ("disk", msg("setup.gb", n=round(hw.disk_free_gb)) if hw.disk_free_gb is not None else unknown)]
        return [{"label": msg(f"setup.hw_{key}"), "value": value} for key, value in lines]

    def _roles(self, hw: Hardware, cfg: dict) -> list[dict]:
        options = {"struggled": self.setup.struggled_on(hw),
                   "language": self._speech or ("uk" if self.fresh else cfg["language"]["speech"])}
        rungs = autosetup.ladder(hw, **options)
        small = autosetup.ladder(hw, small_only=True, **options)
        best = rungs[0] if rungs else None
        recommended = SLIDES if best is None else FULL if best.full else BACKUP
        roles = []
        for role in ROLES:
            rung = {FULL: best if best and best.full else None, BACKUP: small[0] if small else None}.get(role)
            enabled = rung is not None or role in (SLIDES, RECEIVE)
            if role == BACKUP and best is not None and best.model == models.TINY:
                continue  # легче и так некуда, а small только хуже
            light = rung is not None and rung.model == models.TINY
            lines = [msg("setup.role_tiny_text" if light else f"setup.role_{role}_text")]
            if rung is not None:
                why = "small" if role == BACKUP and best.full else self._why(rung, hw)
                lines.append(msg(f"setup.why_{why}", rung=rung_name(rung)))
                mb = models.to_download_mb(rung.model)
                lines.append(msg("setup.download", size=size(mb)) if mb else msg("setup.no_download"))
                if rung.joins:
                    lines.append(msg("answers.blocked_recording"))
            elif not enabled:
                lines.append(msg(f"setup.cannot_{self._cannot(role, hw)}"))
            roles.append({"id": role, "title": msg("setup.role_light" if light and role == BACKUP else f"setup.role_{role}"),
                          "text": lines, "enabled": enabled,
                          "download": rung is not None and models.to_download_mb(rung.model) > 0, "recommended": role == recommended})
        return roles

    @staticmethod
    def _why(rung: Rung, hw: Hardware) -> str:
        if rung.model == models.TINY:
            return "tiny"
        if rung.device == "cpu":
            return "cpu_full" if rung.full else "cpu_small"
        if not rung.full:
            return "gpu_small"
        return "gpu_tight" if rung.compute_type != "float16" and "float16" in hw.cuda_types else "gpu"

    @staticmethod
    def _cannot(role: str, hw: Hardware) -> str:
        """Почему роль недоступна. Если дело в месте на диске — так и сказать: это можно исправить."""
        if autosetup.ladder(replace(hw, disk_free_gb=None), small_only=role == BACKUP)[:1] and \
                (role == BACKUP or autosetup.ladder(replace(hw, disk_free_gb=None))[0].full):
            return "disk"
        return "vram" if hw.cuda and role == FULL else role

    def _progress_view(self) -> dict:
        step, rung, part = (self._progress.get(key) for key in ("step", "rung", "part"))
        total = models.size_mb(rung.model) if rung else 0
        text = msg(f"setup.step_{step}", model=rung.model if rung else "", done=size(total * part), total=size(total))
        return {"text": text, "rung": rung_name(rung) if rung else "",
                "percent": round(part * 100) if step == "download" else None}

    def _attempts(self) -> list[dict]:
        return [{"title": rung_name(a.rung), "ok": not a.failure,
                 "text": msg(f"setup.attempt_{a.failure or 'ok'}", error=a.error,
                             short=number(a.speed.short) if a.speed else "", long=number(a.speed.long) if a.speed else "")}
                for a in (self._outcome.attempts if self._outcome else [])]

    def _result(self) -> dict:
        if self.phase == FAILED:
            return {"title": msg("setup.failed"), "text": [msg("setup.failed_text")]}
        rung, speed = self._proposal
        if rung is None:
            role = self._choice if self._choice == RECEIVE else SLIDES
            text = [msg(f"setup.role_{role}_text")]
            if self._outcome is not None:
                text.insert(0, msg("setup.too_weak"))
            return {"title": msg(f"setup.role_{role}"), "text": text}
        text = [msg("setup.role_tiny_text" if rung.model == models.TINY else
                    "setup.role_full_text" if rung.full else "setup.role_backup_text")]
        if speed is not None:
            text.append(msg("setup.speed", short=number(speed.short), long=number(speed.long)))
        if self._skipped:
            text.append(msg("setup.skipped"))
        if not autosetup.answers_possible(rung, speed):
            text.append(msg("answers.blocked_slow"))
        elif rung.joins:
            text.append(msg("answers.blocked_recording"))
        if self.phase == DONE and (mb := models.to_download_mb(rung.model)):
            text.append(msg("setup.will_download", size=size(mb)))
        return {"title": rung_name(rung), "text": text}

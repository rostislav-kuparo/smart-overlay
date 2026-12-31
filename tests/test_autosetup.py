"""Подбор модели под ПК: определение железа, таблица, ступени, сбои, тест скорости, запомненный выбор, старые настройки."""

import copy
import ctypes
import subprocess
from dataclasses import replace

import pytest

from smart_overlay import autosetup, hardware, models
from smart_overlay.autosetup import (
    Rung, SetupFile, Speed, answers_possible, fit, ladder, load_plan, measure, offer_reason,
)
from smart_overlay.config import DEFAULTS, ConfigStore
from smart_overlay.hardware import Hardware

RTX = ("float16", "float32", "int8", "int8_float16", "int8_float32")
GTX10 = ("float32", "int8", "int8_float32")
PC = Hardware(cpu="CPU", cores=6, fast_cores=6, avx2=True, ram_gb=15.8, disk_free_gb=100)
NVIDIA = replace(PC, gpu="RTX", cuda_types=RTX, cublas=True, vram_total_mb=8192, vram_free_mb=6000)


@pytest.fixture(autouse=True)
def nothing_cached(monkeypatch):
    cached = set()
    monkeypatch.setattr(models, "cached_path", lambda model: model if model in cached else None)
    return cached


def names(rungs):
    return [f"{r.model.removeprefix('large-v3-')} {r.device} {r.compute_type}" for r in rungs]


# Польского TinyASR не знает: на нём проверяется, что выбор моделей Whisper остался прежним
WHISPER = {"language": "pl"}


def first(hw, **kwargs):
    return next(iter(names(ladder(hw, **WHISPER | kwargs))), "")


# ---------- таблица ----------

@pytest.mark.parametrize("free, types, expected", [
    (6000, RTX, "turbo cuda float16"),
    (3500, RTX, "turbo cuda float16"),
    (3499, RTX, "turbo cuda int8_float16"),
    (2000, RTX, "turbo cuda int8_float16"),
    (1999, RTX, "small cuda int8_float16"),
    (1200, RTX, "small cuda int8_float16"),
    (2500, GTX10, "turbo cuda int8_float32"),
    (2499, GTX10, "small cuda int8_float32"),
    (None, RTX, "turbo cuda int8_float16"),
    (None, GTX10, "turbo cuda int8_float32"),
])
def test_table_nvidia(free, types, expected):
    assert first(replace(NVIDIA, vram_free_mb=free, cuda_types=types)) == expected


@pytest.mark.parametrize("change, expected", [
    ({}, "turbo cpu int8"),
    ({"ram_gb": 11.2}, "turbo cpu int8"),  # «12 ГБ» минус встроенная видеокарта
    ({"ram_gb": 7.4}, "small cpu int8"),
    ({"cores": 4, "fast_cores": 4}, "small cpu int8"),
    ({"cores": 10, "fast_cores": 2}, "small cpu int8"),  # ноутбук 2P+8E — не 10 ядер
    ({"cores": 14, "fast_cores": 6}, "turbo cpu int8"),
    ({"cores": 2, "fast_cores": 2}, ""),
    ({"ram_gb": 3.9}, ""),
    ({"avx2": False}, ""),
    ({"avx2": None}, "turbo cpu int8"),
    ({"cores": None, "fast_cores": None}, "small cpu int8"),
    ({"ram_gb": None}, "small cpu int8"),
])
def test_table_cpu(change, expected):
    assert first(replace(PC, **change)) == expected
    # Мало свободной видеопамяти или нет cuBLAS — решает процессор
    assert first(replace(PC, cuda_types=RTX, cublas=False, vram_free_mb=6000, **change)) == expected
    assert first(replace(PC, cuda_types=RTX, cublas=True, vram_free_mb=600, **change)) == expected


def test_weak_models_are_never_picked():
    """Whisper base и tiny украинский не распознают — лучше честно остаться без речи."""
    for free in (None, 0, 600, 1200, 2000, 3500, 9000):
        for types in ((), RTX, GTX10):
            for cores in (None, 1, 2, 4, 8):
                for ram in (None, 2, 8, 32):
                    hw = replace(NVIDIA, vram_free_mb=free, cuda_types=types, cores=cores, fast_cores=cores, ram_gb=ram)
                    assert {r.model for r in ladder(hw)} <= {"large-v3-turbo", "small", "tinyasr"}


def test_nothing_known_is_not_fatal():
    assert names(ladder(Hardware())) == ["tinyasr cpu int8", "small cpu int8"]


def test_backup_role_struggled_and_disk(nothing_cached):
    assert set(names(ladder(NVIDIA, small_only=True))) == {
        "tinyasr cpu int8", "small cuda int8_float16", "small cuda int8_float32", "small cpu int8"}
    assert first(PC, struggled=(Rung("large-v3-turbo", "cpu", "int8", 1),)) == "small cpu int8"
    assert first(replace(NVIDIA, disk_free_gb=2)) == "small cuda int8_float16"  # 1,6 ГБ не влезет
    assert first(replace(PC, disk_free_gb=0.1)) == ""
    nothing_cached.add("large-v3-turbo")
    assert first(replace(NVIDIA, disk_free_gb=0.1)) == "turbo cuda float16"  # уже скачана


@pytest.mark.parametrize("change, expected", [
    ({}, ["tinyasr", "large-v3-turbo", "small"]),
    ({"cores": 4, "fast_cores": 4}, ["tinyasr", "small"]),
    ({"cores": 2, "fast_cores": 2, "ram_gb": 3.9}, ["tinyasr"]),  # раньше такому ПК оставались только слайды
    ({"cores": 2, "fast_cores": 2, "ram_gb": 2}, []),
    ({"avx2": False}, []),
])
def test_tiny_comes_first_on_the_cpu(change, expected):
    assert [r.model for r in ladder(replace(PC, **change))] == expected
    assert [r.model for r in ladder(replace(PC, **change), language="auto")] == expected


def test_tiny_and_the_gpu():
    assert names(ladder(NVIDIA))[:2] == ["tinyasr cpu int8", "turbo cuda float16"]  # слова на лету — только у неё
    assert names(ladder(replace(NVIDIA, vram_free_mb=1500)))[0] == "tinyasr cpu int8"  # точнее, чем small на видеокарте
    assert names(ladder(NVIDIA, small_only=True))[0] == "tinyasr cpu int8"


def test_tiny_ignores_gpu_settings_and_does_not_join_phrases():
    rung = Rung.of(config(model="tinyasr", device="cuda", compute_type="float16"))
    assert (rung.device, rung.compute_type, rung.joins) == ("cpu", "int8", False)
    assert Rung("small", "cpu", "int8", 1).joins and not TURBO_GPU.joins
    assert rung.full and answers_possible(rung, None)


# ---------- железо ----------

def test_detection_failures_mean_unknown(monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("сломано")

    monkeypatch.setattr(hardware, "_cuda_types", broken)
    monkeypatch.setattr(ctypes, "WinDLL", broken)
    monkeypatch.setattr(subprocess, "run", broken)
    monkeypatch.setattr(hardware, "models_dir", broken)
    monkeypatch.setattr(hardware, "_cpu_name", broken)
    monkeypatch.setattr(hardware, "_display_names", broken)
    assert hardware.detect() == Hardware()
    monkeypatch.setattr(hardware, "_cuda_types", lambda: RTX)  # карта есть, а память не узнать
    hw = hardware.detect()
    assert hw.cuda_types == RTX and hw.vram_free_mb is None and hw.gpu == "NVIDIA"


def test_detection_here_and_override(monkeypatch):
    hw = hardware.detect()
    assert hw.cores and hw.ram_gb and hw.disk_free_gb and hw.avx2 is not None
    assert 2 <= hardware.threads(hw) <= 8
    monkeypatch.setenv(hardware.OVERRIDE_ENV, '{"cuda_types": [], "gpu": "", "cores": 4, "fast_cores": 4, "лишнее": 1}')
    other = hardware.detect()
    assert other.cores == 4 and other.cuda_types == () and other.ram_gb == hw.ram_gb
    monkeypatch.setenv(hardware.OVERRIDE_ENV, "[не json")
    assert hardware.detect().cores == hw.cores


@pytest.mark.parametrize("fast, cores, expected", [(2, 2, 2), (4, 4, 3), (6, 6, 4), (6, 14, 4), (16, 16, 8)])
def test_threads_leave_room_for_teams(fast, cores, expected):
    assert hardware.threads(replace(PC, fast_cores=fast, cores=cores)) == expected


# ---------- загрузка: что пробовать, если не запустилось ----------

TURBO_GPU = Rung("large-v3-turbo", "cuda", "float16", 5)


def test_load_plan_goes_down_in_precision_then_to_the_cpu(nothing_cached):
    assert names(load_plan(TURBO_GPU, NVIDIA, **WHISPER)) == [
        "turbo cuda float16", "turbo cuda int8_float16", "turbo cuda int8_float32",
        "turbo cpu int8", "small cuda int8_float16", "small cuda int8_float32", "small cpu int8"]
    weak = replace(NVIDIA, cores=4, fast_cores=4)  # та же большая модель на четырёх ядрах отстанет навсегда
    assert "turbo cpu int8" not in names(load_plan(TURBO_GPU, weak))
    assert names(load_plan(TURBO_GPU, weak, **WHISPER))[-1] == "small cpu int8"
    nothing_cached.add("small")  # урок уже идёт: скачанная важнее лучшей
    plan = names(load_plan(TURBO_GPU, replace(NVIDIA, vram_free_mb=100), **WHISPER))
    assert plan.index("small cpu int8") < plan.index("turbo cpu int8")


def test_load_plan_keeps_the_choice_of_a_person():
    """Настроенный ПК: первой всегда пробуется то, что в настройках, что бы ни думала таблица."""
    tight = replace(NVIDIA, vram_free_mb=500)
    for rung in (TURBO_GPU, Rung("large-v3", "cuda", "float16", 5), Rung("base", "cpu", "int8", 5),
                 Rung("medium", "cuda", "int8", 3)):
        assert load_plan(rung, tight)[0] == rung
        assert load_plan(rung, Hardware())[0] == rung
    # А свой выбор — по свободной видеопамяти на сейчас
    assert load_plan(TURBO_GPU, replace(NVIDIA, vram_free_mb=2500), TURBO_GPU)[0].compute_type == "int8_float16"
    assert load_plan(TURBO_GPU, NVIDIA, TURBO_GPU)[0] == TURBO_GPU
    assert names(load_plan(TURBO_GPU, PC, TURBO_GPU, **WHISPER)) == ["turbo cpu int8", "small cpu int8"]


def test_load_plan_falls_back_to_tiny_first(nothing_cached):
    nothing_cached.add("small")  # 39 МБ скачаются быстрее, чем small успеет наошибаться
    assert names(load_plan(TURBO_GPU, NVIDIA))[3] == "tinyasr cpu int8"
    assert names(load_plan(TURBO_GPU, PC, TURBO_GPU))[0] == "tinyasr cpu int8"
    assert names(load_plan(Rung("large-v3-turbo", "cpu", "int8", 1), PC)) == [
        "turbo cpu int8", "tinyasr cpu int8", "small cpu int8"]
    tiny = Rung("tinyasr", "cpu", "int8", 7)
    assert names(load_plan(tiny, PC)) == ["tinyasr cpu int8", "turbo cpu int8", "small cpu int8"]
    assert names(load_plan(tiny, NVIDIA))[:2] == ["tinyasr cpu int8", "turbo cuda float16"]
    assert names(load_plan(tiny, NVIDIA, language="pl"))[0] == "turbo cuda float16"  # польского она не знает
    assert load_plan(tiny, Hardware(avx2=False), language="pl") == [tiny]  # больше нечем — пусть скажет сама


# ---------- тест скорости ----------

class Machine:
    """Вместо моделей: сколько секунд занимает распознавание и что не запускается."""

    def __init__(self, speeds=None, broken=None):
        self.speeds, self.broken, self.made = speeds or {}, broken or {}, []

    def make(self, rung, hw, language):
        key = names([rung])[0]
        self.made.append(key)
        if key in self.broken:
            raise RuntimeError(self.broken[key])
        short, long = self.speeds.get(key, (0.2, 0.4))

        class Transcriber:
            def measure(self, seconds, joined):
                assert joined == (rung.device == "cpu" and seconds != 5)  or seconds == 1
                return long if seconds == 25 else short

        return Transcriber()

    def fit(self, hw, **kwargs):
        return fit(hw, ladder(hw, **WHISPER), "pl", lambda *args: None, lambda: False, self.make, **kwargs)


@pytest.fixture
def downloads(monkeypatch, nothing_cached):
    log, errors = [], {}

    def ensure(model, progress, cancelled, poll_s=0.5):
        if model in nothing_cached:
            return True
        if model in errors:
            raise OSError("нет сети")
        log.append(model)
        progress(50, 100)
        nothing_cached.add(model)
        return True

    monkeypatch.setattr(models, "ensure_in_background", ensure)
    return log, errors


def test_fast_pc_takes_the_first_rung(downloads):
    outcome = Machine().fit(NVIDIA)
    assert names([outcome.best.rung]) == ["turbo cuda float16"] and outcome.best.speed.answers
    assert downloads[0] == ["large-v3-turbo"] and len(outcome.attempts) == 1


def test_slow_pc_steps_down_until_it_keeps_up(downloads):
    outcome = Machine({"turbo cpu int8": (9, 14)}).fit(PC)
    assert [a.failure for a in outcome.attempts] == ["slow", ""]
    assert names([outcome.best.rung]) == ["small cpu int8"]
    outcome = Machine({"turbo cpu int8": (9, 14), "small cpu int8": (5, 13)}).fit(PC)
    assert outcome.best is None and not outcome.offline  # остаются слайды и отметки


def test_weak_pc_downloads_only_what_it_can_run(downloads):
    Machine().fit(replace(PC, cores=4, fast_cores=4))
    assert downloads[0] == ["small"]


def test_cuda_failure_next_precision_then_cpu(downloads):
    oom = "CUDA failed with error out of memory"
    machine = Machine(broken={"turbo cuda float16": oom})
    assert names([machine.fit(NVIDIA).best.rung]) == ["turbo cuda int8_float16"]
    machine = Machine(broken={"turbo cuda float16": "Library cublas64_12.dll is not found or cannot be loaded"})
    assert names([machine.fit(NVIDIA).best.rung]) == ["turbo cpu int8"]
    assert machine.made == ["turbo cuda float16", "turbo cpu int8"]  # другие точности без библиотеки не помогут


def test_no_network_is_not_a_weak_pc(downloads, nothing_cached):
    downloads[1].update({"large-v3-turbo": 1, "small": 1})
    outcome = Machine().fit(NVIDIA)
    assert outcome.offline and outcome.best is None
    assert len(outcome.attempts) == 1  # в сеть за остальными не ходим
    nothing_cached.add("small")
    assert Machine().fit(NVIDIA).best.rung.model == "small"


def test_cancelled(downloads):
    outcome = fit(NVIDIA, ladder(NVIDIA), "uk", lambda *args: None, lambda: True, Machine().make)
    assert outcome.cancelled and not outcome.attempts


def test_measure_repeats_only_doubtful_results():
    calls = []

    class Transcriber:
        results = {1: [0], 5: [0.3], 25: [14, 11]}

        def measure(self, seconds, joined):
            calls.append((seconds, joined))
            return self.results[seconds].pop(0)

    assert measure(Transcriber(), "cpu") == Speed(0.3, 11)  # первый раз помешал антивирус
    assert calls == [(1, True), (5, False), (25, True), (25, True)]


def test_answers_need_speed():
    gpu, cpu_small, cpu_turbo = TURBO_GPU, Rung("small", "cpu", "int8", 1), Rung("large-v3-turbo", "cpu", "int8", 1)
    assert answers_possible(gpu, None) and answers_possible(cpu_small, None) and not answers_possible(cpu_turbo, None)
    assert answers_possible(cpu_turbo, Speed(2.5, 9)) and not answers_possible(gpu, Speed(2.6, 9))


# ---------- запомненный выбор ----------

def test_setup_file_survives_restart_and_damage(tmp_path):
    path = tmp_path / "setup.json"
    setup = SetupFile(path)
    assert setup.state == "" and not path.exists()  # старая установка: ничего не пишем, пока нечего
    setup.update(state="done", rung=TURBO_GPU, speed=Speed(0.2, 0.5), hardware=NVIDIA.fingerprint())
    setup.add_struggled(TURBO_GPU)
    again = SetupFile(path)
    assert (again.state, again.rung, again.speed) == ("done", TURBO_GPU, Speed(0.2, 0.5))
    assert again.speed_of(TURBO_GPU) and again.speed_of(Rung("small", "cpu", "int8", 1)) is None
    assert again.struggled_on(NVIDIA) == (TURBO_GPU,)
    assert again.struggled_on(replace(NVIDIA, vram_free_mb=1)) == (TURBO_GPU,)
    assert again.struggled_on(replace(NVIDIA, gpu="RTX 5090")) == ()  # другая карта — другой разговор
    for broken in ("[1", "[]", '{"state": "done", "rung": {"model": "x"}}', "null"):
        path.write_text(broken, encoding="utf-8")
        assert SetupFile(path).state == ""


def test_first_run_is_recognised(tmp_path):
    path = tmp_path / "config.toml"
    assert ConfigStore(path).fresh and not ConfigStore(path).fresh


# ---------- уже настроенный ПК ----------

def config(**whisper):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["whisper"].update(whisper)
    return cfg


def turbo(speech="pl", **whisper):
    cfg = config(**{"model": "large-v3-turbo", **whisper})
    cfg["language"]["speech"] = speech
    return cfg


def test_configured_pc_is_offered_only_when_something_is_wrong(tmp_path):
    setup = SetupFile(tmp_path / "setup.json")
    assert offer_reason(config(model="tinyasr"), NVIDIA, setup) == ""
    assert offer_reason(turbo(speech="uk"), NVIDIA, setup) == "tiny" == offer_reason(
        turbo(speech="uk", device="cpu"), PC, setup)
    assert offer_reason(turbo(), NVIDIA, setup) == ""
    assert offer_reason(turbo(), replace(NVIDIA, vram_free_mb=300), setup) == ""  # память занята сейчас, а не всегда
    assert offer_reason(turbo(model="large-v3"), NVIDIA, setup) == ""
    assert offer_reason(turbo(), PC, setup) == "no_cuda"
    cpu = {"device": "cpu", "compute_type": "int8"}
    assert offer_reason(turbo(**cpu), NVIDIA, setup) == "cuda"
    assert offer_reason(turbo(**cpu), PC, setup) == ""
    assert offer_reason(turbo(**cpu), replace(PC, cores=4, fast_cores=4), setup) == "weak"
    assert offer_reason(turbo(role="slides"), NVIDIA, setup) == ""
    setup.add_struggled(Rung("large-v3-turbo", "cpu", "int8", 5))
    assert offer_reason(turbo(**cpu), PC, setup) == "slow"


def test_offer_is_made_once_per_hardware(tmp_path):
    setup = SetupFile(tmp_path / "setup.json")
    assert setup.offer_once("no_cuda", PC) and not setup.offer_once("no_cuda", replace(PC, vram_free_mb=5))
    setup = SetupFile(tmp_path / "setup.json")
    assert not setup.offer_once("no_cuda", PC) and setup.offer_once("cuda", NVIDIA)


def test_old_config_keeps_its_model(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[whisper]\nmodel = "large-v3"\ndevice = "cuda"\ncompute_type = "int8"\nbeam_size = 3\n',
                    encoding="utf-8")
    store = ConfigStore(path)
    assert not store.fresh and store.get()["whisper"] == {
        "role": "speech", "model": "large-v3", "device": "cuda", "compute_type": "int8", "beam_size": 3, "terms": "", "live": True}

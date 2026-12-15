"""Timing model and acknowledged Arduino relay control."""

from dataclasses import dataclass
import math
import time


AUTOMATIC_MODES = ("automatic-arduino", "automatic-arduino-valves")
OPERATION_LABELS = {
    "manual": "Ручной",
    "automatic-arduino": "Авто + ЯМР",
    "automatic-arduino-valves": "Авто + ЯМР + клапаны",
}
CYCLE_DEFAULTS = {"t1": 60.0, "t2": 0.0, "t3": 0.0, "t4": 0.0}
RELAY_SELECTION_LABELS = {
    "1": "Одно реле: №1 · D4 → IN1",
    "2": "Одно реле: №2 · D5 → IN2",
    "3": "Два реле: D4 + D5 → IN1 + IN2",
}


@dataclass(frozen=True)
class CycleTiming:
    t1: float = 60.0
    t2: float = 0.0
    t3: float = 0.0
    t4: float = 0.0

    def __post_init__(self):
        if any(not math.isfinite(value) or value < 0 for value in (self.t1, self.t2, self.t3, self.t4)):
            raise ValueError("Задержки t1–t4 должны быть конечными числами не меньше нуля")

    @property
    def delay_s(self):
        return self.t1 + self.t2 + self.t3 + self.t4


def cycle_phases(timing, spectra_per_point=2):
    if type(spectra_per_point) is not int or spectra_per_point not in (1, 2):
        raise ValueError("Количество спектров на точку: 1 или 2")
    phases = [("t1", timing.t1), ("nmr1", 0.0), ("t2", timing.t2)]
    if spectra_per_point == 2:
        phases += [("t3", timing.t3), ("nmr2", 0.0), ("t4", timing.t4)]
    return phases


def format_duration(seconds):
    seconds = max(0, math.ceil(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class ExperimentTimeEstimate:
    """Remaining designed phases, not elapsed wall time subtracted from delays.

    An unknown NMR acquisition must not consume a future stabilization delay.
    Relay commands, recovery and I/O overhead are deliberately not predicted.
    """

    def __init__(self, points, timing, spectra_per_point=2, spectrum_s=0.0):
        if not math.isfinite(spectrum_s) or not 0 <= spectrum_s <= 86400:
            raise ValueError("Ожидаемое время спектра: от 0 до 86400 с (0 — не учитывать ЯМР)")
        self.phases = [(key, spectrum_s if key.startswith("nmr") else seconds)
                       for key, seconds in cycle_phases(timing, spectra_per_point)]
        self.points, self.spectrum_s = points, spectrum_s
        self.per_point_s = sum(seconds for _, seconds in self.phases)
        self.total_s = points * self.per_point_s
        self.point, self.phase_index = 1, 0
        self.started = None
        self.recovering = False

    def enter(self, point, phase, now=None):
        self.point = point
        self.phase_index = next(i for i, (name, _) in enumerate(self.phases) if name == phase)
        self.started = time.monotonic() if now is None else now
        self.recovering = False

    def complete_point(self, point):
        self.point, self.phase_index, self.started = point + 1, 0, None
        self.recovering = False

    def remaining_s(self, now=None):
        if self.point > self.points:
            return 0.0
        remaining = max(0, self.points - self.point) * self.per_point_s
        remaining += sum(seconds for _, seconds in self.phases[self.phase_index:])
        if self.started is not None and not self.recovering:
            elapsed = (time.monotonic() if now is None else now) - self.started
            remaining -= min(max(0, elapsed), self.phases[self.phase_index][1])
        return max(0.0, remaining)

    def total_text(self):
        qualifier = "≈ " if self.spectrum_s else ""
        suffix = " (с оценкой ЯМР)" if self.spectrum_s else " выдержек; время ЯМР не учтено"
        return f"Длительность плана: {qualifier}{format_duration(self.total_s)}{suffix}"

    def remaining_text(self, now=None):
        if self.recovering:
            return "Проверка / восстановление связи: оценка времени приостановлена"
        qualifier = "≈ " if self.spectrum_s else ""
        suffix = " (с оценкой ЯМР)" if self.spectrum_s else " выдержек; время ЯМР не учтено"
        text = f"Осталось: {qualifier}{format_duration(self.remaining_s(now))}{suffix}"
        if self.started is not None and self.point <= self.points:
            phase, seconds = self.phases[self.phase_index]
            elapsed = (time.monotonic() if now is None else now) - self.started
            if phase.startswith("nmr") and elapsed >= seconds:
                text += " · ожидание TTL ЯМР"
        return text


@dataclass(frozen=True)
class ArduinoRecoveryPolicy:
    attempts: int = 3
    interval_s: float = 1.0

    def __post_init__(self):
        if type(self.attempts) is not int or not 1 <= self.attempts <= 100:
            raise ValueError("Количество попыток Arduino должно быть целым числом от 1 до 100")
        if not math.isfinite(self.interval_s) or not 0.1 <= self.interval_s <= 60:
            raise ValueError("Интервал между попытками Arduino должен быть от 0,1 до 60 с")

    def budget_s(self, startup_timeout_s):
        if not math.isfinite(startup_timeout_s) or startup_timeout_s <= 0:
            raise ValueError("Тайм-аут готовности Arduino должен быть конечным положительным числом")
        # READY + two OFF acknowledgements (3 s each) + 1 s settle + I/O margin.
        # Include the cooldown before EVERY attempt, including the first one.
        return self.attempts * (startup_timeout_s + 9 + self.interval_s)


class ArduinoValveController:
    """Switch selected coils, publishing only acknowledged output states.

    False: both coils unpowered. True: only relay_mask outputs are active.
    This is Arduino output confirmation, not physical valve position feedback.
    """

    def __init__(self, arduino, events, relay_mask=1):
        if type(relay_mask) is not int or relay_mask not in (1, 2, 3):
            raise ValueError("Выберите реле №1, №2 или оба")
        self.arduino = arduino
        self.events = events
        self.relay_mask = relay_mask
        self.is_switched = None

    def set_switched(self, switched, point):
        # A lost acknowledgement leaves the output state unknown. Cleanup must
        # send OFF even when the previous confirmed state was already OFF.
        self.is_switched = None
        self.events.put(("valve_status", (point, None, self.relay_mask)))
        result = self.arduino.submit("valves", {"switched": switched, "point": point, "relay_mask": self.relay_mask}, timeout_s=5)
        if result.get("switched") is not switched or result.get("relay_mask") != self.relay_mask:
            raise RuntimeError("Arduino не подтвердила требуемое состояние реле")
        self.is_switched = switched
        self.events.put(("valve_status", (point, switched, self.relay_mask)))

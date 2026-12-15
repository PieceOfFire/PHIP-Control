"""Display-only cycle progress driven by acknowledged runner events."""

from experiment_cycle import cycle_phases


class CycleProgress:
    def __init__(self):
        self.phases = ()
        self.segments = ()
        self.reset()

    def configure(self, timing, spectra=2):
        phases = tuple(cycle_phases(timing, spectra)) if timing is not None else ()
        if phases != self.phases:
            self.phases = phases
            self.segments = tuple((name, seconds) for name, seconds in phases if name.startswith("t"))
            self.reset()

    def reset(self):
        self.point, self.phase, self.elapsed = 0, None, 0.0
        self.state = "idle"
        self._fraction = 0.0

    @property
    def total(self):
        return sum(seconds for _, seconds in self.segments)

    @property
    def fraction(self):
        return self._fraction

    def new_point(self, point):
        self.reset()
        self.point, self.state = point, "starting"

    def enter(self, point, phase, elapsed=0.0):
        if phase not in dict(self.phases):
            return
        self.point, self.phase, self.state = point, phase, "active"
        self.elapsed = max(0.0, min(elapsed, dict(self.phases)[phase]))
        before = 0.0
        for name, seconds in self.phases:
            if name == phase:
                break
            if name.startswith("t"):
                before += seconds
        self._fraction = min(1.0, (before + self.elapsed) / self.total) if self.total else 0.0

    def pause(self, point):
        self.point, self.state = point, "recovery"

    def complete(self, point, interrupted=False):
        self.point = point
        self.state = "interrupted" if interrupted else "complete"
        if not interrupted:
            self._fraction = 1.0

    def abort(self):
        self.state = "error"

    def text(self):
        prefix = f"Точка {self.point} · " if self.point else ""
        if self.state == "idle":
            return "До запуска" if self.phases else "Проверьте выдержки"
        if self.state == "starting":
            return prefix + "задание потока"
        if self.state == "recovery":
            return prefix + "восстановление Arduino · пауза"
        if self.state == "error":
            return prefix + "прервано"
        if self.state == "interrupted":
            return prefix + "спектры приняты · t4 прервана"
        if self.state == "complete":
            return prefix + "цикл завершён"
        if self.phase.startswith("nmr"):
            return prefix + f"спектр {self.phase[-1]} · ожидание TTL"
        seconds = dict(self.phases)[self.phase]
        return prefix + f"{self.phase}: {self.elapsed:.0f} / {seconds:g} с · {self.fraction:.0%} выдержек"

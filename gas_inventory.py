"""Estimated cylinder inventory and measured-flow integration, without Tk/I/O.

All totals are equivalent usable litres at 1 atm and 20 °C, ideal-gas estimate.
The atmospheric residual in the cylinder is excluded. No flow is inferred while
the application is closed or telemetry is missing. Each MFC has its own cylinder.
"""

import math
import time

ATM_BAR = 1.01325
REFERENCE_K = 293.15


def default_flow_reference(unit):
    token = unit.lower().replace(" ", "").split("/")[0]
    return 0 if "n" in token or token == "sccm" else 20


def finite(value, name, minimum=0):
    value = float(value)
    if not math.isfinite(value) or value < minimum:
        raise ValueError(f"{name}: недопустимое значение")
    return value


def cylinder_litres(volume_l, pressure_bar_g, temperature_c=20):
    volume = finite(volume_l, "Объём баллона", 0.001)
    pressure = finite(pressure_bar_g, "Избыточное давление")
    temperature = finite(temperature_c, "Температура", -100)
    if temperature > 100:
        raise ValueError("Температура баллона: от −100 до 100 °C")
    return finite(volume * pressure / ATM_BAR * REFERENCE_K / (temperature + 273.15), "Запас газа")


def litres_per_unit(unit, reference_temperature_c=20, reference_pressure_bar_a=None):
    """Explicit volume-unit whitelist; mass units must never become litres.

    n / s notation is not universally tied to a temperature. The operator's
    reference temperature is therefore explicit, including for mls/mln/sccm.
    """
    unit = unit.lower().replace(" ", "").replace("ℓ", "l")
    units = {"ml/min": .001, "mls/min": .001, "mln/min": .001,
             "sccm": .001, "nml/min": .001, "sml/min": .001,
             "l/min": 1, "ls/min": 1, "ln/min": 1, "slm": 1,
             "nl/min": 1, "sl/min": 1}
    if unit not in units:
        raise ValueError(f"Нет пересчёта в литры для единицы {unit or '—'}")
    temperature = finite(reference_temperature_c, "Опорная температура", -100)
    pressure = ATM_BAR if reference_pressure_bar_a is None else finite(reference_pressure_bar_a, "Опорное давление", .001)
    return units[unit] * pressure / ATM_BAR * REFERENCE_K / (temperature + 273.15)


class GasInventory:
    def __init__(self, records=None, clock=time.monotonic, max_gap_s=5):
        self.clock, self.max_gap_s = clock, max_gap_s
        self.records = {}
        self.used = {}
        self.incomplete = set()
        self.previous = {}
        self.running = False
        self.run_serials = set()
        self.dirty = False
        for serial, record in (records or {}).items():
            try:
                saved = dict(record)
                cylinder_litres(saved["volume_l"], saved["pressure_bar_g"], saved.get("temperature_c", 20))
                saved["remaining_l"] = finite(saved["remaining_l"], "Остаток")
                finite(saved.get("flow_reference_c", 20), "Опорная температура", -100)
                self.records[str(serial)] = saved
            except (ValueError, TypeError, KeyError):
                # A malformed stock must not disable instrument control.
                continue

    def set_cylinder(self, serial, gas, volume_l, pressure_bar_g, temperature_c=20, flow_reference_c=20):
        if not gas or gas.casefold() == "unknown":
            raise ValueError("Сначала прочитайте газ из профиля прибора")
        stock = cylinder_litres(volume_l, pressure_bar_g, temperature_c)
        reference = finite(flow_reference_c, "Опорная температура потока", -100)
        if reference > 100:
            raise ValueError("Опорная температура: от −100 до 100 °C")
        self.records[serial] = dict(gas=gas, volume_l=float(volume_l), pressure_bar_g=float(pressure_bar_g),
                                    temperature_c=float(temperature_c), flow_reference_c=reference, remaining_l=stock)
        self.previous.pop(serial, None)
        self.dirty = True

    def factor(self, device):
        record = self.records.get(device.serial_number, {})
        if record.get("gas") != device.fluid_name:
            record = {}
        # No cylinder required to record measured consumption. Standard 20 °C
        # is shown in the UI; a different instrument reference can be entered.
        reference = record.get("flow_reference_c", default_flow_reference(device.unit))
        return litres_per_unit(device.unit, reference, device.reference_pressure_bar_a)

    def begin(self, serials, devices=()):
        self.sample(devices)
        self.used, self.incomplete = {}, set()
        self.run_serials, self.running = set(serials), True

    def _untracked(self, serial):
        if self.running and serial in self.run_serials:
            self.incomplete.add(serial)
        record = self.records.get(serial)
        if record and not record.get("tracking_incomplete"):
            record["tracking_incomplete"] = True
            self.dirty = True

    def sample(self, devices, now=None):
        now = self.clock() if now is None else now
        seen = set()
        for device in devices:
            serial, gas = device.serial_number, device.fluid_name
            seen.add(serial)
            try:
                flow = finite(device.measured_flow, "Измеренный поток", -1e100)
                rate = max(0, flow) * self.factor(device) / 60
            except (ValueError, TypeError):
                self._untracked(serial)
                self.previous.pop(serial, None)
                continue
            previous = self.previous.get(serial)
            if previous:
                elapsed = now - previous[0]
                if 0 <= elapsed <= self.max_gap_s and gas == previous[2] and device.unit == previous[3]:
                    consumed = elapsed * (previous[1] + rate) / 2
                    if self.running and serial in self.run_serials:
                        self.used[serial] = self.used.get(serial, 0) + consumed
                    record = self.records.get(serial)
                    if record and record["gas"] == gas and consumed:
                        record["remaining_l"] = max(0, record["remaining_l"] - consumed)
                        self.dirty = True
                else:
                    self._untracked(serial)
            self.previous[serial] = (now, rate, gas, device.unit)
        for serial in set(self.previous) - seen:
            self.previous.pop(serial, None)
            self._untracked(serial)

    def finish(self):
        self.running = False

    def predict(self, plan, primary, secondary, seconds_per_point):
        flows = {primary.serial_number: sum(p.total_flow if secondary is None else p.h2_flow for p in plan)}
        if secondary is not None:
            flows[secondary.serial_number] = sum(p.alkene_flow for p in plan)
        return {d.serial_number: flows[d.serial_number] * seconds_per_point / 60 * self.factor(d)
                for d in (primary, secondary) if d is not None}

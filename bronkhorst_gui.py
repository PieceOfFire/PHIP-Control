"""Automatic Bronkhorst EL-FLOW Prestige discovery and experiment runner.

Discovery only uses ProPar reads. With flow-control mode selected, the operator can start
a validated plan or send manual setpoints from individual MFC cards.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import queue
import struct
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any
from uuid import uuid4

# The project is distributed with a local virtual environment.  VS Code can
# otherwise run a standalone file with its bundled Python (rather than the
# interpreter selected for this workspace), which would not see ProPar.
# Prefer the project packages whenever that environment is present; on an
# installed deployment without .venv this loop has no effect.
_PROJECT_ROOT = Path(__file__).resolve().parent
_PROJECT_VENV = _PROJECT_ROOT / ".venv"
_VENV_PACKAGE_DIRS = [_PROJECT_VENV / "Lib" / "site-packages"]
if (_PROJECT_VENV / "lib").is_dir():
    _VENV_PACKAGE_DIRS.extend(sorted((_PROJECT_VENV / "lib").glob("python*/site-packages")))
for _package_dir in _VENV_PACKAGE_DIRS:
    if _package_dir.is_dir() and str(_package_dir) not in sys.path:
        sys.path.insert(0, str(_package_dir))

import propar
import serial
from serial.tools import list_ports

from bronkhorst_ui import ROLE_LABELS, build_interface, configure_style, refresh_experiment_presentation
from connection_helpers import AUTO_PORT, candidate_ports, infer_gas_role
from app_identity import APP_NAME, apply_window_icon, configure_taskbar_identity
from app_runtime import default_config_path, prepare_portable_config
from gas_inventory_ui import GasInventoryUI
import theme as colors
from cycle_progress import CycleProgress
from experiment_cycle import AUTOMATIC_MODES, CYCLE_DEFAULTS, OPERATION_LABELS, RELAY_SELECTION_LABELS, CycleTiming, ArduinoValveController, ArduinoRecoveryPolicy, ExperimentTimeEstimate


# FlowDDE parameter numbers, used by the EL-FLOW RS232/FLOW-BUS (ProPar) interface.
FMEASURE, FSETPOINT, CAPACITY, CAPACITY_UNIT = 205, 206, 21, 129
MODEL, SERIAL_NUMBER = 91, 92
FLUIDSET_INDEX, FLUID_NAME = 24, 25
INLET_PRESSURE, OUTLET_PRESSURE, FLUID_TEMPERATURE = 178, 179, 181
REFERENCE_PRESSURE = 246
ROLES = ("Unassigned", "H2", "Alkene", "Other")
MFC_MODES = ("Read flow", "Set flow")
OPERATION_MODES = tuple(OPERATION_LABELS)
ARDUINO_READY = "READY"
ARDUINO_TRIGGERED = "TRIGGERED"
ARDUINO_NMR_DONE = "NMR_DONE"
ARDUINO_OFF_SETTLE_S = 1.0
MAX_PLAN_POINTS = 10000


def is_console_detail(message: str) -> bool:
    """Hide known protocol chatter only; preserve unknown messages and faults."""
    body = message.split("  ", 1)[-1].strip()
    lower = body.casefold()
    if any(marker in lower for marker in (
        "error", "fail", "timeout", "ошиб", "не удалось", "не подтвержд",
        "предупрежд", "внимание", "boot", "reset_cause",
    )):
        return False
    if body.startswith(("ARDUINO: > ", "ARDUINO: < ", "COMMAND ", "OK ", "CONNECT requested ")):
        return True
    if body.startswith("UI:"):
        return body.startswith(("UI: connect button pressed ", "UI: disconnect button pressed ",
                                "UI: Arduino connect requested ", "UI: connect_port completed ",
                                "UI: disconnect_port completed "))
    if body.startswith(("ARDUINO: Opening ", "ARDUINO: Реле:")):
        return True
    if body.startswith("ARDUINO: Точка ") and (
        "подтвердила отправку TTL" in body or "получен ответный TTL" in body
    ):
        # The runner already reports each numbered spectrum and confirmation.
        return True
    return "identification reply" in lower

# A busy COM port is an expected state during discovery (for example when
# FlowSuite is open). It is reported in the GUI rather than printed repeatedly.
logging.getLogger("pymodbus").setLevel(logging.CRITICAL)


@dataclass(frozen=True)
class DeviceInfo:
    serial_number: str
    model: str
    port: str
    slave_id: int
    capacity: float | None
    unit: str
    measured_flow: float | None = None
    fluid_name: str = "Unknown"
    fluidset_index: int | None = None
    inlet_pressure_bar_a: float | None = None
    outlet_pressure_bar_a: float | None = None
    fluid_temperature_c: float | None = None
    reference_pressure_bar_a: float | None = None
    setpoint_flow: float | None = None


@dataclass(frozen=True)
class ExperimentPoint:
    number: int
    total_flow: float
    h2_flow: float
    alkene_flow: float
    dwell_s: float


@dataclass
class ServiceCommand:
    name: str
    payload: dict[str, Any] | None = None
    done: threading.Event | None = None
    error: Exception | None = None
    result: Any = None


@dataclass
class ArduinoCommand:
    name: str
    payload: dict[str, Any] | None = None
    done: threading.Event | None = None
    error: Exception | None = None
    result: Any = None


def registers_to_float(registers: list[int]) -> float:
    if len(registers) != 2:
        raise ValueError("Float requires two registers")
    return struct.unpack(">f", b"".join(register.to_bytes(2, "big") for register in registers))[0]


def float_to_registers(value: float) -> list[int]:
    if not math.isfinite(value) or value < 0:
        raise ValueError("Setpoint must be a finite non-negative number")
    raw = struct.pack(">f", value)
    return [int.from_bytes(raw[:2], "big"), int.from_bytes(raw[2:], "big")]


def registers_to_text(registers: list[int]) -> str:
    raw = b"".join(register.to_bytes(2, "big") for register in registers)
    return raw.decode("ascii", errors="ignore").replace("\x00", " ").strip()


def build_plan(start: float, stop: float, step: float, ratio: float, dwell_s: float) -> list[ExperimentPoint]:
    """Build an inclusive total-flow ramp at a constant H2:alkene ratio."""
    values = (start, stop, step, ratio, dwell_s)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Параметры плана должны быть конечными числами")
    if start < 0 or stop < start or step <= 0 or ratio <= 0 or dwell_s < 0:
        raise ValueError("Начальный поток: от 0 до конечного; шаг и соотношение — больше нуля; t1 — не меньше нуля")
    steps = (stop - start) / step
    if not math.isfinite(steps) or steps > MAX_PLAN_POINTS - 1 + 1e-9:
        raise ValueError(f"План не должен содержать больше {MAX_PLAN_POINTS} точек")
    count = int(math.floor(steps + 1e-9)) + 1
    totals = [round(start + index * step, 9) for index in range(count)]
    if not math.isclose(totals[-1], stop, abs_tol=1e-7):
        raise ValueError("Разница конечного и начального потоков должна делиться на шаг")
    return [
        ExperimentPoint(i + 1, total, total * ratio / (1 + ratio), total / (1 + ratio), dwell_s)
        for i, total in enumerate(totals)
    ]


def build_single_mfc_plan(start: float, stop: float, step: float, dwell_s: float) -> list[ExperimentPoint]:
    """Build an inclusive ramp for one MFC; every point is its full setpoint."""
    if not all(math.isfinite(value) for value in (start, stop, step, dwell_s)):
        raise ValueError("Параметры плана должны быть конечными числами")
    if start < 0 or stop < start or step <= 0 or dwell_s < 0:
        raise ValueError("Начальный поток: от 0 до конечного; шаг — больше нуля; t1 — не меньше нуля")
    steps = (stop - start) / step
    if not math.isfinite(steps) or steps > MAX_PLAN_POINTS - 1 + 1e-9:
        raise ValueError(f"План не должен содержать больше {MAX_PLAN_POINTS} точек")
    count = int(math.floor(steps + 1e-9)) + 1
    totals = [round(start + index * step, 9) for index in range(count)]
    if not math.isclose(totals[-1], stop, abs_tol=1e-7):
        raise ValueError("Разница конечного и начального потоков должна делиться на шаг")
    return [ExperimentPoint(i + 1, total, total, 0.0, dwell_s) for i, total in enumerate(totals)]


def build_custom_plan(flows: str, ratio: float, dwell_s: float, single_mfc: bool = False) -> list[ExperimentPoint]:
    """Preserve the entered order and duplicates; commas are decimal marks."""
    tokens = flows.replace(";", " ").split()
    if not tokens:
        raise ValueError("Введите список потоков, например: 100 110 110 110 120")
    if len(tokens) > MAX_PLAN_POINTS:
        raise ValueError(f"План не должен содержать больше {MAX_PLAN_POINTS} точек")
    if not math.isfinite(dwell_s) or dwell_s < 0:
        raise ValueError("t1 должна быть конечным числом не меньше нуля")
    if not single_mfc and (not math.isfinite(ratio) or ratio <= 0):
        raise ValueError("Соотношение H₂ : алкен должно быть конечным числом больше нуля")
    plan = []
    for number, token in enumerate(tokens, 1):
        try:
            total = float(token.replace(",", "."))
        except ValueError as exc:
            raise ValueError(f"Точка {number}: неверный поток «{token}». Разделяйте числа пробелами или ;") from exc
        if not math.isfinite(total) or total < 0:
            raise ValueError(f"Точка {number}: поток должен быть конечным числом не меньше нуля")
        h2 = total if single_mfc else total * (ratio / (1 + ratio))
        alkene = 0.0 if single_mfc else total / (1 + ratio)
        plan.append(ExperimentPoint(number, total, h2, alkene, dwell_s))
    return plan


def repeat_plan_points(plan: list[ExperimentPoint], repeats: int = 1) -> list[ExperimentPoint]:
    """Repeat EACH point consecutively, assigning unique acquisition numbers."""
    if type(repeats) is not int or not 1 <= repeats <= MAX_PLAN_POINTS:
        raise ValueError(f"Повтор каждой точки: целое число от 1 до {MAX_PLAN_POINTS}")
    if not plan:
        raise ValueError("План должен содержать хотя бы одну точку")
    if len(plan) * repeats > MAX_PLAN_POINTS:
        raise ValueError(f"С учётом повторов допускается не больше {MAX_PLAN_POINTS} точек")
    return [replace(point, number=index * repeats + repetition + 1)
            for index, point in enumerate(plan) for repetition in range(repeats)]


class ConfigStore:
    def __init__(self, path: Path):
        self.path = path
        self.raw = json.loads(path.read_text(encoding="utf-8"))
        defaults = self.raw.get("serial_defaults", {})
        self.serial = {
            "baudrate": int(defaults.get("baudrate", 38400)), "bytesize": int(defaults.get("bytesize", 8)),
            "parity": str(defaults.get("parity", "N")), "stopbits": int(defaults.get("stopbits", 1)),
            "timeout_s": float(defaults.get("timeout_s", 0.4)),
        }
        raw_discovery = self.raw.get("discovery", {})
        slave_ids = raw_discovery.get("slave_ids", list(range(1, 9)))
        if not isinstance(slave_ids, list) or not slave_ids or any(not isinstance(v, int) or not 1 <= v <= 247 for v in slave_ids):
            raise ValueError("discovery.slave_ids must be values 1..247")
        self.discovery = {
            "scan_interval_s": float(raw_discovery.get("scan_interval_s", 2.0)),
            # USB hubs and two simultaneously starting EL-FLOW instruments can
            # answer more slowly than a single direct interface.  Do not use a
            # sub-400-ms discovery timeout for ProPar.
            "probe_timeout_s": max(0.4, float(raw_discovery.get("probe_timeout_s", 0.5))),
            "ports": [str(v) for v in raw_discovery.get("ports", [])],
            "include_non_usb": bool(raw_discovery.get("include_non_usb", False)),
            "slave_ids": sorted(set(slave_ids)),
        }
        if not 0.5 <= self.discovery["scan_interval_s"] <= 120 or not 0.02 <= self.discovery["probe_timeout_s"] <= 5:
            raise ValueError("Invalid discovery timing")
        self.roles = {str(serial): str(role) for serial, role in self.raw.get("roles", {}).items() if str(role) in ROLES}
        self.device_modes = {str(serial): "Set flow" for serial in self.raw.get("device_modes", {})}
        self.role_overrides = {str(serial): role for serial, role in self.raw.get("role_overrides", {}).items() if role in ROLES}
        raw_arduino = self.raw.get("arduino", {})
        self.arduino = {
            "port": str(raw_arduino.get("port", "")),
            "baudrate": int(raw_arduino.get("baudrate", 115200)),
            "spectrum_timeout_s": float(raw_arduino.get("spectrum_timeout_s", 180.0)),
            "startup_timeout_s": float(raw_arduino.get("startup_timeout_s", 8.0)),
        }
        if not 1200 <= self.arduino["baudrate"] <= 2_000_000:
            raise ValueError("Invalid Arduino baudrate")
        if not 1 <= self.arduino["spectrum_timeout_s"] <= 86_400 or not 1 <= self.arduino["startup_timeout_s"] <= 60:
            raise ValueError("Invalid Arduino timeout")
        # Legacy JSON data is retained for round-tripping old configs only.
        # Gas names and profile conditions now come exclusively from the MFC.
        raw_profiles = self.raw.get("fluid_profiles", {})
        self.experiment = dict(self.raw.get("experiment", {}))
        self.theme = colors.normalize(self.raw.get("theme", "dark"))
        # Cylinder stock belongs to this application session, never to config.
        if "gas_cylinders" in self.raw:
            self.raw.pop("gas_cylinders")
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(json.dumps(self.raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            temporary.replace(self.path)
        self.fluid_profiles: dict[str, dict[str, dict[str, Any]]] = {
            str(serial): {str(slot): dict(profile) for slot, profile in slots.items() if isinstance(profile, dict)}
            for serial, slots in raw_profiles.items() if isinstance(slots, dict)
        }

    def save_theme(self, name) -> None:
        updated = {**self.raw, "theme": colors.normalize(name)}
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(self.path)
        self.raw, self.theme = updated, updated["theme"]

    def save_roles(self, roles: dict[str, str]) -> None:
        self.raw["roles"] = roles
        self.path.write_text(json.dumps(self.raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self.roles = dict(roles)

    def save_role_overrides(self, overrides) -> None:
        updated = {**self.raw, "role_overrides": dict(overrides)}
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(self.path)
        self.raw, self.role_overrides = updated, dict(overrides)

    def save_device_modes(self, device_modes: dict[str, str]) -> None:
        self.raw["device_modes"] = device_modes
        self.path.write_text(json.dumps(self.raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self.device_modes = dict(device_modes)

    def save_arduino(self, settings: dict[str, Any]) -> None:
        self.arduino = dict(settings)
        self.raw["arduino"] = self.arduino
        self.path.write_text(json.dumps(self.raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def save_experiment(self, settings: dict[str, Any]) -> None:
        self.experiment = dict(settings)
        self.raw["experiment"] = self.experiment
        self.path.write_text(json.dumps(self.raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class SerialService(threading.Thread):
    """The only thread that opens COM ports and talks ProPar to EL-FLOW units."""

    def __init__(self, serial: dict[str, Any], discovery: dict[str, Any], events: queue.Queue[tuple[str, Any]]):
        super().__init__(daemon=True)
        self.serial, self.discovery, self.events = serial, discovery, events
        self.commands: queue.Queue[ServiceCommand] = queue.Queue()
        self.stopping = threading.Event()
        self.clients: dict[str, propar.instrument] = {}
        self.devices: dict[str, DeviceInfo] = {}
        self.blocked_ports_until: dict[str, float] = {}
        self.reported_port_errors: dict[str, str] = {}
        self.port_failures: dict[str, int] = {}
        self.missing_port_scans: dict[str, int] = {}
        # Ports are deliberately opt-in.  Listing USB COM devices is harmless;
        # opening every one of them is not, especially with two adapters on a hub.
        self.connected_ports: set[str] = set()

    def _log(self, message: str) -> None:
        self.events.put(("connection_log", f"{time.strftime('%H:%M:%S')}  {message}"))

    def _discard_client(self, port: str) -> None:
        """Close a failed client and clear ProPar's module-global port cache."""
        client = self.clients.pop(port, None)
        if client is not None:
            try:
                client.master.stop()
            except Exception:
                pass
        # propar.instrument reuses this global cache. Leaving a stopped master
        # here makes a reconnected USB adapter look permanently unavailable.
        propar._PROPAR_MASTERS.pop(port, None)

    def _client(self, port: str, timeout: float) -> propar.instrument:
        client = self.clients.get(port)
        if client is None:
            # EL-FLOW Prestige uses address 0x80 for a directly connected
            # local RS232 instrument; ProPar handles the serial framing.
            client = propar.instrument(port, address=0x80, baudrate=self.serial["baudrate"])
            self.clients[port] = client
        client.master.response_timeout = timeout
        return client

    @staticmethod
    def _read(client: propar.instrument, parameter: int, action: str) -> Any:
        value = client.readParameter(parameter)
        if value is None:
            raise IOError(f"{action}: no ProPar response")
        return value

    def _probe(self, client: propar.instrument, port: str) -> DeviceInfo:
        serial_number = str(self._read(client, SERIAL_NUMBER, "serial number")).strip()
        if not serial_number:
            raise ValueError("not a recognizable Bronkhorst serial number")
        model = str(self._read(client, MODEL, "model")).strip()
        measured = float(self._read(client, FMEASURE, "flow"))
        try:
            capacity = float(self._read(client, CAPACITY, "capacity"))
            unit = str(self._read(client, CAPACITY_UNIT, "capacity unit")).strip() or "device unit"
            if not math.isfinite(capacity) or capacity <= 0:
                capacity = None
        except Exception:
            capacity, unit = None, "device unit"
        # These are stored parameters of the active fluid set, not live pressure
        # readings.  They are nevertheless essential for interpreting a volume
        # flow in the unit selected on the instrument.
        try:
            fluid_name = str(self._read(client, FLUID_NAME, "fluid name")).strip() or "Unknown"
        except Exception:
            fluid_name = "Unknown"
        try:
            fluidset_index = int(self._read(client, FLUIDSET_INDEX, "fluid-set index"))
            if not 0 <= fluidset_index <= 7:
                fluidset_index = None
        except Exception:
            fluidset_index = None
        # An unsupported optional condition must not erase the actual gas name.
        inlet = self._optional_flow(client, INLET_PRESSURE)
        outlet = self._optional_flow(client, OUTLET_PRESSURE)
        temperature = self._optional_flow(client, FLUID_TEMPERATURE)
        reference = self._optional_flow(client, REFERENCE_PRESSURE)
        return DeviceInfo(
            serial_number, model or "EL-FLOW Prestige", port, 0x80, capacity, unit, measured,
            fluid_name, fluidset_index, inlet, outlet, temperature, reference,
            setpoint_flow=self._optional_flow(client, FSETPOINT),
        )

    def _optional_flow(self, client: propar.instrument, parameter: int) -> float | None:
        try:
            value = float(self._read(client, parameter, "flow readback"))
            return value if math.isfinite(value) else None
        except Exception:
            return None

    def _candidate_ports(self) -> list[str]:
        return sorted(self.connected_ports)

    def _connect_port(self, port: str) -> None:
        available = {item.device for item in list_ports.comports()}
        if port not in available:
            raise ConnectionError(f"{port} is no longer present in Windows")
        self._log(f"CONNECT requested for {port}; opening ProPar at {self.serial['baudrate']} baud.")
        self.blocked_ports_until.pop(port, None)
        self.port_failures.pop(port, None)
        self._discard_client(port)
        self.connected_ports.add(port)
        try:
            client = self._client(port, max(0.5, self.discovery.get("probe_timeout_s", 0.5)))
            for attempt in range(3):
                try:
                    device = self._probe(client, port)
                    break
                except Exception as exc:
                    self._log(f"CONNECT {port}: попытка {attempt + 1}/3 — {type(exc).__name__}: {exc}")
                    if attempt == 2:
                        raise
                    time.sleep(0.25)
            previous = self.devices.get(device.serial_number)
            if previous is not None and previous.port != port:
                raise ConnectionError("Этот серийный номер уже подключён через другой порт")
        except Exception:
            self.connected_ports.discard(port)
            self._discard_client(port)
            raise
        self.devices[device.serial_number] = device
        self.events.put(("devices", list(self.devices.values())))
        self._log(f"CONNECTED {port}: serial {device.serial_number}; {device.model}; gas {device.fluid_name}.")

    def _disconnect_port(self, port: str) -> None:
        self.connected_ports.discard(port)
        self._discard_client(port)
        self.port_failures.pop(port, None)
        for serial_number, device in list(self.devices.items()):
            if device.port == port:
                self.devices.pop(serial_number, None)
        self.events.put(("devices", list(self.devices.values())))
        self._log(f"DISCONNECTED {port} by operator.")

    def _scan(self) -> None:
        # Keep a previously identified MFC through a few transient misses.
        # USB hubs can briefly reorder/reset FTDI ports while another adapter
        # is plugged in; dropping the row on the first miss is misleading.
        found: dict[str, DeviceInfo] = dict(self.devices)
        ports = self._candidate_ports()
        now = time.monotonic()
        active_ports = set(ports)
        for serial_number, device in list(found.items()):
            if device.port not in active_ports:
                misses = self.missing_port_scans.get(serial_number, 0) + 1
                self.missing_port_scans[serial_number] = misses
                if misses >= 3:
                    found.pop(serial_number, None)
            else:
                self.missing_port_scans.pop(serial_number, None)
        for port in ports:
            if now < self.blocked_ports_until.get(port, 0):
                continue
            try:
                client = self._client(port, self.discovery["probe_timeout_s"])
            except (PermissionError, OSError, ConnectionError) as exc:
                # Do not hammer a port owned by FlowSuite/a serial monitor or a
                # second program instance. Try again after a short cooldown.
                message = f"{port} is busy or access is denied: close FlowSuite/serial monitor or another copy of this program. Retrying in 10 s."
                self.blocked_ports_until[port] = now + 10
                if self.reported_port_errors.get(port) != message:
                    self.reported_port_errors[port] = message
                    self.events.put(("port_warning", message))
                    self._log(f"{port}: open failed — {exc}")
                continue
            if port in self.reported_port_errors:
                del self.reported_port_errors[port]
                self.events.put(("port_recovered", f"{port} is available again."))
            try:
                device = self._probe(client, port)
                # A verified response on this port replaces any stale device
                # record that referenced the same COM name.
                for serial_number, old_device in list(found.items()):
                    if old_device.port == port and serial_number != device.serial_number:
                        found.pop(serial_number, None)
                found[device.serial_number] = device
                self.port_failures.pop(port, None)
                if device.serial_number not in self.devices:
                    self._log(f"{port}: identification reply — serial {device.serial_number}, gas {device.fluid_name}.")
            except Exception as exc:
                failures = self.port_failures.get(port, 0) + 1
                self.port_failures[port] = failures
                if failures == 1:
                    self._log(f"{port}: ProPar identification failed — {type(exc).__name__}: {exc}")
                for serial_number, old_device in list(found.items()):
                    if old_device.port == port:
                        found[serial_number] = replace(old_device, measured_flow=None, setpoint_flow=None)
                # Recreate the serial object only after repeated failures.
                if failures >= 3:
                    self._log(f"{port}: {failures} identification failures; recreating the ProPar session.")
                    self._discard_client(port)
                continue
        for port in list(self.clients):
            if port not in ports:
                self._discard_client(port)
        self.devices = found
        self.events.put(("devices", list(found.values())))

    def _poll(self) -> None:
        refreshed: dict[str, DeviceInfo] = {}
        for serial_number, device in self.devices.items():
            try:
                client = self._client(device.port, self.serial["timeout_s"])
                flow = self._optional_flow(client, FMEASURE)
                setpoint = self._optional_flow(client, FSETPOINT)
                refreshed[serial_number] = replace(device, measured_flow=flow, setpoint_flow=setpoint)
            except Exception:
                refreshed[serial_number] = replace(device, measured_flow=None, setpoint_flow=None)
        self.devices = refreshed
        self.events.put(("devices", list(refreshed.values())))

    def _apply(self, setpoints: dict[str, float]) -> None:
        for serial_number, value in setpoints.items():
            device = self.devices.get(serial_number)
            if device is None:
                raise ConnectionError(f"Device {serial_number} is not connected")
            if not math.isfinite(value) or value < 0:
                raise ValueError("Flow must be finite and non-negative")
            if value and device.capacity is None:
                raise ValueError(f"Capacity for {serial_number} could not be read; writes are blocked")
            if value and (device.fluidset_index is None or device.fluid_name.casefold() in ("", "unknown")):
                raise ValueError(f"Gas profile for {serial_number} could not be read; non-zero flow is blocked")
            if value and value > device.capacity + 1e-7:
                raise ValueError(f"{serial_number}: {value:g} exceeds {device.capacity:g} {device.unit}")
            if not self._client(device.port, self.serial["timeout_s"]).writeParameter(FSETPOINT, value):
                raise IOError(f"write setpoint to {serial_number} was not acknowledged")

    def _activate_fluidset(self, fluidsets: dict[str, int]) -> None:
        for serial_number, fluidset in fluidsets.items():
            device = self.devices.get(serial_number)
            if device is None:
                raise ConnectionError(f"Device {serial_number} is not connected")
            if type(fluidset) is not int or not 0 <= fluidset <= 7:
                raise ValueError("Fluid-set slot must be an integer from 0 to 7")
            client = self._client(device.port, self.serial["timeout_s"])
            if str(self._read(client, SERIAL_NUMBER, "serial number")).strip() != serial_number:
                raise ConnectionError("Device identity changed; reconnect the MFC")
            setpoint = self._optional_flow(client, FSETPOINT)
            if setpoint is None or setpoint != 0:
                raise ValueError("Set zero flow and wait for its readback before changing profile")
            try:
                # The ONLY profile write: select an existing instrument slot.
                if not client.writeParameter(FLUIDSET_INDEX, fluidset):
                    raise IOError(f"fluid-set activation for {serial_number} was not acknowledged")
                refreshed = self._probe(client, device.port)
                if (refreshed.serial_number != serial_number or refreshed.fluidset_index != fluidset
                        or refreshed.fluid_name.casefold() in ("", "unknown") or refreshed.capacity is None):
                    raise IOError("Instrument did not confirm the profile, gas and capacity")
                self.devices[serial_number] = refreshed
            except Exception:
                # An ACK may be lost after a real switch. Never keep the old range.
                self.devices[serial_number] = replace(device, capacity=None, fluidset_index=None, fluid_name="Unknown")
                raise
            finally:
                self.events.put(("devices", list(self.devices.values())))

    def _profile_snapshot(self, client, device, *, conditions=True):
        """Read profile metadata independently of transient live-flow replies."""
        identity = str(self._read(client, SERIAL_NUMBER, "serial number")).strip()
        if identity != device.serial_number:
            raise ValueError("Device identity changed while reading profiles")
        setpoint = float(self._read(client, FSETPOINT, "setpoint"))
        if setpoint != 0:
            raise ValueError("Setpoint changed while reading profiles; zero is required")
        slot = int(self._read(client, FLUIDSET_INDEX, "fluid-set index"))
        if not 0 <= slot <= 7:
            raise IOError("Invalid fluid-set index")
        gas = str(self._read(client, FLUID_NAME, "fluid name")).strip() or "Unknown"
        capacity = float(self._read(client, CAPACITY, "capacity"))
        unit = str(self._read(client, CAPACITY_UNIT, "capacity unit")).strip()
        if not math.isfinite(capacity) or not unit:
            raise IOError("Invalid profile capacity or unit")
        metadata = dict(fluidset_index=slot, fluid_name=gas, capacity=capacity if capacity > 0 else None,
                        unit=unit, setpoint_flow=setpoint, measured_flow=None)
        if conditions:
            metadata.update(inlet_pressure_bar_a=self._optional_flow(client, INLET_PRESSURE),
                            outlet_pressure_bar_a=self._optional_flow(client, OUTLET_PRESSURE),
                            fluid_temperature_c=self._optional_flow(client, FLUID_TEMPERATURE),
                            reference_pressure_bar_a=self._optional_flow(client, REFERENCE_PRESSURE))
        return replace(device, **metadata)

    def _select_profile_snapshot(self, client, device, slot):
        acknowledged = client.writeParameter(FLUIDSET_INDEX, slot)
        previous, current, error = None, None, None
        for attempt in range(4):
            # Selecting a fluid set is not necessarily synchronous with the ACK.
            time.sleep(0.15)
            try:
                current = self._profile_snapshot(client, device, conditions=False)
                signature = (current.fluidset_index, current.fluid_name, current.capacity, current.unit)
                if current.fluidset_index == slot and signature == previous:
                    return replace(current,
                        inlet_pressure_bar_a=self._optional_flow(client, INLET_PRESSURE),
                        outlet_pressure_bar_a=self._optional_flow(client, OUTLET_PRESSURE),
                        fluid_temperature_c=self._optional_flow(client, FLUID_TEMPERATURE),
                        reference_pressure_bar_a=self._optional_flow(client, REFERENCE_PRESSURE))
                previous = signature
                error = IOError(f"слот {slot}: переключение ещё не подтверждено")
            except (IOError, TypeError, OverflowError) as exc:
                error = exc
                current, previous = None, None
        if not acknowledged and current is not None and current.fluidset_index != slot:
            return None  # Explicitly rejected; a different profile remains active.
        raise IOError(f"Слот {slot}: не удалось прочитать профиль: {error}")

    def _read_profiles(self, serial_number: str):
        """Enumerate existing slots at zero setpoint, always restore the initial slot.

        The public ProPar parameters describe the active fluid set, so this is
        an explicit operator action, never part of discovery or polling.
        """
        device = self.devices.get(serial_number)
        if device is None:
            raise ConnectionError(f"Device {serial_number} is not connected")
        client = self._client(device.port, self.serial["timeout_s"])
        original = self._profile_snapshot(client, device)
        if (original.fluidset_index is None or original.setpoint_flow != 0 or original.capacity is None
                or original.fluid_name.casefold() in ("", "unknown")):
            raise ValueError("Read profiles only at a confirmed zero setpoint and known initial profile")
        profiles = {original.fluidset_index: original}
        states, errors = {}, {}
        try:
            for slot in range(8):
                if self._optional_flow(client, FSETPOINT) != 0:
                    raise ValueError("Setpoint changed while reading profiles")
                self.events.put(("profile_slot", (serial_number, slot, None, "Чтение…")))
                try:
                    current = self._select_profile_snapshot(client, device, slot)
                    if current is None:
                        state = "Недоступен"
                    elif current.capacity is None or current.fluid_name.casefold() in ("", "unknown"):
                        state = "Не заполнен"
                    else:
                        profiles[slot] = current
                        state = "Прочитан"
                except IOError as exc:
                    # One failed slot must not discard all successfully read
                    # profiles. Mark it explicitly rather than calling it empty.
                    current, state = None, "Ошибка чтения"
                    errors[slot] = str(exc)
                    self._log(f"PROFILE {serial_number}: {exc}")
                states[slot] = state
                self.events.put(("profile_slot", (serial_number, slot, profiles.get(slot), state)))
                self._log(f"PROFILE {serial_number}: слот {slot} — {profiles[slot].fluid_name if slot in profiles else state}")
        finally:
            try:
                restored = self._select_profile_snapshot(client, device, original.fluidset_index)
                if (restored is None or restored.serial_number != serial_number or restored.fluidset_index != original.fluidset_index
                        or restored.capacity is None or restored.fluid_name.casefold() in ("", "unknown")
                        or restored.fluid_name != original.fluid_name or restored.unit != original.unit
                        or restored.capacity != original.capacity
                        or restored.setpoint_flow != 0):
                    raise IOError("Initial profile and zero setpoint not confirmed after profile reading")
                self.devices[serial_number] = restored
                self._log(f"PROFILE {serial_number}: исходный профиль {original.fluidset_index} восстановлен")
            except Exception as exc:
                self.devices[serial_number] = replace(device, capacity=None, fluidset_index=None, fluid_name="Unknown")
                raise IOError(f"Не удалось восстановить исходный профиль: {exc}") from exc
            finally:
                self.events.put(("devices", list(self.devices.values())))
        return {"profiles": profiles, "states": states, "errors": errors}

    def _handle(self, command: ServiceCommand) -> None:
        self._log(f"COMMAND {command.name}: {command.payload or {}}")
        try:
            if command.name == "set":
                self._apply(command.payload or {})
            elif command.name == "zero":
                self._apply({serial: 0.0 for serial in (command.payload or {})})
            elif command.name == "activate_fluidset":
                self._activate_fluidset(command.payload or {})
            elif command.name == "read_profiles":
                command.result = self._read_profiles(str((command.payload or {}).get("serial", "")))
            elif command.name == "connect_port":
                self._connect_port(str((command.payload or {}).get("port", "")))
            elif command.name == "disconnect_port":
                self._disconnect_port(str((command.payload or {}).get("port", "")))
            elif command.name == "stop":
                self.stopping.set()
            else:
                raise ValueError(f"Unknown command {command.name}")
            self._log(f"OK {command.name}")
        except Exception as exc:
            command.error = exc
            self._log(f"ERROR {command.name}: {exc}")
        finally:
            if command.done:
                command.done.set()

    def submit(self, name: str, payload: dict[str, Any] | None, timeout_s: float = 5) -> Any:
        done = threading.Event()
        command = ServiceCommand(name, payload, done)
        self.commands.put(command)
        if not done.wait(timeout_s):
            raise TimeoutError(f"Timed out waiting for {name}")
        if command.error:
            raise command.error
        return command.result

    def run(self) -> None:
        next_scan = next_poll = 0.0
        try:
            while not self.stopping.is_set():
                now = time.monotonic()
                if now >= next_scan:
                    self._scan()
                    next_scan = now + self.discovery["scan_interval_s"]
                if now >= next_poll:
                    self._poll()
                    next_poll = now + 0.5
                try:
                    self._handle(self.commands.get(timeout=0.05))
                except queue.Empty:
                    pass
        finally:
            for port in list(self.clients):
                self._discard_client(port)

    def shutdown(self) -> None:
        self.commands.put(ServiceCommand("stop"))


class ArduinoNMRService(threading.Thread):
    """Owns the Arduino COM port and implements a correlated TTL handshake.

    Protocol deliberately uses printable newline-delimited messages so it can
    be inspected in Arduino Serial Monitor:
      PC -> Arduino:  TRIGGER <run-id> <point>
      Arduino -> PC:  TRIGGERED <run-id> <point>
      Arduino -> PC:  NMR_DONE <run-id> <point>
    A point is accepted only after the matching TRIGGERED and NMR_DONE lines.
    """

    def __init__(self, settings: dict[str, Any], events: queue.Queue[tuple[str, Any]]):
        super().__init__(daemon=True)
        self.settings = dict(settings)
        self.events = events
        self.commands: queue.Queue[ArduinoCommand] = queue.Queue()
        self.stopping = threading.Event()
        self.port: serial.Serial | None = None
        self.ready = False
        self.relay_capable = False
        self.relay_selection_capable = False
        self.last_keepalive = 0.0

    def _log(self, message: str) -> None:
        self.events.put(("arduino_log", f"{time.strftime('%H:%M:%S')}  ARDUINO: {message}"))

    def _status(self, message: str) -> None:
        self.events.put(("arduino_status", message))

    def _close_port(self) -> None:
        self.ready = False
        self.relay_capable = False
        self.relay_selection_capable = False
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
        self.port = None

    def _read_line(self) -> str | None:
        if self.port is None:
            return None
        raw = self.port.readline()
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace").strip()

    def _write_line(self, line: str) -> None:
        if self.port is None or not self.port.is_open:
            raise ConnectionError("Arduino COM port is not open")
        self.port.write((line + "\n").encode("ascii"))
        self.port.flush()
        self._log(f"> {line}")

    def _check_cancelled(self, cancel_event=None) -> None:
        if self.stopping.is_set() or (cancel_event is not None and cancel_event.is_set()):
            raise InterruptedError("Восстановление/проверка Arduino остановлена оператором")

    def _connect(self, settings: dict[str, Any], cancel_event=None, deadline: float | None = None, require_identity=False) -> None:
        port = str(settings.get("port", "")).strip()
        if not port:
            raise ValueError("Choose an Arduino COM port")
        baudrate = int(settings.get("baudrate", 115200))
        startup_timeout = float(settings.get("startup_timeout_s", 8.0))
        self._check_cancelled(cancel_event)
        self._close_port()
        self._status(f"Подключение Arduino: {port}, {baudrate} бод…")
        self._log(f"Opening {port} at {baudrate} baud.")
        self.port = serial.Serial(port=port, baudrate=baudrate, timeout=0.1, write_timeout=1)
        self.settings = {**self.settings, **{key: value for key, value in settings.items() if not key.startswith('_')}, "port": port, "baudrate": baudrate}
        startup_deadline = time.monotonic() + startup_timeout
        if deadline is not None:
            startup_deadline = min(startup_deadline, deadline)
        while time.monotonic() < startup_deadline:
            self._check_cancelled(cancel_event)
            line = self._read_line()
            if line is None:
                continue
            self._log(f"< {line}")
            if line == "CAPABILITIES NMR RELAYS_D4_D5":
                self.relay_capable = True
            if line == "CAPABILITY RELAY_MASK":
                self.relay_selection_capable = True
            if line == ARDUINO_READY and (not require_identity or (self.relay_capable and self.relay_selection_capable)):
                self.ready = True
                self._status(f"Arduino готова · {port}")
                return
        self._close_port()
        raise TimeoutError(f"Arduino did not send '{ARDUINO_READY}' within {startup_timeout:g} s")

    def _auto_connect(self, payload):
        settings = payload["settings"]
        cancel = payload.get("cancel_event")
        ports = candidate_ports(list_ports.comports(), arduino=True, exclude=payload.get("exclude_ports", ()),
                                include_non_usb=payload.get("include_non_usb", False), preferred=self.settings.get("port", ""))
        for port in ports:
            self._check_cancelled(cancel)
            self._status(f"Поиск Arduino: проверяю {port}…")
            try:
                self._connect({**settings, "port": port}, cancel_event=cancel, require_identity=True)
                return dict(self.settings)
            except InterruptedError:
                self._close_port()
                raise
            except Exception:
                self._close_port()
                self._log(f"{port}: прошивка PHIP Control не подтверждена; порт освобождён.")
        raise ConnectionError("Arduino с прошивкой PHIP Control не найдена. Проверьте USB, прошивку и свободен ли порт.")

    def _off_checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Catch delayed USB/reset faults after OFF, then require a fresh ACK.

        This command never energizes a relay and never issues a TTL trigger.
        Recovery is only requested at t1, t4 or the final OFF boundary.
        """
        cancel_event = payload.get("cancel_event")
        deadline = payload.get("deadline", float("inf"))
        settle_until = time.monotonic() + ARDUINO_OFF_SETTLE_S
        while time.monotonic() < settle_until:
            self._check_cancelled(cancel_event)
            if time.monotonic() >= deadline:
                raise TimeoutError("Истекло время восстановления Arduino")
            if not self.ready:
                raise ConnectionError("Arduino потеряла готовность после OFF")
            self._keepalive()
            line = self._read_line()
            if line:
                self._log(f"< {line}")
                self._check_board_fault(line)
        self._check_cancelled(cancel_event)
        result = self._set_valves({"switched": False, "relay_mask": 3,
                                   "cancel_event": cancel_event, "deadline": deadline})
        self._check_cancelled(cancel_event)
        return result

    def _recover_off(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Bounded reconnect to the existing port, ending with confirmed all-OFF."""
        cancel_event = payload.get("cancel_event")
        # An absolute deadline also prevents a delayed queued command from
        # reconnecting after its caller has already timed out.
        deadline = payload["deadline"]
        policy = ArduinoRecoveryPolicy(payload.get("max_attempts", 3), payload.get("retry_interval_s", 1.0))
        offset = payload.get("attempt_offset", 0)
        total_limit = offset + policy.attempts
        cycle_label = f"цикл {payload['point']}" if "point" in payload else "текущий цикл"
        settings = dict(self.settings)
        attempt = 0
        self._close_port()
        try:
            while attempt < policy.attempts and time.monotonic() < deadline:
                self._check_cancelled(cancel_event)
                # Let Windows/USB finish re-enumeration before the first open,
                # not just between failed opens. Never shorten this cooldown.
                if deadline - time.monotonic() < policy.interval_s:
                    raise TimeoutError("Недостаточно времени для полной паузы перед подключением Arduino")
                self._log(f"Жду {policy.interval_s:g} с перед подключением к Arduino ({cycle_label}, попытка {offset + attempt + 1}/{total_limit}).")
                wait_event = self.stopping if cancel_event is None else cancel_event
                wait_event.wait(policy.interval_s)
                self._check_cancelled(cancel_event)
                if time.monotonic() >= deadline:
                    raise TimeoutError("Истекло время ожидания подключения Arduino")
                attempt += 1
                self._log(f"Пробую подключиться к Arduino: {settings.get('port')}, {cycle_label}, попытка {offset + attempt}/{total_limit}.")
                try:
                    self._connect(settings, cancel_event=cancel_event, deadline=deadline)
                    if not self.relay_capable or not self.relay_selection_capable:
                        raise RuntimeError("После переподключения нет поддержки реле RELAY_MASK; продолжение запрещено")
                    self._set_valves({"switched": False, "relay_mask": 3,
                                      "cancel_event": cancel_event, "deadline": deadline})
                    result = self._off_checkpoint(payload)
                    self._check_cancelled(cancel_event)
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Истекло время восстановления Arduino")
                    self._log("Восстановление завершено: READY и OFF обоих реле подтверждены.")
                    return {**result, "attempts_used": attempt}
                except InterruptedError:
                    raise
                except (OSError, TimeoutError) as exc:
                    self._log(f"Попытка восстановления не удалась: {exc}")
                    self._close_port()
            self._check_cancelled(cancel_event)
            raise TimeoutError(f"Не удалось подключиться к Arduino: выполнено {attempt} из {policy.attempts} оставшихся попыток; эксперимент остановлен")
        except Exception:
            self._close_port()
            raise

    def _keepalive(self) -> None:
        if self.ready and self.relay_capable and time.monotonic() - self.last_keepalive >= 1:
            # Do not flood the GUI log with routine watchdog traffic.
            if self.port is None or not self.port.is_open:
                raise ConnectionError("Arduino COM port is not open")
            self.port.write(b"KEEPALIVE\n")
            self.last_keepalive = time.monotonic()

    def _check_board_fault(self, line: str) -> None:
        if line == "READY" or line.startswith(("BOOT", "FAILSAFE")):
            self.ready = False
            self.events.put(("valve_status", (0, None, None)))
            raise ConnectionError("Arduino перезапустилась или потеряла связь. Подключите её заново; реле переведены прошивкой в OFF.")

    def _set_valves(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.ready or not self.relay_capable:
            raise ConnectionError("Нужна готовая Arduino с новой прошивкой TTL + реле D4/D5")
        switched = bool(payload["switched"])
        relay_mask = payload.get("relay_mask", 3)
        if type(relay_mask) is not int or relay_mask not in (1, 2, 3):
            raise ValueError("Недопустимый выбор реле")
        if not self.relay_selection_capable and (switched or relay_mask != 3):
            raise ConnectionError("Обновите прошивку Arduino: требуется поддержка выбора реле (RELAY_MASK)")
        token = uuid4().hex[:16]
        state = "ON" if switched else "OFF"
        selection = f" {relay_mask}" if self.relay_selection_capable else ""
        cancel_event = payload.get("cancel_event")
        if cancel_event is not None:
            self._check_cancelled(cancel_event)
        deadline = min(time.monotonic() + 3, payload.get("deadline", float("inf")))
        if time.monotonic() >= deadline:
            raise TimeoutError("Истекло время команды OFF/восстановления Arduino")
        self._write_line(f"VALVES {token} {state}{selection}")
        while time.monotonic() < deadline:
            if cancel_event is not None:
                self._check_cancelled(cancel_event)
            self._keepalive()
            line = self._read_line()
            if not line:
                continue
            self._log(f"< {line}")
            self._check_board_fault(line)
            fields = line.split()
            if len(fields) >= 3 and fields[1] == token:
                if fields[0] == "ERROR":
                    raise RuntimeError(f"Arduino: {line}")
                if fields[0] == "VALVES_ACK":
                    expected = [state, str(relay_mask)] if self.relay_selection_capable else [state]
                    if fields[2:] != expected:
                        raise RuntimeError("Arduino подтвердила другое состояние реле")
                    self._log(f"Реле: {state}, выбор={relay_mask} подтверждено Arduino.")
                    return {"switched": switched, "relay_mask": relay_mask}
        # Never enqueue a second command behind an unacknowledged ON command.
        # Worker-side timeout is shorter than the submit() timeout.
        raise TimeoutError("Нет подтверждения переключения реле D4/D5")

    def _trigger_and_wait(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.ready:
            raise ConnectionError("Arduino is not READY; connect it before starting automatic-arduino")
        run_id = str(payload["run_id"])
        point = int(payload["point"])
        cancel_event = payload.get("cancel_event")
        timeout_s = float(payload.get("timeout_s", self.settings["spectrum_timeout_s"]))
        token = f"{run_id} {point}"
        self._write_line(f"TRIGGER {token}")
        self._status(f"Точка {point}: команда запуска отправлена. Ожидание подтверждения Arduino.")
        acknowledged = False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self._keepalive()
            if cancel_event is not None and cancel_event.is_set():
                try:
                    self._write_line(f"ABORT {token}")
                except Exception:
                    pass
                raise InterruptedError("Stopped while waiting for NMR acquisition TTL")
            line = self._read_line()
            if line is None:
                continue
            self._log(f"< {line}")
            self._check_board_fault(line)
            fields = line.split()
            if len(fields) < 3:
                continue
            kind, received_run, received_point = fields[:3]
            if received_run != run_id or received_point != str(point):
                self._log(f"Ignoring stale or foreign Arduino message for {received_run} {received_point}.")
                continue
            if kind == ARDUINO_TRIGGERED:
                acknowledged = True
                self._log(f"Точка {point}: Arduino подтвердила отправку TTL на ЯМР (D8).")
                self._status(f"Точка {point}: TTL отправлен. Ожидание ответа ЯМР, до {timeout_s:g} с.")
            elif kind == ARDUINO_NMR_DONE:
                if not acknowledged:
                    raise RuntimeError("Received NMR_DONE before matching TRIGGERED acknowledgement")
                self._log(f"Точка {point}: получен ответный TTL от ЯМР (D2). Запись спектра подтверждена.")
                self._status(f"Точка {point}: получен ответ ЯМР, спектр записан.")
                return {"run_id": run_id, "point": point}
            elif kind == "ERROR":
                raise RuntimeError(f"Arduino reported ERROR for point {point}")
        try:
            self._write_line(f"ABORT {token}")
        except Exception:
            pass
        raise TimeoutError(f"Point {point}: no matching NMR_DONE TTL within {timeout_s:g} s")

    def _handle(self, command: ArduinoCommand) -> None:
        try:
            if command.name == "connect":
                settings = command.payload or {}
                self._connect(settings, cancel_event=settings.get("_cancel_event"))
            elif command.name == "connect_auto":
                command.result = self._auto_connect(command.payload or {})
            elif command.name == "trigger":
                command.result = self._trigger_and_wait(command.payload or {})
            elif command.name == "valves":
                command.result = self._set_valves(command.payload or {})
            elif command.name == "off_checkpoint":
                command.result = self._off_checkpoint(command.payload or {})
            elif command.name == "recover_off":
                command.result = self._recover_off(command.payload or {})
            elif command.name == "disconnect":
                if self.ready and self.relay_capable:
                    self._set_valves({"switched": False})
                self._close_port()
                self._status("Arduino отключена.")
            elif command.name == "stop":
                self.stopping.set()
            else:
                raise ValueError(f"Unknown Arduino command {command.name}")
        except Exception as exc:
            command.error = exc
            self._status(f"Ошибка Arduino: {exc}")
            self._log(f"Ошибка команды {command.name}: {exc}")
            if command.name in ("connect", "connect_auto"):
                self._close_port()
            if command.name in ("valves", "off_checkpoint", "recover_off"):
                # Stop renewing the host lease after an unconfirmed relay
                # command. Try OFF once; a broken link times out on the board.
                try:
                    self._write_line(f"VALVES {uuid4().hex[:16]} OFF")
                except Exception:
                    pass
                self.ready = False
                self.events.put(("valve_status", (0, None, None)))
        finally:
            if command.done:
                command.done.set()

    def submit(self, name: str, payload: dict[str, Any] | None = None, timeout_s: float = 12) -> Any:
        done = threading.Event()
        command = ArduinoCommand(name, payload, done)
        self.commands.put(command)
        if not done.wait(timeout_s):
            raise TimeoutError(f"Timed out waiting for Arduino {name}")
        if command.error:
            raise command.error
        return command.result

    def run(self) -> None:
        try:
            while not self.stopping.is_set():
                try:
                    self._handle(self.commands.get(timeout=0.05))
                except queue.Empty:
                    if self.ready and self.port is not None:
                        try:
                            self._keepalive()
                            line = self._read_line()
                            if line:
                                self._log(f"< {line}")
                                self._check_board_fault(line)
                        except Exception as exc:
                            self.ready = False
                            self.events.put(("valve_status", (0, None, None)))
                            self._status(f"Ошибка связи Arduino: {exc}")
                            self._log(f"Ошибка связи Arduino: {exc}")
        finally:
            if self.ready and self.relay_capable:
                try:
                    self._set_valves({"switched": False})
                except Exception as exc:
                    self._log(f"Не удалось подтвердить OFF при отключении: {exc}")
            self._close_port()

    def shutdown(self) -> None:
        self.commands.put(ArduinoCommand("stop"))


class ExperimentRunner(threading.Thread):
    def __init__(self, service: SerialService, plan: list[ExperimentPoint], h2_serial: str, alkene_serial: str | None, events: queue.Queue[tuple[str, Any]], arduino: ArduinoNMRService | None = None, arduino_timeout_s: float = 180.0, cycle: CycleTiming | None = None, valves: ArduinoValveController | None = None, recover_after_off: bool = False, recovery_policy: ArduinoRecoveryPolicy | None = None, relay_initial_on: bool = False, spectra_per_point: int = 2):
        super().__init__(daemon=True)
        if type(relay_initial_on) is not bool:
            raise ValueError("Начальное состояние реле должно быть ON или OFF")
        if type(spectra_per_point) is not int or spectra_per_point not in (1, 2):
            raise ValueError("Количество спектров на точку: 1 или 2")
        if valves is not None and spectra_per_point != 2:
            raise ValueError("Режим с клапанами требует два спектра на точку")
        self.spectra_per_point = spectra_per_point
        self.service, self.plan, self.h2_serial, self.alkene_serial, self.events = service, plan, h2_serial, alkene_serial, events
        self.arduino, self.arduino_timeout_s = arduino, arduino_timeout_s
        self.cycle, self.valves = cycle, valves
        self.relay_initial_on = relay_initial_on
        self.recover_after_off = recover_after_off
        self.recovery_used = False
        self.recovery_policy = recovery_policy or ArduinoRecoveryPolicy()
        self.recovery_attempts_used = 0
        self.t4_interrupted_points: set[int] = set()
        self.cancelled = threading.Event()
        self.run_id = f"run-{uuid4().hex[:16]}"

    def cancel(self) -> None:
        self.cancelled.set()

    def _wait_delay(self, point: ExperimentPoint, name: str, seconds: float) -> None:
        self.events.put(("cycle_stage", (point.number, name, seconds)))
        started = time.monotonic()
        while True:
            if self.cancelled.is_set():
                raise InterruptedError("Stopped by operator")
            if self.arduino is not None and not getattr(self.arduino, "ready", True):
                raise ConnectionError("Arduino отключилась во время выдержки")
            elapsed = min(time.monotonic() - started, seconds)
            self.events.put(("cycle_progress", (point.number, name, elapsed, seconds)))
            if elapsed >= seconds:
                return
            self.cancelled.wait(min(0.2, seconds - elapsed))

    def _record_spectrum(self, point: ExperimentPoint, spectrum: int) -> None:
        if self.cancelled.is_set():
            raise InterruptedError("Stopped by operator")
        self.events.put(("nmr_trigger_wait", (point, spectrum)))
        # Each acquisition has a different protocol token. A late spectrum-1
        # response cannot acknowledge spectrum 2; the existing sketch is compatible.
        self.arduino.submit(
            "trigger",
            {"run_id": f"{self.run_id}-s{spectrum}", "point": point.number,
             "cancel_event": self.cancelled, "timeout_s": self.arduino_timeout_s},
            timeout_s=self.arduino_timeout_s + 10,
        )
        if self.cancelled.is_set():
            raise InterruptedError("Stopped by operator")
        self.events.put(("spectrum_confirmed", (point, spectrum)))

    def _recover_boundary(self, point: ExperimentPoint, controlled: dict[str, float], stage: str, exc: Exception) -> None:
        if not self.recover_after_off or self.arduino is None or self.valves is None:
            raise exc
        if self.cancelled.is_set():
            raise InterruptedError("Stopped by operator") from exc
        self.events.put(("recovery_status", (point.number, f"Сбой на {stage}: {exc}. Отправка нулевого потока…")))
        # Zero is mandatory even if this cycle's attempt budget is exhausted.
        self.service.submit("zero", controlled)
        remaining = self.recovery_policy.attempts - self.recovery_attempts_used
        if remaining <= 0:
            raise ConnectionError(f"Исчерпаны все попытки подключения к Arduino в цикле {point.number} ({self.recovery_policy.attempts}); эксперимент остановлен") from exc
        if self.cancelled.is_set():
            raise InterruptedError("Stopped by operator")
        policy = ArduinoRecoveryPolicy(remaining, self.recovery_policy.interval_s)
        budget_s = policy.budget_s(float(getattr(self.arduino, "settings", {}).get("startup_timeout_s", 8)))
        self.events.put(("recovery_status", (point.number, f"Нулевая уставка принята MFC. Пауза перед подключением: {policy.interval_s:g} с; осталось попыток в цикле: {remaining}.")))
        result = self.arduino.submit("recover_off", {
            "cancel_event": self.cancelled,
            "deadline": time.monotonic() + budget_s,
            "max_attempts": remaining,
            "retry_interval_s": policy.interval_s,
            "attempt_offset": self.recovery_attempts_used,
            "point": point.number,
        }, timeout_s=budget_s + 2)
        if self.cancelled.is_set():
            raise InterruptedError("Stopped by operator")
        if result.get("switched") is not False or result.get("relay_mask") != 3 or not self.arduino.ready:
            raise ConnectionError("Восстановление не подтвердило готовность Arduino и OFF обоих реле")
        used = result.get("attempts_used")
        if type(used) is not int or not 1 <= used <= remaining:
            raise RuntimeError("Некорректный счётчик попыток восстановления Arduino")
        self.recovery_attempts_used += used
        self.recovery_used = True
        self.valves.is_switched = False
        self.events.put(("valve_status", (point.number, False, 3)))
        self.events.put(("recovery_status", (point.number, f"Arduino подключена, оба реле OFF. Использовано попыток в цикле: {self.recovery_attempts_used}/{self.recovery_policy.attempts}.")))

    def _wait_initial_delay(self, point: ExperimentPoint, seconds: float, controlled: dict[str, float]) -> None:
        while True:
            try:
                self._wait_delay(point, "t1", seconds)
                return
            except InterruptedError:
                raise
            except (OSError, TimeoutError) as exc:
                self._recover_boundary(point, controlled, "t1", exc)
                if self.cancelled.is_set():
                    raise InterruptedError("Stopped by operator")
                if self.valves is not None and self.valves.is_switched is not self.relay_initial_on:
                    # Re-establish the designed first-spectrum state BEFORE gas
                    # is reapplied. A failed ON aborts; it is never auto-retried.
                    self.valves.set_switched(self.relay_initial_on, point.number)
                if self.cancelled.is_set():
                    raise InterruptedError("Stopped by operator")
                self.service.submit("set", controlled)
                self.events.put(("recovery_status", (point.number, "Поток задан заново. Выдержка t1 начинается с нуля; TTL ещё не отправлялся.")))

    def _wait_final_delay(self, point: ExperimentPoint, seconds: float, controlled: dict[str, float]) -> bool:
        try:
            self._wait_delay(point, "t4", seconds)
            return False
        except InterruptedError:
            raise
        except (OSError, TimeoutError) as exc:
            self._recover_boundary(point, controlled, "t4", exc)
            # A reset has interrupted the designed relay hold. Never silently
            # treat it as a normal t4 or re-energize a valve after both spectra.
            self.t4_interrupted_points.add(point.number)
            self.events.put(("recovery_status", (point.number, "ВНИМАНИЕ: t4 прервана. Оба спектра уже приняты; реле остаются OFF. Переход к следующей точке без повторной записи спектров.")))
            return True

    def _finish_valve_point(self, point: ExperimentPoint, controlled: dict[str, float], next_point: bool = False) -> None:
        """Called ONLY after both NMR acknowledgements and the full t4 delay."""
        if self.cancelled.is_set():
            raise InterruptedError("Stopped by operator")
        if self.relay_initial_on and next_point:
            # Only a fully completed t4 permits normal ON for the next point.
            # Keep this outside OFF recovery: a failed ON must stop the run.
            self.valves.set_switched(True, point.number)
            return
        try:
            self.valves.set_switched(False, point.number)
            if self.recover_after_off:
                self.events.put(("recovery_status", (point.number, "Проверка связи после OFF (1 с)…")))
                result = self.arduino.submit("off_checkpoint", {"cancel_event": self.cancelled}, timeout_s=5)
                if result != {"switched": False, "relay_mask": 3}:
                    raise RuntimeError("Нет подтверждения OFF обоих реле на границе точки")
        except InterruptedError:
            raise
        except (OSError, TimeoutError) as exc:
            self._recover_boundary(point, controlled, "завершающем OFF", exc)

    def run(self) -> None:
        controlled = {self.h2_serial: 0.0}
        if self.alkene_serial is not None:
            controlled[self.alkene_serial] = 0.0
        completed = False
        try:
            if self.valves is not None and self.arduino is None:
                raise ValueError("Valve mode requires the NMR/Arduino handshake")
            if self.cancelled.is_set():
                raise InterruptedError("Stopped by operator")
            if self.valves is not None:
                self.valves.set_switched(self.relay_initial_on and bool(self.plan), 0)
            for point_index, point in enumerate(self.plan):
                if self.cancelled.is_set():
                    raise InterruptedError("Stopped by operator")
                # One cycle is one plan point (t1, both spectra, t2–t4, boundary).
                # Repeated faults within the same t1 must share this budget.
                self.recovery_attempts_used = 0
                if self.valves is not None and self.valves.is_switched is not self.relay_initial_on:
                    # A recovered/interrupted t4 leaves both outputs OFF.
                    # Apply the first state explicitly at the next point.
                    self.valves.set_switched(self.relay_initial_on, point.number)
                if self.cancelled.is_set():
                    raise InterruptedError("Stopped by operator")
                controlled = {self.h2_serial: point.h2_flow}
                if self.alkene_serial is not None:
                    controlled[self.alkene_serial] = point.alkene_flow
                self.service.submit("set", controlled)
                started = time.monotonic()
                self.events.put(("stage", (point, started)))
                timing = self.cycle or CycleTiming(t1=point.dwell_s)
                self._wait_initial_delay(point, timing.t1, controlled)
                if self.arduino is not None:
                    self._record_spectrum(point, 1)
                    self._wait_delay(point, "t2", timing.t2)
                    if self.valves is not None:
                        if self.cancelled.is_set():
                            raise InterruptedError("Stopped by operator")
                        self.valves.set_switched(not self.relay_initial_on, point.number)
                    if self.spectra_per_point == 2:
                        self._wait_delay(point, "t3", timing.t3)
                        self._record_spectrum(point, 2)
                        t4_interrupted = self._wait_final_delay(point, timing.t4, controlled)
                        if self.valves is not None and not t4_interrupted:
                            self._finish_valve_point(point, controlled, next_point=point_index + 1 < len(self.plan))
                if self.cancelled.is_set():
                    raise InterruptedError("Stopped by operator")
                event = "point_completed_warning" if point.number in self.t4_interrupted_points else "point_completed"
                self.events.put((event, point))
            completed = True
        except Exception as exc:
            self.events.put(("runner_error", str(exc)))
        finally:
            if self.valves is not None and self.valves.is_switched is not False:
                try:
                    self.valves.set_switched(False, 0)
                except Exception as exc:
                    self.events.put(("runner_error", f"Не удалось подтвердить OFF реле: {exc}"))
            try:
                self.service.submit("zero", controlled)
                if completed:
                    warning = (" Внимание: t4 прервана в точках " + ", ".join(map(str, sorted(self.t4_interrupted_points))) + ".") if self.t4_interrupted_points else ""
                    self.events.put(("finished", "План завершён. Приборы приняли команду нулевого потока." + warning))
            except Exception as exc:
                self.events.put(("runner_error", f"Не удалось задать нулевой поток: {exc}"))


class ExperimentPlot(tk.Canvas):
    """Dependency-free step plot of the planned channels and live MFC readings."""

    def __init__(self, master: tk.Misc, height: int = 520):
        super().__init__(master, height=height, background=colors.SURFACE, highlightthickness=1, highlightbackground=colors.BORDER)
        self.plan: list[ExperimentPoint] = []
        self.h2_serial: str | None = None
        self.alkene_serial: str | None = None
        self.devices: dict[str, DeviceInfo] = {}
        self.current_point: int | None = None
        self.bind("<Configure>", lambda _event: self.redraw())

    def set_data(self, plan: list[ExperimentPoint] | None, h2_serial: str | None, alkene_serial: str | None, devices: dict[str, DeviceInfo], current_point: int | None, extra_delay_s: float = 0.0) -> None:
        self.extra_delay_s = extra_delay_s
        self.plan = list(plan or [])
        self.h2_serial, self.alkene_serial = h2_serial, alkene_serial
        self.devices, self.current_point = dict(devices), current_point
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        width, height = max(self.winfo_width(), 420), max(self.winfo_height(), 220)
        if not self.plan:
            self.create_text(width / 2, height / 2, text="Проверьте план эксперимента, чтобы увидеть график.", fill=colors.MUTED, font=("Segoe UI", 11))
            return
        left, right, top, bottom = 68, 24, 62, 70
        chart_width, chart_height = width - left - right, height - top - bottom
        maximum = max(max(point.h2_flow, point.alkene_flow) for point in self.plan)
        maximum = max(1.0, maximum * 1.12)
        primary = self.devices.get(self.h2_serial or "")
        unit = primary.unit if primary is not None else "единицы прибора"
        self.create_text(left, 12, text=f"Поток, {unit}", anchor="w", fill=colors.INK, font=("Segoe UI", 9))
        self.create_line(left, top, left, top + chart_height, fill=colors.MUTED)
        self.create_line(left, top + chart_height, left + chart_width, top + chart_height, fill=colors.MUTED)
        for index in range(5):
            value = maximum * index / 4
            y = top + chart_height - chart_height * index / 4
            self.create_line(left, y, left + chart_width, y, fill=colors.BORDER)
            self.create_text(left - 7, y, text=f"{value:g}", anchor="e", fill=colors.MUTED, font=("Segoe UI", 8))
        count = len(self.plan)
        durations = [point.dwell_s + getattr(self, "extra_delay_s", 0.0) for point in self.plan]
        zero_delays = not any(durations)
        if zero_delays:
            durations = [1.0] * len(self.plan)
        total_time = sum(durations)
        x_for = lambda elapsed: left + chart_width * (elapsed / max(total_time, 1.0))
        y_for = lambda value: top + chart_height - chart_height * value / maximum
        for index in range(5):
            elapsed = total_time * index / 4
            x = x_for(elapsed)
            self.create_line(x, top + chart_height, x, top + chart_height + 4, fill=colors.MUTED)
            self.create_text(x, top + chart_height + 16, text=f"{elapsed:g}", fill=colors.MUTED, font=("Segoe UI", 8))
        axis_label = "Номер точки (все задержки равны нулю)" if zero_delays else getattr(self, "delay_axis_label", "Сумма задержек t1–t4, с · время ЯМР не включено")
        self.create_text(left + chart_width / 2, height - 10, text=axis_label, fill=colors.INK, font=("Segoe UI", 9))
        primary = self.devices.get(self.h2_serial or "")
        primary_label = "Поток MFC" if self.alkene_serial is None else "Поток H₂"
        if self.alkene_serial is None and primary is not None:
            primary_label = f"{primary.serial_number} · заданный поток"
        series: list[tuple[str, str, list[float]]] = [(primary_label, colors.ACCENT, [point.h2_flow for point in self.plan])]
        if self.alkene_serial is not None:
            series.append(("Поток алкена", colors.WARNING, [point.alkene_flow for point in self.plan]))
        for series_index, (label, color, values) in enumerate(series):
            coordinates: list[float] = []
            elapsed = 0.0
            for duration, value in zip(durations, values):
                coordinates.extend((x_for(elapsed), y_for(value), x_for(elapsed + duration), y_for(value)))
                elapsed += duration
            self.create_line(*coordinates, fill=color, width=2)
            legend_x = left + series_index * 145
            self.create_line(legend_x, 38, legend_x + 20, 38, fill=color, width=2)
            self.create_text(legend_x + 25, 38, text=label, anchor="w", fill=colors.INK, font=("Segoe UI", 9))
        if self.current_point is not None and 1 <= self.current_point <= count:
            elapsed = sum(durations[:self.current_point - 1])
            x = x_for(elapsed)
            self.create_line(x, top, x, top + chart_height, fill=colors.ACCENT, dash=(3, 3))
            self.create_text(x + 4, top + 8, text=f"Точка {self.current_point}", anchor="w", fill=colors.ACCENT, font=("Segoe UI", 9))
        readings: list[str] = []
        for serial_number, device in sorted(self.devices.items()):
            measured = "—" if device.measured_flow is None else f"{device.measured_flow:.1f} {device.unit}"
            readings.append(f"{serial_number}: измерено {measured}")
        if readings:
            self.create_text(left, height - 28, text="   |   ".join(readings), anchor="w", fill=colors.ACCENT, font=("Segoe UI", 9))


class ManualFlowCard(ttk.LabelFrame):
    """One persistent editor per serial number; polling never replaces typed input."""

    def __init__(self, master: tk.Misc, serial_number: str, set_flow: Any, zero_flow: Any):
        super().__init__(master, text=f"MFC {serial_number}", padding=8)
        self.flow_var = tk.StringVar(self, value="0")
        self.gas_var = tk.StringVar(self)
        self.unit_var = tk.StringVar(self)
        self.measured_var = tk.StringVar(self)
        self.setpoint_var = tk.StringVar(self)
        self.command_var = tk.StringVar(self, value="Поток из этого окна ещё не задавался")
        ttk.Label(self, textvariable=self.gas_var).pack(anchor="w")
        ttk.Label(self, textvariable=self.measured_var, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(6, 3))
        ttk.Label(self, textvariable=self.setpoint_var).pack(anchor="w")
        row = ttk.Frame(self)
        row.pack(fill="x", pady=(10, 0))
        ttk.Label(row, text="Задать поток:").pack(side="left")
        self.entry = ttk.Entry(row, textvariable=self.flow_var, width=12)
        self.entry.pack(side="left", padx=8)
        self.entry.bind("<Return>", lambda _event: set_flow(serial_number))
        ttk.Label(row, textvariable=self.unit_var).pack(side="left", padx=(0, 12))
        self.set_button = ttk.Button(row, text="Установить", command=lambda: set_flow(serial_number))
        self.set_button.pack(side="left")
        self.zero_button = ttk.Button(row, text="Ноль", command=lambda: zero_flow(serial_number))
        self.zero_button.pack(side="left", padx=8)
        ttk.Label(self, textvariable=self.command_var, wraplength=720).pack(anchor="w", pady=(8, 0))

    def update_device(self, device: DeviceInfo, role: str, mode: str) -> None:
        self.configure(text=f"MFC {device.serial_number} · {device.port}")
        mode_label = "управление потоком"
        self.gas_var.set(f"Газ: {device.fluid_name}   ·   {mode_label}")
        self.unit_var.set(device.unit)
        measured = "нет данных" if device.measured_flow is None else f"{device.measured_flow:.1f} {device.unit}"
        setpoint = "нет данных" if device.setpoint_flow is None else f"{device.setpoint_flow:.1f} {device.unit}"
        self.measured_var.set(f"Текущий поток: {measured}")
        self.setpoint_var.set(f"Заданный поток (ответ прибора): {setpoint}")

    def set_enabled(self, enabled: bool) -> None:
        for widget in (self.entry, self.set_button, self.zero_button):
            widget.configure(state="normal" if enabled else "disabled")


class GasLineApp(GasInventoryUI, tk.Tk):
    def __init__(self, store: ConfigStore):
        configure_taskbar_identity()
        super().__init__()
        self.title(APP_NAME)
        self._application_icon_loaded = apply_window_icon(self)
        self.minsize(780, 540)
        self.geometry(f"{min(1180, self.winfo_screenwidth() - 60)}x{min(820, self.winfo_screenheight() - 100)}")
        self.theme_name = colors.normalize(getattr(store, "theme", "dark"))
        self.theme_var = tk.StringVar(self, value=self.theme_name)
        configure_style(self, self.theme_name)
        self.store, self.events = store, queue.Queue()
        self.devices: dict[str, DeviceInfo] = {}
        self.roles = dict(store.roles)
        self.role_overrides = dict(getattr(store, "role_overrides", {}))
        self.device_modes = {serial: "Set flow" for serial in store.device_modes}
        self.service = SerialService(store.serial, store.discovery, self.events)
        default_arduino = {"port": "", "baudrate": 115200, "spectrum_timeout_s": 180.0, "startup_timeout_s": 8.0}
        self.arduino_settings = {**default_arduino, **getattr(store, "arduino", {})}
        self.arduino = ArduinoNMRService(self.arduino_settings, self.events)
        self.runner: ExperimentRunner | None = None
        self.operation_mode = tk.StringVar(value="automatic-arduino")
        self.operation_mode_hint = tk.StringVar()
        self.available_port_var = tk.StringVar(value="")
        self.arduino_port_var = tk.StringVar(value=AUTO_PORT)
        self.mfc_status_var = tk.StringVar(value="Выберите COM-порт расходомера и нажмите «Подключить MFC»")
        self.mfc_connecting = False
        self.connection_cancel = threading.Event()
        self.arduino_baudrate_var = tk.StringVar(value=str(self.arduino_settings["baudrate"]))
        self.arduino_timeout_var = tk.StringVar(value=str(self.arduino_settings["spectrum_timeout_s"]))
        self.arduino_status_var = tk.StringVar(value="Arduino не подключена.")
        self.arduino_connecting = False
        self.manual_valve_pending = False
        self.manual_valve_cancel: threading.Event | None = None
        self.manual_valve_requires_off = False
        self.manual_valve_status_var = tk.StringVar(value="Состояние реле не подтверждено.")
        self.manual_cards: dict[str, ManualFlowCard] = {}
        self.role_device_var, self.role_var = tk.StringVar(value="Нет приборов"), tk.StringVar(value="Unassigned")
        self.device_mode_var = tk.StringVar(value="Set flow")
        self.device_detail_var = tk.StringVar()
        self.fluidset_var = tk.StringVar(value="")
        self.profile_gas_var = tk.StringVar(value="—")
        self.profile_change_pending = False
        self.available_profiles = {}
        self.profile_slot_states = {}
        self._profile_table_serial = None
        self.profile_status_var = tk.StringVar(value="")
        self.inlet_pressure_var = tk.StringVar(value="")
        self.outlet_pressure_var = tk.StringVar(value="")
        self.fluid_temperature_var = tk.StringVar(value="")
        self.reference_pressure_var = tk.StringVar(value="")
        self.fluid_conditions_var = tk.StringVar(value="Профиль не выбран.")
        self._conditions_snapshot: tuple[Any, ...] | None = None
        saved_design = getattr(store, "experiment", {})
        saved_spectra = str(saved_design.get("spectra_per_point", 2))
        self.spectra_per_point_var = tk.StringVar(value=saved_spectra if saved_spectra in ("1", "2") else "2")
        self.expected_spectrum_var = tk.StringVar(value=str(saved_design.get("expected_spectrum_s", 0)))
        self.total_time_var = tk.StringVar()
        self.remaining_time_var = tk.StringVar(value="")
        self.time_estimate: ExperimentTimeEstimate | None = None
        self.cycle_progress_state = CycleProgress()
        self.cycle_progress_var = tk.StringVar(value="До запуска")
        saved_relay_mask = str(saved_design.get("relay_mask", 1))
        self.relay_selection_var = tk.StringVar(value=saved_relay_mask if saved_relay_mask in RELAY_SELECTION_LABELS else "1")
        self.relay_initial_on_var = tk.BooleanVar(value=saved_design.get("relay_initial_on") is True)
        self.relay_cycle_hint_var = tk.StringVar()
        self.relay_wiring_var = tk.StringVar()
        self.plan_vars = {key: tk.StringVar(value=str(saved_design.get(key, value))) for key, value in {"start": 10, "stop": 150, "step": 10, "ratio": 4}.items()}
        saved_plan_mode = saved_design.get("plan_mode", "range")
        self.plan_mode_var = tk.StringVar(value=saved_plan_mode if saved_plan_mode in ("range", "custom") else "range")
        self.custom_flows_var = tk.StringVar(value=str(saved_design.get("custom_flows", "")))
        self.point_repeats_var = tk.StringVar(value=str(saved_design.get("point_repeats", 1)))
        self.cycle_vars = {key: tk.StringVar(value=str(saved_design.get(key, value))) for key, value in CYCLE_DEFAULTS.items()}
        # The existing gas-plan model calls the initial stabilization time dwell.
        self.plan_vars["dwell"] = self.cycle_vars["t1"]
        self.design_summary_var = tk.StringVar()
        self.design_overview_var = tk.StringVar()
        self.design_status_var = tk.StringVar(value="")
        self.valve_status_var = tk.StringVar(value="Клапан: не используется в этом режиме.")
        self.active_cycle_stage: str | None = None
        self.status_var = tk.StringVar(value="Готово")
        self.port_warning_var = tk.StringVar(value="")
        self.plan_var = tk.StringVar(value="План не проверен")
        self.progress_var = tk.StringVar(value="Эксперимент не запущен.")
        self.active_plan: list[ExperimentPoint] = []
        self.plan_h2_serial: str | None = None
        self.plan_alkene_serial: str | None = None
        self.current_plan_point: int | None = None
        self.graph_window: tk.Toplevel | None = None
        self.flow_plot: ExperimentPlot | None = None
        self.manual_setpoints: dict[str, float] = {}
        self.manual_commands_pending: set[str] = set()
        self._connection_log_lines: list[str] = []
        self.short_logs_var = tk.BooleanVar(value=False)
        self.console_mode_var = tk.StringVar(value="Журнал · все сообщения")
        self._init_gas_inventory()
        self._build()
        self.short_logs_var.trace_add("write", self._refresh_console)
        for variable in {**self.plan_vars, **self.cycle_vars}.values():
            if variable is not self.plan_vars["dwell"]:
                variable.trace_add("write", self._design_changed)
        self.cycle_vars["t1"].trace_add("write", self._design_changed)
        self.relay_selection_var.trace_add("write", self._relay_selection_changed)
        self.relay_initial_on_var.trace_add("write", self._relay_sequence_changed)
        self.plan_mode_var.trace_add("write", self._plan_source_changed)
        self.custom_flows_var.trace_add("write", self._design_changed)
        self.point_repeats_var.trace_add("write", self._design_changed)
        self.spectra_per_point_var.trace_add("write", self._spectra_changed)
        self.expected_spectrum_var.trace_add("write", self._design_changed)
        self._update_design_summary()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.service.start()
        self.arduino.start()
        self._refresh_available_ports()
        self.after(100, self._consume_events)

    def _build(self) -> None:
        build_interface(self)

    def _change_theme(self, _event=None) -> None:
        name = colors.normalize(self.theme_var.get())
        if name == self.theme_name:
            return
        previous = self.theme_name
        configure_style(self, name)
        colors.recolor_widgets(self, previous, name)
        self.theme_name = name
        self.cycle_progress_bar.refresh(force=True)
        self.cycle_diagram.redraw()
        self._redraw_experiment_view()
        try:
            self.store.save_theme(name)
        except (OSError, AttributeError) as exc:
            self.status_var.set("Тема изменена, но не сохранена: " + str(exc))

    def _open_design_window(self) -> None:
        self._update_operation_mode_controls()
        self.design_window.deiconify()
        self.design_window.lift()
        self.cycle_diagram.redraw()

    def _focus_cycle_delay(self, name: str) -> None:
        entry = self.cycle_entries[name]
        entry.focus_set()
        entry.selection_range(0, "end")

    def _current_cycle(self) -> CycleTiming:
        try:
            keys = self._active_delay_keys()
            values = {key: float(var.get().replace(",", ".")) for key, var in self.cycle_vars.items() if key in keys}
        except ValueError as exc:
            raise ValueError("Задержки t1–t4 должны быть числами (в секундах)") from exc
        return CycleTiming(**values)

    def _spectra_per_point(self) -> int:
        if self.operation_mode.get() == "automatic-arduino-valves":
            return 2
        value = self.spectra_per_point_var.get()
        if value not in ("1", "2"):
            raise ValueError("Выберите один или два спектра на точку")
        return int(value)

    def _active_delay_keys(self) -> tuple[str, ...]:
        return ("t1", "t2") if self._spectra_per_point() == 1 else tuple(CYCLE_DEFAULTS)

    def _expected_spectrum_seconds(self) -> float:
        try:
            value = float(self.expected_spectrum_var.get().replace(",", "."))
        except ValueError as exc:
            raise ValueError("Ожидаемое время спектра должно быть числом (0 — не учитывать ЯМР)") from exc
        if not math.isfinite(value) or not 0 <= value <= 86400:
            raise ValueError("Ожидаемое время спектра: от 0 до 86400 с")
        return value

    def _spectra_changed(self, *_args) -> None:
        self._design_changed()
        self._update_operation_mode_controls()

    def _refresh_planned_time(self) -> None:
        if self.time_estimate is not None and self.runner and self.runner.is_alive():
            return
        signature = (self.operation_mode.get(), len(self.devices), self.spectra_per_point_var.get(),
                     self.expected_spectrum_var.get(), self.plan_mode_var.get(), self.custom_flows_var.get(),
                     self.point_repeats_var.get(), *(var.get() for var in self.plan_vars.values()),
                     *(var.get() for var in self.cycle_vars.values()))
        if signature == getattr(self, "_time_plan_signature", None):
            return
        self._time_plan_signature = signature
        try:
            plan = self._current_plan(single_mfc=len(self.devices) <= 1)
            estimate = ExperimentTimeEstimate(len(plan), self._current_cycle(), self._spectra_per_point(), self._expected_spectrum_seconds())
            self.total_time_var.set(estimate.total_text())
        except ValueError:
            self.total_time_var.set("Длительность: проверьте потоки, повторы и времена в дизайне")

    def _selected_relay_mask(self) -> int:
        value = self.relay_selection_var.get()
        if value not in RELAY_SELECTION_LABELS:
            raise ValueError("Выберите одно реле (D4 или D5) либо два реле")
        return int(value)

    def _relay_selection_changed(self, *_args) -> None:
        self.valve_status_var.set("Выбор реле изменён; состояние ещё не подтверждено.")
        self._design_changed()
        self._update_operation_mode_controls()
        self.cycle_diagram.redraw()

    def _relay_sequence_changed(self, *_args) -> None:
        self._design_changed()
        self._update_operation_mode_controls()

    def _plan_source_changed(self, *_args) -> None:
        self._design_changed()
        self._update_operation_mode_controls()

    def _current_point_repeats(self) -> int:
        try:
            repeats = int(self.point_repeats_var.get().strip())
        except ValueError as exc:
            raise ValueError(f"Повтор каждой точки: целое число от 1 до {MAX_PLAN_POINTS}") from exc
        if not 1 <= repeats <= MAX_PLAN_POINTS:
            raise ValueError(f"Повтор каждой точки: целое число от 1 до {MAX_PLAN_POINTS}")
        return repeats

    def _relay_cycle_description(self) -> str:
        if self.relay_initial_on_var.get():
            return "Сначала ON; после t2 → OFF; после t4 → ON только для следующей точки. Конец опыта / Стоп / ошибка → OFF."
        return "Сначала OFF; после t2 → ON; после t4 → OFF. Конец опыта / Стоп / ошибка → OFF."



    def _request_manual_valve(self, switched: bool) -> None:
        if self.operation_mode.get() != "manual" or (self.runner and self.runner.is_alive()):
            self.manual_valve_status_var.set("Управление клапаном доступно только в ручном режиме без эксперимента.")
            return
        if self.manual_valve_pending:
            if not switched and self.manual_valve_cancel is not None:
                self.manual_valve_cancel.set()
                self.manual_valve_status_var.set("Запрошен OFF после текущей команды; ожидание ответа Arduino…")
            return
        if self.arduino_connecting or not self.arduino.ready:
            self.manual_valve_status_var.set("Сначала подключите Arduino и дождитесь READY.")
            return
        if not self.arduino.relay_capable or (switched and not self.arduino.relay_selection_capable):
            self.manual_valve_status_var.set("Нужна основная прошивка Arduino TTL + реле с поддержкой RELAY_MASK.")
            return
        if switched and self.manual_valve_requires_off:
            self.manual_valve_status_var.set("Сначала отправьте OFF и дождитесь подтверждения.")
            return
        mask = self._selected_relay_mask() if switched else 3
        self.manual_valve_pending = True
        # Only a confirmed OFF clears this interlock, not reconnect/READY.
        self.manual_valve_requires_off = True
        cancel = threading.Event()
        self.manual_valve_cancel = cancel
        self.manual_valve_status_var.set("Отправка ON выбранным реле…" if switched else "Отправка OFF обоим реле…")
        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  MANUAL VALVES: {'ON' if switched else 'OFF'}, mask={mask}.")
        self._update_operation_mode_controls()
        threading.Thread(target=self._run_manual_valve, args=(switched, mask, cancel), daemon=True).start()

    def _run_manual_valve(self, switched: bool, mask: int, cancel: threading.Event) -> None:
        error = None
        try:
            if switched and cancel.is_set():
                ArduinoValveController(self.arduino, self.events, 3).set_switched(False, 0)
            else:
                ArduinoValveController(self.arduino, self.events, mask).set_switched(switched, 0)
                if switched and cancel.is_set():
                    ArduinoValveController(self.arduino, self.events, 3).set_switched(False, 0)
        except Exception as exc:
            error = str(exc)
            if switched:
                try:
                    ArduinoValveController(self.arduino, self.events, 3).set_switched(False, 0)
                except Exception as cleanup_exc:
                    error += f"; OFF не подтверждён: {cleanup_exc}"
        finally:
            self.events.put(("manual_valve_finished", error))

    def _update_design_summary(self) -> None:
        self.relay_cycle_hint_var.set(self._relay_cycle_description())
        if self.plan_mode_var.get() == "custom":
            flows = " ".join(self.custom_flows_var.get().split())
            flow_summary = "Список потоков: " + (flows[:85] + "…" if len(flows) > 85 else flows or "не задан")
        else:
            flow_summary = f"Поток: {self.plan_vars['start'].get()} → {self.plan_vars['stop'].get()}, шаг {self.plan_vars['step'].get()}"
        self.design_summary_var.set(
            flow_summary + f" · повтор каждой точки ×{self.point_repeats_var.get()}\n"
            + " · ".join(f"{key} = {self.cycle_vars[key].get()} с" for key in self._active_delay_keys())
            + f"\nСпектров на точку: {self._spectra_per_point()}; время записи добавляется к задержкам."
            + "\n" + RELAY_SELECTION_LABELS.get(self.relay_selection_var.get(), "Выберите реле")
            + "\n" + self._relay_cycle_description()
        )

    def _design_changed(self, *_args) -> None:
        self._update_design_summary()
        self._refresh_planned_time()
        self._refresh_gas_panel()
        self.design_status_var.set("Есть несохранённые изменения.")
        if not (self.runner and self.runner.is_alive()):
            self.time_estimate = None
            self.cycle_progress_state.reset()
            self.remaining_time_var.set("")
            self.active_plan = []
            self.current_plan_point = None
            for item in self.schedule_tree.get_children():
                self.schedule_tree.delete(item)
            self.run_progress.configure(value=0)
            self.completed_points_var.set("План изменён; требуется проверка")
            self.plan_var.set("План изменён. Нажмите «Проверить план».")
            self._redraw_experiment_view()

    def _save_experiment_design(self) -> None:
        if self.runner and self.runner.is_alive():
            return
        try:
            cycle = self._current_cycle()
            # Saving the design does not require connected devices.
            self._current_plan(single_mfc=len(self.devices) <= 1)
            settings: dict[str, Any] = {
                "plan_mode": self.plan_mode_var.get(), "custom_flows": self.custom_flows_var.get(),
                "point_repeats": self._current_point_repeats(),
                "spectra_per_point": int(self.spectra_per_point_var.get()),
                "expected_spectrum_s": self._expected_spectrum_seconds(),
            }
            # Inactive fields must not invalidate a custom plan or one-MFC run.
            # Preserve their text so switching back never silently changes it.
            for key in ("start", "stop", "step", "ratio"):
                text = self.plan_vars[key].get()
                try:
                    value = float(text.replace(",", "."))
                    settings[key] = value if math.isfinite(value) else text
                except ValueError:
                    settings[key] = text
            settings.update({key: getattr(cycle, key) for key in CYCLE_DEFAULTS})
            # Preserve inactive t3/t4 for a later return to two-spectrum mode.
            for key in set(CYCLE_DEFAULTS) - set(self._active_delay_keys()):
                settings[key] = self.cycle_vars[key].get()
            settings["relay_mask"] = self._selected_relay_mask()
            settings["relay_initial_on"] = self.relay_initial_on_var.get()
            settings["recover_after_off"] = False
            self.store.save_experiment(settings)
            self.design_status_var.set("Дизайн сохранён.")
            self.status_var.set("Настройки сохранены: " + RELAY_SELECTION_LABELS[str(settings["relay_mask"])])
        except Exception as exc:
            self.design_status_var.set("Не удалось сохранить дизайн: " + str(exc))
            self.status_var.set(self.design_status_var.get())

    def _update_available_ports(self) -> None:
        ports = sorted({item.device for item in list_ports.comports()})
        self.arduino_port_box["values"] = (AUTO_PORT, *ports)
        if self.arduino_port_var.get() not in (AUTO_PORT, *ports) and not self.arduino_connecting:
            self.arduino_port_var.set(AUTO_PORT)
        arduino_port = self.arduino.settings.get("port", "") if self.arduino.ready or self.arduino.port is not None else ""
        connected = {device.port for device in self.devices.values()}
        mfc_ports = [port for port in ports if port != arduino_port and port not in connected]
        self.mfc_port_box["values"] = tuple(mfc_ports)
        if self.available_port_var.get() not in mfc_ports:
            self.available_port_var.set(mfc_ports[0] if mfc_ports else "")

    def _refresh_available_ports(self) -> None:
        self._update_available_ports()
        if self.winfo_exists():
            self.after(2000, self._refresh_available_ports)

    def _operation_mode_changed(self) -> None:
        if self.manual_valve_pending or (self.manual_valve_requires_off and self.operation_mode.get() != "manual"):
            self.operation_mode.set("manual")
            self.manual_valve_status_var.set("Перед сменой режима выключите реле и дождитесь подтверждения OFF.")
            self._update_operation_mode_controls()
            return
        if self.runner and self.runner.is_alive():
            self.operation_mode.set("automatic-arduino-valves" if self.runner.valves is not None else "automatic-arduino")
            messagebox.showwarning("Эксперимент выполняется", "Остановите эксперимент перед переходом к ручному управлению.")
        elif self.operation_mode.get() in AUTOMATIC_MODES and (
            self.manual_commands_pending or any(flow > 0 for flow in self.manual_setpoints.values())
        ):
            self.operation_mode.set("manual")
            messagebox.showwarning(
                "Есть заданный поток",
                "Дождитесь выполнения команды и задайте ноль всем MFC перед сменой режима.",
            )
        self._update_operation_mode_controls()

    def _update_operation_mode_controls(self) -> None:
        automatic = self.operation_mode.get() in AUTOMATIC_MODES
        valves_mode = self.operation_mode.get() == "automatic-arduino-valves"
        running = bool(self.runner and self.runner.is_alive())
        busy = running or self.manual_valve_pending or self.arduino_connecting or self.mfc_connecting or self.profile_change_pending
        profile_device = self.devices.get(self.role_device_var.get())
        can_change_profile = (profile_device is not None and not busy and not self.manual_commands_pending
                              and not any(self.manual_setpoints.values()) and profile_device.setpoint_flow == 0)
        self.read_profiles_button.configure(state="normal" if can_change_profile else "disabled")
        selected_profile = self.fluidset_var.get()
        known_slots = self.available_profiles.get(self.role_device_var.get(), {})
        can_activate = (can_change_profile and selected_profile.isdigit() and int(selected_profile) in known_slots
                        and int(selected_profile) != profile_device.fluidset_index)
        self.activate_profile_button.configure(state="normal" if can_activate else "disabled")
        selection_locked = busy or self.manual_valve_requires_off
        self.relay_selection_box.configure(state="disabled" if selection_locked else "readonly")
        self.manual_relay_selection_box.configure(state="disabled" if selection_locked else "readonly")
        self.save_relay_selection_button.configure(state="disabled" if busy else "normal")
        self.relay_initial_on_checkbutton.configure(state="normal" if valves_mode and not busy else "disabled")
        if getattr(self.cycle_diagram, "relay_initial_on", False) != self.relay_initial_on_var.get():
            self.cycle_diagram.relay_initial_on = self.relay_initial_on_var.get()
            self.cycle_diagram.redraw()
        manual_ready = not automatic and not running and not self.arduino_connecting and self.arduino.ready
        can_manual_on = manual_ready and self.arduino.relay_capable and self.arduino.relay_selection_capable and not busy and not self.manual_valve_requires_off
        self.manual_valve_on_button.configure(state="normal" if can_manual_on else "disabled")
        self.manual_valve_off_button.configure(state="normal" if manual_ready and self.arduino.relay_capable else "disabled")
        connection_locked = busy or self.arduino_connecting
        held_relay = self.manual_valve_requires_off and self.arduino.ready
        flow_active = bool(self.manual_commands_pending or any(self.manual_setpoints.values()) or
                           any(device.setpoint_flow is not None and device.setpoint_flow > 0 for device in self.devices.values()))
        self.mfc_connect_button.configure(state="disabled" if connection_locked or self.manual_valve_requires_off or flow_active else "normal")
        self.mfc_port_box.configure(state="disabled" if connection_locked or flow_active else "readonly")
        self.mfc_disconnect_button.configure(state="disabled" if connection_locked or self.manual_valve_requires_off or flow_active else "normal")
        self.role_cells.set_enabled(not connection_locked and not self.manual_valve_requires_off and not flow_active)
        self.arduino_connect_button.configure(state="disabled" if connection_locked or held_relay or flow_active else "normal")
        self.arduino_disconnect_button.configure(state="disabled" if connection_locked or self.manual_valve_requires_off else "normal")
        self.arduino_port_box.configure(state="disabled" if connection_locked or held_relay else "readonly")
        for entry in self.arduino_setting_entries:
            entry.configure(state="disabled" if connection_locked or held_relay else "normal")
        relay_mask = self._selected_relay_mask()
        self.cycle_diagram.relay_label = RELAY_SELECTION_LABELS[str(relay_mask)]
        self.relay_wiring_var.set("D4 → IN1; D5 → IN2")
        if running:
            topology = "single" if self.plan_alkene_serial is None else "pair"
        elif not self.devices:
            topology = "none"
        elif self._single_mfc_automatic_setup():
            topology = "single"
        else:
            topology = "pair"
        # With no MFC connected do not suggest a fictitious H2/alkene pair.
        # Re-layout only when the mode or actual MFC topology changes: polling
        # Arduino must never make the plan table visibly jump.
        single_mfc = topology in {"none", "single"}
        layout = (automatic, valves_mode, topology)
        if getattr(self, "_mode_layout", None) != layout:
            for frame in self.experiment_cards:
                frame.grid_forget()
            for frame in (self.experiment_columns, self.manual_frame, self.manual_valve_frame, self.recent_events_frame, self.run_status_frame):
                frame.pack_forget()
            if automatic:
                self.experiment_columns.pack(fill="both", expand=True)
                for index, frame in enumerate(self.experiment_cards):
                    frame.grid(in_=self.experiment_columns, row=index // 2, column=index % 2,
                               sticky="nsew", padx=(0, 5) if index % 2 == 0 else (5, 0), pady=(0, 10))
                self.auto_controls.pack(fill="x", before=self.progress_label)
                self.run_status_frame.pack(fill="x", pady=(0, 6))
            else:
                self.manual_valve_frame.pack(fill="x", pady=(0, 8))
                self.manual_frame.pack(fill="x", pady=(0, 8))
                self.recent_events_frame.pack(in_=self.manual_frame.master, fill="x", pady=(0, 8))
                self.auto_controls.pack_forget()
                self.run_status_frame.pack_forget()
            self._mode_layout = layout
            self.recent_log.configure(height=9 if automatic else 3)
            self._update_recent_console()
            self.cycle_diagram.valves_enabled = valves_mode
            self.cycle_diagram.redraw()
            self.valve_status_var.set("Реле D4/D5: состояние ещё не подтверждено." if valves_mode else "Реле: не используются в этом режиме.")
        for widget in (self.plan_field_labels["ratio"], self.plan_field_entries["ratio"]):
            widget.grid_remove() if single_mfc else widget.grid()
        plan_title = {
            "none": "План подачи газа",
            "single": "План подачи газа · один MFC",
            "pair": "План подачи газа · смесь H₂ / алкен",
        }[topology]
        self.plan_frame.configure(text=plan_title)
        custom = self.plan_mode_var.get() == "custom"
        self.plan_mode_box.configure(state="disabled" if running else "readonly")
        for key in ("start", "stop", "step"):
            for widget in (self.plan_field_labels[key], self.plan_field_entries[key]):
                widget.grid_remove() if custom else widget.grid()
        for widget in (self.custom_flows_label, self.custom_flows_entry):
            widget.grid() if custom else widget.grid_remove()
        for widget in self.plan_input_widgets:
            enabled = not running and not (single_mfc and widget is self.plan_field_entries["ratio"])
            if custom and widget in tuple(self.plan_field_entries[key] for key in ("start", "stop", "step")):
                enabled = False
            if widget is self.custom_flows_entry and not custom:
                enabled = False
            widget.configure(state="normal" if enabled else "disabled")
        self.validate_plan_button.configure(state="normal" if bool(self.devices) and not running and not self.profile_change_pending else "disabled")
        self.save_design_button.configure(state="disabled" if running else "normal")
        self.start_experiment_button.configure(state="normal" if automatic and self.devices and not busy and not self.manual_valve_requires_off else "disabled")
        self.stop_experiment_button.configure(state="normal" if automatic and running else "disabled")
        for button in self.mode_buttons:
            button.configure(state="disabled" if busy else "normal")
        for serial_number, card in self.manual_cards.items():
            card.set_enabled(not automatic and not busy
                             and serial_number not in self.manual_commands_pending)
        units = sorted({device.unit for device in self.devices.values()})
        self.plan_unit_var.set("Поток: " + " / ".join(units) if units else "")
        if automatic:
            base = "Один MFC — весь заданный поток." if single_mfc else "Смесь H₂ / алкен в заданном соотношении."
            if topology == "none":
                base = "Для опыта сначала подключите хотя бы один MFC на вкладке «Подключение»."
            detail = f"Спектров на точку: {self._spectra_per_point()} · подтверждение TTL."
            if valves_mode:
                detail += " Реле переключаются по дизайну."
            self.operation_mode_hint.set(base + " " + detail)
        elif self.devices:
            self.operation_mode_hint.set("Введите поток у нужного прибора и нажмите «Установить». «Ноль» прекращает подачу через этот MFC.")
        else:
            self.operation_mode_hint.set("Реле доступны через Arduino без MFC. Для ручной подачи потока подключите расходомер на вкладке «Подключение».")
        refresh_experiment_presentation(self, automatic=automatic, valves_mode=valves_mode)
        self._refresh_planned_time()

    def _update_manual_cards(self) -> None:
        for serial_number in set(self.manual_cards) - self.devices.keys():
            self.manual_cards.pop(serial_number).destroy()
        for serial_number in sorted(self.devices):
            if serial_number not in self.manual_cards:
                self.manual_cards[serial_number] = ManualFlowCard(
                    self.manual_cards_frame, serial_number, self._set_manual_flow, self._zero_manual_flow,
                )
            card = self.manual_cards[serial_number]
            card.pack(fill="x", pady=(0, 10))
            card.update_device(
                self.devices[serial_number],
                self.roles.get(serial_number, "Unassigned"),
                "Set flow",
            )
        if self.manual_cards:
            self.manual_empty_label.pack_forget()
        elif not self.manual_empty_label.winfo_manager():
            self.manual_empty_label.pack(anchor="w")

    def _console_line_visible(self, message: str) -> bool:
        return not self.short_logs_var.get() or not is_console_detail(message)

    def _visible_console_lines(self) -> list[str]:
        return [message for message in self._connection_log_lines if self._console_line_visible(message)]

    def _insert_console_line(self, message: str) -> None:
        tag = "error" if any(word in message.lower() for word in ("error", "failed", "ошибк")) else "ttl" if "TTL" in message or "NMR_DONE" in message else ""
        self.connection_log.insert("end", message + "\n", (tag,) if tag else ())

    def _update_recent_console(self) -> None:
        recent = []
        for message in reversed(self._connection_log_lines):
            if self._console_line_visible(message):
                recent.append(message)
                if len(recent) == int(self.recent_log.cget("height")):
                    break
        self.recent_log.configure(state="normal")
        self.recent_log.delete("1.0", "end")
        self.recent_log.insert("end", "\n".join(reversed(recent)))
        self.recent_log.configure(state="disabled")

    def _refresh_console(self, *_args) -> None:
        # Switching the view never deletes the full diagnostic history.
        at_bottom = self.connection_log.yview()[1] >= 0.99
        position = self.connection_log.yview()[0]
        self.connection_log.configure(state="normal")
        self.connection_log.delete("1.0", "end")
        for message in self._visible_console_lines():
            self._insert_console_line(message)
        self.connection_log.configure(state="disabled")
        if at_bottom:
            self.connection_log.see("end")
        else:
            self.connection_log.yview_moveto(position)
        self.console_mode_var.set("Журнал · важные события" if self.short_logs_var.get() else "Журнал · все сообщения")
        self._update_recent_console()

    def _append_connection_log(self, message: str) -> None:
        self._connection_log_lines.append(message)
        excess = max(0, len(self._connection_log_lines) - 2000)
        removed = self._connection_log_lines[:excess]
        if excess:
            del self._connection_log_lines[:excess]
        removed_rows = sum(line.count("\n") + 1 for line in removed if self._console_line_visible(line))
        at_bottom = self.connection_log.yview()[1] >= 0.99
        self.connection_log.configure(state="normal")
        if removed_rows:
            self.connection_log.delete("1.0", f"{removed_rows + 1}.0")
        if self._console_line_visible(message):
            self._insert_console_line(message)
        if at_bottom:
            self.connection_log.see("end")
        self.connection_log.configure(state="disabled")
        self._update_recent_console()

    def _copy_console(self) -> None:
        self.clipboard_clear()
        self.clipboard_append("\n".join(self._visible_console_lines()))
        self.status_var.set(("Короткий" if self.short_logs_var.get() else "Полный") + " журнал скопирован в буфер обмена.")

    def _clear_console(self) -> None:
        self._connection_log_lines.clear()
        self.connection_log.configure(state="normal")
        self.connection_log.delete("1.0", "end")
        self.connection_log.configure(state="disabled")
        self.recent_log.configure(state="normal")
        self.recent_log.delete("1.0", "end")
        self.recent_log.configure(state="disabled")

    def _select_connection_device(self, _event=None) -> None:
        selected = self.tree.selection()
        if selected and selected[0] in self.devices:
            self.role_device_var.set(selected[0])
            self._load_role()

    def _connection_search_allowed(self, allow_off_recovery=False):
        return not (self.mfc_connecting or self.arduino_connecting or self.profile_change_pending
                    or self.manual_valve_pending or (self.manual_valve_requires_off and not (allow_off_recovery and not self.arduino.ready))
                    or (self.runner and self.runner.is_alive()) or self.manual_commands_pending
                    or any(self.manual_setpoints.values())
                    or any(d.setpoint_flow is not None and d.setpoint_flow > 0 for d in self.devices.values()))

    def _connect_selected_mfc(self) -> None:
        if not self._connection_search_allowed():
            self.status_var.set("Подключение недоступно: остановите опыт, обнулите уставки и выключите реле.")
            return
        port = self.available_port_var.get()
        arduino_port = self.arduino.settings.get("port", "") if self.arduino.ready or self.arduino.port is not None else ""
        if not port or port == arduino_port:
            self.mfc_status_var.set("Выберите COM-порт расходомера; порт Arduino использовать нельзя.")
            return
        if any(device.port == port for device in self.devices.values()):
            self.mfc_status_var.set(f"{port}: расходомер уже подключён.")
            return
        self.connection_cancel.clear()
        self.mfc_connecting = True
        self.mfc_status_var.set(f"Подключение MFC: {port}…")
        self._update_operation_mode_controls()
        threading.Thread(target=self._run_connection_command, args=("connect_port", port), daemon=True).start()

    def _disconnect_selected_port(self) -> None:
        if not self._connection_search_allowed():
            return
        selected = self.tree.selection()
        device = self.devices.get(selected[0]) if selected else None
        if device is None:
            messagebox.showwarning("Нет прибора", "Выберите расходомер в таблице.")
            return
        port = device.port
        self.mfc_connecting = True
        self._update_operation_mode_controls()
        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  UI: disconnect button pressed for {port}.")
        threading.Thread(target=self._run_connection_command, args=("disconnect_port", port), daemon=True).start()

    def _arduino_settings_from_ui(self, allow_auto=False) -> dict[str, Any]:
        port = self.arduino_port_var.get().strip()
        if port in (AUTO_PORT, ""):
            port = self.arduino.settings.get("port", "") if self.arduino.ready else ""
        if not port and not allow_auto:
            raise ValueError("Сначала подключите Arduino")
        try:
            baudrate = int(self.arduino_baudrate_var.get().strip())
            timeout_s = float(self.arduino_timeout_var.get().replace(",", "."))
        except ValueError as exc:
            raise ValueError("Скорость и время ожидания ЯМР должны быть числами") from exc
        if baudrate < 1200 or baudrate > 2_000_000:
            raise ValueError("Скорость Arduino должна быть от 1200 до 2000000 бод")
        if timeout_s <= 0:
            raise ValueError("Время ожидания ответа ЯМР должно быть больше нуля")
        return {
            "port": port,
            "baudrate": baudrate,
            "spectrum_timeout_s": timeout_s,
            "startup_timeout_s": float(self.arduino_settings.get("startup_timeout_s", 8.0)),
        }

    def _connect_arduino(self) -> None:
        if self.manual_valve_pending or (self.manual_valve_requires_off and self.arduino.ready):
            self.manual_valve_status_var.set("Сначала выключите реле и дождитесь завершения ручной команды.")
            return
        if self.runner and self.runner.is_alive():
            messagebox.showwarning("Эксперимент выполняется", "Остановите эксперимент перед сменой подключения Arduino.")
            return
        if self.arduino_connecting:
            return
        if not self._connection_search_allowed(allow_off_recovery=True):
            self.arduino_status_var.set("Подключение недоступно: обнулите поток и дождитесь завершения команд.")
            return
        try:
            settings = self._arduino_settings_from_ui(allow_auto=True)
        except ValueError as exc:
            messagebox.showwarning("Настройки Arduino", str(exc))
            return
        self.arduino_connecting = True
        self.connection_cancel.clear()
        self._update_operation_mode_controls()
        self.arduino_status_var.set(f"Подключение к {settings['port']}; ожидание готовности Arduino…")
        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  UI: Arduino connect requested for {settings['port']}.")
        if self.arduino_port_var.get() in (AUTO_PORT, ""):
            self.arduino_status_var.set("Ищу Arduino с прошивкой PHIP Control…")
            excluded = list({device.port for device in self.devices.values()})
            threading.Thread(target=self._run_arduino_search, args=(settings, excluded), daemon=True).start()
        else:
            if any(device.port == settings['port'] for device in self.devices.values()):
                self.arduino_connecting = False
                self.arduino_status_var.set("Этот порт уже занят расходомером. Выберите «Автоматически».")
                self._update_operation_mode_controls()
                return
            threading.Thread(target=self._run_arduino_connect, args=(settings,), daemon=True).start()

    def _run_arduino_search(self, settings, excluded):
        try:
            timeout = max(12, (settings['startup_timeout_s'] + 2) * len(list_ports.comports()) + 3)
            result = self.arduino.submit("connect_auto", {"settings": settings, "exclude_ports": excluded,
                                         "cancel_event": self.connection_cancel,
                                         "include_non_usb": self.store.discovery.get("include_non_usb", False)}, timeout_s=timeout)
            self.events.put(("arduino_connected", result))
        except Exception as exc:
            self.connection_cancel.set()
            self.events.put(("arduino_connection_error", str(exc)))

    def _run_arduino_connect(self, settings: dict[str, Any]) -> None:
        try:
            self.arduino.submit("connect", {**settings, "_cancel_event": self.connection_cancel}, timeout_s=settings["startup_timeout_s"] + 3)
            self.events.put(("arduino_connected", settings))
        except Exception as exc:
            self.events.put(("arduino_connection_error", str(exc)))

    def _disconnect_arduino(self) -> None:
        if self.mfc_connecting:
            return
        if self.manual_valve_pending or (self.manual_valve_requires_off and self.arduino.ready):
            self.manual_valve_status_var.set("Сначала выключите реле и дождитесь подтверждения OFF.")
            return
        if self.runner and self.runner.is_alive():
            messagebox.showwarning("Эксперимент выполняется", "Остановите эксперимент перед отключением Arduino.")
            return
        if self.arduino_connecting:
            return
        self.arduino_connecting = True
        self.arduino_status_var.set("Отключение Arduino…")
        self._update_operation_mode_controls()
        threading.Thread(target=self._run_arduino_disconnect, daemon=True).start()

    def _run_arduino_disconnect(self) -> None:
        try:
            self.arduino.submit("disconnect", timeout_s=4)
            self.events.put(("arduino_disconnected", None))
        except Exception as exc:
            self.events.put(("arduino_connection_error", str(exc)))

    def _run_connection_command(self, action: str, port: str) -> None:
        try:
            self.service.submit(action, {"port": port}, timeout_s=45)
            self.events.put(("connection_log", f"{time.strftime('%H:%M:%S')}  UI: {action} completed for {port}."))
            self.events.put(("connection_status", f"{port}: подключён." if action == "connect_port" else f"{port}: отключён."))
        except Exception as exc:
            message = f"{action} failed for {port}: {exc}"
            self.events.put(("connection_log", f"{time.strftime('%H:%M:%S')}  UI: {message}"))
            self.events.put(("connection_error", message))
        finally:
            self.events.put(("mfc_connection_finished", None))

    def _update_devices(self, devices: list[DeviceInfo]) -> None:
        self.gas_inventory.sample(devices)
        previous_serials = set(self.devices)
        self.devices = {device.serial_number: device for device in devices}
        for serial in set(self.available_profiles) - set(self.devices):
            self.available_profiles.pop(serial)
            self.profile_slot_states.pop(serial, None)
        for serial_number, device in self.devices.items():
            self.device_modes[serial_number] = "Set flow"
            self.roles[serial_number] = self.role_overrides.get(serial_number, infer_gas_role(device.fluid_name))
        unseen = set(self.tree.get_children())
        for serial_number, device in self.devices.items():
            capacity = "unknown" if device.capacity is None else f"{device.capacity:.6g} {device.unit}"
            measured = "—" if device.measured_flow is None else f"{device.measured_flow:.1f} {device.unit}"
            values = (
                serial_number,
                ROLE_LABELS.get(self.roles.get(serial_number, "Unassigned"), "Не назначена"),
                device.fluid_name,
                device.port,
                "ProPar",
                device.model,
                capacity,
                measured,
            )
            if serial_number in unseen:
                self.tree.item(serial_number, values=values)
                unseen.remove(serial_number)
            else:
                self.tree.insert("", "end", iid=serial_number, values=values)
        for serial_number in unseen:
            self.tree.delete(serial_number)
        self.role_cells.sync({serial: self.roles[serial] for serial in self.devices}, self.role_overrides)
        for item in self.live_tree.get_children():
            if item not in self.devices:
                self.live_tree.delete(item)
        for serial_number, device in self.devices.items():
            def reading(value):
                return "—" if value is None else f"{value:.1f} {device.unit}"
            values = (f"{serial_number} · {device.port}", device.fluid_name,
                      reading(device.setpoint_flow), reading(device.measured_flow))
            if self.live_tree.exists(serial_number):
                self.live_tree.item(serial_number, values=values)
            else:
                self.live_tree.insert("", "end", iid=serial_number, values=values)
        self.live_timestamp_var.set(f"Последнее обновление: {time.strftime('%H:%M:%S')}" if devices else "Нет данных от приборов")
        self._update_calibration_table()
        serials = sorted(self.devices)
        self.device_count_var.set(f"MFC подключено: {len(serials)}" if serials else "Нет подключённых MFC")
        if previous_serials != set(serials):
            self.status_var.set("Приборы подключены. Роли определены по активному газу." if serials else "Выберите COM-порт и нажмите «Подключить MFC».")
        if serials:
            self.devices_empty_label.pack_forget()
        elif not self.devices_empty_label.winfo_manager():
            self.devices_empty_label.pack(anchor="w", pady=(8, 0))
        self._update_manual_cards()
        if serials:
            if self.role_device_var.get() not in serials:
                self.role_device_var.set(serials[0])
                self._load_role()
        else:
            self.role_device_var.set("Нет приборов")
            self.role_var.set("Unassigned")
            self._load_role()
        selected = self.devices.get(self.role_device_var.get())
        if selected is not None:
            snapshot = self._condition_snapshot(selected)
            if snapshot != self._conditions_snapshot:
                self._load_role()
        self._update_operation_mode_controls()
        self._redraw_experiment_view()
        # Keep action feedback visible rather than overwriting it every poll.
        self._refresh_gas_panel()

    def _update_calibration_table(self) -> None:
        unseen = set(self.calibration_tree.get_children())
        for serial_number, device in self.devices.items():
            values = (
                serial_number,
                device.port,
                device.fluid_name,
                "—" if device.fluidset_index is None else str(device.fluidset_index),
                "—" if device.inlet_pressure_bar_a is None else f"{device.inlet_pressure_bar_a:g}",
                "—" if device.outlet_pressure_bar_a is None else f"{device.outlet_pressure_bar_a:g}",
                "—" if device.fluid_temperature_c is None else f"{device.fluid_temperature_c:g}",
                "—" if device.reference_pressure_bar_a is None else f"{device.reference_pressure_bar_a:g}",
                "—" if device.capacity is None else f"{device.capacity:.6g} {device.unit}",
            )
            if serial_number in unseen:
                self.calibration_tree.item(serial_number, values=values)
                unseen.remove(serial_number)
            else:
                self.calibration_tree.insert("", "end", iid=serial_number, values=values)
        for serial_number in unseen:
            self.calibration_tree.delete(serial_number)

    def _select_calibration_device(self, _event: object | None = None) -> None:
        selected = self.calibration_tree.selection()
        if not selected:
            return
        serial_number = selected[0]
        if serial_number in self.devices:
            self.role_device_var.set(serial_number)
            self._load_role()

    @staticmethod
    def _condition_snapshot(device: DeviceInfo) -> tuple[Any, ...]:
        return (
            device.serial_number, device.fluid_name, device.fluidset_index,
            device.inlet_pressure_bar_a, device.outlet_pressure_bar_a,
            device.fluid_temperature_c, device.reference_pressure_bar_a,
        )

    def _load_role(self, _event: object | None = None) -> None:
        self._load_cylinder()
        serial_number = self.role_device_var.get()
        self.role_var.set(self.roles.get(serial_number, "Unassigned"))
        self.device_mode_var.set("Set flow")
        device = self.devices.get(serial_number)
        if device is None:
            self.device_detail_var.set("")
            self.fluid_conditions_var.set("Выберите подключённый прибор в таблице.")
            self.fluidset_var.set("")
            self.profile_gas_var.set("—")
            self.inlet_pressure_var.set("")
            self.outlet_pressure_var.set("")
            self.fluid_temperature_var.set("")
            self.reference_pressure_var.set("")
            self._conditions_snapshot = None
            self._refresh_profile_table()
            return
        self._conditions_snapshot = self._condition_snapshot(device)
        self.device_detail_var.set(f"{device.model} · {device.port} · газ в приборе: {device.fluid_name}")
        fluid_set = "unknown" if device.fluidset_index is None else str(device.fluidset_index)
        self.fluid_conditions_var.set(f"{serial_number} · профиль {fluid_set} · газ {device.fluid_name}")
        self.fluidset_var.set("" if device.fluidset_index is None else str(device.fluidset_index))
        self.profile_gas_var.set(device.fluid_name if device.fluid_name != "Unknown" else "Не удалось прочитать")
        self.inlet_pressure_var.set("" if device.inlet_pressure_bar_a is None else f"{device.inlet_pressure_bar_a:g}")
        self.outlet_pressure_var.set("" if device.outlet_pressure_bar_a is None else f"{device.outlet_pressure_bar_a:g}")
        self.fluid_temperature_var.set("" if device.fluid_temperature_c is None else f"{device.fluid_temperature_c:g}")
        self.reference_pressure_var.set("" if device.reference_pressure_bar_a is None else f"{device.reference_pressure_bar_a:g}")
        self._refresh_profile_table()

    def _refresh_profile_table(self):
        serial = self.role_device_var.get()
        device = self.devices.get(serial)
        switched = serial != self._profile_table_serial
        self._profile_table_serial = serial
        profiles = self.available_profiles.setdefault(serial, {}) if device else {}
        states = self.profile_slot_states.get(serial, {})
        if device and device.fluidset_index is not None:
            profiles[device.fluidset_index] = device
        selection = self.profile_tree.selection()
        chosen = None if switched or not selection else selection[0]
        for iid in self.profile_tree.get_children():
            if not device:
                self.profile_tree.delete(iid)
        for slot in range(8) if device else ():
            profile = profiles.get(slot)
            active = device is not None and slot == device.fluidset_index
            number = lambda value: "—" if value is None else f"{value:g}"
            state = "Активный" if active else states.get(slot, "Прочитан" if profile else "Не прочитан")
            values = ((slot, profile.fluid_name, f"{number(profile.capacity)} {profile.unit}",
                       number(profile.inlet_pressure_bar_a), number(profile.outlet_pressure_bar_a),
                       number(profile.fluid_temperature_c), number(profile.reference_pressure_bar_a), state)
                      if profile else (slot, "—", "—", "—", "—", "—", "—", state))
            iid = str(slot)
            if self.profile_tree.exists(iid):
                self.profile_tree.item(iid, values=values, tags=("active",) if active else ())
            else:
                self.profile_tree.insert("", "end", iid=iid, values=values, tags=("active",) if active else ())
            self.profile_tree.move(iid, "", slot)
        if chosen is None and device and device.fluidset_index is not None:
            chosen = str(device.fluidset_index)
        if chosen is not None and self.profile_tree.exists(chosen):
            self.profile_tree.selection_set(chosen)
            self.fluidset_var.set(chosen)
        else:
            self.fluidset_var.set("")
        if switched:
            self.profile_status_var.set("Для загрузки остальных профилей нажмите «Прочитать все 8 слотов»." if device and not states else "")

    def _select_profile(self, _event=None):
        selected = self.profile_tree.selection()
        self.fluidset_var.set(selected[0] if selected else "")
        self._update_operation_mode_controls()

    def _read_profiles(self):
        device = self.devices.get(self.role_device_var.get())
        if (not self._connection_search_allowed() or device is None or device.setpoint_flow != 0):
            messagebox.showwarning("Чтение профилей", "Остановите эксперимент и дождитесь нулевой уставки MFC.")
            return
        if not messagebox.askyesno("Прочитать профили",
                f"Прочитать профили 0–7 на {device.serial_number}?\n\n"
                "Для чтения программа временно переключит профили и затем вернёт исходный. "
                "Перекройте подачу газа перед чтением. Уставка останется нулевой."):
            return
        self.profile_change_pending = True
        self.profile_status_var.set(f"{device.serial_number}: чтение профилей…")
        self._update_operation_mode_controls()
        threading.Thread(target=self._run_profile_read, args=(device.serial_number,), daemon=True).start()

    def _run_profile_read(self, serial):
        result, error = None, None
        try:
            timeout = max(90, self.store.serial.get("timeout_s", 0.4) * 280 + 15)
            result = self.service.submit("read_profiles", {"serial": serial}, timeout_s=timeout)
        except Exception as exc:
            error = str(exc)
        self.events.put(("profile_read_finished", (serial, result, error)))

    def _activate_fluidset(self) -> None:
        if not self._connection_search_allowed():
            messagebox.showwarning("Смена профиля недоступна", "Остановите эксперимент и обнулите ручные уставки перед сменой профиля.")
            return
        serial_number = self.role_device_var.get()
        device = self.devices.get(serial_number)
        if device is None:
            messagebox.showwarning("Нет прибора", "Выберите подключённый прибор.")
            return
        if device.setpoint_flow is None or device.setpoint_flow != 0:
            messagebox.showwarning("Нужен нулевой поток", "Задайте ноль и дождитесь нулевой уставки, прочитанной из MFC.")
            return
        try:
            fluidset = int(self.fluidset_var.get())
            if not 0 <= fluidset <= 7:
                raise ValueError
        except ValueError:
            messagebox.showwarning("Выберите профиль", "Выберите слот существующего профиля от 0 до 7.")
            return
        if fluidset == device.fluidset_index:
            self.profile_status_var.set(f"Профиль {fluidset} уже активен.")
            return
        if not messagebox.askyesno(
            "Активировать профиль",
            f"Активировать профиль {fluidset} на {serial_number}?\n\n"
            "Выбирается только уже записанный в приборе профиль; новый не создаётся. Газ и диапазон будут прочитаны обратно. "
            "Перекройте подачу газа перед сменой профиля и проверьте соответствие физически подключённого газа.",
        ):
            return
        self.profile_change_pending = True
        self.profile_status_var.set(f"Активация профиля {fluidset} · ожидание ответа {serial_number}…")
        self._update_operation_mode_controls()
        threading.Thread(target=self._run_profile_change, args=(serial_number, fluidset), daemon=True).start()

    def _run_profile_change(self, serial_number, fluidset):
        error = None
        try:
            timeout = max(15, self.store.serial.get("timeout_s", 0.4) * 14 + 2)
            self.service.submit("activate_fluidset", {serial_number: fluidset}, timeout_s=timeout)
        except Exception as exc:
            error = str(exc)
        self.events.put(("profile_change_finished", (serial_number, fluidset, error)))

    def _set_device_role(self, serial_number, role) -> None:
        if not self._connection_search_allowed():
            self.status_var.set("Смена роли недоступна во время опыта, подачи газа или подключения.")
            self.role_cells.sync({serial: self.roles[serial] for serial in self.devices}, self.role_overrides)
            return
        if serial_number not in self.devices:
            return
        overrides = dict(self.role_overrides)
        if role is None:
            overrides.pop(serial_number, None)
        elif role in ROLES:
            overrides[serial_number] = role
        else:
            return
        try:
            self.store.save_role_overrides(overrides)
        except (OSError, AttributeError) as exc:
            self.status_var.set("Не удалось сохранить роль: " + str(exc))
            return
        self.role_overrides = overrides
        self._update_devices(list(self.devices.values()))
        self._design_changed()
        self.status_var.set(f"{serial_number}: роль {ROLE_LABELS[self.roles[serial_number]]}" + (" (автоматически)." if role is None else " (вручную)."))

    def _role_devices(self) -> tuple[DeviceInfo, DeviceInfo]:
        h2 = [self.devices[serial] for serial, role in self.roles.items() if role == "H2" and serial in self.devices]
        alkene = [self.devices[serial] for serial, role in self.roles.items() if role == "Alkene" and serial in self.devices]
        if len(h2) != 1 or len(alkene) != 1:
            raise ValueError("Для смеси нужны один MFC с ролью «Водород» и один с ролью «Углеводород». Проверьте газовые профили и роли в таблице.")
        if h2[0].capacity is None or alkene[0].capacity is None:
            raise ValueError("Не удалось прочитать диапазоны обоих MFC. Подача заблокирована.")
        for device in (h2[0], alkene[0]):
            self._validate_automatic_device(device)
        return h2[0], alkene[0]

    def _validate_automatic_device(self, device: DeviceInfo) -> None:
        if device.capacity is None:
            raise ValueError(f"Не удалось прочитать диапазон {device.serial_number}. Подача заблокирована.")
        if device.fluidset_index is None or device.fluid_name.casefold() in ("", "unknown"):
            raise ValueError(f"{device.serial_number}: не удалось прочитать активный профиль и газ из прибора.")

    def _experiment_devices(self) -> tuple[DeviceInfo, DeviceInfo | None]:
        """Return one controlled MFC or the normal H2/alkene pair."""
        if len(self.devices) == 1:
            device = next(iter(self.devices.values()))
            self._validate_automatic_device(device)
            return device, None
        if not self.devices:
            raise ValueError("Подключите один MFC либо два MFC с ролями «Водород» и «Алкен».")
        h2, alkene = self._role_devices()
        return h2, alkene

    def _single_mfc_automatic_setup(self) -> bool:
        return len(self.devices) == 1

    def _redraw_experiment_view(self) -> None:
        if self.flow_plot is None or not self.flow_plot.winfo_exists():
            return
        try:
            timing = self._current_cycle()
            extra_delay_s = timing.t2 + timing.t3 + timing.t4
        except ValueError:
            extra_delay_s = 0.0
        self.flow_plot.delay_axis_label = f"Сумма задержек {'t1–t2' if self._spectra_per_point() == 1 else 't1–t4'}, с · время ЯМР не включено"
        self.flow_plot.set_data(
            self.active_plan,
            self.plan_h2_serial,
            self.plan_alkene_serial,
            self.devices,
            self.current_plan_point,
            extra_delay_s,
        )

    def _open_graph_window(self) -> None:
        if self.graph_window is None or not self.graph_window.winfo_exists():
            self.graph_window = tk.Toplevel(self)
            self.graph_window.configure(background=colors.BG)
            self.graph_window.title("График подачи газа")
            self.graph_window.geometry("1100x680")
            self.graph_window.minsize(720, 440)
            self.graph_window.protocol("WM_DELETE_WINDOW", self._close_graph_window)
            self.flow_plot = ExperimentPlot(self.graph_window)
            self.flow_plot.pack(fill="both", expand=True, padx=12, pady=12)
        self.graph_window.deiconify()
        self.graph_window.lift()
        self._redraw_experiment_view()

    def _close_graph_window(self) -> None:
        if self.graph_window is not None and self.graph_window.winfo_exists():
            self.graph_window.destroy()
        self.graph_window = None
        self.flow_plot = None

    def _show_plan(self, plan: list[ExperimentPoint], h2: DeviceInfo, alkene: DeviceInfo | None) -> None:
        self.active_plan = list(plan)
        self.plan_h2_serial = h2.serial_number
        self.plan_alkene_serial = None if alkene is None else alkene.serial_number
        self.current_plan_point = None
        if alkene is None:
            self.schedule_tree["displaycolumns"] = ("point", "total", "dwell", "status")
            self.schedule_tree.heading("h2", text=f"MFC {h2.serial_number}")
        else:
            self.schedule_tree["displaycolumns"] = ("point", "total", "h2", "alkene", "dwell", "status")
            self.schedule_tree.heading("h2", text="Поток H₂")
        for item in self.schedule_tree.get_children():
            self.schedule_tree.delete(item)
        for point in plan:
            self.schedule_tree.insert(
                "", "end", iid=f"point-{point.number}",
                values=(point.number, f"{point.total_flow:g}", f"{point.h2_flow:g}", f"{point.alkene_flow:g}", f"{point.dwell_s:g}", "В очереди"),
            )
        self.run_progress.configure(value=0)
        self.completed_points_var.set(f"Завершено: 0 из {len(plan)}")
        self._redraw_experiment_view()

    def _point_status(self, number: int, status: str) -> None:
        item = f"point-{number}"
        if self.schedule_tree.exists(item):
            self.schedule_tree.set(item, "status", status)
        rows = self.schedule_tree.get_children()
        statuses = [self.schedule_tree.set(row, "status") for row in rows]
        done = sum(status.startswith("Завершена") for status in statuses)
        warnings = sum(status == "Завершена, t4 прервана" for status in statuses)
        self.run_progress.configure(value=100 * done / len(rows) if rows else 0)
        self.completed_points_var.set(f"Завершено: {done} из {len(rows)}" + (f"; t4 прервана: {warnings}" if warnings else ""))

    def _manual_flow_request(self, serial_number: str, flow: float) -> None:
        if self.mfc_connecting or self.arduino_connecting:
            messagebox.showwarning("Подключение выполняется", "Дождитесь завершения поиска приборов.")
            return
        if self.profile_change_pending and flow:
            messagebox.showwarning("Смена профиля", "Дождитесь подтверждения профиля перед подачей потока.")
            return
        if self.operation_mode.get() != "manual":
            messagebox.showinfo("Автоматический режим", "Выберите «Ручное управление», чтобы задать поток отдельному прибору.")
            return
        if self.runner and self.runner.is_alive():
            messagebox.showwarning("Эксперимент выполняется", "Остановите эксперимент перед ручным управлением.")
            return
        if serial_number in self.manual_commands_pending:
            messagebox.showwarning("Команда выполняется", "Дождитесь выполнения предыдущей команды.")
            return
        device = self.devices.get(serial_number)
        if device is None:
            messagebox.showwarning("Нет прибора", "Сначала подключите MFC.")
            return
        if not math.isfinite(flow) or flow < 0:
            messagebox.showwarning("Неверный поток", "Введите конечное число, не меньше нуля.")
            return
        if flow and (device.capacity is None or flow > device.capacity + 1e-7):
            messagebox.showwarning("Превышен диапазон", f"Диапазон {serial_number}: 0–{device.capacity:g} {device.unit}" if device.capacity is not None else "Диапазон прибора неизвестен.")
            return
        if flow and (device.fluidset_index is None or device.fluid_name.casefold() in ("", "unknown")):
            messagebox.showwarning("Профиль не подтверждён", "Дождитесь чтения активного профиля и газа из MFC.")
            return
        self.manual_commands_pending.add(serial_number)
        self.manual_cards[serial_number].command_var.set(f"Отправка уставки: {flow:g} {device.unit}…")
        self._update_operation_mode_controls()
        threading.Thread(target=self._run_manual_setpoint, args=(serial_number, flow), daemon=True).start()

    def _set_manual_flow(self, serial_number: str) -> None:
        card = self.manual_cards.get(serial_number)
        if card is None:
            return
        try:
            flow = float(card.flow_var.get().replace(",", "."))
        except ValueError:
            messagebox.showwarning("Неверный поток", "Введите число для заданного потока.")
            return
        self._manual_flow_request(serial_number, flow)

    def _zero_manual_flow(self, serial_number: str) -> None:
        card = self.manual_cards.get(serial_number)
        if card is not None:
            card.flow_var.set("0")
            self._manual_flow_request(serial_number, 0.0)

    def _run_manual_setpoint(self, serial_number: str, flow: float) -> None:
        try:
            self.service.submit("set", {serial_number: flow})
            self.events.put(("manual_setpoint", (serial_number, flow)))
        except Exception as exc:
            self.events.put(("manual_setpoint_error", (serial_number, str(exc))))

    def _current_plan(self, single_mfc: bool) -> list[ExperimentPoint]:
        mode = self.plan_mode_var.get()
        if mode not in ("range", "custom"):
            raise ValueError("Выберите диапазон с шагом или список потоков")
        repeats = self._current_point_repeats()
        try:
            required = ["dwell"] + ([] if single_mfc else ["ratio"])
            if mode == "range":
                required += ["start", "stop", "step"]
            values = {key: float(self.plan_vars[key].get().replace(",", ".")) for key in required}
        except ValueError as exc:
            raise ValueError("Параметры плана должны быть числами") from exc
        if mode == "custom":
            plan = build_custom_plan(self.custom_flows_var.get(), values.get("ratio", 1.0), values["dwell"], single_mfc)
        elif single_mfc:
            plan = build_single_mfc_plan(values["start"], values["stop"], values["step"], values["dwell"])
        else:
            plan = build_plan(values["start"], values["stop"], values["step"], values["ratio"], values["dwell"])
        return repeat_plan_points(plan, repeats)

    def _validate_plan(self) -> list[ExperimentPoint] | None:
        try:
            cycle = self._current_cycle()
            h2, alkene = self._experiment_devices()
            plan = self._current_plan(alkene is None)
            for point in plan:
                if alkene is None and point.total_flow > h2.capacity + 1e-7:
                    raise ValueError(f"Точка {point.number}: поток превышает диапазон: {point.total_flow:.6g}/{h2.capacity:.6g} {h2.unit}")
                if alkene is not None and (point.h2_flow > h2.capacity + 1e-7 or point.alkene_flow > alkene.capacity + 1e-7):
                    raise ValueError(f"Точка {point.number}: поток превышает диапазон: H2 {point.h2_flow:.6g}/{h2.capacity:.6g}, alkene {point.alkene_flow:.6g}/{alkene.capacity:.6g} {h2.unit}")
            seconds = len(plan) * cycle.delay_s
            estimate = ExperimentTimeEstimate(len(plan), cycle, self._spectra_per_point(), self._expected_spectrum_seconds())
            self._show_plan(plan, h2, alkene)
            self.total_time_var.set(estimate.total_text())
            self.plan_var.set(f"{len(plan)} точек · {len(plan) * self._spectra_per_point()} спектров · {seconds:g} с задержек + время ЯМР\nДиапазон потока проверен.")
            self._refresh_gas_panel()
            return plan
        except Exception as exc:
            self.plan_var.set("Ошибка плана: " + str(exc))
            return None

    def _start_experiment(self) -> None:
        if self.mfc_connecting:
            messagebox.showwarning("Поиск MFC", "Дождитесь завершения поиска расходомеров.")
            return
        if self.profile_change_pending:
            messagebox.showwarning("Смена профиля", "Дождитесь завершения смены профиля MFC.")
            return
        if self.arduino_connecting:
            messagebox.showwarning("Подключение Arduino", "Дождитесь завершения подключения или отключения Arduino.")
            return
        if self.manual_valve_pending or self.manual_valve_requires_off:
            self.manual_valve_status_var.set("Перед запуском эксперимента выключите реле и дождитесь подтверждения OFF.")
            return
        if self.operation_mode.get() not in AUTOMATIC_MODES:
            messagebox.showinfo("Ручной режим", "Выберите «Авто + ЯМР» или «Авто + ЯМР + клапаны».")
            return
        if self.runner and self.runner.is_alive():
            messagebox.showwarning("Эксперимент уже запущен", "Сначала остановите текущий эксперимент.")
            return
        plan = self._validate_plan()
        if plan is None:
            return
        h2, alkene = self._experiment_devices()
        arduino_mode = self.operation_mode.get() in AUTOMATIC_MODES
        valves_mode = self.operation_mode.get() == "automatic-arduino-valves"
        cycle = self._current_cycle()
        timeout_s = 180.0
        if arduino_mode:
            if not self.arduino.ready:
                messagebox.showwarning("Arduino не готова", "Подключите Arduino на вкладке «Подключение» и дождитесь сообщения о готовности.")
                return
            try:
                arduino_settings = self._arduino_settings_from_ui()
            except ValueError as exc:
                messagebox.showwarning("Настройки Arduino", str(exc))
                return
            if (
                arduino_settings["port"] != self.arduino.settings.get("port")
                or arduino_settings["baudrate"] != self.arduino.settings.get("baudrate")
            ):
                messagebox.showwarning("Настройки Arduino изменены", "После изменения порта или скорости подключите Arduino заново.")
                return
            timeout_s = arduino_settings["spectrum_timeout_s"]
        spectra = self._spectra_per_point()
        estimate = ExperimentTimeEstimate(len(plan), cycle, spectra, self._expected_spectrum_seconds())
        extra = f"\nСпектров на точку: {spectra}, каждый с ответным TTL от ЯМР."
        source = "список потоков" if self.plan_mode_var.get() == "custom" else "диапазон с шагом"
        extra += f"\nПлан: {source}; повтор каждой точки ×{self.point_repeats_var.get()}; всего {len(plan) * spectra} спектров."
        extra += "\n" + ", ".join(f"{key}={getattr(cycle, key):g}" for key in self._active_delay_keys()) + " с."
        extra += "\n" + estimate.total_text() + "\nПереключения и обмен с приборами добавляют время."
        try:
            extra += "\n" + self._gas_start_summary()
        except ValueError as exc:
            extra += "\nУчёт газа недоступен: " + str(exc)
        if valves_mode:
            if not self.arduino.relay_selection_capable:
                messagebox.showwarning("Обновите прошивку Arduino", "Загрузите arduino_nmr_ttl.ino с выбором одного/двух реле (RELAY_MASK) и подключите Arduino заново.")
                return
            extra += "\n" + RELAY_SELECTION_LABELS[str(self._selected_relay_mask())] + ": " + self._relay_cycle_description()
        if alkene is None:
            prompt = (
                f"Запустить {len(plan)} точек на MFC {h2.serial_number}?\n"
                f"Прибор получит весь заданный поток. При остановке и завершении ему будет отправлен ноль.{extra}"
            )
        else:
            prompt = (
                f"Запустить {len(plan)} точек при H₂:алкен = {self.plan_vars['ratio'].get()}?\n"
                f"При остановке и завершении обоим приборам будет отправлен ноль.{extra}"
            )
        if "НЕ ХВАТАЕТ" in prompt:
            confirmed = messagebox.askyesno("Недостаточно газа — запуск?", prompt, icon="warning", default="no")
        else:
            confirmed = messagebox.askyesno("Запуск эксперимента", prompt)
        if not confirmed:
            return
        if alkene is not None and h2.unit != alkene.unit:
            self._append_connection_log(
                f"{time.strftime('%H:%M:%S')}  WARNING: Разные единицы потока: "
                f"{h2.serial_number} — {h2.unit}; {alkene.serial_number} — {alkene.unit}. "
                "Уставки передаются в единицах каждого MFC, без пересчёта. "
                "Числовое отношение уставок может отличаться от физического отношения потоков.")
        self.runner = ExperimentRunner(
            self.service, plan, h2.serial_number, None if alkene is None else alkene.serial_number, self.events,
            arduino=self.arduino if arduino_mode else None,
            arduino_timeout_s=timeout_s,
            cycle=cycle,
            valves=ArduinoValveController(self.arduino, self.events, self._selected_relay_mask()) if valves_mode else None,
            recover_after_off=False,
            recovery_policy=None,
            relay_initial_on=valves_mode and self.relay_initial_on_var.get(),
            spectra_per_point=spectra,
        )
        self.time_estimate = estimate
        self.cycle_progress_state.configure(cycle, spectra)
        self.cycle_progress_state.new_point(1)
        self.total_time_var.set(estimate.total_text())
        self.remaining_time_var.set(estimate.remaining_text())
        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  {estimate.total_text()}; точек: {len(plan)}, спектров: {len(plan) * spectra}.")
        self._gas_run_prediction, self._gas_run_nmr_known = None, bool(estimate.spectrum_s)
        try:
            self._gas_run_prediction = self.gas_inventory.predict(plan, h2, alkene, estimate.per_point_s)
        except ValueError:
            pass
        self.gas_inventory.begin([d.serial_number for d in (h2, alkene) if d is not None], self.devices.values())
        self._refresh_gas_panel()
        self.runner.start()
        self.progress_var.set("Запуск эксперимента…")
        self._update_operation_mode_controls()

    def _stop_experiment(self) -> None:
        if self.operation_mode.get() not in AUTOMATIC_MODES:
            messagebox.showinfo("Ручной режим", "Нажмите «Ноль» в карточке нужного MFC.")
            return
        if not self.runner or not self.runner.is_alive():
            messagebox.showinfo("Нет активного эксперимента", "Эксперимент сейчас не выполняется.")
            return
        target = "управляемому MFC" if self.plan_alkene_serial is None else "MFC водорода и алкена"
        if messagebox.askyesno("Остановить эксперимент", f"Остановить эксперимент и отправить нулевой поток {target}?"):
            self.runner.cancel()
            self.progress_var.set("Остановка; отправка нулевого потока…")

    def _consume_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "devices":
                    self._update_devices(payload)
                elif kind == "stage":
                    point, _ = payload
                    self.cycle_progress_state.new_point(point.number)
                    self._point_status(point.number, "Выдержка")
                    if self.plan_alkene_serial is None:
                        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  POINT {point.number}: MFC={point.total_flow:g}, dwell={point.dwell_s:g} s")
                    else:
                        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  POINT {point.number}: H2={point.h2_flow:g}, alkene={point.alkene_flow:g}, dwell={point.dwell_s:g} s")
                    self.current_plan_point = point.number
                    self.schedule_tree.selection_set(f"point-{point.number}")
                    self.schedule_tree.see(f"point-{point.number}")
                    self._redraw_experiment_view()
                    if self.plan_alkene_serial is None:
                        self.progress_var.set(f"Точка {point.number}: поток {point.total_flow:g}. Выдержка {point.dwell_s:g} с.")
                    else:
                        self.progress_var.set(f"Точка {point.number}: всего {point.total_flow:g}; H₂ {point.h2_flow:g}; алкен {point.alkene_flow:g}. Выдержка {point.dwell_s:g} с.")
                elif kind == "progress":
                    number, elapsed, dwell = payload
                    self.progress_var.set(f"Точка {number}: выдержка {elapsed:.0f} / {dwell:.0f} с")
                elif kind == "cycle_stage":
                    number, name, seconds = payload
                    self.cycle_progress_state.enter(number, name)
                    if self.time_estimate is not None:
                        self.time_estimate.enter(number, name)
                    self.active_cycle_stage = name
                    self.cycle_diagram.active_stage = name
                    self.cycle_diagram.redraw()
                    self._point_status(number, f"Задержка {name}")
                    self.progress_var.set(f"Точка {number}: {name}, {seconds:g} с")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  POINT {number}: {name} = {seconds:g} s")
                elif kind == "cycle_progress":
                    number, name, elapsed, seconds = payload
                    self.cycle_progress_state.enter(number, name, elapsed)
                    self.progress_var.set(f"Точка {number}: {name}, {elapsed:.1f} / {seconds:g} с")
                elif kind == "nmr_trigger_wait":
                    point, spectrum = payload
                    self.cycle_progress_state.enter(point.number, f"nmr{spectrum}")
                    spectra = self._spectra_per_point()
                    if self.time_estimate is not None:
                        self.time_estimate.enter(point.number, f"nmr{spectrum}")
                    self.cycle_diagram.active_stage = f"nmr{spectrum}"
                    self.cycle_diagram.redraw()
                    self._point_status(point.number, f"ЯМР {spectrum}/{spectra}: ожидание TTL")
                    self.progress_var.set(f"Точка {point.number}: спектр {spectrum}/{spectra}. Ожидание запуска и ответа ЯМР.")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  POINT {point.number}: spectrum {spectrum}/{spectra}, requesting Arduino/NMR TTL handshake.")
                elif kind == "spectrum_confirmed":
                    point, spectrum = payload
                    self.cycle_progress_state.enter(point.number, "t2" if spectrum == 1 else "t4")
                    spectra = self._spectra_per_point()
                    if self.time_estimate is not None:
                        self.time_estimate.enter(point.number, "t2" if spectrum == 1 else "t4")
                    self._point_status(point.number, f"Спектр {spectrum}/{spectra} принят")
                    self.progress_var.set(f"Точка {point.number}: спектр {spectrum}/{spectra} подтверждён ответным TTL.")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  POINT {point.number}: spectrum {spectrum}/{spectra} confirmed by returning NMR TTL.")
                elif kind == "valve_status":
                    number, switched, relay_mask = payload
                    if switched is None:
                        self.valve_status_var.set("Реле D4/D5: состояние не подтверждено.")
                    else:
                        if not switched:
                            self.manual_valve_requires_off = False
                        elif self.operation_mode.get() == "manual":
                            self.manual_valve_requires_off = True
                        r1 = "ON" if switched and relay_mask & 1 else "OFF"
                        r2 = "ON" if switched and relay_mask & 2 else "OFF"
                        state = f"D4/IN1={r1}, D5/IN2={r2}"
                        self.valve_status_var.set(f"Arduino подтвердила реле {state}.")
                        self._append_connection_log(f"{time.strftime('%H:%M:%S')}  RELAYS · точка {number}: {state}; подтверждены выходы, датчиков положения клапанов нет.")
                    self.manual_valve_status_var.set(self.valve_status_var.get())
                elif kind == "manual_valve_finished":
                    self.manual_valve_pending = False
                    cancel = self.manual_valve_cancel
                    self.manual_valve_cancel = None
                    if payload:
                        self.manual_valve_status_var.set("Ошибка управления реле: " + payload)
                    elif cancel is not None and cancel.is_set() and self.manual_valve_requires_off:
                        # OFF may be requested just after the worker checked the
                        # event: do not lose that final UI cancellation race.
                        self._request_manual_valve(False)
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  MANUAL VALVES: {self.manual_valve_status_var.get()}")
                elif kind in ("point_completed", "point_completed_warning"):
                    if self.time_estimate is not None:
                        self.time_estimate.complete_point(payload.number)
                    warning = kind == "point_completed_warning"
                    self.cycle_progress_state.complete(payload.number, interrupted=warning)
                    self._point_status(payload.number, "Завершена, t4 прервана" if warning else "Завершена")
                    self.progress_var.set(f"Точка {payload.number}: " + ("оба спектра приняты, t4 прервана." if warning else "цикл завершён.") + " Переход к следующей точке.")
                elif kind == "recovery_status":
                    if self.time_estimate is not None:
                        self.time_estimate.recovering = True
                    number, message = payload
                    self.cycle_progress_state.pause(number)
                    self._point_status(number, "Контроль OFF / восстановление")
                    self.progress_var.set(f"Точка {number}: {message}")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  RECOVERY · точка {number}: {message}")
                elif kind == "finished":
                    self.time_estimate = None
                    self.remaining_time_var.set("Осталось: 00:00:00 · эксперимент завершён")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  {payload}")
                    self.progress_var.set(payload)
                    self.current_plan_point = None
                    self.cycle_diagram.active_stage = None
                    self.cycle_diagram.redraw()
                    self._redraw_experiment_view()
                elif kind == "runner_error":
                    self.cycle_progress_state.abort()
                    self.time_estimate = None
                    self.remaining_time_var.set("Эксперимент прерван; оценка времени остановлена")
                    if self.current_plan_point is not None:
                        self._point_status(self.current_plan_point, "Прервана")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  Ошибка эксперимента: {payload}")
                    self.progress_var.set("Ошибка эксперимента: " + payload)
                    self.cycle_diagram.active_stage = None
                    self.cycle_diagram.redraw()
                elif kind == "port_warning":
                    self.port_warning_var.set(payload)
                elif kind == "port_recovered":
                    self.port_warning_var.set(payload)
                elif kind == "connection_log":
                    self._append_connection_log(payload)
                elif kind == "connection_status":
                    self.port_warning_var.set("")
                    self.status_var.set(payload)
                    if self.mfc_connecting:
                        self.mfc_status_var.set(payload)
                elif kind == "mfc_connection_finished":
                    self.mfc_connecting = False
                    self._update_available_ports()
                elif kind == "connection_error":
                    self.port_warning_var.set(payload)
                    self.mfc_status_var.set(payload)
                    self.status_var.set("Не удалось подключиться. Подробности на вкладке «Консоль».")
                elif kind == "arduino_log":
                    self._append_connection_log(payload)
                elif kind == "arduino_status":
                    self.arduino_status_var.set(payload)
                elif kind == "arduino_connected":
                    self.arduino_connecting = False
                    self.arduino_connect_button.configure(state="normal")
                    self.arduino_settings = dict(payload)
                    self.arduino_status_var.set("Arduino готова · " + payload["port"])
                    if hasattr(self.store, "save_arduino"):
                        self.store.save_arduino(self.arduino_settings)
                    self.manual_valve_status_var.set("Arduino готова; состояние реле не подтверждено.")
                    self._update_available_ports()
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  UI: Arduino connected on {payload['port']}.")
                elif kind == "arduino_disconnected":
                    self.arduino_connecting = False
                    self.arduino_connect_button.configure(state="normal")
                    self.arduino_status_var.set("Arduino не подключена.")
                    self._update_available_ports()
                    self.manual_valve_status_var.set("Arduino отключена. Текущее состояние реле не подтверждено.")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  UI: Arduino disconnected.")
                elif kind == "arduino_connection_error":
                    self.arduino_connecting = False
                    self.arduino_connect_button.configure(state="normal")
                    self.arduino_status_var.set("Ошибка подключения Arduino: " + payload)
                    self.manual_valve_status_var.set("Ошибка подключения Arduino; состояние реле не подтверждено.")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  ARDUINO CONNECTION ERROR: {payload}")
                elif kind == "manual_setpoint":
                    serial_number, flow = payload
                    self.manual_commands_pending.discard(serial_number)
                    self.manual_setpoints[serial_number] = flow
                    device = self.devices.get(serial_number)
                    unit = "device unit" if device is None else device.unit
                    self.progress_var.set(f"{serial_number}: прибор принял поток {flow:g} {unit}.")
                    card = self.manual_cards.get(serial_number)
                    if card is not None:
                        card.command_var.set(f"Последняя команда принята: {flow:g} {unit}")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  MANUAL {serial_number}: accepted setpoint {flow:g} {unit}")
                    self._update_operation_mode_controls()
                elif kind == "manual_setpoint_error":
                    serial_number, error = payload
                    self.manual_commands_pending.discard(serial_number)
                    self.progress_var.set(f"Ошибка задания потока {serial_number}: {error}")
                    card = self.manual_cards.get(serial_number)
                    if card is not None:
                        card.command_var.set(f"Ошибка команды: {error}")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  MANUAL ERROR {serial_number}: {error}")
                    self._update_operation_mode_controls()
                elif kind == "profile_slot":
                    serial, slot, profile, state = payload
                    self.profile_slot_states.setdefault(serial, {})[slot] = state
                    if profile is not None:
                        self.available_profiles.setdefault(serial, {})[slot] = profile
                    if self.role_device_var.get() == serial:
                        self._refresh_profile_table()
                        self.profile_status_var.set(f"{serial}: слот {slot} / 7 — {state}")
                elif kind == "profile_read_finished":
                    serial, result, error = payload
                    self.profile_change_pending = False
                    self._design_changed()
                    if result:
                        self.available_profiles[serial] = result["profiles"]
                        self.profile_slot_states[serial] = result["states"]
                    for slot, state in self.profile_slot_states.get(serial, {}).items():
                        if state == "Чтение…":
                            self.profile_slot_states[serial][slot] = "Ошибка чтения"
                    count = len(self.available_profiles.get(serial, {}))
                    faults = len((result or {}).get("errors", {}))
                    self.profile_status_var.set(("Ошибка чтения профилей: " + error) if error else
                                                f"{serial}: прочитано профилей — {count} из 8; ошибок — {faults}. Исходный профиль восстановлен.")
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  PROFILE: {self.profile_status_var.get()}")
                    self._load_role()
                elif kind == "profile_change_finished":
                    serial_number, fluidset, error = payload
                    self.profile_change_pending = False
                    self._design_changed()
                    if error:
                        self.profile_status_var.set("Не удалось подтвердить профиль: " + error)
                    else:
                        device = self.devices.get(serial_number)
                        gas = device.fluid_name if device is not None else "не прочитан"
                        self.profile_status_var.set(f"{serial_number}: профиль {fluidset} подтверждён; газ {gas}.")
                    self.status_var.set(self.profile_status_var.get())
                    self._append_connection_log(f"{time.strftime('%H:%M:%S')}  PROFILE: {self.profile_status_var.get()}")
                    self._load_role()
        except queue.Empty:
            pass
        if self.winfo_exists():
            if self.gas_inventory.running and self.runner is not None and not self.runner.is_alive():
                self.gas_inventory.finish()
                self._refresh_gas_panel()
            if self.time_estimate is not None:
                self.remaining_time_var.set(self.time_estimate.remaining_text())
            self._update_operation_mode_controls()
            self.after(100, self._consume_events)

    def _close(self) -> None:
        if self.mfc_connecting or self.arduino_connecting:
            self.connection_cancel.set()
            self.progress_var.set("Завершение подключения перед закрытием…")
            if not getattr(self, "_close_pending", False):
                self._close_pending = True
                self.after(100, self._retry_close)
            return
        if self.profile_change_pending:
            self.progress_var.set("Ожидание подтверждения профиля перед закрытием…")
            if not getattr(self, "_close_pending", False):
                self._close_pending = True
                self.after(100, self._retry_close)
            return
        if self.manual_valve_pending:
            if self.manual_valve_cancel is not None:
                self.manual_valve_cancel.set()
            self.manual_valve_status_var.set("Ожидание OFF перед закрытием…")
            if not getattr(self, "_close_pending", False):
                self._close_pending = True
                self.after(100, self._retry_close)
            return
        if self.runner and self.runner.is_alive():
            self.runner.cancel()
            # Keep the two COM workers alive until the runner has sent OFF
            # and zeroed MFCs. Closing them first would discard cleanup commands.
            self.progress_var.set("Остановка перед закрытием: OFF реле и нулевой поток…")
            if not getattr(self, "_close_pending", False):
                self._close_pending = True
                self.after(100, self._retry_close)
            return
        self.service.shutdown()
        self.arduino.shutdown()
        self._shutdown_started = time.monotonic()
        self._wait_for_workers()

    def _retry_close(self) -> None:
        self._close_pending = False
        self._close()

    def _wait_for_workers(self) -> None:
        # Arduino's worker confirms OFF before it releases the port. The
        # firmware timeout also covers a serial link lost during this wait.
        if (self.service.is_alive() or self.arduino.is_alive()) and time.monotonic() - self._shutdown_started < 8:
            self.after(100, self._wait_for_workers)
        else:
            self.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=default_config_path())
    parser.add_argument("--self-test", type=Path, metavar="REPORT.json",
                        help="Check the bundle offline and write a JSON report; never open COM ports")
    args = parser.parse_args()
    if args.self_test is not None:
        from deployment_check import run_checks
        raise SystemExit(0 if run_checks(args.self_test) else 1)
    try:
        store = ConfigStore(prepare_portable_config(args.config))
    except Exception as exc:
        if getattr(sys, "frozen", False):
            raise RuntimeError(f"Не удалось прочитать настройки {args.config}: {exc}. "
                               "Распакуйте всю папку программы в каталог с правом записи.") from exc
        raise SystemExit(f"Invalid configuration: {exc}") from exc
    app = GasLineApp(store)
    app.mainloop()


if __name__ == "__main__":
    main()

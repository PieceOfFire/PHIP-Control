"""Tk integration for the gas inventory; no hardware writes."""

import time
import tkinter as tk
from tkinter import messagebox

from gas_inventory import GasInventory, default_flow_reference
from experiment_cycle import ExperimentTimeEstimate


class GasInventoryUI:
    def _init_gas_inventory(self):
        self.gas_inventory = GasInventory(getattr(self.store, "gas_cylinders", {}))
        self.cylinder_vars = {key: tk.StringVar(self, value=value) for key, value in
                              (("volume_l", ""), ("pressure_bar_g", ""), ("temperature_c", "20"), ("flow_reference_c", "20"))}
        self.cylinder_device_var = tk.StringVar(self, value="Выберите прибор в таблице профилей")
        self.cylinder_status_var = tk.StringVar(self, value="Начальный запас не задан")
        self.gas_status_var = tk.StringVar(self, value="Прогноз появится после подключения MFC")
        self.gas_totals_var = tk.StringVar(self, value="За опыт: 0.00 л")
        self._cylinder_selected = None
        self._gas_last_save = 0
        self._gas_run_prediction = None
        self._gas_run_nmr_known = False

    def _load_cylinder(self):
        serial = self.role_device_var.get()
        device = self.devices.get(serial)
        self.cylinder_device_var.set(f"{serial} · {device.fluid_name}" if device else "Выберите прибор в таблице профилей")
        if serial != self._cylinder_selected:
            self._cylinder_selected = serial
            record = self.gas_inventory.records.get(serial, {})
            for key, variable in self.cylinder_vars.items():
                default = (default_flow_reference(device.unit) if device else 20) if key == "flow_reference_c" else 20 if key == "temperature_c" else ""
                variable.set(str(record.get(key, default)))
        record = self.gas_inventory.records.get(serial)
        if record:
            mismatch = device is not None and record["gas"] != device.fluid_name
            self.cylinder_status_var.set(f"Баллон: {record['gas']} · осталось ≈ {record['remaining_l']:.1f} л при 1 атм и 20 °C"
                                         + (". Газ профиля изменился — проверьте баллон." if mismatch else ""))
        else:
            self.cylinder_status_var.set("Начальный запас не задан")

    def _save_cylinder(self):
        if self.runner and self.runner.is_alive():
            messagebox.showwarning("Баллон", "Дождитесь завершения эксперимента перед изменением начального запаса.")
            return
        serial = self.role_device_var.get()
        device = self.devices.get(serial)
        if device is None:
            messagebox.showwarning("Баллон", "Выберите подключённый MFC в таблице профилей.")
            return
        try:
            values = {key: float(variable.get().replace(",", ".")) for key, variable in self.cylinder_vars.items()}
            if serial in self.gas_inventory.records and not messagebox.askyesno("Обновить запас", "Заменить текущий остаток расчётом по введённым объёму и давлению?"):
                return
            self.gas_inventory.set_cylinder(serial, device.fluid_name, **values)
            self._save_gas_inventory(force=True)
            self._load_cylinder()
            self._refresh_gas_panel()
        except (ValueError, OSError) as exc:
            messagebox.showwarning("Параметры баллона", str(exc))

    def _save_gas_inventory(self, force=False):
        inventory = self.gas_inventory
        if not inventory.dirty or (not force and time.monotonic() - self._gas_last_save < 5):
            return
        try:
            self.store.save_gas_cylinders(inventory.records)
            inventory.dirty = False
            self._gas_persistence_error = ""
            self._gas_last_save = time.monotonic()
        except (OSError, AttributeError) as exc:
            self._gas_persistence_error = "Не удалось сохранить остаток газа: " + str(exc)
            self.gas_status_var.set(self._gas_persistence_error)
            # Rate-limit retries; leave dirty so a terminal/close retries again.
            self._gas_last_save = time.monotonic()

    def _gas_prediction(self):
        if self.gas_inventory.running and self._gas_run_prediction is not None:
            return self._gas_run_prediction, self._gas_run_nmr_known
        primary, secondary = self._experiment_devices()
        plan = self._current_plan(secondary is None)
        estimate = ExperimentTimeEstimate(len(plan), self._current_cycle(), self._spectra_per_point(), self._expected_spectrum_seconds())
        return self.gas_inventory.predict(plan, primary, secondary, estimate.per_point_s), bool(estimate.spectrum_s)

    def _refresh_gas_panel(self):
        try:
            prediction, nmr_known = self._gas_prediction()
            warnings = [] if nmr_known else ["План: только выдержки — задайте время спектра, чтобы учесть ЯМР."]
        except (ValueError, TypeError):
            prediction, warnings = {}, ["Для прогноза проверьте MFC, единицы потока и план."]
        if getattr(self, "_gas_persistence_error", ""):
            warnings.append(self._gas_persistence_error)
        serials = set(self.devices) | set(self.gas_inventory.used)
        for old in self.gas_tree.get_children():
            if old not in serials:
                self.gas_tree.delete(old)
        for serial in sorted(serials):
            device = self.devices.get(serial)
            record = self.gas_inventory.records.get(serial)
            gas = device.fluid_name if device else record["gas"] if record else serial
            mismatch = record and record["gas"] != gas
            planned = prediction.get(serial)
            used = self.gas_inventory.used.get(serial, 0)
            stock = None if not record or mismatch else record["remaining_l"]
            try:
                supported = device is not None and self.gas_inventory.factor(device) > 0
            except ValueError:
                supported = False
                warnings.append(f"{serial}: единицы потока не поддерживаются для учёта.")
            incomplete = serial in self.gas_inventory.incomplete
            values = (f"{gas} · {serial}", (f"{'≥ ' if incomplete else ''}{used:.2f}" if supported else "—"),
                      "—" if planned is None else f"≈ {planned:.2f}", "—" if stock is None else f"≈ {stock:.1f}")
            if self.gas_tree.exists(serial):
                self.gas_tree.item(serial, values=values)
            else:
                self.gas_tree.insert("", "end", iid=serial, values=values)
            if mismatch:
                warnings.append(f"{serial}: газ баллона не совпадает с профилем; запас не списывается.")
            elif planned is not None and stock is not None:
                needed = max(0, planned - used) if self.gas_inventory.running else planned
                if needed > stock:
                    warnings.append(f"{gas}: НЕ ХВАТАЕТ ≈ {needed - stock:.1f} л.")
                elif stock <= 0:
                    warnings.append(f"{gas}: расчётный запас исчерпан.")
            if incomplete:
                warnings.append(f"{serial}: были пропуски измерений; расход и остаток неполные.")
            elif record and record.get("tracking_incomplete"):
                warnings.append(f"{serial}: остаток требует сверки по манометру после пропусков связи.")
        self.gas_status_var.set("\n".join(dict.fromkeys(warnings)) or "Расход — по измеренному потоку; запас и прогноз — оценка.")
        self.gas_totals_var.set(f"За опыт всего: {'≥ ' if self.gas_inventory.incomplete else ''}{sum(self.gas_inventory.used.values()):.2f} л"
                                + (f"   ·   План: ≈ {sum(prediction.values()):.2f} л" if prediction else ""))
        self.gas_status_label.configure(style="Warning.TLabel" if warnings else "Muted.TLabel")
        self._load_cylinder()

    def _gas_start_summary(self):
        prediction, known = self._gas_prediction()
        lines = ["\nГаз при 1 атм и 20 °C" + (" (с оценкой ЯМР):" if known else " (только выдержки, без ЯМР):")]
        low = False
        for serial, amount in prediction.items():
            device = self.devices[serial]
            record = self.gas_inventory.records.get(serial)
            line = f"{device.fluid_name} / {serial}: ≈ {amount:.2f} л"
            if record and record["gas"] == device.fluid_name:
                line += f"; в баллоне ≈ {record['remaining_l']:.1f} л"
                if amount > record["remaining_l"]:
                    low = True
                    line += " — НЕ ХВАТАЕТ"
            else:
                line += "; запас баллона не задан для этого газа"
            lines.append(line)
        if low:
            lines.append("ВНИМАНИЕ: расчётного запаса недостаточно. Продолжать только после проверки баллонов.")
        return "\n".join(lines)

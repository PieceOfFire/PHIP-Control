"""Start without an enable checkbox, retaining validation and confirmation."""

import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

import test_manual_controls


class ExperimentStartTests(unittest.TestCase):
    setUp = test_manual_controls.ManualControlsTests.setUp
    tearDown = test_manual_controls.ManualControlsTests.tearDown

    def prepare(self):
        app = self.app
        app._update_devices([test_manual_controls.device()])
        app.operation_mode.set("automatic-arduino")
        app._operation_mode_changed()
        app.plan_vars["start"].set("5")
        app.plan_vars["stop"].set("10")
        app.plan_vars["step"].set("5")
        app.arduino_port_var.set("COM_NMR_TEST")
        app.arduino.settings.update(port="COM_NMR_TEST", baudrate=115200)
        app.arduino.ready = True
        return app

    def test_start_has_no_checkbox_and_runs_after_confirmation(self):
        app = self.prepare()
        checks = [widget for widget in app.auto_controls.winfo_children()
                  if isinstance(widget, (tk.Checkbutton, ttk.Checkbutton))]
        self.assertEqual(checks, [])
        with patch("bronkhorst_gui.messagebox.askyesno", return_value=True) as confirm, \
             patch("bronkhorst_gui.ExperimentRunner") as runner:
            app.start_experiment_button.invoke()
            runner.assert_called_once()
            runner.return_value.start.assert_called_once()
            confirm.assert_called_once()
            self.assertFalse(hasattr(app, "control_enabled"))

    def test_cancel_keeps_everything_stopped(self):
        app = self.prepare()
        with patch("bronkhorst_gui.messagebox.askyesno", return_value=False), \
             patch("bronkhorst_gui.ExperimentRunner") as runner:
            app._start_experiment()
            runner.assert_not_called()
        app.service.submit.assert_not_called()

    def test_mixed_units_start_with_console_warning_and_unconverted_setpoints(self):
        from dataclasses import replace
        app = self.prepare()
        app._update_devices([replace(test_manual_controls.device(), unit="mln/min"),
                             replace(test_manual_controls.device("MFC-B"), unit="mls/min")])
        app.plan_vars["start"].set("10")
        app.plan_vars["stop"].set("20")
        with patch("bronkhorst_gui.messagebox.askyesno", return_value=True), \
             patch("bronkhorst_gui.ExperimentRunner") as runner:
            app._start_experiment()
            runner.return_value.start.assert_called_once()
            first = runner.call_args.args[1][0]
            self.assertEqual((first.h2_flow, first.alkene_flow), (8, 2))
        warnings = [line for line in app._connection_log_lines if "Разные единицы" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("mln/min", warnings[0])
        self.assertIn("mls/min", warnings[0])
        self.assertIn("без пересчёта", warnings[0])
        self.assertTrue(app._console_line_visible(warnings[0]))

    def test_unready_arduino_still_blocks_start(self):
        app = self.prepare()
        app.arduino.ready = False
        with patch("bronkhorst_gui.messagebox.showwarning") as warning, \
             patch("bronkhorst_gui.ExperimentRunner") as runner:
            app._start_experiment()
            runner.assert_not_called()
            self.assertEqual(warning.call_args.args[0], "Arduino не готова")

    def test_connecting_arduino_blocks_start_and_locks_shared_controls(self):
        app = self.prepare()
        app.arduino_connecting = True
        app._update_operation_mode_controls()
        self.assertEqual(str(app.start_experiment_button.cget("state")), "disabled")
        self.assertEqual(str(app.arduino_connect_button.cget("state")), "disabled")
        with patch("bronkhorst_gui.messagebox.showwarning") as warning, \
             patch("bronkhorst_gui.ExperimentRunner") as runner:
            app._start_experiment()
            runner.assert_not_called()
            self.assertEqual(warning.call_args.args[0], "Подключение Arduino")

    def test_capacity_and_unread_profile_still_block_start(self):
        app = self.prepare()
        from dataclasses import replace
        for scenario in ("overcapacity", "unread-profile"):
            with self.subTest(scenario=scenario), patch("bronkhorst_gui.ExperimentRunner") as runner:
                if scenario == 'unread-profile':
                    app._update_devices([replace(app.devices['MFC-A'], fluidset_index=None)])
                app.plan_vars["stop"].set("200" if scenario == "overcapacity" else "10")
                app._start_experiment()
                runner.assert_not_called()
                self.assertIn("Ошибка плана", app.plan_var.get())

    def test_calibration_editing_is_removed_and_profiles_locked_during_run(self):
        app = self.prepare()
        self.assertFalse(hasattr(app, "_apply_fluid_conditions"))
        self.assertFalse(hasattr(app, "expected_gas_var"))
        app.runner = Mock(is_alive=Mock(return_value=True))
        with patch("bronkhorst_gui.messagebox.showwarning") as warning:
            app._activate_fluidset()
            warning.assert_called_once()
        app.service.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
